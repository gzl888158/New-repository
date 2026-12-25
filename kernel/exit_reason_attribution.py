"""r257/r258: restore the real exit reason for recovery-recovered closing fills.

r257: the fill completeness sweep can claim an algo TP/SL child fill seconds
before the conditional-order manager persists the same fill with its actualSide.
r258: the ghost-bill backfill paths (completeness -> ghost ledger -> PnL
reconciler) similarly wrote the generic `recovered_close` label for fills whose
OKX bills still carry the closing order id.

Matching closing order ids against recent effective algo orders reuses the algo
path mapping (tp -> take_profit, sl -> stop_loss). Lookup errors, missing
history, unknown order ids or mixed tp/sl reasons stay fail-closed to the
caller's generic label; attribution never blocks or fabricates an amount.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Sequence

from loguru import logger

_ALGO_SIDE_EXIT_REASON = {"tp": "take_profit", "sl": "stop_loss"}


def _fetch_algo_history(client: Any, symbol: str,
                        cache: Optional[Dict[Any, Any]]) -> Optional[list]:
    key = ("history", symbol)
    if cache is not None and key in cache:
        return cache[key]
    history: Any = None
    getter = getattr(client, "get_algo_order_history", None)
    if callable(getter):
        try:
            history = getter(symbol=symbol, state="effective")
        except Exception as exc:
            logger.debug(f"algo exit reason lookup failed {symbol}: "
                         f"{type(exc).__name__}: {exc}")
    if not isinstance(history, (list, tuple)):
        history = None
    if cache is not None:
        cache[key] = history
    return history


def _algo_reason_by_ord_id(history: Any) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for entry in history or ():
        if not isinstance(entry, dict):
            continue
        mapped = _ALGO_SIDE_EXIT_REASON.get(
            str(entry.get("actualSide") or "").strip().lower())
        if not mapped:
            continue
        ids = {str(entry.get("ordId") or "")}
        ord_id_list = entry.get("ordIdList") or []
        if isinstance(ord_id_list, (list, tuple)):
            ids.update(str(x) for x in ord_id_list)
        for ord_id in ids:
            if ord_id:
                mapping[ord_id] = mapped
    return mapping


def resolve_algo_exit_reason(journal: Any, symbol: str, ord_id: str,
                             fallback: str,
                             cache: Optional[Dict[Any, str]] = None) -> str:
    cache_key = ("algo", symbol, ord_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    client = getattr(journal, "_okx_client", None)
    history = _fetch_algo_history(client, symbol, cache)
    reason = _algo_reason_by_ord_id(history).get(ord_id, fallback)
    if cache is not None:
        cache[cache_key] = reason
    return reason


def _candidate_raw_bill(candidate: Any) -> Optional[Dict[str, Any]]:
    if isinstance(candidate, (list, tuple)) and len(candidate) > 7:
        raw = candidate[7]
        if isinstance(raw, dict):
            return raw
    return None


def resolve_bill_exit_reason(client: Any, symbol: str, candidates: Sequence[Any],
                             indices: Iterable[int], fallback: str,
                             cache: Optional[Dict[Any, str]] = None) -> str:
    """r258: derive the exit reason for ghost-bill matches from raw bill ordIds."""
    ord_ids = set()
    for idx in indices or ():
        try:
            candidate = candidates[idx]
        except (IndexError, TypeError):
            continue
        raw = _candidate_raw_bill(candidate)
        if not raw:
            continue
        ord_id = str(raw.get("ordId") or raw.get("ord_id") or "")
        if ord_id:
            ord_ids.add(ord_id)
    if not ord_ids:
        return fallback
    cache_key = ("bill", symbol, tuple(sorted(ord_ids)))
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    history = _fetch_algo_history(client, symbol, cache)
    mapping = _algo_reason_by_ord_id(history)
    reasons = {mapping[oid] for oid in ord_ids if oid in mapping}
    reason = reasons.pop() if len(reasons) == 1 else fallback
    if cache is not None:
        cache[cache_key] = reason
    return reason
