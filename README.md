# 单路字幕勘误接口 · Subtitle Erratum API

现场口译发现字幕译错后，需要回答一个问题：**错词到底有没有上过屏、上了多久？**
本项目用 FastAPI 提供单路字幕勘误接口，用 SQLite 留存每条**更正回单**：
回单列出“被替换版本”在播出时钟轴上**实际显示过的左闭右开毫秒区间**；
从未显示过就返回空表。支持遮屏跨句、恢复后改词、版本追加（改回旧词也算新版）、
更正号幂等重报，并用 Docker Compose 一键启动、在 `/docs` 完成演示。

**v1.1 新增改速（语速倍率）**：演讲人比排练快/慢时，控场调用
`POST /api/speed-change`（`ratio=0.5` 减半 / `ratio=2` 加倍），以发起计算时的
播出时钟为基准，把基准之后每条字幕与空档的起止时刻按
`new = base + floor((t-base)*ratio)` 重映射；编号与文字版本不动，零长则整次退回。
改速采用“快照计算 + 落库前乐观复查”：计算期间推进抢先落库或排期变化都会拒绝
本次改速（409），已落库操作照留；单独改词不影响改速生效。改速后屏显/推进/新建
字幕按新排期，时间线与改速后新开的回单按**实际播出时的排期纪元**认定区间，
历史回单快照原样可查。

---

## 1. 需求与实现对照

