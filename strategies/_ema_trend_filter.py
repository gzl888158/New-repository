"""ema_trend 信号过滤与最小盈利门槛纯函数（r266）。

背景（近30天/近48小时账单排查）：
- 原信号只要 EMA 快线 > 慢线即返回 long/short（置信度固定 0.75），
  止损后 60s 冷却又同向追入，震荡市中反复被打止损；
- 原最小盈利门槛只比较 1.5×往返手续费（≈0.15% 名义），未扣滑点、
  未比较实际 TP 的净收益率，低波动/低盈亏比信号也能通过。

本模块只做「收紧入场」的纯函数判定，无 I/O、无状态、NaN/Inf fail-closed：
1. 新鲜交叉（require_fresh_cross）
2. EMA 快慢线分离度（min_ema_spread_pct）
3. ADX 趋势强度 + DI 方向对齐（min_adx / require_di_alignment）
4. 扣除往返手续费与滑点后的最小净收益率、最低手续费覆盖倍数、
   最低盈亏比（min_net_profit_pct / min_fee_coverage / min_reward_risk）
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import numpy as np

from kernel.r272_guards import ema_extra_confirmation
from strategies._trend_indicators import wilder_adx


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return v


def ema_signal_filter(
    closes,
    highs,
    lows,
    direction: str,
    result: Optional[Dict[str, Any]],
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """ema_trend 入场信号过滤。

    返回 {"allowed": bool, "reason": str, "adx": float|None,
          "plus_di": float|None, "minus_di": float|None,
          "ema_spread_pct": float|None}
    """
    params = params or {}
    result = result or {}
    d = str(direction or "").lower()
    out: Dict[str, Any] = {
        "allowed": False, "reason": "invalid_direction",
        "adx": None, "plus_di": None, "minus_di": None, "ema_spread_pct": None,
    }
    if d not in ("long", "short"):
        return out

    if bool(params.get("require_fresh_cross", False)):
        fresh = bool(result.get("golden_cross")) if d == "long" else bool(result.get("death_cross"))
        if not fresh:
            out["reason"] = "no_fresh_cross"
            return out

    # r272：方向确认 + 动量确认（回调段逆势/假交叉过滤），逻辑收敛在 kernel.r272_guards。
    extra_reason = ema_extra_confirmation(closes, result, d, params)
    if extra_reason:
        out["reason"] = extra_reason
        return out

    min_spread = max(0.0, _finite(params.get("min_ema_spread_pct"), 0.0))
    if min_spread > 0:
        ema_fast = _finite(result.get("ema_fast"), 0.0)
        ema_slow = _finite(result.get("ema_slow"), 0.0)
        arr = np.asarray(closes, dtype=float) if closes is not None else np.array([])
        price = _finite(arr[-1], 0.0) if len(arr) > 0 else 0.0
        if ema_fast > 0 and ema_slow > 0 and price > 0:
            spread_pct = abs(ema_fast - ema_slow) / price
            out["ema_spread_pct"] = spread_pct
            if spread_pct < min_spread:
                out["reason"] = "weak_ema_spread"
                return out

    min_adx = max(0.0, _finite(params.get("min_adx"), 0.0))
    if min_adx > 0:
        h = np.asarray(highs, dtype=float) if highs is not None else np.array([])
        l = np.asarray(lows, dtype=float) if lows is not None else np.array([])
        c = np.asarray(closes, dtype=float) if closes is not None else np.array([])
        period = max(2, int(_finite(params.get("adx_period"), 14) or 14))
        info = wilder_adx(h, l, c, period=period) if len(c) > 0 else {"ok": False}
        if info.get("ok"):
            adx = _finite(info.get("adx"), 0.0)
            plus_di = _finite(info.get("plus_di"), 0.0)
            minus_di = _finite(info.get("minus_di"), 0.0)
            out["adx"] = adx
            out["plus_di"] = plus_di
            out["minus_di"] = minus_di
            if adx < min_adx:
                out["reason"] = "low_adx"
                return out
            if bool(params.get("require_di_alignment", True)):
                if d == "long" and plus_di <= minus_di:
                    out["reason"] = "di_mismatch"
                    return out
                if d == "short" and minus_di <= plus_di:
                    out["reason"] = "di_mismatch"
                    return out
        # ADX 数据不足：fail-open（与趋势相位 UNKNOWN 口径一致），不阻断信号链

    out["allowed"] = True
    out["reason"] = "ok"
    return out


def ema_profit_gate(
    price: float,
    direction: str,
    quantity: float,
    take_profit: Any,
    stop_loss: Any = None,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """ema_trend 最小盈利门槛（扣费+滑点后净收益率 / 手续费覆盖 / 盈亏比）。

    返回 {"allowed": bool, "reason": str, "gross_pct": float,
          "cost_pct": float, "net_pct": float, "fee_coverage": float,
          "reward_risk": float|None}
    """
    params = params or {}
    out: Dict[str, Any] = {
        "allowed": False, "reason": "invalid_input",
        "gross_pct": 0.0, "cost_pct": 0.0, "net_pct": 0.0,
        "fee_coverage": 0.0, "reward_risk": None,
    }
    p = _finite(price, 0.0)
    q = _finite(quantity, 0.0)
    d = str(direction or "").lower()
    if p <= 0 or q <= 0 or d not in ("long", "short"):
        return out
    if take_profit is None:
        # 兼容旧契约：无 TP 时不在此拦截，由下游 _validate_tp_sl 负责
        out.update({"allowed": True, "reason": "take_profit_missing"})
        return out
    tp = _finite(take_profit, 0.0)
    if tp <= 0:
        out["reason"] = "invalid_take_profit"
        return out
    if d == "long":
        if tp <= p:
            out["reason"] = "invalid_take_profit_side"
            return out
        tp_dist = tp - p
    else:
        if tp >= p:
            out["reason"] = "invalid_take_profit_side"
            return out
        tp_dist = p - tp

    sl = _finite(stop_loss, 0.0) if stop_loss is not None else 0.0
    sl_dist = 0.0
    if sl > 0:
        if d == "long" and sl < p:
            sl_dist = p - sl
        elif d == "short" and sl > p:
            sl_dist = sl - p

    taker_fee_rate = max(0.0, _finite(params.get("taker_fee_rate"), 0.0005))
    slippage_pct = max(0.0, _finite(params.get("slippage_pct"), 0.0))
    min_net_pct = max(0.0, _finite(params.get("min_net_profit_pct"), 0.0))
    min_coverage = max(1.0, _finite(params.get("min_fee_coverage"), 1.5))
    min_rr = max(0.0, _finite(params.get("min_reward_risk"), 0.0))

    gross_pct = tp_dist / p
    cost_pct = 2.0 * (taker_fee_rate + slippage_pct)
    net_pct = gross_pct - cost_pct
    fee_coverage = (gross_pct / cost_pct) if cost_pct > 0 else float("inf")
    reward_risk = (tp_dist / sl_dist) if sl_dist > 0 else None

    out.update({
        "gross_pct": gross_pct, "cost_pct": cost_pct, "net_pct": net_pct,
        "fee_coverage": fee_coverage, "reward_risk": reward_risk,
    })
    if net_pct < min_net_pct:
        out["reason"] = "net_profit_below_min"
        return out
    if gross_pct < cost_pct * min_coverage:
        out["reason"] = "fee_coverage_insufficient"
        return out
    if min_rr > 0 and reward_risk is not None and reward_risk < min_rr:
        out["reason"] = "reward_risk_below_min"
        return out
    out["allowed"] = True
    out["reason"] = "ok"
    return out
