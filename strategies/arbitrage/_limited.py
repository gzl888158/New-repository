"""有限套利（Limits to Arbitrage）约束层（r265）。

在套利机会进入执行前统一施加有限套利约束：
1. 净收益门槛：资金费率/基差套利均按「有限持有期结算次数 + 往返手续费 + 双边滑点」
   估算净收益，并要求 net_pct >= min_net_profit_pct（原先仅判断 net>0 且基差套利无成本校验）。
2. 名义与并发上限：单标的与套利总名义敞口不超过总权益比例，并发持仓不超过 max_concurrent，
   受限于有限资金/有限槽位，只把额度分配给通过净收益检验的机会。
3. 机会排序：有限槽位下按净收益率（次按机会分、标的）降序选择，避免先到先得占用额度。

纯函数、JSON-safe、fail-closed；不改变既有风控/止损/对冲逻辑。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def estimate_funding_net(rate: float, forecast_rate: float, notional: float, *,
                         taker_fee: float = 0.0005,
                         slippage_pct: float = 0.0005,
                         max_hold_hours: float = 16.0,
                         min_net_profit_pct: float = 0.0,
                         funding_interval_hours: float = 8.0,
                         max_settlements: int = 2) -> Dict[str, Any]:
    """资金费率套利净收益估算（有限持有期结算次数 + 往返手续费 + 双边滑点）。"""
    rate = _finite(rate)
    forecast = _finite(forecast_rate)
    notional = max(0.0, _finite(notional))
    interval = _finite(funding_interval_hours, 8.0)
    if interval <= 0:
        interval = 8.0
    periods = int(_finite(max_hold_hours, 16.0) // interval)
    cap = max(1, int(_finite(max_settlements, 2)))
    settlements = max(1, min(cap, periods if periods >= 1 else 1))
    expected_funding = abs(rate) * notional * settlements
    forecast_bonus = abs(forecast) * notional * 0.5 if forecast * rate > 0 else 0.0
    gross = expected_funding + forecast_bonus
    cost_pct = max(0.0, _finite(taker_fee)) * 4.0 + max(0.0, _finite(slippage_pct)) * 2.0
    cost = notional * cost_pct
    net = gross - cost
    net_pct = net / notional if notional > 0 else 0.0
    threshold = max(0.0, _finite(min_net_profit_pct))
    return {
        "notional": round(notional, 4),
        "settlements": int(settlements),
        "gross": round(gross, 6),
        "cost": round(cost, 6),
        "cost_pct": round(cost_pct, 6),
        "net": round(net, 6),
        "net_pct": round(net_pct, 6),
        "min_net_profit_pct": round(threshold, 6),
        "passes": bool(notional > 0 and net > 0 and net_pct >= threshold),
    }


def estimate_basis_net(basis: float, notional: float, *,
                       taker_fee: float = 0.0005,
                       slippage_pct: float = 0.0005,
                       min_net_profit_pct: float = 0.0,
                       convergence_ratio: float = 0.7) -> Dict[str, Any]:
    """基差套利净收益估算（收敛比例折价 + 往返手续费 + 双边滑点）。"""
    basis = _finite(basis)
    notional = max(0.0, _finite(notional))
    ratio = max(0.0, min(1.0, _finite(convergence_ratio, 0.7)))
    gross = abs(basis) * notional * ratio
    cost_pct = max(0.0, _finite(taker_fee)) * 4.0 + max(0.0, _finite(slippage_pct)) * 2.0
    cost = notional * cost_pct
    net = gross - cost
    net_pct = net / notional if notional > 0 else 0.0
    threshold = max(0.0, _finite(min_net_profit_pct))
    return {
        "notional": round(notional, 4),
        "convergence_ratio": round(ratio, 4),
        "gross": round(gross, 6),
        "cost": round(cost, 6),
        "cost_pct": round(cost_pct, 6),
        "net": round(net, 6),
        "net_pct": round(net_pct, 6),
        "min_net_profit_pct": round(threshold, 6),
        "passes": bool(notional > 0 and net > 0 and net_pct >= threshold),
    }


def current_arbitrage_notional(positions: Any) -> float:
    """统计 open 套利持仓的基准名义敞口（quantity * entry_price，不含杠杆放大）。"""
    if not isinstance(positions, dict):
        return 0.0
    total = 0.0
    for pos in positions.values():
        if not isinstance(pos, dict) or pos.get("status") != "open":
            continue
        qty = abs(_finite(pos.get("quantity", pos.get("quantity_a", 0.0))))
        price = abs(_finite(pos.get("entry_price", pos.get("entry_price_a", 0.0))))
        total += qty * price
    return total


def compute_limited_position(base_position: float, *,
                             total_capital: float,
                             max_symbol_notional_pct: float = 0.25,
                             max_total_notional_pct: float = 0.60,
                             current_total_notional: float = 0.0,
                             open_positions: int = 0,
                             max_concurrent: int = 5,
                             min_notional: float = 5.0) -> Dict[str, Any]:
    """有限资金/有限槽位约束下的可执行仓位（fail-closed）。"""
    base = max(0.0, _finite(base_position))
    total = max(0.0, _finite(total_capital))
    current = max(0.0, _finite(current_total_notional))
    min_notional = max(0.0, _finite(min_notional, 5.0))
    open_count = max(0, int(_finite(open_positions, 0)))
    max_slots = max(0, int(_finite(max_concurrent, 5)))
    per_cap = total * max(0.0, _finite(max_symbol_notional_pct, 0.25))
    total_cap = total * max(0.0, _finite(max_total_notional_pct, 0.60))
    remaining = max(0.0, total_cap - current)
    caps = {
        "base_position": round(base, 4),
        "per_symbol_cap": round(per_cap, 4),
        "total_cap": round(total_cap, 4),
        "remaining_total": round(remaining, 4),
    }

    def _result(position: float, reason: str) -> Dict[str, Any]:
        util_after = ((current + position) / total_cap) if total_cap > 0 else 0.0
        return {
            "position": round(position, 4),
            "blocked_reason": reason,
            "caps": caps,
            "open_positions": open_count,
            "max_concurrent": max_slots,
            "utilization_after": round(util_after, 4),
        }

    if total <= 0 or base <= 0:
        return _result(0.0, "invalid_capital")
    if open_count >= max_slots:
        return _result(0.0, "max_concurrent")
    position = min(base, per_cap, remaining)
    if position < min_notional:
        if remaining < min_notional:
            return _result(0.0, "total_notional_cap")
        if per_cap < min_notional:
            return _result(0.0, "symbol_notional_cap")
        return _result(0.0, "below_min_notional")
    return _result(position, None)


def evaluate_position_budget(base_position: float, *, total_capital: float,
                             positions: Any,
                             max_symbol_notional_pct: float = 0.25,
                             max_total_notional_pct: float = 0.60,
                             max_concurrent: int = 5,
                             min_notional: float = 5.0) -> Dict[str, Any]:
    """结合当前 open 持仓计算有限套利可执行仓位。"""
    open_positions = 0
    if isinstance(positions, dict):
        open_positions = sum(
            1 for p in positions.values()
            if isinstance(p, dict) and p.get("status") == "open"
        )
    return compute_limited_position(
        base_position,
        total_capital=total_capital,
        max_symbol_notional_pct=max_symbol_notional_pct,
        max_total_notional_pct=max_total_notional_pct,
        current_total_notional=current_arbitrage_notional(positions),
        open_positions=open_positions,
        max_concurrent=max_concurrent,
        min_notional=min_notional,
    )


def rank_limited_candidates(candidates: Any, limit: int) -> List[Dict[str, Any]]:
    """有限槽位候选排序：净收益率降序 → 机会分降序 → 标的升序，返回浅拷贝。"""
    rows: List[Dict[str, Any]] = []
    if isinstance(candidates, (list, tuple)):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if not candidate.get("passes", True):
                continue
            rows.append(dict(candidate))
    rows.sort(key=lambda r: (
        -_finite(r.get("net_pct", 0.0)),
        -_finite(r.get("opportunity_score", 0.0)),
        str(r.get("symbol", "")),
    ))
    max_rows = max(0, int(_finite(limit, len(rows))))
    return rows[:max_rows]


def limited_budget_snapshot(*, total_capital: float, positions: Any,
                            max_symbol_notional_pct: float = 0.25,
                            max_total_notional_pct: float = 0.60,
                            max_concurrent: int = 5,
                            min_net_profit_pct: float = 0.0015,
                            slippage_pct: float = 0.0005,
                            basis_convergence_ratio: float = 0.7) -> Dict[str, Any]:
    """有限套利预算快照（供 get_health 暴露，JSON-safe）。"""
    total = max(0.0, _finite(total_capital))
    positions = positions if isinstance(positions, dict) else {}
    open_positions = 0
    current = 0.0
    for pos in positions.values():
        if not isinstance(pos, dict) or pos.get("status") != "open":
            continue
        open_positions += 1
        qty = abs(_finite(pos.get("quantity", pos.get("quantity_a", 0.0))))
        price = abs(_finite(pos.get("entry_price", pos.get("entry_price_a", 0.0))))
        current += qty * price
    total_cap = total * max(0.0, _finite(max_total_notional_pct, 0.60))
    per_cap = total * max(0.0, _finite(max_symbol_notional_pct, 0.25))
    remaining = max(0.0, total_cap - current)
    utilization = (current / total_cap) if total_cap > 0 else 0.0
    return {
        "total_capital": round(total, 4),
        "current_notional": round(current, 4),
        "total_notional_cap": round(total_cap, 4),
        "per_symbol_notional_cap": round(per_cap, 4),
        "remaining_notional": round(remaining, 4),
        "utilization": round(utilization, 4),
        "open_positions": open_positions,
        "max_concurrent": max(0, int(_finite(max_concurrent, 5))),
        "min_net_profit_pct": round(max(0.0, _finite(min_net_profit_pct, 0.0015)), 6),
        "slippage_pct": round(max(0.0, _finite(slippage_pct, 0.0005)), 6),
        "basis_convergence_ratio": round(
            max(0.0, min(1.0, _finite(basis_convergence_ratio, 0.7))), 4),
    }
