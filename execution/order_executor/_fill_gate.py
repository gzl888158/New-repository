"""未成交入场单落库门禁：仅确认未成交且仍在追踪时写 pending_fill（ghost_close 源头修复）。
其余情况（已成交/状态未知/查询异常/追踪已消费）照旧 open（fail-open）。
"""
from datetime import datetime

from loguru import logger

PENDING_FILL = "pending_fill"


class FillGateMixin:
    def _save_entry_trade_record(self, trade, exchange_order_id, defer_conditional):
        """未成交入场单降级 pending_fill，其余照旧 open。"""
        active = getattr(self, "_active_orders", None) or {}
        status = PENDING_FILL if defer_conditional and exchange_order_id in active else "open"
        trade["status"] = status
        self.sqlite_storage.save_trade_record(trade)
        # 写库与追踪循环竞态：写前追踪已消费该单则无法确认结果，fail-open 转回 open
        if status == PENDING_FILL and exchange_order_id not in active:
            self.sqlite_storage.update_trade_record(exchange_order_id, {"status": "open"})

    def _pending_fill_ids(self):
        try:
            return {r.get("id") for r in self.sqlite_storage.get_trade_records_by_status(PENDING_FILL)}
        except Exception:
            return set()

    def _promote_pending_fill_record(self, exchange_order_id, filled_qty, filled_price, order_info):
        """成交确认后转正 open，并按实际成交量校准数量/保证金。"""
        if exchange_order_id not in self._pending_fill_ids():
            return
        updates = {"status": "open", "filled_price": float(filled_price or 0)}
        try:
            coins = float(self.okx_client.contracts_to_coins(
                order_info["symbol"], float(filled_qty or 0)
            ))
            updates["quantity"] = coins
            updates["margin"] = coins * updates["filled_price"] / float(order_info["leverage"])
        except Exception:
            pass
        try:
            self.sqlite_storage.update_trade_record(exchange_order_id, updates)
        except Exception as e:
            logger.debug(f"promote pending_fill skipped: {exchange_order_id} {e}")

    def _close_pending_fill_record(self, exchange_order_id, reason="canceled"):
        """撤单/终态未成交：清理 pending_fill 记录，不再进入 ghost_close 统计。"""
        if exchange_order_id not in self._pending_fill_ids():
            return
        try:
            self.sqlite_storage.update_trade_record(exchange_order_id, {
                "status": "closed", "close_time": datetime.now().isoformat(),
                "exit_reason": reason, "pnl": 0.0, "pnl_percent": 0.0})
        except Exception as e:
            logger.debug(f"close pending_fill skipped: {exchange_order_id} {e}")