| 题目要求 | 实现位置 / 行为 |
| --- | --- |
| FastAPI 单路字幕勘误接口 | `app/main.py`，13 个路由，全部带中文摘要与 OpenAPI 说明 |
| SQLite 留存更正回单 | `app/db.py` 建表；`correction` + `receipt_interval` 持久化回单与区间，`response_json` 保存原回单快照 |
| 每条字幕有编号、原文、`[start_ms,end_ms)` 毫秒区间，互不重叠 | `POST /api/cues`；Pydantic 校验 `end>start`，服务端拒绝区间重叠（409），端点相接（`[0,1000)` 与 `[1000,2000)`）允许 |
| 播出时钟从 0 往前推，可一次越过多句 | `POST /api/clock/advance {"to_ms": n}`，只许前进（回退 400）；响应 `crossed` 列出本次跨越的全部字幕及可见性 |
| 控场可临时遮屏，遮屏时钟照走 | `POST /api/mask` / `POST /api/recover`；遮屏不冻结时钟，推进照常 |
| 恢复时按当前时刻显示 | `recover` 响应与 `GET /api/state`、`GET /api/screen` 按 `start<=t<end` 命中唯一字幕的**最新版本**；遮屏时为 `null` |
| 改词只影响往后的显示 | 更正只追加新版本；时间线重建按事件顺序分段，更正边界之前仍归旧版本 |
| 同一句改回旧词也算新一版 | `cue_version` 只追加、`version_no` 单调 +1；文字与 v0 相同也生成新行（测试 `test_revert_to_old_text_creates_new_version`） |
| 回单列出被替换版本实际显示过的区间，没显示过给空表 | `app/timeline.py` 重建时间线并求交；空结果返回 `displayed_intervals: []` |
| 推进、遮屏、恢复、更正按落库顺序生效 | 所有写操作向 `op_event` 插入全局自增 `seq`，重建严格按 `seq` 重放；写事务串行化（进程锁 + `BEGIN IMMEDIATE`） |
| 改词和回单一起保存 | 更正、新版本、回单主表、区间表、操作日志在**同一个 SQLite 事务**提交 |
| 同一更正号重报原请求返回原回单 | `correction_no` 为主键幂等键：同号同内容返回落库快照（200 + `X-Idempotent-Replay: 1`，`replayed=true`）；同号不同内容 409 |
| 长时间遮屏无须逐毫秒记录 | 遮屏只存 `mask_interval` 的起止时钟（一行范围）；回单区间由范围求交得到 |
| Docker Compose 启动，在 /docs 演示遮屏跨句与恢复后改词 | `Dockerfile` + `docker-compose.yml`（命名卷持久化 + healthcheck）；`POST /api/demo/seed` 一键载入剧本；下文第 5 节给出 /docs 点击脚本；`scripts/verify_http.py` 自动核对 |
| 完工核对改动并自测 | `tests/`（42 项 pytest，含 28 项改速专项）、`scripts/verify_http.py`（79 项 HTTP 断言，含改速/竞态/改速后回单）、`scripts/selfcheck.sh` 一键跑全部；结果见第 7 节 |
| **改速：减半/加倍余下字幕与空档** | `app/speed.py` 纯公式；`POST /api/speed-change`（别名 `/api/speed`、`/api/clock/speed-change`、`/api/clock/speed`，字段兼容 `factor/scale/mode`）；`app/service.py::prepare_speed_change/apply_speed_change` |
| **以开始计算时的播出时钟为基准，逐点 `base+floor((t-base)*r)`** | `speed.map_point` 用 `Decimal`+`ROUND_FLOOR` 精确向下取整；`t<=base` 不动；演示基准 8000 减半：S3 `[8000,14000)`→`[8000,11000)`、S4→`[11000,13000)`、S5→`[14000,16000)`，空档同步缩放 |
| **字幕编号和文字版本照留** | 改速只 `UPDATE cue.start_ms/end_ms`；`cue_no`、`cue_version` 一行不动；响应回带完整 `cues` 与逐条 `changes` |
| **有字幕的未播部分缩成零长就整次退回** | `build_speed_plan` 校验变换后 `new_end>new_start`，否则抛 `SpeedCollapseError` → 409；计划阶段不写库，落库事务内失败也整体回滚（测试 `test_zero_length_collapse_rejects_whole_speed_over_http`） |
| **计算时仍可推进/改词；落库前时钟推进或排期变了就拒绝** | 两阶段：`prepare` 用一致读事务快照 `(clock, 排期指纹)` 且不持写锁；`apply` 在 `BEGIN IMMEDIATE` 内复查时钟与 `(cue_id,cue_no,start,end)` 指纹，不符 → 409 且本事务不写；推进/建条/改词已提交的操作照留 |
| **单独改词不影响改速生效** | 排期指纹只含字幕区间，不含 `cue_version`/更正；测试 `test_standalone_correction_between_prepare_and_apply_does_not_block_speed` |
| **改速后屏显/推进按新排期；新建字幕按播出时钟填起止** | `current_screen`、`_crossed_cues`、`create_cue` 重叠校验都读当前 `cue` 表（已更新为新区间）；测试覆盖改速后跨句与改速后建条 |
| **时间线与后续回单按实际播出排期认定；原回单原样可查** | 每次改速写 `op_event(kind='speed_change')`（detail 带完整新排期快照）与 `speed_change` 表；`timeline.walk_segments` 重放时按纪元维护每段 `intervals`，回单求交/时间线重建用“该段当时排期”；`correction.response_json` 快照永不重算 |
| **推进抢先落库自测 + 改速后回单自测** | `tests/test_speed.py`：`test_advance_racing_first_rejects_speed_but_keeps_the_advance`（确定性两阶段交错）、`test_receipt_opened_after_speed_uses_new_schedule_intervals` 等；HTTP 侧 `verify_http.py` 第 16–22 步与并发突发 |
| **沿用 SQLite 旧库与 Compose** | 新表 `speed_change` 全部 `CREATE TABLE IF NOT EXISTS`，无既有表列变更；已用 git HEAD 旧 schema 库实测平滑升级；compose/Dockerfile 不变，数据卷 `/data/subtitles.db` 沿用 |

---

## 2. 时间线与回单的语义模型（重要约定）

系统不逐毫秒录屏，而是用**事件 + 时钟轴区间**重建“实际显示过什么”：

1. **时钟轴**：整数毫秒，从 `0` 开始。每次 `advance(to_ms)` 把时钟从旧值移到绝对目标值，
   整段 `[旧值, 新值)` 就是本次推进覆盖的播出时间；相邻推进首尾相接，覆盖 `[0, 当前时钟)`。
   一次推进可以跨过任意多条字幕区间。
2. **事件序**：建条 / 推进 / 遮屏 / 恢复 / 更正都在落库时写入 `op_event.seq`，
   并盖上当时的时钟戳。重建时按 `seq` 重放：在应用当前事件的变更**之前**，
   先把 `[上一事件时钟戳, 本事件时钟戳)` 记为一个原始显示段，段内的遮屏状态与各句版本恒定。
   因此更正事件自身构成旧版本的结束边界——**改词只影响往后**。
