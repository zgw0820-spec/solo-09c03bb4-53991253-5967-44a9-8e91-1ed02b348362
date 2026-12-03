# BGP 演练台：Graceful Shutdown + 备用邻居前缀超限恢复

双专线（主用 `primary` 待检修 / 备用 `backup` 全程保持接通）场景下的 BGP 演练工具。
用 FastAPI 提供网页与 API，在单机 loopback 上用**真实 UDP 数据报**模拟两端互发业务试包，
覆盖两条演练主线：

1. **Graceful Shutdown（GSHUT）**：确认来回流量都切到备用线后才提示允许停主用线；
2. **备用 BGP 邻居前缀上限（maximum-prefix）超限恢复**：批量加网段前，网管可在网页
   选择本端 PE、设置前缀上限、粘贴 IPv4 前缀整批替换对端在备用线上通告的清单；
   超限时自动停收该邻居并撤掉它的全部路径，演练"降回上限以内仍须手动恢复、
   恢复时按当前清单整批装入"的完整处置流程。

## 拓扑

```
 PE-A ──primary(metric 10)── PE-B
   └────backup (metric 20)────┘
 A 侧网段：10.10.1.0/24 (A-NET1, UDP 39000)、10.10.2.0/24 (A-NET2, UDP 39001)
 B 侧网段：10.11.1.0/24 (B-NET1, UDP 39002)、10.11.2.0/24 (B-NET2, UDP 39003)
 路由器 collector：PE-A 39100、PE-B 39101（均绑定 127.0.0.1）
```

- 每台路由器对每个对端前缀持有 primary / backup 两条 RIB 表项；
- 选路规则（简化 BGP best-path）：先比 `local_pref`（高者优），相同再比链路
  metric（低者优）；
- 基线两表项 `local_pref=100`，metric 更低的 primary 胜出，流量走主用线；
- 采纳 GSHUT 后，本端转发表中主用线路径 `local_pref` 降为 20，流量切到备用线。
  A、B 两端各自独立，可**先后采纳**；
- 备用通告可按"路由器 × 网段"单独撤回/恢复。主用线没有撤回入口，因此撤回备用
  通告只会让流量回落到主用线，不会产生无路由黑洞，主用线全程保持接通。

## 备用邻居前缀上限模型（本次新增）

每台本端 PE（`A` / `B`）各自维护一个**备用线 BGP 邻居**（对端 PE 经 backup 线）
的策略状态，两端互相独立、互不影响：

| 字段 | 含义 |
|---|---|
| `limit` | 本端配置的前缀上限（0–10000，默认 2） |
| `advertised` | 对端当前在备用线上通告的 IPv4 前缀清单，规范化 + 保序去重 |
| `count` | 按变更后清单统计的**不同前缀数**（`len(advertised)`） |
| `state` | `up`（正常接收）/ `stopped`（超限停收） |
| `stop` | 停收原因：触发时计数、上限、时间与中文说明 |
| `last_recovery` | 最近一次手动恢复结果：`ok`、**实际处理/装入条数 `loaded`**、当时计数/上限 |
| `events` | 邻居级操作时间线（设上限 / 换清单 / 停收 / 撤回恢复 / 恢复 / 被拒） |

关键规则（与需求逐条对应）：

1. **计数口径**：改上限或改清单后，一律按变更后的去重前缀数判定；粘贴时
   `10.11.1.9/24` 会规范化为 `10.11.1.0/24`，重复条目只算一条；**没有被选为
   最优路由的前缀同样计入**（例如基线时两个固定网段最优仍在 primary，但其备用
   通告照样占计数）。仅接受 IPv4（裸地址按 /32），非法 / 掩码越界 / IPv6 整单
   拒绝（HTTP 400），清单保持不变。
2. **整批替换**：粘贴文本按换行/逗号/分号/空白（含中文标点）切分，一次调用
   整批替换清单；清单内前缀确保有 backup RIB 表项（批量新增的网段只有备用
   路径，会在 RIB 中出现但标记为"无 UDP 接收端"，不进试包表），被移除前缀的
   backup 表项置为撤回。
