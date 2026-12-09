"""r148 影子信号镜 Step 2：虚拟撮合（paper matching）纯离线实现。

预注册口径（docs/ops/_r148_shadow_paper_design.md v1）：
- 合格影子意图 = risk 裁决 passed，或仅被暂停拦下（trading_paused:*）；
- 输入 = data/shadow_intents.jsonl（Step 1 产出）+ OKX 公开 1m K 线（由调用方离线提供）；
- 开仓：限价单自下一整分钟起 15 分钟内触价成交（maker 0.02%）；
  市价单下一根 open 成交并按 3.6bp 不利滑点（taker 0.05%）；
- 退出：策略固定括号（同根 K 线同时触 SL/TP 时悲观取 SL），SL 加 3.6bp 不利滑点；
  scalping 30 分钟时间退出；数据尽头未退出记 open，不计入 PnL 指标；
- 输出 mean/Σnet、成本/毛利、SL-MFE≤0 占比、最大回撤（以 base_capital 计）。

设计纪律：纯函数、确定性、零网络、零交易所调用、不触达执行器；
本模块不得 import requests / aiohttp / 执行器 / OKX 客户端（单测 AST 门禁锁定）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_FEE_MAKER = 0.0002
DEFAULT_FEE_TAKER = 0.0005
DEFAULT_SLIP_BPS = 3.6
DEFAULT_FILL_TIMEOUT_MIN = 15
DEFAULT_BASE_CAPITAL = 14.1354

# 策略括号（fraction，相对开仓价）；max_hold_min 仅 scalping 启用时间退出
DEFAULT_BRACKETS: Dict[str, Dict[str, Any]] = {
    "grid": {"sl": 0.015, "tp": 0.009},
    "scalping": {"sl": 0.002, "tp": 0.015, "max_hold_min": 30},
    "trend": {"sl": None, "tp": 0.03, "atr_mult": 2.0, "sl_cap": 0.02},
    "_default": {"sl": 0.015, "tp": 0.03},
}


def _to_ms(value: Any) -> Optional[int]:
    """ISO 字符串 / 数字 → epoch 毫秒；无法解析返回 None。"""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        pass
    try:
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


def _candle(row: Sequence[Any]) -> Optional[Tuple[int, float, float, float, float]]:
    """接受 (ts,o,h,l,c)、(ts,o,h,l,c,vol,...) 或 dict；统一为五元组。"""
    try:
        if isinstance(row, dict):
            ts = _to_ms(row.get("ts") or row.get("time"))
            o = float(row["open"])
            h = float(row["high"])
            l = float(row["low"])
            c = float(row["close"])
        else:
            ts = _to_ms(row[0])
            o, h, l, c = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))
        if ts is None:
            return None
        return ts, o, h, l, c
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def join_intents(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 JSONL 行（intent + verdict）按 intent_id 配对；未知裁决视为 pending。"""
    rows = [r for r in rows if isinstance(r, dict)]
    verdicts = {
        r.get("intent_id"): r for r in rows
        if r.get("event") == "verdict" and r.get("intent_id")
    }
    joined = []
    seen_signals = set()
    for r in rows:
        if r.get("event") != "intent":
            continue
        sid = r.get("signal_id")
        if sid and sid in seen_signals:  # 预注册：同一 signal_id 只取首条 intent
            continue
        if sid:
            seen_signals.add(sid)
        item = dict(r)
        v = verdicts.get(r.get("intent_id")) or {}
        item["verdict"] = v.get("verdict", "pending")
        item["verdict_reason"] = v.get("reason", "")
        joined.append(item)
    return joined


def is_would_trade(intent: Dict[str, Any]) -> bool:
    """合格口径：passed（含无裁决的裸意图）或仅被暂停拦下；平仓意图 v1 不入撮合。"""
    if intent.get("is_close"):
        return False
    verdict = intent.get("verdict") or "passed"
    if verdict == "passed":
        return True
    if verdict == "blocked":
        reason = str(intent.get("verdict_reason") or "")
        return reason.startswith("trading_paused:") or reason.startswith(
            "risk_gate_timeout_trading_paused")
    return False


def atr_sl_pct(klines_15m: Sequence[Any], price: float,
               atr_mult: float = 2.0, sl_cap: float = 0.02,
               period: int = 14) -> float:
    """趋势策略止损：min(mult × ATR14(15m) / price, sl_cap)；数据不足回退 sl_cap。"""
    candles = [c for c in (_candle(r) for r in klines_15m or []) if c]
    if len(candles) < period + 1 or price <= 0:
        return sl_cap
    trs = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        _, _o, h, l, _c = cur
        tr = max(h - l, abs(h - prev[4]), abs(l - prev[4]))
        trs.append(tr)
    # Wilder ATR：前 period 根 TR 均值为种子，其后递推 a=(a*(n-1)+tr)/n
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return min(atr_mult * atr / price, sl_cap)


