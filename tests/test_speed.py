"""改速（speed-change）专项自测。

覆盖任务要求：

* 以开始计算时的播出时钟为基准，``new = base + floor((t-base)*ratio)``；
* 减半 / 加倍后字幕端点（含空档）按新排期生效，编号与文字版本照留；
* 未播字幕缩成零长 → 整次退回（409，无任何落库）；
* 两阶段乐观协议：计算期间推进抢先落库 → 改速 409 且推进保留；
  计算期间单独改词 / 建条的不同后果（改词不影响，排期变化拒绝）；
* 改速后屏显、推进响应、新建字幕按新排期；
* 时间线与改速后新开的回单按实际播出时的排期认定区间；
  改速前的原回单快照原样可查；
* 路由别名 / 请求字段别名 / mode 归一 / 参数 422；
* SQLite 持久化与并发突发下的一致性。
"""
from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from app import service, speed as speed_mod
from app.schemas import CorrectionRequest, CueCreate


def seed_demo(client) -> dict:
    r = client.post("/api/demo/seed")
    assert r.status_code == 200, r.text
    return r.json()


def cue_map(client) -> dict[str, dict]:
    return {c["cue_no"]: c for c in client.get("/api/cues").json()}


# ---------------------------------------------------------------- 纯公式


def test_formula_anchor_floor_and_past_points_unchanged():
    from decimal import Decimal

    f = lambda t, r="0.5", b=8000: speed_mod.map_point(b, t, Decimal(r))  # noqa: E731

    # 基准点本身锚定不动；早于基准的时刻（已播出边界）原样保留
    assert f(8000) == 8000
    assert f(4000) == 4000
    assert f(0) == 0
    # 晚于基准：距离减半并向下取整
    assert f(14000) == 11000          # 8000 + floor(6000*0.5)
    assert f(24000) == 16000          # 8000 + floor(16000*0.5)
    assert speed_mod.map_point(1000, 1003, Decimal("0.5")) == 1001  # floor(1.5)=1
    # 加倍
    assert speed_mod.map_point(8000, 14000, Decimal("2")) == 20000
    # 浮点“恰好整数”场景由 Decimal 精确处理
    assert speed_mod.map_point(0, 30, Decimal("0.1")) == 3


def test_build_plan_demo_halve_numbers():
    cues = [
        {"cue_id": 1, "cue_no": "1", "start_ms": 0, "end_ms": 4000},
        {"cue_id": 2, "cue_no": "2", "start_ms": 4000, "end_ms": 8000},
        {"cue_id": 3, "cue_no": "3", "start_ms": 8000, "end_ms": 14000},
        {"cue_id": 4, "cue_no": "4", "start_ms": 14000, "end_ms": 18000},
        {"cue_id": 5, "cue_no": "5", "start_ms": 20000, "end_ms": 24000},
    ]
    plan = speed_mod.build_speed_plan(8000, 0.5, cues)
    got = {c["cue_no"]: (c["new_start_ms"], c["new_end_ms"]) for c in plan["changes"]}
    assert got == {
        "1": (0, 4000),
        "2": (4000, 8000),
        "3": (8000, 11000),
        "4": (11000, 13000),
        "5": (14000, 16000),
    }
    assert plan["ratio_text"] == "0.5" and plan["mode"] == "half"


def test_build_plan_collapse_raises():
    # 基准 0、倍率 0.5：[2,3) 的两个端点分别映到 1 和 1 → 零长
    with pytest.raises(speed_mod.SpeedCollapseError):
        speed_mod.build_speed_plan(
            0, 0.5, [{"cue_id": 1, "cue_no": "Z", "start_ms": 2, "end_ms": 3}]
        )
    # 基准恰在字幕起点、剩余 1ms 减半后归零
    with pytest.raises(speed_mod.SpeedCollapseError):
        speed_mod.build_speed_plan(
            5000, 0.5, [{"cue_id": 1, "cue_no": "Z", "start_ms": 5000, "end_ms": 5001}]
        )


# ---------------------------------------------------------------- HTTP 主流程


