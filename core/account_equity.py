"""账户权益口径（方案B）。

总权益 = USDT 权益 + 现货持仓市值（eqUsd）；保证金占用/可用余额仍只由 USDT 部分推导，
避免现货买入把权益"假性腰斩"、也避免把现货市值误算成已用保证金。
"""

import math
from dataclasses import dataclass
from typing import Any, Dict


@dataclass
class EquityBreakdown:
    total_equity: float
    usdt_equity: float
    spot_equity: float
    available_balance: float
    used_margin: float
    unrealized_pnl: float


def _to_float(value: Any) -> float:
    try:
        result = float(value)
    except (ValueError, TypeError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def parse_equity_breakdown(raw_data: Dict[str, Any]) -> EquityBreakdown:
    """从 OKX /account/balance 响应解析权益明细（纯函数，无副作用）。"""
    raw_total = _to_float((raw_data or {}).get("totalEq"))
    usdt_equity = 0.0
    spot_equity = 0.0
    available_balance = 0.0
    used_margin = 0.0
    unrealized_pnl = 0.0

    for detail in (raw_data or {}).get("details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("ccy") != "USDT":
            spot_eq = _to_float(detail.get("eqUsd"))
            if spot_eq > 0:
                spot_equity += spot_eq
            continue

        usdt_equity = _to_float(detail.get("eq"))
        available_balance = _to_float(detail.get("availBal"))
        unrealized_pnl = _to_float(detail.get("upl"))
        avail_eq = _to_float(detail.get("availEq"))
        frozen = _to_float(detail.get("frozenBal"))
        ord_frozen = _to_float(detail.get("ordFrozen"))
        if usdt_equity > 0 and avail_eq > 0:
            calc_used_margin = usdt_equity - avail_eq
        elif frozen > 0:
            calc_used_margin = frozen
        else:
            calc_used_margin = 0.0
        used_margin = max(calc_used_margin, ord_frozen)

    if usdt_equity > 0 or spot_equity > 0:
        total_equity = usdt_equity + spot_equity
    else:
        total_equity = raw_total

    # 保证金占用回退推算只允许用 USDT 权益，避免把现货市值算成占用
    margin_base = usdt_equity if usdt_equity > 0 else total_equity
    if margin_base > 0 and used_margin == 0 and available_balance > 0:
        used_margin = max(0.0, margin_base - available_balance - unrealized_pnl)

    return EquityBreakdown(
        total_equity=total_equity,
        usdt_equity=usdt_equity,
        spot_equity=spot_equity,
        available_balance=available_balance,
        used_margin=max(0.0, used_margin),
        unrealized_pnl=unrealized_pnl,
    )
