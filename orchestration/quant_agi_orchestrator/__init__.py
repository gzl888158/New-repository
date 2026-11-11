"""Package entry point for QuantAGIOrchestrator."""
from ._orchestrator import (
    QuantAGIOrchestrator,
    snapshot_to_dict,
    build_strategy_metrics,
    _map_regime,
    _canonical_projection_regime,
    _health_grade_for,
    _coerce_dict,
)
# Re-export utilities that external code accesses via this module
from utils.helpers import safe_div, safe_finite, safe_float, safe_int

__all__ = [
    "QuantAGIOrchestrator",
    "snapshot_to_dict",
    "build_strategy_metrics",
    "_map_regime",
    "_canonical_projection_regime",
    "_health_grade_for",
    "_coerce_dict",
    "safe_div",
    "safe_finite",
    "safe_float",
    "safe_int",
]