def test_halve_at_boundary_maps_future_schedule_and_keeps_versions(client):
    seed_demo(client)
    assert client.post("/api/clock/advance", json={"to_ms": 8000}).status_code == 200

    r = client.post("/api/speed-change", json={"ratio": 0.5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["applied"] is True and body["changed"] is True
    assert body["ratio"] == 0.5 and body["factor"] == 0.5 and body["scale"] == 0.5
    assert body["mode"] == "half"
    assert body["base_ms"] == 8000 and body["base_clock_ms"] == 8000
    assert body["clock_ms"] == 8000  # 改速不移动播出时钟
    assert body["schedule_epoch_seq"] == body["seq"]
    assert body["change_count"] == 5
    assert body["changed_cue_count"] == 3  # S3 尾、S4、S5；S1/S2 不晚于基准

    by = cue_map(client)
    assert (by["1"]["start_ms"], by["1"]["end_ms"]) == (0, 4000)
    assert (by["2"]["start_ms"], by["2"]["end_ms"]) == (4000, 8000)
    assert (by["3"]["start_ms"], by["3"]["end_ms"]) == (8000, 11000)
    assert (by["4"]["start_ms"], by["4"]["end_ms"]) == (11000, 13000)
    assert (by["5"]["start_ms"], by["5"]["end_ms"]) == (14000, 16000)

    # 编号与文字版本照留
    assert by["3"]["current_version_no"] == 0
    assert "李教授" in by["3"]["current_text"]
    assert [v["version_no"] for v in by["3"]["versions"]] == [0]

    # 基准时刻屏显按新排期命中 S3
    state = client.get("/api/state").json()
    assert state["clock_ms"] == 8000 and state["masked"] is False
    assert state["screen"]["cue"]["cue_no"] == "3"
    assert state["screen"]["cue"]["end_ms"] == 11000


def test_double_at_boundary_expands_future_schedule(client):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})
    r = client.post("/api/speed-change", json={"factor": 2, "mode": "double"})
    assert r.status_code == 200, r.text
    assert r.json()["ratio"] == 2.0
    by = cue_map(client)
    assert (by["3"]["start_ms"], by["3"]["end_ms"]) == (8000, 20000)
    assert (by["4"]["start_ms"], by["4"]["end_ms"]) == (20000, 28000)
    assert (by["5"]["start_ms"], by["5"]["end_ms"]) == (32000, 40000)
    # S3/S4 原本端点相接 → 变换后仍相接；S4/S5 之间原有 2000ms 空档，
    # 加倍后空档变为 4000ms（[28000,32000)），故不相接但不重叠。
    assert by["3"]["end_ms"] == by["4"]["start_ms"] == 20000
    assert by["4"]["end_ms"] < by["5"]["start_ms"]
    assert by["5"]["start_ms"] - by["4"]["end_ms"] == 4000


def test_speed_then_advance_crosses_sentences_on_new_schedule(client):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})
    client.post("/api/speed-change", json={"ratio": 0.5})

    # 推进到 12000：按新排期一次跨过 S3 全部与 S4 头部
    r = client.post("/api/clock/advance", json={"to_ms": 12000})
    assert r.status_code == 200, r.text
    adv = r.json()
    assert adv["clock_ms"] == 12000 and adv["previous_clock_ms"] == 8000
    assert [c["cue_no"] for c in adv["crossed"]] == ["3", "4"]
    c3, c4 = adv["crossed"]
    assert (c3["start_ms"], c3["end_ms"], c3["overlap_start_ms"], c3["overlap_end_ms"]) == (
        8000, 11000, 8000, 11000
    )
    assert (c4["start_ms"], c4["end_ms"], c4["overlap_start_ms"], c4["overlap_end_ms"]) == (
        11000, 13000, 11000, 12000
    )
    assert all(c["visible"] is True and c["version_no"] == 0 for c in adv["crossed"])

    # 当前时刻 12000 落在新 S4 [11000,13000) 内部 → 屏显 S4 v0
    screen = client.get("/api/screen").json()
    assert screen["cue"] is not None
    assert screen["cue"]["cue_no"] == "4"
    assert screen["cue"]["start_ms"] == 11000 and screen["cue"]["end_ms"] == 13000

    # 继续推进到 13000（S4 右端点，左闭右开边界归空档/S5 侧）
    r2 = client.post("/api/clock/advance", json={"to_ms": 13000})
    assert r2.status_code == 200
    c4_tail = next(c for c in r2.json()["crossed"] if c["cue_no"] == "4")
    assert (c4_tail["overlap_start_ms"], c4_tail["overlap_end_ms"]) == (12000, 13000)
    assert client.get("/api/screen").json()["cue"] is None  # 13000 是 S4 结束/空档起点


