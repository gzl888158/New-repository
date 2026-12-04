"""纸面撮合与账户：现金账、FIFO 回合、杠杆/敞口/保证金校验、爆仓处置。

关键口径：
- 手续费按名义成交额逐边计提（taker 0.05% / maker 0.02% 默认）；
- 权益 = 现金 + Σ 持仓数量 × 中间价（持仓为带符号基础币数量）；
- 保证金近似：已用 = 总名义 / 杠杆上限，剩余可用 >= 权益 × min_free_margin_pct；
- 爆仓：权益 <= 总名义 × 维持保证金率 → 全平（纸面 L0 的最后一层）。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

from .feed import Instrument


class OrderRejected(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Lot:
    qty: float            # 带符号：正=多，负=空
    px: float
    fee_per_unit: float
    strategy: str
    ts: float


@dataclass
class Fill:
    ts: float
    symbol: str
    side: str             # buy/sell（动作方向）
    qty: float            # 基础币数量（正数）
    px: float
    fee: float
    kind: str             # taker/maker
    strategy: str
    tag: str
    latency_ms: float
    cash_after: float
    equity_after: float


@dataclass
class RoundTrip:
    symbol: str
    strategy: str
    direction: int        # 1 多 / -1 空
    qty: float
    open_px: float
    close_px: float
    open_ts: float
    close_ts: float
    gross: float
    fees: float
    net: float


@dataclass
class PaperSnapshot:
    ts: float
    equity: float
    cash: float
    gross_notional: float
    leverage: float
    positions: Dict[str, float]
    symbol_notional: Dict[str, float]
    orders_ts: List[float] = field(default_factory=list)
    liquidated: bool = False


class PaperBroker:
    def __init__(self, initial_equity: float, taker_fee: float, maker_fee: float,
                 min_notional_usdt: float, maintenance_margin_rate: float,
                 instruments: Optional[Dict[str, Instrument]] = None) -> None:
        self.initial_equity = float(initial_equity)
        self.cash = float(initial_equity)
        self.taker_fee = float(taker_fee)
        self.maker_fee = float(maker_fee)
        self.min_notional_usdt = float(min_notional_usdt)
        self.maintenance_margin_rate = float(maintenance_margin_rate)
        self.instruments: Dict[str, Instrument] = instruments or {}
        self.positions: Dict[str, float] = {}
        self.lots: Dict[str, Deque[Lot]] = {}
        self.fills: List[Fill] = []
        self.round_trips: List[RoundTrip] = []
        self.fees_total = 0.0
        self.liquidated = False
        self.halt_reason: Optional[str] = None

    # ---- 账户口径 ---------------------------------------------------
    def position(self, symbol: str) -> float:
        return self.positions.get(symbol, 0.0)

    def equity(self, mids: Dict[str, float]) -> float:
        total = self.cash
        for symbol, qty in self.positions.items():
            mid = mids.get(symbol)
            if mid is None:
                raise OrderRejected(f"mid_missing:{symbol}")
            total += qty * mid
        return total

    def gross_notional(self, mids: Dict[str, float]) -> float:
        total = 0.0
        for symbol, qty in self.positions.items():
            mid = mids.get(symbol)
            if mid is None:
                raise OrderRejected(f"mid_missing:{symbol}")
            total += abs(qty) * mid
        return total

    def snapshot(self, mids: Dict[str, float], ts: float) -> PaperSnapshot:
        equity = self.equity(mids)
        gross = self.gross_notional(mids)
        return PaperSnapshot(
            ts=ts, equity=equity, cash=self.cash, gross_notional=gross,
            leverage=(gross / equity if equity > 0 else float("inf")),
            positions=dict(self.positions),
            symbol_notional={s: abs(q) * mids[s] for s, q in self.positions.items() if s in mids},
            liquidated=self.liquidated,
        )

    # ---- 校验 -------------------------------------------------------
    def check_order(self, symbol: str, side: str, qty_base: float, price: float,
                    mids: Dict[str, float], leverage_cap: float,
                    symbol_cap_pct: float, min_free_margin_pct: float) -> None:
        if side not in ("buy", "sell"):
            raise OrderRejected(f"bad_side:{side}")
        if qty_base <= 0 or price <= 0:
            raise OrderRejected("non_positive_qty_or_price")
        instrument = self.instruments.get(symbol)
        if instrument is None:
            raise OrderRejected(f"instrument_unknown:{symbol}")
        contracts = instrument.base_to_contracts(qty_base)
        steps = contracts / instrument.lot_sz if instrument.lot_sz else -1
        if steps < 0 or abs(steps - round(steps)) > 1e-6:
            raise OrderRejected(f"lot_step:{contracts}")
        if contracts + 1e-9 < instrument.min_sz:
            raise OrderRejected(f"below_min_sz:{contracts}")
        notional = qty_base * price
        if notional < self.min_notional_usdt:
            raise OrderRejected(f"below_min_notional:{notional:.4f}")
        mid = mids.get(symbol)
        if mid is None or mid <= 0:
            raise OrderRejected(f"mid_missing:{symbol}")
        equity = self.equity(mids)
        if equity <= 0:
            raise OrderRejected("equity_non_positive")
        signed = qty_base if side == "buy" else -qty_base
        new_qty = self.position(symbol) + signed
        if abs(new_qty) * mid > symbol_cap_pct * equity:
            raise OrderRejected(
                f"symbol_cap:{symbol}:{abs(new_qty) * mid:.2f}>{symbol_cap_pct * equity:.2f}")
        gross_after = abs(new_qty) * mid
        for sym, qty in self.positions.items():
            if sym == symbol:
                continue
            m = mids.get(sym)
            if m is None:
                raise OrderRejected(f"mid_missing:{sym}")
            gross_after += abs(qty) * m
        if gross_after / leverage_cap > equity * (1.0 - min_free_margin_pct):
            raise OrderRejected(
                f"margin:{gross_after / leverage_cap:.2f}>={equity * (1.0 - min_free_margin_pct):.2f}")

    # ---- 成交 -------------------------------------------------------
    def fill(self, symbol: str, side: str, qty_base: float, px: float, *,
             kind: str, strategy: str, tag: str, latency_ms: float,
             ts: float, mids: Dict[str, float]) -> Fill:
        if self.liquidated:
            raise OrderRejected("liquidated")
        signed = qty_base if side == "buy" else -qty_base
        fee = abs(signed) * px * (self.taker_fee if kind == "taker" else self.maker_fee)
        self.cash += -signed * px - fee
        self.fees_total += fee
        self.positions[symbol] = self.position(symbol) + signed
        self._match_lots(symbol, signed, px, kind, strategy, ts)
        equity = self.equity(mids)
        fill = Fill(ts=ts, symbol=symbol, side=side, qty=qty_base, px=px, fee=fee,
                    kind=kind, strategy=strategy, tag=tag, latency_ms=latency_ms,
                    cash_after=self.cash, equity_after=equity)
        self.fills.append(fill)
        return fill

    def _match_lots(self, symbol: str, signed: float, px: float, kind: str,
                    strategy: str, ts: float) -> None:
        fee_rate = self.maker_fee if kind == "maker" else self.taker_fee
        fee_per_unit = fee_rate * px
        remaining = signed
        lots = self.lots.setdefault(symbol, deque())
        while remaining and lots and (lots[0].qty > 0) != (remaining > 0):
            lot = lots[0]
            matched = min(abs(lot.qty), abs(remaining))
            direction = 1 if lot.qty > 0 else -1
            gross = (px - lot.px) * matched * direction
            fees = matched * (lot.fee_per_unit + fee_per_unit)
            self.round_trips.append(RoundTrip(
                symbol=symbol, strategy=lot.strategy, direction=direction, qty=matched,
                open_px=lot.px, close_px=px, open_ts=lot.ts, close_ts=ts,
                gross=gross, fees=fees, net=gross - fees))
            if abs(lot.qty) <= matched + 1e-12:
                lots.popleft()
            else:
                lot.qty -= matched * direction
            remaining += matched * direction
        if abs(remaining) > 1e-12:
            lots.append(Lot(qty=remaining, px=px, fee_per_unit=fee_per_unit,
                            strategy=strategy, ts=ts))

    # ---- 爆仓/全平 --------------------------------------------------
    def maintenance_breached(self, mids: Dict[str, float]) -> bool:
        equity = self.equity(mids)
        gross = self.gross_notional(mids)
        return gross > 0 and equity <= gross * self.maintenance_margin_rate

    def close_all(self, touch: Dict[str, tuple], mids: Dict[str, float],
                  ts: float, reason: str) -> List[Fill]:
        """按对手价全平（taker）；touch[symbol] = (bid, ask)。"""
        fills: List[Fill] = []
        for symbol in list(self.positions):
            qty = self.positions.get(symbol, 0.0)
            if abs(qty) < 1e-12:
                continue
            bid, ask = touch[symbol]
            side = "sell" if qty > 0 else "buy"
            px = bid if side == "sell" else ask
            fills.append(self.fill(symbol, side, abs(qty), px, kind="taker",
                                   strategy="qbot_l0", tag=reason, latency_ms=0.0,
                                   ts=ts, mids=mids))
        self.liquidated = self.liquidated or reason == "liquidated"
        return fills