3. **逐网段操作同源**：原有的逐网段撤回/恢复按钮（面板④）与新清单是同一份
   状态——撤回把该前缀移出清单，恢复把它加回清单，计数与上限评估同步更新；
   恢复一个已移出的前缀若导致 `count > limit`，同样会立即触发停收。
4. **超限处置**：`count > limit` 且当前 `up` 时，立即把该邻居置为 `stopped`，
   并在选路时剔除**该邻居的全部 backup 表项**（RIB 标志保留、快照中
   `effective=false`）；固定网段自动回落到主用线等剩余路由，真实 UDP 试包在
   发出瞬间查询当时最优路由，因此自动按剩余路由发送；另一台 PE 的备用邻居与
   主用线路径完全不受影响。停收切换会让 `route_generation +1`，在途旧包按
   既有 stale 机制作废。
5. **粘性停收 + 手动恢复**：停收期间可以继续改清单、改上限、逐网段撤回/恢复；
   即使计数降回上限以内（`count ≤ limit`）也**不会自动恢复**。页面提供
   「手动恢复邻居」按钮（API `/api/neighbor-recover`）：
   - 当前 `count > limit`：恢复被拒，`recovered=false`、`loaded=0`，记录原因，
     邻居继续停收；
   - 当前 `count ≤ limit`：把整份清单**整批装入**（逐条激活 backup 表项），
     置 `up`、清空停收原因，`loaded = count`（页面显示"恢复时实际处理的
     前缀条数"），并令代数 +1。
6. **页面可见信息**：每个 PE 一张邻居状态卡（通告数/上限/接收状态，点击切换
   本端 PE）；详情区显示大号通告数、超限徽标、红色停收原因框（含触发时间与
   计数）、最近恢复结果框（成功绿色 / 被拒琥珀色，含实际装入条数）、清单
   chips（每条带 × 可逐网段撤回）与操作时间线。

## 关键正确性机制：路由代数 generation

`engine.route_generation` 是单调递增的代数，任何影响转发结果的操作（采纳/解除 GSHUT、
撤回/恢复备用通告、整批换单引发停收、手动恢复装表等）都会让它 +1。

- 每个试包在发出瞬间查询当时最优路由，并把当时的代数记录在包上；
- 回执返回时若包代数 ≠ 当前代数，标记为 **stale（旧路由作废的迟到回执）**，不能算通过；
- 同代数但回执晚于 1000ms 超时阈值到达，先判 **timeout**，回执到后改判 **late**，同样不算通过；
- 停线判定要求每个方向的**最新**记录同时满足：状态 `received`、包代数=当前代数、
  实收线路=`backup`。任一选路变化都会让受影响网段的历史结果作废，必须重测。

## 启动方式（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 只暴露网页的 8000/TCP（compose 已配健康检查 `/api/state`）；
- UDP 试包全部在容器内 `127.0.0.1` 闭环（4 个网段 receiver + 2 个路由器
  collector，端口 39000–39003、39100–39101），无需映射 UDP 端口；
- 镜像基于 `python:3.11-slim`，依赖按 `requirements.txt` 固定版本安装；
  新增功能只使用标准库 `ipaddress` 与既有 FastAPI，**没有新增依赖**。

### 不用 Docker 的本地运行方式（自测用）

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## 页面操作

1. **停线条件判定表（①）**：四个试包方向逐行显示最新包代数、状态与判定原因；
   顶部横幅仅在全部方向经备用线当前代数实收时显示"可以停主用线检修"；
2. **GSHUT 面板（②）**：对 PE-A / PE-B 分别采纳或解除降权通告；
3. **备用邻居前缀上限演练（③，新增）**：点 PE-A/PE-B 选择本端 PE → 设置前缀
   上限 → 可点"填入超限示例"或直接粘贴 IPv4 前缀 →「整批替换清单」；观察
   通告数/停收原因；停收后改清单降回上限以内，再点「手动恢复邻居」验证
   拒绝 / 整批装入与实际处理条数；上方两张邻居卡可快速对比两端状态；
