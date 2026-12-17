"""r184: USDT 永续 24h 涨幅榜（OKX 公开行情，只读候选池参考）。

数据源：OKX 公开 /api/v5/market/tickers?instType=SWAP。趋势扫描器每轮复用已拉取的
SWAP tickers/instruments 计算本榜单，并随 data/trend_scan_snapshot.json 的 `gainers`
段原子落盘，供看板（GET /api/trend/gainers）与趋势扫描/候选池观察只读参考。
纪律：
- 纯观测设施，不接聚焦分配/候选池判定/下单路径，不新增任何交易动词；
- 过滤：-USDT-SWAP / live / 有效 last/ask/bid/open24h / spread<=上限 / turnover>=下限；
- 排序：24h 涨幅 (last-open24h)/open24h*100 降序（同幅成交额降序、symbol 升序）；
- 默认仅返回正涨幅 Top-N；空/异常输入 fail-safe 返回 stale 空榜，不抛异常。
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1
DEFAULT_TOP_N = 20
DEFAULT_MIN_TURNOVER = 5_000_000.0
DEFAULT_MAX_SPREAD_BP = 20.0
SOURCE = "okx_public:/api/v5/market/tickers?instType=SWAP"
NOTE = "只读参考：不接聚焦分配/候选池判定/下单路径"


def _f(value: Any, default: float = 0.0) -> float:
    """安全转 float：None/空串/NaN/inf/坏值一律回退 default。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return v


def _base(symbol: Any) -> str:
    return str(symbol or "").strip().upper().split("-")[0]


def liquidity_tier(turnover_24h: float, spread_bp: float) -> str:
    """流动性分层：A（≥20M 且点差≤5bp）、B（≥5M 且点差≤15bp）、其余 C。"""
    if turnover_24h >= 20_000_000 and spread_bp <= 5:
        return "A"
    if turnover_24h >= 5_000_000 and spread_bp <= 15:
        return "B"
    return "C"


def build_focus_reference(focused_allocation: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """候选池/聚焦配置只读快照（仅展示关联，不参与判定）。"""
    cfg = focused_allocation if isinstance(focused_allocation, dict) else {}
    raw_pool = cfg.get("candidate_pool") or []
    if isinstance(raw_pool, str):
        raw_pool = [raw_pool]
    pool: List[str] = []
    for item in raw_pool if isinstance(raw_pool, (list, tuple, set)) else []:
        base = _base(item)
        if base and base not in pool:
            pool.append(base)
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "focus_symbol": _base(cfg.get("focus_symbol")),
        "candidate_pool_mode": bool(cfg.get("candidate_pool_mode", False)),
        "candidate_pool": pool,
        "single_position": bool(cfg.get("single_position", False)),
        "note": "只读快照，仅用于观察榜单与候选池的关系，不参与交易判定",
    }


def _normalize_params(top_n: Any, min_turnover: Any, max_spread_bp: Any,
                      positive_only: Any) -> Dict[str, Any]:
    return {
        "top_n": max(1, int(_f(top_n, float(DEFAULT_TOP_N)))),
        "min_turnover_usdt": max(0.0, _f(min_turnover, DEFAULT_MIN_TURNOVER)),
        "max_spread_bp": max(0.0, _f(max_spread_bp, DEFAULT_MAX_SPREAD_BP)),
        "positive_only": bool(positive_only),
        "sort": "change_24h_pct_desc",
    }


def _summary(total: int = 0, eligible: int = 0, up: int = 0, down: int = 0,
             flat: int = 0, returned: int = 0) -> Dict[str, Any]:
    return {
        "total_tickers": total, "eligible": eligible,
        "up": up, "down": down, "flat": flat, "returned": returned,
    }


def _payload(ts: Optional[str], params: Dict[str, Any], focus_ref: Dict[str, Any],
             errors: List[str], summary: Dict[str, Any],
             rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "ts": ts or datetime.now().isoformat(timespec="seconds"),
        "source": SOURCE,
        "readonly": True,
        "note": NOTE,
        "stale": bool(errors),
        "errors": list(errors),
        "params": params,
        "filters": {"inst_suffix": "-USDT-SWAP", "state": "live"},
        "summary": summary,
        "focus_reference": focus_ref,
        "rows": rows,
    }


