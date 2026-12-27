"""r274: regime-conditional strategy performance feedback (auto-identification).

Reads closed trades from trading.db and attributes each trade to the latest
REGIME_SWITCH row for its symbol (falling back to global latest switch).
Produces a bounded, Bayesian-shrunk multiplier per (strategy, regime) so the
adaptive controller can down/up-weight strategies that historically win/lose
in the current regime. Read-only, fail-open, cached.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from loguru import logger

from kernel.strategy_switch_matrix import canonical_regime

_CACHE: Dict[str, Any] = {"key": None, "ts": 0.0, "data": {}}
_REGIME_RE = re.compile(r"regime=([a-zA-Z_]+)")
_PRIOR_WIN_RATE = 0.5


def clear_regime_performance_cache() -> None:
    _CACHE["key"] = None
    _CACHE["ts"] = 0.0
    _CACHE["data"] = {}


def _norm_ts(value: Any) -> str:
    s = str(value or "").strip().replace("T", " ")
    return s[:19]


def compute_performance_stats(
    trades_by_key: Dict[Tuple[str, str], List[float]],
    min_samples: int = 8,
    prior_weight: float = 8.0,
    max_adjust: float = 0.12,
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Pure aggregation: bounded multiplier = 1 + max_adjust * edge * sample_conf."""
    stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
    try:
        min_n = max(1, int(min_samples))
        prior = max(0.0, float(prior_weight))
        max_adj = max(0.0, min(0.5, float(max_adjust)))
    except (TypeError, ValueError):
        return stats
    for key, pnls in (trades_by_key or {}).items():
        vals = [float(p) for p in (pnls or []) if p is not None]
        n = len(vals)
        if n <= 0:
            continue
        wins = sum(1 for p in vals if p > 0)
        win_rate = wins / n
        avg_pnl = sum(vals) / n
        shrunk = (wins + prior * _PRIOR_WIN_RATE) / (n + prior) if (n + prior) > 0 else _PRIOR_WIN_RATE
        edge = max(-1.0, min(1.0, (shrunk - 0.5) * 2.0))
        conf = n / (n + prior) if (n + prior) > 0 else 0.0
        mult = 1.0
        if n >= min_n and max_adj > 0:
            mult = max(1.0 - max_adj, min(1.0 + max_adj, 1.0 + max_adj * edge * conf))
        stats[key] = {
            "n": n, "wins": wins, "win_rate": round(win_rate, 4),
            "shrunk_win_rate": round(shrunk, 4), "avg_pnl": round(avg_pnl, 6),
            "multiplier": round(mult, 6),
        }
    return stats


def _load_raw_rows(db_path: str, cutoff_space: str, cutoff_iso: str):
    uri = f"file:{os.path.abspath(db_path)}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        switches = con.execute(
            "SELECT symbol, reason, created_at FROM order_attempts "
            "WHERE event_type='REGIME_SWITCH' AND created_at >= ? ORDER BY created_at",
            (cutoff_iso,),
        ).fetchall()
        trades = con.execute(
            "SELECT strategy_name, symbol, pnl, close_time FROM trade_records "
            "WHERE status='closed' AND pnl IS NOT NULL AND close_time >= ? ORDER BY close_time",
            (cutoff_space,),
        ).fetchall()
    finally:
        con.close()
    return switches, trades


def attribute_and_group(
    switches: Iterable[Tuple[Any, Any, Any]],
    trades: Iterable[Tuple[Any, Any, Any, Any]],
) -> Dict[Tuple[str, str], List[float]]:
    """Attribute each closed trade to latest same-symbol regime switch (else global)."""
    by_symbol: Dict[str, List[Tuple[str, str]]] = {}
    global_sw: List[Tuple[str, str]] = []
    for sym, reason, created_at in switches:
        m = _REGIME_RE.search(str(reason or ""))
        if not m:
            continue
        ts = _norm_ts(created_at)
        if not ts:
            continue
        reg = canonical_regime(m.group(1))
        if sym:
            by_symbol.setdefault(str(sym), []).append((ts, reg))
        global_sw.append((ts, reg))
    for arr in by_symbol.values():
        arr.sort(key=lambda x: x[0])
    global_sw.sort(key=lambda x: x[0])
    sym_ts = {s: [t for t, _ in arr] for s, arr in by_symbol.items()}
    glob_ts = [t for t, _ in global_sw]

    grouped: Dict[Tuple[str, str], List[float]] = {}
    for strategy, sym, pnl, close_time in trades:
        ct = _norm_ts(close_time)
        regime = "unknown"
        arr = by_symbol.get(str(sym), [])
        if arr:
            idx = bisect.bisect_right(sym_ts.get(str(sym), []), ct) - 1
            if idx >= 0:
                regime = arr[idx][1]
        if regime == "unknown" and global_sw:
            idx = bisect.bisect_right(glob_ts, ct) - 1
            if idx >= 0:
                regime = global_sw[idx][1]
        key = (str(strategy or "").strip().lower(), regime)
        grouped.setdefault(key, []).append(float(pnl))
    return grouped


