"""自适应策略转换统一矩阵（r267）。

补齐 r266 排查出的转换短板：
- 新策略（ema_trend / oscillation_harvest / donchian_breakout）不在旧 P32 词表、
  MarketRegimeEngine 仓位调整、AdaptiveController regime 得分、聚焦轮换优先级中；
- regime→策略的适配关系分散在四处且口径不一致。

本模块为纯函数（无 I/O、无状态），统一提供：
1. canonical_regime / regime_fit：策略×regime 适配度（用于聚焦排序与 regime 倾斜）
2. extended_position_adjustments：MarketRegimeEngine.get_position_adjustment 新策略键
3. extended_target_weights：P32 目标权重/激活位（仅覆盖配置启用的新策略）
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, Optional

from kernel.regime_adaptation import apply_trend_phase_to_weights

LEGACY_SWITCH_STRATEGIES = ("grid", "trend", "scalping", "arbitrage")
EXTENDED_SWITCH_STRATEGIES = ("ema_trend", "oscillation_harvest", "donchian_breakout")
ALL_SWITCH_STRATEGIES = LEGACY_SWITCH_STRATEGIES + EXTENDED_SWITCH_STRATEGIES

_REGIME_ALIASES = {
    "trend_up": "trend_bullish",
    "trending_up": "trend_bullish",
    "uptrend": "trend_bullish",
    "bullish": "trend_bullish",
    "strong_trend_up": "trend_bullish",
    "weak_trend_up": "trend_bullish",
    "trend_down": "trend_bearish",
    "trending_down": "trend_bearish",
    "downtrend": "trend_bearish",
    "bearish": "trend_bearish",
    "strong_trend_down": "trend_bearish",
    "weak_trend_down": "trend_bearish",
    "ranging": "range_bound",
    "range": "range_bound",
    "rangebound": "range_bound",
    "sideways": "range_bound",
    "low_vol": "range_bound",
    "low_volatility": "range_bound",
    "high_vol": "extreme_volatility",
    "volatile": "extreme_volatility",
    "volatility_spike": "extreme_volatility",
    "high_volatility": "extreme_volatility",
}
EMERGENCY_REGIMES = ("extreme_volatility", "funding_crush", "liquidity_crisis")

# 策略 × regime 适配度（>1 更适配，<1 降低权重）；用于聚焦排序/regime 得分倾斜
STRATEGY_REGIME_FIT: Dict[str, Dict[str, float]] = {
    "ema_trend": {
        "trend_bullish": 1.15, "trend_bearish": 1.15, "breakout": 1.10, "breakdown": 1.10,
        "reversal": 0.80, "range_bound": 0.75, "extreme_volatility": 0.55,
        "funding_crush": 0.60, "liquidity_crisis": 0.50,
    },
    "donchian_breakout": {
        "trend_bullish": 1.05, "trend_bearish": 1.05, "breakout": 1.25, "breakdown": 1.25,
        "reversal": 0.75, "range_bound": 0.65, "extreme_volatility": 0.55,
        "funding_crush": 0.60, "liquidity_crisis": 0.50,
    },
    "oscillation_harvest": {
        "trend_bullish": 0.70, "trend_bearish": 0.70, "breakout": 0.55, "breakdown": 0.55,
        "reversal": 0.75, "range_bound": 1.25, "extreme_volatility": 0.45,
        "funding_crush": 0.50, "liquidity_crisis": 0.40,
    },
    "grid": {
        "trend_bullish": 0.80, "trend_bearish": 0.70, "breakout": 0.60, "breakdown": 0.50,
        "reversal": 0.50, "range_bound": 1.15, "extreme_volatility": 0.55,
        "funding_crush": 0.60, "liquidity_crisis": 0.50,
    },
    "trend": {
        "trend_bullish": 1.15, "trend_bearish": 1.05, "breakout": 1.10, "breakdown": 1.05,
        "reversal": 0.70, "range_bound": 0.70, "extreme_volatility": 0.50,
        "funding_crush": 0.60, "liquidity_crisis": 0.45,
    },
    "scalping": {
        "trend_bullish": 0.90, "trend_bearish": 0.85, "breakout": 0.85, "breakdown": 0.75,
        "reversal": 0.70, "range_bound": 1.05, "extreme_volatility": 0.80,
        "funding_crush": 0.85, "liquidity_crisis": 0.50,
    },
    "arbitrage": {
        "trend_bullish": 0.95, "trend_bearish": 0.95, "breakout": 1.00, "breakdown": 0.90,
        "reversal": 0.85, "range_bound": 1.00, "extreme_volatility": 0.90,
        "funding_crush": 0.90, "liquidity_crisis": 0.70,
    },
}


def canonical_regime(regime: Any) -> str:
    r = str(regime or "").strip().lower()
    return _REGIME_ALIASES.get(r, r or "unknown")


def regime_fit(strategy: str, regime: Any) -> float:
    """策略在当前 regime 下的适配度（未知策略/未知 regime 返回 1.0）。"""
    s = str(strategy or "").strip().lower()
    r = canonical_regime(regime)
    return float(STRATEGY_REGIME_FIT.get(s, {}).get(r, 1.0))


def extended_position_adjustments(
    regime: Any, overall: float = 1.0, subtype: Optional[str] = None,
) -> Dict[str, float]:
    """MarketRegimeEngine.get_position_adjustment 的新策略仓位调整因子。"""
    r = canonical_regime(regime)
    if r in ("", "unknown"):
        return {s: 1.0 for s in EXTENDED_SWITCH_STRATEGIES}
    if r in EMERGENCY_REGIMES:
        # 极端状态：沿用 overall 收缩，新策略比旧 trend 更保守
        mult = {"extreme_volatility": 0.50, "funding_crush": 0.60, "liquidity_crisis": 0.40}[r]
        base = max(0.15, float(overall) * mult)
        return {s: base for s in EXTENDED_SWITCH_STRATEGIES}
    if r in ("trend_bullish", "trend_bearish"):
        strong = str(subtype or "").lower() == "strong"
        ema = 1.2 if (r == "trend_bullish" and strong) else 1.0
        don = 1.05
        osc = 0.65
    elif r in ("breakout", "breakdown"):
        ema, don, osc = 1.05, 1.15, 0.55
    elif r == "reversal":
        ema, don, osc = 0.70, 0.70, 0.65
    elif r == "range_bound":
        ema, don, osc = 0.75, 0.65, 1.15
    else:
        return {s: 1.0 for s in EXTENDED_SWITCH_STRATEGIES}
    return {"ema_trend": ema, "donchian_breakout": don, "oscillation_harvest": osc}


def extended_target_weights(
    regime: Any, abs_trend: float = 0.0, enabled: Optional[Iterable[str]] = None,
    momentum: float = 0.0, trend_factor: Optional[float] = None,
    trend_phase: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """P32 新策略目标权重/激活位（未启用的策略权重 0、active False）。

    r268: range_bound 下接入「趋势萌芽 bypass」（与 legacy GRID-BUZZY 同口径）：
    传入 trend_factor 且 |momentum|>0.20 或 trend_factor>-0.05 时，提高 ema_trend/donchian
    权重并降低 oscillation_harvest，避免区间标签下已萌芽趋势仍由震荡策略主导；
    trend_factor 缺省 None＝不启用 bypass（兼容旧调用）。
    """
    r = canonical_regime(regime)
    enabled_set = {str(s).strip().lower() for s in (enabled or ())}
    sprout = False
    if trend_factor is not None:
        try:
            mom_val = float(momentum)
            tf_val = float(trend_factor)
            if math.isfinite(mom_val) and math.isfinite(tf_val):
                sprout = abs(mom_val) > 0.20 or tf_val > -0.05
        except (TypeError, ValueError):
            sprout = False
    if r in EMERGENCY_REGIMES:
        weights = {"ema_trend": 0.0, "donchian_breakout": 0.0, "oscillation_harvest": 0.0}
        active = {"ema_trend": False, "donchian_breakout": False, "oscillation_harvest": False}
    elif r in ("breakout", "breakdown"):
        weights = {"ema_trend": 0.10, "donchian_breakout": 0.20, "oscillation_harvest": 0.0}
        active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": False}
    elif r == "reversal":
        weights = {"ema_trend": 0.06, "donchian_breakout": 0.05, "oscillation_harvest": 0.0}
        active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": False}
    elif r == "range_bound":
        at = abs(float(abs_trend or 0.0))
        if at < 0.10:
            if sprout:
                weights = {"ema_trend": 0.14, "donchian_breakout": 0.05, "oscillation_harvest": 0.06}
                active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": True}
            else:
                weights = {"ema_trend": 0.05, "donchian_breakout": 0.0, "oscillation_harvest": 0.20}
                active = {"ema_trend": True, "donchian_breakout": False, "oscillation_harvest": True}
        elif at < 0.20:
            if sprout:
                weights = {"ema_trend": 0.12, "donchian_breakout": 0.05, "oscillation_harvest": 0.05}
            else:
                weights = {"ema_trend": 0.08, "donchian_breakout": 0.03, "oscillation_harvest": 0.15}
            active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": True}
        else:
            if sprout:
                weights = {"ema_trend": 0.12, "donchian_breakout": 0.08, "oscillation_harvest": 0.04}
            else:
                weights = {"ema_trend": 0.10, "donchian_breakout": 0.05, "oscillation_harvest": 0.08}
            active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": True}
    elif r in ("trend_bullish", "trend_bearish"):
        at = abs(float(abs_trend or 0.0))
        if at >= 0.35:
            weights = {"ema_trend": 0.20, "donchian_breakout": 0.10, "oscillation_harvest": 0.0}
            active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": False}
        else:
            weights = {"ema_trend": 0.12, "donchian_breakout": 0.05, "oscillation_harvest": 0.03}
            active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": True}
    else:
        weights = {"ema_trend": 0.08, "donchian_breakout": 0.03, "oscillation_harvest": 0.10}
        active = {"ema_trend": True, "donchian_breakout": True, "oscillation_harvest": True}
    if trend_phase:
        apply_trend_phase_to_weights(weights, trend_phase, r)
    for s in EXTENDED_SWITCH_STRATEGIES:
        if s not in enabled_set:
            weights[s] = 0.0
            active[s] = False
    return {"weights": weights, "active": active}
