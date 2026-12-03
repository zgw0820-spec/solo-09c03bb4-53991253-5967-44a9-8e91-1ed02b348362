"""备用 BGP 邻居前缀上限（maximum-prefix）超限停收 / 手动恢复 端到端自测。

运行：python3 tests/prefix_limit_test.py
仅使用标准库；默认端口 8012，可用 BGP_LIMIT_PORT 环境变量覆盖。
会自行启动 uvicorn 子进程并通过 HTTP 演练：

1. 初始策略：两端备用邻居各通告 2 条对端网段、上限默认 2，状态 up；
2. 粘贴清单校验：非法 / /33 / IPv6 / 混有非法条目的整批替换均被 400 拒绝，
   且原清单不变；非法路由器参数 422；
3. 改上限 + 整批替换：粘贴夹带重复与主机位写法的 7 个 token，规范化去重为
   5 条；上限 3 时 5 > 3 立即停收 PE-A 备用邻居，停收原因含计数，
   该邻居全部 backup 路径撤掉（RIB 表项 active 保留但 effective=False，
   固定方向最优路由回落到 primary，新增前缀无路由）；
4. 隔离性 + 真实 UDP：PE-B 邻居照常，采纳 GSHUT 后 B 两方向真实 UDP 经
   backup 实收；PE-A 停收期间两方向真实 UDP 按剩余路由经 primary 实收；
5. 粘性：停收期间把清单降回 2 条（≤ 上限 3）、把上限调回 3，甚至逐网段
   撤回/恢复，都不会自动恢复；
6. 恢复被拒：清单仍 5 条 > 上限 3 时手动恢复返回 recovered=False、
   实际装入 0 条、继续停收；
7. 恢复成功：清单改为恰好 3 条（= 上限）后手动恢复，recovered=True、
   实际处理 3 条，整批装入；PE-A 采纳 GSHUT 后两方向真实 UDP 经恢复的
   backup 实收；被移除前缀的备用表项保持撤回；
8. 逐网段操作同步清单并可触发超限：撤回动态前缀计数 3→2；恢复→3（=上限
   不触发）；上限调到 2 后自动停收；逐网段撤回一条使计数回到 2 仍粘性；
   手动恢复装入 2 条；再逐网段恢复该前缀使计数 3>2 再次自动停收；
9. 首页包含新演练面板关键元素。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.prefixutil import parse_ipv4_prefixes  # noqa: E402

PORT = int(os.environ.get("BGP_LIMIT_PORT", "8012"))
BASE = f"http://127.0.0.1:{PORT}"

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" —— {detail}" if detail else ""))
    (PASSED if cond else FAILED).append(name)


def request(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode())
        except Exception:
            payload = {}
        return exc.code, payload


def api(path, body=None):
    status, payload = request(path, body)
    if status >= 400:
        raise AssertionError(f"{path} 意外返回 {status}: {payload}")
    return payload


def wait_state(predicate, timeout=8.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = api("/api/state")
        if predicate(last):
            return last
        time.sleep(0.15)
    raise AssertionError("等待条件超时: " + json.dumps(last, ensure_ascii=False)[:500])


def wait_latest(key, predicate, timeout=8.0):
    def pred(st):
        rec = st["probes"]["latest"].get(key)
        return rec is not None and predicate(rec)

    return wait_state(pred, timeout)["probes"]["latest"][key]


def neighbor(st, r):
    return st["engine"]["neighbors"][r]


def rib_entry(st, r, prefix, link="backup"):
    return next(e for e in st["engine"]["rib"][r][prefix]["entries"] if e["link"] == link)


# 7 个粘贴 token：两个对端网段 + 3 个新增网段 + 主机位变体(规范化重复) + 完全重复
SAMPLE_TOKENS = [
    "10.11.1.0/24", "10.11.2.0/24",
    "172.16.10.0/24", "172.16.11.0/24", "172.16.12.0/24",
    "10.11.1.9/24", "172.16.10.0/24",
]
SAMPLE_FIVE = [
    "10.11.1.0/24", "10.11.2.0/24",
    "172.16.10.0/24", "172.16.11.0/24", "172.16.12.0/24",
]


def test_prefix_parser_units():
    """不启动服务也能测的解析/规范化/去重逻辑。"""
    canon, invalid = parse_ipv4_prefixes(SAMPLE_TOKENS)
    check("解析器：8 token 规范化去重为 5 条", canon == SAMPLE_FIVE, str(canon))
    check("解析器：主机位写法归一到网络地址", "10.11.1.0/24" in canon)
    canon2, invalid2 = parse_ipv4_prefixes(["10.0.0.1", "10.0.0.1/32", "  192.168.0.0/16 ,\n10.1.1.0/24"])
    check("解析器：裸 IPv4 按 /32 且与 /32 去重", canon2 == ["10.0.0.1/32", "192.168.0.0/16", "10.1.1.0/24"], str(canon2))
    _, bad = parse_ipv4_prefixes(["not-a-prefix", "10.0.0.0/33", "2001:db8::/32", "10.0.0.0/24"])
    check("解析器：非法/掩码越界/IPv6 均入 invalid", set(bad) == {"not-a-prefix", "10.0.0.0/33", "2001:db8::/32"}, str(bad))


def main():
    test_prefix_parser_units()

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        for _ in range(50):
            try:
                api("/api/state")
                break
            except (urllib.error.URLError, ConnectionRefusedError, AssertionError):
                time.sleep(0.2)
        else:
            raise RuntimeError("uvicorn 启动失败")

        st = api("/api/state")

        # ---------- 1. 初始策略 ----------
        na, nb = neighbor(st, "A"), neighbor(st, "B")
        check("初始：两台 PE 都有邻居策略", set(st["engine"]["neighbors"]) == {"A", "B"})
        check("初始：PE-A 备用邻居是 PE-B", na["peer"] == "B" and na["peer_name"] == "PE-B")
        check("初始：PE-B 备用邻居是 PE-A", nb["peer"] == "A" and nb["peer_name"] == "PE-A")
        check("初始：A 通告清单为两个 B 侧网段(2 条)", na["advertised"] == ["10.11.1.0/24", "10.11.2.0/24"], str(na["advertised"]))
        check("初始：B 通告清单为两个 A 侧网段(2 条)", nb["advertised"] == ["10.10.1.0/24", "10.10.2.0/24"], str(nb["advertised"]))
        check("初始：两端上限默认 2 且计数=2、状态 up",
              na["limit"] == 2 and na["count"] == 2 and na["state"] == "up"
              and nb["limit"] == 2 and nb["count"] == 2 and nb["state"] == "up")
        check("初始：4 个真实 UDP 方向在 probe_directions", len(st["engine"]["probe_directions"]) == 4)
        check("初始：A 的 backup 表项转发有效", rib_entry(st, "A", "10.11.1.0/24")["effective"] is True)

        # ---------- 2. 清单校验 ----------
        code, payload = request("/api/backup-prefixes", {"router": "A", "prefixes": ["not-a-prefix"]})
        check("非法前缀整批替换返回 400", code == 400, f"{code} {payload}")
        code, payload = request("/api/backup-prefixes", {"router": "A", "prefixes": ["10.0.0.0/33"]})
        check("掩码 /33 返回 400", code == 400, f"{code}")
        code, payload = request("/api/backup-prefixes", {"router": "A", "prefixes": ["2001:db8::/32"]})
        check("IPv6 前缀返回 400（仅演练 IPv4）", code == 400, f"{code}")
        code, payload = request("/api/backup-prefixes", {"router": "A", "prefixes": ["10.0.0.0/24", "坏条目"]})
        check("合法+非法混贴返回 400（原子拒绝）", code == 400, f"{code}")
        st = api("/api/state")
        check("校验失败后原清单不变（仍 2 条）", neighbor(st, "A")["count"] == 2, str(neighbor(st, "A")["advertised"]))
        code, _ = request("/api/prefix-limit", {"router": "C", "limit": 1})
        check("非法本端 PE 参数返回 422", code == 422, f"code={code}")
        code, _ = request("/api/prefix-limit", {"router": "A", "limit": -1})
        check("负上限返回 422", code == 422, f"code={code}")

        # ---------- 3. 设上限 + 整批替换触发超限 ----------
        r = api("/api/prefix-limit", {"router": "A", "limit": 3})
        check("设置 A 上限=3 成功且未停收（当前 2 条）",
              r["ok"] and r["neighbor"]["limit"] == 3 and r["neighbor"]["state"] == "up" and r["stopped"] is False)
        gen_before = api("/api/state")["engine"]["generation"]

        r = api("/api/backup-prefixes", {"router": "A", "prefixes": SAMPLE_TOKENS})
        na = r["neighbor"]
        check("整批替换返回去重后 5 条", r["count"] == 5 and na["count"] == 5 and na["advertised"] == SAMPLE_FIVE,
              str(na["advertised"]))
        check("5 > 上限 3：接口报告本次触发停收 stopped=True", r["stopped"] is True and na["state"] == "stopped")
        check("快照邻居状态 stopped / exceeded", na["state"] == "stopped" and na["exceeded"] is True)
        check("停收原因记录计数 5 与上限 3",
              na["stop"] is not None and na["stop"]["count"] == 5 and na["stop"]["limit"] == 3
              and "5" in na["stop"]["message"] and "3" in na["stop"]["message"], na.get("stop"))
        st = api("/api/state")
        check("停收触发路由代数 +1", st["engine"]["generation"] > gen_before,
              f"{gen_before} -> {st['engine']['generation']}")

        # 撤掉该邻居全部路径：固定方向只剩 primary；backup 标志保留但转发无效
        info1 = st["engine"]["rib"]["A"]["10.11.1.0/24"]
        check("停收后 A→B-NET1 最优路由回落到 primary（剩余路由）", info1["best_link"] == "primary", info1["best_link"])
        bk1 = rib_entry(st, "A", "10.11.1.0/24")
        check("停收后 backup 表项 active 标志仍在、但 effective=False（邻居级撤路径）",
              bk1["active"] is True and bk1["effective"] is False, str(bk1))
        info2 = st["engine"]["rib"]["A"]["10.11.2.0/24"]
        check("停收后 A→B-NET2 同样回落 primary", info2["best_link"] == "primary", info2["best_link"])
        dyn = st["engine"]["rib"]["A"]["172.16.10.0/24"]
        check("粘贴的新增前缀已建 backup 表项且标记为非 UDP 试包方向",
              any(e["link"] == "backup" for e in dyn["entries"]) and dyn["probeable"] is False)
        check("仅靠备用邻居的新增前缀停收后无有效路由(best_link=None)", dyn["best_link"] is None, str(dyn["best_link"]))
        check("计数包含未选作最优路由的前缀（5 条里两个固定网段此刻最优为 primary）",
              neighbor(st, "A")["count"] == 5)

        # ---------- 4. 其他邻居照常 + 真实 UDP 按剩余路由 ----------
        nb = neighbor(st, "B")
        check("隔离性：PE-B 备用邻居仍 up、计数 2", nb["state"] == "up" and nb["count"] == 2)
        check("隔离性：PE-B 的 backup 表项仍 effective", rib_entry(st, "B", "10.10.1.0/24")["effective"] is True)

        api("/api/gshut", {"router": "B", "enabled": True})
        wait_state(lambda s: all(
            s["engine"]["rib"]["B"][p]["best_link"] == "backup" for p in s["engine"]["rib"]["B"]))
        for p in ("10.10.1.0/24", "10.10.2.0/24"):
            api("/api/probe", {"router": "B", "prefix": p, "reply_delay_ms": 0})
        rec = wait_latest("B:10.10.1.0/24", lambda r: r["status"] == "received" and r["line"] == "backup")
        check("其他邻居(PE-B)照常：B→A-NET1 真实 UDP 经 backup 实收", rec["line"] == "backup")
        rec = wait_latest("B:10.10.2.0/24", lambda r: r["status"] == "received" and r["line"] == "backup")
        check("其他邻居(PE-B)照常：B→A-NET2 真实 UDP 经 backup 实收", rec["line"] == "backup")

        for p in ("10.11.1.0/24", "10.11.2.0/24"):
            api("/api/probe", {"router": "A", "prefix": p, "reply_delay_ms": 0})
        rec = wait_latest("A:10.11.1.0/24", lambda r: r["status"] == "received" and r["line"] == "primary")
        check("停收 PE-A 期间：A→B-NET1 真实 UDP 按剩余路由经 primary 实收",
              rec["status"] == "received" and rec["line"] == "primary")
        rec = wait_latest("A:10.11.2.0/24", lambda r: r["status"] == "received" and r["line"] == "primary")
        check("停收 PE-A 期间：A→B-NET2 真实 UDP 按剩余路由经 primary 实收", rec["line"] == "primary")
        rd = api("/api/readiness")
        check("停收导致 A 方向走 primary，停线判定不放行", rd["can_shut"] is False)

        # ---------- 5. 停收粘性：降回上限以内也不自动恢复 ----------
        r = api("/api/backup-prefixes", {"router": "A", "prefixes": ["10.11.1.0/24", "10.11.2.0/24"]})
        check("停收中把清单降为 2 条(≤上限3)：计数更新但状态仍 stopped",
              r["neighbor"]["count"] == 2 and r["neighbor"]["state"] == "stopped" and r["stopped"] is False)
        st = api("/api/state")
        check("降清单后 A 最优路由仍为 primary（未自动装回）",
              st["engine"]["rib"]["A"]["10.11.1.0/24"]["best_link"] == "primary")
        check("尚未发生过手动恢复", neighbor(st, "A")["last_recovery"] is None)

        r = api("/api/prefix-limit", {"router": "A", "limit": 1})
        check("停收中把上限降到 1（2 > 1）：仍 stopped，原因计数刷新",
              r["neighbor"]["state"] == "stopped" and r["neighbor"]["stop"]["count"] == 2 and r["neighbor"]["stop"]["limit"] == 1)
        r = api("/api/prefix-limit", {"router": "A", "limit": 3})
        check("上限调回 3（2 ≤ 3）：仍保持 stopped，须手动恢复",
              r["neighbor"]["state"] == "stopped" and "手动恢复" in r["neighbor"]["stop"]["message"])

        r = api("/api/backup-route", {"router": "A", "prefix": "10.11.1.0/24", "active": False})
        check("停收中逐网段撤回：清单同步变 1 条且仍 stopped",
              r["count"] == 1 and r["neighbor"]["state"] == "stopped", str(r.get("count")))
        r = api("/api/backup-route", {"router": "A", "prefix": "10.11.1.0/24", "active": True})
        check("停收中逐网段恢复：清单回到 2 条且仍 stopped",
              r["count"] == 2 and r["neighbor"]["state"] == "stopped")

        # ---------- 6. 手动恢复时仍超限 -> 拒绝、0 条装入、继续停收 ----------
        api("/api/backup-prefixes", {"router": "A", "prefixes": SAMPLE_TOKENS})  # 回到 5 条 > 3
        r = api("/api/neighbor-recover", {"router": "A"})
        check("超限状态下手动恢复：recovered=False", r["recovered"] is False)
        check("恢复被拒：实际处理/装入条数为 0", r["loaded"] == 0 and r["count"] == 5 and r["limit"] == 3)
        st = api("/api/state")
        lr = neighbor(st, "A")["last_recovery"]
        check("页面数据 last_recovery 记录被拒与 loaded=0",
              lr is not None and lr["ok"] is False and lr["loaded"] == 0 and lr["count"] == 5)
        check("恢复被拒后邻居继续停收", neighbor(st, "A")["state"] == "stopped")
        check("恢复被拒后 backup 仍不生效、最优仍 primary",
              rib_entry(st, "A", "10.11.1.0/24")["effective"] is False
              and st["engine"]["rib"]["A"]["10.11.1.0/24"]["best_link"] == "primary")

        # ---------- 7. 降到不超限 -> 手动恢复整批装入 + 真实 UDP 走回 backup ----------
        THREE = ["10.11.1.0/24", "10.11.2.0/24", "172.16.10.0/24"]
        r = api("/api/backup-prefixes", {"router": "A", "prefixes": THREE})
        check("清单改为恰好 3 条(=上限)：替换后仍粘性 stopped",
              r["neighbor"]["count"] == 3 and r["neighbor"]["state"] == "stopped")

        # 先采纳 A 的 GSHUT：恢复后 backup local_pref 100 > 主用降权 20，最优回到 backup
        api("/api/gshut", {"router": "A", "enabled": True})
        wait_state(lambda s: s["engine"]["gshut"]["A"] is True)

        gen_before = api("/api/state")["engine"]["generation"]
        r = api("/api/neighbor-recover", {"router": "A"})
        check("不超限时手动恢复：recovered=True", r["recovered"] is True)
        check("恢复成功：实际整批处理前缀条数 = 3", r["loaded"] == 3 and r["count"] == 3 and r["limit"] == 3)
        st = api("/api/state")
        na = neighbor(st, "A")
        check("恢复后邻居状态 up、停收信息清空", na["state"] == "up" and na["stop"] is None)
        lr = na["last_recovery"]
        check("页面数据 last_recovery 记录成功且 loaded=3",
              lr is not None and lr["ok"] is True and lr["loaded"] == 3 and "3 条" in lr["message"], str(lr))
        check("恢复触发路由代数 +1（在途旧包作废）", st["engine"]["generation"] > gen_before)
        for p in THREE:
            check(f"恢复后清单内 {p} 的 backup 表项 effective=True", rib_entry(st, "A", p)["effective"] is True)
        check("恢复后 A→B-NET1 最优路由回到 backup（GSHUT 下备用更优）",
              st["engine"]["rib"]["A"]["10.11.1.0/24"]["best_link"] == "backup")
        check("恢复后新增前缀 172.16.10.0/24 经 backup 成为最优（唯一路径）",
              st["engine"]["rib"]["A"]["172.16.10.0/24"]["best_link"] == "backup")
        check("被整批移除的 172.16.11.0/24 backup 表项保持撤回(active=False)",
              rib_entry(st, "A", "172.16.11.0/24")["active"] is False)

        for p in ("10.11.1.0/24", "10.11.2.0/24"):
            api("/api/probe", {"router": "A", "prefix": p, "reply_delay_ms": 0})
        rec = wait_latest("A:10.11.1.0/24",
                          lambda r: r["status"] == "received" and r["line"] == "backup")
        check("恢复装表后 A→B-NET1 真实 UDP 经恢复的 backup 实收",
              rec["status"] == "received" and rec["line"] == "backup", str(rec))
        rec = wait_latest("A:10.11.2.0/24", lambda r: r["status"] == "received" and r["line"] == "backup")
        check("恢复装表后 A→B-NET2 真实 UDP 经恢复的 backup 实收",
              rec["status"] == "received" and rec["line"] == "backup")

        # ---------- 8. 逐网段操作同步清单并可触发/解除超限 ----------
        r = api("/api/backup-route", {"router": "A", "prefix": "172.16.10.0/24", "active": False})
        check("逐网段撤回动态前缀：清单 3→2、邻居仍 up",
              r["count"] == 2 and r["neighbor"]["state"] == "up" and r["changed"] is True)
        st = api("/api/state")
        check("撤回后该动态前缀 backup 表项 inactive", rib_entry(st, "A", "172.16.10.0/24")["active"] is False)

        r = api("/api/backup-route", {"router": "A", "prefix": "172.16.10.0/24", "active": True})
        check("逐网段恢复动态前缀：清单 2→3（=上限 3，不触发停收）",
              r["count"] == 3 and r["neighbor"]["state"] == "up")

        r = api("/api/prefix-limit", {"router": "A", "limit": 2})
        check("上限改为 2 后计数 3>2：自动停收 stopped=True",
              r["stopped"] is True and r["neighbor"]["state"] == "stopped")

        r = api("/api/backup-route", {"router": "A", "prefix": "172.16.10.0/24", "active": False})
        check("停收中逐网段撤回一条：计数回到 2(=上限) 但仍粘性 stopped",
              r["count"] == 2 and r["neighbor"]["state"] == "stopped")

        r = api("/api/neighbor-recover", {"router": "A"})
        check("手动恢复：当前 2 条 ≤ 上限 2，装入 2 条并恢复 up",
              r["recovered"] is True and r["loaded"] == 2 and r["neighbor"]["state"] == "up")
        st = api("/api/state")
        check("恢复后清单恰为两个固定网段（动态前缀已移出）",
              neighbor(st, "A")["advertised"] == ["10.11.1.0/24", "10.11.2.0/24"],
              str(neighbor(st, "A")["advertised"]))

        r = api("/api/backup-route", {"router": "A", "prefix": "172.16.10.0/24", "active": True})
        check("逐网段恢复已移出的前缀使清单 2→3 > 上限 2：再次自动停收",
              r["count"] == 3 and r["stopped"] is True and r["neighbor"]["state"] == "stopped")

        # 收尾：放宽上限并手动恢复，确认平台可回到正常接收
        api("/api/prefix-limit", {"router": "A", "limit": 10})
        r = api("/api/neighbor-recover", {"router": "A"})
        check("放宽上限后手动恢复成功（装入 3 条），演练闭环",
              r["recovered"] is True and r["loaded"] == 3 and r["neighbor"]["state"] == "up")

        # B 侧全程未被停收，最后再验一次 B 试包仍正常
        api("/api/probe", {"router": "B", "prefix": "10.10.1.0/24", "reply_delay_ms": 0})
        rec = wait_latest("B:10.10.1.0/24", lambda r: r["status"] == "received")
        check("全程 B 邻居不受 A 侧演练影响：B 方向试包持续实收", rec["status"] == "received")

        # ---------- 9. 首页面板冒烟 ----------
        try:
            with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
                html_status = resp.status
                html = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            html_status, html = exc.code, exc.read().decode("utf-8", "replace")
        check("首页 GET / 返回 200", html_status == 200, f"status={html_status}")
        for needle in ("备用 BGP 邻居前缀上限演练", "prefix-limit-input", "prefix-textarea",
                       "neighbor-recover", "整批替换清单", "手动恢复邻居"):
            check(f"首页包含新面板元素/文案：{needle}", needle in html)

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        # 打印子进程日志尾部，便于排查
        try:
            log = proc.stdout.read() if proc.stdout else ""
            if log and FAILED:
                print("\n--- uvicorn 日志尾部 ---\n" + "\n".join(log.splitlines()[-20:]))
        except Exception:
            pass

    print("\n================ 前缀超限恢复自测汇总 ================")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项: " + "、".join(FAILED))
        sys.exit(1)
    print("全部通过 ✅")


if __name__ == "__main__":
    main()