3. **屏幕内容**：一个原始段若未遮屏，再与每条字幕的固定区间 `[start_ms,end_ms)` 求交
   （左闭右开，所以边界时刻归新句），命中的字幕取该段生效的版本。
4. **回单区间**：对本次更正所替换的版本 `V`，收集所有“未遮屏、命中该句、当时版本正是 V”
   的子区间，合并相交/相邻段后返回。被遮屏覆盖的部分、更正落库之后的部分、
   字幕区间之外的部分都不计入。
5. **同一时钟戳上的多个操作**按 `seq` 定先后；零长度段（同一毫秒内的连续操作）不产生时长。
   这与左闭右开约定一致：区间只统计有播出时长的覆盖段。
6. **改速与排期纪元（v1.1）**：改速不移动播出时钟，只重写基准 `B` 之后的排期端点。
   每次成功改速产生一个 `speed_change` 事件（`seq` 即纪元号），其 `detail.schedule`
   保存变换后的**完整排期快照**。事件重放时与版本一样维护一份随 `seq` 演进的
   “当前排期区间表”：`cue_create` 登记区间，`speed_change` 整表替换。
   于是每个原始显示段都携带着**它实际播出时生效的排期**：
   - 改速事件边界之前的段（时钟戳 ≤ `B`）仍与旧排期求交——历史时间线与
     改速前回单的认定不变；
   - 改速之后的段与新排期求交——改速后的屏显、推进 `crossed`、以及改速后
     新开回单的区间都落在新轴上；
   - 改速前已落库的更正回单是 `correction.response_json` 不可变快照，
     `GET /api/corrections/{no}` 永远返回原回单，不随排期重算。
   遮屏区间/事件时钟戳始终在同一条整数时钟轴上（锚点 `B` 不动），跨改速的
   连续遮屏仍合并为一段。

改速公式示例（演示剧本，基准 `B=8000`，比例 `0.5` 减半；`⌊·⌋` 为向下取整）：

```
旧排期(ms)：  S1 [0,4000)  S2 [4000,8000) │ S3 [8000,14000) │ S4 [14000,18000) │ gap [18000,20000) │ S5 [20000,24000)
基准 B=8000 ────────────────────────────────┘
新排期(ms)：  S1 [0,4000)  S2 [4000,8000) │ S3 [8000,11000) │ S4 [11000,13000) │ gap [13000,14000) │ S5 [14000,16000)
                         8000+⌊(t-8000)·0.5⌋：14000→11000，18000→13000，20000→14000，24000→16000
```

随后 `advance {"to_ms":13000}` 的 `crossed` 是 `S3 [8000,11000)` 与
`S4 [11000,13000)`——**改速后跨句**；此时对 S4 开更正，回单区间为
`[{"start_ms":11000,"end_ms":13000}]`（若先走到 12000 再改词，则为
`[{11000,12000}]`，后续 `[12000,13000)` 归新版本）。

示例（演示剧本，单位 ms）：

```
时钟轴  0        2000      4000     8000      12000   13000     14000  18000      20000    24000
       |-- S1 --+---- S1 尾 ----|-- S2 --|-- S3 头 --+-- S3 --+-- S3 --|-- S4 --|  gap  |-- S5 --|
操作   advance  ↑mask                              ↑recover  advance  correct
                 │←──────── 遮屏 [2000,12000) ────────→│← 实显 →│         CORR-001
                 │  遮屏跨句：S1尾/S2/S3头 全部不可见    │ [12000,13000) S3 v0 错词“李教授”在屏
```

于是对 `CORR-DEMO-001`（把 S3 的“李教授”改成“王教授”）的回单就是：

```json
"displayed_intervals": [{"start_ms": 12000, "end_ms": 13000}]
"displayed_total_ms": 1000
```