def test_receipt_opened_after_speed_uses_new_schedule_intervals(client):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})
    client.post("/api/speed-change", json={"ratio": 0.5})
    # 走到新 S4 内部 12000：S4 v0 在新轴上已实际显示 [11000,12000)
    client.post("/api/clock/advance", json={"to_ms": 12000})

    # 改速后对 S4 开回单
    r = client.post(
        "/api/corrections",
        json={
            "correction_no": "CORR-SPEED-001",
            "cue_no": "4",
            "new_text": "感谢各位的关注，我们改速后继续。",
        },
    )
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["replaced_version_no"] == 0
    assert receipt["clock_ms_at_correction"] == 12000
    assert receipt["displayed_intervals"] == [{"start_ms": 11000, "end_ms": 12000}]
    assert receipt["displayed_total_ms"] == 1000

    # 改词只影响往后：再推进 [12000,13000)，S4 跨越段已是 v1 新文本
    adv = client.post("/api/clock/advance", json={"to_ms": 13000}).json()
    c4 = next(c for c in adv["crossed"] if c["cue_no"] == "4")
    assert c4["version_no"] == 1 and "改速后继续" in c4["text"]
    assert (c4["overlap_start_ms"], c4["overlap_end_ms"]) == (12000, 13000)

    # 时间线同时保留旧纪元 S1/S2 段与新纪元 S3/S4 两个版本段
    pieces = client.get("/api/timeline").json()["pieces"]
    assert any(
        p["kind"] == "cue" and p["cue_no"] == "2" and p["start_ms"] == 4000 and p["end_ms"] == 8000
        for p in pieces
    )
    assert any(
        p["kind"] == "cue" and p["cue_no"] == "3" and p["version_no"] == 0
        and p["start_ms"] == 8000 and p["end_ms"] == 11000 for p in pieces
    )
    assert any(
        p["kind"] == "cue" and p["cue_no"] == "4" and p["version_no"] == 0
        and p["start_ms"] == 11000 and p["end_ms"] == 12000 for p in pieces
    )
    assert any(
        p["kind"] == "cue" and p["cue_no"] == "4" and p["version_no"] == 1
        and p["start_ms"] == 12000 and p["end_ms"] == 13000 for p in pieces
    )
    cue4 = client.get("/api/cues/4").json()
    assert cue4["current_version_no"] == 1


def test_new_cue_created_after_speed_fills_intervals_on_new_axis(client):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})
    client.post("/api/speed-change", json={"ratio": 0.5})

    # 新排期空档恰为 [13000,14000)（S4 止 13000，S5 起 14000）
    r = client.post(
        "/api/cues",
        json={"cue_no": "6", "text": "改速后现场新增的一句", "start_ms": 13000, "end_ms": 14000},
    )
    assert r.status_code == 201, r.text
    # 与新 S3 [8000,11000) 重叠 → 409（排期约束按新表执行）
    overlap = client.post(
        "/api/cues",
        json={"cue_no": "7", "text": "重叠句", "start_ms": 10000, "end_ms": 10500},
    )
    assert overlap.status_code == 409

    adv = client.post("/api/clock/advance", json={"to_ms": 13500}).json()
    assert [c["cue_no"] for c in adv["crossed"]][-1] == "6"
    assert client.get("/api/state").json()["screen"]["cue"]["cue_no"] == "6"


# ---------------------------------------------------------------- 零长退回


