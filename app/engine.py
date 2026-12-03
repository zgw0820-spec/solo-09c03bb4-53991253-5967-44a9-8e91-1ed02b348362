"""BGP 状态引擎：维护两台路由器的 RIB、Graceful Shutdown 状态与备用通告。

选路规则（确定性的简化 BGP best-path）：
1. 只看有效表项（备用通告被撤回的表项直接剔除；备用邻居因前缀超限被
   停收时，该邻居的全部 backup 表项一并剔除）；
2. 比本地优先级 local_pref，越大越优（GSHUT 会把本端转发表中
   主用线路径的 local_pref 降到 20）；
3. local_pref 相同则比链路 metric，越小越优（基线 primary=10 < backup=20）。

任何影响转发结果的变化（采纳/解除 GSHUT、撤回/恢复备用通告、整批替换
清单触发/解除停收、手动恢复装表）都会让 `route_generation` 自增：
试包器据此判定在途旧包的回执已经作废。

备用 BGP 邻居前缀上限演练（maximum-prefix 超限恢复）
----------------------------------------------------
每台本端 PE 对应一个**备用线 BGP 邻居**（对端 PE 经 backup 线），维护：
- ``limit``：本端配置的前缀上限；
- ``advertised``：对端当前在备用线上通告的 IPv4 前缀清单（规范化、
  保序去重），整批粘贴替换或逐网段撤回/恢复都会更新它；
- ``state``：``up``（正常接收）/ ``stopped``（超限停收，该邻居全部
  备用路径已撤）。

计数一律按变更后清单的**不同前缀数**（``len(advertised)``），与是否被
选为最优路由无关。规则要点：
- 计数 > 上限且当前 up：立即自动停收该邻居并撤回其全部备用路径，
  另一台 PE 的备用邻居与主用线路径不受影响；
- 停收是**粘性**的：停收期间可改清单/改上限，即使计数降回上限以内
  也不会自动恢复，必须调用 ``recover_neighbor`` 手动恢复；
- 手动恢复时只有当前计数 ≤ 上限才把整份清单批量装入（并记录实际
  处理的前缀条数），否则继续停收并记录被拒原因。
"""

import threading
import time
from typing import Dict, List, Optional

from . import prefixutil
from . import topology as topo

# 初始前缀上限：两端初始各通告 2 个对端网段，恰好等于上限（等于不算超限）
DEFAULT_PREFIX_LIMIT = 2


class RibEntry:
    def __init__(self, router: str, prefix: str, link: str):
        self.router = router
        self.prefix = prefix
        self.link = link
        self.backup_active = True  # 备用通告是否有效（仅 backup 表项可被撤回）

    def local_pref(self, gshut: bool) -> int:
        # GSHUT 是本端出口策略：降的是本端转发表里主用线的优先级
        if gshut and self.link == "primary":
            return topo.GSHUT_LOCAL_PREF
        return topo.BASE_LOCAL_PREF

    def as_dict(self, gshut: bool) -> dict:
        return {
            "link": self.link,
            "link_label": topo.LINK_META[self.link]["label"],
            "local_pref": self.local_pref(gshut),
            "metric": topo.LINK_META[self.link]["metric"],
            "active": self.backup_active,
        }


