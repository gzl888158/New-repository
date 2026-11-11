"""Mixin module for GridStrategy decomposition."""
import asyncio
import math
import time
from datetime import datetime
from typing import Dict, Any
from loguru import logger

from configs.settings import get_symbol_config


class StopLossMixin:
    """StopLossMixin — extracted from monolithic GridStrategy."""

    async def _check_stop_loss_orders(self, symbol: str):
        sl_order = self._stop_loss_orders.get(symbol)
        if not sl_order or sl_order["status"] != "active":
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        sl_price = sl_order["price"]
        # P0-1: 优先使用 mark price 作为止损判断价格，fallback 到 last price
        mark_px_str = ticker.get("markPx")
        last_price = float(ticker["last"])
        mark_price = float(mark_px_str) if mark_px_str else last_price

        direction = sl_order["direction"]
        entry_price = sl_order.get("entry_price")
        trailing_state = self._trailing_state.get(symbol, {})

        # === 1. 保本止损（配置驱动） ===
        if entry_price and entry_price > 0:
            if direction == "long":
                pnl_pct = (last_price - entry_price) / entry_price
                if pnl_pct >= self._breakeven_trigger_pct:
                    breakeven_sl = entry_price * (1 + self._breakeven_stop_pct)
                    if breakeven_sl > sl_price:
                        await self._update_stop_loss_order(symbol, breakeven_sl)
                        sl_price = breakeven_sl
                        trailing_state["trailing_activated"] = True
            elif direction == "short":
                pnl_pct = (entry_price - last_price) / entry_price
                if pnl_pct >= self._breakeven_trigger_pct:
                    breakeven_sl = entry_price * (1 - self._breakeven_stop_pct)
                    if breakeven_sl < sl_price:
                        await self._update_stop_loss_order(symbol, breakeven_sl)
                        sl_price = breakeven_sl
                        trailing_state["trailing_activated"] = True

        # === 2. 移动止损 ===
        if self._trailing_stop_enabled and trailing_state:
            if direction == "long":
                highest = trailing_state.get("highest_price")
                if highest is None or last_price > highest:
                    trailing_state["highest_price"] = last_price
                if trailing_state.get("trailing_activated"):
                    trail_sl = trailing_state["highest_price"] * (1 - self._trailing_stop_pct)
                    if trail_sl > sl_price:
                        await self._update_stop_loss_order(symbol, trail_sl)
                        sl_price = trail_sl
                        trailing_state["trailing_sl"] = trail_sl
            elif direction == "short":
                lowest = trailing_state.get("lowest_price")
                if lowest is None or last_price < lowest:
                    trailing_state["lowest_price"] = last_price
                if trailing_state.get("trailing_activated"):
                    trail_sl = trailing_state["lowest_price"] * (1 + self._trailing_stop_pct)
                    if trail_sl < sl_price:
                        await self._update_stop_loss_order(symbol, trail_sl)
                        sl_price = trail_sl
                        trailing_state["trailing_sl"] = trail_sl

        # === 3. 时间止盈（持有超时强制退出） ===
        if self._time_exit_enabled and symbol in self._position_entry_time:
            hold_seconds = time.time() - self._position_entry_time[symbol]
            hold_hours = hold_seconds / 3600.0
            if hold_hours >= self._max_hold_hours:
                logger.info(
                    f"Time exit triggered for {symbol}: held {hold_hours:.1f}h >= "
                    f"max {self._max_hold_hours}h, force closing position"
                )
                await self._trigger_stop_loss(symbol, sl_order)
                return
            elif hold_hours >= self._time_exit_after_hours and self._time_exit_partial_pct > 0:
                # 部分退出：将止盈价收紧到接近当前价，让执行层做部分平仓
                if direction == "long":
                    tight_target = entry_price * (1 + self._breakeven_trigger_pct * 0.5)
                    if tight_target > sl_price:
                        logger.info(
                            f"Time partial exit for {symbol}: held {hold_hours:.1f}h >= "
                            f"{self._time_exit_after_hours}h, tightening stop to breakeven"
                        )
                        await self._update_stop_loss_order(symbol, tight_target)
                        sl_price = tight_target

        # === 4. 波动率止盈（波动率飙升时部分退出） ===
        if self._volatility_stop_enabled and entry_price and entry_price > 0:
            atr = self._get_fresh_atr(symbol, 0)
            if atr > 0 and entry_price > 0:
                current_vol = atr / entry_price
                # 计算历史波动率均值作为基准
                avg_vol = self._volatility_threshold  # 使用配置阈值作为基准
                if avg_vol > 0 and current_vol > avg_vol * self._vol_spike_threshold:
                    logger.info(
                        f"Volatility spike detected for {symbol}: "
                        f"current_vol={current_vol:.4%} > {avg_vol * self._vol_spike_threshold:.4%}, "
                        f"tightening stop loss"
                    )
                    if direction == "long":
                        vol_sl = last_price * (1 - self._vol_stop_partial_pct * current_vol)
                        if vol_sl > sl_price:
                            await self._update_stop_loss_order(symbol, vol_sl)
                            sl_price = vol_sl
                    elif direction == "short":
                        vol_sl = last_price * (1 + self._vol_stop_partial_pct * current_vol)
                        if vol_sl < sl_price:
                            await self._update_stop_loss_order(symbol, vol_sl)
                            sl_price = vol_sl

        # === 5. 止损触发判断 ===
        if direction == "long":
            if mark_price <= sl_price or last_price <= sl_price * 0.995:
                logger.info(
                    f"Stop loss trigger (long) {symbol}: mark={mark_price:.4f}, "
                    f"last={last_price:.4f}, sl={sl_price:.4f}"
                )
                await self._trigger_stop_loss(symbol, sl_order)
        elif direction == "short":
            if mark_price >= sl_price or last_price >= sl_price * 1.005:
                logger.info(
                    f"Stop loss trigger (short) {symbol}: mark={mark_price:.4f}, "
                    f"last={last_price:.4f}, sl={sl_price:.4f}"
                )
                await self._trigger_stop_loss(symbol, sl_order)

        # === AGI-Enh4: 时间衰减退出 — 持仓过久且利润微薄时主动平仓 ===
        # 根因：亏损交易持仓 40-95 分钟，价格波幅仅 0.02-0.10%，最终被 ghost_close 兜底
        # 与其等 ghost_close 随机归因 "unknown"，不如主动退出并记录正确原因
        if self._time_exit_enabled and entry_price and entry_price > 0:
            entry_ts = self._position_entry_time.get(symbol, 0)
            if entry_ts > 0:
                hold_hours = (time.time() - entry_ts) / 3600.0
                # 计算当前未实现盈亏百分比
                if direction == "long":
                    unrealized_pnl_pct = (last_price - entry_price) / entry_price
                else:
                    unrealized_pnl_pct = (entry_price - last_price) / entry_price

                # 时间衰减退出：持仓 > 2 小时且利润 < 0.15%（不足以覆盖成本）
                urgency_hours = getattr(self, "_urgency_exit_hours", 2.0)
                urgency_min_pnl = getattr(self, "_urgency_exit_min_pnl_pct", 0.0015)
                if hold_hours > urgency_hours and abs(unrealized_pnl_pct) < urgency_min_pnl:
                    logger.info(
                        f"AGI-Enh4: Urgency exit for {symbol} ({direction}) — "
                        f"held {hold_hours:.1f}h > {urgency_hours:.1f}h, "
                        f"unrealized_pnl={unrealized_pnl_pct:.4%} < {urgency_min_pnl:.4%}, "
                        f"closing to prevent cost erosion"
                    )
                    # 触发止损流程（复用 _trigger_stop_loss 的清理逻辑）
                    sl_order["status"] = "triggered"
                    sl_order["exit_reason"] = "urgency_exit"
                    await self._trigger_stop_loss(symbol, sl_order)


    async def _trigger_stop_loss(self, symbol: str, sl_order: Dict[str, Any]):
        sl_order["status"] = "triggered"

        # P34: 记录单方向止损事件，供熔断判定（position_direction = 持仓方向）
        self._record_side_stop_loss(symbol, sl_order.get("direction", ""))
        # P0-2: 软件止损路径同步写退出冷却（与执行层 on_close_pnl 回调互为双保险，
        # 防止平仓成交回调因网络/重启丢失导致 post_exit_cooldown 失效）
        self._last_exit_time[symbol] = time.time()
        # StoplossGuard: 软件止损同样计入连击（双保险对齐）
        self._record_stoploss_and_guard(symbol)

        # 清理移动止损追踪和入场时间
        self._trailing_state.pop(symbol, None)
        self._position_entry_time.pop(symbol, None)

        tier_settings = get_symbol_config(symbol, self.config)

        # exit_reason 全链路补全：止损必须显式透传 reason，禁止下游兜底 "close"
        signal_data = {
            "type": "signal",
            "data": {
                "symbol": symbol,
                "strategy_name": "grid",
                "signal_type": "grid_stop_loss",
                "direction": sl_order["close_direction"],
                "price": sl_order["price"],
                "quantity": sl_order["quantity"],
                "leverage": tier_settings["leverage_max"],
                "confidence": 0.95,
                "exit_reason": "stop_loss",
                "reduce_only": True,
                "timestamp": datetime.now().isoformat()
            }
        }

        max_retries = 3
        retry_delay = 1

        for attempt in range(max_retries):
            try:
                self.redis_cache.publish_signal(signal_data)
                logger.info(f"Stop loss triggered for {symbol} @ {sl_order['price']:.4f}, switching to trend mode")
                break
            except Exception as e:
                logger.error(f"Failed to trigger stop loss (attempt {attempt+1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2

        # stop_loss_audit 落库：网格用自身止损触发逻辑（不走 StopLossManager.check_and_execute_stop_loss），
        # 必须显式补记审计，否则 stop_loss_audit 表缺失网格止损记录，复盘时止损执行质量不可见。
        #
        # P1-A (2026-11-04)：audit 是 publish 前按 sl_order 估算值（用 trigger_price 当 exit_price），
        # 不等交易所成交回执。如果交易所已无同方向持仓（被更短路径平完），publish 会被 51169 拒绝，
        # 但审计条目已插入——复盘时看到"已执行"但 pnl 是估算值，与真实成交偏差。
        # 这里加一道 fail-closed：publish 前查交易所同方向腿是否真的有持仓，没有则 skip audit。
        _sl_dir = str(sl_order.get("direction", "") or "").lower()
        if _sl_dir in ("long", "short") and hasattr(self, "_get_symbol_side_position"):
            try:
                _leg = self._get_symbol_side_position(symbol, _sl_dir)
                if not _leg:
                    logger.debug(
                        f"P1-A: skip grid stop_loss_audit for {symbol} {_sl_dir}: "
                        f"exchange has no same-side leg (audit would be phantom)"
                    )
                else:
                    self._record_grid_stop_loss_audit(symbol, sl_order)
            except Exception as e:
                logger.warning(f"P1-A side-position probe failed for {symbol}: {e}; skipping audit conservatively")
        else:
            self._record_grid_stop_loss_audit(symbol, sl_order)

        try:
            await self._switch_to_trend_mode(symbol)
        except Exception as e:
            logger.error(f"Failed to switch to trend mode after stop loss: {e}")


    async def uplift_stop_loss_to_breakeven(self, symbol: str, entry_price: float = 0.0) -> bool:
        """外部落袋（利润锁定 partial）后联动：立即把该 symbol 的止损上移到保本位。

        外部落袋只兑现部分利润；剩余仓位若仍挂原始止损，行情反转会把已落袋利润
        反噬为全额止损亏损。本方法与策略内部保本联动（_check_stop_loss_orders 的
        _breakeven_trigger_pct 分支）同口径，但由外部落袋事件触发，当轮立即生效。

        Returns True 表示止损已上移。
        """
        sl_order = self._stop_loss_orders.get(symbol)
        if not sl_order or sl_order["status"] != "active":
            return False

        entry = float(entry_price) if entry_price and float(entry_price) > 0 else float(sl_order.get("entry_price") or 0.0)
        if entry <= 0:
            return False

        direction = sl_order["direction"]
        sl_price = float(sl_order["price"])
        if direction == "long":
            breakeven_sl = entry * (1 + self._breakeven_stop_pct)
            if breakeven_sl <= sl_price:
                return False
        elif direction == "short":
            breakeven_sl = entry * (1 - self._breakeven_stop_pct)
            if breakeven_sl >= sl_price:
                return False
        else:
            return False

        await self._update_stop_loss_order(symbol, breakeven_sl)
        # 与内部保本联动同口径：激活 trailing 极值跟踪，后续由移动止损接管
        trailing_state = self._trailing_state.setdefault(symbol, {})
        trailing_state["trailing_activated"] = True
        logger.info(
            f"[GRID_SL_UPLIFT] {symbol} external partial locked -> breakeven SL: "
            f"{sl_price:.6f} -> {breakeven_sl:.6f}"
        )
        return True

    def _add_stop_loss_order(self, symbol: str, direction: str, price: float, quantity: float, entry_price: float = None):
        close_direction = "sell" if direction == "long" else "buy"

        self._stop_loss_orders[symbol] = {
            "type": "stop_loss",
            "direction": direction,
            "close_direction": close_direction,
            "price": price,
            "quantity": quantity,
            "status": "active",
            "created_at": datetime.now(),
            "entry_price": entry_price or price
        }

        logger.info(f"Stop loss order added: {symbol} @ {price:.4f}")


    def _cancel_stop_loss_order(self, symbol: str):
        """P3-fix: 撤销本地 SL 记录 + 交易所侧条件单（SL 与 TP 一并撤，由 reset_coin_grid_state 调用）"""
        if symbol in self._stop_loss_orders:
            self._stop_loss_orders[symbol]["status"] = "cancelled"
            del self._stop_loss_orders[symbol]
            logger.info(f"Stop loss order cancelled: {symbol}")
        com = getattr(self, "_conditional_order_manager", None)
        if com is not None:
            # 复用管理器统一撤单：原实现只撤 type=stop_loss，分段 TP 会残留并与新挂单重叠
            com.cancel_all_conditional_orders(symbol)


    async def _update_stop_loss_order(self, symbol: str, new_price: float):
        if symbol not in self._stop_loss_orders:
            return

        sl_order = self._stop_loss_orders[symbol]
        if sl_order["status"] != "active":
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            logger.warning(f"Cannot update SL: no ticker for {symbol}")
            return

        current_price = float(ticker["last"])
        direction = sl_order["direction"]

        if direction == "long" and new_price >= current_price:
            logger.warning(f"SL reset blocked: new SL ({new_price:.4f}) would immediately trigger above current price ({current_price:.4f})")
            return
        elif direction == "short" and new_price <= current_price:
            logger.warning(f"SL reset blocked: new SL ({new_price:.4f}) would immediately trigger below current price ({current_price:.4f})")
            return

        old_price = sl_order["price"]
        sl_order["price"] = new_price
        logger.info(f"Stop loss updated: {symbol} {old_price:.4f} -> {new_price:.4f}")

    # ===================== 多币种调度与绩效跟踪 =====================


    def _record_grid_stop_loss_audit(self, symbol: str, sl_order: Dict[str, Any]):
        """网格止损审计落库（无副作用，失败不影响主流程）。"""
        slm = getattr(self, "_stop_loss_manager", None)
        if slm is None or not hasattr(slm, "record_stop_loss_audit"):
            return
        try:
            direction = sl_order.get("direction", "")
            entry_price = float(sl_order.get("entry_price") or sl_order.get("price") or 0.0)
            trigger_price = float(sl_order.get("price") or 0.0)
            quantity = float(sl_order.get("quantity") or 0.0)
            if entry_price <= 0 or trigger_price <= 0 or quantity <= 0:
                return
            if direction == "long":
                pnl = (trigger_price - entry_price) * quantity
                pnl_pct = (trigger_price - entry_price) / entry_price
            else:
                pnl = (entry_price - trigger_price) * quantity
                pnl_pct = (entry_price - trigger_price) / entry_price
            slm.record_stop_loss_audit(
                symbol=symbol,
                strategy_name="grid",
                trigger_type="hard_stop",
                entry_price=entry_price,
                trigger_price=trigger_price,
                exit_price=trigger_price,
                quantity=quantity,
                pnl=pnl,
                pnl_percent=pnl_pct,
                exit_reason="stop_loss",
            )
        except Exception as e:
            logger.warning(f"Failed to record grid stop_loss_audit for {symbol}: {e}")


    def _record_stoploss_and_guard(self, symbol: str):
        """StoplossGuard: 记录一次亏损退出，窗口内连续止损达阈值则锁定该 symbol。

        - 连击计数：保留 stoploss_guard_window 窗口内的亏损退出时间戳
        - 触发锁定：次数 >= stoploss_guard_max_stops 时锁定 stoploss_guard_lock_sec，
          超出阈值每多一次锁定期翻倍（指数退避，上限 4 倍），触发后连击清零重新计数
        - 所有计算做 NaN/Inf 防护，异常不影响调用方主流程
        """
        try:
            now = time.time()
            if not math.isfinite(now):
                return
            streak = self._stoploss_streak.setdefault(symbol, [])
            streak.append(now)
            window = self._stoploss_guard_window
            streak[:] = [
                ts for ts in streak
                if math.isfinite(ts) and 0 < ts <= now and (now - ts) <= window
            ]
            max_stops = self._stoploss_guard_max_stops
            if len(streak) < max_stops:
                return
            extra = len(streak) - max_stops
            lock_mult = min(2.0 ** extra, 4.0)
            lock_sec = self._stoploss_guard_lock_sec * lock_mult
            self._stoploss_guard_until[symbol] = now + lock_sec
            streak.clear()
            logger.warning(
                f"StoplossGuard: {symbol} 在 {window:.0f}s 窗口内连续止损 "
                f"{max_stops + extra} 次，锁定 {lock_sec:.0f}s（{lock_mult:.0f}x 退避）禁止开新仓"
            )
        except Exception as e:
            logger.debug(f"StoplossGuard record error for {symbol}: {e}")


    async def _execute_pending_order(self, symbol: str, order: Dict[str, Any]):
        tier_settings = get_symbol_config(symbol, self.config)

        # exit_reason 全链路补全：止盈/止损挂单必须显式透传 reason，禁止下游兜底 "close"
        exit_reason = "take_profit" if order.get("type") == "take_profit" else "stop_loss"
        signal_data = {
            "type": "signal",
            "data": {
                "symbol": symbol,
                "strategy_name": "grid",
                "signal_type": f"grid_{order['type']}",
                "direction": order["close_direction"],
                "price": order["price"],
                "quantity": order["quantity"],
                "leverage": tier_settings["leverage_default"],
                "confidence": 0.9,
                "exit_reason": exit_reason,
                "reduce_only": True,
                "timestamp": datetime.now().isoformat()
            }
        }

        max_retries = 3
        retry_delay = 1

        for attempt in range(max_retries):
            try:
                self.redis_cache.publish_signal(signal_data)
                logger.info(f"Pending order executed: {order['type']} {symbol} @ {order['price']:.4f}, qty: {order['quantity']:.4f}")
                return
            except Exception as e:
                logger.error(f"Failed to execute pending order (attempt {attempt+1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2

        logger.error(f"All {max_retries} retries failed for pending order {order['id']}. Re-adding to pending list.")
        order["status"] = "pending"
        order["retries"] = order.get("retries", 0) + 1

        if order["retries"] < 5:
            if symbol not in self._pending_orders:
                self._pending_orders[symbol] = []
            self._pending_orders[symbol].append(order)
            logger.warning(f"Pending order re-added for retry: {order['id']}, retry count: {order['retries']}")
        else:
            logger.error(f"Order {order['id']} has exceeded max retries, discarding")


    def _add_pending_order(self, symbol: str, order_type: str, direction: str,
                          price: float, quantity: float):
        if symbol not in self._pending_orders:
            self._pending_orders[symbol] = []

        close_direction = "sell" if direction == "long" else "buy"

        order = {
            "id": f"{symbol}_{order_type}_{int(datetime.now().timestamp())}",
            "type": order_type,
            "direction": direction,
            "close_direction": close_direction,
            "price": price,
            "quantity": quantity,
            "status": "pending",
            "created_at": datetime.now()
        }

        self._pending_orders[symbol].append(order)

        if len(self._pending_orders[symbol]) > 20:
            self._pending_orders[symbol] = self._pending_orders[symbol][-20:]

        logger.debug(f"Pending order added: {order_type} {symbol} @ {price:.4f}")


    async def _check_pending_orders(self, symbol: str):
        pending = self._pending_orders.get(symbol, [])
        if not pending:
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])
        still_pending = []

        for order in pending:
            if order["status"] != "pending":
                continue

            should_trigger = False
            if order["type"] == "take_profit":
                if order["direction"] == "long" and current_price >= order["price"]:
                    should_trigger = True
                elif order["direction"] == "short" and current_price <= order["price"]:
                    should_trigger = True
            elif order["type"] == "stop_loss":
                if order["direction"] == "long" and current_price <= order["price"]:
                    should_trigger = True
                elif order["direction"] == "short" and current_price >= order["price"]:
                    should_trigger = True

            if should_trigger:
                order["status"] = "triggered"
                await self._execute_pending_order(symbol, order)
            else:
                still_pending.append(order)

        self._pending_orders[symbol] = still_pending


    async def _reconcile_pending_grids(self, symbol: str):
        """对账pending网格：基于实际持仓查询确认成交，超时回滚并增加冷却。
        
        P0改进：
        1. 查询OKX实际持仓确认网格是否真实成交（不再仅依赖_position_side）
        2. 回滚后增加冷却期 + 重试计数，防止同一层反复触发
        3. 冷却时间随重试次数递增：30s -> 90s -> 180s -> 永久禁用
        """
        grids = self._grids.get(symbol, [])
        if not grids:
            return

        pending_at = self._grid_pending_at.get(symbol, {})
        if not pending_at:
            return

        now = time.time()
        pending_timeout = 180  # P18-4: 180秒超时回滚（网络不稳定时给予更多确认时间）

        # P31: 网络降级时缩短超时时间，避免资源浪费
        if self.okx_client and hasattr(self.okx_client, 'is_network_degraded'):
            if self.okx_client.is_network_degraded:
                pending_timeout = 60
                logger.debug(f"P31: Grid pending timeout reduced to {pending_timeout}s due to network degradation")
        resolved_indices = []

        # P0: 查询OKX实际持仓状态（有OKX client才做）
        actual_positions = {}
        try:
            if self.okx_client:
                all_positions = await asyncio.to_thread(self.okx_client.get_positions)
                if all_positions:
                    for p in all_positions:
                        if p.get("instId", "") == symbol:
                            side = p.get("posSide", "")
                            qty = float(p.get("pos", 0))
                            if qty > 0:
                                actual_positions[side] = {
                                    "quantity": qty,
                                    "avg_px": float(p.get("avgPx", 0)),
                                    "upl": float(p.get("upl", 0)),
                                }
        except Exception as e:
            logger.debug(f"Failed to query positions for {symbol} during grid reconcile: {e}")

        # 网格方向 -> posSide 映射
        # grid side "buy" 对应合约 posSide "long"
        # grid side "sell" 对应合约 posSide "short"
        has_long_pos = "long" in actual_positions
        has_short_pos = "short" in actual_positions

        for grid_idx, pending_ts in list(pending_at.items()):
            if grid_idx >= len(grids):
                resolved_indices.append(grid_idx)
                continue

            grid = grids[grid_idx]
            if grid["filled"] != "pending":
                resolved_indices.append(grid_idx)
                continue

            grid_side = grid.get("side", "")
            grid_layer = grid.get("layer", 0)

            # P0-1: 基于OKX实际持仓确认成交
            # 网格 buy 层 -> 应有 long 持仓；sell 层 -> 应有 short 持仓
            position_confirmed = False
            if grid_side == "buy" and has_long_pos:
                position_confirmed = True
            elif grid_side == "sell" and has_short_pos:
                position_confirmed = True

            if position_confirmed and (now - pending_ts) > 15:
                # P18-4: 有实际持仓 + 已等15秒(订单成交确认时间) -> 确认成交
                grid["filled"] = True
                resolved_indices.append(grid_idx)
                # 清除该层的重试计数（成功成交）
                if symbol in self._grid_retry_count:
                    self._grid_retry_count[symbol].pop(grid_idx, None)
                if symbol in self._grid_retry_first_ts:
                    self._grid_retry_first_ts[symbol].pop(grid_idx, None)
                if symbol in self._grid_rollback_cooldown:
                    self._grid_rollback_cooldown[symbol].pop(grid_idx, None)
                logger.info(f"Grid {symbol}[{grid_idx}] layer={grid_layer} confirmed filled via actual position check")
                continue

            # P0-2: 检查通过TradeJournal的历史成交
            trade_confirmed = False
            if not position_confirmed and (now - pending_ts) > 20:
                try:
                    if hasattr(self, '_trade_journal') and self._trade_journal:
                        # 查询该symbol最近的成交记录
                        recent_trades = getattr(self._trade_journal, 'get_recent_trades', None)
                        if recent_trades:
                            trades = recent_trades(symbol, limit=10)
                            for t in trades:
                                trade_time = t.get("timestamp", 0)
                                if isinstance(trade_time, datetime):
                                    trade_time = trade_time.timestamp()
                                if abs(now - trade_time) < 120:  # 2分钟内的成交
                                    trade_confirmed = True
                                    break
                except Exception:
                    pass

            if trade_confirmed:
                grid["filled"] = True
                resolved_indices.append(grid_idx)
                if symbol in self._grid_retry_count:
                    self._grid_retry_count[symbol].pop(grid_idx, None)
                if symbol in self._grid_retry_first_ts:
                    self._grid_retry_first_ts[symbol].pop(grid_idx, None)
                if symbol in self._grid_rollback_cooldown:
                    self._grid_rollback_cooldown[symbol].pop(grid_idx, None)
                logger.info(f"Grid {symbol}[{grid_idx}] layer={grid_layer} confirmed filled via trade journal")
                continue

            # 超时回滚：增加冷却 + 重试计数
            if now - pending_ts > pending_timeout:
                grid["filled"] = False
                grid.pop("clOrdId", None)  # ghost_close 专项 Phase 4: 清理关联的 clOrdId
                resolved_indices.append(grid_idx)
                self._pending_timeout_cleaned += 1  # ghost_close 专项 Phase 4: 观测指标

                # 记录重试次数
                if symbol not in self._grid_retry_count:
                    self._grid_retry_count[symbol] = {}
                if symbol not in self._grid_retry_first_ts:
                    self._grid_retry_first_ts[symbol] = {}
                retry_count = self._grid_retry_count[symbol].get(grid_idx, 0) + 1
                self._grid_retry_count[symbol][grid_idx] = retry_count
                if retry_count == 1:
                    self._grid_retry_first_ts[symbol][grid_idx] = now

                # R15: 递增冷却时间：60s → 120s → 300s → 600s → 900s，上限6次
                cooldown_map = {1: 60, 2: 120, 3: 300, 4: 600, 5: 900}
                cooldown = cooldown_map.get(retry_count, 1200)

                if symbol not in self._grid_rollback_cooldown:
                    self._grid_rollback_cooldown[symbol] = {}
                self._grid_rollback_cooldown[symbol][grid_idx] = now + cooldown

                logger.info(
                    f"Grid {symbol}[{grid_idx}] layer={grid_layer} rolled back "
                    f"(timeout {pending_timeout}s, retry={retry_count}, cooldown={cooldown}s)"
                )

        for idx in resolved_indices:
            pending_at.pop(idx, None)

        if not pending_at:
            self._grid_pending_at.pop(symbol, None)

        # P0: 清理过期的冷却记录（冷却时间已过的自动清除）
        self._cleanup_expired_cooldowns(symbol, now)


    async def _order_check_loop(self):
        while True:
            for symbol in self._all_symbols:
                await self._check_pending_orders(symbol)
                await self._check_stop_loss_orders(symbol)
                await self._reconcile_pending_grids(symbol)
            await asyncio.sleep(self._order_check_interval)


    def _record_side_stop_loss(self, symbol: str, position_direction: str):
        """P34: 记录一次单方向止损事件，用于熔断判定。

        position_direction 为持仓方向（long/short），归一化到开仓方向 buy/sell。
        仅保留观察窗口内的止损时间戳，避免内存无限增长。
        """
        if not self._sl_circuit_breaker_enabled:
            return
        side = "buy" if position_direction == "long" else "sell"
        key = f"{symbol}:{side}"
        now = time.time()
        if key not in self._stop_loss_history:
            self._stop_loss_history[key] = []
        self._stop_loss_history[key].append(now)
        # 清理观察窗口外的旧止损记录
        cutoff = now - self._sl_circuit_breaker_window
        self._stop_loss_history[key] = [t for t in self._stop_loss_history[key] if t >= cutoff]


    def _is_side_circuit_broken(self, symbol: str, side: str) -> bool:
        """P34: 判断 symbol 的 side 方向是否处于熔断冷却期。

        观察窗口内连续止损次数 >= 阈值，且最近一次止损距今 < 冷却时长时，返回 True。
        """
        if not self._sl_circuit_breaker_enabled:
            return False
        key = f"{symbol}:{side}"
        history = self._stop_loss_history.get(key, [])
        if not history:
            return False
        now = time.time()
        cutoff = now - self._sl_circuit_breaker_window
        recent = [t for t in history if t >= cutoff]
        if len(recent) < self._sl_circuit_breaker_threshold:
            return False
        last_sl = max(recent)
        remaining = self._sl_circuit_breaker_cooldown - (now - last_sl)
        if remaining > 0:
            return True
        # 冷却已过期，清空记录重新开始计数
        self._stop_loss_history[key] = []
        return False