4. **备用通告逐网段撤回/恢复（④）**：按 RIB 表项操作，与③清单同源，
   实时显示当前最优路由与"邻居停收中路径已撤"等有效状态；
5. **UDP 试包面板（⑤）**：仅列出 4 个有真实 UDP 接收端的业务方向，可单方向
   或全部试包，可设置回执延迟（0–30000ms）；
6. **逐包回执明细（⑥）**：每个包一行，显示发出线路、包代数/当前代数、状态
   （进行中/实收/超时/超时后迟到/旧路由作废/无有效路由）、RTT 与设定延迟。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/state` | 引擎 + 试包全量状态（页面每秒轮询）；`engine.neighbors` 含两端上限/清单/状态/停收原因/最近恢复，`engine.probe_directions` 为 4 个真实试包方向 |
| GET | `/api/readiness` | 停线判定 |
| POST | `/api/gshut` | `{router:"A"\|"B", enabled:bool}` 采纳/解除 GSHUT |
| POST | `/api/backup-route` | `{router, prefix, active:bool}` 逐网段撤回/恢复；同步更新该 PE 邻居清单与计数；prefix 可为清单内任意 IPv4 前缀 |
| POST | `/api/prefix-limit` | `{router, limit:0..10000}` 设置前缀上限并按当前清单立即计数评估 |
| POST | `/api/backup-prefixes` | `{router, prefixes:[...]}` 粘贴前缀整批替换清单；非法条目 400；返回 `count/stopped/neighbor` |
| POST | `/api/neighbor-recover` | `{router}` 手动恢复；返回 `recovered/loaded/count/limit/neighbor`，超限时 `recovered=false, loaded=0` |
| POST | `/api/probe` | `{router, prefix, reply_delay_ms}` 发真实 UDP 试包（仅 4 个对端业务网段） |

## 自测

```bash
# 原有 GSHUT / 撤回恢复 / 迟到与旧代数回执回归（标准库，自启 uvicorn :8011）
python3 tests/self_test.py