def test_zero_length_collapse_rejects_whole_speed_over_http(client):
    r = client.post(
        "/api/cues", json={"cue_no": "Z", "text": "太短的一句", "start_ms": 2, "end_ms": 3}
    )
    assert r.status_code == 201, r.text

    r = client.post("/api/speed-change", json={"ratio": 0.5})
    assert r.status_code == 409
    assert "零长" in r.json()["detail"]

    # 整次退回：无改速记录、无事件、字幕区间原样
    assert client.get("/api/speed-changes").json() == []
    z = client.get("/api/cues/Z").json()
    assert (z["start_ms"], z["end_ms"]) == (2, 3)
    from app.db import DB_PATH

    conn = sqlite3.connect(DB_PATH)
    try:
        assert conn.execute("SELECT COUNT(*) FROM speed_change").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM op_event WHERE kind='speed_change'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_straddling_cue_remaining_tail_collapse_rolls_back(client):
    """字幕横跨基准：已播头部保留，但仅剩 1ms 尾部减半后归零 → 整次退回。"""
    client.post(
        "/api/cues",
        json={"cue_no": "T", "text": "长句只剩尾巴", "start_ms": 0, "end_ms": 100},
    )
    # 时钟走到 99：T 的 [0,99) 已播出，未播尾部为 [99,100)（1ms）
    adv = client.post("/api/clock/advance", json={"to_ms": 99})
    assert adv.status_code == 200
    assert client.get("/api/state").json()["screen"]["cue"]["cue_no"] == "T"

    r = client.post("/api/speed-change", json={"ratio": 0.5})
    assert r.status_code == 409
    assert "零长" in r.json()["detail"]
    assert client.get("/api/speed-changes").json() == []
    t = client.get("/api/cues/T").json()
    assert (t["start_ms"], t["end_ms"]) == (0, 100)  # 原排期未动

    # 纯函数对照：横跨基准时尾长 1（end=100）减半归零 → 拒绝；
    # 尾长 3（end=102）减半后 floor(3*0.5)=1，尾部保留 1ms（新终点 100 > 基准 99）→ 成立。
    with pytest.raises(speed_mod.SpeedCollapseError):
        speed_mod.build_speed_plan(
            99, 0.5,
            [{"cue_id": 1, "cue_no": "T1", "start_ms": 0, "end_ms": 100}],
        )
    ok = speed_mod.build_speed_plan(
        99, 0.5,
        [{"cue_id": 1, "cue_no": "T3", "start_ms": 0, "end_ms": 102}],
    )
    t3 = next(c for c in ok["changes"] if c["cue_no"] == "T3")
    assert (t3["new_start_ms"], t3["new_end_ms"]) == (0, 100)  # 未播尾 [99,100) 长 1


# ---------------------------------------------------------------- 乐观并发


def test_advance_racing_first_rejects_speed_but_keeps_the_advance(client):
    """确定性复现“推进抢先落库”：计划算好后、落库前，推进先提交。"""
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})

    plan = service.prepare_speed_change(0.5)
    assert plan["base_ms"] == 8000

    # 竞争操作：推进 8000 -> 10000 抢先在独立写事务落库（旧排期）
    raced = service.advance_clock(10000)
    assert raced["clock_ms"] == 10000
    assert [c["cue_no"] for c in raced["crossed"]] == ["3"]
    assert raced["crossed"][0]["overlap_start_ms"] == 8000
    assert raced["crossed"][0]["overlap_end_ms"] == 10000

    # 改速落库复查发现时钟已推进 → 409，且本事务不写任何改速数据
    with pytest.raises(HTTPException) as excinfo:
        service.apply_speed_change(plan)
    assert excinfo.value.status_code == 409
    assert "时钟已推进" in excinfo.value.detail

    assert service.list_speed_changes() == []
    by = cue_map(client)
    # 排期仍是旧的
    assert (by["3"]["start_ms"], by["3"]["end_ms"]) == (8000, 14000)
    assert (by["4"]["start_ms"], by["4"]["end_ms"]) == (14000, 18000)
    # 抢先的推进照留
    state = client.get("/api/state").json()
    assert state["clock_ms"] == 10000

    # 系统可用：基于当前时钟 10000 重新发起改速可以成功（基准随之更新）
    r = client.post("/api/speed-change", json={"ratio": 0.5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["base_ms"] == 10000
    by2 = {c["cue_no"]: c for c in body["cues"]}
    assert (by2["3"]["start_ms"], by2["3"]["end_ms"]) == (8000, 12000)
    assert (by2["4"]["start_ms"], by2["4"]["end_ms"]) == (12000, 14000)


def test_standalone_correction_between_prepare_and_apply_does_not_block_speed(client):
    """单独改词只追加版本，不改排期指纹 → 改速照常生效，版本全部保留。"""
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 13000})
    first = client.post(
        "/api/corrections",
        json={
            "correction_no": "CORR-DEMO-001",
            "cue_no": "3",
            "new_text": "下面有请王教授上台发言。",
        },
    )
    assert first.status_code == 201

    plan = service.prepare_speed_change(0.5)
    assert plan["base_ms"] == 13000

    # 计算窗口内又一次单独改词（S3 v1 -> v2）并落库
    mid = service.create_correction(
        CorrectionRequest(
            correction_no="CORR-MID-WORD",
            cue_no="3",
            new_text="下面有请李教授上台发言。",
        )
    )
    assert mid["new_version_no"] == 2

    resp = service.apply_speed_change(plan)
    assert resp["applied"] is True and resp["base_ms"] == 13000

    cue3 = client.get("/api/cues/3").json()
    assert [v["version_no"] for v in cue3["versions"]] == [0, 1, 2]
    assert cue3["current_version_no"] == 2
    assert "李教授" in cue3["current_text"]
    # 基准 13000 的映射：S3 尾 14000 -> 13500
    assert (cue3["start_ms"], cue3["end_ms"]) == (8000, 13500)

    # 两张回单都原样可查
    nos = [r["correction_no"] for r in client.get("/api/corrections").json()]
    assert nos == ["CORR-DEMO-001", "CORR-MID-WORD"]


