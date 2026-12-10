"""r154 影子纸面撮合 v2：容量约束＋权益路径回撤＋bps 指标＋ATR 归位＋双成交口径。

预注册稿：docs/ops/_r154_shadow_paper_design_v2.md（待签字；签字前 v1 仍是 Stage 1 判据）。
在 v1 撮合原语（限价触价/市价滑点/括号/同根 SL 优先）之上，仅修正 r153 红查证实的缺陷：

- P1 保证金/并发：max_open 槽位＋保证金占用上限（悲观可用权益：未实现盈利不计、亏损全额计）；
- P2 回撤：权益路径（含 open MTM）相对 running peak，破产钳制 100% 并终止；
- P3 主指标：net/notional bps（mean_net_bps / weighted_bps），USDT 辅助；
- P4 ATR 归位：ema_trend/trend 同用 min(2×ATR14(15m),2%) 括号，回退计数 atr_fallback；
- P5 双口径：mode="limit"（主）与 mode="market"（对照，非闸门）；
- P7 参考漂移观测（non-gating）：入=成交价 vs 触发后首根 1m open，出=SL/time 成交价 vs
  退出根 close。

设计纪律：纯函数、确定性、零网络、零交易所调用、不触达执行器；本模块不得 import
requests / aiohttp / urllib / 执行器 / OKX 客户端（单测 AST 门禁锁定）。
"""
from __future__ import annotations

import bisect
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from execution.paper_matcher import (  # v1 原语复用（撮合语义不变）
    DEFAULT_BASE_CAPITAL,
    DEFAULT_FEE_MAKER,
    DEFAULT_FEE_TAKER,
    DEFAULT_FILL_TIMEOUT_MIN,
    DEFAULT_SLIP_BPS,
    PaperMatcher,
    _candle,
    _num,
    _to_ms,
    is_would_trade,
)

DEFAULT_MAX_OPEN = 12          # ＝ config position_manager.max_total_positions
DEFAULT_LEVERAGE = 5.0         # intent 缺失 leverage 时的回退（config leverage_max）
ATR_PERIOD = 14

# P4：ema_trend 与 trend 同族 ATR 括号（其余沿用 v1）
DEFAULT_BRACKETS_V2: Dict[str, Dict[str, Any]] = {
    "grid": {"sl": 0.015, "tp": 0.009},
    "scalping": {"sl": 0.002, "tp": 0.015, "max_hold_min": 30},
    "ema_trend": {"sl": None, "tp": 0.03, "atr_mult": 2.0, "sl_cap": 0.02},
    "trend": {"sl": None, "tp": 0.03, "atr_mult": 2.0, "sl_cap": 0.02},
    "_default": {"sl": 0.015, "tp": 0.03},
}


def _pct(values: List[float], p: float) -> Optional[float]:
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(len(values) * p))], 2)


