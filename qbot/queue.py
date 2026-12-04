"""被动单队列模型（纸面简化但可证伪）：

- 下单时以盘口同侧一档挂单量的 depth_fraction 作为「前面排队量」；
- 只有与挂单方向相反的 taker 成交（卖单打 bid / 买单打 ask）且价格穿过挂单价，
  才消耗排队量，排完之后按剩余成交量逐笔被动成交（maker）；
- 不做撤单优先与隐藏量假设，宁严勿宽。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Sequence, Tuple

from .feed import Trade


@dataclass
class RestingOrder:
    order_id: str
    symbol: str
    side: str                 # buy / sell
    px: float
    qty: float                # 基础币总量
    strategy: str
    created_ts: float
    queue_ahead: float        # 基础币排队量
    filled: float = 0.0
    last_update_ts: float = 0.0
    ttl_ticks: int = 0
    placed_tick: int = 0

    @property
    def remaining(self) -> float:
        return max(0.0, self.qty - self.filled)

    @property
    def done(self) -> bool:
        return self.remaining <= 1e-12


class QueueModel:
    def place(self, order_id: str, symbol: str, side: str, px: float, qty: float,
              top_size_base: float, depth_fraction: float, ts: float,
              strategy: str) -> RestingOrder:
        fraction = min(max(depth_fraction, 0.0), 1.0)
        return RestingOrder(order_id=order_id, symbol=symbol, side=side, px=px,
                            qty=qty, strategy=strategy, created_ts=ts,
                            queue_ahead=max(0.0, top_size_base) * fraction)

    def on_trades(self, order: RestingOrder, trades: Sequence[Trade],
                  ct_val: float) -> List[Tuple[float, float]]:
        """返回本轮 [(成交基础币量, 成交价)]；成交价=挂单价（maker）。"""
        fills: List[Tuple[float, float]] = []
        if order.done:
            return fills
        for trade in trades:
            vol = max(0.0, trade.sz) * ct_val
            if vol <= 0:
                continue
            if order.side == "buy":
                eligible = trade.side == "sell" and trade.px <= order.px + 1e-12
            else:
                eligible = trade.side == "buy" and trade.px >= order.px - 1e-12
            if not eligible:
                continue
            if order.queue_ahead > 0:
                consumed = min(vol, order.queue_ahead)
                order.queue_ahead -= consumed
                vol -= consumed
            if vol <= 0:
                continue
            fill_qty = min(vol, order.remaining)
            if fill_qty <= 0:
                break
            order.filled += fill_qty
            order.last_update_ts = trade.ts_ms / 1000.0
            fills.append((fill_qty, order.px))
            if order.done:
                break
        return fills