# 新增：前缀上限超限停收 / 粘性 / 拒绝恢复 / 整批装入 / 逐网段联动（自启 uvicorn :8012）
python3 tests/prefix_limit_test.py
```

两个脚本都只用标准库（启动 uvicorn 子进程 + HTTP 断言），可用
`BGP_DRILL_PORT` / `BGP_LIMIT_PORT` 覆盖端口。

### 实测结果（本环境 2026-12-03，Debian 12 / Python 3.11.2 + FastAPI 0.165.0）

- **`tests/self_test.py`：31 项断言全部通过**，原有场景无回归（基线四方向走
  primary；两端先后 GSHUT 后四方向经 backup 实收、`can_shut=True`；撤回/恢复
  备用通告 generation 3→4 与路由回落；1500ms 延迟包先 timeout 后改判 late；
  在途切换选路后回执判 stale；重测恢复放行）。
- **`tests/prefix_limit_test.py`：81 项断言全部通过**，覆盖：
  - 解析器单元：7 个混合 token（重复 + 主机位写法）规范化去重为 5 条；裸 IPv4
    按 /32 去重；非法串、`/33`、IPv6 入 `invalid`；
  - 初始策略：两端各 2 条、默认上限 2、`up`；非法前缀 / `/33` / IPv6 / 混贴
    非法条目均 400 且原清单不变；非法 PE 与负上限 422；
  - 超限停收：A 上限 3 + 5 条清单 → `stopped`，停收原因含 `5 > 3`，generation
    +1；A 两个固定方向最优回落 `primary`，backup 表项 `active=True` 但
    `effective=False`；仅备用的新增前缀 `best_link=None`；
  - 隔离与真实 UDP：PE-B 邻居全程 `up`，采纳 GSHUT 后 B 两方向真实 UDP 经
    `backup` 实收；PE-A 停收期间两方向真实 UDP 经剩余的 `primary` 实收；
  - 粘性：停收中清单降到 2 条（≤3）、上限调到 1 再调回 3、逐网段撤回/恢复，
    状态始终 `stopped`，最优路由不自动装回；
  - 恢复被拒：5>3 时恢复返回 `recovered=false, loaded=0`，页面数据
    `last_recovery` 记录被拒，继续停收；
  - 恢复成功：清单改为恰好 3 条（=上限）后手动恢复 → `recovered=True,
    loaded=3`，`last_recovery.loaded=3`；A 采纳 GSHUT 后两方向真实 UDP 经
    恢复的 backup 实收（RTT 亚毫秒级），被移除前缀的 backup 表项保持撤回；
  - 逐网段联动：撤回动态前缀 3→2、恢复 2→3（=上限不触发）；上限改 2 后
    3>2 自动停收；停收中撤回一条回到 2 仍粘性；手动恢复装入 2 条；再恢复
    该前缀使 3>2 再次自动停收；放宽上限后恢复闭环；
  - 首页 HTML 含新面板全部关键元素。
- **网页 DOM 交互冒烟（jsdom 24 + Node 22，桥接真实 :8000 后端）：26 项
  检查全部通过、页面无未捕获错误**：首屏渲染、PE 切换与上限框同步、示例填充、
  真实点击「设上限 / 整批替换 / 手动恢复 / chip × 撤回」走通
  超限停收 → 恢复被拒（装入 0）→ 降清单仍停收 → 恢复成功（装入 2）→
  逐网段撤回的完整页面流程，停收框/恢复框/chips/时间线/按钮禁用态均正确。
- **8000 端口实跑**：用 Dockerfile 中相同的命令
  `uvicorn app.main:app --host 0.0.0.0 --port 8000` 在宿主启动，curl 走完整
  处置流程结果与上述一致（首页 200、27KB；试包 `received/line=backup`）。
- **Compose 配置校验**：本环境没有 Docker daemon / `docker` CLI / 容器运行时
  且无 sudo，无法实际 `docker compose up --build`；已下载官方 Compose v2.32.4
  独立 CLI 执行 `docker compose config`，`docker-compose.yml` 解析与合并
  **退出码 0**（构建上下文、8000:8000 端口、健康检查均正确）；Dockerfile 未
  改动，新增模块位于 `app/` 内会被既有 `COPY app ./app` 带入，依赖无变化，
  容器启动命令已在宿主用同一固定版本依赖实测通过。

## 未完成 / 简化项

- 本环境**没有 Docker daemon**（无 docker/podman/containerd、无
  `/var/run/docker.sock`、无 sudo），因此 `docker compose up --build` 未在
  本机真正构建/启动容器；仅完成 Compose 配置校验与容器等价命令的宿主实测。
  在有 Docker 的机器上按文首命令即可启动；
- 网页交互用 jsdom + 真实后端做了 DOM 级冒烟，未在真实浏览器（Chrome 等）
  中人工点验样式与视觉；页面为原生 JS、无构建步骤；
- 这是**模拟的 BGP 演练**：RIB、local_pref、best-path、maximum-prefix 停收/
  恢复均为进程内确定性状态机，没有接真实 BGP 守护进程（FRR/BIRD 等），不会
  向真实网络发 BGP Update；"停收邻居"是本演练模型里的会话级撤回（剔除该邻居
  全部 backup 表项 + 粘性状态机），不模拟 BGP Notification、会话重建定时器等；
- 粘贴清单中的批量新增前缀没有对应的 UDP 接收端（仅 4 个既有业务网段可发
  真实试包）；这些前缀参与计数、RIB 与停收/装表，但不对其发 UDP；
- "链路"由 UDP 包上的标签与选路结果体现，没有用 network namespace/tc 造真实
  双链路，也不模拟丢包（除延迟超时外）、TCP 或数据面转发性能；
- 状态只保存在内存，重启即复位；没有鉴权，定位为本机/单机演练工具；
- 试包记录保留最近 200 条（页面展示最近 100 条）；邻居事件时间线保留最近
  20 条（接口返回最近 12 条）。
