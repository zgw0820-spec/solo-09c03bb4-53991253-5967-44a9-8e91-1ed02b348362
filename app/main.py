"""FastAPI 入口：BGP Graceful Shutdown + 备用邻居前缀超限恢复演练台。

提供：
- 网页（/）与 REST API（/api/...）；
- 两端 GSHUT 降权通告的采纳 / 解除（可先后操作）；
- 按网段撤回 / 恢复备用通告（主用线始终保持接通），逐网段操作同步更新
  备用邻居的通告清单与前缀计数；
- 选择本端 PE、设置备用 BGP 邻居前缀上限、粘贴 IPv4 前缀整批替换清单；
  超限自动停收该邻居并撤回其全部备用路径，手动恢复时按当前计数整批装入；
- 从两端向对端业务网段发真实 UDP 试包，支持回执延迟；
- 逐包展示实收线路 / 超时 / 旧代数作废，聚合停线判定。
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import topology as topo
from .engine import BgpEngine
from .prefixutil import PrefixListError
from .prober import Prober


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    prober.close()


app = FastAPI(title="BGP Graceful Shutdown / 前缀超限恢复 演练台", version="1.1.0", lifespan=lifespan)
engine = BgpEngine()
prober = Prober(engine)


class GshutBody(BaseModel):
    router: Literal["A", "B"]
    enabled: bool


class BackupBody(BaseModel):
    router: Literal["A", "B"]
    prefix: str
    active: bool  # False=撤回备用通告(移出清单), True=恢复(重新加入清单)


class ProbeBody(BaseModel):
    router: Literal["A", "B"]
    prefix: str
    reply_delay_ms: int = Field(default=0, ge=0, le=30000)


class PrefixLimitBody(BaseModel):
    router: Literal["A", "B"]
    limit: int = Field(ge=0, le=10000)


class BackupPrefixesBody(BaseModel):
    router: Literal["A", "B"]
    prefixes: list[str]


class NeighborBody(BaseModel):
    router: Literal["A", "B"]


@app.get("/api/state")
def get_state():
    return {
        "engine": engine.snapshot(),
        "probes": prober.snapshot(),
    }


@app.post("/api/gshut")
def post_gshut(body: GshutBody):
    try:
        result = engine.set_gshut(body.router, body.enabled)
    except KeyError:
        raise HTTPException(404, "未知路由器")
    return {"ok": True, **result, "generation": engine.route_generation}


@app.post("/api/backup-route")
def post_backup_route(body: BackupBody):
    # 前缀必须在该本端 PE 的 RIB 中（初始 2 个对端网段 + 粘贴清单装入的
    # 任意 IPv4 前缀）；本端自有网段不在对端 RIB 键中，自然被拒绝。
    if body.prefix not in engine.rib.get(body.router, {}):
        raise HTTPException(
            400,
            "该前缀不在本端 PE 的备用通告清单/RIB 中；"
            "若刚被整批替换移除，请重新粘贴清单或在备用通告面板恢复",
        )
    try:
        result = engine.set_backup_route(body.router, body.prefix, body.active)
    except KeyError:
        raise HTTPException(404, "未知路由表项")
    return {"ok": True, **result, "generation": engine.route_generation}


@app.post("/api/prefix-limit")
def post_prefix_limit(body: PrefixLimitBody):
    """设置本端 PE 备用邻居的前缀上限，并按变更后清单的不同前缀计数评估。"""
    result = engine.set_prefix_limit(body.router, body.limit)
    return {"ok": True, **result, "generation": engine.route_generation}


@app.post("/api/backup-prefixes")
def post_backup_prefixes(body: BackupPrefixesBody):
    """粘贴 IPv4 前缀，整批替换对端在备用线上通告的清单。"""
    try:
        result = engine.replace_backup_prefixes(body.router, body.prefixes)
    except PrefixListError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, **result, "generation": engine.route_generation}


@app.post("/api/neighbor-recover")
def post_neighbor_recover(body: NeighborBody):
    """手动恢复备用邻居：当前通告不超限才整批装入，否则继续停收。"""
    result = engine.recover_neighbor(body.router)
    return {"ok": True, **result, "generation": engine.route_generation}


@app.post("/api/probe")
def post_probe(body: ProbeBody):
    if body.prefix not in topo.PREFIX_RECV_PORT or topo.PREFIX_OWNER[body.prefix] == body.router:
        raise HTTPException(400, "只能向对端业务网段试包")
    try:
        rec = prober.send_probe(body.router, body.prefix, body.reply_delay_ms)
    except KeyError:
        raise HTTPException(404, "未知方向")
    return {"ok": True, "record": rec}


@app.get("/api/readiness")
def get_readiness():
    return prober.readiness()


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")
