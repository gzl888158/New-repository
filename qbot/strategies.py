"""纸面高频策略集（v1）：动量爆发、短窗均值回归、被动双边报价。

策略只产出意向（Intent），撮合/费用/风控在 broker、queue、supervisor 三层。
每个策略自带持仓状态（按策略归因），平仓只平自己开出的量；broker 负责净额。
"""
from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

from .feed import Instrument, Ticker


@dataclass(frozen=True)
class Intent:
    symbol: str
    side: str            # buy / sell
    kind: str            # market / limit
    qty: float           # 基础币
    px: Optional[float]
    strategy: str
    tag: str
    ttl_ticks: int = 0


@dataclass
class MarketContext:
    symbol: str
    ticker: Ticker
    hist: Deque[float]
    tick_index: int
    position: float                 # 该标的净持仓（全策略合计）
    equity: float
    instrument: Instrument
    has_resting: bool = False       # 本策略在该标的是否已有挂单


def qty_from_usdt(instrument: Instrument, usdt: float, px: float) -> float:
    contracts = instrument.contracts_for_notional(usdt, px)
    return round(contracts * instrument.ct_val, 12)


@dataclass
class _State:
    direction: int = 0
    qty: float = 0.0
    entry_px: float = 0.0
    entry_tick: int = 0
    cooldown_until: int = 0


class MomentumBurst:
    name = "momentum"

    def __init__(self, params: dict) -> None:
        self.qty_usdt = float(params.get("qty_usdt", 25.0))
        self.lookback = int(params.get("lookback_ticks", 5))
        self.threshold_bps = float(params.get("threshold_bps", 8.0))
        self.tp_bps = float(params.get("take_profit_bps", 10.0))
        self.stop_bps = float(params.get("stop_bps", 8.0))
        self.max_hold = int(params.get("max_hold_ticks", 20))
        self._state: Dict[str, _State] = {}

    def on_tick(self, ctx: MarketContext) -> List[Intent]:
        st = self._state.setdefault(ctx.symbol, _State())
        mid = ctx.ticker.mid
        if st.direction:
            ret_bps = (mid / st.entry_px - 1.0) * 1e4 * st.direction
            held = ctx.tick_index - st.entry_tick
            if ret_bps <= -self.stop_bps or ret_bps >= self.tp_bps or held >= self.max_hold:
                side = "sell" if st.direction > 0 else "buy"
                intent = Intent(ctx.symbol, side, "market", st.qty, None,
                                self.name, "exit")
                st.direction = 0
                st.qty = 0.0
                st.cooldown_until = ctx.tick_index + 1
                return [intent]
            return []
        if ctx.tick_index < st.cooldown_until or len(ctx.hist) <= self.lookback:
            return []
        change_bps = (mid / ctx.hist[-1 - self.lookback] - 1.0) * 1e4
        if abs(change_bps) < self.threshold_bps:
            return []
        direction = 1 if change_bps > 0 else -1
        qty = qty_from_usdt(ctx.instrument, self.qty_usdt, mid)
        if qty <= 0:
            return []
        st.direction = direction
        st.qty = qty
        st.entry_px = mid
        st.entry_tick = ctx.tick_index
        side = "buy" if direction > 0 else "sell"
        return [Intent(ctx.symbol, side, "market", qty, None, self.name, "entry")]


class MeanReversion:
    name = "meanrev"

    def __init__(self, params: dict) -> None:
        self.qty_usdt = float(params.get("qty_usdt", 25.0))
        self.window = int(params.get("window", 30))
        self.z_entry = float(params.get("z_entry", 2.0))
        self.exit_z = float(params.get("exit_z", 0.5))
        self.max_hold = int(params.get("max_hold_ticks", 60))
        self._state: Dict[str, _State] = {}

    def _z(self, ctx: MarketContext) -> Optional[float]:
        if len(ctx.hist) < self.window:
            return None
        sample = list(ctx.hist)[-self.window:]
        mean = statistics.fmean(sample)
        std = statistics.pstdev(sample)
        if std <= 0:
            return None
        return (ctx.ticker.mid - mean) / std

    def on_tick(self, ctx: MarketContext) -> List[Intent]:
        st = self._state.setdefault(ctx.symbol, _State())
        z = self._z(ctx)
        if st.direction:
            held = ctx.tick_index - st.entry_tick
            if z is None or abs(z) <= self.exit_z or held >= self.max_hold:
                side = "sell" if st.direction > 0 else "buy"
                intent = Intent(ctx.symbol, side, "market", st.qty, None,
                                self.name, "exit")
                st.direction = 0
                st.qty = 0.0
                st.cooldown_until = ctx.tick_index + 1
                return [intent]
            return []
        if z is None or ctx.tick_index < st.cooldown_until or abs(z) < self.z_entry:
            return []
        direction = -1 if z > 0 else 1
        qty = qty_from_usdt(ctx.instrument, self.qty_usdt, ctx.ticker.mid)
        if qty <= 0:
            return []
        st.direction = direction
        st.qty = qty
        st.entry_px = ctx.ticker.mid
        st.entry_tick = ctx.tick_index
        side = "buy" if direction > 0 else "sell"
        return [Intent(ctx.symbol, side, "market", qty, None, self.name, "entry")]


class MakerQuote:
    name = "maker"

    def __init__(self, params: dict) -> None:
        self.qty_usdt = float(params.get("qty_usdt", 20.0))
        self.offset_bps = float(params.get("offset_bps", 1.0))
        self.ttl_ticks = int(params.get("ttl_ticks", 5))
        self.inventory_skew = float(params.get("inventory_skew", 0.5))

    def on_tick(self, ctx: MarketContext) -> List[Intent]:
        if ctx.has_resting:
            return []
        inst = ctx.instrument
        mid = ctx.ticker.mid
        qty = qty_from_usdt(inst, self.qty_usdt, mid)
        if qty <= 0:
            return []
        offset = mid * self.offset_bps / 1e4
        bid_px = inst.round_price(ctx.ticker.bid - offset)
        ask_px = inst.round_price(ctx.ticker.ask + offset)
        if bid_px <= 0 or ask_px <= bid_px:
            return []
        intents: List[Intent] = []
        pos_notional = ctx.position * mid
        cap = self.qty_usdt * max(self.inventory_skew, 0.0)
        if pos_notional < cap:
            intents.append(Intent(ctx.symbol, "buy", "limit", qty, bid_px,
                                  self.name, "quote", self.ttl_ticks))
        if pos_notional > -cap:
            intents.append(Intent(ctx.symbol, "sell", "limit", qty, ask_px,
                                  self.name, "quote", self.ttl_ticks))
        return intents


def build_strategies(cfg: Dict[str, object]) -> List[object]:
    """按配置构建启用的策略实例。"""
    out: List[object] = []
    for name, raw in cfg.items():
        params = raw.params if hasattr(raw, "params") else dict(raw)  # type: ignore[union-attr]
        if not params.get("enabled", False):
            continue
        if name == "momentum":
            out.append(MomentumBurst(params))
        elif name == "meanrev":
            out.append(MeanReversion(params))
        elif name == "maker":
            out.append(MakerQuote(params))
        else:
            raise ValueError(f"unknown_strategy:{name}")
    return out
