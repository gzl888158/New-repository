"""r257: restore the real exit reason for sweep-recovered closing fills.

The fill completeness sweep can claim an algo TP/SL child fill seconds before
the conditional-order manager persists the same fill with its actualSide.
Matching the fill order id against recent effective algo orders reuses the algo
path mapping (tp -> take_profit, sl -> stop_loss). Lookup errors stay
fail-closed to the caller's generic recovery label; attribution never blocks
or fabricates an amount.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from loguru import logger

_ALGO_SIDE_EXIT_REASON = {"tp": "take_profit", "sl": "stop_loss"}


def resolve_algo_exit_reason(journal: Any, symbol: str, ord_id: str,
                             fallback: str,
                             cache: Optional[Dict[Any, str]] = None) -> str:
    cache_key = (symbol, ord_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    reason = fallback
    client = getattr(journal, "_okx_client", None)
    getter = getattr(client, "get_algo_order_history", None)
    if callable(getter):
        history: Any = None
        try:
            history = getter(symbol=symbol, state="effective")
        except Exception as exc:
            logger.debug(f"r257 algo exit reason lookup failed {symbol} {ord_id}: "
                         f"{type(exc).__name__}: {exc}")
        if isinstance(history, (list, tuple)):
            for entry in history:
                if not isinstance(entry, dict):
                    continue
                ids = {str(entry.get("ordId") or "")}
                ord_id_list = entry.get("ordIdList") or []
                if isinstance(ord_id_list, (list, tuple)):
                    ids.update(str(x) for x in ord_id_list)
                if ord_id in ids:
                    mapped = _ALGO_SIDE_EXIT_REASON.get(
                        str(entry.get("actualSide") or "").strip().lower())
                    if mapped:
                        reason = mapped
                    break
    if cache is not None:
        cache[cache_key] = reason
    return reason
