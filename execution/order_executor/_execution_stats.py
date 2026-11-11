"""Execution statistics, callbacks, active order tracking, fill receipts, quality reports."""
import asyncio
from datetime import datetime
from typing import Dict, Any
from loguru import logger


class ExecutionStatsMixin:
    """Execution statistics, callbacks, active order tracking, fill receipts, quality reports."""

    def get_execution_stats(self) -> Dict[str, Any]:
        """获取执行引擎统计信息"""
        stats = dict(self._execution_stats)
        stats.update({
            "active_orders": len(self._active_orders),
            "partial_fills_pending": len(self._partial_fill_tracker),
            "clordid_cache_size": len(self._sent_clordids),
            "symbol_fail_states": len(self._symbol_fail_state),
            # 方案A观测指标：活跃订单落盘开关 + 全量对账补发的回执数
            "persist_active_orders": self._persist_active_orders,
            "fill_receipt_recovered": self._fill_receipt_recovered,
            "timestamp": datetime.now().isoformat(),
        })
        return stats

    def register_position_cleanup_callback(self, callback):
        """注册持仓清理回调函数（策略注册自己的状态清理逻辑）"""
        self._position_cleanup_callbacks.append(callback)

    def register_fill_callback(self, callback):
        """注册成交回执回调函数（ghost_close 专项 Phase 1：订单完全成交时通知策略）"""
        self._fill_callbacks.append(callback)

    def _notify_fill_callbacks(self, fill_payload: Dict[str, Any]):
        """通知所有注册的成交回执回调"""
        for callback in self._fill_callbacks:
            try:
                callback(fill_payload)
            except Exception as e:
                logger.error(f"Fill callback error: {e}")

    # ═══════════════════════════════════════════════════════════════
    # 方案A：fill 回执丢失根因修复（活跃订单落盘 + 重启恢复 + 全量对账补回执）
    # ═══════════════════════════════════════════════════════════════

    def _restore_active_orders(self):
        """启动时从 SQLite 恢复落盘的活跃订单，根治「重启 _active_orders 内存态清空
        导致成交回执永久丢失」这一最严重根因（丢失点 #1）。

        恢复后由现有 `_order_tracking_loop` 每 1s 调用 `_track_active_orders` 自动接管，
        对恢复的 pending 订单逐个检测 filled 并走完整成交处理（含回执桥）。
        """
        if not self._persist_active_orders or not self.sqlite_storage:
            return
        try:
            restored = self.sqlite_storage.load_active_orders()
            if not restored:
                return
            # 仅恢复仍在 pending 的订单；已标记 filled/cancelled 的陈旧记录跳过并清理
            stale = []
            for exchange_order_id, order_info in restored.items():
                status = order_info.get("status", "pending")
                if status in ("filled", "cancelled", "failed"):
                    stale.append(exchange_order_id)
                    continue
                order_info.setdefault("status", "pending")
                # 落盘时 create_time 是 datetime，JSON 序列化后变字符串；恢复需反序列化，
                # 否则超时撤单的 elapsed 恒为 0，重启后过期挂单永不撤销。
                ct = order_info.get("create_time")
                if isinstance(ct, str):
                    try:
                        order_info["create_time"] = datetime.fromisoformat(ct)
                    except (ValueError, TypeError):
                        order_info["create_time"] = datetime.now()
                elif ct is None:
                    order_info["create_time"] = datetime.now()
                self._active_orders[exchange_order_id] = order_info
            for sid in stale:
                self.sqlite_storage.delete_active_order(sid)
            if self._active_orders:
                logger.info(
                    f"[fill-receipt-A] restored {len(self._active_orders)} active orders "
                    f"from disk (persist_active_orders on)"
                )
        except Exception as e:
            logger.warning(f"_restore_active_orders failed: {e}")

    def _persist_active_order(self, exchange_order_id: str, order_info: Dict[str, Any]):
        """落盘活跃订单（下单成功进入 pending 时调用）。幂等、异步失败静默。"""
        if not self._persist_active_orders or not self.sqlite_storage:
            return
        try:
            self.sqlite_storage.save_active_order(exchange_order_id, order_info)
        except Exception as e:
            logger.warning(f"_persist_active_order failed for {exchange_order_id}: {e}")

    def _remove_active_order(self, exchange_order_id: str):
        """删除落盘的活跃订单（订单已成交/撤单/失败时调用）。"""
        if not self._persist_active_orders or not self.sqlite_storage:
            return
        try:
            self.sqlite_storage.delete_active_order(exchange_order_id)
        except Exception as e:
            logger.warning(f"_remove_active_order failed for {exchange_order_id}: {e}")

    async def _reconcile_fill_receipts(self):
        """方案A：REST 全量对账，低频补发因轮询间隙成交 / REST 失败 / 重启时间窗遗漏
        而丢失的成交回执（覆盖丢失点 #2/#3/#4，并加速重启后的回执恢复）。

        仅对 `_active_orders` 中仍 pending、但交易所已成交（filled / 部分成交）的订单补发回执；
        策略侧 `on_order_filled` 通过 `pending_entries.pop` 幂等消费，重复补发无害。
        补发后仅打「fill_reconciled」标记避免本方法重复补发，订单的完整成交记账
        （record_fill/update_status/资金费/写 trade_records）仍由 `_track_active_orders` 完成。
        """
        if not self._persist_active_orders or not self._active_orders:
            return
        try:
            if not hasattr(self.okx_client, "get_order_history"):
                return
            # 修复4：state="" 不过滤状态，拉取全部历史订单，覆盖部分平仓场景——
            # 部分成交后撤剩余（state=canceled 且 accFillSz>0）或仍部分成交（state=partially_filled）
            # 的平仓单，其部分成交回执此前因仅取 state=filled 而永久丢失。
            orders = await asyncio.to_thread(self.okx_client.get_order_history, limit=100, state="")
            if not orders:
                return
            for order in orders:
                exchange_order_id = order.get("ordId", "")
                if not exchange_order_id:
                    continue
                state = order.get("state", "")
                acc_fill = float(order.get("accFillSz", "0") or 0)
                fill_sz = float(order.get("fillSz", "0") or 0)
                # 有成交：filled，或部分成交（accFillSz>0 覆盖 partially_filled / canceled 带部分成交）
                has_fill = state == "filled" or acc_fill > 0 or (state == "partially_filled" and fill_sz > 0)
                if not has_fill:
                    continue
                order_info = self._active_orders.get(exchange_order_id)
                if not order_info or order_info.get("fill_reconciled"):
                    continue
                avg_price = float(order.get("avgPx", "0") or 0)
                filled_qty = acc_fill or fill_sz or order_info.get("quantity", 0)
                self._notify_fill_callbacks({
                    "symbol": order_info.get("symbol", ""),
                    "direction": order_info.get("direction", ""),
                    "pos_side": order_info.get("pos_side", ""),
                    "signal_type": order_info.get("signal_type", ""),
                    "strategy_name": order_info.get("strategy_name", "grid"),
                    "filled_qty": filled_qty,
                    "avg_price": avg_price,
                    "quantity": order_info.get("quantity", 0),
                    "clOrdId": order_info.get("clOrdId", ""),
                    "exchange_order_id": exchange_order_id,
                    "reduce_only": order_info.get("reduce_only", False),
                })
                order_info["fill_reconciled"] = True
                self._fill_receipt_recovered += 1
                logger.info(
                    f"[fill-receipt-A] recovered fill receipt: {exchange_order_id} "
                    f"{order_info.get('symbol')} {order_info.get('strategy_name')} "
                    f"(state={state}, qty={filled_qty})"
                )
        except Exception as e:
            logger.warning(f"_reconcile_fill_receipts error: {e}")

    def register_strategy_pnl_callback(self, callback):
        """注册策略平仓盈亏回调（P1：策略日内亏损熔断等场景，平仓 PnL 计算完成后触发）"""
        self._strategy_pnl_callbacks.append(callback)

    def _notify_strategy_pnl_callbacks(self, strategy_name: str, symbol: str, pnl: float):
        """通知所有注册的策略平仓盈亏回调"""
        for callback in self._strategy_pnl_callbacks:
            try:
                callback(strategy_name, symbol, float(pnl))
            except Exception as e:
                logger.debug(f"Strategy PnL callback error: {e}")

    def get_execution_quality_report(self) -> Dict[str, Any]:
        """获取执行质量综合报告"""
        stats = self.get_execution_stats()

        # 计算关键指标
        total = stats["total_orders"]
        dups = stats["duplicate_prevented"]
        retries = stats["retry_count"]
        partials = stats["partial_fills"]
        partial_resolved = stats["partial_fill_resolved"]

        report = {
            "summary": {
                "total_orders": total,
                "duplicate_prevented": dups,
                "duplicate_rate": round(dups / max(total, 1), 4),
                "retry_count": retries,
                "retry_rate": round(retries / max(total, 1), 4),
                "partial_fills": partials,
                "partial_resolve_rate": round(partial_resolved / max(partials, 1), 4),
                "idempotency_hits": stats["idempotency_hits"],
            },
            "active": {
                "active_orders": stats["active_orders"],
                "partial_fills_pending": stats["partial_fills_pending"],
                "clordid_cache_size": stats["clordid_cache_size"],
                "symbol_fail_states": stats["symbol_fail_states"],
            },
            "quality_score": self._calculate_execution_quality_score(stats),
            "timestamp": stats["timestamp"],
        }
        return report

    def _calculate_execution_quality_score(self, stats: Dict[str, Any]) -> float:
        """计算执行质量评分（0-1）"""
        score = 1.0

        total = max(stats["total_orders"], 1)

        # 重复率扣分（>5%扣0.1）
        dup_rate = stats["duplicate_prevented"] / total
        if dup_rate > 0.05:
            score -= 0.1

        # 重试率扣分（>10%扣0.15）
        retry_rate = stats["retry_count"] / total
        if retry_rate > 0.1:
            score -= 0.15

        # 部分成交未解决扣分
        pending = stats["partial_fills_pending"]
        if pending > 0:
            score -= 0.05 * min(pending, 5)

        return max(0.0, score)