def degraded_gainers(*, error: Optional[str] = None, ts: Optional[str] = None,
                     focus_cfg: Optional[Dict[str, Any]] = None,
                     top_n: Any = DEFAULT_TOP_N,
                     min_turnover: Any = DEFAULT_MIN_TURNOVER,
                     max_spread_bp: Any = DEFAULT_MAX_SPREAD_BP) -> Dict[str, Any]:
    """fail-safe 空榜单：市场数据失败或计算异常时调用，恒带 stale=True。"""
    params = _normalize_params(top_n, min_turnover, max_spread_bp, True)
    errors = [str(error)] if error else ["market_data:empty_tickers"]
    return _payload(ts, params, build_focus_reference(focus_cfg), errors,
                    _summary(), [])


def build_gainers_reference(
    tickers: Any,
    instruments: Any,
    *,
    top_n: Any = DEFAULT_TOP_N,
    min_turnover: Any = DEFAULT_MIN_TURNOVER,
    max_spread_bp: Any = DEFAULT_MAX_SPREAD_BP,
    focus_cfg: Optional[Dict[str, Any]] = None,
    positive_only: bool = True,
    ts: Optional[str] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """纯函数：由 OKX SWAP tickers/instruments 计算 USDT 永续 24h 涨幅榜参考。"""
    params = _normalize_params(top_n, min_turnover, max_spread_bp, positive_only)
    focus_ref = build_focus_reference(focus_cfg)
    errors: List[str] = [str(error)] if error else []
    try:
        inst_map: Dict[str, Dict[str, Any]] = {}
        if isinstance(instruments, (list, tuple)):
            for item in instruments:
                if isinstance(item, dict):
                    iid = str(item.get("instId") or "")
                    if iid:
                        inst_map[iid] = item
        # 同 instId 多条 ticker 时后者覆盖前者（与 select_universe 语义一致）
        ticker_map: Dict[str, Dict[str, Any]] = {}
        if isinstance(tickers, (list, tuple)):
            for item in tickers:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("instId") or item.get("symbol") or "")
                if iid:
                    ticker_map[iid] = item
        if not ticker_map and not errors:
            errors.append("market_data:empty_tickers")
        pool = set(focus_ref["candidate_pool"])
        focus = focus_ref["focus_symbol"]
        eligible: List[Dict[str, Any]] = []
        for iid, tick in ticker_map.items():
            if not iid.endswith("-USDT-SWAP"):
                continue
            inst = inst_map.get(iid) or {}
            if inst and str(inst.get("state", "live")) != "live":
                continue
            last = _f(tick.get("last"))
            open24 = _f(tick.get("open24h"))
            bid = _f(tick.get("bidPx"))
            ask = _f(tick.get("askPx"))
            if last <= 0 or open24 <= 0 or bid <= 0 or ask <= 0 or ask < bid:
                continue
            mid = (bid + ask) / 2.0
            spread_bp = (ask - bid) / mid * 1e4
            if spread_bp > params["max_spread_bp"]:
                continue
            turnover = _f(tick.get("turnover_24h"))
            if turnover <= 0:
                vol_ccy = _f(tick.get("volCcy24h"))
                turnover = vol_ccy * last if vol_ccy > 0 else _f(tick.get("vol24h")) * last
            if turnover < params["min_turnover_usdt"]:
                continue
            base = _base(iid)
            change = (last - open24) / open24 * 100.0
            eligible.append({
                "symbol": iid,
                "base": base,
                "last": round(last, 8),
                "open_24h": round(open24, 8),
                "high_24h": round(_f(tick.get("high24h")), 8),
                "low_24h": round(_f(tick.get("low24h")), 8),
                "change_24h_pct": round(change, 4),
                "turnover_24h": round(turnover, 0),
                "spread_bp": round(spread_bp, 2),
                "liquidity_tier": liquidity_tier(turnover, spread_bp),
                "in_candidate_pool": base in pool,
                "is_focus": bool(focus and base == focus),
                "_change": change,
                "_turnover": turnover,
            })
        up = sum(1 for r in eligible if r["_change"] > 0)
        down = sum(1 for r in eligible if r["_change"] < 0)
        ranked = [r for r in eligible if (not positive_only or r["_change"] > 0)]
        ranked.sort(key=lambda r: (-r["_change"], -r["_turnover"], r["symbol"]))
        rows: List[Dict[str, Any]] = []
        for rank, item in enumerate(ranked[:params["top_n"]], 1):
            row = {k: v for k, v in item.items() if not k.startswith("_")}
            rows.append({"rank": rank, **row})
        summary = _summary(len(ticker_map), len(eligible), up, down,
                           len(eligible) - up - down, len(rows))
        return _payload(ts, params, focus_ref, errors, summary, rows)
    except Exception as e:  # noqa: BLE001 - 纯观测设施必须 fail-safe
        errors.append(f"gainers:{e}")
        return _payload(ts, params, focus_ref, errors, _summary(), [])
