"""FastAPI 入口：单路字幕勘误接口 + SQLite 更正回单。

启动：

    uvicorn app.main:app --host 0.0.0.0 --port 8000

或 ``docker compose up --build``，然后打开 http://localhost:8000/docs 演示。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from . import service
from .db import DB_PATH, init_db
from .schemas import (
    AdvanceRequest,
    AdvanceResponse,
    CorrectionRequest,
    CueCreate,
    CueOut,
    MaskResponse,
    Receipt,
    RecoverResponse,
    Screen,
    SeedResponse,
    SpeedChangeRecord,
    SpeedChangeRequest,
    SpeedChangeResponse,
    StateResponse,
    TimelineResponse,
)

API_DESCRIPTION = """
现场口译字幕勘误的单路接口：记录字幕条与播出时钟，控制遮屏/恢复/推进，
并为每次更正生成**更正回单**——列出被替换版本在播出时钟轴上**实际显示过的
左闭右开区间**（从未上屏则为空表）。

## 核心规则

- 每条字幕有编号、原文（第 0 版）和互不重叠的 `[start_ms, end_ms)` 毫秒区间。
- 播出时钟从 0 单调向前；`POST /api/clock/advance` 一次可越过多条字幕，
  被跨越的整段 `[旧时刻, 新时刻)` 视为一段播出时间。
- `POST /api/mask` 遮屏后时钟照走；`POST /api/recover` 恢复后按当前时刻显示
  命中的字幕最新版本。长遮屏只存起止区间，不逐毫秒记录。
- 推进 / 遮屏 / 恢复 / 更正 / 改速严格按 SQLite 落库顺序（全局 `seq`）生效；
  更正只影响落库之后的显示。
- 同一句改回旧词也算新一版（`version_no` 仍 +1，版本行不可变）。
- 更正与回单在同一事务保存；同一 `correction_no` 重报同一请求返回原回单
  （响应 `replayed=true`，并带 `X-Idempotent-Replay: 1` 头）；
  同号不同内容返回 409。
- **改速**：`POST /api/speed-change` body `{"ratio": 0.5}`（减半，演讲更快）
  或 `{"ratio": 2}`（加倍，演讲更慢）。以开始计算时的播出时钟 `base_ms` 为
  基准，每个晚于基准的起止时刻按 `new = base + floor((t-base)*ratio)` 变换，
  编号与文字版本照留；某条字幕未播部分被压成零长则整次退回（409，不留改动）。
  计算期间仍可推进 / 改词；落库前若时钟已推进或排期已变，改速返回 409 且
  期间已落库的操作照留（单独改词不影响改速生效）。改速后屏显、推进响应与
  新建字幕的区间一律按新排期；时间线与改速后新开的回单按实际播出时的排期
  认定上屏区间，历史回单快照原样可查。

## /docs 演示路径

A. 遮屏跨句与恢复后改词（既有剧本）：

1. `POST /api/demo/seed` 一键载入演示字幕；
2. `POST /api/clock/advance` `{"to_ms": 2000}`；
3. `POST /api/mask`；
4. `POST /api/clock/advance` `{"to_ms": 12000}`（遮屏跨越多句，看 crossed.visible）；
5. `POST /api/recover`（按 12000ms 命中字幕 3，错词“李教授”）；
6. `POST /api/clock/advance` `{"to_ms": 13000}`；
7. `POST /api/corrections` 更正号 `CORR-DEMO-001`、编号 `3`、
   新文本“下面有请王教授上台发言。”——回单区间应为 `[{"start_ms":12000,"end_ms":13000}]`；
8. 用同一更正号再发一次，验证返回原回单。

B. 改速后跨句（本次新增）：

1. 重新 `POST /api/demo/seed`；
2. `POST /api/clock/advance` `{"to_ms": 8000}`（到达 S2 尾 / S3 头）；
3. `POST /api/speed-change` `{"ratio": 0.5}`——S3 `[8000,14000)`→`[8000,11000)`、
   S4 `[14000,18000)`→`[11000,13000)`、S5 `[20000,24000)`→`[14000,16000)`；
4. `POST /api/clock/advance` `{"to_ms": 13000}`——按**新排期**一次跨过 S3、S4
   （`crossed` 区间分别为 `[8000,11000)`、`[11000,13000)`），即“改速后跨句”；
5. `POST /api/corrections` 对编号 `4` 改词（如 `CORR-SPEED-001`），
   回单区间应为新轴上的 `[{"start_ms":11000,"end_ms":13000}]`。