def load_regime_performance(
    db_path: str = "data/trading.db",
    lookback_days: int = 30,
    min_samples: int = 8,
    prior_weight: float = 8.0,
    max_adjust: float = 0.12,
    cache_ttl_sec: float = 300.0,
    now_ts: Optional[float] = None,
    snapshot_path: Optional[str] = None,
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Load cached regime-conditional strategy performance; fail-open -> {}."""
    now = time.time() if now_ts is None else float(now_ts)
    try:
        key = (os.path.abspath(str(db_path)), int(lookback_days), int(min_samples),
               float(prior_weight), float(max_adjust),
               os.path.abspath(str(snapshot_path)) if snapshot_path else "")
    except (TypeError, ValueError):
        return {}
    if _CACHE.get("key") == key and (now - float(_CACHE.get("ts", 0.0))) < max(0.0, float(cache_ttl_sec)):
        return _CACHE.get("data") or {}
    try:
        if not os.path.exists(db_path):
            return {}
        cutoff = datetime.fromtimestamp(now - max(1, int(lookback_days)) * 86400)
        cutoff_space = cutoff.strftime("%Y-%m-%d %H:%M:%S")
        cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%S")
        switches, trades = _load_raw_rows(str(db_path), cutoff_space, cutoff_iso)
        grouped = attribute_and_group(switches, trades)
        stats = compute_performance_stats(grouped, min_samples, prior_weight, max_adjust)
    except Exception:
        return {}
    _CACHE.update({"key": key, "ts": now, "data": stats})
    if snapshot_path:
        _persist_snapshot(snapshot_path, stats, lookback_days, now)
    logger.info(f"r275 regime performance feedback: keys={len(stats)} lookback={lookback_days}d")
    return stats


def _persist_snapshot(path: str, stats: Dict[Tuple[str, str], Dict[str, Any]],
                      lookback_days: int, now_ts: float) -> None:
    """r275: persist closed-loop feedback snapshot for audit/observability (fail-open)."""
    try:
        payload = {
            "generated_at": datetime.fromtimestamp(now_ts).isoformat(timespec="seconds"),
            "lookback_days": int(lookback_days),
            "count": len(stats),
            "entries": {f"{s}|{r}": v for (s, r), v in stats.items()},
        }
        target = os.path.abspath(path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = f"{target}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    except Exception:
        pass


def get_regime_performance_multiplier(
    stats: Optional[Dict[Tuple[str, str], Dict[str, Any]]],
    strategy: str,
    regime: str,
) -> float:
    if not stats:
        return 1.0
    key = (str(strategy or "").strip().lower(), canonical_regime(regime))
    row = stats.get(key)
    if not isinstance(row, dict):
        return 1.0
    try:
        return float(row.get("multiplier", 1.0))
    except (TypeError, ValueError):
        return 1.0


def feedback_multiplier_map(
    stats: Optional[Dict[Tuple[str, str], Dict[str, Any]]],
    strategies: Iterable[str],
    regime: str,
) -> Dict[str, float]:
    """r275: {strategy: multiplier} for current regime (1.0 for missing)."""
    return {str(s): get_regime_performance_multiplier(stats, s, regime) for s in (strategies or [])}


def apply_feedback_to_weights(
    weights: Optional[Dict[str, float]],
    stats: Optional[Dict[Tuple[str, str], Dict[str, Any]]],
    regime: str,
) -> Dict[str, float]:
    """r275: multiply target weights by regime-conditional performance multipliers."""
    if not isinstance(weights, dict):
        return {}
    out: Dict[str, float] = {}
    for s, w in weights.items():
        mult = get_regime_performance_multiplier(stats, s, regime)
        try:
            out[s] = max(0.0, float(w) * mult)
        except (TypeError, ValueError):
            out[s] = w
    return out


def make_regime_performance_provider(adaptive_cfg: Any) -> Callable[[], Dict[Tuple[str, str], Dict[str, Any]]]:
    """Build a cached provider from adaptive_strategy config."""
    cfg = adaptive_cfg if isinstance(adaptive_cfg, dict) else {}

    def _provider() -> Dict[Tuple[str, str], Dict[str, Any]]:
        return load_regime_performance(
            db_path=str(cfg.get("regime_performance_db", "data/trading.db")),
            lookback_days=int(cfg.get("regime_performance_lookback_days", 30)),
            min_samples=int(cfg.get("regime_performance_min_samples", 8)),
            prior_weight=float(cfg.get("regime_performance_prior_weight", 8.0)),
            max_adjust=float(cfg.get("regime_performance_max_adjust", 0.12)),
            cache_ttl_sec=float(cfg.get("regime_performance_cache_ttl_sec", 300.0)),
            snapshot_path=str(cfg.get("regime_performance_snapshot_path",
                                      "data/regime_performance_feedback.json")),
        )

    return _provider


def resolve_feedback_stats(
    provider: Optional[Callable[[], Dict[Tuple[str, str], Dict[str, Any]]]],
    adaptive_cfg: Any,
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """r275: provider wins; else load from config when feedback enabled; fail-open {}."""
    if provider is not None:
        try:
            return provider() or {}
        except Exception:
            return {}
    cfg = adaptive_cfg if isinstance(adaptive_cfg, dict) else {}
    if not cfg.get("regime_performance_feedback_enabled", False):
        return {}
    try:
        return make_regime_performance_provider(cfg)()
    except Exception:
        return {}
