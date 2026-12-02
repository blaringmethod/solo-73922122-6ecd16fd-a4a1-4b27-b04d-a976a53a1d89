"""播出时间线重建与回单区间计算。

语义模型（与 README / /docs 说明一致）：

* 播出时钟是毫秒轴，从 0 单调前进；一次 ``advance(to_ms)`` 把整段
  ``[旧时刻, 新时刻)`` 作为一段播出时间 traversed，一次可以跨过多条字幕。
* 推进 / 遮屏 / 恢复 / 更正 / 改速都是 ``op_event`` 里按 ``seq`` 落库的事件，
  重建时严格按 ``seq`` 顺序应用，因此“落库顺序即生效顺序”。
* 遍历事件时，在“应用当前事件的变更之前”，先把 ``[游标, 本事件时钟戳)``
  记为一段原始显示段，配置（是否遮屏、各句当前版本、当时排期区间）取自
  此前已落库的事件。更正事件自身构成旧版本的结束边界——**改词只影响往后**；
  改速事件自身构成旧排期的结束边界——**改速只重写基准之后的端点**。
* 排期按改速形成纪元：``cue_create`` 登记区间，``speed_change`` 事件携带
  变换后的完整排期快照，重放时整表替换。时间线与改速后新开的回单均按
  “实际播出时的排期”求交；历史回单是 ``correction.response_json`` 快照，原样可查。
* 回单区间 = 被替换版本所处的原始显示段，与该段当时生效的字幕区间
  ``[start_ms, end_ms)`` 求交、剔除遮屏段、合并相邻区间。没求到交集就是空表。

长遮屏只体现为遮屏段的起止范围，不需要逐毫秒记录。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from . import speed as speed_mod


@dataclass
class RawSegment:
    """两个相邻事件时钟戳之间的一段，配置在该段内恒定。"""

    start_ms: int
    end_ms: int
    masked: bool
    #: cue_no -> (version_no, text)，该段生效的各句当前版本
    versions: dict[str, tuple[int, str]] = field(default_factory=dict)
    #: cue_no -> (start_ms, end_ms)，该段实际播出时生效的排期区间（纪元快照）
    intervals: dict[str, tuple[int, int]] = field(default_factory=dict)


def _load_events(conn: sqlite3.Connection, upto_seq: int | None) -> list[sqlite3.Row]:
    if upto_seq is None:
        sql = "SELECT seq, kind, clock_ms, detail FROM op_event ORDER BY seq"
        args: tuple[Any, ...] = ()
    else:
        sql = (
            "SELECT seq, kind, clock_ms, detail FROM op_event "
            "WHERE seq <= ? ORDER BY seq"
        )
        args = (upto_seq,)
    return list(conn.execute(sql, args).fetchall())


def _apply_schedule_event(intervals: dict[str, tuple[int, int]], ev: sqlite3.Row, detail: dict[str, Any]) -> None:
    """把一条改速事件的排期结果应用到重放中的区间表（就地更新）。

    优先使用事件落库时保存的完整新排期 ``detail.schedule``；
    若为旧数据缺少该字段，则按 ``ratio/base_ms`` 用同一公式现场重算。
    """
    schedule = detail.get("schedule")
    if isinstance(schedule, list) and schedule:
        intervals.clear()
        for item in schedule:
            intervals[str(item["cue_no"])] = (
                int(item["start_ms"]),
                int(item["end_ms"]),
            )
        return

    ratio = detail.get("ratio")
    base = detail.get("base_ms")
    if ratio is None or base is None:
        return
    ratio_dec = speed_mod.parse_ratio(ratio)
    base_i = int(base)
    for cue_no, (start, end) in list(intervals.items()):
        intervals[cue_no] = (
            speed_mod.map_point(base_i, start, ratio_dec),
            speed_mod.map_point(base_i, end, ratio_dec),
        )


def walk_segments(
    conn: sqlite3.Connection, upto_seq: int | None = None
) -> list[RawSegment]:
    """按落库顺序重放事件，产出原始显示段（已丢弃零长度段）。"""
    cursor = 0
    masked = False
    versions: dict[str, tuple[int, str]] = {}
    intervals: dict[str, tuple[int, int]] = {}
    segments: list[RawSegment] = []

    for ev in _load_events(conn, upto_seq):
        t = int(ev["clock_ms"])
        # 事件时钟戳单调不减（推进接口强制）；此处稳健处理相等/异常回退。
        seg_end = max(t, cursor)
        if seg_end > cursor:
            segments.append(
                RawSegment(
                    cursor,
                    seg_end,
                    masked,
                    dict(versions),
                    dict(intervals),
                )
            )

        detail = json.loads(ev["detail"] or "{}")
        kind = ev["kind"]
        if kind == "cue_create":
            cue_no = detail.get("cue_no")
            # 真实建条事件一定带编号/文本/区间；对残缺事件稳健跳过
            # （旧版本重放本来也不依赖 cue_create 的 detail）。
            if cue_no is not None and "start_ms" in detail and "end_ms" in detail:
                cue_no = str(cue_no)
                versions[cue_no] = (0, str(detail.get("text", "")))
                intervals[cue_no] = (
                    int(detail["start_ms"]),
                    int(detail["end_ms"]),
                )
        elif kind == "mask":
            masked = True
        elif kind == "recover":
            masked = False
        elif kind == "correct":
            versions[str(detail["cue_no"])] = (
                int(detail["new_version_no"]),
                str(detail["new_text"]),
            )
        elif kind == "speed_change":
            # 改速只重写排期端点；编号与文字版本不动。
            _apply_schedule_event(intervals, ev, detail)
        # advance 不改变遮屏/版本/排期；时钟推进已由本事件戳体现在分段边界上。
        cursor = seg_end

    return segments


def merge_intervals(intervals: list[tuple[int, int]]) -> list[dict[str, int]]:
    """合并相交/相邻的左闭右开区间，返回 ``[{"start_ms", "end_ms"}]``（升序）。"""
    cleaned = sorted(
        (int(a), int(b)) for a, b in intervals if b is not None and a is not None and b > a
    )
    merged: list[list[int]] = []
    for start, end in cleaned:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [{"start_ms": s, "end_ms": e} for s, e in merged]


def displayed_intervals_for_version(
    conn: sqlite3.Connection,
    cue_no: str,
    version_no: int,
    boundary_seq: int,
) -> list[dict[str, int]]:
    """计算某更正回单所需的“被替换版本实际显示过的区间”。

    ``boundary_seq`` 是本次更正事件的 seq：遍历包含该事件，但它的版本变更
    在边界段之后才应用，因此边界段仍归属被替换版本。
    """
    cue = conn.execute(
        "SELECT start_ms, end_ms FROM cue WHERE cue_no = ?", (cue_no,)
    ).fetchone()
    if cue is None:
        return []

    collected: list[tuple[int, int]] = []
    for seg in walk_segments(conn, boundary_seq):
        if seg.masked:
            continue  # 遮屏期间不上屏
        version = seg.versions.get(cue_no)
        if version is None or version[0] != version_no:
            continue
        # 该显示段实际播出时生效的排期（改速纪元感知）；
        # 极端情况下重放表缺失时回退到当前 cue 表区间。
        interval = seg.intervals.get(cue_no)
        if interval is None:
            interval = (int(cue["start_ms"]), int(cue["end_ms"]))
        lo = max(seg.start_ms, interval[0])
        hi = min(seg.end_ms, interval[1])
        if lo < hi:
            collected.append((lo, hi))

    return merge_intervals(collected)


def current_screen(
    conn: sqlite3.Connection, clock_ms: int, masked: bool
) -> dict[str, Any] | None:
    """当前时钟时刻 ``t`` 屏幕上应显示的内容（左闭右开命中唯一字幕 + 最新版本）。"""
    if masked:
        return None
    row = conn.execute(
        """
        SELECT c.cue_no AS cue_no,
               c.start_ms AS start_ms,
               c.end_ms   AS end_ms,
               cv.version_no AS version_no,
               cv.text     AS text
          FROM cue c
          JOIN cue_version cv ON cv.cue_id = c.id
         WHERE c.start_ms <= ? AND c.end_ms > ?
           AND cv.version_no = (
               SELECT MAX(version_no) FROM cue_version WHERE cue_id = c.id
           )
         ORDER BY c.start_ms
         LIMIT 1
        """,
        (clock_ms, clock_ms),
    ).fetchone()
    return dict(row) if row is not None else None


def build_timeline_pieces(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """重建到当前时钟为止的完整实际上屏时间轴（裁剪到每条字幕区间并合并相邻同态段）。

    产出的每一段形如：

    * ``{"kind": "cue", "start_ms", "end_ms", "cue_no", "version_no", "text"}``
    * ``{"kind": "masked", "start_ms", "end_ms"}``
    * ``{"kind": "gap", "start_ms", "end_ms"}``（无字幕命中或字幕尚未入库）
    """
    raw_pieces: list[dict[str, Any]] = []

    for seg in walk_segments(conn):
        if seg.masked:
            raw_pieces.append(
                {"kind": "masked", "start_ms": seg.start_ms, "end_ms": seg.end_ms}
            )
            continue

        # 该段实际播出时生效的排期区间（可能与当前 cue 表不同：改过速）。
        cues = [
            (cue_no, int(interval[0]), int(interval[1]))
            for cue_no, interval in seg.intervals.items()
            if interval[0] < seg.end_ms and interval[1] > seg.start_ms
        ]
        cues.sort(key=lambda item: (item[1], item[2], item[0]))

        cursor = seg.start_ms
        for cue_no, cue_start, cue_end in cues:
            lo = max(seg.start_ms, cue_start)
            hi = min(seg.end_ms, cue_end)
            if lo > cursor:
                raw_pieces.append(
                    {"kind": "gap", "start_ms": cursor, "end_ms": lo}
                )
            version = seg.versions.get(cue_no)
            if version is None:
                raw_pieces.append({"kind": "gap", "start_ms": lo, "end_ms": hi})
            else:
                raw_pieces.append(
                    {
                        "kind": "cue",
                        "start_ms": lo,
                        "end_ms": hi,
                        "cue_no": str(cue_no),
                        "version_no": int(version[0]),
                        "text": version[1],
                    }
                )
            cursor = hi

        if cursor < seg.end_ms:
            raw_pieces.append(
                {"kind": "gap", "start_ms": cursor, "end_ms": seg.end_ms}
            )

    # 合并相邻且屏幕状态完全相同的片段（跨事件边界的同版本连续显示）。
    merged: list[dict[str, Any]] = []
    for piece in raw_pieces:
        if not merged or piece["start_ms"] != merged[-1]["end_ms"]:
            merged.append(dict(piece))
            continue
        last = merged[-1]
        same = last["kind"] == piece["kind"]
        if same and last["kind"] == "cue":
            same = (
                last["cue_no"] == piece["cue_no"]
                and last["version_no"] == piece["version_no"]
            )
        if same:
            last["end_ms"] = piece["end_ms"]
        else:
            merged.append(dict(piece))
    return merged
