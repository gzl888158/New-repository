"""ScalpingStrategy mixin — 持仓管理与各类退出条件/部分平仓。

由 strategies/scalping_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import math
import threading
import time
import numpy as np
from collections import deque
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_risk_reward_ratio, calculate_trailing_stop, calculate_scaled_take_profit, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, adjust_signal_thresholds, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from risk.dynamic_allocator import AdaptiveKelly
from strategies._sl_uplink import report_stop_to_exchange

class ScalpingPositionMixin:
    """持仓管理与各类退出条件/部分平仓。"""

    async def _manage_positions(self):
        self._recover_orphan_positions()
        for symbol in list(self._positions.keys()):
            state = self._positions[symbol]
            if state["status"] != "open":
                continue

            # 定期验证交易所实际持仓（每30秒检查一次），防止幽灵仓位
            now_ts = time.time()
            last_verify = state.get("_last_verify_ts", 0)
            if now_ts - last_verify > 30:
                if not await self._verify_exchange_position(symbol, state["direction"]):
                    # 连续验证失败计数：2次失败后强制清理
                    fail_count = state.get("_verify_fail_count", 0) + 1
                    state["_verify_fail_count"] = fail_count
                    if fail_count >= 2:
                        logger.warning(f"Scalping ghost position confirmed for {symbol} ({state['direction']}) after {fail_count} failed verifications, cleaning up")
                        self.cleanup_position(symbol, "scalping")
                        continue
                    else:
                        logger.warning(f"Scalping position verify failed for {symbol} ({state['direction']}), attempt {fail_count}/2")
                else:
                    state["_verify_fail_count"] = 0  # 验证通过，重置计数
                state["_last_verify_ts"] = now_ts

            ticker = await self._get_ticker_cached(symbol)
            if not ticker:
                continue

            current_price = float(ticker["last"])
            entry_price = state["entry_price"]
            direction = state["direction"]

            if direction == "long":
                state["peak_price"] = max(state["peak_price"], current_price)
            else:
                state["trough_price"] = min(state["trough_price"], current_price)

            profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price
            state["current_profit"] = profit

            if self._volatility_adaptive_sl:
                atr = self._get_atr(symbol)
                old_sl = state["stop_loss"]
                new_sl = adjust_stop_loss_for_volatility(entry_price, direction, atr, self._stop_loss)

                # P0: 止损只能收紧不能放宽 - 防止ATR变大时止损反向扩大
                if direction == "long":
                    state["stop_loss"] = max(old_sl, new_sl)  # 多头止损只能上移
                else:
                    state["stop_loss"] = min(old_sl, new_sl)  # 空头止损只能下移

                # P0: 硬性最大止损限制 - 无论ATR多大，止损不超过max_stop_loss_pct
                if direction == "long":
                    max_sl = entry_price * (1 - self._max_stop_loss_pct)
                    if state["stop_loss"] < max_sl:
                        state["stop_loss"] = max_sl
                        logger.warning(f"Scalping {symbol}: stop_loss capped at max {self._max_stop_loss_pct*100:.1f}% (was being pushed below)")
                else:
                    max_sl = entry_price * (1 + self._max_stop_loss_pct)
                    if state["stop_loss"] > max_sl:
                        state["stop_loss"] = max_sl
                        logger.warning(f"Scalping {symbol}: stop_loss capped at max {self._max_stop_loss_pct*100:.1f}% (was being pushed above)")

                # P0: 单笔最大亏损USDT硬限制 - 基于实际资金检查
                if self._max_single_trade_loss_usdt > 0:
                    max_loss_price = self._calculate_max_loss_price(entry_price, direction, state["quantity"], self._max_single_trade_loss_usdt)
                    if max_loss_price > 0:
                        if direction == "long":
                            if state["stop_loss"] < max_loss_price:
                                state["stop_loss"] = max_loss_price
                                logger.warning(f"Scalping {symbol}: stop_loss tightened to cap single-trade loss at ${self._max_single_trade_loss_usdt}")
                        else:
                            if state["stop_loss"] > max_loss_price:
                                state["stop_loss"] = max_loss_price

                # r178.1：波动率自适应收紧后的档位上报交易所兜底 SL（只紧不松/节流在 CM 侧）
                if state["stop_loss"] != old_sl:
                    await report_stop_to_exchange(self, symbol, direction, state["stop_loss"], "vol_adaptive")

            await self._run_position_check(symbol, self._check_momentum_decay, current_price)
            await self._run_position_check(symbol, self._check_scaled_take_profit, current_price)
            await self._run_position_check(symbol, self._check_multiple_take_profit, current_price)
            await self._run_position_check(symbol, self._check_breakeven_stop, current_price)
            await self._run_position_check(symbol, self._check_dynamic_trailing_stop, current_price)
            await self._run_position_check(symbol, self._check_atr_trailing_stop, current_price)
            await self._run_position_check(symbol, self._check_structural_level_exit, current_price)
            await self._run_position_check(symbol, self._check_volatility_spike_exit, current_price)
            await self._run_position_check(symbol, self._check_volatility_based_exit, current_price)
            await self._run_position_check(symbol, self._check_stop_loss, current_price)
            await self._run_position_check(symbol, self._check_profit_protection, current_price)
            await self._run_position_check(symbol, self._check_time_limit)

            # 行情反转智能落袋：动态止盈 + 反转减仓（HMM 为主 + 指标兜底）
            if self._stop_loss_manager and self._positions.get(symbol, {}).get("status") == "open":
                await self._stop_loss_manager.check_reversal_take_profit(
                    symbol=symbol,
                    strategy_name="scalping",
                    current_price=current_price,
                    position_state=self._positions.get(symbol, {}),
                )

    async def _check_scaled_take_profit(self, symbol: str, current_price: float):
        # 现代多级止盈(tp1/tp2/tp3 由 take_profit_enabled 控制)启用时，
        # 旧版 scaled TP(profit_taking_levels)不再叠加执行，避免双重部分平仓。
        if self._take_profit_enabled:
            return
        state = self._positions[symbol]
        direction = state["direction"]
        entry_price = state["entry_price"]
        current_profit = state["current_profit"]

        profit_info = calculate_scaled_take_profit(entry_price, direction, self._profit_taking_levels, current_profit)

        if profit_info["next_level"]:
            next_level = profit_info["next_level"]
            if direction == "long" and current_price >= next_level["price"]:
                close_qty = state["quantity"] * next_level["close_ratio"]
                await self._close_partial(symbol, close_qty, f"profit_level_{next_level['level']}")
                logger.info(f"Scaled profit taking: {symbol}, level {next_level['level']}, closed {close_qty:.4f} at {current_price:.4f}")
            elif direction == "short" and current_price <= next_level["price"]:
                close_qty = state["quantity"] * next_level["close_ratio"]
                await self._close_partial(symbol, close_qty, f"profit_level_{next_level['level']}")
                logger.info(f"Scaled profit taking: {symbol}, level {next_level['level']}, closed {close_qty:.4f} at {current_price:.4f}")

    async def _check_dynamic_trailing_stop(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]
        entry_price = state["entry_price"]
        current_profit = state["current_profit"]

        if current_profit >= self._profit_target_min * self._trailing_stop_activation:
            new_trailing_stop = calculate_trailing_stop(entry_price, current_price, direction,
                                                       self._trailing_stop_initial, self._trailing_stop_min)

            if direction == "long":
                if new_trailing_stop > state["stop_loss"]:
                    state["stop_loss"] = new_trailing_stop
                    await report_stop_to_exchange(self, symbol, direction, new_trailing_stop, "trailing")
            else:
                if new_trailing_stop < state["stop_loss"]:
                    state["stop_loss"] = new_trailing_stop
                    await report_stop_to_exchange(self, symbol, direction, new_trailing_stop, "trailing")

    async def _check_atr_trailing_stop(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]
        state["entry_price"]
        current_profit = state["current_profit"]

        atr = self._get_atr(symbol)
        if atr == 0:
            return

        if current_profit >= self._profit_target_min:
            atr_trailing_distance = atr * 1.5

            if direction == "long":
                atr_stop = current_price - atr_trailing_distance
                if atr_stop > state["stop_loss"]:
                    state["stop_loss"] = atr_stop
                    await report_stop_to_exchange(self, symbol, direction, atr_stop, "atr_trailing")
            else:
                atr_stop = current_price + atr_trailing_distance
                if atr_stop < state["stop_loss"]:
                    state["stop_loss"] = atr_stop
                    await report_stop_to_exchange(self, symbol, direction, atr_stop, "atr_trailing")

    async def _check_structural_level_exit(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]
        state["entry_price"]

        # P4: 级联平仓保护 - 同symbol 30秒内不重复触发结构性退出
        now_ts = time.time()
        last_structural_exit = state.get("_last_structural_exit_ts", 0)
        if now_ts - last_structural_exit < 30:
            return

        # P4: 最小数量保护 - 防止无限递归平仓（剩余数量过小不触发部分平仓）
        min_close_qty = max(self._min_quantity_threshold * 3, state.get("_initial_quantity", state["quantity"]) * 0.05)
        if state["quantity"] <= min_close_qty:
            return

        momentum = self._momentum_cache.get(symbol)
        if not momentum:
            return

        if direction == "long":
            resistance_zones = momentum.get("resistance_zones", [])
            for zone in resistance_zones:
                if zone * 0.995 <= current_price <= zone * 1.005:
                    if state["current_profit"] > 0:
                        state["_last_structural_exit_ts"] = now_ts
                        await self._close_partial(symbol, state["quantity"] * 0.5, "resistance_level")
                        logger.info(f"Resistance level exit: {symbol}, closed 50% at {current_price:.4f}")
                    break
        else:
            support_zones = momentum.get("support_zones", [])
            for zone in support_zones:
                if zone * 0.995 <= current_price <= zone * 1.005:
                    if state["current_profit"] > 0:
                        state["_last_structural_exit_ts"] = now_ts
                        await self._close_partial(symbol, state["quantity"] * 0.5, "support_level")
                        logger.info(f"Support level exit: {symbol}, closed 50% at {current_price:.4f}")
                    break

    async def _check_stop_loss(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]
        stop_loss = state["stop_loss"]
        entry_price = state["entry_price"]

        # P0: 硬性最大止损检查 - 双保险：价格止损+百分比止损，取更严格的
        if direction == "long":
            max_sl_price = entry_price * (1 - self._max_stop_loss_pct)
            effective_sl = max(stop_loss, max_sl_price)  # 取更高值（更严格的止损）
        else:
            max_sl_price = entry_price * (1 + self._max_stop_loss_pct)
            effective_sl = min(stop_loss, max_sl_price)  # 取更低值（更严格的止损）

        triggered = False
        if direction == "long" and current_price <= effective_sl:
            triggered = True
        elif direction == "short" and current_price >= effective_sl:
            triggered = True

        if triggered:
            state["exit_reason"] = "stop_loss"
            # P0: 使用StopLossManager统一执行止损
            if self._stop_loss_manager:
                sl_executed = await self._stop_loss_manager.check_and_execute_stop_loss(
                    symbol=symbol,
                    strategy_name="scalping",
                    current_price=current_price,
                    position_state=state
                )
                if not sl_executed:
                    # StopLossManager返回False时降级到直接平仓
                    await self._close_position(symbol, "stop_loss")
            else:
                await self._close_position(symbol, "stop_loss")

    async def _check_profit_protection(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]
        entry_price = state["entry_price"]

        if not check_profit_protection(entry_price, current_price, direction, self._profit_protection_max_drawdown):
            await self._close_position(symbol, "profit_protection")
            logger.info(f"Profit protection triggered: {symbol}, current_price: {current_price:.4f}")

    async def _check_time_limit(self, symbol: str):
        """生产级时间退出：支持部分平仓+强制全平"""
        if not self._time_exit_enabled:
            # 回退到旧版简单超时逻辑
            state = self._positions[symbol]
            elapsed = (datetime.now() - state["entry_time"]).total_seconds() / 60
            if elapsed >= self._max_hold_minutes:
                await self._close_position(symbol, "timeout")
            return

        state = self._positions[symbol]
        elapsed_hours = (datetime.now() - state["entry_time"]).total_seconds() / 3600

        # 阶段1：超过 time_exit_after_hours，部分平仓
        if elapsed_hours >= self._time_exit_after_hours:
            if not state.get("_time_partial_closed"):
                close_qty = state["quantity"] * self._time_exit_partial_pct
                await self._close_partial(symbol, close_qty, "time_exit_partial")
                state["_time_partial_closed"] = True
                logger.info(f"Time exit partial: {symbol}, closed {self._time_exit_partial_pct*100:.0f}% after {elapsed_hours:.1f}h")

        # 阶段2：超过 max_hold_hours，强制全平
        if elapsed_hours >= self._max_hold_hours:
            await self._close_position(symbol, "time_exit_full")
            logger.info(f"Time exit full: {symbol}, force closed after {elapsed_hours:.1f}h")

    async def _check_momentum_decay(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]

        # P4: 动量衰减退出冷却 - 同symbol 30秒内不重复触发
        now_ts = time.time()
        last_momentum_exit = state.get("_last_momentum_exit_ts", 0)
        if now_ts - last_momentum_exit < 30:
            return

        # P4: 最小数量保护 - 防止无限递归平仓
        min_close_qty = max(self._min_quantity_threshold * 3, state.get("_initial_quantity", state["quantity"]) * 0.05)
        if state["quantity"] <= min_close_qty:
            return

        momentum = self._momentum_cache.get(symbol)
        if not momentum:
            return

        rsi_1m = momentum.get("rsi_1m", 50)
        macd = momentum.get("macd", 0)
        macd_signal = momentum.get("macd_signal", 0)

        if direction == "long":
            if rsi_1m > 75 or (macd < macd_signal and macd_signal > 0):
                if state["current_profit"] > 0:
                    state["_last_momentum_exit_ts"] = now_ts
                    await self._close_partial(symbol, state["quantity"] * 0.5, "momentum_decay")
                    logger.info(f"Momentum decay exit: {symbol}, closed 50% at {current_price:.4f}")
        else:
            if rsi_1m < 25 or (macd > macd_signal and macd_signal < 0):
                if state["current_profit"] > 0:
                    state["_last_momentum_exit_ts"] = now_ts
                    await self._close_partial(symbol, state["quantity"] * 0.5, "momentum_decay")
                    logger.info(f"Momentum decay exit: {symbol}, closed 50% at {current_price:.4f}")

    async def _check_volatility_based_exit(self, symbol: str, current_price: float):
        state = self._positions[symbol]
        direction = state["direction"]

        atr = self._get_atr(symbol)
        if atr == 0:
            return

        entry_price = state["entry_price"]
        price_range = atr * 3

        if direction == "long":
            if current_price > entry_price + price_range * 0.5 and state["current_profit"] > 0:
                if state["peak_price"] - current_price > atr * 0.8:
                    await self._close_partial(symbol, state["quantity"] * 0.3, "volatility_taking")
                    logger.info(f"Volatility profit taking: {symbol}, closed 30% at {current_price:.4f}")
        else:
            if current_price < entry_price - price_range * 0.5 and state["current_profit"] > 0:
                if current_price - state["trough_price"] > atr * 0.8:
                    await self._close_partial(symbol, state["quantity"] * 0.3, "volatility_taking")
                    logger.info(f"Volatility profit taking: {symbol}, closed 30% at {current_price:.4f}")

    async def _check_multiple_take_profit(self, symbol: str, current_price: float):
        """生产级多级止盈：tp1部分止盈 -> tp2部分止盈 -> tp3移动止损"""
        if not self._take_profit_enabled:
            return

        state = self._positions[symbol]
        direction = state["direction"]
        state["entry_price"]
        current_profit = state["current_profit"]

        # 防止重复触发
        tp_state = state.setdefault("_tp_state", {"tp1_done": False, "tp2_done": False, "tp3_done": False})

        # TP1: 部分止盈
        if not tp_state["tp1_done"] and self._tp1_ratio > 0 and self._tp1_pct > 0:
            if current_profit >= self._tp1_pct:
                close_qty = state["quantity"] * self._tp1_ratio
                await self._close_partial(symbol, close_qty, "tp1")
                tp_state["tp1_done"] = True
                logger.info(f"Multi-TP Level 1: {symbol}, closed {self._tp1_ratio*100:.0f}% at +{self._tp1_pct*100:.2f}% profit")

        # TP2: 第二部分止盈
        if not tp_state["tp2_done"] and self._tp2_ratio > 0 and self._tp2_pct > 0:
            if current_profit >= self._tp2_pct:
                remaining_qty = state["quantity"]
                close_qty = remaining_qty * self._tp2_ratio
                await self._close_partial(symbol, close_qty, "tp2")
                tp_state["tp2_done"] = True
                logger.info(f"Multi-TP Level 2: {symbol}, closed {self._tp2_ratio*100:.0f}% at +{self._tp2_pct*100:.2f}% profit")

        # TP3: 移动止损跟踪剩余仓位
        if not tp_state["tp3_done"] and self._tp3_ratio > 0 and self._tp3_trailing_pct > 0:
            if current_profit >= self._tp2_pct:  # TP2触发后启动TP3跟踪
                if direction == "long":
                    trailing_sl = current_price * (1 - self._tp3_trailing_pct)
                    if trailing_sl > state["stop_loss"]:
                        state["stop_loss"] = trailing_sl
                        await report_stop_to_exchange(self, symbol, direction, trailing_sl, "tp3_trailing")
                else:
                    trailing_sl = current_price * (1 + self._tp3_trailing_pct)
                    if trailing_sl < state["stop_loss"]:
                        state["stop_loss"] = trailing_sl
                        await report_stop_to_exchange(self, symbol, direction, trailing_sl, "tp3_trailing")

    async def _check_breakeven_stop(self, symbol: str, current_price: float):
        """生产级保本止损：利润达到触发阈值后，止损移至成本价+安全边际"""
        state = self._positions[symbol]
        direction = state["direction"]
        entry_price = state["entry_price"]
        current_profit = state["current_profit"]

        # 防止重复设置
        if state.get("_breakeven_set"):
            return

        if self._breakeven_trigger_pct <= 0:
            return

        if current_profit >= self._breakeven_trigger_pct:
            precision = get_price_precision(symbol)
            if direction == "long":
                breakeven_sl = round(entry_price * (1 + self._breakeven_stop_pct), precision)
                if breakeven_sl > state["stop_loss"]:
                    state["stop_loss"] = breakeven_sl
                    state["_breakeven_set"] = True
                    logger.info(f"Breakeven stop set: {symbol}, SL moved to {breakeven_sl:.4f} (+{self._breakeven_stop_pct*100:.2f}%)")
                    await report_stop_to_exchange(self, symbol, direction, breakeven_sl, "breakeven")
            else:
                breakeven_sl = round(entry_price * (1 - self._breakeven_stop_pct), precision)
                if breakeven_sl < state["stop_loss"]:
                    state["stop_loss"] = breakeven_sl
                    state["_breakeven_set"] = True
                    logger.info(f"Breakeven stop set: {symbol}, SL moved to {breakeven_sl:.4f} (-{self._breakeven_stop_pct*100:.2f}%)")
                    await report_stop_to_exchange(self, symbol, direction, breakeven_sl, "breakeven")

    async def _check_volatility_spike_exit(self, symbol: str, current_price: float):
        """生产级波动率尖峰退出：检测异常波动率飙升，部分平仓+锁仓"""
        if not self._volatility_stop_enabled:
            return

        # 检查锁仓期
        lockout_until = self._volatility_lockout_until.get(symbol)
        if lockout_until and datetime.now() < lockout_until:
            return

        state = self._positions[symbol]
        atr = self._get_atr(symbol)
        if atr <= 0 or state["entry_price"] <= 0:
            return

        # 计算当前波动率 vs 历史波动率
        state["entry_price"]
        current_atr_pct = atr / current_price

        # 历史ATR基准（用入场时的ATR近似）
        klines_1m = self._last_klines.get(symbol, {}).get("1m", [])
        if len(klines_1m) < 30:
            return

        try:
            historical_atr_values = []
            for i in range(min(30, len(klines_1m))):
                h = float(klines_1m[i][2])
                l = float(klines_1m[i][3])
                c = float(klines_1m[i][4])
                historical_atr_values.append((h - l) / c if c > 0 else 0)

            avg_historical_atr_pct = np.mean(historical_atr_values) if historical_atr_values else current_atr_pct
            if avg_historical_atr_pct <= 0:
                return

            vol_ratio = current_atr_pct / avg_historical_atr_pct

            if vol_ratio >= self._vol_spike_threshold:
                close_qty = state["quantity"] * self._vol_stop_partial_pct
                await self._close_partial(symbol, close_qty, "vol_spike")
                # 设置锁仓期
                self._volatility_lockout_until[symbol] = datetime.now() + timedelta(minutes=self._volatility_lockout_minutes)
                logger.warning(
                    f"Volatility spike exit: {symbol}, vol_ratio={vol_ratio:.1f}x > {self._vol_spike_threshold:.1f}x, "
                    f"closed {self._vol_stop_partial_pct*100:.0f}%, lockout {self._volatility_lockout_minutes}min"
                )
        except (ValueError, IndexError) as e:
            logger.debug(f"Volatility spike exit check failed for {symbol}: {e}")

    async def _close_partial(self, symbol: str, quantity: float, reason: str):
        state = self._positions.get(symbol)
        if not state:
            return

        # 验证交易所实际持仓，防止幽灵仓位
        if not await self._verify_exchange_position(symbol, state["direction"]):
            logger.warning(f"Scalping ghost position detected for {symbol}, cleaning up internal state")
            self.cleanup_position(symbol, "scalping")
            return

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        price = float(ticker["last"])
        direction = state["direction"]
        close_direction = "sell" if direction == "long" else "buy"

        signal = Signal(
            symbol=symbol,
            strategy_name="scalping",
            signal_type=f"scalping_close_{reason}",
            direction=close_direction,
            price=price,
            quantity=quantity,
            leverage=state["leverage"],
            confidence=0.9,
            timestamp=datetime.now()
        )

        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
                "exit_reason": reason,
                "direction": signal.direction,
                "price": signal.price,
                "quantity": signal.quantity,
                "leverage": signal.leverage,
                "stop_loss": None,
                "take_profit": None,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat()
            }
        })

        state["quantity"] -= quantity
        state["partial_closes"].append({
            "price": price,
            "quantity": quantity,
            "reason": reason,
            "timestamp": datetime.now()
        })

        if state["quantity"] <= self._min_quantity_threshold:
            state["status"] = "closed"
            state["close_price"] = price
            state["close_time"] = datetime.now()

        pnl = (price - state["entry_price"]) / state["entry_price"] if direction == "long" else (state["entry_price"] - price) / state["entry_price"]
        pnl_usdt = pnl * quantity * state["entry_price"]
        self._update_daily_pnl(pnl_usdt)
        self._update_signal_performance(self._position_signal_type.get(symbol, "momentum"), pnl_usdt)
        # 平仓后立即失效缓存，防止后续操作误判为幽灵仓位
        self._invalidate_position_cache(symbol, direction)
        logger.info(f"Scalping partial close: {symbol}, reason: {reason}, qty: {quantity:.4f}, price: {price:.4f}, PnL: {pnl_usdt:.2f} USDT ({pnl:.2%})")
