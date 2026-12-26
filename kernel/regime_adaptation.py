"""r273: market-trend judgment & adaptive strategy adjustment helpers (pure functions)."""
from __future__ import annotations

import math
from typing import Any, Dict, Optional


def _finite(v: Any, default: float) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def resolve_regime_confidence_gate(adaptive_cfg: Any, default: float = 0.5) -> float:
    """Parse adaptive_strategy.regime_confidence_gate safely into [0, 1]."""
    if not isinstance(adaptive_cfg, dict):
        return default
    try:
        return max(0.0, min(1.0, float(adaptive_cfg.get("regime_confidence_gate", default) or default)))
    except (TypeError, ValueError):
        return default


def trend_phase_from_slope(adx_slope: float, scale: float = 10.0) -> str:
    """Classify trend phase from ADX slope (accelerating / exhausting / stable)."""
    s = _finite(adx_slope, 0.0)
    sc = max(1.0, _finite(scale, 10.0))
    norm = max(-1.0, min(1.0, s / sc))
    if norm >= 0.15:
        return "accelerating"
    if norm <= -0.15:
        return "exhausting"
    return "stable"


def apply_adx_slope_factor(score: float, adx_slope: float,
                           weight: float, scale: float = 10.0) -> float:
    """Dampen exhausted trends and boost accelerating trends without flipping direction."""
    sc = _finite(score, 0.0)
    w = max(0.0, min(0.5, _finite(weight, 0.0)))
    if w <= 0.0:
        return max(-1.0, min(1.0, sc))
    s = _finite(adx_slope, 0.0)
    sc_scale = max(1.0, _finite(scale, 10.0))
    norm = max(-1.0, min(1.0, s / sc_scale))
    return max(-1.0, min(1.0, sc * (1.0 + w * norm)))


def regime_info_trusted(info: Any, gate: float = 0.5) -> bool:
    """Gate regime tilt on staleness/confidence; missing confidence stays trusted (legacy)."""
    if not isinstance(info, dict):
        return True
    if bool(info.get("data_stale", False)):
        return False
    conf_raw = info.get("confidence")
    if conf_raw is None:
        return True
    conf = _finite(conf_raw, 1.0)
    return conf >= max(0.0, _finite(gate, 0.5))


def blend_regime_fit(engine_adjust: float, fit: float,
                     confidence: Optional[float], gate: float = 0.5) -> float:
    """Interpolate engine adjustment and strategy×regime fit by regime confidence.

    Missing confidence -> pure fit (preserves legacy r267 behaviour for callers/tests
    whose regime dict has no confidence field).
    """
    base = max(0.1, min(1.0, _finite(engine_adjust, 1.0)))
    target = max(0.1, _finite(fit, 1.0))
    if confidence is None:
        return max(0.1, min(1.0, target))
    conf = _finite(confidence, 1.0)
    g = max(0.0, min(0.99, _finite(gate, 0.5)))
    w = max(0.0, min(1.0, (conf - g) / (1.0 - g)))
    return max(0.1, min(1.0, base * (1.0 - w) + target * w))
