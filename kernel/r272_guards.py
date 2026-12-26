"""r272 P0/P1 guard helpers (pure functions, no I/O)."""
from __future__ import annotations

from typing import Any, Dict, Optional

RECOVERY_EXIT_REASON = "authoritative_fill_recovery"


def manual_override_open_conflict(table: Any, symbol: str) -> str:
    """Return the manual_override key protecting this symbol, or ""."""
    if not symbol or not isinstance(table, dict):
        return ""
    for key, val in table.items():
        sym = val.get("symbol") if isinstance(val, dict) else None
        if not sym:
            sym = str(key or "").split(":")[0]
        if str(sym) == str(symbol):
            return f"manual_override_symbol:{key}"
    return ""


def exit_attribution_tag(exit_reason: str,
                         fallback: str = RECOVERY_EXIT_REASON) -> str:
    """Classify recovered exit: algo-attributed vs unresolved fallback."""
    return "unresolved" if str(exit_reason or "") == fallback else "algo"


def ema_extra_confirmation(closes, result: Dict[str, Any], direction: str,
                           params: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """r272: direction/impulse confirmation for ema_trend; returns reject reason or None."""
    params = params or {}
    d = str(direction or "").lower()
    arr = closes if closes is not None else []
    try:
        n = len(arr)
    except TypeError:
        return None
    price = float(arr[-1]) if n > 0 else 0.0
    if bool(params.get("require_price_side", False)):
        ema_slow = float(result.get("ema_slow") or 0.0)
        if price > 0 and ema_slow > 0:
            if d == "long" and price <= ema_slow:
                return "price_wrong_side"
            if d == "short" and price >= ema_slow:
                return "price_wrong_side"
    if bool(params.get("require_impulse_confirmation", False)):
        lookback = max(1, int(params.get("impulse_lookback", 3) or 3))
        if n > lookback:
            base = float(arr[-1 - lookback])
            if base > 0 and price > 0:
                if d == "long" and price <= base:
                    return "no_impulse_confirmation"
                if d == "short" and price >= base:
                    return "no_impulse_confirmation"
    return None