def test_cue_create_between_prepare_and_apply_rejects_speed(client):
    """计算期间排期真的变了（新增字幕）→ 409；新字幕与旧排期都保留。"""
    seed_demo(client)
    plan = service.prepare_speed_change(0.5)

    created = service.create_cue(
        CueCreate(cue_no="LATE", text="计算期间新增", start_ms=90000, end_ms=91000)
    )
    assert created["cue_no"] == "LATE"

    with pytest.raises(HTTPException) as excinfo:
        service.apply_speed_change(plan)
    assert excinfo.value.status_code == 409
    assert "排期已变化" in excinfo.value.detail

    assert service.list_speed_changes() == []
    by = cue_map(client)
    assert "LATE" in by
    assert (by["3"]["start_ms"], by["3"]["end_ms"]) == (8000, 14000)


def test_concurrent_speed_and_advance_burst_keeps_invariants(client):
    """真实 HTTP 栈并发突发：只允许 200/409，最终排期合法、记录数与成功数一致。"""
    seed_demo(client)
    # 先把时钟推到 8000，给改速一个非零基准
    client.post("/api/clock/advance", json={"to_ms": 8000})

    def speed_call(_i: int):
        return client.post("/api/speed-change", json={"ratio": 0.5})

    def advance_call(_i: int):
        # 所有推进目标相同：串行化后首个推进到 9000，其余为原地 no-op(200)
        return client.post("/api/clock/advance", json={"to_ms": 9000})

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(speed_call, i) for i in range(6)]
        futs += [pool.submit(advance_call, i) for i in range(6)]
        responses = [f.result() for f in futs]

    statuses = [r.status_code for r in responses]
    # 改速只可能 200（计划在复查时仍最新）或 409（被并发推进/改速抢先）；
    # 推进目标一致，全部 200。任何 5xx 都说明串行化有问题。
    assert all(s in (200, 409) for s in statuses), statuses
    assert all(s != 500 for s in statuses)
    speed_responses = [
        r for r in responses if "/speed" in r.url.path and r.status_code == 200
    ]
    speed_ok = len(speed_responses)
    # 最终排期必须满足 end>start 且互不重叠
    cues = client.get("/api/cues").json()
    intervals = sorted((c["start_ms"], c["end_ms"], c["cue_no"]) for c in cues)
    for start, end, _no in intervals:
        assert end > start
    for (s1, e1, _), (s2, e2, _) in zip(intervals, intervals[1:]):
        assert e1 <= s2, (intervals)
    # 改速历史条数 == 成功的改速调用数（每次成功恰写一条记录）
    history = client.get("/api/speed-changes").json()
    assert len(history) == speed_ok
    # 时钟单调且不回退
    assert client.get("/api/state").json()["clock_ms"] >= 8000


# ---------------------------------------------------------------- 历史回单与持久化


def test_old_receipt_snapshot_unchanged_after_later_speed(client):
    """改速前的原回单原样可查；时间线仍按旧排期保留当时的上屏区间。"""
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 2000})
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 12000})
    client.post("/api/recover")
    client.post("/api/clock/advance", json={"to_ms": 13000})
    rec = client.post(
        "/api/corrections",
        json={
            "correction_no": "CORR-DEMO-001",
            "cue_no": "3",
            "new_text": "下面有请王教授上台发言。",
        },
    )
    assert rec.status_code == 201

    # 之后才改速（基准 13000，S3 尾点 14000 被缩到 13500）
    sr = client.post("/api/speed-change", json={"ratio": 0.5})
    assert sr.status_code == 200, sr.text

    fetched = client.get("/api/corrections/CORR-DEMO-001").json()
    assert fetched["replayed"] is False
    assert fetched["displayed_intervals"] == [{"start_ms": 12000, "end_ms": 13000}]
    assert fetched["displayed_total_ms"] == 1000
    assert "李教授" in fetched["replaced_text"]

    listing = client.get("/api/corrections").json()
    assert listing[0]["displayed_intervals"] == [{"start_ms": 12000, "end_ms": 13000}]

    pieces = client.get("/api/timeline").json()["pieces"]
    assert any(
        p["kind"] == "cue" and p["cue_no"] == "3" and p["version_no"] == 0
        and p["start_ms"] == 12000 and p["end_ms"] == 13000 for p in pieces
    )
    assert any(
        p["kind"] == "masked" and p["start_ms"] == 2000 and p["end_ms"] == 12000
        for p in pieces
    )


