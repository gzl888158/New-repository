"""TrendStrategy mixin — 指标计算（VWMA/RSI/MACD/ADX/ATR/EMA）。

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


class TrendIndicatorMixin:
    """指标计算（VWMA/RSI/MACD/ADX/ATR/EMA）。"""

    def _calculate_all_indicators(self, klines, symbol: str = ""):
        data = self._kline_to_df(klines)
        closes = np.array([d["close"] for d in data])
        highs = np.array([d["high"] for d in data])
        lows = np.array([d["low"] for d in data])
        volumes = np.array([d["volume"] for d in data])

        ma20 = np.mean(closes[-20:])
        ma50 = np.mean(closes[-50:])
        ma5 = np.mean(closes[-5:]) if len(closes) >= 5 else (np.mean(closes) if len(closes) > 0 else 0)
        ma60 = np.mean(closes[-60:]) if len(closes) >= 60 else ma50
        ema20 = self._calculate_ema(closes, 20)
        vwma20 = self._calculate_vwma(closes, volumes, 20)
        vwma50 = self._calculate_vwma(closes, volumes, 50)

        rsi = self._calculate_rsi(closes)
        macd, signal_line, histogram = self._calculate_macd(closes)
        adx, plus_di, minus_di = self._calculate_adx(highs, lows, closes, symbol)
        atr = self._calculate_atr(highs, lows, closes)

        recent_close = closes[-1]
        recent_high = np.max(highs[-20:])
        recent_low = np.min(lows[-20:])

        # 唐奇安通道（20周期高低点）与 ATR 波动率占比
        donchian_upper = recent_high
        donchian_lower = recent_low
        donchian_mid = (recent_high + recent_low) / 2 if recent_high and recent_low else 0
        atr_pct = atr / recent_close if recent_close > 0 else 0

        volume_ma20 = np.mean(volumes[-20:])
        recent_volume = volumes[-1]

        # 布林带 (20周期, 2标准差)
        bb_middle = ma20
        bb_std = np.std(closes[-20:]) if len(closes) >= 20 else np.std(closes[-10:]) if len(closes) >= 10 else 0
        bb_upper = bb_middle + bb_std * 2
        bb_lower = bb_middle - bb_std * 2

        # 随机指标近似 (14周期, 3周期平滑)
        stoch_k = 50
        stoch_d = 50
        if len(highs) >= 14 and len(lows) >= 14:
            h14 = np.max(highs[-14:])
            l14 = np.min(lows[-14:])
            if h14 != l14:
                raw_k = (recent_close - l14) / (h14 - l14) * 100
                stoch_k = float(np.clip(raw_k, 0, 100))
                stoch_d = float(np.clip((np.mean([raw_k] + list(np.clip(
                    [(closes[-i] - l14) / (h14 - l14) * 100 for i in range(2, min(5, len(closes)+1))], 0, 100
                )))), 0, 100))

        return {
            "ma20": ma20,
            "ma50": ma50,
            "ma5": ma5,
            "ma60": ma60,
            "ema20": ema20,
            "vwma20": vwma20,
            "vwma50": vwma50,
            "rsi": rsi,
            "macd": macd,
            "signal_line": signal_line,
            "histogram": histogram,
            "adx": adx,
            "+di": plus_di,
            "-di": minus_di,
            "atr": atr,
            "atr_pct": atr_pct,
            "recent_close": recent_close,
            "recent_high": recent_high,
            "recent_low": recent_low,
            "donchian_upper": donchian_upper,
            "donchian_lower": donchian_lower,
            "donchian_mid": donchian_mid,
            "volume_ma20": volume_ma20,
            "recent_volume": recent_volume,
            "bb_upper": bb_upper,
            "bb_middle": bb_middle,
            "bb_lower": bb_lower,
            "stoch_k": stoch_k,
            "stoch_d": stoch_d,
        }

    def _kline_to_df(self, klines):
        data = []
        for kline in klines:
            data.append({
                "timestamp": int(kline[0]),
                "open": float(kline[1]),
                "high": float(kline[2]),
                "low": float(kline[3]),
                "close": float(kline[4]),
                "volume": float(kline[5])
            })
        return sorted(data, key=lambda x: x["timestamp"])

    def _calculate_vwma(self, prices: np.ndarray, volumes: np.ndarray, period: int) -> float:
        if len(prices) < period:
            safe_prices = prices[~np.isnan(prices)]
            return np.mean(safe_prices) if len(safe_prices) > 0 else 0

        recent_prices = prices[-period:]
        recent_volumes = volumes[-period:]

        if np.any(np.isnan(recent_prices)) or np.any(np.isinf(recent_prices)) or \
           np.any(np.isnan(recent_volumes)) or np.any(np.isinf(recent_volumes)) or \
           np.any(recent_volumes < 0):
            safe_prices = recent_prices[~np.isnan(recent_prices)]
            return np.mean(safe_prices) if len(safe_prices) > 0 else 0

        total_pv = np.sum(recent_prices * recent_volumes)
        total_volume = np.sum(recent_volumes)

        if total_volume <= 0:
            return np.mean(recent_prices)

        vwma = total_pv / total_volume

        if np.isnan(vwma) or np.isinf(vwma):
            return np.mean(recent_prices)

        return vwma

    def _calculate_rsi(self, prices: np.ndarray) -> float:
        if len(prices) < self._rsi_period + 1:
            return 50

        deltas = np.diff(prices)
        gains = deltas.copy()
        losses = deltas.copy()

        gains[gains < 0] = 0
        losses[losses > 0] = 0
        losses = abs(losses)

        avg_gain = np.mean(gains[-self._rsi_period:])
        avg_loss = np.mean(losses[-self._rsi_period:])

        if avg_loss == 0:
            return 100
        if avg_gain == 0:
            return 0

        rs = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))

        return rsi

    def _calculate_macd(self, prices: np.ndarray) -> tuple:
        if len(prices) < 35:
            return 0, 0, 0

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return 0, 0, 0

        ema12 = self._calculate_ema_array(prices, 12)
        ema26 = self._calculate_ema_array(prices, 26)

        if len(ema12) == 0 or len(ema26) == 0:
            return 0, 0, 0

        if np.any(np.isnan(ema12)) or np.any(np.isinf(ema12)) or \
           np.any(np.isnan(ema26)) or np.any(np.isinf(ema26)):
            return 0, 0, 0

        min_len = min(len(ema12), len(ema26))
        ema12 = ema12[-min_len:]
        ema26 = ema26[-min_len:]

        macd_line = ema12 - ema26

        if len(macd_line) < 9:
            return 0, 0, 0

        if np.any(np.isnan(macd_line)) or np.any(np.isinf(macd_line)):
            return 0, 0, 0

        signal_line = self._calculate_ema_array(macd_line, 9)

        if len(signal_line) == 0 or np.any(np.isnan(signal_line)) or np.any(np.isinf(signal_line)):
            return 0, 0, 0

        histogram = macd_line[-len(signal_line):] - signal_line

        if np.any(np.isnan(histogram)) or np.any(np.isinf(histogram)):
            return 0, 0, 0

        if len(macd_line) > 0 and len(signal_line) > 0:
            return macd_line[-1], signal_line[-1], histogram[-1]
        return 0, 0, 0

    def _calculate_adx(self, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, symbol: str = "") -> tuple:
        if len(highs) < self._adx_period + 1:
            return 20, 25, 25

        if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or \
           np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or \
           np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
            return 20, 25, 25

        tr_values = []
        plus_di_values = []
        minus_di_values = []

        for i in range(1, len(highs)):
            try:
                tr = max(highs[i] - lows[i],
                         abs(highs[i] - closes[i-1]),
                         abs(lows[i] - closes[i-1]))
                tr_values.append(tr)

                plus_dm = highs[i] - highs[i-1]
                minus_dm = lows[i-1] - lows[i]

                if plus_dm > minus_dm and plus_dm > 0:
                    plus_dm_val = plus_dm
                else:
                    plus_dm_val = 0

                if minus_dm > plus_dm and minus_dm > 0:
                    minus_dm_val = minus_dm
                else:
                    minus_dm_val = 0

                plus_di_values.append(plus_dm_val)
                minus_di_values.append(minus_dm_val)
            except (ValueError, TypeError):
                continue

        if len(tr_values) < self._adx_period:
            return 20, 25, 25

        tr_smooth = np.mean(tr_values[-self._adx_period:])
        plus_di_smooth = np.mean(plus_di_values[-self._adx_period:])
        minus_di_smooth = np.mean(minus_di_values[-self._adx_period:])

        if np.isnan(tr_smooth) or np.isinf(tr_smooth) or tr_smooth == 0:
            return 20, 0, 0

        plus_di = (plus_di_smooth / tr_smooth) * 100
        minus_di = (minus_di_smooth / tr_smooth) * 100

        if np.isnan(plus_di) or np.isinf(plus_di):
            plus_di = 0
        if np.isnan(minus_di) or np.isinf(minus_di):
            minus_di = 0

        if plus_di + minus_di == 0:
            dx = 0
        else:
            dx = (abs(plus_di - minus_di) / (plus_di + minus_di)) * 100

        if np.isnan(dx) or np.isinf(dx):
            dx = 0

        # 修复：缓存dx历史序列，计算正确的 _adx_period 均值
        if symbol:
            if symbol not in self._dx_cache:
                self._dx_cache[symbol] = []
            self._dx_cache[symbol].append(dx)
            # 只保留最近 adx_period*2 个值，防止内存增长
            if len(self._dx_cache[symbol]) > self._adx_period * 3:
                self._dx_cache[symbol] = self._dx_cache[symbol][-self._adx_period * 2:]

            if len(self._dx_cache[symbol]) >= self._adx_period:
                adx = np.mean(self._dx_cache[symbol][-self._adx_period:])
            else:
                adx = np.mean(self._dx_cache[symbol])
        else:
            # 无symbol上下文时（如_reversal检测），用退避方案
            adx = np.mean([dx] * min(3, self._adx_period))

        if np.isnan(adx) or np.isinf(adx):
            adx = 20

        return max(0, min(100, adx)), max(0, min(100, plus_di)), max(0, min(100, minus_di))

    def _calculate_atr(self, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray) -> float:
        if len(highs) < self._atr_period + 1:
            if len(highs) >= 5:
                safe_highs = highs[-5:]
                safe_lows = lows[-5:]
                if np.any(np.isnan(safe_highs)) or np.any(np.isinf(safe_highs)) or \
                   np.any(np.isnan(safe_lows)) or np.any(np.isinf(safe_lows)):
                    return 0.01
                return np.mean(safe_highs - safe_lows)
            return 0.01

        if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or \
           np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or \
           np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
            return 0.01

        tr_values = []
        for i in range(1, len(highs)):
            try:
                tr = max(highs[i] - lows[i],
                         abs(highs[i] - closes[i-1]),
                         abs(lows[i] - closes[i-1]))
                tr_values.append(tr)
            except (ValueError, TypeError):
                continue

        if len(tr_values) < self._atr_period:
            return 0.01

        atr = np.mean(tr_values[-self._atr_period:])

        if np.isnan(atr) or np.isinf(atr) or atr <= 0:
            return 0.01

        return atr

    def _calculate_ema_array(self, prices: np.ndarray, period: int) -> np.ndarray:
        if len(prices) < period:
            return np.array([np.mean(prices)])

        multiplier = 2 / (period + 1)
        ema = np.zeros(len(prices))
        ema[period - 1] = np.mean(prices[:period])

        for i in range(period, len(prices)):
            ema[i] = prices[i] * multiplier + ema[i - 1] * (1 - multiplier)

        return ema[period - 1:]

    def _calculate_ema(self, prices: np.ndarray, period: int) -> float:
        if len(prices) < period:
            return np.mean(prices)

        multiplier = 2 / (period + 1)
        ema = np.zeros(len(prices))
        ema[period - 1] = np.mean(prices[:period])

        for i in range(period, len(prices)):
            ema[i] = prices[i] * multiplier + ema[i - 1] * (1 - multiplier)

        return ema[-1]
