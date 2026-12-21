"""Post-order operations, conditional orders async, emergency stop loss, TP/SL task callbacks."""
import asyncio
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger


class PostOrderOpsMixin:
    """Post-order operations, conditional orders async, emergency stop loss, TP/SL task callbacks."""

    async def _post_order_operations(
        self,
        order_data: Dict[str, Any],
        exchange_order_id: str,
        is_close_signal: bool,
        symbol: str,
        strategy_name: str,
        direction: str,
        order_type: str,
        signal_type: str,
        quantity: float,
        price: float,
        leverage: int,
        fill_px: float,
        prefetched_ticker: Optional[Dict[str, Any]] = None,
        defer_conditional: bool = False,
    ):
        """P0-后置操作：条件单挂单（异步） + 交易记录落盘（同步，5s 超时保护）

        defer_conditional=True 表示入场单尚未成交（限价/post_only），
        此时不挂 TP/SL，由成交跟踪循环确认成交后补挂；记录状态由 FillGateMixin 门禁。
        """
        if not is_close_signal and not defer_conditional:
            task = asyncio.create_task(
                self._place_conditional_orders_async(order_data, exchange_order_id, symbol, prefetched_ticker)
            )
            # P0-2: 存储任务引用并添加完成回调，防止异常静默丢失
            self._tp_sl_background_tasks.add(task)
            task.add_done_callback(self._on_tp_sl_task_done)
        elif defer_conditional:
            logger.info(f"Conditional orders skipped for {symbol} (order {exchange_order_id}): entry not filled yet")

        if not is_close_signal:
            taker_fee_rate = self.config.get("trading", {}).get("taker_fee_rate", 0.0005)
            est_open_fee = quantity * price * taker_fee_rate
            self._save_entry_trade_record({
                "id": exchange_order_id,
                "symbol": symbol,
                "strategy_name": strategy_name,
                "side": direction,
                "order_type": order_type,
                "signal_type": signal_type,
                "quantity": quantity,
                "price": price,
                "filled_price": fill_px if fill_px > 0 else 0,
                "leverage": leverage,
                "margin": quantity * price / leverage,
                "pnl": 0,
                "pnl_percent": 0,
                "fees": est_open_fee,
                "create_time": datetime.now(),
                "trace_id": order_data.get("trace_id", "")
            }, exchange_order_id, defer_conditional)

    async def _place_conditional_orders_async(
        self,
        order_data: Dict[str, Any],
        exchange_order_id: str,
        symbol: str,
        prefetched_ticker: Optional[Dict[str, Any]] = None,
    ):
        """P0-1: 异步 TP/SL 挂单 — 后台任务立即发出，异常在此消化，不阻塞开仓主流程。"""
        try:
            cond_result = await self._place_conditional_orders(order_data, exchange_order_id, prefetched_ticker)
            failed_sl = order_data.get("stop_loss") and not cond_result.get("sl_placed", False)
            failed_tp = order_data.get("take_profit") and not cond_result.get("tp_placed", False)

            if cond_result.get("error"):
                logger.error(
                    f"Conditional order error for {symbol} (order={exchange_order_id}): "
                    f"{cond_result['error']}"
                )
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="tp_sl_error",
                            message=f"{symbol} 条件单挂单失败: {cond_result['error']}",
                            severity="WARNING",
                            symbol=symbol,
                            metadata={
                                "exchange_order_id": exchange_order_id,
                                "failed_sl": failed_sl,
                                "failed_tp": failed_tp,
                            },
                        )
                    except Exception as e:
                        logger.debug(f"TP/SL error alert failed for {symbol}: {e}")

            if failed_sl or failed_tp:
                logger.warning(
                    f"Conditional orders partially failed for {symbol} "
                    f"(SL={failed_sl}, TP={failed_tp}), starting background retry"
                )
                if failed_sl:
                    await self._place_emergency_stop_loss(order_data, symbol)
                task = asyncio.create_task(
                    self._retry_conditional_orders_background(
                        order_data, exchange_order_id, symbol, failed_sl, failed_tp
                    )
                )
                # P0-2: 存储重试任务引用并添加完成回调
                self._tp_sl_background_tasks.add(task)
                task.add_done_callback(self._on_tp_sl_task_done)
        except Exception as e:
            logger.error(f"Unexpected error in _place_conditional_orders_async for {symbol}: {e}", exc_info=True)
            if self._alert_manager:
                try:
                    await self._alert_manager.send_alert(
                        alert_type="tp_sl_error",
                        message=f"{symbol} 条件单异步任务异常: {e}",
                        severity="WARNING",
                        symbol=symbol,
                        metadata={"exchange_order_id": exchange_order_id},
                    )
                except Exception as e:
                    logger.debug(f"TP/SL error alert failed: {e}")
            # r199：异常路径也必须进入保护恢复。旧行为只告警就返回，r197 NameError 期间
            # 新仓完全没有 TP/SL、也没有重试/紧急止损；与部分失败路径共用同一兜底。
            failed_sl = bool(order_data.get("stop_loss"))
            failed_tp = bool(order_data.get("take_profit"))
            if failed_sl or failed_tp:
                try:
                    if failed_sl:
                        await self._place_emergency_stop_loss(order_data, symbol)
                    task = asyncio.create_task(
                        self._retry_conditional_orders_background(
                            order_data, exchange_order_id, symbol, failed_sl, failed_tp
                        )
                    )
                    self._tp_sl_background_tasks.add(task)
                    task.add_done_callback(self._on_tp_sl_task_done)
                except Exception as recovery_error:
                    logger.error(
                        f"Conditional-order exception recovery failed for {symbol}: {recovery_error}"
                    )

    def _on_tp_sl_task_done(self, task: asyncio.Task):
        """P0-2: TP/SL 后台任务完成回调 — 记录异常并从追踪集合中移除"""
        self._tp_sl_background_tasks.discard(task)
        if task.cancelled():
            logger.debug("TP/SL background task cancelled")
        elif task.exception():
            exc = task.exception()
            logger.error(f"TP/SL background task failed with exception: {exc}", exc_info=task)

    async def _retry_conditional_orders_background(
        self,
        order_data: Dict[str, Any],
        exchange_order_id: str,
        symbol: str,
        failed_sl: bool,
        failed_tp: bool,
        max_retries: int = 3,
    ):
        """P0-后台重试条件单：指数退避重试失败的TP/SL，确保持仓有保护"""
        retry_delays = [0.5, 1.5, 4]
        for attempt in range(max_retries):
            try:
                await asyncio.sleep(retry_delays[attempt])
                logger.info(
                    f"Background retry {attempt + 1}/{max_retries} for {symbol} conditional orders "
                    f"(SL={failed_sl}, TP={failed_tp})"
                )

                exchange_positions = await asyncio.to_thread(self._get_positions_checked)
                position_exists = False
                if exchange_positions is not None:
                    for p in exchange_positions:
                        if p.get("instId", "") == symbol and abs(float(p.get("pos", 0) or 0)) > 0:
                            position_exists = True
                            break

                if not position_exists:
                    logger.info(f"Background retry: {symbol} position no longer exists, skipping retry")
                    return

                # P0-全局限频：条件单重试也受滑动窗口限流保护
                rate_wait = await self._acquire_retry_rate_slot()
                if rate_wait > 0:
                    logger.info(f"Background retry: rate-limited, waiting {rate_wait:.1f}s before retry for {symbol}")
                    await asyncio.sleep(rate_wait)

                if failed_sl and order_data.get("stop_loss"):
                    sl_placed = await self._place_stop_loss(order_data, order_data["stop_loss"])
                    if sl_placed:
                        logger.info(f"Background retry: SL placed successfully for {symbol}")
                        failed_sl = False

                if failed_tp and order_data.get("take_profit"):
                    tp_placed = await self._place_staged_take_profit(
                        order_data, order_data["take_profit"], order_data.get("entry_price") or order_data.get("price")
                    )
                    if tp_placed:
                        logger.info(f"Background retry: TP placed successfully for {symbol}")
                        failed_tp = False

                if not failed_sl and not failed_tp:
                    logger.info(f"Background retry: All conditional orders placed for {symbol}")
                    if self._alert_manager:
                        try:
                            await self._alert_manager.send_alert(
                                "conditional_orders_recovered",
                                f"{symbol} 条件单后台重试成功 (order={exchange_order_id})",
                                severity="INFO",
                                symbol=symbol,
                                metadata={"order_id": exchange_order_id, "attempts": attempt + 1},
                            )
                        except Exception as e:
                            logger.debug(f"Conditional orders recovered alert failed: {e}")
                    return

            except Exception as e:
                logger.error(f"Background retry {attempt + 1} failed for {symbol}: {e}")

        logger.error(
            f"Background retry EXHAUSTED for {symbol} conditional orders "
            f"(SL={failed_sl}, TP={failed_tp}). Position is UNPROTECTED!"
        )
        if self._alert_manager:
            try:
                await self._alert_manager.send_alert(
                    "conditional_orders_retry_exhausted",
                    f"{symbol} 条件单重试{max_retries}次后仍失败，持仓无保护！需人工干预",
                    severity="CRITICAL",
                    symbol=symbol,
                    metadata={
                        "order_id": exchange_order_id,
                        "sl_failed": failed_sl,
                        "tp_failed": failed_tp,
                    },
                )
            except Exception as e:
                logger.error(f"Failed to send conditional orders retry exhausted alert: {e}")

    async def _place_emergency_stop_loss(self, order_data: Dict[str, Any], symbol: str):
        """P0-1: SL 失败后挂入场价 ±10% 的紧急止损，重试窗口内兜底，成功后由心跳清理。"""
        try:
            entry_price = float(order_data.get("entry_price") or order_data.get("price") or 0)
            direction = order_data.get("direction", "")
            if entry_price <= 0 or not direction:
                return

            emergency_pct = 0.10
            if direction in ("long", "buy"):
                emergency_price = round(entry_price * (1 - emergency_pct), 6)
            else:
                emergency_price = round(entry_price * (1 + emergency_pct), 6)

            placed = await self._place_stop_loss(order_data, emergency_price)
            if placed:
                logger.warning(
                    f"Emergency SL placed for {symbol}: {emergency_price:.6f} "
                    f"(entry={entry_price:.6f}, -{emergency_pct:.0%})"
                )
        except Exception as e:
            logger.debug(f"Emergency SL placement skipped for {symbol}: {e}")
