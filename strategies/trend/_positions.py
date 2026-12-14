"""TrendStrategy mixin — 开仓追踪/加仓/止盈止损/移动止损/退出。

由 strategies/trend_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import time
import numpy as np
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_trailing_stop, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from risk.dynamic_allocator import AdaptiveKelly
from strategies.trend_sub_strategies import (
    evaluate_ma_trend,
    evaluate_donchian,
    macd_zero_axis,
    rolling_return,
)
from strategies.funding_rate_enhancer import FundingRateEnhancer
from services.trend_vote import compute_trend_vote
from strategies._sl_uplink import report_stop_to_exchange


class TrendPositionMixin:
    """开仓追踪/加仓/止盈止损/移动止损/退出。"""

    def _detect_chase_level(self, symbol: str, direction: str, price: float, atr: float,
                            tier: str, klines) -> Tuple[str, str]:
        """追单分级检测（文档 5.2.3 + r144/B3-P4 衰减档）。

        规则：
        1. 单根K线涨跌幅超阈值 → 追涨/追跌**硬拦截**（大盘 tier1=3%，小盘 tier2/3=8%）；
           达到阈值的 `candle_ratio`（缺省 0.6）倍 → **衰减档**（仓位 ×factor）
        2. 价格偏离趋势中枢（近20根1H收盘均价）超过 1.5×ATR → 硬拦截；
           超过 `atr_ratio`（缺省 1.0）×ATR → 衰减档

        r134 §4 P4：SL 族 MFE p50 仅 0.29%，追价信号先衰减再谈是否开仓。
        返回 ("hard"|"mild"|"", reason)。数据不足/异常/衰减未启用时 mild 带不生效
        （hard 铁则不受开关影响）。
        """
        try:
            cfg = ((getattr(self, "config", {}) or {}).get("strategies", {}) or {}).get("trend", {}) or {}
            att = cfg.get("chase_attenuation", {}) or {}
            att_enabled = bool(att.get("enabled", False))
            candle_ratio = float(att.get("candle_ratio", 0.6) or 0.6)
            atr_ratio = float(att.get("atr_ratio", 1.0) or 1.0)

            candle_limit = 0.03 if tier == "tier1" else 0.08
            level, mild_reason = "", ""

            if klines and len(klines) >= 2:
                # 最近一根K线（可能未收盘），用当前价作为实时 close
                last_open = float(klines[-1][1])
                if last_open > 0:
                    candle_change = (price - last_open) / last_open
                    if direction == "long" and candle_change >= candle_limit:
                        return "hard", (
                            f"单根K线涨幅 {candle_change:.2%} 超过 {candle_limit:.0%}(tier={tier})，追高禁止"
                        )
                    if direction == "short" and candle_change <= -candle_limit:
                        return "hard", (
                            f"单根K线跌幅 {candle_change:.2%} 超过 {candle_limit:.0%}(tier={tier})，追低禁止"
                        )
                    adverse = candle_change if direction == "long" else -candle_change
                    if att_enabled and adverse >= candle_limit * candle_ratio:
                        level = "mild"
                        mild_reason = (
                            f"单根K线{'涨' if direction == 'long' else '跌'}幅 "
                            f"{abs(candle_change):.2%} ≥ {candle_limit * candle_ratio:.2%}"
                            f"(={candle_ratio:g}×{candle_limit:.0%} 阈值)，追单衰减"
                        )

            # 1.5×ATR 偏离：近20根1H收盘均价作为趋势中枢锚点
            if klines and len(klines) >= 5 and atr > 0:
                closes = [float(k[4]) for k in klines[-20:] if float(k[4]) > 0]
                if closes:
                    anchor = sum(closes) / len(closes)
                    dev_atr = (price - anchor) / atr if direction == "long" else (anchor - price) / atr
                    if dev_atr > 1.5:
                        return "hard", (
                            f"价格偏离趋势中枢 {dev_atr:.2f}×ATR (>1.5)，"
                            f"{'追高' if direction == 'long' else '追低'}，应等回踩/反弹"
                        )
                    if att_enabled and level != "mild" and dev_atr > atr_ratio:
                        level = "mild"
                        mild_reason = (
                            f"价格偏离趋势中枢 {dev_atr:.2f}×ATR (>{atr_ratio:g})，追单衰减"
                        )
            return level, mild_reason
        except Exception as e:
            logger.debug(f"_detect_chase_level error for {symbol}: {e}")
        return "", ""

    def _detect_chase(self, symbol: str, direction: str, price: float, atr: float, tier: str, klines) -> Tuple[bool, str]:
        """追单铁则检测（向后兼容包装）：仅 hard 档算"追单拦截"。"""
        level, reason = self._detect_chase_level(symbol, direction, price, atr, tier, klines)
        return level == "hard", reason if level == "hard" else ""

    def _compute_pending_anchor(self, symbol: str, direction: str, price: float, klines) -> float:
        """等位挂单锚点计算（文档 5.3）。

        趋势确认后不追行情，改在支撑/压力位挂 maker 单等回踩/反弹：
        - 开多：取近 12 根 1H K 线最低价作为支撑位（锚点必须低于现价，否则回退 0）
        - 开空：取近 12 根 1H K 线最高价作为压力位（锚点必须高于现价，否则回退 0）

        返回锚点价格；数据不足或锚点与方向矛盾时返回 0（执行层回退为普通盘口挂单）。
        """
        try:
            if not klines:
                return 0.0
            recent = klines[-12:]
            if len(recent) < 5:
                return 0.0
            lows = [float(k[3]) for k in recent if float(k[3]) > 0]
            highs = [float(k[2]) for k in recent if float(k[2]) > 0]
            if not lows or not highs:
                return 0.0
            if direction == "long":
                anchor = min(lows)  # 支撑位
                if anchor >= price:
                    return 0.0
            else:
                anchor = max(highs)  # 压力位
                if anchor <= price:
                    return 0.0
            return round(anchor, 6)
        except Exception as e:
            logger.debug(f"_compute_pending_anchor error for {symbol}: {e}")
            return 0.0

    def _detect_oscillation(self, symbol: str) -> Tuple[int, List[str]]:
        """震荡期识别（文档 5.4）：4 条件打分，识别无趋势震荡市。

        条件：
        1. ADX < 20（趋势强度不足）
        2. 均线缠绕（MA20 与 MA50 粘合 < 1%）
        3. 价格处于区间中部（price_position ∈ [0.4, 0.6]，无方向）
        4. 低波动 / 缩量（volatility=low 或 volume_ratio < 0.8）

        返回 (score: 0-4, reasons: 命中原因列表)。
        """
        score = 0
        reasons: List[str] = []
        try:
            ind = self._indicator_cache.get(symbol, {}).get("1H", {})
            ms = self._market_state.get(symbol, {})

            adx = ind.get("adx", 0) or 0
            if adx < 20:
                score += 1
                reasons.append(f"ADX={adx:.1f}<20")

            ma20 = ind.get("ma20", 0) or 0
            ma50 = ind.get("ma50", 0) or 0
            if ma20 > 0 and ma50 > 0 and abs(ma20 - ma50) / ma20 < 0.01:
                score += 1
                reasons.append("MA20/MA50缠绕")

            pp = float(ms.get("price_position", 0.5) if ms else 0.5)
            if 0.4 <= pp <= 0.6:
                score += 1
                reasons.append(f"价格居中({pp:.2f})")

            vol = ms.get("volatility", "normal") if ms else "normal"
            vr = float(ms.get("volume_ratio", 1.0) if ms else 1.0)
            if vol == "low" or vr < 0.8:
                score += 1
                reasons.append(f"低波/缩量(vol={vol},vr={vr:.2f})")
        except Exception as e:
            logger.debug(f"_detect_oscillation error for {symbol}: {e}")

        return score, reasons

    def _get_atr(self, symbol: str) -> float:
        for period in self._confirmation_periods:
            indicators = self._indicator_cache.get(symbol, {}).get(period.upper())
            if indicators:
                return indicators.get("atr", 0.01)
        return 0.01

    def _calculate_stop_loss(self, symbol: str, price: float, direction: str, atr: float) -> float:
        tier = get_currency_tier(symbol, self.config)
        precision = get_price_precision(symbol)

        if atr > 0:
            sl_pct = (atr * self._atr_multiplier) / price
        else:
            sl_pct = self._false_break_threshold

        sl_pct = max(self._false_break_threshold, sl_pct)

        tier_settings = self.config["currencies"][f"{tier}_settings"]
        slippage = tier_settings.get("slippage", 0.001)

        return calculate_stop_loss(price, direction, sl_pct, slippage, precision)

    def _calculate_take_profit(self, symbol: str, price: float, direction: str, atr: float) -> float:
        tier = get_currency_tier(symbol, self.config)
        precision = get_price_precision(symbol)

        if tier == "tier1":
            trailing = self._trailing_stop_tier1
        elif tier == "tier2":
            trailing = self._trailing_stop_tier2
        else:
            trailing = self._trailing_stop_tier3

        if atr > 0:
            tp_pct = (atr * self._atr_tp_multiplier) / price
        else:
            tp_pct = trailing * 5

        tier_settings = self.config["currencies"][f"{tier}_settings"]
        slippage = tier_settings.get("slippage", 0.001)

        return calculate_take_profit(price, direction, tp_pct, slippage, precision)

    async def _manage_positions(self):
        for symbol in list(self._position_state.keys()):
            state = self._position_state[symbol]
            if state["status"] != "open":
                continue

            ticker = await self.okx_client.get_ticker_async(symbol)
            if not ticker:
                continue

            current_price = float(ticker["last"])
            entry_price = state["entry_price"]
            direction = state["direction"]

            profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price
            state["current_profit"] = profit

            # P1-Fix: 统一止损比较 - 比较 adjusted_stop_loss 和 dynamic_stop_loss，取更严格的值
            adj_sl = state.get("adjusted_stop_loss")
            dyn_sl = state.get("dynamic_stop_loss")
            if adj_sl is not None and dyn_sl is not None:
                if direction == "long":
                    effective_stop = max(adj_sl, dyn_sl)
                else:
                    effective_stop = min(adj_sl, dyn_sl)
                state["adjusted_stop_loss"] = effective_stop
                state["dynamic_stop_loss"] = effective_stop

            if not check_profit_protection(entry_price, current_price, direction, self._profit_protection_max_drawdown):
                await self._close_position(symbol, force=True)
                state["status"] = "closed"
                logger.info(f"Trend profit protection triggered: {symbol}")
                continue

            await self._check_addition(symbol, current_price)
            await self._check_multiple_take_profit(symbol, current_price)
            await self._check_take_profit(symbol, current_price)

            # P0-4: 双重触发协调 — 如果交易所侧已有活跃的条件止损单，跳过策略级止损检查
            # 防止策略级轮询和交易所条件单同时触发导致双重平仓
            if hasattr(self, "_conditional_order_manager") and self._conditional_order_manager:
                if self._conditional_order_manager.has_active_conditional_orders(symbol, "stop_loss"):
                    logger.debug(f"P0-4: Skipping strategy SL check for {symbol} — exchange conditional SL active")
                else:
                    await self._check_stop_loss(symbol, current_price)
            else:
                await self._check_stop_loss(symbol, current_price)

            await self._check_trailing_stop(symbol, current_price)
            await self._check_trend_reversal(symbol, current_price)
            await self._check_time_exit(symbol, current_price)
            await self._check_volatility_spike_exit(symbol, current_price)

            # 行情反转智能落袋：动态止盈 + 反转减仓（HMM 为主 + 指标兜底）
            if self._stop_loss_manager and self._position_state[symbol].get("status") == "open":
                await self._stop_loss_manager.check_reversal_take_profit(
                    symbol=symbol,
                    strategy_name="trend",
                    current_price=current_price,
                    position_state=self._position_state[symbol],
                )

    async def _check_addition(self, symbol: str, current_price: float):
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return
        if state["additions"] >= self._max_additions:
            return

        direction = state["direction"]
        entry_price = state["entry_price"]
        atr = state["atr"]

        profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price

        if profit < 0.01:
            return

        atr_distance = atr / entry_price

        if direction == "long" and current_price > entry_price * (1 + atr_distance * (state["additions"] + 1)):
            await self._add_position(symbol)
        elif direction == "short" and current_price < entry_price * (1 - atr_distance * (state["additions"] + 1)):
            await self._add_position(symbol)

    async def _add_position(self, symbol: str):
        state = self._position_state[symbol]
        direction = state["direction"]

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        price = float(ticker["last"])
        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]
        leverage = tier_settings["leverage_max"]

        # P0-1: 使用 _get_effective_capital() 替代硬编码 total_capital（与 _generate_trend_signal 一致）
        total_capital = await asyncio.to_thread(self._get_effective_capital)
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = tier_settings["position_limit"]

        base_position = trading_capital * min(allocation, position_limit)
        # P0-1: 删除 base_position /= tier_count（与开仓逻辑 _generate_trend_signal 保持一致，
        # 原逻辑会让加仓仓位远小于开仓仓位，导致加仓无效）

        price_factor = 1.0
        if tier == "tier2":
            price_factor = 1.2
        elif tier == "tier3":
            price_factor = 1.4

        base_position *= price_factor

        min_lot_size = self._safe_float((await self.okx_client.get_instrument_info_async(symbol) or {}).get("lotSz", "1"), 1.0)
        margin_needed_for_min_lot = price * min_lot_size / leverage

        if base_position < margin_needed_for_min_lot:
            logger.warning(f"Insufficient capital for trend addition {symbol}: need {margin_needed_for_min_lot:.2f} USDT, have {base_position:.2f} USDT. Skipping.")
            return

        pyramid_factor = 0.7 ** state["additions"]
        add_quantity = base_position * self._addition_ratio * pyramid_factor * leverage / price

        # P0-1: 加仓前检查总持仓杠杆（不超过 max_leverage * 0.8）
        current_qty = state.get("current_quantity", 0)
        expected_total_value = (current_qty + add_quantity) * price
        if total_capital > 0 and expected_total_value / total_capital > leverage * 0.8:
            logger.warning(
                f"Trend add {symbol} skipped: expected total leverage "
                f"{expected_total_value/total_capital:.2f}x > {leverage*0.8:.2f}x (80% of max {leverage}x)"
            )
            return

        signal = Signal(
            symbol=symbol,
            strategy_name="trend",
            signal_type="trend_addition",
            direction=direction,
            price=price,
            quantity=add_quantity,
            leverage=leverage,
            confidence=0.6 + state["additions"] * 0.05,
            timestamp=datetime.now()
        )

        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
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

        # Bug fix: 加仓后更新 entry_price 为加权平均成本
        old_entry = state["entry_price"]
        old_qty = state["current_quantity"]
        state["entry_price"] = (old_entry * old_qty + price * add_quantity) / (old_qty + add_quantity)
        state["current_quantity"] += add_quantity
        state["additions"] += 1

        # 更新 atr（从当前 ticker 重新获取，确保止损基于最新波动率）
        new_atr = self._get_atr(symbol)
        if new_atr > 0:
            state["atr"] = new_atr

        # 基于新的 entry_price 重新计算 dynamic_stop_loss
        direction = state["direction"]
        new_stop_loss = self._calculate_stop_loss(symbol, state["entry_price"], direction, state["atr"])
        state["dynamic_stop_loss"] = new_stop_loss
        state["adjusted_stop_loss"] = new_stop_loss

        logger.info(f"Trend addition: {direction} {symbol} @ {price:.4f}, qty: {add_quantity:.4f}, "
                    f"new_entry: {state['entry_price']:.4f}, additions: {state['additions']}, pyramid: {pyramid_factor:.2f}")

    async def _check_take_profit(self, symbol: str, current_price: float):
        state = self._position_state[symbol]
        direction = state["direction"]
        entry_price = state["entry_price"]

        if direction == "long":
            state["peak_price"] = max(state["peak_price"], current_price)
        else:
            state["trough_price"] = min(state["trough_price"], current_price)

        profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price

        for target in self._profit_targets:
            if profit >= target["threshold"] and state["profit_taken"] < target["threshold"]:
                close_qty = state["current_quantity"] * target["close_ratio"]

                if close_qty > 0:
                    state["exit_reason"] = "take_profit"
                    await self._close_partial(symbol, close_qty, record_pnl=True)
                    state["current_quantity"] -= close_qty
                    state["profit_taken"] = target["threshold"]

                    if state["current_quantity"] <= 0:
                        state["status"] = "closed"
                        logger.info(f"Trend position fully closed via take profit: {symbol}")
                    return

    async def _check_trailing_stop(self, symbol: str, current_price: float):
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return
        direction = state["direction"]
        entry_price = state["entry_price"]

        profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price

        if profit > 0:
            tier = get_currency_tier(symbol, self.config)
            if tier == "tier1":
                trailing = self._trailing_stop_tier1
            elif tier == "tier2":
                trailing = self._trailing_stop_tier2
            else:
                trailing = self._trailing_stop_tier3

            # P2: Chandelier Exit - 盈利>2%后启用更智能的追踪止损
            chandelier_stop = 0.0
            if self._chandelier_exit_enabled:
                chandelier_stop = await self._calculate_chandelier_exit(symbol, direction, current_price)

            new_trailing_stop = calculate_trailing_stop(entry_price, current_price, direction,
                                                       trailing, self._trailing_stop_min)

            # 使用Chandelier Exit和传统追踪止损中更优的（更能保护利润的）
            if chandelier_stop > 0:
                if direction == "long":
                    effective_stop = max(new_trailing_stop, chandelier_stop)
                else:
                    effective_stop = min(new_trailing_stop, chandelier_stop)
            else:
                effective_stop = new_trailing_stop

            if direction == "long":
                tightened = effective_stop > state.get("dynamic_stop_loss", entry_price * (1 - trailing))
                if tightened:
                    state["dynamic_stop_loss"] = effective_stop
                peak_price = state["peak_price"]
                if current_price <= state.get("dynamic_stop_loss", peak_price * (1 - trailing)):
                    state["exit_reason"] = "trailing_stop"
                    await self._close_position(symbol, force=True)
                    logger.info(f"Trend trailing stop triggered: {symbol}, SL: {state['dynamic_stop_loss']:.4f}")
                elif tightened:
                    # r178.1：动态止损收紧档位上报交易所兜底 SL
                    await report_stop_to_exchange(self, symbol, direction, effective_stop, "trailing")
            else:
                tightened = effective_stop < state.get("dynamic_stop_loss", entry_price * (1 + trailing))
                if tightened:
                    state["dynamic_stop_loss"] = effective_stop
                trough_price = state["trough_price"]
                if current_price >= state.get("dynamic_stop_loss", trough_price * (1 + trailing)):
                    state["exit_reason"] = "trailing_stop"
                    await self._close_position(symbol, force=True)
                    logger.info(f"Trend trailing stop triggered: {symbol}, SL: {state['dynamic_stop_loss']:.4f}")
                elif tightened:
                    await report_stop_to_exchange(self, symbol, direction, effective_stop, "trailing")

    async def _check_stop_loss(self, symbol: str, current_price: float):
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return
        direction = state["direction"]
        entry_price = state["entry_price"]

        if self._volatility_adaptive_sl:
            atr = state.get("atr", 0)
            adjusted_sl = adjust_stop_loss_for_volatility(entry_price, direction, atr, self._false_break_threshold)
            state["adjusted_stop_loss"] = adjusted_sl
        else:
            adjusted_sl = entry_price * (1 - self._false_break_threshold) if direction == "long" else entry_price * (1 + self._false_break_threshold)

        # 硬性最大止损：无论ATR多大，止损不超过max_stop_loss_pct
        if direction == "long":
            max_sl = entry_price * (1 - self._max_stop_loss_pct)
            if adjusted_sl > max_sl:
                adjusted_sl = max_sl
                state["adjusted_stop_loss"] = adjusted_sl
        else:
            max_sl = entry_price * (1 + self._max_stop_loss_pct)
            if adjusted_sl < max_sl:
                adjusted_sl = max_sl
                state["adjusted_stop_loss"] = adjusted_sl

        # 保本止损：盈利达到阈值后将止损移至保本位
        profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price
        breakeven_trigger = self.config.get("strategies", {}).get("trend", {}).get("breakeven_trigger_pct", 0.015)
        breakeven_stop = self.config.get("strategies", {}).get("trend", {}).get("breakeven_stop_pct", 0.003)
        # r143（B3-P3）：trend 族保本层退场（breakeven_enabled=false），
        # 剩余仓位交给 EnhancedStopLoss 移动层（trailing_stop_pct 1.0%）保护。
        breakeven_enabled = self.config.get("strategies", {}).get("trend", {}).get("breakeven_enabled", True)

        if breakeven_enabled and profit >= breakeven_trigger:
            if direction == "long":
                breakeven_sl = entry_price * (1 + breakeven_stop)
                if breakeven_sl > adjusted_sl:
                    adjusted_sl = breakeven_sl
                    state["adjusted_stop_loss"] = adjusted_sl
            else:
                breakeven_sl = entry_price * (1 - breakeven_stop)
                if breakeven_sl < adjusted_sl:
                    adjusted_sl = breakeven_sl
                    state["adjusted_stop_loss"] = adjusted_sl

        loss = (entry_price - current_price) / entry_price if direction == "long" else (current_price - entry_price) / entry_price

        if direction == "long" and current_price <= adjusted_sl:
            state["exit_reason"] = "stop_loss"
            # P0: 使用StopLossManager统一执行止损（审计日志+强制执行）
            if self._stop_loss_manager:
                sl_executed = await self._stop_loss_manager.check_and_execute_stop_loss(
                    symbol=symbol,
                    strategy_name="trend",
                    current_price=current_price,
                    position_state=state
                )
                if not sl_executed:
                    # StopLossManager 返回 False 时降级到直接平仓
                    await self._close_position(symbol, force=True)
            else:
                await self._close_position(symbol, force=True)
            logger.info(f"Trend stop loss triggered: {symbol}, SL: {adjusted_sl:.4f}, Loss: {loss:.2%}")
        elif direction == "short" and current_price >= adjusted_sl:
            state["exit_reason"] = "stop_loss"
            if self._stop_loss_manager:
                sl_executed = await self._stop_loss_manager.check_and_execute_stop_loss(
                    symbol=symbol,
                    strategy_name="trend",
                    current_price=current_price,
                    position_state=state
                )
                if not sl_executed:
                    await self._close_position(symbol, force=True)
            else:
                await self._close_position(symbol, force=True)
            logger.info(f"Trend stop loss triggered: {symbol}, SL: {adjusted_sl:.4f}, Loss: {loss:.2%}")

    async def _check_trend_reversal(self, symbol: str, current_price: float):
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return
        # P0-3: 反转检查对所有持仓生效（原逻辑 additions < 2 直接 return，导致单层仓位无法反平）
        klines = await self.okx_client.get_kline_async(symbol, "1H", limit=12)
        if len(klines) < 6:
            return

        closes = np.array([float(kline[4]) for kline in klines])
        highs = np.array([float(kline[2]) for kline in klines])
        lows = np.array([float(kline[3]) for kline in klines])

        recent_avg = np.mean(closes[-3:])
        prev_avg = np.mean(closes[-6:-3])

        adx, plus_di, minus_di = self._calculate_adx(highs, lows, closes)
        rsi = self._calculate_rsi(closes)

        # P0-3: 打分制反转检测 - 每个条件贡献 1 分，>=3 平仓 50%，>=4 全部平仓
        if state["direction"] == "long":
            conditions = [
                recent_avg < prev_avg * 0.99,
                minus_di > plus_di,
                adx > self._reversal_adx_threshold,
                rsi > 50,
            ]
        else:
            conditions = [
                recent_avg > prev_avg * 1.01,
                plus_di > minus_di,
                adx > self._reversal_adx_threshold,
                rsi < 50,
            ]

        reversal_score = sum(1 for c in conditions if c)

        # 15m 级别确认：score >= 3 时拉取 15m K线验证反转方向
        # 15m 确认 → 维持原动作；15m 未确认 → 降级（全平→半仓，半仓→不动）
        confirmed_15m = False
        if reversal_score >= 3:
            confirmed_15m = await self._confirm_reversal_15m(symbol, state["direction"])

        if reversal_score >= 4 and confirmed_15m:
            # 1H 强反转 + 15m 确认 → 全部平仓
            await self._close_position(symbol, force=True)
            state["status"] = "reversed"
            logger.info(
                f"Trend reversal (full close) {symbol} {state['direction']}: "
                f"score={reversal_score}/4, 15m=confirmed, ADX={adx:.1f}, RSI={rsi:.1f}"
            )
        elif reversal_score >= 4 and not confirmed_15m:
            # 1H 强反转但 15m 未确认 → 降级为 50% 平仓
            state["exit_reason"] = "reversal"
            close_qty = state["current_quantity"] * 0.5
            if close_qty > 0:
                await self._close_partial(symbol, close_qty, record_pnl=True)
                state["current_quantity"] -= close_qty
                if state["current_quantity"] <= 0:
                    state["status"] = "reversed"
            logger.info(
                f"Trend reversal (50% close, 15m unconfirmed) {symbol} {state['direction']}: "
                f"score={reversal_score}/4, 15m=rejected, ADX={adx:.1f}, RSI={rsi:.1f}"
            )
        elif reversal_score >= 3 and confirmed_15m:
            # 1H 中等反转 + 15m 确认 → 平仓 50%
            state["exit_reason"] = "reversal"
            close_qty = state["current_quantity"] * 0.5
            if close_qty > 0:
                await self._close_partial(symbol, close_qty, record_pnl=True)
                state["current_quantity"] -= close_qty
                if state["current_quantity"] <= 0:
                    state["status"] = "reversed"
            logger.info(
                f"Trend reversal (50% close) {symbol} {state['direction']}: "
                f"score={reversal_score}/4, 15m=confirmed, ADX={adx:.1f}, RSI={rsi:.1f}"
            )
        elif reversal_score >= 3 and not confirmed_15m:
            # 1H 中等反转但 15m 未确认 → 不操作，继续观察
            logger.info(
                f"Trend reversal (skipped, 15m unconfirmed) {symbol} {state['direction']}: "
                f"score={reversal_score}/4, 15m=rejected, ADX={adx:.1f}, RSI={rsi:.1f}"
            )

    async def _confirm_reversal_15m(self, symbol: str, direction: str) -> bool:
        """15m 级别反转确认：EMA9/EMA21 交叉 + 近 3 根收盘趋势"""
        klines_15m = await self.okx_client.get_kline_async(symbol, "15m", limit=24)
        if len(klines_15m) < 22:
            return False

        closes_15m = np.array([float(k[4]) for k in klines_15m])
        ema9 = self._calculate_ema(closes_15m, 9)
        ema21 = self._calculate_ema(closes_15m, 21)

        # 15m EMA 交叉方向确认
        if direction == "long":
            ema_confirms = ema9 < ema21
        else:
            ema_confirms = ema9 > ema21

        # 近 3 根 15m 收盘趋势确认
        recent_3 = closes_15m[-3:]
        if direction == "long":
            trend_confirms = recent_3[-1] < recent_3[0]
        else:
            trend_confirms = recent_3[-1] > recent_3[0]

        return ema_confirms and trend_confirms

    async def _check_multiple_take_profit(self, symbol: str, current_price: float):
        """多级止盈：tp1/tp2/tp3 三级渐进止盈
        - tp1: 盈利达到 tp1_pct，平仓 tp1_ratio 比例
        - tp2: 盈利达到 tp2_pct，平仓 tp2_ratio 比例
        - tp3: 剩余仓位跟随 tp3_trailing_pct 移动止损
        """
        if not self._take_profit_enabled:
            return
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return
        direction = state["direction"]
        entry_price = state["entry_price"]
        profit = (current_price - entry_price) / entry_price if direction == "long" else (entry_price - current_price) / entry_price

        if profit <= 0:
            return

        # TP1: 第一级止盈
        if not state.get("tp1_triggered", False) and profit >= self._tp1_pct:
            close_qty = state["current_quantity"] * self._tp1_ratio
            if close_qty > 0:
                state["exit_reason"] = "tp1"
                await self._close_partial(symbol, close_qty, record_pnl=True)
                state["current_quantity"] -= close_qty
                state["tp1_triggered"] = True
                logger.info(f"Trend TP1 triggered: {symbol} profit={profit:.2%}, closed {self._tp1_ratio:.0%}")
                if state["current_quantity"] <= 0:
                    state["status"] = "closed"
                    return

        # TP2: 第二级止盈
        if not state.get("tp2_triggered", False) and profit >= self._tp2_pct:
            close_qty = state["current_quantity"] * self._tp2_ratio
            if close_qty > 0:
                state["exit_reason"] = "tp2"
                await self._close_partial(symbol, close_qty, record_pnl=True)
                state["current_quantity"] -= close_qty
                state["tp2_triggered"] = True
                logger.info(f"Trend TP2 triggered: {symbol} profit={profit:.2%}, closed {self._tp2_ratio:.0%}")
                if state["current_quantity"] <= 0:
                    state["status"] = "closed"
                    return

        # TP3: 剩余仓位移动止损（基于 tp3_trailing_pct）
        if state.get("tp3_triggered", False):
            return
        if state.get("tp1_triggered") and state.get("tp2_triggered") and state["current_quantity"] > 0:
            state["tp3_triggered"] = True
            logger.info(f"Trend TP3 activated: {symbol} remaining qty={state['current_quantity']:.4f}, trailing={self._tp3_trailing_pct:.2%}")

    async def _check_time_exit(self, symbol: str, current_price: float):
        """时间退出：持仓超过最大时长后强制平仓
        - 超过 time_exit_after_hours：部分平仓 time_exit_partial_pct
        - 超过 max_hold_hours：全部平仓
        """
        if not self._time_exit_enabled:
            return
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return

        entry_time = self._position_entry_times.get(symbol)
        if not entry_time:
            return

        hold_hours = (datetime.now() - entry_time).total_seconds() / 3600

        # 超过最大持仓时长：全部平仓
        if hold_hours >= self._max_hold_hours:
            state["exit_reason"] = "time_exit_full"
            await self._close_position(symbol, force=True)
            state["status"] = "closed"
            logger.info(f"Trend time exit (full): {symbol} held {hold_hours:.1f}h >= {self._max_hold_hours}h")
            return

        # 超过收紧止损时长：部分平仓
        if hold_hours >= self._time_exit_after_hours and not state.get("time_exit_partial_triggered", False):
            close_qty = state["current_quantity"] * self._time_exit_partial_pct
            if close_qty > 0:
                state["exit_reason"] = "time_exit_partial"
                await self._close_partial(symbol, close_qty, record_pnl=True)
                state["current_quantity"] -= close_qty
                state["time_exit_partial_triggered"] = True
                logger.info(f"Trend time exit (partial): {symbol} held {hold_hours:.1f}h >= {self._time_exit_after_hours}h, closed {self._time_exit_partial_pct:.0%}")
                if state["current_quantity"] <= 0:
                    state["status"] = "closed"

    async def _check_volatility_spike_exit(self, symbol: str, current_price: float):
        """波动率尖峰退出：检测到异常波动率放大时部分平仓
        - 当前ATR / 近N期ATR均值的比值 > vol_spike_threshold
        - 触发后部分平仓 vol_stop_partial_pct，并锁仓 volatility_lockout_minutes
        """
        if not self._volatility_stop_enabled:
            return
        state = self._position_state[symbol]
        if state.get("status") != "open":
            return

        # 检查是否在锁仓期内
        lockout = self._volatility_lockout_until.get(symbol)
        if lockout and datetime.now() < lockout:
            return

        state["direction"]
        atr = state.get("atr", 0)
        entry_price = state["entry_price"]
        if atr <= 0 or entry_price <= 0:
            return

        # 获取最近20根1H K线计算ATR均值
        try:
            klines = await self.okx_client.get_kline_async(symbol, "1H", limit=25)
            if len(klines) < 20:
                return
            highs = np.array([float(k[2]) for k in klines[-20:]])
            lows = np.array([float(k[3]) for k in klines[-20:]])
            closes = np.array([float(k[4]) for k in klines[-20:]])
            avg_atr = self._calculate_atr(highs, lows, closes)
            if avg_atr <= 0:
                return
        except Exception:
            return

        atr_ratio = atr / avg_atr

        if atr_ratio >= self._vol_spike_threshold:
            close_qty = state["current_quantity"] * self._vol_stop_partial_pct
            if close_qty > 0:
                state["exit_reason"] = "vol_spike"
                await self._close_partial(symbol, close_qty, record_pnl=True)
                state["current_quantity"] -= close_qty
                # 锁仓
                self._volatility_lockout_until[symbol] = datetime.now() + timedelta(minutes=self._volatility_lockout_minutes)
                logger.info(
                    f"Trend volatility spike exit: {symbol} ATR ratio={atr_ratio:.2f} >= {self._vol_spike_threshold}, "
                    f"closed {self._vol_stop_partial_pct:.0%}, locked until {self._volatility_lockout_until[symbol].strftime('%H:%M:%S')}"
                )
                if state["current_quantity"] <= 0:
                    state["status"] = "closed"

    def _get_dynamic_adx_threshold(self, symbol: str) -> float:
        """动态ADX阈值：根据市场波动率自适应调整ADX阈值
        - 高波动（volatility=high）：使用 adx_vol_high（更严格的趋势确认）
        - 低波动（volatility=low）：使用 adx_vol_low（更宽松的入场条件）
        - 正常：使用 adx_vol_normal
        """
        if not self._dynamic_adx_threshold:
            return self._adx_threshold
        market_state = self._market_state.get(symbol, {})
        volatility = market_state.get("volatility", "normal")
        if volatility == "high":
            return self._adx_vol_high
        elif volatility == "low":
            return self._adx_vol_low
        else:
            return self._adx_vol_normal

    def _update_trend_performance(self, pnl: float):
        """P33: 更新趋势策略性能追踪（含连续盈亏、PnL序列、回撤）"""
        perf = self._trend_performance
        perf["count"] += 1
        perf["total_pnl"] += pnl
        if pnl > 0:
            perf["wins"] += 1
            perf["total_profit"] = perf.get("total_profit", 0) + pnl
            perf["consecutive_wins"] = perf.get("consecutive_wins", 0) + 1
            perf["consecutive_losses"] = 0
        else:
            perf["losses"] += 1
            perf["total_loss"] = perf.get("total_loss", 0) + abs(pnl)
            perf["consecutive_losses"] = perf.get("consecutive_losses", 0) + 1
            perf["consecutive_wins"] = 0

        pnl_list = perf.setdefault("pnl_list", [])
        pnl_list.append(pnl)
        if len(pnl_list) > 200:
            perf["pnl_list"] = pnl_list[-200:]

        cum_pnl = float(sum(pnl_list))
        perf["peak_equity"] = max(perf.get("peak_equity", 0), cum_pnl)
        perf["max_drawdown"] = max(perf.get("max_drawdown", 0), perf["peak_equity"] - cum_pnl)

    def _calculate_kelly_position(self, base_position: float, symbol: str) -> float:
        """P33: 企业级凯利仓位计算（接入 AdaptiveKelly）

        用企业级凯利引擎替代/增强静态自适应仓位：
        - 贝叶斯胜率收缩 + 赔率收缩 + 市场状态 + 回撤 + 连续盈亏 + 样本量折扣

        Returns:
            调整后的仓位
        """
        perf = self._trend_performance
        total = perf.get("wins", 0) + perf.get("losses", 0)
        if total < 10:
            return base_position

        win_rate = perf["wins"] / total if total > 0 else 0
        avg_win = perf.get("total_profit", 0) / perf["wins"] if perf["wins"] > 0 else 0
        avg_loss = perf.get("total_loss", 0) / perf["losses"] if perf["losses"] > 0 else 0
        if avg_win <= 0 or avg_loss <= 0:
            return base_position

        state = self._market_state.get(symbol, {}).get("state", "unknown")
        regime = map_market_state_to_regime(state)

        total_equity = self._get_effective_capital()
        peak_equity = float(perf.get("peak_equity", 0.0))
        cum_pnl = float(sum(perf.get("pnl_list", [])))
        drawdown_pct = max(0.0, (peak_equity - cum_pnl) / total_equity) if total_equity > 0 else 0.0

        result = self._adaptive_kelly.compute_kelly(
            win_rate=win_rate,
            avg_win=avg_win,
            avg_loss=avg_loss,
            regime=regime,
            drawdown=drawdown_pct,
            consecutive_wins=int(perf.get("consecutive_wins", 0)),
            consecutive_losses=int(perf.get("consecutive_losses", 0)),
            trade_count=total,
        )
        final_kelly = result["final_kelly"]

        if final_kelly <= 0:
            adjusted = base_position * 0.5  # 无边际优势，减半
        else:
            adjusted = base_position * (1.0 + (final_kelly - 0.05) * 4.0)
            adjusted = max(base_position * 0.3, min(adjusted, base_position * 2.0))

        logger.debug(
            f"Enterprise Kelly sizing [trend]: win_rate={win_rate:.2%} → shrunk={result['wilson_win_rate']:.2%}, "
            f"b={result['shrunk_odds']:.2f}, kelly={final_kelly:.3f}, regime={regime}, "
            f"base={base_position:.2f}, adjusted={adjusted:.2f}"
        )
        return adjusted

    async def _close_partial(self, symbol: str, quantity: float, record_pnl: bool = False):
        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]
        leverage = tier_settings["leverage_max"]

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        price = float(ticker["last"])
        direction = self._position_state[symbol]["direction"]

        close_direction = "sell" if direction == "long" else "buy"

        state = self._position_state[symbol]
        exit_reason = state.get("exit_reason") or "manual"
        signal_type = "trend_close"
        if exit_reason == "stop_loss":
            signal_type = "stop_loss"
        elif exit_reason == "trailing_stop":
            signal_type = "trailing_stop"
        elif exit_reason == "take_profit":
            signal_type = "take_profit"
        elif exit_reason == "trend_reversal":
            signal_type = "trend_reversal"
        elif exit_reason == "profit_protection":
            signal_type = "profit_protection"
        elif exit_reason == "time_exit_full":
            signal_type = "time_exit"
        elif exit_reason == "vol_spike":
            signal_type = "vol_spike"

        # 记录部分平仓的 PNL（止盈/反转场景下调用时 record_pnl=True）
        if record_pnl and exit_reason in ("take_profit", "reversal"):
            entry_price = state.get("entry_price", 0)
            pnl_per_unit = (price - entry_price) if direction == "long" else (entry_price - price)
            partial_pnl = pnl_per_unit * quantity
            self._update_trend_performance(partial_pnl)
            logger.info(f"Trend partial close PNL recorded: {symbol} qty={quantity:.4f} pnl={partial_pnl:.4f}")

        signal = Signal(
            symbol=symbol,
            strategy_name="trend",
            signal_type=signal_type,
            direction=close_direction,
            price=price,
            quantity=quantity,
            leverage=leverage,
            confidence=0.9,
            timestamp=datetime.now()
        )

        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
                "direction": signal.direction,
                "price": signal.price,
                "quantity": signal.quantity,
                "leverage": signal.leverage,
                "stop_loss": None,
                "take_profit": None,
                "confidence": signal.confidence,
                "exit_reason": exit_reason,
                "timestamp": signal.timestamp.isoformat()
            }
        })

    async def _close_position(self, symbol: str, force: bool = False):
        state = self._position_state[symbol]
        # 最小持仓时长检查：避免闪开闪平吃手续费
        # 历史数据显示 25 笔 < 5min 平仓全部 pnl=0，纯损耗手续费
        # force=True 时跳过检查（用于止损/强平场景）
        if not force:
            entry_time = state.get("entry_time")
            if entry_time:
                hold_seconds = (datetime.now() - entry_time).total_seconds()
                if hold_seconds < self._min_hold_minutes * 60:
                    logger.debug(
                        f"Trend close skipped: {symbol} held {hold_seconds:.0f}s < min_hold {self._min_hold_minutes}min"
                    )
                    return
        # P0-1: 平仓前立即撤销该品种的所有条件单（TP/SL），防止平仓后120s内条件单仍挂在网上
        if hasattr(self, "_conditional_order_manager") and self._conditional_order_manager:
            try:
                self._conditional_order_manager.cancel_all_conditional_orders(symbol)
                logger.debug(f"P0-1: Canceled conditional orders for {symbol} before close")
            except Exception as e:
                logger.error(f"P0-1: Failed to cancel conditional orders for {symbol}: {e}")
        await self._close_partial(symbol, state["current_quantity"])
        # P0: 保留 "reversed" 状态，不覆盖为 "closed"，以便 get_stats 区分正常平仓和反转平仓
        if state.get("status") != "reversed":
            state["status"] = "closed"

        pnl = state.get("current_profit", 0) * state.get("current_quantity", 0) * state.get("entry_price", 0)
        self._update_trend_performance(pnl)

        # 清理状态：移除入场时间记录
        if symbol in self._position_entry_times:
            del self._position_entry_times[symbol]

    def get_stats(self) -> Dict[str, Any]:
        open_positions = sum(1 for p in self._position_state.values() if p["status"] == "open")
        total_additions = sum(p.get("additions", 0) for p in self._position_state.values())

        return {
            "strategy": "trend",
            "is_enabled": self._enabled,
            "open_positions": open_positions,
            "total_additions": total_additions,
            "monitored_symbols": len(self._all_symbols),
            "trend_performance": self._trend_performance,
            "multi_timeframe_confirmation": self._multi_timeframe_confirmation,
            "breakout_confirmation": self._breakout_confirmation,
            "position_details": [{
                "symbol": s,
                "direction": p["direction"],
                "entry_price": p["entry_price"],
                "current_quantity": p["current_quantity"],
                "additions": p.get("additions", 0),
                "status": p["status"],
                "atr": p.get("atr", 0),
                "current_profit": p.get("current_profit", 0)
            } for s, p in self._position_state.items() if p["status"] == "open"],
            # ghost_close 专项 Phase 4: 观测指标
            "use_fill_driven_position": self._use_fill_driven_position,
            "pending_entry_count": len(self._pending_entries),
            "fill_callback_hits": self._fill_callback_hits,
            "pending_timeout_cleaned": self._pending_timeout_cleaned,
            "ghost_close_count": sum(
                1 for p in self._position_state.values()
                if p.get("close_reason") == "ghost_position_cleaned"
            ),
        }
