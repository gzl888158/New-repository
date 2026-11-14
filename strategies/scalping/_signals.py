"""ScalpingStrategy mixin — 信号扫描与多类信号判定。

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

class ScalpingSignalMixin:
    """信号扫描与多类信号判定。"""

    async def _scan_for_signals(self):
        open_positions_count = sum(1 for p in self._positions.values() if p["status"] == "open")
        if open_positions_count >= self._max_positions:
            self._record_filter("global", "max_positions_reached")
            return

        if not self._check_drawdown_limit():
            self._record_filter("global", "drawdown_limit")
            return

        if not await asyncio.to_thread(self._check_daily_loss_limit):
            self._record_filter("global", "daily_loss_limit")
            return

        # P2: 全局信号密度控制 - 每分钟最多N个信号
        now = datetime.now()
        recent_count = sum(1 for s in self._recent_signals_list
                           if (now - s["timestamp"]).total_seconds() < 60)
        max_per_minute = self.config["strategies"]["scalping"].get("max_signals_per_minute", 4)
        if recent_count >= max_per_minute:
            self._record_filter("global", "signal_density")
            return

        async def _scan_symbol(symbol):
            if symbol in self._positions and self._positions[symbol]["status"] == "open":
                return
            if symbol in self._signal_cooldown:
                cooldown_remaining = (datetime.now() - self._signal_cooldown[symbol]).total_seconds()
                if cooldown_remaining < 60:
                    return
            lockout_until = self._volatility_lockout_until.get(symbol)
            if lockout_until and datetime.now() < lockout_until:
                return
            momentum = self._momentum_cache.get(symbol)
            if not momentum:
                return

            await self._update_breakout_levels(symbol)
            market_state = self._market_state.get(symbol, {"state": "range", "volatility": "normal"})
            active_signal_types = self._get_active_signal_types(market_state)

            if "breakout" in active_signal_types and self._aggressive_mode:
                await self._check_aggressive_long_signal(symbol, momentum)
                await self._check_aggressive_short_signal(symbol, momentum)
            if "momentum" in active_signal_types:
                if self._check_position_correlation(symbol, "long"):
                    await self._check_long_signal(symbol, momentum)
                if self._check_position_correlation(symbol, "short"):
                    await self._check_short_signal(symbol, momentum)
            if "mean_reversion" in active_signal_types:
                if self._check_position_correlation(symbol, "long"):
                    await self._check_mean_reversion_long(symbol, momentum)
                if self._check_position_correlation(symbol, "short"):
                    await self._check_mean_reversion_short(symbol, momentum)
            if "range" in active_signal_types:
                if self._check_position_correlation(symbol, "long"):
                    await self._check_range_long(symbol, momentum)
                if self._check_position_correlation(symbol, "short"):
                    await self._check_range_short(symbol, momentum)

        await asyncio.gather(*[_scan_symbol(sym) for sym in self._scalping_symbols])

    def _get_active_signal_types(self, market_state: Dict[str, Any]) -> List[str]:
        if not self._auto_select_signal_type:
            return self._signal_types_enabled

        state = market_state.get("state", "range")
        volatility = market_state.get("volatility", "normal")

        active_types = []

        if state in ["uptrend", "downtrend"]:
            active_types.append("momentum")
            if volatility == "high":
                active_types.append("breakout")
            active_types.append("mean_reversion")
        elif state == "range":
            active_types.append("range")
            active_types.append("mean_reversion")
            active_types.append("momentum")
        elif volatility == "high":
            active_types.append("breakout")
            active_types.append("momentum")
        elif volatility == "low":
            active_types.append("mean_reversion")
            active_types.append("range")
        else:
            active_types = ["momentum", "mean_reversion"]

        return [t for t in active_types if t in self._signal_types_enabled]

    def _get_best_signal_type(self) -> str:
        best_type = "momentum"
        best_score = -1

        for sig_type, perf in self._signal_type_performance.items():
            total = perf["wins"] + perf["losses"]
            if total < 3:
                continue
            win_rate = perf["wins"] / total
            total_profit = perf.get("total_profit", 0)
            total_loss = perf.get("total_loss", 0)
            profit_factor = total_profit / max(total_loss, 0.01)
            score = win_rate * 0.5 + min(profit_factor, 3) / 3 * 0.3 + min(total / 20, 1) * 0.2
            if score > best_score:
                best_score = score
                best_type = sig_type

        return best_type

    async def _check_mean_reversion_long(self, symbol: str, momentum: Dict[str, float]):
        rsi_1m = momentum.get("rsi_1m", 50)
        momentum.get("rsi_5m", 50)
        bb_upper = momentum.get("bb_upper", 0)
        bb_middle = momentum.get("bb_middle", 0)
        bb_lower = momentum.get("bb_lower", 0)
        vwap_1m = momentum.get("vwap_1m", 0)
        stoch_1m = momentum.get("stoch_1m", 50)
        atr_1m = momentum.get("atr_1m", 0)

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        if bb_lower == 0 or bb_middle == 0:
            return

        bb_position = (current_price - bb_lower) / (bb_upper - bb_lower) if bb_upper > bb_lower else 0.5
        vwap_distance = (current_price - vwap_1m) / vwap_1m if vwap_1m > 0 else 0

        conditions = []

        if rsi_1m <= self._mean_reversion_rsi_oversold:
            conditions.append(("rsi_oversold", 20))
        elif rsi_1m <= self._mean_reversion_rsi_oversold + 10:
            conditions.append(("rsi_low", 10))

        if bb_position <= self._mean_reversion_bb_threshold:
            conditions.append(("bb_lower", 20))
        elif bb_position <= 0.3:
            conditions.append(("bb_low", 10))

        if vwap_distance < -0.005:
            conditions.append(("below_vwap", 10))
        elif vwap_distance < -0.002:
            conditions.append(("slightly_below_vwap", 5))

        if stoch_1m < 20:
            conditions.append(("stoch_oversold", 15))
        elif stoch_1m < 30:
            conditions.append(("stoch_low", 8))

        if atr_1m > 0 and current_price < bb_lower + atr_1m * 0.5:
            conditions.append(("extreme_low", 15))

        rsi_divergence = momentum.get("divergence", "")
        if rsi_divergence == "bullish_divergence":
            conditions.append(("bullish_divergence", 20))

        support_zones = momentum.get("support_zones", [])
        for zone in support_zones:
            if zone * 0.99 <= current_price <= zone * 1.01:
                conditions.append(("support_zone", 15))
                break

        weighted_score = sum(c[1] for c in conditions)
        max_score = 100.0

        if max_score == 0:
            return

        raw_confidence = min(0.9, weighted_score / max_score)

        threshold = 0.45
        market_state = self._market_state.get(symbol, {"state": "range"})
        if market_state.get("state") == "range":
            threshold = 0.40
        if market_state.get("volatility") == "low":
            threshold = 0.38

        if weighted_score >= max_score * threshold:
            # 归一化 confidence：mean_reversion 的「加权评分/100」天然偏低（典型 0.38~0.6），
            # 与智能决策引擎全局 0.43 阈值系统性错配。将「刚过 threshold」映射到 ~0.5、
            # 「满分」映射到 ~0.9，使置信度量纲与 momentum 等信号对齐。
            span = max(1e-9, 0.9 - threshold)
            confidence = 0.5 + (raw_confidence - threshold) / span * 0.4
            confidence += self._trend_alignment_adjust(symbol, "buy")
            confidence = min(0.95, max(0.35, confidence))
            await self._generate_signal_with_type(symbol, "long", current_price, confidence, "mean_reversion")

    async def _check_mean_reversion_short(self, symbol: str, momentum: Dict[str, float]):
        rsi_1m = momentum.get("rsi_1m", 50)
        momentum.get("rsi_5m", 50)
        bb_upper = momentum.get("bb_upper", 0)
        bb_middle = momentum.get("bb_middle", 0)
        bb_lower = momentum.get("bb_lower", 0)
        vwap_1m = momentum.get("vwap_1m", 0)
        stoch_1m = momentum.get("stoch_1m", 50)
        atr_1m = momentum.get("atr_1m", 0)

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        if bb_upper == 0 or bb_middle == 0:
            return

        bb_position = (current_price - bb_lower) / (bb_upper - bb_lower) if bb_upper > bb_lower else 0.5
        vwap_distance = (current_price - vwap_1m) / vwap_1m if vwap_1m > 0 else 0

        conditions = []

        if rsi_1m >= self._mean_reversion_rsi_overbought:
            conditions.append(("rsi_overbought", 20))
        elif rsi_1m >= self._mean_reversion_rsi_overbought - 10:
            conditions.append(("rsi_high", 10))

        if bb_position >= 1 - self._mean_reversion_bb_threshold:
            conditions.append(("bb_upper", 20))
        elif bb_position >= 0.7:
            conditions.append(("bb_high", 10))

        if vwap_distance > 0.005:
            conditions.append(("above_vwap", 10))
        elif vwap_distance > 0.002:
            conditions.append(("slightly_above_vwap", 5))

        if stoch_1m > 80:
            conditions.append(("stoch_overbought", 15))
        elif stoch_1m > 70:
            conditions.append(("stoch_high", 8))

        if atr_1m > 0 and current_price > bb_upper - atr_1m * 0.5:
            conditions.append(("extreme_high", 15))

        rsi_divergence = momentum.get("divergence", "")
        if rsi_divergence == "bearish_divergence":
            conditions.append(("bearish_divergence", 20))

        resistance_zones = momentum.get("resistance_zones", [])
        for zone in resistance_zones:
            if zone * 0.99 <= current_price <= zone * 1.01:
                conditions.append(("resistance_zone", 15))
                break

        weighted_score = sum(c[1] for c in conditions)
        max_score = 100.0

        if max_score == 0:
            return

        raw_confidence = min(0.9, weighted_score / max_score)

        threshold = 0.45
        market_state = self._market_state.get(symbol, {"state": "range"})
        if market_state.get("state") == "range":
            threshold = 0.40
        if market_state.get("volatility") == "low":
            threshold = 0.38

        if weighted_score >= max_score * threshold:
            # 归一化 confidence：mean_reversion 的「加权评分/100」天然偏低（典型 0.38~0.6），
            # 与智能决策引擎全局 0.43 阈值系统性错配。将「刚过 threshold」映射到 ~0.5、
            # 「满分」映射到 ~0.9，使置信度量纲与 momentum 等信号对齐。
            span = max(1e-9, 0.9 - threshold)
            confidence = 0.5 + (raw_confidence - threshold) / span * 0.4
            confidence += self._trend_alignment_adjust(symbol, "sell")
            confidence = min(0.95, max(0.35, confidence))
            await self._generate_signal_with_type(symbol, "short", current_price, confidence, "mean_reversion")

    async def _check_range_long(self, symbol: str, momentum: Dict[str, float]):
        bb_lower = momentum.get("bb_lower", 0)
        bb_upper = momentum.get("bb_upper", 0)
        bb_middle = momentum.get("bb_middle", 0)
        rsi_1m = momentum.get("rsi_1m", 50)
        stoch_1m = momentum.get("stoch_1m", 50)
        momentum.get("vwap_1m", 0)
        volume_delta = momentum.get("volume_delta", 0)

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])
        breakout_levels = self._breakout_levels.get(symbol)

        if not breakout_levels or bb_lower == 0 or bb_upper == 0:
            return

        support = breakout_levels["support"]
        resistance = breakout_levels["resistance"]
        range_size = breakout_levels["range"]

        if range_size == 0:
            return

        price_in_range = support <= current_price <= resistance
        range_width = range_size / current_price if current_price > 0 else 0

        if not price_in_range or range_width > 0.03:
            return

        position_in_range = (current_price - support) / range_size if range_size > 0 else 0.5

        conditions = []

        if position_in_range < 0.25:
            conditions.append(("near_support", 25))
        elif position_in_range < 0.35:
            conditions.append(("lower_range", 15))

        if rsi_1m < 40:
            conditions.append(("rsi_low", 15))
        elif rsi_1m < 50:
            conditions.append(("rsi_neutral_low", 8))

        if stoch_1m < 30:
            conditions.append(("stoch_low", 15))
        elif stoch_1m < 50:
            conditions.append(("stoch_neutral_low", 8))

        if current_price > bb_middle and current_price < bb_middle * 1.002:
            conditions.append(("below_middle", 10))

        if volume_delta > 0.2:
            conditions.append(("volume_support", 10))

        support_zones = momentum.get("support_zones", [])
        for zone in support_zones:
            if zone * 0.995 <= current_price <= zone * 1.005:
                conditions.append(("volume_support_zone", 15))
                break

        weighted_score = sum([c[1] for c in conditions])
        max_score = 80.0

        if max_score == 0:
            return

        confidence = min(0.85, weighted_score / max_score)
        confidence += self._trend_alignment_adjust(symbol, "buy")
        confidence = min(0.95, max(0.0, confidence))

        threshold = self._range_scalp_threshold
        if weighted_score >= max_score * threshold:
            await self._generate_signal_with_type(symbol, "long", current_price, confidence, "range")

    async def _check_range_short(self, symbol: str, momentum: Dict[str, float]):
        bb_lower = momentum.get("bb_lower", 0)
        bb_upper = momentum.get("bb_upper", 0)
        bb_middle = momentum.get("bb_middle", 0)
        rsi_1m = momentum.get("rsi_1m", 50)
        stoch_1m = momentum.get("stoch_1m", 50)
        momentum.get("vwap_1m", 0)
        volume_delta = momentum.get("volume_delta", 0)

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])
        breakout_levels = self._breakout_levels.get(symbol)

        if not breakout_levels or bb_lower == 0 or bb_upper == 0:
            return

        support = breakout_levels["support"]
        resistance = breakout_levels["resistance"]
        range_size = breakout_levels["range"]

        if range_size == 0:
            return

        price_in_range = support <= current_price <= resistance
        range_width = range_size / current_price if current_price > 0 else 0

        if not price_in_range or range_width > 0.03:
            return

        position_in_range = (current_price - support) / range_size if range_size > 0 else 0.5

        conditions = []

        if position_in_range > 0.75:
            conditions.append(("near_resistance", 25))
        elif position_in_range > 0.65:
            conditions.append(("upper_range", 15))

        if rsi_1m > 60:
            conditions.append(("rsi_high", 15))
        elif rsi_1m > 50:
            conditions.append(("rsi_neutral_high", 8))

        if stoch_1m > 70:
            conditions.append(("stoch_high", 15))
        elif stoch_1m > 50:
            conditions.append(("stoch_neutral_high", 8))

        if current_price > bb_middle and current_price < bb_middle * 1.002:
            conditions.append(("above_middle", 10))

        if volume_delta < -0.2:
            conditions.append(("volume_resistance", 10))

        resistance_zones = momentum.get("resistance_zones", [])
        for zone in resistance_zones:
            if zone * 0.995 <= current_price <= zone * 1.005:
                conditions.append(("volume_resistance_zone", 15))
                break

        weighted_score = sum([c[1] for c in conditions])
        max_score = 80.0

        if max_score == 0:
            return

        confidence = min(0.85, weighted_score / max_score)
        confidence += self._trend_alignment_adjust(symbol, "sell")
        confidence = min(0.95, max(0.0, confidence))

        threshold = self._range_scalp_threshold
        if weighted_score >= max_score * threshold:
            await self._generate_signal_with_type(symbol, "short", current_price, confidence, "range")

    async def _generate_signal_with_type(self, symbol: str, direction: str, price: float, confidence: float, signal_type: str):
        self._position_signal_type[symbol] = signal_type
        await self._generate_signal(symbol, direction, price, confidence)

    async def _update_breakout_levels(self, symbol: str):
        klines_1m = self._last_klines.get(symbol, {}).get("1m", [])
        if len(klines_1m) < 20:
            return

        highs = np.array([float(k[2]) for k in klines_1m[:20]])
        lows = np.array([float(k[3]) for k in klines_1m[:20]])

        self._breakout_levels[symbol] = {
            "resistance": np.max(highs),
            "support": np.min(lows),
            "range": np.max(highs) - np.min(lows)
        }

    async def _check_long_signal(self, symbol: str, momentum: Dict[str, float]):
        rsi_1m = momentum.get("rsi_1m", 50)
        rsi_5m = momentum.get("rsi_5m", 50)
        rsi_15m = momentum.get("rsi_15m", 50)
        stoch_1m = momentum.get("stoch_1m", 50)
        vwap_1m = momentum.get("vwap_1m", 0)
        volume_delta = momentum.get("volume_delta", 0)
        momentum.get("price_above_vwap", False)
        macd = momentum.get("macd", 0)
        macd_signal = momentum.get("macd_signal", 0)
        macd_hist = momentum.get("macd_hist", 0)
        macd_5m = momentum.get("macd_5m", 0)
        macd_signal_5m = momentum.get("macd_signal_5m", 0)
        bb_lower = momentum.get("bb_lower", 0)
        bb_middle = momentum.get("bb_middle", 0)
        momentum.get("atr_1m", 0)
        volume_spike = momentum.get("volume_spike", False)
        price_action_patterns = momentum.get("price_action_patterns", [])

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        weighted_score = 0.0
        max_score = 0.0

        if rsi_1m < self._rsi_oversold + 15:
            weighted_score += 15.0
            if rsi_1m < self._rsi_oversold + 5:
                weighted_score += 10.0
        max_score += 25.0

        if rsi_5m < 45:
            weighted_score += 10.0
        elif rsi_5m < 55:
            weighted_score += 5.0
        max_score += 10.0

        if rsi_15m < 50:
            weighted_score += 5.0
        max_score += 5.0

        if stoch_1m < 25:
            weighted_score += 10.0
            if stoch_1m < 15:
                weighted_score += 5.0
        max_score += 15.0

        if volume_delta > self._volume_delta_threshold:
            weighted_score += 10.0
            if volume_delta > 0.5:
                weighted_score += 5.0
        max_score += 15.0

        if volume_spike:
            weighted_score += 10.0
        max_score += 10.0

        if current_price > vwap_1m * 1.001:
            weighted_score += 10.0
        max_score += 10.0

        if macd > macd_signal and macd_hist > 0:
            weighted_score += 10.0
            if macd_5m > macd_signal_5m:
                weighted_score += 5.0
        max_score += 15.0

        if current_price >= bb_lower and current_price <= bb_middle:
            weighted_score += 10.0
        elif current_price < bb_lower:
            weighted_score += 5.0
        max_score += 10.0

        if "bullish_engulfing" in price_action_patterns:
            weighted_score += 15.0
        elif "morning_star" in price_action_patterns:
            weighted_score += 12.0
        elif "bullish_hammer" in price_action_patterns:
            weighted_score += 8.0
        max_score += 15.0

        if await self._check_momentum_reversal(symbol, "long"):
            weighted_score += 10.0
        max_score += 10.0

        if await self._check_order_book_strength(symbol, "long"):
            weighted_score += 10.0
        max_score += 10.0

        divergence = momentum.get("divergence", "")
        trendline_break_long = momentum.get("trendline_break_long", False)
        support_zones = momentum.get("support_zones", [])

        if divergence == "bullish_divergence":
            weighted_score += 20.0
        max_score += 20.0

        if trendline_break_long:
            weighted_score += 15.0
        max_score += 15.0

        for zone in support_zones:
            if zone * 0.995 <= current_price <= zone * 1.005:
                weighted_score += 10.0
                break
        max_score += 10.0

        confidence = min(0.95, weighted_score / max(max_score, 1e-9))

        threshold_ratio = 0.40
        if self._adaptive_enabled:
            market_state = self._market_state.get(symbol, {"state": "range", "volatility": "normal"})
            if market_state.get("volatility") == "low":
                threshold_ratio = 0.35
            elif market_state.get("volatility") == "high":
                threshold_ratio = 0.45
            if market_state.get("state") == "range":
                threshold_ratio -= 0.03

        if weighted_score >= max_score * threshold_ratio:
            await self._generate_signal(symbol, "long", current_price, confidence)

    async def _check_short_signal(self, symbol: str, momentum: Dict[str, float]):
        rsi_1m = momentum.get("rsi_1m", 50)
        rsi_5m = momentum.get("rsi_5m", 50)
        rsi_15m = momentum.get("rsi_15m", 50)
        stoch_1m = momentum.get("stoch_1m", 50)
        vwap_1m = momentum.get("vwap_1m", 0)
        volume_delta = momentum.get("volume_delta", 0)
        momentum.get("price_above_vwap", False)
        macd = momentum.get("macd", 0)
        macd_signal = momentum.get("macd_signal", 0)
        macd_hist = momentum.get("macd_hist", 0)
        macd_5m = momentum.get("macd_5m", 0)
        macd_signal_5m = momentum.get("macd_signal_5m", 0)
        bb_upper = momentum.get("bb_upper", 0)
        bb_middle = momentum.get("bb_middle", 0)
        momentum.get("atr_1m", 0)
        volume_spike = momentum.get("volume_spike", False)
        price_action_patterns = momentum.get("price_action_patterns", [])

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        weighted_score = 0.0
        max_score = 0.0

        if rsi_1m > self._rsi_overbought - 15:
            weighted_score += 15.0
            if rsi_1m > self._rsi_overbought - 5:
                weighted_score += 10.0
        max_score += 25.0

        if rsi_5m > 55:
            weighted_score += 10.0
        elif rsi_5m > 45:
            weighted_score += 5.0
        max_score += 10.0

        if rsi_15m > 50:
            weighted_score += 5.0
        max_score += 5.0

        if stoch_1m > 75:
            weighted_score += 10.0
            if stoch_1m > 85:
                weighted_score += 5.0
        max_score += 15.0

        if volume_delta < -self._volume_delta_threshold:
            weighted_score += 10.0
            if volume_delta < -0.5:
                weighted_score += 5.0
        max_score += 15.0

        if volume_spike:
            weighted_score += 10.0
        max_score += 10.0

        if current_price < vwap_1m * 0.999:
            weighted_score += 10.0
        max_score += 10.0

        if macd < macd_signal and macd_hist < 0:
            weighted_score += 10.0
            if macd_5m < macd_signal_5m:
                weighted_score += 5.0
        max_score += 15.0

        if current_price <= bb_upper and current_price >= bb_middle:
            weighted_score += 10.0
        elif current_price > bb_upper:
            weighted_score += 5.0
        max_score += 10.0

        if "bearish_engulfing" in price_action_patterns:
            weighted_score += 15.0
        elif "evening_star" in price_action_patterns:
            weighted_score += 12.0
        elif "bearish_hanging_man" in price_action_patterns:
            weighted_score += 8.0
        max_score += 15.0

        if await self._check_momentum_reversal(symbol, "short"):
            weighted_score += 10.0
        max_score += 10.0

        if await self._check_order_book_strength(symbol, "short"):
            weighted_score += 10.0
        max_score += 10.0

        divergence = momentum.get("divergence", "")
        trendline_break_short = momentum.get("trendline_break_short", False)
        resistance_zones = momentum.get("resistance_zones", [])

        if divergence == "bearish_divergence":
            weighted_score += 20.0
        max_score += 20.0

        if trendline_break_short:
            weighted_score += 15.0
        max_score += 15.0

        for zone in resistance_zones:
            if zone * 0.995 <= current_price <= zone * 1.005:
                weighted_score += 10.0
                break
        max_score += 10.0

        confidence = min(0.95, weighted_score / max_score)

        threshold_ratio = 0.40
        if self._adaptive_enabled:
            market_state = self._market_state.get(symbol, {"state": "range", "volatility": "normal"})
            if market_state.get("volatility") == "low":
                threshold_ratio = 0.35
            elif market_state.get("volatility") == "high":
                threshold_ratio = 0.45
            if market_state.get("state") == "range":
                threshold_ratio -= 0.03

        if weighted_score >= max_score * threshold_ratio:
            await self._generate_signal(symbol, "short", current_price, confidence)

    async def _check_aggressive_long_signal(self, symbol: str, momentum: Dict[str, float]):
        rsi_1m = momentum.get("rsi_1m", 50)
        rsi_5m = momentum.get("rsi_5m", 50)
        vwap_1m = momentum.get("vwap_1m", 0)
        volume_delta = momentum.get("volume_delta", 0)
        price_above_vwap = momentum.get("price_above_vwap", False)
        stoch_1m = momentum.get("stoch_1m", 50)

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])
        breakout_levels = self._breakout_levels.get(symbol)

        if not breakout_levels:
            return

        base_conditions = [
            current_price > breakout_levels["resistance"] * 1.001,
            volume_delta > 0.5,
            current_price > vwap_1m * 1.002,
            rsi_1m < 75
        ]

        quality_conditions = [
            rsi_5m > 50,
            stoch_1m < 80,
            price_above_vwap,
            breakout_levels["range"] > vwap_1m * 0.005
        ]

        signal_strength = sum(base_conditions) * 0.2
        signal_strength += sum(quality_conditions) * 0.05
        signal_strength += min(volume_delta, 1.0) * 0.1

        if all(base_conditions) and signal_strength >= 0.7:
            confidence = 0.6 + signal_strength * 0.3
            await self._generate_signal(symbol, "long", current_price, min(0.95, confidence))
        elif all(base_conditions):
            logger.debug(f"Aggressive long signal filtered - insufficient quality: {signal_strength:.2f} for {symbol}")

    async def _check_aggressive_short_signal(self, symbol: str, momentum: Dict[str, float]):
        rsi_1m = momentum.get("rsi_1m", 50)
        rsi_5m = momentum.get("rsi_5m", 50)
        vwap_1m = momentum.get("vwap_1m", 0)
        volume_delta = momentum.get("volume_delta", 0)
        price_above_vwap = momentum.get("price_above_vwap", False)
        stoch_1m = momentum.get("stoch_1m", 50)

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])
        breakout_levels = self._breakout_levels.get(symbol)

        if not breakout_levels:
            return

        base_conditions = [
            current_price < breakout_levels["support"] * 0.999,
            volume_delta < -0.5,
            current_price < vwap_1m * 0.998,
            rsi_1m > 25
        ]

        quality_conditions = [
            rsi_5m < 50,
            stoch_1m > 20,
            not price_above_vwap,
            breakout_levels["range"] > vwap_1m * 0.005
        ]

        signal_strength = sum(base_conditions) * 0.2
        signal_strength += sum(quality_conditions) * 0.05
        signal_strength += min(abs(volume_delta), 1.0) * 0.1

        if all(base_conditions) and signal_strength >= 0.7:
            confidence = 0.6 + signal_strength * 0.3
            await self._generate_signal(symbol, "short", current_price, min(0.95, confidence))
        elif all(base_conditions):
            logger.debug(f"Aggressive short signal filtered - insufficient quality: {signal_strength:.2f} for {symbol}")