class PaperMatcher:
    def __init__(self, brackets: Optional[Dict[str, Dict[str, Any]]] = None,
                 fee_maker: float = DEFAULT_FEE_MAKER,
                 fee_taker: float = DEFAULT_FEE_TAKER,
                 slip_bps: float = DEFAULT_SLIP_BPS,
                 fill_timeout_min: int = DEFAULT_FILL_TIMEOUT_MIN):
        self._brackets = dict(DEFAULT_BRACKETS)
        if brackets:
            self._brackets.update(brackets)
        self._fee_maker = fee_maker
        self._fee_taker = fee_taker
        self._slip = slip_bps / 10000.0
        self._timeout_ms = int(fill_timeout_min) * 60_000

    # ── 开仓 ────────────────────────────────────────────
    def _fill_entry(self, intent: Dict[str, Any], candles: List[Tuple]) -> Optional[Dict[str, Any]]:
        start = _to_ms(intent.get("ts"))
        if start is None:
            return None
        start = (start // 60_000 + 1) * 60_000
        order_type = str(intent.get("order_type") or "limit").lower()
        direction = intent.get("direction")
        limit_price = _num(intent.get("price"), 0.0)
        if order_type == "market":
            for ts, o, _h, _l, _c in candles:
                if ts < start:
                    continue
                price = o * (1 + self._slip) if direction == "long" else o * (1 - self._slip)
                return {"ts": ts, "price": price, "fee_rate": self._fee_taker,
                        "slip_cost": abs(price - o)}
            return None
        if limit_price <= 0:
            return None
        window_end = start + self._timeout_ms
        for ts, o, _h, l, _c in candles:
            if ts < start:
                continue
            if ts >= window_end:
                break
            # 预注册口径：限价成交价=委托价（跳空更优价也按委托价保守入账）
            if direction == "long":
                if l <= limit_price:
                    return {"ts": ts, "price": limit_price, "fee_rate": self._fee_maker,
                            "slip_cost": 0.0}
            else:
                if _h >= limit_price:
                    return {"ts": ts, "price": limit_price, "fee_rate": self._fee_maker,
                            "slip_cost": 0.0}
        return None

    def _bracket(self, strategy: str) -> Dict[str, Any]:
        return self._brackets.get(strategy) or self._brackets.get("_default") or {}

    # ── 退出 ────────────────────────────────────────────
    def _simulate_exit(self, intent: Dict[str, Any], entry: Dict[str, Any],
                       candles: List[Tuple], atr15m: Optional[Sequence[Any]]) -> Dict[str, Any]:
        b = self._bracket(str(intent.get("strategy") or ""))
        direction = intent.get("direction")
        sign = 1.0 if direction == "long" else -1.0
        price = entry["price"]
        sl_pct = b.get("sl")
        if sl_pct is None:
            sl_pct = atr_sl_pct(atr15m or [], price,
                                _num(b.get("atr_mult"), 2.0), _num(b.get("sl_cap"), 0.02))
        sl_pct = max(_num(sl_pct, 0.015), 1e-6)
        tp_pct = max(_num(b.get("tp"), 0.03), 1e-6)
        hold_min = b.get("max_hold_min")
        sl_price = price * (1 - sign * sl_pct)
        tp_price = price * (1 + sign * tp_pct)
        entry_ts = entry["ts"]

        mfe = 0.0
        open_after_entry = False
        for ts, _o, h, l, close in candles:
            if ts <= entry_ts:
                continue
            open_after_entry = True
            sl_hit = (l <= sl_price) if direction == "long" else (h >= sl_price)
            if sl_hit:
                exit_price = sl_price * (1 - sign * self._slip)
                return {"exit_ts": ts, "exit_price": exit_price, "exit_reason": "sl",
                        "exit_fee_rate": self._fee_taker, "exit_slip": abs(exit_price - sl_price),
                        "mfe_pct": mfe}
            mfe = max(mfe, (h - price) / price * sign)
            tp_hit = (h >= tp_price) if direction == "long" else (l <= tp_price)
            if tp_hit:
                return {"exit_ts": ts, "exit_price": tp_price, "exit_reason": "tp",
                        "exit_fee_rate": self._fee_maker, "exit_slip": 0.0,
                        "mfe_pct": mfe}
            if hold_min and ts >= entry_ts + int(hold_min) * 60_000:
                exit_price = close * (1 - sign * self._slip)
                return {"exit_ts": ts, "exit_price": exit_price, "exit_reason": "time",
                        "exit_fee_rate": self._fee_taker, "exit_slip": abs(exit_price - close),
                        "mfe_pct": mfe}
        return {"exit_ts": None, "exit_price": None, "exit_reason": None,
                "exit_fee_rate": None, "exit_slip": 0.0, "mfe_pct": mfe,
                "open_after_entry": open_after_entry}

    # ── 主流程 ────────────────────────────────────────────
    def simulate(self, intents: Iterable[Dict[str, Any]],
                 klines_by_symbol: Dict[str, Sequence[Any]],
                 base_capital: float = DEFAULT_BASE_CAPITAL,
                 atr15m_by_symbol: Optional[Dict[str, Sequence[Any]]] = None) -> Dict[str, Any]:
        klines: Dict[str, List[Tuple]] = {
            sym: [c for c in (_candle(r) for r in rows or []) if c]
            for sym, rows in (klines_by_symbol or {}).items()
        }
        atr_data = atr15m_by_symbol or {}
        trades: List[Dict[str, Any]] = []
        unfilled = invalid = skipped = 0
        for intent in intents:
            if not is_would_trade(intent):
                skipped += 1
                continue
            symbol = str(intent.get("symbol") or "")
            quantity = _num(intent.get("quantity"), 0.0)
            direction = intent.get("direction")
            order_type = str(intent.get("order_type") or "limit").lower()
            if quantity <= 0 or direction not in ("long", "short") or not symbol \
                    or (order_type != "market" and _num(intent.get("price"), 0.0) <= 0):
                invalid += 1
                continue
            candles = klines.get(symbol) or []
            entry = self._fill_entry(intent, candles) if candles else None
            if entry is None:
                unfilled += 1
                continue
            exit_info = self._simulate_exit(intent, entry, candles, atr_data.get(symbol))
            sign = 1.0 if direction == "long" else -1.0
            entry_fee = entry["price"] * quantity * entry["fee_rate"]
            entry_slip_cost = entry["slip_cost"] * quantity
            trade = {
                "intent_id": intent.get("intent_id", ""),
                "signal_id": intent.get("signal_id", ""),
                "trace_id": intent.get("trace_id", ""),
                "symbol": symbol,
                "strategy": intent.get("strategy", ""),
                "direction": direction,
                "quantity": quantity,
                "entry_ts": entry["ts"],
                "entry_price": entry["price"],
                "entry_fee_rate": entry["fee_rate"],
                "exit_ts": exit_info["exit_ts"],
                "exit_price": exit_info["exit_price"],
                "exit_reason": exit_info["exit_reason"],
                "exit_fee_rate": exit_info["exit_fee_rate"],
                "mfe_pct": exit_info["mfe_pct"],
            }
            if exit_info["exit_reason"] is None:
                trade["net"] = None
            else:
                exit_fee = exit_info["exit_price"] * quantity * exit_info["exit_fee_rate"]
                gross = abs(exit_info["exit_price"] - entry["price"]) * quantity
                net = sign * (exit_info["exit_price"] - entry["price"]) * quantity \
                    - entry_fee - exit_fee
                slip_total = entry_slip_cost + exit_info["exit_slip"] * quantity
                trade.update({
                    "gross": gross,
                    "fees": entry_fee + exit_fee,
                    "cost_total": entry_fee + exit_fee + slip_total,
                    "net": net,
                })
            trades.append(trade)
        return {
            "would_trade": len(trades) + unfilled + invalid,
            "filled": len(trades),
            "closed": sum(1 for t in trades if t.get("exit_reason")),
            "open": sum(1 for t in trades if not t.get("exit_reason")),
            "unfilled": unfilled,
            "invalid": invalid,
            "skipped_not_eligible": skipped,
            "trades": trades,
            "metrics": self._metrics(trades, base_capital),
        }

    def _metrics(self, trades: List[Dict[str, Any]], base_capital: float) -> Dict[str, Any]:
        closed = [t for t in trades if t.get("exit_reason")]
        gross_sum = sum(_num(t.get("gross")) for t in closed)
        cost_sum = sum(_num(t.get("cost_total")) for t in closed)
        net_sum = sum(_num(t.get("net")) for t in closed)
        sl_trades = [t for t in closed if t["exit_reason"] == "sl"]
        sl_never = sum(1 for t in sl_trades if _num(t.get("mfe_pct")) <= 0)
        cum = peak = max_dd = 0.0
        for t in sorted(closed, key=lambda x: x.get("entry_ts") or 0):
            cum += _num(t.get("net"))
            peak = max(peak, cum)
            max_dd = max(max_dd, peak - cum)
        base = _num(base_capital, DEFAULT_BASE_CAPITAL) or DEFAULT_BASE_CAPITAL
        return {
            "filled": len(trades),
            "closed": len(closed),
            "wins": sum(1 for t in closed if _num(t.get("net")) > 0),
            "win_rate": round(sum(1 for t in closed if _num(t.get("net")) > 0) / len(closed), 4)
            if closed else 0.0,
            "sum_net": round(net_sum, 6),
            "mean_net": round(net_sum / len(closed), 6) if closed else 0.0,
            "gross_sum": round(gross_sum, 6),
            "cost_sum": round(cost_sum, 6),
            "cost_gross_ratio": round(cost_sum / gross_sum, 6) if gross_sum > 0 else 0.0,
            "sl_trades": len(sl_trades),
            "sl_never_profitable_ratio": round(sl_never / len(sl_trades), 4)
            if sl_trades else 0.0,
            "max_drawdown_usdt": round(max_dd, 6),
            "max_drawdown_pct": round(max_dd / base * 100.0, 4),
        }
