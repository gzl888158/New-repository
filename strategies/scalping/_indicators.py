"""ScalpingStrategy mixin — 技术指标与盘口/量能特征计算。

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

class ScalpingIndicatorMixin:
    """技术指标与盘口/量能特征计算。"""

    def _calculate_rsi(self, prices: np.ndarray) -> float:
        if len(prices) < self._rsi_period + 1:
            return 50

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return 50

        deltas = np.diff(prices)
        gains = deltas.copy()
        losses = deltas.copy()

        gains[gains < 0] = 0
        losses[losses > 0] = 0
        losses = abs(losses)

        avg_gain = np.mean(gains[-self._rsi_period:])
        avg_loss = np.mean(losses[-self._rsi_period:])

        if np.isnan(avg_gain) or np.isinf(avg_gain):
            avg_gain = 0
        if np.isnan(avg_loss) or np.isinf(avg_loss):
            avg_loss = 0

        if avg_loss == 0:
            return 100
        if avg_gain == 0:
            return 0

        rs = avg_gain / avg_loss
        if np.isnan(rs) or np.isinf(rs):
            return 50

        rsi = 100 - (100 / (1 + rs))

        return max(0, min(100, rsi))

    def _calculate_stochastic(self, prices: np.ndarray) -> float:
        if len(prices) < self._stoch_period:
            return 50

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return 50

        recent_prices = prices[-self._stoch_period:]
        lowest_low = np.min(recent_prices)
        highest_high = np.max(recent_prices)

        if np.isnan(lowest_low) or np.isinf(lowest_low) or np.isnan(highest_high) or np.isinf(highest_high):
            return 50

        if highest_high == lowest_low:
            return 50

        k = ((prices[-1] - lowest_low) / (highest_high - lowest_low)) * 100

        if np.isnan(k) or np.isinf(k):
            return 50

        return max(0, min(100, k))

    def _calculate_macd(self, prices: np.ndarray):
        if len(prices) < self._macd_slow:
            return 0, 0, 0

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return 0, 0, 0

        ema_fast = self._calculate_ema(prices, self._macd_fast)
        ema_slow = self._calculate_ema(prices, self._macd_slow)

        # EMA不足period返回NaN时，MACD降级为0
        if np.isnan(ema_fast) or np.isnan(ema_slow):
            return 0, 0, 0

        # P0: 修复MACD信号线计算 —— 需要历史MACD值序列来计算EMA
        # 使用滚动缓冲区累积MACD值，取最近 signal_period 个值计算EMA
        macd_value = ema_fast - ema_slow
        buffer_key = f"macd_{self._macd_signal}"
        if not hasattr(self, '_macd_buffer') or self._macd_buffer is None:
            self._macd_buffer = {}
        if buffer_key not in self._macd_buffer:
            self._macd_buffer[buffer_key] = []
        buf = self._macd_buffer[buffer_key]
        buf.append(macd_value)
        if len(buf) > self._macd_signal * 3:
            buf.pop(0)

        macd = macd_value
        if len(buf) >= self._macd_signal:
            recent = buf[-self._macd_signal:]
            macd_signal = self._calculate_ema(recent, self._macd_signal)
        else:
            macd_signal = macd_value  # 数据不足时信号线=MACD线，柱状图为0

        macd_hist = macd - macd_signal

        if np.isnan(macd) or np.isinf(macd):
            macd = 0
        if np.isnan(macd_signal) or np.isinf(macd_signal):
            macd_signal = 0
        if np.isnan(macd_hist) or np.isinf(macd_hist):
            macd_hist = 0

        return macd, macd_signal, macd_hist

    def _calculate_ema(self, prices, period: int) -> float:
        if np.isscalar(prices):
            return float(prices)

        if not isinstance(prices, np.ndarray):
            prices = np.array(prices)

        if len(prices) < period:
            # 不足period时返回NaN，让上层降级处理，避免ema_fast-ema_slow始终为0
            return float('nan')

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return float(np.nanmean(prices))

        alpha = 2.0 / (period + 1)
        ema = prices[-period]

        for price in prices[-period + 1:]:
            ema = alpha * price + (1 - alpha) * ema

        if np.isnan(ema) or np.isinf(ema):
            return float(np.mean(prices[-period:]))

        return float(ema)

    def _calculate_bollinger_bands(self, prices: np.ndarray):
        if len(prices) < self._bb_period:
            return 0, 0, 0

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return 0, 0, 0

        middle = np.mean(prices[-self._bb_period:])
        std_dev = np.std(prices[-self._bb_period:])

        if np.isnan(middle) or np.isinf(middle):
            middle = 0
        if np.isnan(std_dev) or np.isinf(std_dev):
            std_dev = 0

        upper = middle + self._bb_std * std_dev
        lower = middle - self._bb_std * std_dev

        return upper, middle, lower

    def _get_atr(self, symbol: str) -> float:
        if symbol in self._momentum_cache:
            atr_5m = self._momentum_cache[symbol].get("atr_5m", 0)
            atr_1m = self._momentum_cache[symbol].get("atr_1m", 0)
            return max(atr_5m, atr_1m) if atr_5m > 0 else atr_1m
        return 0

    def _calculate_atr(self, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray) -> float:
        if len(highs) < self._atr_period or len(lows) < self._atr_period or len(closes) < self._atr_period:
            return 0

        if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
            return 0

        tr1 = highs[-self._atr_period:] - lows[-self._atr_period:]
        tr2 = np.abs(highs[-self._atr_period:] - np.roll(closes[-self._atr_period:], 1))
        tr3 = np.abs(lows[-self._atr_period:] - np.roll(closes[-self._atr_period:], 1))

        tr = np.maximum(np.maximum(tr1, tr2), tr3)
        atr = np.mean(tr)

        if np.isnan(atr) or np.isinf(atr):
            return 0

        return atr

    def _detect_volume_spike(self, volumes: np.ndarray) -> bool:
        if len(volumes) < 20:
            return False

        if np.any(np.isnan(volumes)) or np.any(np.isinf(volumes)):
            return False

        recent_volume = volumes[-1]
        avg_volume = np.mean(volumes[-20:-1])

        if avg_volume == 0:
            return False

        return recent_volume > avg_volume * self._volume_spike_factor

    def _detect_price_action_patterns(self, klines: List) -> List[str]:
        patterns = []

        if len(klines) < 3:
            return patterns

        try:
            recent = [
                {
                    "open": float(k[1]),
                    "close": float(k[4]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "body": abs(float(k[4]) - float(k[1])),
                    "range": float(k[2]) - float(k[3])
                }
                for k in klines[:3]
            ]

            if len(recent) >= 3:
                prev_prev, prev, curr = recent

                if curr["body"] > prev["body"] * 1.5 and curr["body"] > prev_prev["body"] * 1.5:
                    if curr["close"] > curr["open"] and prev["close"] < prev["open"]:
                        patterns.append("bullish_engulfing")
                    elif curr["close"] < curr["open"] and prev["close"] > prev["open"]:
                        patterns.append("bearish_engulfing")

                if prev_prev["body"] > prev["body"] * 2 and curr["body"] > prev["body"] * 2:
                    if curr["close"] > curr["open"] and prev["close"] < prev["open"]:
                        patterns.append("morning_star")
                    elif curr["close"] < curr["open"] and prev["close"] > prev["open"]:
                        patterns.append("evening_star")

                if curr["range"] < prev["range"] * 0.5:
                    if curr["close"] > curr["open"]:
                        patterns.append("bullish_hammer")
                    else:
                        patterns.append("bearish_hanging_man")

                if curr["body"] < prev["body"] * 0.3:
                    if curr["close"] > curr["open"]:
                        patterns.append("bullish_doji")
                    else:
                        patterns.append("bearish_doji")
        except (ValueError, IndexError):
            pass

        return patterns

    def _detect_rsi_divergence(self, klines: List, rsi_values: List[float]) -> str:
        if len(klines) < 10 or len(rsi_values) < 10:
            return ""

        try:
            closes = np.array([float(k[4]) for k in klines[:10]])

            recent_low = np.min(closes[-5:])
            earlier_low = np.min(closes[-10:-5])

            recent_rsi = np.min(rsi_values[-5:])
            earlier_rsi = np.min(rsi_values[-10:-5])

            if recent_low < earlier_low and recent_rsi > earlier_rsi and recent_rsi < 40:
                return "bullish_divergence"

            recent_high = np.max(closes[-5:])
            earlier_high = np.max(closes[-10:-5])

            recent_rsi_high = np.max(rsi_values[-5:])
            earlier_rsi_high = np.max(rsi_values[-10:-5])

            if recent_high > earlier_high and recent_rsi_high < earlier_rsi_high and recent_rsi_high > 60:
                return "bearish_divergence"
        except (ValueError, IndexError):
            pass

        return ""

    def _detect_trendline_break(self, klines: List, direction: str) -> bool:
        if len(klines) < 15:
            return False

        try:
            np.array([float(k[4]) for k in klines[:15]])

            if direction == "long":
                lows = np.array([float(k[3]) for k in klines[:15]])
                x = np.arange(len(lows))

                coef = np.polyfit(x, lows, 1)
                trendline = np.polyval(coef, x)

                recent_low = lows[-1]
                prev_low = lows[-2]

                if prev_low <= trendline[-2] * 0.999 and recent_low > trendline[-1] * 1.001:
                    return True
            else:
                highs = np.array([float(k[2]) for k in klines[:15]])
                x = np.arange(len(highs))

                coef = np.polyfit(x, highs, 1)
                trendline = np.polyval(coef, x)

                recent_high = highs[-1]
                prev_high = highs[-2]

                if prev_high >= trendline[-2] * 1.001 and recent_high < trendline[-1] * 0.999:
                    return True
        except (ValueError, IndexError):
            pass

        return False

    def _check_volume_profile(self, klines: List) -> Dict[str, Any]:
        if len(klines) < 30:
            return {"support_zones": [], "resistance_zones": []}

        try:
            volume_profile = {}

            for k in klines[:30]:
                close = round(float(k[4]), 2)
                volume = float(k[5])

                if close not in volume_profile:
                    volume_profile[close] = 0
                volume_profile[close] += volume

            sorted_prices = sorted(volume_profile.keys())
            total_volume = sum(volume_profile.values())
            # 零成交量时无法计算量价分布，直接返回空（避免除零）
            if total_volume <= 0:
                return {"support_zones": [], "resistance_zones": []}

            support_zones = []
            resistance_zones = []

            for i in range(1, len(sorted_prices) - 1):
                current_price = sorted_prices[i]
                current_volume = volume_profile[current_price]
                prev_volume = volume_profile[sorted_prices[i-1]]
                next_volume = volume_profile[sorted_prices[i+1]]

                if current_volume > prev_volume * 1.5 and current_volume > next_volume * 1.5:
                    if current_volume / total_volume > 0.02:
                        support_zones.append(current_price)

            for i in range(len(sorted_prices) - 1, 1, -1):
                current_price = sorted_prices[i]
                current_volume = volume_profile[current_price]

                if i > 0:
                    prev_volume = volume_profile[sorted_prices[i-1]]
                else:
                    prev_volume = 0
                if i < len(sorted_prices) - 1:
                    next_volume = volume_profile[sorted_prices[i+1]]
                else:
                    next_volume = 0

                if current_volume > prev_volume * 1.5 and current_volume > next_volume * 1.5:
                    if current_volume / total_volume > 0.02:
                        resistance_zones.append(current_price)

            return {
                "support_zones": sorted(support_zones),
                "resistance_zones": sorted(resistance_zones, reverse=True)
            }
        except (ValueError, IndexError):
            return {"support_zones": [], "resistance_zones": []}

    def _calculate_vwap(self, klines: List) -> float:
        if len(klines) < self._vwap_period:
            return float(klines[0][4]) if klines else 0

        total_pv = 0
        total_volume = 0

        for k in klines[:self._vwap_period]:
            try:
                close = float(k[4])
                volume = float(k[5])

                if np.isnan(close) or np.isinf(close) or np.isnan(volume) or np.isinf(volume) or volume < 0:
                    continue

                total_pv += close * volume
                total_volume += volume
            except (ValueError, IndexError):
                continue

        if total_volume <= 0:
            return float(klines[0][4]) if klines else 0

        vwap = total_pv / total_volume

        if np.isnan(vwap) or np.isinf(vwap):
            return float(klines[0][4]) if klines else 0

        return vwap

    def _calculate_volume_delta(self, klines: List) -> float:
        if len(klines) < 10:
            return 0

        recent_up = 0
        recent_down = 0

        for i in range(1, min(10, len(klines))):
            current_close = float(klines[i-1][4])
            prev_close = float(klines[i][4])
            volume = float(klines[i-1][5])

            if current_close > prev_close:
                recent_up += volume
            else:
                recent_down += volume

        if recent_up + recent_down == 0:
            return 0

        return (recent_up - recent_down) / (recent_up + recent_down)