完整自动化核对见 `scripts/verify_http.py`（含改速、乐观冲突与改速后回单断言）。
"""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="单路字幕勘误接口 · Subtitle Erratum API",
    version="1.1.0",
    description=API_DESCRIPTION,
    lifespan=lifespan,
    contact={"name": "现场口译字幕勘误"},
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 导入即确保表存在，方便 TestClient / 直接 uvicorn 启动。
init_db()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs", status_code=307)


@app.get("/api/health", tags=["系统"], summary="健康检查（含 SQLite 可用性）")
def health() -> dict:
    from .db import connect

    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "storage": "sqlite", "db_path": DB_PATH}


@app.post(
    "/api/reset",
    tags=["演示与运维"],
    summary="清空全部数据并重建表（演示/自测用）",
)
def reset() -> dict:
    return service.reset_all()


@app.post(
    "/api/demo/seed",
    response_model=SeedResponse,
    tags=["演示与运维"],
    summary="一键载入 /docs 演示剧本（会先重置数据）",
)
def demo_seed() -> dict:
    return service.seed_demo()


# ---------------- 字幕条 ----------------


@app.post(
    "/api/cues",
    response_model=CueOut,
    status_code=201,
    tags=["字幕条"],
    summary="创建一条字幕（编号 + 原文 + 左闭右开毫秒区间）",
)
def create_cue(req: CueCreate) -> dict:
    return service.create_cue(req)


@app.get(
    "/api/cues",
    response_model=list[CueOut],
    tags=["字幕条"],
    summary="列出全部字幕及其版本（按区间起点排序）",
)
def list_cues() -> list[dict]:
    return service.list_cues()


@app.get(
    "/api/cues/{cue_no}",
    response_model=CueOut,
    tags=["字幕条"],
    summary="按编号查询单条字幕（含全部历史版本）",
)
def get_cue(cue_no: str) -> dict:
    return service.get_cue(cue_no)


# ---------------- 播出时钟与遮屏 ----------------


@app.post(
    "/api/clock/advance",
    response_model=AdvanceResponse,
    tags=["播出时钟"],
    summary="推进播出时钟到绝对时刻（可一次越过多句）",
)
def advance(req: AdvanceRequest) -> dict:
    return service.advance_clock(req.to_ms)


@app.post(
    "/api/mask",
    response_model=MaskResponse,
    tags=["遮屏控制"],
    summary="临时遮屏（时钟照走；重复调用为幂等 no-op）",
)
def mask() -> dict:
    return service.mask_screen()


@app.post(
    "/api/recover",
    response_model=RecoverResponse,
    tags=["遮屏控制"],
    summary="恢复显示：按当前时钟时刻给出应显示的字幕最新版本",
)
def recover() -> dict:
    return service.recover_screen()


@app.get(
    "/api/state",
    response_model=StateResponse,
    tags=["播出时钟"],
    summary="查询当前时钟、遮屏状态与当前屏幕内容",
)
def state() -> dict:
    return service.state_view()


@app.get(
    "/api/screen",
    response_model=Screen,
    tags=["播出时钟"],
    summary="当前屏幕快照（遮屏时 cue 为 null；按当前时刻命中最新版本）",
)
def screen() -> dict | None:
    return service.state_view()["screen"]


@app.get(
    "/api/timeline",
    response_model=TimelineResponse,
    tags=["播出时钟"],
    summary="重建到当前时刻的完整实际上屏时间轴（含遮屏/空档段；改速前后按各自排期纪元）",
)
def timeline() -> dict:
    return service.timeline_view()


# ---------------- 改速（语速倍率 / 排期缩放） ----------------


def change_speed(req: SpeedChangeRequest) -> dict:
    """改速：以计算开始时的播出时钟为基准缩放基准之后的全部排期端点。

    成功返回逐条端点映射与改速后的字幕列表；若计算期间时钟被推进或排期
    被改动，返回 409 且本次改速不落任何数据（期间已落库操作保留）；
    若某条字幕未播部分会缩成零长，同样 409 整次退回。
    """
    return service.change_speed(req.ratio)


# 主路径 + 若干直观别名，方便 /docs 与不同调用方接入；行为完全一致。
_SPEED_ROUTE_PATHS = (
    "/api/speed-change",
    "/api/speed",
    "/api/clock/speed-change",
    "/api/clock/speed",
)
for _path in _SPEED_ROUTE_PATHS:
    app.add_api_route(
        _path,
        change_speed,
        methods=["POST"],
        response_model=SpeedChangeResponse,
        tags=["改速与排期"],
        summary="改速：把基准之后的字幕/空档时长减半(ratio=0.5)或加倍(ratio=2)",
        description=(
            "以**开始计算时的播出时钟** `base_ms` 为基准，对当前排期中每个晚于基准的"
            "起止时刻执行 `new = base + floor((t-base)*ratio)`；编号与文字版本不变。"
            "落库前复查时钟与排期指纹：时钟已推进或排期已变 → 409 拒绝本次改速"
            "（期间已落库的推进/建条/改词照留）；单独改词不影响生效。"
            "变换后某条字幕未播部分为零长 → 409 整次退回。"
        ),
    )


@app.get(
    "/api/speed-changes",
    response_model=list[SpeedChangeRecord],
    tags=["改速与排期"],
    summary="列出全部改速记录（按落库顺序，含逐条旧→新端点）",
)
def list_speed_changes() -> list[dict]:
    return service.list_speed_changes()


# ---------------- 更正与回单 ----------------


@app.post(
    "/api/corrections",
    response_model=Receipt,
    status_code=201,
    tags=["勘误与回单"],
    summary="提交字幕勘误并返回更正回单（同更正号重报返回原回单）",
)
def create_correction(req: CorrectionRequest, response: Response) -> dict:
    receipt = service.create_correction(req)
    if receipt.get("replayed"):
        response.status_code = 200
        response.headers["X-Idempotent-Replay"] = "1"
    return receipt


@app.get(
    "/api/corrections",
    response_model=list[Receipt],
    tags=["勘误与回单"],
    summary="列出全部更正回单（按落库顺序）",
)
def list_corrections() -> list[dict]:
    return service.list_corrections()


@app.get(
    "/api/corrections/{correction_no}",
    response_model=Receipt,
    tags=["勘误与回单"],
    summary="按更正号取回已保存的原回单",
)
def get_correction(correction_no: str) -> dict:
    return service.get_correction(correction_no)
