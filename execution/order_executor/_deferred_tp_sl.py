"""延后 TP/SL 挂单（DeferredTpSlMixin）。

背景：入场限价单/post_only 单在提交后可能立即被交易所撤销（穿价）或长时间不成交。
若在下单后立刻挂 TP/SL，会留下无持仓的孤儿条件单（实盘已出现 4 笔 live conditional）。

约定：入场单未确认成交（fill_sz == 0）时只登记载荷，由成交跟踪循环在确认成交后
按实际成交量补挂保护单；订单终态未成交则丢弃载荷。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from loguru import logger


class DeferredTpSlMixin:
    """未成交入场单的 TP/SL 延后登记与补挂。"""

    def _deferred_store(self) -> Dict[str, Dict[str, Any]]:
        store = getattr(self, "_deferred_conditional", None)
        if store is None:
            store = {}
            self._deferred_conditional = store
        return store

    def _defer_conditional(self, exchange_order_id: str, order_data: Dict[str, Any],
                           symbol: str, prefetched_ticker: Optional[Dict[str, Any]] = None) -> None:
        """登记延后的 TP/SL 载荷：入场限价单成交确认后再挂保护单。"""
        self._deferred_store()[exchange_order_id] = {
            "order_data": dict(order_data),
            "symbol": symbol,
            "prefetched_ticker": prefetched_ticker,
        }
        logger.info(
            f"TP/SL deferred for {symbol} (order {exchange_order_id}) until fill confirmed"
        )

    def _flush_deferred_conditional(self, exchange_order_id: str, filled_qty: float = 0.0) -> bool:
        """成交确认后补挂延后的 TP/SL。

        filled_qty 为合约张数（OKX accFillSz），>0 时用于把挂单数量校准为实际成交量。
        """
        payload = self._deferred_store().pop(exchange_order_id, None)
        if not payload:
            return False
        order_data = payload["order_data"]
        symbol = payload["symbol"]
        if filled_qty > 0:
            try:
                coins = self.okx_client.contracts_to_coins(symbol, filled_qty)
                if coins > 0:
                    order_data["quantity"] = coins
            except Exception as e:
                logger.debug(f"Deferred TP/SL qty calibration failed for {symbol}: {e}")
        task = asyncio.create_task(
            self._place_conditional_orders_async(
                order_data, exchange_order_id, symbol, payload.get("prefetched_ticker")
            )
        )
        self._tp_sl_background_tasks.add(task)
        task.add_done_callback(self._on_tp_sl_task_done)
        logger.info(
            f"TP/SL flushed after fill confirmation for {symbol} "
            f"(order {exchange_order_id}, qty={order_data.get('quantity')})"
        )
        return True
