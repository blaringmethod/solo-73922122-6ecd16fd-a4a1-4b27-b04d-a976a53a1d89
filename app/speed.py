"""改速（语速倍率）纯逻辑：以基准播出时钟为锚点的排期时刻变换与计划构造。

题目约定（见任务说明与 README 第 9 节）：

* 控场发起改速时，以**开始计算那一刻的播出时钟** ``base_ms`` 为基准；
* 当前排期中每个**晚于基准**的起止时刻 ``t`` 都按

      new_t = base_ms + floor((t - base_ms) * ratio)

  变换（``ratio=0.5`` 表示余下时长减半＝演讲更快；``ratio=2`` 表示加倍＝更慢）；
* 不晚于基准的时刻（已经实际播出的边界）保持原样；
* 字幕编号、文字版本一律不动，只改区间端点；
* 向下取整用十进制精确运算（``Decimal`` + ``ROUND_FLOOR``），避免
  二进制浮点把恰为整数的结果少算 1ms；
* 变换单调不减，因此不会引入区间重叠；但可能把某条字幕的未播部分
  压成零长——此时由调用方整次退回（不写任何数据）。

本模块不依赖 FastAPI / SQLite，便于单测与被 ``timeline`` 重放复用。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR
from typing import Any, Iterable

#: 常用倍率的语义别名（mode 字段）。
MODE_RATIOS: dict[str, float] = {
    "half": 0.5,
    "halve": 0.5,
    "halved": 0.5,
    "fast": 0.5,
    "faster": 0.5,
    "quick": 0.5,
    "quickly": 0.5,
    "0.5": 0.5,
    "减半": 0.5,
    "半速": 0.5,
    "double": 2.0,
    "doubling": 2.0,
    "doubled": 2.0,
    "slow": 2.0,
    "slower": 2.0,
    "slowly": 2.0,
    "2": 2.0,
    "2.0": 2.0,
    "加倍": 2.0,
    "倍速": 2.0,
}


class SpeedPlanError(ValueError):
    """改速计划本身不成立（例如某条字幕未播部分将缩成零长）。"""


class SpeedCollapseError(SpeedPlanError):
    """变换后存在零长字幕区间；按约定必须整次退回。"""

    def __init__(self, cue_no: str, new_start_ms: int, new_end_ms: int, ratio_text: str):
        self.cue_no = cue_no
        self.new_start_ms = new_start_ms
        self.new_end_ms = new_end_ms
        self.ratio_text = ratio_text
        super().__init__(
            f"字幕 {cue_no} 的未播部分在倍率 {ratio_text} 下将缩成零长"
            f"（变换后区间 [{new_start_ms}, {new_end_ms})）；"
            "按约定本次改速整次退回，排期不做任何改动。"
        )


def parse_ratio(value: Any) -> Decimal:
    """把请求里的倍率（float / int / str / Decimal）解析为正的精确十进制数。"""
    if isinstance(value, bool):  # bool 是 int 的子类，先排除
        raise SpeedPlanError("改速倍率必须是正数（0.5=减半，2=加倍），不能是布尔值")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, float)):
        dec = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if text.lower() in MODE_RATIOS:
            dec = Decimal(str(MODE_RATIOS[text.lower()]))
        else:
            try:
                dec = Decimal(text)
            except Exception as exc:  # noqa: BLE001
                raise SpeedPlanError(f"无法解析改速倍率: {value!r}") from exc
    else:
        raise SpeedPlanError(f"不支持的改速倍率类型: {type(value).__name__}")

    if not dec.is_finite() or dec <= 0:
        raise SpeedPlanError("改速倍率必须为正数：0.5 表示时长减半，2 表示时长加倍")
    return dec


def ratio_display(dec: Decimal) -> str:
    """倍率的紧凑展示文本：``0.5`` / ``2`` / ``0.33`` 等。"""
    text = format(dec.normalize(), "f")
    return text


def mode_name(ratio_float: float) -> str | None:
    """常用倍率对应的语义名（仅用于响应/日志，不影响计算）。"""
    if abs(ratio_float - 0.5) < 1e-12:
        return "half"
    if abs(ratio_float - 2.0) < 1e-12:
        return "double"
    return None


def map_point(base_ms: int, t_ms: int, ratio: Decimal) -> int:
    """把一个排期时刻按约定映射到新时钟轴（向下取整）。"""
    base = int(base_ms)
    t = int(t_ms)
    if t <= base:
        # 基准及以前的时刻属于已播出/锚点，保持不动。
        return t
    delta = Decimal(t - base)
    scaled = (delta * ratio).to_integral_value(rounding=ROUND_FLOOR)
    return base + int(scaled)


@dataclass(frozen=True)
class CueTime:
    cue_id: int
    cue_no: str
    start_ms: int
    end_ms: int


def build_speed_plan(
    base_ms: int,
    ratio: Any,
    cues: Iterable[CueTime | dict[str, Any]],
) -> dict[str, Any]:
    """根据快照排期构造改速计划（纯计算，不碰数据库）。

    返回计划字典：

    * ``base_ms`` / ``ratio``(float) / ``ratio_text``；
    * ``changes``：每条字幕的旧→新端点（含 ``changed`` 标记），顺序与快照一致；
    * ``schedule``：变换后完整排期 ``[{"cue_no","start_ms","end_ms"}]``，
      供 ``op_event.detail`` 落库与时间线重放按纪元取区间。

    零长退回的判定对象是“**有字幕的未播部分**”，即字幕旧区间与
    ``[base_ms, +∞)`` 的交集 ``[u, old_end)``（``u = max(old_start, base)``）
    变换后的对应段 ``[f(u), f(old_end))``：若其长度为 0（两个端点被向下取整
    压到同一毫秒），抛 :class:`SpeedCollapseError`。这同时覆盖三种情形：
    整条字幕都在基准之后、字幕起点恰在基准、以及字幕横跨基准（已播头部保留、
    仅剩的尾部被压没）。已完全播完（``old_end <= base``）的字幕无未播部分，
    端点原样不动。
    """
    ratio_dec = parse_ratio(ratio)
    ratio_text = ratio_display(ratio_dec)
    base = int(base_ms)

    change_rows: list[dict[str, Any]] = []
    schedule: list[dict[str, Any]] = []

    for raw in cues:
        if isinstance(raw, CueTime):
            cue_id, cue_no = raw.cue_id, raw.cue_no
            old_start, old_end = int(raw.start_ms), int(raw.end_ms)
        else:
            cue_id = int(raw["cue_id"])
            cue_no = str(raw["cue_no"])
            old_start, old_end = int(raw["start_ms"]), int(raw["end_ms"])

        new_start = map_point(base, old_start, ratio_dec)
        new_end = map_point(base, old_end, ratio_dec)

        # 约定：有字幕的未播部分缩成零长 → 整次退回。
        if old_end > base:
            unbroadcast_start = max(old_start, base)
            new_unbroadcast_start = map_point(base, unbroadcast_start, ratio_dec)
            if new_end <= new_unbroadcast_start:
                raise SpeedCollapseError(
                    cue_no, new_unbroadcast_start, new_end, ratio_text
                )

        changed = (new_start != old_start) or (new_end != old_end)
        change_rows.append(
            {
                "cue_id": cue_id,
                "cue_no": cue_no,
                "old_start_ms": old_start,
                "old_end_ms": old_end,
                "new_start_ms": new_start,
                "new_end_ms": new_end,
                "changed": changed,
            }
        )
        schedule.append(
            {"cue_no": cue_no, "start_ms": new_start, "end_ms": new_end}
        )

    return {
        "base_ms": base,
        "ratio_dec": ratio_dec,
        "ratio": float(ratio_dec),
        "ratio_text": ratio_text,
        "mode": mode_name(float(ratio_dec)),
        "changes": change_rows,
        "schedule": schedule,
    }
