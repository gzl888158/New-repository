"""
Order Executor Package — OrderExecutor decomposition via mixins.

Original monolithic file (7,619 lines) split into focused mixin modules:
  _executor.py              — __init__, start, stop, core execution loop
  _dependency_setup.py      — dependency injection setters
  _order_persistence_mixin.py — order persistence, rejection, event publishing
  _idempotency.py           — idempotency keys, rate limiting, circuit breaker
  _capital_checks.py        — position checks, capital reconciliation, margin
  _partial_fill.py          — partial fill handling, cancel, fallback
  _execution_stats.py       — execution statistics, callbacks, quality reports
  _position_eviction.py     — position verification, eviction, orphan cleanup
  _order_placement.py       — spread, orderbook, pending tiers, conditional orders
  _tp_sl_management.py      — adaptive TP/SL computation and placement
  _post_order_ops.py        — post-order operations, emergency stop loss
  _cost_analysis.py         — expected profit/hold, volatility, cost classification
  _ghost_cleanup.py         — ghost position cleanup (O2 live-order guard)
  _ghost_bill_backfill.py   — ghost close bill backfill (O3 real pnl first)
  _post_only_requote.py     — post_only instant-cancel re-place (O4a)
  _stoploss_reconcile.py    — stop loss state reconciliation
  _reconciliation.py        — retry, reconciliation loops, manual override
  _order_tracking.py        — entry price cache, active order tracking
  _signal_handling.py       — signal handling, dynamic stop loss, metrics export
"""

from ._executor import OrderExecutor
from ._enums import RetryableError, PartialFillAction
from execution.order_lifecycle_manager import OrderPhase, OrderStatus

__all__ = [
    "OrderExecutor",
    "RetryableError",
    "PartialFillAction",
    "OrderPhase",
    "OrderStatus",
]
