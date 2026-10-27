"""#23+#24 趋势信号增强过滤器：阶段衰减 + 多周期对齐。

#23：趋势阶段集成——TrendBreakoutRule 产出信号后，若趋势处于衰竭期
（ADX 拐头+RSI 背离），则拒绝开新仓（返回 None）或大幅降权。
启动期则适度提权。阶段数据由调用方通过 metadata["trend_phase"] 传入。

#24：多周期趋势对齐（MTF）——15min+1h+4h 三周期方向一致时才放行
趋势信号。周期方向由调用方通过 metadata["mtf_trend"] 传入，格式：
    {"15m": "bull"|"bear"|"neutral", "1h": ..., "4h": ...}

设计纪律：纯逻辑模块零依赖，fail-open（metadata 缺失时不阻塞信号）。
"""
from typing import Optional, Dict, Any
from enum import Enum


class MtfAlignment(Enum):
    """多周期对齐结果。"""
    ALIGNED_BULL = "aligned_bull"      # 三周期均为 bull
    ALIGNED_BEAR = "aligned_bear"      # 三周期均为 bear
    MIXED = "mixed"                    # 周期方向不一致
    INSUFFICIENT = "insufficient"      # 数据不足（fail-open）


def check_mtf_alignment(mtf_trend: Optional[Dict[str, str]]) -> MtfAlignment:
    """检查多周期趋势方向是否一致（时间周期无关，取 dict 中的实际键）。

    fail-open：None/空/少于 2 周期返回 INSUFFICIENT（不阻塞信号）。
    """
    if not mtf_trend or not isinstance(mtf_trend, dict):
        return MtfAlignment.INSUFFICIENT

    if len(mtf_trend) < 2:
        return MtfAlignment.INSUFFICIENT

    directions = []
    for _p, v in mtf_trend.items():
        d = str(v).lower()
        if d in ("bull", "bullish", "up"):
            directions.append("bull")
        elif d in ("bear", "bearish", "down"):
            directions.append("bear")
        else:
            directions.append("neutral")

    # 全多
    if all(d == "bull" for d in directions):
        return MtfAlignment.ALIGNED_BULL
    # 全空
    if all(d == "bear" for d in directions):
        return MtfAlignment.ALIGNED_BEAR
    # 有冲突
    if "bull" in directions and "bear" in directions:
        return MtfAlignment.MIXED
    return MtfAlignment.INSUFFICIENT


def adjust_signal_by_phase_and_mtf(
    weight: float,
    reason: str,
    trend_phase: Optional[str],
    mtf_trend: Optional[Dict[str, str]],
    is_new_position: bool,
) -> Optional[Dict[str, Any]]:
    """根据趋势阶段和 MTF 对齐结果调整信号权重。

    返回 None 表示拒绝信号；返回 dict 含调整后的 weight/reason。
    fail-open：phase/mtf 缺失时不调整。
    """
    # #23: 趋势阶段过滤
    phase = str(trend_phase or "").lower()
    if phase == "exhausting" and is_new_position:
        # 衰竭期不开新仓——核心防追涨杀跌逻辑
        return None

    # 阶段权重调整
    phase_multiplier = 1.0
    if phase == "breakout":
        phase_multiplier = 1.2
    elif phase == "exhausting":
        phase_multiplier = 0.3  # 加仓也大幅降权
    elif phase == "accelerating":
        phase_multiplier = 1.0
    elif phase == "continuing":
        phase_multiplier = 1.0

    # #24: MTF 对齐调整
    mtf = check_mtf_alignment(mtf_trend)
    mtf_multiplier = 1.0
    mtf_note = ""

    if mtf == MtfAlignment.MIXED:
        # 周期冲突 → 降权 50%
        mtf_multiplier = 0.5
        mtf_note = "MTF冲突"
    elif mtf == MtfAlignment.ALIGNED_BULL or mtf == MtfAlignment.ALIGNED_BEAR:
        # 三周期一致 → 提权 15%
        mtf_multiplier = 1.15
        mtf_note = "MTF齐升"
    # INSUFFICIENT → 不调整

    adjusted_weight = weight * phase_multiplier * mtf_multiplier
    # 权重上限 1.0
    adjusted_weight = min(adjusted_weight, 1.0)

    parts = []
    if phase_multiplier != 1.0:
        parts.append(f"阶段={phase}×{phase_multiplier}")
    if mtf_note:
        parts.append(mtf_note)
    if parts:
        adjusted_reason = f"{reason} | {' '.join(parts)}"
    else:
        adjusted_reason = reason

    return {
        "weight": adjusted_weight,
        "reason": adjusted_reason,
        "phase": phase or "unknown",
        "mtf": mtf.value,
    }