class BgpEngine:
    def __init__(self):
        self._lock = threading.RLock()
        # 每台路由器对每个对端前缀持有 primary / backup 两条表项
        self.rib: Dict[str, Dict[str, Dict[str, RibEntry]]] = {}
        self.gshut: Dict[str, bool] = {"A": False, "B": False}
        self.route_generation = 0
        # 每台本端 PE 的备用线 BGP 邻居前缀上限 / 通告清单 / 停收状态
        self.neighbors: Dict[str, dict] = {}
        self._build_initial_rib()
        self._build_neighbor_policies()

    def _build_initial_rib(self):
        for router in topo.SITES:
            self.rib[router] = {}
            for prefix in topo.remote_prefixes(router):
                self.rib[router][prefix] = {
                    link: RibEntry(router, prefix, link) for link in topo.LINKS
                }

    def _build_neighbor_policies(self):
        for router in topo.SITES:
            peer = "B" if router == "A" else "A"
            advertised = list(topo.remote_prefixes(router))
            self.neighbors[router] = {
                "router": router,
                "peer": peer,
                "peer_name": topo.SITES[peer]["name"],
                "link": "backup",
                "limit": DEFAULT_PREFIX_LIMIT,
                "advertised": advertised,
                "state": "up",  # up = 正常接收；stopped = 前缀超限停收
                "stop": None,  # 停收信息 {count, limit, at, message}
                "last_recovery": None,  # 最近一次手动恢复结果
                "events": [],  # 邻居级操作时间线（最近 20 条）
            }
            self._log_event(
                router,
                "init",
                f"演练初始化：{topo.SITES[peer]['name']} 经备用线通告 "
                f"{len(advertised)} 条前缀，本端前缀上限 {DEFAULT_PREFIX_LIMIT}（未超限）",
            )

    def _bump(self):
        """选路相关状态发生变化：代数 +1。试包器在回执到达时比对代数作废在途旧包。"""
        self.route_generation += 1

    # ---------------- 邻居策略内部工具 ----------------

    def _require_neighbor(self, router: str) -> dict:
        if router not in self.neighbors:
            raise KeyError(router)
        return self.neighbors[router]

    def _count(self, router: str) -> int:
        # advertised 在写入时已规范化并保序去重，长度即"不同前缀计数"
        return len(self.neighbors[router]["advertised"])

    def _log_event(self, router: str, kind: str, message: str):
        pol = self.neighbors[router]
        pol["events"].append({"at": time.time(), "kind": kind, "message": message})
        if len(pol["events"]) > 20:
            pol["events"] = pol["events"][-20:]

    def _ensure_backup_entry(self, router: str, prefix: str) -> RibEntry:
        """确保某前缀在该路由器 RIB 中存在 backup 表项（批量粘贴的新网段只有备用路径）。"""
        prefixes = self.rib.setdefault(router, {})
        entries = prefixes.get(prefix)
        if entries is None:
            entries = {}
            prefixes[prefix] = entries
        backup = entries.get("backup")
        if backup is None:
            backup = RibEntry(router, prefix, "backup")
            entries["backup"] = backup
        return backup

    def _stop_message(self, pol: dict, count: int, limit: int) -> str:
        return (
            f"{pol['peer_name']} 经备用线通告 {count} 条不同 IPv4 前缀，"
            f"超过本端 PE-{pol['router']} 配置的前缀上限 {limit}"
            f"（{count} > {limit}；未选作最优路由的前缀同样计数）。"
            f"已停收该备用 BGP 邻居并撤回它的全部备用路径，其他邻居照常。"
        )

    def _evaluate_limit_locked(self, router: str) -> bool:
        """清单或上限变更后按当前计数评估。

        仅处理 ``up -> stopped`` 的自动迁移并返回是否发生停收；
        ``stopped`` 状态粘性，任何计数回落都不会在这里自动恢复。
        """
        pol = self._require_neighbor(router)
        count = self._count(router)
        limit = pol["limit"]
        if pol["state"] == "up" and count > limit:
            pol["state"] = "stopped"
            pol["stop"] = {
                "count": count,
                "limit": limit,
                "at": time.time(),
                "message": self._stop_message(pol, count, limit),
            }
            self._log_event(
                router,
                "stop",
                f"触发超限停收：通告 {count} 条 > 上限 {limit}，"
                f"已撤回 {pol['peer_name']} 备用线全部路径",
            )
            return True
        if pol["state"] == "stopped" and pol["stop"] is not None:
            # 停收期间清单/上限被改动：刷新原因里的最新计数，状态保持停收
            pol["stop"]["count"] = count
            pol["stop"]["limit"] = limit
            if count > limit:
                pol["stop"]["message"] = self._stop_message(pol, count, limit)
            else:
                pol["stop"]["message"] = (
                    f"备用邻居仍处停收状态：对端当前清单 {count} 条、上限 {limit}"
                    f"（已回到上限以内）。按演练规则停收不自动解除，"
                    f"须点击「手动恢复邻居」，确认当前通告不超限后才会整批装入。"
                )
        return False

    def neighbor_snapshot(self, router: str) -> dict:
        pol = self._require_neighbor(router)
        return {
            "router": router,
            "peer": pol["peer"],
            "peer_name": pol["peer_name"],
            "link": pol["link"],
            "limit": pol["limit"],
            "advertised": list(pol["advertised"]),
            "count": len(pol["advertised"]),
            "state": pol["state"],
            "exceeded": len(pol["advertised"]) > pol["limit"],
            "stop": dict(pol["stop"]) if pol["stop"] else None,
            "last_recovery": dict(pol["last_recovery"]) if pol["last_recovery"] else None,
            "events": [dict(e) for e in pol["events"][-12:]],
        }

    # ---------------- Graceful Shutdown ----------------

    def set_gshut(self, router: str, enabled: bool) -> dict:
        with self._lock:
            if router not in self.gshut:
                raise KeyError(router)
            if self.gshut[router] == enabled:
                return {"changed": False}
            self.gshut[router] = enabled
            self._bump()
            return {"changed": True}

    # ---------------- 备用邻居前缀上限 / 清单 ----------------

    def set_prefix_limit(self, router: str, limit: int) -> dict:
        """设置本端 PE 的备用邻居前缀上限，并按当前清单立即计数评估。"""
        with self._lock:
            pol = self._require_neighbor(router)
            if pol["limit"] == limit:
                return {"changed": False, "stopped": False,
                        "neighbor": self.neighbor_snapshot(router)}
            old_limit = pol["limit"]
            pol["limit"] = limit
            self._log_event(
                router, "limit",
                f"前缀上限 {old_limit} -> {limit}；按变更后清单计数为 {self._count(router)} 条",
            )
            stopped_now = self._evaluate_limit_locked(router)
            if stopped_now:
                self._bump()  # 停收撤路径影响转发
            return {"changed": True, "stopped": stopped_now,
                    "neighbor": self.neighbor_snapshot(router)}

    def replace_backup_prefixes(self, router: str, raw_prefixes: List[str]) -> dict:
        """粘贴 IPv4 前缀，整批替换对端在备用线上通告的清单。

        解析失败抛 ``PrefixListError``（API 层转 400，清单保持不变）。
        替换后对账 RIB 备用表项并按新计数评估上限。
        """
        with self._lock:
            pol = self._require_neighbor(router)
            new_list, invalid = prefixutil.parse_ipv4_prefixes(raw_prefixes)
            if invalid:
                raise prefixutil.PrefixListError(
                    "以下条目不是合法 IPv4 前缀：" + "、".join(invalid[:10])
                    + ("（等）" if len(invalid) > 10 else ""),
                    invalid,
                )
            old_set = set(pol["advertised"])
            new_set = set(new_list)
            pol["advertised"] = new_list

            # 对账 RIB：清单内前缀确保有 backup 表项且有效；
            # 被整批移除的前缀，其 backup 表项置为撤回（主用表项不受影响）
            for prefix in new_list:
                self._ensure_backup_entry(router, prefix).backup_active = True
            for prefix, entries in self.rib[router].items():
                backup = entries.get("backup")
                if backup is not None:
                    backup.backup_active = prefix in new_set

            self._log_event(
                router, "list",
                f"整批替换备用通告清单：{len(old_set)} 条 -> {len(new_list)} 条"
                f"（规范化去重后；含未选最优路由的前缀）",
            )
            stopped_now = self._evaluate_limit_locked(router)
            if new_set != old_set or stopped_now:
                self._bump()
            return {
                "changed": new_set != old_set,
                "stopped": stopped_now,
                "count": len(new_list),
                "neighbor": self.neighbor_snapshot(router),
            }

    def recover_neighbor(self, router: str) -> dict:
        """手动恢复备用邻居：仅当当前通告数 ≤ 上限时整批装入，否则继续停收。"""
        with self._lock:
            pol = self._require_neighbor(router)
            count = self._count(router)
            limit = pol["limit"]
            at = time.time()

            if count > limit:
                pol["last_recovery"] = {
                    "ok": False,
                    "loaded": 0,
                    "count": count,
                    "limit": limit,
                    "at": at,
                    "message": (
                        f"恢复被拒：对端当前通告 {count} 条仍超过上限 {limit}，"
                        f"本次实际装入 0 条，邻居继续停收。"
                    ),
                }
                self._log_event(
                    router, "reject",
                    f"手动恢复被拒：当前 {count} 条 > 上限 {limit}，继续停收",
                )
                return {
                    "recovered": False, "loaded": 0, "count": count, "limit": limit,
                    "neighbor": self.neighbor_snapshot(router),
                }

            was_stopped = pol["state"] == "stopped"
            # 不超限：把当前清单整批装入（逐条确保 RIB 表项有效，计数即处理条数）
            for prefix in pol["advertised"]:
                self._ensure_backup_entry(router, prefix).backup_active = True
            pol["state"] = "up"
            pol["stop"] = None
            message = (
                f"手动恢复成功：对端当前通告 {count} 条（≤ 上限 {limit}），"
                f"已整批装入并激活 {count} 条前缀的备用路径。"
            )
            pol["last_recovery"] = {
                "ok": True,
                "loaded": count,
                "count": count,
                "limit": limit,
                "at": at,
                "message": message,
            }
            self._log_event(router, "recover", f"手动恢复成功：整批装入 {count} 条前缀")
            if was_stopped:
                self._bump()  # 备用路径重新进入转发，在途旧包代数作废
            return {
                "recovered": True, "loaded": count, "count": count, "limit": limit,
                "neighbor": self.neighbor_snapshot(router),
            }

    # ---------------- 备用通告撤回 / 恢复（逐网段，同步更新清单） ----------------

    def set_backup_route(self, router: str, prefix: str, active: bool) -> dict:
        # 主用线不提供撤回入口，因此这里的备用通告始终只是“降级为备份”，
        # 撤回后流量回到主用线，不会产生无路由黑洞（动态新增前缀除外，
        # 它们在本演练中只有备用路径，撤回后该前缀无路由）。
        with self._lock:
            pol = self._require_neighbor(router)
            entries = self.rib.get(router, {}).get(prefix)
            entry = entries.get("backup") if entries else None
            if entry is None:
                raise KeyError(prefix)

            in_list = prefix in pol["advertised"]
            if active:
                if entry.backup_active and in_list:
                    return {"changed": False, "neighbor": self.neighbor_snapshot(router)}
                entry.backup_active = True
                if not in_list:
                    pol["advertised"].append(prefix)  # 恢复 = 重新加入通告清单
                self._log_event(
                    router, "restore",
                    f"逐网段恢复备用通告：{prefix} 重新加入清单，当前共 {self._count(router)} 条",
                )
            else:
                if not entry.backup_active and not in_list:
                    return {"changed": False, "neighbor": self.neighbor_snapshot(router)}
                entry.backup_active = False
                if in_list:
                    pol["advertised"] = [p for p in pol["advertised"] if p != prefix]
                self._log_event(
                    router, "withdraw",
                    f"逐网段撤回备用通告：{prefix} 移出清单，当前剩 {self._count(router)} 条",
                )

            stopped_now = self._evaluate_limit_locked(router)
            self._bump()
            return {
                "changed": True,
                "stopped": stopped_now,
                "count": self._count(router),
                "neighbor": self.neighbor_snapshot(router),
            }

    # ---------------- 选路 ----------------

    def _effective_entries(self, router: str, prefix: str) -> List[RibEntry]:
        pol = self.neighbors[router]
        neighbor_stopped = pol["state"] == "stopped"
        result: List[RibEntry] = []
        for e in self.rib[router][prefix].values():
            if not e.backup_active:
                continue  # 该表项被逐网段撤回
            if e.link == "backup" and neighbor_stopped:
                continue  # 备用邻居超限停收：它的全部备用路径撤回
            result.append(e)
        return result

    def best_route(self, router: str, prefix: str) -> Optional[dict]:
        """返回该路由器到指定前缀当前最优路由；无有效表项时返回 None。"""
        with self._lock:
            candidates = self._effective_entries(router, prefix)
            if not candidates:
                return None
            gshut = self.gshut[router]
            best = min(
                candidates,
                key=lambda e: (-e.local_pref(gshut), topo.LINK_META[e.link]["metric"]),
            )
            return {
                "router": router,
                "prefix": prefix,
                "link": best.link,
                "local_pref": best.local_pref(gshut),
                "generation": self.route_generation,
            }

    def _entry_snapshot(self, router: str, e: RibEntry, pol: dict) -> dict:
        d = e.as_dict(self.gshut[router])
        if e.link == "backup":
            # 该备用表项此刻是否真的参与选路（逐网段有效 且 邻居未停收）
            d["effective"] = bool(e.backup_active and pol["state"] == "up")
        else:
            d["effective"] = bool(e.backup_active)
        return d

    def snapshot(self) -> dict:
        """供网页 / API 使用的全量状态快照。"""
        with self._lock:
            return {
                "generation": self.route_generation,
                "gshut": dict(self.gshut),
                "links": topo.LINK_META,
                "sites": {
                    r: {
                        "name": cfg["name"],
                        "subnets": [dict(s) for s in cfg["subnets"]],
                        "collector_port": cfg["collector_port"],
                    }
                    for r, cfg in topo.SITES.items()
                },
                "neighbors": {r: self.neighbor_snapshot(r) for r in topo.SITES},
                "probe_directions": [
                    {"router": r, "prefix": p, "label": topo.PREFIX_LABEL[p]}
                    for r, p in topo.all_directions()
                ],
                "rib": {
                    router: {
                        prefix: {
                            "entries": [
                                self._entry_snapshot(router, e, self.neighbors[router])
                                for e in entries.values()
                            ],
                            "best_link": (
                                self.best_route(router, prefix)["link"]
                                if self._effective_entries(router, prefix)
                                else None
                            ),
                            "probeable": prefix in topo.PREFIX_RECV_PORT,
                        }
                        for prefix, entries in prefixes.items()
                    }
                    for router, prefixes in self.rib.items()
                },
            }