class PaperMatcherV2(PaperMatcher):
    def __init__(self, brackets: Optional[Dict[str, Dict[str, Any]]] = None,
                 fee_maker: float = DEFAULT_FEE_MAKER,
                 fee_taker: float = DEFAULT_FEE_TAKER,
                 slip_bps: float = DEFAULT_SLIP_BPS,
                 fill_timeout_min: int = DEFAULT_FILL_TIMEOUT_MIN,
                 max_open: int = DEFAULT_MAX_OPEN,
                 leverage_default: float = DEFAULT_LEVERAGE):
        merged = dict(DEFAULT_BRACKETS_V2)
        if brackets:
            merged.update(brackets)
        super().__init__(brackets=merged, fee_maker=fee_maker, fee_taker=fee_taker,
                         slip_bps=slip_bps, fill_timeout_min=fill_timeout_min)
        self._max_open = max(1, int(max_open))
        self._leverage_default = _num(leverage_default, DEFAULT_LEVERAGE) or DEFAULT_LEVERAGE

    # ── 逐笔撮合（v1 原语）────────────────────────────────
    def _raw_trades(self, intents: Iterable[Dict[str, Any]],
                    klines: Dict[str, List[Tuple]],
                    atr_data: Dict[str, Sequence[Any]], mode: str) -> Dict[str, Any]:
        raw: List[Dict[str, Any]] = []
        unfilled = invalid = skipped = atr_fallback = 0
        for idx, intent in enumerate(intents):
            if not is_would_trade(intent):
                skipped += 1
                continue
            symbol = str(intent.get("symbol") or "")
            quantity = _num(intent.get("quantity"), 0.0)
            direction = intent.get("direction")
            order_type = str(intent.get("order_type") or "limit").lower()
            is_market = mode == "market" or order_type == "market"
            if quantity <= 0 or direction not in ("long", "short") or not symbol \
                    or (not is_market and _num(intent.get("price"), 0.0) <= 0):
                invalid += 1
                continue
            candles = klines.get(symbol) or []
            fill_intent = {**intent, "order_type": "market"} if is_market else intent
            entry = self._fill_entry(fill_intent, candles) if candles else None
            if entry is None:
                unfilled += 1
                continue
            strategy = str(intent.get("strategy") or "")
            bracket = self._bracket(strategy)
            atr15 = atr_data.get(symbol)
            if bracket.get("sl") is None:
                atr_bars = [c for c in (_candle(r) for r in atr15 or []) if c]
                if len(atr_bars) < ATR_PERIOD + 1:
                    atr_fallback += 1
            exit_info = self._simulate_exit(fill_intent, entry, candles, atr15)
            raw.append(self._build_trade(idx, intent, strategy, symbol, direction,
                                         quantity, entry, exit_info, candles))
        return {"trades": raw, "unfilled": unfilled, "invalid": invalid,
                "skipped": skipped, "atr_fallback": atr_fallback}

    def _build_trade(self, idx: int, intent: Dict[str, Any], strategy: str,
                     symbol: str, direction: str, quantity: float,
                     entry: Dict[str, Any], exit_info: Dict[str, Any],
                     candles: List[Tuple]) -> Dict[str, Any]:
        start = _to_ms(intent.get("ts"))
        start = (start // 60_000 + 1) * 60_000 if start is not None else None
        ref_open = None
        if start is not None:
            for ts, o, _h, _l, _c in candles:
                if ts >= start:
                    ref_open = o
                    break
        entry_fee = entry["price"] * quantity * entry["fee_rate"]
        leverage = _num(intent.get("leverage"), 0.0)
        if leverage <= 0:
            leverage = self._leverage_default
        trade: Dict[str, Any] = {
            "index": idx,
            "intent_id": intent.get("intent_id", ""),
            "signal_id": intent.get("signal_id", ""),
            "symbol": symbol,
            "strategy": strategy,
            "direction": direction,
            "quantity": quantity,
            "leverage": leverage,
            "entry_ts": entry["ts"],
            "entry_price": entry["price"],
            "entry_fee_rate": entry["fee_rate"],
            "entry_fee": entry_fee,
            "entry_ref_open": ref_open,
            "exit_ts": exit_info["exit_ts"],
            "exit_price": exit_info["exit_price"],
            "exit_reason": exit_info["exit_reason"],
            "exit_fee_rate": exit_info["exit_fee_rate"],
            "exit_ref_close": None,
            "mfe_pct": exit_info["mfe_pct"],
            "notional": entry["price"] * quantity,
            "margin": entry["price"] * quantity / leverage,
            "accepted": None,
            "reject_reason": None,
        }
        if exit_info["exit_ts"] is not None:
            close_map = {c[0]: c[4] for c in candles}
            trade["exit_ref_close"] = close_map.get(exit_info["exit_ts"])
        sign = 1.0 if direction == "long" else -1.0
        if exit_info["exit_reason"] is None:
            trade.update({"net": None, "gross": None, "fees": None,
                          "cost_total": None, "ret_bps": None})
        else:
            exit_fee = exit_info["exit_price"] * quantity * exit_info["exit_fee_rate"]
            gross = abs(exit_info["exit_price"] - entry["price"]) * quantity
            net = sign * (exit_info["exit_price"] - entry["price"]) * quantity \
                - entry_fee - exit_fee
            slip_total = entry["slip_cost"] * quantity + exit_info["exit_slip"] * quantity
            trade.update({
                "gross": gross, "fees": entry_fee + exit_fee,
                "cost_total": entry_fee + exit_fee + slip_total, "net": net,
                "ret_bps": net / trade["notional"] * 1e4 if trade["notional"] > 0 else 0.0,
            })
        return trade

    # ── P1：容量/保证金过滤 ───────────────────────────────
    @staticmethod
    def _last_close(close_map: Dict[str, Any], ts: int) -> Optional[float]:
        tlist, clist = close_map
        pos = bisect.bisect_right(tlist, ts) - 1
        return clist[pos] if pos >= 0 else None

    def _upnl(self, trade: Dict[str, Any], ts: int,
              closes: Dict[str, Any]) -> float:
        cmap = closes.get(trade["symbol"])
        if not cmap:
            return 0.0
        mark = self._last_close(cmap, ts)
        if mark is None:
            return 0.0
        sign = 1.0 if trade["direction"] == "long" else -1.0
        return sign * (mark - trade["entry_price"]) * trade["quantity"] - trade["entry_fee"]

    def _portfolio_pass(self, raw: List[Dict[str, Any]], klines: Dict[str, List[Tuple]],
                        base_capital: float) -> Dict[str, Any]:
        closes = {sym: ([c[0] for c in cs], [c[4] for c in cs]) for sym, cs in klines.items()}
        accepted: List[Dict[str, Any]] = []
        rejected = {"slots": 0, "margin": 0, "bankrupt": 0}
        open_pos: List[Dict[str, Any]] = []
        realized = 0.0
        bankrupt = False
        for tr in sorted(raw, key=lambda t: (t["entry_ts"], t["index"])):
            still = []
            for p in open_pos:
                if p["exit_ts"] is not None and p["exit_ts"] <= tr["entry_ts"]:
                    realized += _num(p.get("net"))
                else:
                    still.append(p)
            open_pos = still
            if bankrupt:
                tr["accepted"], tr["reject_reason"] = False, "bankrupt"
                rejected["bankrupt"] += 1
                continue
            eq_avail = base_capital + realized \
                + sum(min(0.0, self._upnl(p, tr["entry_ts"], closes)) for p in open_pos)
            if eq_avail <= 0:
                bankrupt = True
                tr["accepted"], tr["reject_reason"] = False, "bankrupt"
                rejected["bankrupt"] += 1
                continue
            if len(open_pos) >= self._max_open:
                tr["accepted"], tr["reject_reason"] = False, "slots"
                rejected["slots"] += 1
                continue
            used = sum(p["margin"] for p in open_pos)
            if used + tr["margin"] > eq_avail + 1e-9:
                tr["accepted"], tr["reject_reason"] = False, "margin"
                rejected["margin"] += 1
                continue
            tr["accepted"], tr["reject_reason"] = True, None
            accepted.append(tr)
            open_pos.append(tr)
        rejected["total"] = rejected["slots"] + rejected["margin"] + rejected["bankrupt"]
        return {"accepted": accepted, "rejected": rejected}

    # ── P2：权益路径回撤 ─────────────────────────────────
    def _equity_dd(self, accepted: List[Dict[str, Any]],
                   klines: Dict[str, List[Tuple]], base_capital: float) -> Dict[str, Any]:
        empty = {"max_drawdown_usdt": 0.0, "max_drawdown_pct": 0.0,
                 "first_breach_10pct_ts": None, "bankrupt_ts": None}
        if not accepted:
            return empty
        closes = {sym: ([c[0] for c in cs], [c[4] for c in cs]) for sym, cs in klines.items()}
        symbols = {t["symbol"] for t in accepted}
        last_candle = max((klines[s][-1][0] for s in symbols
                           if klines.get(s)), default=0)
        start = min(t["entry_ts"] for t in accepted) // 60_000 * 60_000
        end = max(last_candle, max((t["exit_ts"] or 0) for t in accepted))
        if end < start:
            return empty
        closed_ev = sorted((t for t in accepted if t["exit_ts"] is not None),
                           key=lambda t: t["exit_ts"])
        ptr, realized = 0, base_capital
        peak, max_dd, first_breach, bankrupt_ts = base_capital, 0.0, None, None
        t = start
        while t <= end:
            while ptr < len(closed_ev) and closed_ev[ptr]["exit_ts"] <= t:
                realized += _num(closed_ev[ptr].get("net"))
                ptr += 1
            eq = realized
            for tr in accepted:
                if tr["entry_ts"] <= t and (tr["exit_ts"] is None or t < tr["exit_ts"]):
                    eq += self._upnl(tr, t, closes)
            peak = max(peak, eq)
            dd = peak - eq
            max_dd = max(max_dd, dd)
            if peak > 0 and dd / peak >= 0.10 and first_breach is None:
                first_breach = t
            if eq <= 0:
                return {"max_drawdown_usdt": round(peak, 6), "max_drawdown_pct": 100.0,
                        "first_breach_10pct_ts": first_breach, "bankrupt_ts": t}
            t += 60_000
        return {"max_drawdown_usdt": round(max_dd, 6),
                "max_drawdown_pct": round(max_dd / peak * 100.0, 4) if peak > 0 else 0.0,
                "first_breach_10pct_ts": first_breach, "bankrupt_ts": bankrupt_ts}

    # ── P3/P6：指标与分组 ────────────────────────────────
    def _metrics(self, accepted: List[Dict[str, Any]], dd: Dict[str, Any]) -> Dict[str, Any]:
        closed = [t for t in accepted if t.get("exit_reason")]
        nets = [_num(t.get("net")) for t in closed]
        net_sum = sum(nets)
        bps = [_num(t.get("ret_bps")) for t in closed]
        notional_sum = sum(t["notional"] for t in closed)
        gross_sum = sum(_num(t.get("gross")) for t in closed)
        cost_sum = sum(_num(t.get("cost_total")) for t in closed)
        sl_trades = [t for t in closed if t["exit_reason"] == "sl"]
        sl_never = sum(1 for t in sl_trades if _num(t.get("mfe_pct")) <= 0)
        return {
            "filled": len(accepted),
            "closed": len(closed),
            "wins": sum(1 for v in nets if v > 0),
            "win_rate": round(sum(1 for v in nets if v > 0) / len(closed), 4) if closed else 0.0,
            "sum_net": round(net_sum, 6),
            "mean_net": round(net_sum / len(closed), 6) if closed else 0.0,
            "mean_net_bps": round(sum(bps) / len(bps), 4) if bps else 0.0,
            "weighted_bps": round(net_sum / notional_sum * 1e4, 4) if notional_sum > 0 else 0.0,
            "gross_sum": round(gross_sum, 6),
            "cost_sum": round(cost_sum, 6),
            "cost_gross_ratio": round(cost_sum / gross_sum, 6) if gross_sum > 0 else 0.0,
            "sl_trades": len(sl_trades),
            "sl_never_profitable_ratio": round(sl_never / len(sl_trades), 4)
            if sl_trades else 0.0,
            "max_drawdown_usdt": dd["max_drawdown_usdt"],
            "max_drawdown_pct": dd["max_drawdown_pct"],
            "first_breach_10pct_ts": dd["first_breach_10pct_ts"],
            "bankrupt_ts": dd["bankrupt_ts"],
        }

    @staticmethod
    def _groups(accepted: List[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for t in accepted:
            g = out.setdefault(t[key], {"n": 0, "closed": 0, "sum_net": 0.0,
                                        "sl": 0, "tp": 0, "time": 0, "open": 0})
            g["n"] += 1
            if not t.get("exit_reason"):
                g["open"] += 1
                continue
            g["closed"] += 1
            g["sum_net"] = round(g["sum_net"] + _num(t.get("net")), 6)
            if t["exit_reason"] in ("sl", "tp", "time"):
                g[t["exit_reason"]] += 1
        for g in out.values():
            g["mean_net"] = round(g["sum_net"] / g["closed"], 6) if g["closed"] else 0.0
        return out

    # ── P7：参考漂移观测（non-gating）────────────────────
    @staticmethod
    def _ref_drift(accepted: List[Dict[str, Any]]) -> Dict[str, Any]:
        entry, exit_ = [], []
        for t in accepted:
            if t.get("entry_fee_rate") == DEFAULT_FEE_MAKER and t.get("entry_ref_open"):
                entry.append(abs(t["entry_price"] - t["entry_ref_open"])
                             / t["entry_price"] * 1e4)
            if t.get("exit_reason") in ("sl", "time") and t.get("exit_ref_close"):
                exit_.append(abs(t["exit_price"] - t["exit_ref_close"])
                             / t["exit_price"] * 1e4)
        return {"entry": {"samples": len(entry), "p50_bp": _pct(entry, 0.5),
                          "p90_bp": _pct(entry, 0.9)},
                "exit": {"samples": len(exit_), "p50_bp": _pct(exit_, 0.5),
                         "p90_bp": _pct(exit_, 0.9)},
                "note": "observational only (non-gating): entry vs first 1m open after "
                        "signal; exit(SL/time) vs exit bar close"}

    # ── 主流程 ───────────────────────────────────────────
    def simulate(self, intents: Iterable[Dict[str, Any]],
                 klines_by_symbol: Dict[str, Sequence[Any]],
                 base_capital: float = DEFAULT_BASE_CAPITAL,
                 mode: str = "limit",
                 atr15m_by_symbol: Optional[Dict[str, Sequence[Any]]] = None) -> Dict[str, Any]:
        if mode not in ("limit", "market"):
            raise ValueError(f"unknown mode: {mode}")
        klines: Dict[str, List[Tuple]] = {
            sym: [c for c in (_candle(r) for r in rows or []) if c]
            for sym, rows in (klines_by_symbol or {}).items()
        }
        base = _num(base_capital, DEFAULT_BASE_CAPITAL) or DEFAULT_BASE_CAPITAL
        raw_res = self._raw_trades(intents, klines, atr15m_by_symbol or {}, mode)
        port = self._portfolio_pass(raw_res["trades"], klines, base)
        dd = self._equity_dd(port["accepted"], klines, base)
        metrics = self._metrics(port["accepted"], dd)
        return {
            "mode": mode,
            "would_trade": len(raw_res["trades"]) + raw_res["unfilled"]
            + raw_res["invalid"],
            "filled": len(port["accepted"]),
            "filled_raw": len(raw_res["trades"]),
            "closed": metrics["closed"],
            "open": sum(1 for t in port["accepted"] if not t.get("exit_reason")),
            "unfilled": raw_res["unfilled"],
            "invalid": raw_res["invalid"],
            "skipped_not_eligible": raw_res["skipped"],
            "capacity_rejected": port["rejected"],
            "atr_fallback": raw_res["atr_fallback"],
            "trades": raw_res["trades"],
            "metrics": metrics,
            "by_strategy": self._groups(port["accepted"], "strategy"),
            "by_symbol": self._groups(port["accepted"], "symbol"),
            "ref_drift": self._ref_drift(port["accepted"]),
        }