def test_speed_record_persisted_in_sqlite_and_history_endpoint(client):
    from app.db import DB_PATH

    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})
    r = client.post("/api/speed-change", json={"ratio": 0.5})
    assert r.status_code == 200
    seq = r.json()["seq"]

    conn = sqlite3.connect(DB_PATH)
    try:
        assert conn.execute(
            "SELECT ratio_text, ratio_value, base_ms, clock_ms FROM speed_change"
        ).fetchall() == [("0.5", 0.5, 8000, 8000)]
        assert conn.execute(
            "SELECT kind, clock_ms FROM op_event WHERE seq = ?", (seq,)
        ).fetchone() == ("speed_change", 8000)
        assert conn.execute(
            "SELECT start_ms, end_ms FROM cue WHERE cue_no = '4'"
        ).fetchone() == (11000, 13000)
        # 事件 detail 内含完整新排期快照
        detail = conn.execute(
            "SELECT detail FROM op_event WHERE seq = ?", (seq,)
        ).fetchone()[0]
        assert '"schedule"' in detail and '"cue_no": "5"' in detail
    finally:
        conn.close()

    history = client.get("/api/speed-changes").json()
    assert len(history) == 1
    assert history[0]["seq"] == seq
    assert history[0]["ratio"] == 0.5
    assert history[0]["base_ms"] == 8000
    assert history[0]["change_count"] == 5
    assert any(c["cue_no"] == "4" and c["new_end_ms"] == 13000 for c in history[0]["changes"])


# ---------------------------------------------------------------- 路由与参数兼容


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/api/speed-change", {"ratio": 0.5}),
        ("/api/speed", {"ratio": 0.5}),
        ("/api/clock/speed-change", {"ratio": 0.5}),
        ("/api/clock/speed", {"ratio": 0.5}),
        ("/api/speed-change", {"factor": 0.5}),
        ("/api/speed-change", {"scale": 0.5}),
        ("/api/speed-change", {"speed_ratio": 0.5}),
        ("/api/speed-change", {"mode": "half"}),
        ("/api/speed-change", {"mode": "fast"}),
        ("/api/speed-change", {"mode": "加倍"}),  # 加倍 → 2
    ],
)
def test_speed_routes_and_field_aliases_accepted(client, path, payload):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 8000})
    r = client.post(path, json=payload)
    assert r.status_code == 200, f"{path} {payload}: {r.text}"
    expected = 2.0 if payload.get("mode") in ("double", "slow", "加倍") else 0.5
    assert r.json()["ratio"] == expected


def test_speed_request_validation_errors(client):
    seed_demo(client)
    assert client.post("/api/speed-change", json={}).status_code == 422
    assert client.post("/api/speed-change", json={"ratio": 0}).status_code == 422
    assert client.post("/api/speed-change", json={"ratio": -2}).status_code == 422
    assert client.post("/api/speed-change", json={"ratio": "not-a-number"}).status_code == 422
    assert (
        client.post("/api/speed-change", json={"ratio": 0.5, "factor": 2}).status_code
        == 422
    )
    assert client.post("/api/speed-change", json={"mode": "bogus"}).status_code == 422
    # 任何失败都没有产生改速记录
    assert client.get("/api/speed-changes").json() == []


def test_openapi_lists_speed_endpoints(client):
    spec = client.get("/openapi.json").json()
    for path in (
        "/api/speed-change",
        "/api/speed",
        "/api/clock/speed-change",
        "/api/clock/speed",
        "/api/speed-changes",
    ):
        assert path in spec["paths"], path
    # /docs 页面仍可打开
    assert client.get("/docs").status_code == 200
