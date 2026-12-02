"""请求 / 响应模型。字段名使用英文，说明使用中文，便于 /docs 演示。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Interval(BaseModel):
    """左闭右开的毫秒区间 ``[start_ms, end_ms)``。"""

    start_ms: int = Field(..., ge=0, description="区间起点（含），毫秒")
    end_ms: int = Field(..., description="区间终点（不含），毫秒，须大于 start_ms")


class CueCreate(BaseModel):
    cue_no: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="字幕编号（如 \"1\"、\"S-007\"）；省略时自动生成 C1、C2…",
        examples=["3"],
    )
    text: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="字幕原文：首次入库的整句文本，即该句第 0 版。",
        examples=["下面有请李教授上台发言。"],
    )
    start_ms: int = Field(..., ge=0, description="字幕区间起点（含），毫秒", examples=[8000])
    end_ms: int = Field(..., ge=0, description="字幕区间终点（不含），毫秒；须大于起点", examples=[14000])

    @model_validator(mode="after")
    def _check_range(self) -> "CueCreate":
        if self.end_ms <= self.start_ms:
            raise ValueError("字幕区间必须满足 end_ms > start_ms（左闭右开）")
        return self


class AdvanceRequest(BaseModel):
    to_ms: int = Field(
        ...,
        ge=0,
        description="把播出时钟推进到的绝对时刻（毫秒）。只能前进；一次可跨过多条字幕。",
        examples=[12000],
    )


class CorrectionRequest(BaseModel):
    correction_no: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="更正号（客户端生成的幂等键）。同一更正号重报同一请求时返回原回单；"
        "同号不同内容返回 409。",
        examples=["CORR-DEMO-001"],
    )
    cue_no: str = Field(..., min_length=1, max_length=64, description="要勘误的字幕编号", examples=["3"])
    new_text: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="勘误后的整句文本。即使与某旧版文字完全相同（改回旧词），也会生成新一版。",
        examples=["下面有请王教授上台发言。"],
    )


class VersionOut(BaseModel):
    version_no: int = Field(..., description="句内版本号，原文为 0，每次更正 +1")
    text: str
    correction_no: str | None = Field(None, description="产生该版本的更正号；原文版为 null")
    seq: int = Field(..., description="落库顺序号")
    created_at: str | None = None


class CueOut(BaseModel):
    cue_no: str
    text: str = Field(..., description="原文（第 0 版）文本")
    start_ms: int
    end_ms: int
    current_version_no: int
    current_text: str
    versions: list[VersionOut]


class ReceiptInterval(BaseModel):
    start_ms: int
    end_ms: int


class Receipt(BaseModel):
    """更正回单：被替换版本实际显示过的区间（空表表示从未上屏）。"""

    correction_no: str
    cue_no: str
    cue_id: int
    replaced_version_no: int = Field(..., description="本次被替换掉的版本号")
    replaced_text: str = Field(..., description="被替换版本的文本（即待核查的错词所在版本）")
    new_version_no: int = Field(..., description="更正后生成的新版本号（改回旧词也会 +1）")
    new_text: str
    clock_ms_at_correction: int = Field(..., description="更正落库时的播出时钟")
    masked_at_correction: bool = Field(..., description="更正落库时是否处于遮屏")
    displayed_intervals: list[ReceiptInterval] = Field(
        ..., description="被替换版本实际显示过的左闭右开区间；从未显示则为 []"
    )
    displayed_total_ms: int = Field(..., description="显示区间总时长（毫秒）")
    replayed: bool = Field(..., description="true 表示凭同一更正号重报、返回的是原回单")


class ScreenCue(BaseModel):
    cue_no: str
    start_ms: int
    end_ms: int
    version_no: int
    text: str


class Screen(BaseModel):
    clock_ms: int
    masked: bool
    cue: ScreenCue | None = Field(None, description="当前时钟时刻命中的字幕最新版本；遮屏或空档为 null")


class CrossedCue(BaseModel):
    cue_no: str
    start_ms: int
    end_ms: int
    overlap_start_ms: int
    overlap_end_ms: int
    version_no: int
    text: str
    visible: bool = Field(..., description="本次推进跨越该句的时间段内是否未遮屏、实际可见")


class AdvanceResponse(BaseModel):
    clock_ms: int
    previous_clock_ms: int
    advanced_ms: int
    masked: bool
    crossed: list[CrossedCue]


class MaskResponse(BaseModel):
    action: str = Field(..., description="mask 或 already_masked")
    changed: bool
    clock_ms: int
    masked: bool
    mask_start_ms: int | None = None


class RecoverResponse(BaseModel):
    action: str = Field(..., description="recover 或 already_visible")
    changed: bool
    clock_ms: int
    masked: bool
    mask_end_ms: int | None = None
    screen: Screen | None = None


class StateResponse(BaseModel):
    clock_ms: int
    masked: bool
    current_seq: int
    open_mask: Interval | None = Field(None, description="尚未恢复的遮屏区间起点信息")
    screen: Screen | None = None


class TimelinePiece(BaseModel):
    kind: str = Field(..., description="cue / masked / gap")
    start_ms: int
    end_ms: int
    cue_no: str | None = None
    version_no: int | None = None
    text: str | None = None


class TimelineResponse(BaseModel):
    clock_ms: int
    masked: bool
    pieces: list[TimelinePiece]


class SeedResponse(BaseModel):
    reset: bool
    seeded: list[CueOut]
    demo_correction_no: str
    demo_cue_no: str


# ---------------------------------------------------------------- 改速


class SpeedChangeRequest(BaseModel):
    """改速请求。

    主字段 ``ratio`` 是乘在“基准之后的时间距离”上的比例：

    - ``0.5``：余下字幕与空档时长**减半**（演讲比排练快）；
    - ``2``：时长**加倍**（演讲比排练慢）；
    - 也接受任意正小数（公式与取整规则完全相同）。

    为便于不同调用方，同时接受别名 ``factor`` / ``scale`` / ``speed_ratio``
    以及 ``mode``（``half`` / ``double`` / ``fast`` / ``slow`` 等）。
    """

    model_config = ConfigDict(extra="allow")

    ratio: float | None = Field(
        None,
        gt=0,
        description="时间比例：0.5=余下时长减半（演讲更快），2=加倍（演讲更慢）；"
        "变换式 new=base+floor((t-base)*ratio)。",
        examples=[0.5],
    )
    factor: float | None = Field(None, gt=0, description="ratio 的别名（倍率）")
    scale: float | None = Field(None, gt=0, description="ratio 的别名（缩放比例）")
    speed_ratio: float | None = Field(None, gt=0, description="ratio 的别名")
    mode: str | None = Field(
        None,
        description="语义倍率：half/halve/fast=0.5（减半）；double/slow=2（加倍）。",
        examples=["half"],
    )

    @model_validator(mode="after")
    def _resolve_ratio(self) -> "SpeedChangeRequest":
        from .speed import MODE_RATIOS, parse_ratio

        numeric: list[tuple[str, float]] = []
        for name in ("ratio", "factor", "scale", "speed_ratio"):
            value = getattr(self, name)
            if value is not None:
                numeric.append((name, float(value)))
        # 额外字段里的常见别名也接受（speed / rate / multiplier / times 等）。
        for key, value in (self.model_extra or {}).items():
            if key.lower() in {
                "speed",
                "rate",
                "multiplier",
                "times",
                "speed_factor",
                "speedfactor",
                "speed_scale",
                "speedscale",
                "scale_factor",
            } and isinstance(value, (int, float)) and not isinstance(value, bool):
                numeric.append((key, float(value)))

        mode_value: float | None = None
        if self.mode is not None:
            key = self.mode.strip().lower()
            if key not in MODE_RATIOS:
                raise ValueError(
                    f"未知 mode={self.mode!r}；支持 half（减半）/ double（加倍）"
                )
            mode_value = float(MODE_RATIOS[key])

        chosen: float | None = None
        if numeric:
            chosen = numeric[0][1]
            for name, value in numeric[1:]:
                if abs(value - chosen) > 1e-12:
                    raise ValueError(
                        f"改速倍率字段不一致：{numeric[0][0]}={chosen} 与 {name}={value}"
                    )
        if mode_value is not None:
            if chosen is not None and abs(chosen - mode_value) > 1e-12:
                raise ValueError(
                    f"ratio={chosen} 与 mode={self.mode} 给出的倍率不一致"
                )
            chosen = mode_value

        if chosen is None:
            raise ValueError(
                "必须提供改速倍率：ratio=0.5 表示时长减半，ratio=2 表示加倍"
                "（或用 mode=\"half\" / \"double\"）"
            )
        # 走一遍精确解析，拒绝 NaN/Inf/非正数。
        parse_ratio(chosen)
        self.ratio = float(chosen)
        # 别名归一，便于 response 模型与后续逻辑统一读取。
        self.factor = float(chosen)
        self.scale = float(chosen)
        self.speed_ratio = float(chosen)
        return self


class SpeedChangeItem(BaseModel):
    cue_id: int
    cue_no: str
    old_start_ms: int = Field(..., description="改速前起点（毫秒）")
    old_end_ms: int = Field(..., description="改速前终点（毫秒）")
    new_start_ms: int = Field(..., description="改速后起点（毫秒，已按公式取整）")
    new_end_ms: int = Field(..., description="改速后终点（毫秒，已按公式取整）")
    changed: bool = Field(..., description="该条字幕端点是否实际发生变化")


class SpeedChangeResponse(BaseModel):
    """改速成功响应：基准、倍率、逐条端点映射与改速后的完整字幕列表。"""

    changed: bool = Field(True, description="本次是否实际应用了改速")
    applied: bool = Field(True, description="恒为 true；冲突/零长时返回 4xx 而非本模型")
    ratio: float = Field(..., description="实际采用的倍率（0.5 或 2，或任意正数）")
    factor: float = Field(..., description="同 ratio（兼容字段）")
    scale: float = Field(..., description="同 ratio（兼容字段）")
    mode: str | None = Field(None, description="half / double / None（任意倍率）")
    base_ms: int = Field(..., description="基准：开始计算时的播出时钟（毫秒）")
    base_clock_ms: int = Field(..., description="同 base_ms（兼容字段）")
    clock_ms: int = Field(..., description="落库后的播出时钟（改速不移动时钟）")
    seq: int = Field(..., description="speed_change 操作事件的全局 seq")
    schedule_epoch_seq: int = Field(..., description="排期纪元序号（= 本次事件 seq）")
    changed_cue_count: int = Field(..., description="端点发生变化的字幕条数")
    change_count: int = Field(..., description="映射条目总数（含未变化的过去字幕）")
    changes: list[SpeedChangeItem]
    cues: list[CueOut] = Field(..., description="改速后的全部字幕（编号与版本不变）")


class SpeedChangeRecord(BaseModel):
    """历史改速记录（GET /api/speed-changes）。"""

    seq: int
    ratio: float
    ratio_text: str
    base_ms: int
    clock_ms: int
    change_count: int
    changed_cue_count: int
    changes: list[SpeedChangeItem]
    created_at: str | None = None