而遮屏期间跨过的 S3 段落 `[8000,12000)` 明确不计入——这正是“错词有没有上过屏”的答案。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、OpenAPI 中文文档、CORS、启动初始化
│   ├── service.py       # 业务操作、写事务、幂等回单、改速两阶段乐观提交、演示种子
│   ├── timeline.py      # 事件序重放、排期纪元感知的显示段重建、回单区间求交/合并
│   ├── speed.py         # 改速纯逻辑：Decimal 向下取整公式、计划构造、零长判定
│   ├── db.py            # SQLite schema（含 speed_change 纪元表）、连接、写锁、重置
│   ├── schemas.py       # Pydantic 请求/响应模型（含改速别名归一，带中文说明）
│   └── seed.py          # /docs 演示剧本（5 条字幕的固定时间轴）
├── tests/
│   ├── conftest.py      # 每测试独立 SQLite + TestClient
│   ├── test_api.py      # 14 个原有语义测试
│   └── test_speed.py    # 28 个改速专项测试（公式/跨句/竞态/零长/回单/迁移/并发）
├── scripts/
│   ├── verify_http.py   # 纯标准库 HTTP 端到端核对（79 项断言，容器验收用）
│   ├── demo.sh          # 等待服务并运行 verify_http.py
│   ├── selfcheck.sh     # pytest + 临时库起服务 + HTTP 核对，一键自检
│   └── run_local.sh     # 非 Docker 本地启动（优先 .venv）
├── Dockerfile           # python:3.12-slim +  pinned requirements + healthcheck
├── docker-compose.yml   # 单服务、8000 端口、命名卷 errata-data:/data
├── requirements.txt     # 运行时依赖（实测版本）
├── requirements-dev.txt  # 测试依赖
├── pyproject.toml       # pytest 配置
└── .dockerignore / .gitignore
```

---

## 4. 启动

### 方式 A：Docker Compose（题目要求，推荐）

```bash
cd /workspace
docker compose up --build
```

- 服务地址：<http://localhost:8000>
- **Swagger 演示文档：<http://localhost:8000/docs>**
- 健康检查：<http://localhost:8000/api/health>（Compose 自带 healthcheck）
- SQLite 数据文件在命名卷 `subtitle-errata-data` 内的 `/data/subtitles.db`，
  容器重建不丢回单；`POST /api/reset` 可清空重来。

容器起来后可运行自动核对（与第 5 节同一条剧本）：

```bash
bash scripts/demo.sh                 # 默认 http://127.0.0.1:8000
# 或
python3 scripts/verify_http.py --base-url http://localhost:8000
```

### 方式 B：本地 Python 运行

```bash
cd /workspace
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：bash scripts/run_local.sh
```

一键自检（自动跑 pytest，并在临时库上启动服务做 HTTP 核对；
端口默认由内核分配空闲端口，也可用 `SELFCHECK_PORT=8123 bash scripts/selfcheck.sh` 指定）：

```bash
bash scripts/selfcheck.sh
```

---

## 5. 在 `/docs` 演示：遮屏跨句、恢复后改词与改速后跨句

打开 <http://localhost:8000/docs>，按下面顺序操作（每个接口点 **Try it out**）。
演示剧本可先一键载入（等价于手工建 5 条字幕）：

**① `POST /api/demo/seed`** —— 重置并载入：

| 编号 | 原文 | 区间 ms |
| --- | --- | --- |
| 1 | 各位观众，晚上好，欢迎收看本次直播。 | `[0, 4000)` |
| 2 | 今天我们齐聚一堂，讨论气候变化应对。 | `[4000, 8000)` |
| 3 | 下面有请**李**教授上台发言。（错词：李→王） | `[8000, 14000)` |
| 4 | 感谢各位的关注，我们稍后继续。 | `[14000, 18000)` |
| 5 | 明天上午九点还有一场专家访谈。 | `[20000, 24000)` |

**② `POST /api/clock/advance`**，body `{"to_ms": 2000}`
→ 时钟到 2000；响应 `crossed` 显示 S1 在 `[0,2000)` 可见。

**③ `POST /api/mask`**
→ `changed=true, mask_start_ms=2000`，屏幕被遮。

**④ `POST /api/clock/advance`**，body `{"to_ms": 12000}`
→ 遮屏中一次跨过 S1 尾 `[2000,4000)`、S2 `[4000,8000)`、S3 头 `[8000,12000)`；
响应里三条 `crossed[].visible` 全为 `false`——**遮屏跨句**成立，时钟照走到 12000。

**⑤ `POST /api/recover`**
→ 按当前时刻 12000 命中 S3（`[8000,14000)` 左闭右开），
响应 `screen.cue` 为编号 `3`、`version_no=0`、文本含“李教授”——**恢复后按当前时刻显示**。

**⑥ `POST /api/clock/advance`**，body `{"to_ms": 13000}`
→ S3 错词版本在恢复后实际走过 `[12000,13000)`。

**⑦ `POST /api/corrections`**，body：

```json
{
  "correction_no": "CORR-DEMO-001",
  "cue_no": "3",
  "new_text": "下面有请王教授上台发言。"
}
```

返回 201，回单关键字段：

```json
{
  "correction_no": "CORR-DEMO-001",
  "replaced_version_no": 0,
  "replaced_text": "下面有请李教授上台发言。",
  "new_version_no": 1,
  "clock_ms_at_correction": 13000,
  "masked_at_correction": false,
  "displayed_intervals": [{"start_ms": 12000, "end_ms": 13000}],
  "displayed_total_ms": 1000,
  "replayed": false
}
```

结论：错词“李教授”在遮屏跨句期间（`[8000,12000)`）没有上屏；
恢复后到勘误前确实上屏了 `[12000,13000)` 共 1000ms——回单把它精确列出。

**⑧ 幂等重报**：在 `/docs` 用完全相同的 body 再发一次 `POST /api/corrections`
→ 返回 **200**，响应头 `X-Idempotent-Replay: 1`，body 中 `replayed=true`，
区间与原回单逐字段一致；`GET /api/corrections/CORR-DEMO-001` 仍取回落库的原回单。

**可继续演示的两个规则**（`scripts/verify_http.py` 已自动断言）：

- 再 `advance` 到 `14000`，然后用 `CORR-DEMO-002` 把 S3 文本**改回**“下面有请李教授上台发言。”
  → 新版本号是 **2**（不是复用 v0）；v1“王教授”的回单区间为 `[{13000,14000}]`。
- 在时钟 14000 对尚未开始的 S5（`[20000,24000)`）发 `CORR-EMPTY-001`
  → 回单 `displayed_intervals: []`（没显示过就给空表）。

等价 curl 序列见 `scripts/verify_http.py`（它会打印每一步的 ✅/❌ 与完整回单；
第 16–22 步就是下面的改速剧情与并发核对）。

### 5B. 改速后跨句（v1.1 新增，推荐在 `/docs` 亲手点一遍）

重新执行 **① `POST /api/demo/seed`** 回到干净剧本，然后：

**B1. `POST /api/clock/advance`**，body `{"to_ms": 8000}`
→ 时钟到 8000（S2 尾、S3 头的分界）；`crossed` 为 S1、S2。

**B2. `POST /api/speed-change`**，body：

```json
{ "ratio": 0.5 }
```

→ 返回 200，关键字段（本次实测）：

```json
{
  "applied": true, "ratio": 0.5, "mode": "half",
  "base_ms": 8000, "clock_ms": 8000, "seq": 7,
  "changed_cue_count": 3, "change_count": 5
}
```

`GET /api/cues` 可见新排期（编号/版本/文字不变）：

| 编号 | 改速前 | 改速后（减半） |
| --- | --- | --- |
| 1 | `[0,4000)` | `[0,4000)`（早于基准，不动） |
| 2 | `[4000,8000)` | `[4000,8000)`（端点恰为基准，不动） |
| 3 | `[8000,14000)` | `[8000,11000)` |
| 4 | `[14000,18000)` | `[11000,13000)` |
| 5 | `[20000,24000)` | `[14000,16000)`（中间空档 `[18000,20000)`→`[13000,14000)`） |

> 演讲变慢时把 `ratio` 换成 `2` 即可加倍（同一公式）；也可发 `{"mode":"double"}`
> 或别名路径 `/api/speed`、`/api/clock/speed`、`/api/clock/speed-change`，
> 字段名 `factor`/`scale`/`speed_ratio` 均兼容。

**B3. `POST /api/clock/advance`**，body `{"to_ms": 13000}`
→ 响应 `crossed` 按**新排期**一次跨过两句（这就是“改速后跨句”）：

```json
[
  {"cue_no": "3", "start_ms": 8000,  "end_ms": 11000, "overlap_start_ms": 8000,  "overlap_end_ms": 11000, "version_no": 0, "visible": true},
  {"cue_no": "4", "start_ms": 11000, "end_ms": 13000, "overlap_start_ms": 11000, "overlap_end_ms": 13000, "version_no": 0, "visible": true}
]
```

**B4. `POST /api/corrections`**，body：

```json
{
  "correction_no": "CORR-SPEED-001",
  "cue_no": "4",
  "new_text": "感谢各位的关注，我们改速后继续。"
}
```

→ 回单区间按**改速后的排期纪元**认定：

```json
"displayed_intervals": [{"start_ms": 11000, "end_ms": 13000}],
"displayed_total_ms": 2000,
"clock_ms_at_correction": 13000
```

**B5. 核对历史不被改写**：若先按 5A 走过 `CORR-DEMO-001` 再在时钟 14000 改速，
`GET /api/corrections/CORR-DEMO-001` 仍是 `[{"start_ms":12000,"end_ms":13000}]`；
`GET /api/timeline` 则同时包含旧纪元的 S3 v0 `[12000,13000)`、遮屏段
`[2000,12000)` 与新纪元的 S4 `[14000,16000)`、空档 `[16000,17000)`、S5
`[17000,19000)`（`scripts/verify_http.py` 第 16–21 步在同一库上自动断言这一剧情）。

**B6. 冲突规则（可由自动化测试稳定复现）**：改速在服务端分“快照计算 / 乐观落库”
两步，两步之间不持写锁。若计划算好后、落库前 `advance` 抢先把时钟从基准推走，
或新增/改速了排期，`POST /api/speed-change` 返回 **409** 且本次改速不留任何
数据，抢先落库的推进/建条/改词照留；对同一计划在 `tests/test_speed.py` 中
有确定性交错测试 `test_advance_racing_first_rejects_speed_but_keeps_the_advance`。
若冲突只来自**单独改词**（追加版本、不动区间），改速照常生效。

---

## 6. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 307 跳转 `/docs` |
| GET | `/api/health` | 健康检查 + SQLite 路径 |
| POST | `/api/reset` | 清空数据重建表（演示/自测） |
| POST | `/api/demo/seed` | 重置并载入第 5 节演示剧本 |
| POST | `/api/cues` | 建字幕（`cue_no?`、`text`、`start_ms`、`end_ms`） |
| GET | `/api/cues` | 字幕列表（含当前版本） |
| GET | `/api/cues/{cue_no}` | 单条字幕 + 全部版本 |
| POST | `/api/clock/advance` | 推进时钟到 `to_ms`（绝对、单调） |
| POST | `/api/mask` | 遮屏（重复调用幂等 no-op） |
| POST | `/api/recover` | 恢复并返回当前屏幕 |
| GET | `/api/state` | 时钟 / 遮屏 / 未闭合遮屏区间 / 当前屏幕 |
| GET | `/api/screen` | 当前屏幕快照（`Screen`） |
| GET | `/api/timeline` | 重建到当前时刻的完整上屏时间轴（cue/masked/gap 片段；改速前后按各自排期纪元） |
| POST | `/api/speed-change` | **改速**：`{"ratio":0.5}` 减半 / `{"ratio":2}` 加倍（别名 `/api/speed`、`/api/clock/speed-change`、`/api/clock/speed`；兼容 `factor/scale/speed_ratio/mode`） |
| GET | `/api/speed-changes` | 全部改速记录（按落库顺序，含逐条旧→新端点与基准） |
| POST | `/api/corrections` | 提交勘误，返回回单（同号重报返回原回单） |
| GET | `/api/corrections` | 全部回单（按落库顺序） |
| GET | `/api/corrections/{correction_no}` | 按更正号取原回单 |

错误约定：参数非法 422；区间重叠/编号重复/更正号复用冲突 409；
**改速时零长字幕整次退回、或落库前发现时钟已推进/排期已变（乐观冲突）均为 409**；
字幕或更正号不存在 404；时钟回退 400。错误体为 `{"detail": ...}`（中文说明）。

---

## 7. 实测结果（本次完工核对）

在本工作沙箱（Linux x86_64，Python 3.11 系统解释器 + 用 uv 安装的
CPython 3.12.16 `.venv`，FastAPI 0.165.0 / Pydantic 2.14.4 / Uvicorn 0.55.0 /
pytest 9.2.0 / httpx，SQLite 随 Python 内置；沙箱无 Docker 守护进程与 docker CLI）
中实际执行：

1. **全量语义测试**：`.venv/bin/pytest -q`
   → **`42 passed`**（原 14 项 + 新增 `tests/test_speed.py` 28 项），
   连跑多遍稳定。原 14 项全部保持通过（时间线重构为“按纪元携带区间”后无回归）。
   新增覆盖：公式锚点/Decimal 取整/零长判定（含横跨基准字幕的未播尾部归零）、
   基准 8000 减半与加倍的完整端点表、
   改速后跨句 `crossed`、改速后回单 `[{11000,12000}]`/`[{11000,13000}]`、
   改速后新建字幕按新轴与重叠 409、零长整次退回 409 且无落库、
   **确定性“推进抢先落库”竞态**（prepare→`advance_clock` 提交→apply 409，
   时钟 10000 与旧排期均保留，随后以新基准 10000 重发改速成功）、
   计算窗口内单独改词不阻断改速（三版本齐全）、计算窗口内建条导致排期变化 → 409、
   6 改速 + 6 推进线程并发突发无 5xx 且排期不变量成立、
   改速后原回单快照不变且时间线保留旧纪元片段、SQLite 文件持久化与
   `/api/speed-changes`、4 条路由 × 多组字段别名参数化、OpenAPI 含全部新路径。
2. **HTTP 端到端核对**：uvicorn 起 `app.main:app`（临时库）后运行
   `.venv/bin/python scripts/verify_http.py`（脚本本身仅标准库，系统 Python 3.11 亦可）
   → **通过 79 项，失败 0 项**。在原 49 项剧情之后，同一数据库继续自动核对
   第 16–22 步：基准 14000 减半的逐条映射（S4→`[14000,16000)`、
   S5→`[17000,19000)`、空档同步）、改速后推进 14000→19000 跨 S4/S5 且
   S5 命中改速前生成的 v1、两张改速后回单 `[{14000,16000}]` 与 `[{17000,19000}]`、
   三张旧回单逐字段不变、时间线跨纪元片段齐全、4+4 并发突发只出现 200/409 且
   改速历史条数与成功数一致。
3. **一键自检**：`bash scripts/selfcheck.sh`（端口默认自动选择空闲端口；
   本次实测自动选到 38495）→ pytest **42 passed** + 临时库服务上 **79 项断言全过**，
   输出 `SELFCHECK OK`。（早前手工起在 8123 的旧代码测试服务因本沙箱禁止向进程
   发信号而无法回收，故脚本改为自动选端口规避撞端口；正式环境脚本 EXIT trap
   会正常清理自启服务，也可用 `SELFCHECK_PORT=8123` 指定。）
4. **`/docs` 手工剧情实测**：按第 5B 节 curl 序列在 8132 端口实测
   seed→advance 8000（crossed `['1','2']`）→`POST /api/speed-change {"ratio":0.5}`
   （200，`base_ms=8000, seq=7, changed_cue_count=3`，五条区间与上表一致）
   →advance 13000（crossed S3 `[8000,11000)`、S4 `[11000,13000)` 均可见）
   →CORR-SPEED-001 回单 `[{"start_ms":11000,"end_ms":13000}] / 2000ms`。
5. **旧 SQLite 库兼容**：用 git HEAD 旧版 `app/db.py` 的 `SCHEMA_SQL`
   在 `/tmp` 构造旧 schema 库（含旧回单 `CORR-OLD` 与完整事件），
   新代码 `init_db()` 自动补建 `speed_change` 表；旧回单读出仍为
   `[{12000,13000}]`，在旧时钟 13000 上改速成功（S3 尾 14000→13500），
   版本 `[0,1]` 保留，时间线重放正常。
6. **文档面**：`GET /docs` 返回 Swagger UI（含中文标题与改速章节说明）；
   `/openapi.json` 含全部 18 个路径（原 13 + 改速 5 个）与新模型中文字段说明；
   `GET /` 307 → `/docs`；pytest 中有对应断言。
7. **Compose 校验**：下载 Docker Compose v2.32.4 独立插件执行
   `docker-compose -f docker-compose.yml config` → **rc=0**，
   渲染出端口 `8000:8000`、`DB_PATH=/data/subtitles.db`、
   卷 `subtitle-errata-data:/data`、healthcheck 等，YAML 与编排字段合法
   （另用 PyYAML 解析同样通过）。

> 说明：本构建沙箱内**没有 Docker 守护进程，也没有 docker CLI**（无 root/sudo，
> 且沙箱禁止向后台进程发信号），因此未能在本机实际 `docker compose build/up`。
> Dockerfile 使用官方 `python:3.12-slim`，`requirements.txt` 锁定版本与上面本地
> 实测环境一致（uv 已在 CPython 3.12 x86_64 上安装同一组版本），构建步骤为标准的
> `pip install -r requirements.txt` + 拷贝 `app/`（改速逻辑全部在 `app/` 内，
> 无新增第三方依赖）。在任何装有 Docker Compose 的环境执行
> `docker compose up --build` 即可启动，随后 `bash scripts/demo.sh`
> 可复现全部 79 项 HTTP 核对；`bash scripts/selfcheck.sh` 复现 42 项 pytest。

---

## 8. 设计取舍与余项

- **时间语义是区间重建而非逐毫秒埋点**：题目明确“长时间遮屏无须逐毫秒记录”，
  本实现把每次推进覆盖的 `[旧,新)` 作为播出段，结合事件序与遮屏范围求交，
  既满足回单区间精确性，又只存范围行。若后续需要真实墙钟时长（操作者实际点击间隔），
  可在事件表加 `wall_ts`，与播出时钟轴解耦。
- **改速是“排期纪元 + 事件重放”而非就地覆盖历史**：改速只更新 `cue` 表当前区间
  （屏显/推进/建条立即按新排期），同时在 `speed_change` 事件 detail 中保存完整
  新排期快照；时间线与回单重放按 `seq` 维护每段当时的区间表，因此一次改速前后
  的实际上屏区间各归其纪元，历史回单快照永不重算。代价是 `timeline.walk_segments`
  多维护一份区间状态（纯内存、随事件数线性）。若以后要支持“改速回退/多次改速”
  的任意组合，现有纪元链已能逐次重放；只需新增对应事件与校验。
- **乐观冲突用“时钟 + 排期指纹”双条件**：改速计划在不持写锁的快照阶段计算，
  落库时在 `BEGIN IMMEDIATE` 内复查，因此“计算期间推进抢先落库”可被确定性拒绝
  （409），且不会误伤只追加版本的单独改词。指纹是 `(cue_id,cue_no,start,end)`
  有序列表；若未来允许删除字幕或调整编号，指纹天然覆盖（集合/顺序变化即冲突）。
  当前 HTTP 单次请求的计算窗口很短，确定性竞态由服务层两阶段测试固化；
  真实多请求并发由线程突发测试与 HTTP 第 22 步兜底。
- **取整用 Decimal 精确 floor**：倍率以十进制文本解析（`0.5`/`2` 本身精确），
  避免浮点误差把恰好整数的映射少 1ms；公式对任意正倍率成立，接口未限制只能
  0.5/2（文档与演示聚焦减半/加倍，别名 `mode` 也只映射这两档）。
- **单频道、单进程、SQLite**：与“单路字幕”定位匹配；写事务用进程锁 +
  `BEGIN IMMEDIATE` 串行化，改速的乐观复查在同一写事务内完成。Compose 默认
  单 worker；如需多副本需换用外部数据库并以数据库序列/乐观版本保证顺序。
- **无鉴权**：定位为控场内网演示/工具接口；若上生产需加控场登录与操作审计
  （改速属于影响全场时间轴的操作，建议加权限与二次确认）。
- **更正载荷为整句新文本**：模型以“版本”为单位（同句任意修改都产生新版本），
  自然支持“改回旧词也算新版”；如需词级 find/replace，可在请求层加补丁字段，
  版本机制与回单算法无需改动。
- **未在本沙箱实际构建镜像**：环境无 Docker 守护进程/CLI（无 root），已用
  Compose v2.32.4 插件 `config` 校验编排、用 CPython 3.12 venv 跑通全部测试与
  HTTP 核对、并用旧 schema 库验证升级；在有 Docker 的环境执行
  `docker compose up --build && bash scripts/demo.sh` 即可做容器验收。
- 运行期数据库与 `.venv/` 已在 `.gitignore` / `.dockerignore` 中排除；
  仓库交付物为源码、测试、脚本、Dockerfile 与 compose 文件。
