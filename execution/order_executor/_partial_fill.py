"""Partial fill handling, cancel remaining, fallback market close."""
import asyncio
import math
import time
from typing import Any, Dict

from loguru import logger

from kernel.direction_unifier import DirectionUnifier
from kernel.unified_layer import EventType

from ._enums import PartialFillAction
from ._critical_io import critical_to_thread


class PartialFillMixin:
    """Partial fill handling, cancel remaining, fallback market close."""

    async def _handle_partial_fill(self, exchange_order_id: str,
                                        order_info: Dict[str, Any],
                                        filled_qty: float,
                                        total_qty: float,
                                        filled_price: float) -> bool:
            """处理部分成交：根据策略决定取消/重提/等待

            Returns:
                True: 部分成交已处理完毕
                False: 需要继续跟踪
            """
            # 已有成交即视为真实持仓：pending_fill 记录转正 open（按实际成交量校准），并补挂延后 TP/SL
            self._promote_pending_fill_record(exchange_order_id, filled_qty, filled_price, order_info)
            self._flush_deferred_conditional(exchange_order_id, filled_qty)
            if not self._partial_fill_enabled:
                return True  # 不处理部分成交

            remaining_qty = total_qty - filled_qty
            fill_ratio = filled_qty / total_qty if total_qty > 0 else 0

            symbol = order_info.get("symbol", "")
            clordid = order_info.get("clOrdId", "")

            self._execution_stats["partial_fills"] += 1

            logger.info(
                f"Partial fill detected: {symbol} ordId={exchange_order_id} "
                f"filled={filled_qty}/{total_qty} ({fill_ratio:.1%}) "
                f"remaining={remaining_qty}, price={filled_price:.4f}"
            )

            # 检查是否已有部分成交跟踪记录
            if clordid in self._partial_fill_tracker:
                tracker = self._partial_fill_tracker[clordid]
                tracker["filled_qty"] = filled_qty
                tracker["remaining_qty"] = remaining_qty
            else:
                self._partial_fill_tracker[clordid] = {
                    "symbol": symbol,
                    "exchange_order_id": exchange_order_id,
                    "total_qty": total_qty,
                    "filled_qty": filled_qty,
                    "remaining_qty": remaining_qty,
                    "filled_price": filled_price,
                    "action": self._partial_fill_action,
                    "start_time": time.time(),
                    "strategy_name": order_info.get("strategy_name", ""),
                }

            # 判断处理策略
            action = self._partial_fill_action

            # 成交率太低：直接取消剩余
            if fill_ratio < self._partial_fill_min_fill_ratio:
                action = PartialFillAction.CANCEL_REMAINING
                logger.info(
                    f"Partial fill ratio {fill_ratio:.1%} < min {self._partial_fill_min_fill_ratio:.1%}, "
                    f"cancelling remaining"
                )

            if action == PartialFillAction.CANCEL_REMAINING:
                cancelled = await self._cancel_remaining_order(
                    symbol, exchange_order_id, clordid, order_info.get("trace_id", "")
                )
                if not cancelled:
                    resolved = await self._fallback_market_close_after_cancel_failure(
                        symbol,
                        exchange_order_id,
                        order_info,
                        filled_price,
                    )
                    if not resolved:
                        return False
                self._partial_fill_tracker.pop(clordid, None)
                self._execution_stats["partial_fill_resolved"] += 1
                await self._adjust_tp_sl_after_partial_fill(symbol, filled_qty, order_info)
                return True

            elif action == PartialFillAction.RESUBMIT_REMAINING:
                # 撤销剩余并重新提交
                cancelled = await self._cancel_remaining_order(
                    symbol, exchange_order_id, clordid, order_info.get("trace_id", "")
                )
                if not cancelled:
                    return False
                # 重新提交剩余数量
                if remaining_qty > 0:
                    # 账本一致性：remaining_qty 为合约张数，_execute_order 期望币数，需先转币数
                    remaining_coins = await critical_to_thread(self, self.okx_client.contracts_to_coins, symbol, remaining_qty)
                    new_order = dict(order_info)
                    new_order["quantity"] = remaining_coins
                    new_order["clOrdId"] = ""  # 新订单需要新ID
                    await self._execute_order(new_order)
                self._partial_fill_tracker.pop(clordid, None)
                self._execution_stats["partial_fill_resolved"] += 1
                return True

            elif action == PartialFillAction.WAIT:
                # 等待超时后决定
                tracker = self._partial_fill_tracker.get(clordid, {})
                elapsed = time.time() - tracker.get("start_time", time.time())
                if elapsed > self._partial_fill_max_wait_sec:
                    logger.info(
                        f"Partial fill wait timeout ({elapsed:.1f}s > {self._partial_fill_max_wait_sec}s), "
                        f"cancelling remaining"
                    )
                    cancelled = await self._cancel_remaining_order(
                        symbol, exchange_order_id, clordid, order_info.get("trace_id", "")
                    )
                    if not cancelled:
                        resolved = await self._fallback_market_close_after_cancel_failure(
                            symbol,
                            exchange_order_id,
                            order_info,
                            filled_price,
                        )
                        if not resolved:
                            return False
                        self._partial_fill_tracker.pop(clordid, None)
                        self._execution_stats["partial_fill_resolved"] += 1
                        return True
                    self._partial_fill_tracker.pop(clordid, None)
                    self._execution_stats["partial_fill_resolved"] += 1
                    return True
                return False  # 继续等待

            elif action == PartialFillAction.MARKET_CLOSE:
                # 市价平掉剩余（仅平仓信号适用）
                is_close = any(kw in str(order_info.get("signal_type", "")).lower()
                              for kw in ["close", "stop_loss", "exit", "reduce"])
                if is_close and remaining_qty > 0:
                    logger.info(f"Market closing remaining {remaining_qty} for {symbol}")
                    cancelled = await self._cancel_remaining_order(
                        symbol, exchange_order_id, clordid, order_info.get("trace_id", "")
                    )
                    if not cancelled:
                        resolved = await self._fallback_market_close_after_cancel_failure(
                            symbol,
                            exchange_order_id,
                            order_info,
                            filled_price,
                        )
                        if not resolved:
                            return False
                        self._partial_fill_tracker.pop(clordid, None)
                        self._execution_stats["partial_fill_resolved"] += 1
                        return True
                    # 市价单平剩余
                    close_signal = {
                        "symbol": symbol,
                        "direction": DirectionUnifier.to_side(DirectionUnifier.opposite(self._resolve_track_direction(order_info))),
                        "price": filled_price,
                        "quantity": await critical_to_thread(self, self.okx_client.contracts_to_coins, symbol, remaining_qty),
                        "leverage": order_info.get("leverage", 1),
                        "strategy_name": order_info.get("strategy_name", ""),
                        "signal_type": "partial_fill_market_close",
                        "reduce_only": True,
                    }
                    await self._execute_order(close_signal)
                self._partial_fill_tracker.pop(clordid, None)
                self._execution_stats["partial_fill_resolved"] += 1
                return True

            return True

    async def _adjust_tp_sl_after_partial_fill(
            self, symbol: str, filled_qty: float, order_info: Dict[str, Any]
        ) -> None:
            """P1-5: 部分成交后联动调整 TP/SL 条件单数量。

            部分成交后，交易所侧的 TP/SL 条件单仍按原数量挂单，但实际持仓已减少。
            r178/r178.1 fail-closed：TP 与 SL 均为「先挂新数量（replace_existing=True，
            独立 clOrdId）→ 成功后才撤旧单」；重挂失败保留旧单，避免裸仓/无保护窗口。
            """
            try:
                if not hasattr(self, "_conditional_manager") or not self._conditional_manager:
                    logger.debug(f"P1-5: conditional_manager not available, skip TP/SL adjustment for {symbol}")
                    return

                # 获取现有 TP/SL 订单
                tp_orders = self._conditional_manager.get_tp_orders_for_symbol(symbol)
                sl_orders = self._conditional_manager.get_sl_orders_for_symbol(symbol)

                if not tp_orders and not sl_orders:
                    return

                # 从 order_info 提取公共参数
                side = order_info.get("pos_side", "")
                if not side:
                    direction = order_info.get("direction", "")
                    side = "long" if direction in ("long", "buy") else "short"

                leverage = int(order_info.get("leverage", 1) or 1)
                new_qty = await critical_to_thread(self, self.okx_client.contracts_to_coins, symbol, filled_qty)

                if new_qty <= 0:
                    logger.warning(f"P1-5: Invalid qty after conversion for {symbol}, skip adjustment")
                    return

                # 调整 TP 订单（r178.1 fail-closed：先挂新数量成功后再撤旧单，逐档独立处理；
                # 原 cancel-first 在重挂失败时会造成该档 TP 缺失）
                if tp_orders:
                    for oid, info in tp_orders:
                        try:
                            trigger_price = float(info.get("trigger_price", 0) or info.get("price", 0))
                            if trigger_price <= 0:
                                continue

                            # 先挂新数量（replace_existing=True 跳过同价防重短路）
                            new_oid = await self._conditional_manager.place_take_profit(
                                symbol=symbol,
                                side=side,
                                quantity=new_qty,
                                trigger_price=trigger_price,
                                leverage=leverage,
                                replace_existing=True,
                            )
                            if new_oid:
                                if oid != new_oid:
                                    self._conditional_manager.cancel_conditional_order(symbol, oid)
                                logger.info(
                                    f"P1-5: TP adjusted for {symbol}: {trigger_price} qty={new_qty:.6f} "
                                    f"(was {info.get('quantity', 0):.6f}, fail-closed)"
                                )
                            else:
                                logger.warning(
                                    f"P1-5: Failed to re-place TP for {symbol} at {trigger_price}; "
                                    f"keeping old TP (fail-closed)"
                                )
                        except Exception as e:
                            logger.error(f"P1-5: Error adjusting TP order {oid} for {symbol}: {e}")

                # 调整 SL 订单（r178 fail-closed：先挂新数量成功后再撤旧单；
                # 原 cancel-first 在重挂失败时会造成裸仓。多个旧 SL 合并为一张新单，
                # replace_existing=True 绕过 place_stop_loss 的「已存在 SL 即返回」短路）
                if sl_orders:
                    try:
                        first_info = sl_orders[0][1]
                        trigger_price = float(first_info.get("trigger_price", 0) or first_info.get("price", 0))
                        if trigger_price > 0:
                            new_oid = await self._conditional_manager.place_stop_loss(
                                symbol=symbol,
                                side=side,
                                quantity=new_qty,
                                trigger_price=trigger_price,
                                leverage=leverage,
                                is_new_position=False,
                                replace_existing=True,
                            )
                            if new_oid:
                                for oid, _ in sl_orders:
                                    if oid != new_oid:
                                        self._conditional_manager.cancel_conditional_order(symbol, oid)
                                logger.info(
                                    f"P1-5: SL adjusted for {symbol}: {trigger_price} qty={new_qty:.6f} "
                                    f"(fail-closed: new placed before old cancelled)"
                                )
                            else:
                                logger.warning(
                                    f"P1-5: Failed to re-place SL for {symbol}; "
                                    f"keeping old SL (fail-closed)"
                                )
                    except Exception as e:
                        logger.error(f"P1-5: Error adjusting SL orders for {symbol}: {e}")

            except Exception as e:
                logger.error(f"P1-5: TP/SL adjustment failed for {symbol}: {e}")

    async def _fallback_market_close_after_cancel_failure(
            self,
            symbol: str,
            exchange_order_id: str,
            order_info: Dict[str, Any],
            filled_price: float,
        ) -> bool:
            """Only market-close a verified remainder after the original order is terminal."""
            is_close = any(
                keyword in str(order_info.get("signal_type", "")).lower()
                for keyword in ("close", "stop_loss", "exit", "reduce")
            )
            if not is_close:
                logger.warning(
                    f"Cancel failed for non-close partial order {exchange_order_id}; "
                    "keeping it tracked without market-close escalation"
                )
                return False

            try:
                status = await asyncio.wait_for(
                    critical_to_thread(self, 
                        self.okx_client.get_order, symbol, exchange_order_id
                    ),
                    timeout=self._exchange_api_timeout
                )
            except Exception as exc:
                logger.error(
                    f"Could not reconcile order {exchange_order_id} after cancel failure: {exc}"
                )
                return False

            if not isinstance(status, dict):
                logger.error(
                    f"Could not confirm order state for {exchange_order_id} after cancel failure"
                )
                return False

            state = str(status.get("state", "")).lower()
            if state == "filled":
                logger.info( f"Order {exchange_order_id} filled while cancel was unresolved; " "no market-close remainder" )
                return True
            if state not in {"canceled", "cancelled", "mmp_canceled"}:
                logger.warning(
                    f"Cancel failed and order {exchange_order_id} is not confirmed terminal "
                    f"(state={state!r}); keeping partial fill tracked"
                )
                return False

            try:
                confirmed_total = float(status["sz"])
                confirmed_filled = float(status["accFillSz"])
            except (KeyError, TypeError, ValueError):
                logger.error(
                    f"Order {exchange_order_id} terminal response lacks valid size fields; "
                    "refusing market-close escalation"
                )
                return False
            if (
                not math.isfinite(confirmed_total)
                or not math.isfinite(confirmed_filled)
                or confirmed_total <= 0
                or confirmed_filled < 0
                or confirmed_filled > confirmed_total
            ):
                logger.error(
                    f"Invalid terminal fill sizes for {exchange_order_id}: "
                    f"filled={confirmed_filled}, total={confirmed_total}"
                )
                return False

            remaining_qty = confirmed_total - confirmed_filled
            if remaining_qty <= max(confirmed_total * 1e-9, 1e-12):
                logger.info( f"Order {exchange_order_id} was cancelled after full fill; " "no market-close remainder" )
                return True

            try:
                close_price = float(status.get("avgPx") or filled_price)
            except (TypeError, ValueError):
                close_price = filled_price
            if not math.isfinite(close_price) or close_price <= 0:
                logger.error(
                    f"Invalid fill price for market-close escalation on {exchange_order_id}"
                )
                return False

            logger.warning(
                f"Cancel was not confirmed, but order {exchange_order_id} is now terminal; "
                f"market-closing verified remainder {remaining_qty} for {symbol}"
            )
            close_signal = {
                "symbol": symbol,
                "direction": DirectionUnifier.to_side(
                    DirectionUnifier.opposite(self._resolve_track_direction(order_info))
                ),
                "price": close_price,
                "quantity": await critical_to_thread(self, self.okx_client.contracts_to_coins, symbol, remaining_qty),
                "leverage": order_info.get("leverage", 1),
                "strategy_name": order_info.get("strategy_name", ""),
                "signal_type": "partial_fill_market_close",
                "reduce_only": True,
            }
            try:
                await self._execute_order(close_signal)
            except Exception:
                logger.exception(
                    f"Market-close escalation failed for order {exchange_order_id}; "
                    "keeping partial fill tracked"
                )
                return False
            return True

    def _check_cancel_allowed(self, symbol: str) -> bool:
            """P21: 检查是否允许撤单，防止API封禁"""
            now = time.time()

            # 检查是否在封锁期内
            if now < self._cancel_blocked_until:
                return False

            # 清理过期时间戳
            cutoff = now - self._cancel_window_seconds
            while self._cancel_timestamps and self._cancel_timestamps[0] < cutoff:
                self._cancel_timestamps.popleft()

            # 检查是否超限
            if len(self._cancel_timestamps) >= self._cancel_max_per_window:
                self._cancel_blocked_until = now + self._cancel_block_cooldown
                logger.critical(
                    f"P21: CANCEL RATE LIMIT EXCEEDED: {len(self._cancel_timestamps)} "
                    f"cancels in {self._cancel_window_seconds}s (max={self._cancel_max_per_window}), "
                    f"blocking all cancels for {self._cancel_block_cooldown}s"
                )
                return False

            return True

    def _record_cancel(self, symbol: str) -> None:
            """P21: 记录一次撤单操作"""
            self._cancel_timestamps.append(time.time())

    async def _cancel_remaining_order(self, symbol: str, exchange_order_id: str,
                                           clordid: str = "", trace_id: str = "") -> bool:
            """取消订单剩余未成交部分，返回交易所是否确认成功。"""
            # P21: 撤单频率保护检查
            if not self._check_cancel_allowed(symbol):
                logger.warning(
                    f"P21: Cancel blocked for {symbol} - rate limit exceeded "
                    f"({self._cancel_max_per_window}/{self._cancel_window_seconds}s)"
                )
                return False
            # P14: 撤单频率按「请求」计数而非「成功」计数 —— OKX 封禁基于请求量，
            # 且此处为 async，多个协程会在任一 _record_cancel 之前全部通过 _check_cancel_allowed，
            # 造成 TOCTOU 突发。发起请求前即记录，确保并发撤单也被限流。
            self._record_cancel(symbol)
            try:
                result = await asyncio.wait_for(
                    critical_to_thread(self, self.okx_client.cancel_order, symbol, exchange_order_id),
                    timeout=self._exchange_api_timeout
                )
                confirmed = (
                    isinstance(result, dict)
                    and not result.get("_failed", False)
                    and str(result.get("sCode", "0")) == "0"
                )
                if confirmed:
                    # P3 埋点：撤单成功 → 发布 ORDER_CANCELLED 事件（事件溯源落盘）
                    self._publish_event(EventType.ORDER_CANCELLED, {
                        "symbol": symbol,
                        "exchange_order_id": exchange_order_id,
                        "reason": "cancel_remaining",
                        "clordid": clordid,
                        "trace_id": trace_id,
                    })
                    # P0-2: 撤单解锁資金
                    self._unlock_order_locked_funds(exchange_order_id, symbol)
                    logger.info( f"Remaining order cancelled: {symbol} ordId={exchange_order_id}" )
                    return True
                else:
                    logger.warning(
                        f"Failed to cancel remaining order {exchange_order_id}: "
                        f"{result.get('sMsg', '') if result else 'no response'}"
                    )
                    return False
            except Exception as e:
                logger.error(f"Error cancelling remaining order {exchange_order_id}: {e}")
                return False
