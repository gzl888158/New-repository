"""Grid strategy package.

Backward-compatible re-export of GridStrategy and compute_grid_trend_direction.
"""
from ._grid_strategy import GridStrategy, compute_grid_trend_direction

__all__ = ["GridStrategy", "compute_grid_trend_direction"]
