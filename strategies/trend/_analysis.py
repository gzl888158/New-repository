"""TrendStrategy mixin — 强化分析/共振/背离/结构/凯利与置信度融合。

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


class TrendAnalysisMixin:
    """强化分析/共振/背离/结构/凯利与置信度融合。"""

    # ===================== 强化：多周期趋势共振检测 =====================

    async def _detect_multi_timeframe_resonance(self, symbol: str) -> Dict[str, Any]:
        """多周期趋势共振检测：检查多个时间框架是否指向同一方向
        返回: {"direction": "long/short/None", "resonance_score": 0-1, "agreeing_periods": int, "total_periods": int}
        """
        try:
            periods = self._confirmation_periods
            signals = []
            confidences = []

            for period in periods:
                indicators = self._indicator_cache.get(symbol, {}).get(period.upper())
                if not indicators:
                    continue

                signal, conf = self._analyze_period_with_indicators(indicators)
                if signal:
                    signals.append(signal)
                    confidences.append(conf)

            if not signals:
                return {"direction": None, "resonance_score": 0, "agreeing_periods": 0, "total_periods": len(periods)}

            bull_count = sum(1 for s in signals if s == "long")
            bear_count = sum(1 for s in signals if s == "short")
            total = len(signals)

            if bull_count > bear_count and bull_count >= max(2, total * 0.6):
                direction = "long"
                agree_count = bull_count
            elif bear_count > bull_count and bear_count >= max(2, total * 0.6):
                direction = "short"
                agree_count = bear_count
            else:
                return {"direction": None, "resonance_score": 0, "agreeing_periods": 0, "total_periods": total}

            avg_conf = sum(c for s, c in zip(signals, confidences) if s == direction) / agree_count if agree_count > 0 else 0
            resonance_score = (agree_count / total) * 0.6 + avg_conf * 0.4

            return {
                "direction": direction,
                "resonance_score": min(1.0, resonance_score),
                "agreeing_periods": agree_count,
                "total_periods": total,
                "avg_confidence": avg_conf
            }
        except Exception as e:
            logger.debug(f"Multi-timeframe resonance error for {symbol}: {e}")
            return {"direction": None, "resonance_score": 0, "agreeing_periods": 0, "total_periods": 0}

    # ===================== 强化：背离检测 =====================

    def _detect_divergence(self, closes: np.ndarray, highs: np.ndarray, lows: np.ndarray,
                           rsi_values: np.ndarray = None) -> Dict[str, Any]:
        """检测RSI和MACD背离
        Returns: {"rsi": "bearish"/"bullish"/None, "macd": "bearish"/"bullish"/None}
        """
        result = {"rsi": None, "macd": None}
        try:
            if len(closes) < 30:
                return result

            mid = len(closes) // 2
            front_closes = closes[:mid]
            back_closes = closes[mid:]

            front_high = float(np.max(front_closes))
            back_high = float(np.max(back_closes))
            front_low = float(np.min(front_closes))
            back_low = float(np.min(back_closes))

            # RSI背离检测
            if rsi_values is not None and len(rsi_values) >= 30:
                front_rsi = rsi_values[:mid]
                back_rsi = rsi_values[mid:]
                front_rsi_high = float(np.max(front_rsi))
                back_rsi_high = float(np.max(back_rsi))
                front_rsi_low = float(np.min(front_rsi))
                back_rsi_low = float(np.min(back_rsi))

                # 顶背离：价格新高但RSI走低
                if back_high > front_high and back_rsi_high < front_rsi_high:
                    result["rsi"] = "bearish"
                # 底背离：价格新低但RSI走高
                elif back_low < front_low and back_rsi_low > front_rsi_low:
                    result["rsi"] = "bullish"

            # MACD背离检测
            if len(closes) >= 35:
                macd_line, _, _ = self._calculate_macd(closes)
                if macd_line != 0:
                    # 简化MACD背离：比较最近两段的MACD极值
                    # 注：完整检测需要MACD历史序列，此处基于现有MACD值做简化判断
                    pass  # MACD序列背离在主检测流程中使用

            # 无RSI数据时的简化价格背离
            if rsi_values is None:
                front_range = front_high - front_low
                back_range = back_high - back_low
                if back_high > front_high and back_range < front_range * 0.7:
                    result["rsi"] = "bearish"
                if back_low < front_low and back_range < front_range * 0.7:
                    result["rsi"] = "bullish"

        except Exception as e:
            logger.debug(f"Divergence detection error: {e}")
        return result

    def _analyze_market_structure(self, highs: np.ndarray, lows: np.ndarray,
                                  closes: np.ndarray, window: int = 5) -> str:
        """分析市场结构：基于HH/HL/LH/LL的摆动点分析
        
        Returns: strong_uptrend/uptrend/ranging/downtrend/strong_downtrend
        """
        try:
            if len(highs) < window * 2 + 1 or len(lows) < window * 2 + 1:
                return "ranging"

            # 寻找摆动高点（用closes近似）
            n = len(closes)
            swing_highs = []
            swing_lows = []

            for i in range(window, n - window):
                is_high = all(closes[i] >= closes[j] for j in range(i - window, i + window + 1) if j != i)
                is_low = all(closes[i] <= closes[j] for j in range(i - window, i + window + 1) if j != i)
                if is_high:
                    swing_highs.append(float(closes[i]))
                if is_low:
                    swing_lows.append(float(closes[i]))

            if len(swing_highs) < 3 or len(swing_lows) < 3:
                return "ranging"

            recent_highs = swing_highs[-3:]
            recent_lows = swing_lows[-3:]

            hh = sum(1 for i in range(1, len(recent_highs)) if recent_highs[i] > recent_highs[i-1])
            hl = sum(1 for i in range(1, len(recent_lows)) if recent_lows[i] > recent_lows[i-1])
            lh = sum(1 for i in range(1, len(recent_highs)) if recent_highs[i] < recent_highs[i-1])
            ll = sum(1 for i in range(1, len(recent_lows)) if recent_lows[i] < recent_lows[i-1])

            total = len(recent_highs) - 1

            if hh == total and hl == total:
                return "strong_uptrend"
            elif hh >= total * 0.7 and hl >= total * 0.7:
                return "uptrend"
            elif lh == total and ll == total:
                return "strong_downtrend"
            elif lh >= total * 0.7 and ll >= total * 0.7:
                return "downtrend"
            else:
                return "ranging"
        except Exception:
            return "ranging"

    # ===================== 强化：Chandelier Exit 追踪止损 =====================

    async def _calculate_chandelier_exit(self, symbol: str, direction: str, current_price: float) -> float:
        """Chandelier Exit：基于ATR的动态追踪止损
        
        - 多头：Highest High(N) - ATR * multiplier
        - 空头：Lowest Low(N) + ATR * multiplier
        
        关键参数：ATR周期22（月波动），乘数3.0（经典设置）
        盈利 > 2% 后启用，让利润奔跑同时保护浮盈
        """
        try:
            state = self._position_state.get(symbol)
            if not state or state.get("status") != "open":
                return 0.0

            profit = state.get("current_profit", 0)

            # 盈利 > 阈值才启用Chandelier Exit（避免过早触发）
            if profit < self._chandelier_profit_threshold:
                return 0.0

            atr = state.get("atr", 0)
            if atr <= 0:
                return 0.0

            # 获取指定周期K线计算Highest High / Lowest Low
            klines = await self.okx_client.get_kline_async(symbol, "1H", limit=self._chandelier_atr_period + 3)
            if len(klines) < self._chandelier_atr_period:
                return 0.0

            klines = sorted(klines, key=lambda k: int(k[0]))
            highs_n = np.array([float(k[2]) for k in klines[-self._chandelier_atr_period:]])
            lows_n = np.array([float(k[3]) for k in klines[-self._chandelier_atr_period:]])

            # 自适应乘数：盈利越多，乘数越小（保护更多利润）
            if profit > 0.10:
                multiplier = self._chandelier_multiplier_base * 0.67
            elif profit > 0.06:
                multiplier = self._chandelier_multiplier_base * 0.83
            elif profit > 0.04:
                multiplier = self._chandelier_multiplier_base * 0.93
            else:
                multiplier = self._chandelier_multiplier_base

            if direction == "long":
                highest_high = float(np.max(highs_n))
                chandelier_stop = highest_high - atr * multiplier
                return chandelier_stop
            else:
                lowest_low = float(np.min(lows_n))
                chandelier_stop = lowest_low + atr * multiplier
                return chandelier_stop

        except Exception as e:
            logger.debug(f"Chandelier exit calculation error: {e}")
            return 0.0

    # ===================== 强化：趋势强度分级过滤 =====================

    def _calculate_trend_strength_level(self, indicators: Dict[str, float]) -> str:
        """趋势强度分级：strong / moderate / weak / none
        基于ADX、DI差、均线斜率、MACD柱状图综合判断
        """
        try:
            adx = indicators.get("adx", 0)
            plus_di = indicators.get("+di", 0)
            minus_di = indicators.get("-di", 0)
            ma20 = indicators.get("ma20", 0)
            ma50 = indicators.get("ma50", 0)
            histogram = indicators.get("histogram", 0)
            recent_close = indicators.get("recent_close", 0)

            score = 0

            if adx > 35:
                score += 2
            elif adx > 25:
                score += 1

            di_diff = abs(plus_di - minus_di)
            if di_diff > 20:
                score += 2
            elif di_diff > 10:
                score += 1

            if ma50 > 0:
                ma_slope = (ma20 - ma50) / ma50
                if abs(ma_slope) > 0.05:
                    score += 2
                elif abs(ma_slope) > 0.02:
                    score += 1

            if recent_close > 0:
                hist_ratio = abs(histogram) / recent_close
                if hist_ratio > 0.002:
                    score += 1

            if score >= 5:
                return "strong"
            elif score >= 3:
                return "moderate"
            elif score >= 1:
                return "weak"
            else:
                return "none"
        except Exception:
            return "none"

    # ===================== 强化：自适应参数学习 =====================

    def _learn_from_trade_result(self, symbol: str, profit: float, hold_minutes: float):
        """从交易结果中学习，自适应调整参数
        - 盈利交易：加强类似信号的权重
        - 亏损交易：提高过滤阈值
        """
        try:
            if not hasattr(self, '_param_learning'):
                self._param_learning = {
                    "total_trades": 0,
                    "winning_params": {"adx_threshold_bonus": 0, "rsi_mild_bonus": 0},
                    "losing_params": {"adx_threshold_penalty": 0, "quality_min_increase": 0},
                }

            self._param_learning["total_trades"] += 1

            if profit > 0:
                self._param_learning["winning_params"]["adx_threshold_bonus"] = min(
                    0.1, self._param_learning["winning_params"]["adx_threshold_bonus"] + 0.002
                )
            else:
                self._param_learning["losing_params"]["quality_min_increase"] = min(
                    0.15, self._param_learning["losing_params"]["quality_min_increase"] + 0.005
                )

            if self._param_learning["total_trades"] % 20 == 0:
                self._param_learning["winning_params"]["adx_threshold_bonus"] *= 0.9
                self._param_learning["losing_params"]["quality_min_increase"] *= 0.9

        except Exception as e:
            logger.debug(f"Param learning error: {e}")

    def _get_adaptive_params(self) -> Dict[str, float]:
        """获取自适应调整后的参数"""
        default_min_quality = self._min_signal_quality

        if not hasattr(self, '_param_learning'):
            return {"min_signal_quality": default_min_quality}

        quality_increase = self._param_learning["losing_params"].get("quality_min_increase", 0)

        return {
            "min_signal_quality": min(0.75, default_min_quality + quality_increase),
        }

    # ===================== 强化：成交量趋势确认 =====================

    def _check_volume_trend_confirmation(self, symbol: str, direction: str) -> float:
        """成交量趋势确认：价格上涨+放量/价格下跌+放量 = 确认
        返回确认分数 0-1，越高越确认
        """
        try:
            indicators = self._indicator_cache.get(symbol, {})
            if not indicators:
                return 0.5

            scores = []
            for period in self._confirmation_periods:
                ind = indicators.get(period.upper())
                if not ind:
                    continue

                recent_volume = ind.get("recent_volume", 0)
                volume_ma20 = ind.get("volume_ma20", 0)
                recent_close = ind.get("recent_close", 0)
                ma20 = ind.get("ma20", 0)

                if volume_ma20 <= 0 or recent_close <= 0 or ma20 <= 0:
                    continue

                volume_ratio = recent_volume / volume_ma20
                price_above_ma = recent_close > ma20

                if direction == "long" and price_above_ma and volume_ratio > 1.2:
                    score = min(1.0, (volume_ratio - 1.0) * 2)
                elif direction == "short" and not price_above_ma and volume_ratio > 1.2:
                    score = min(1.0, (volume_ratio - 1.0) * 2)
                elif volume_ratio < 0.8:
                    score = 0.2
                else:
                    score = 0.5

                scores.append(score)

            if scores:
                return float(np.mean(scores))
            return 0.5
        except Exception as e:
            logger.debug(f"Volume trend confirmation error: {e}")
            return 0.5

    # ===================== 强化：布林带突破确认 =====================

    def _check_bollinger_breakout(self, indicators: Dict[str, float], direction: str) -> float:
        """布林带突破确认：价格突破上轨（做多）或下轨（做空）+ 带宽扩张
        返回确认分数 0-1
        """
        try:
            bb_upper = indicators.get("bb_upper", 0)
            bb_lower = indicators.get("bb_lower", 0)
            bb_middle = indicators.get("bb_middle", 0)
            recent_close = indicators.get("recent_close", 0)

            if bb_upper <= 0 or bb_lower <= 0 or bb_middle <= 0 or recent_close <= 0:
                return 0.5

            bb_width = (bb_upper - bb_lower) / bb_middle if bb_middle > 0 else 0

            if direction == "long":
                distance_to_upper = (bb_upper - recent_close) / recent_close
                if recent_close >= bb_upper:
                    score = 0.9
                elif distance_to_upper < 0.01:
                    score = 0.7
                elif recent_close > bb_middle:
                    score = 0.5
                else:
                    score = 0.2
            else:
                distance_to_lower = (recent_close - bb_lower) / recent_close
                if recent_close <= bb_lower:
                    score = 0.9
                elif distance_to_lower < 0.01:
                    score = 0.7
                elif recent_close < bb_middle:
                    score = 0.5
                else:
                    score = 0.2

            if bb_width > 0.1:
                score = min(1.0, score + 0.1)

            return score
        except Exception as e:
            logger.debug(f"Bollinger breakout error: {e}")
            return 0.5

    # ===================== 强化：综合信号质量评分 =====================

    def _calculate_composite_signal_quality(self, symbol: str, direction: str,
                                            period_scores: List[Dict[str, Any]]) -> float:
        """综合信号质量评分：融合多维度确认
        1. 多周期共振 (25%)
        2. 趋势强度 (20%)
        3. 成交量确认 (20%)
        4. 布林带突破 (15%)
        5. 市场状态适配 (10%)
        6. 资金费率 (10%)
        """
        try:
            if not period_scores:
                return self._min_signal_quality

            sub_scores = {}

            resonance = 0.5
            bull_periods = sum(1 for ps in period_scores if ps["signal"] == "long")
            bear_periods = sum(1 for ps in period_scores if ps["signal"] == "short")
            total = len(period_scores)
            if direction == "long" and total > 0:
                resonance = bull_periods / total
            elif direction == "short" and total > 0:
                resonance = bear_periods / total
            sub_scores["resonance"] = resonance

            avg_adx = np.mean([ps["indicators"].get("adx", 0) for ps in period_scores if ps["indicators"]])
            if avg_adx > 35:
                sub_scores["trend_strength"] = 0.9
            elif avg_adx > 25:
                sub_scores["trend_strength"] = 0.7
            elif avg_adx > 15:
                sub_scores["trend_strength"] = 0.5
            else:
                sub_scores["trend_strength"] = 0.3

            volume_score = self._check_volume_trend_confirmation(symbol, direction)
            sub_scores["volume"] = volume_score

            if period_scores:
                latest = period_scores[-1]["indicators"]
                bb_score = self._check_bollinger_breakout(latest, direction)
                sub_scores["bollinger"] = bb_score
            else:
                sub_scores["bollinger"] = 0.5

            market_state = self._market_state.get(symbol, {})
            state = market_state.get("state", "unknown")
            if state == "trending":
                sub_scores["market_state"] = 0.9
            elif state == "ranging":
                sub_scores["market_state"] = 0.3
            else:
                sub_scores["market_state"] = 0.6

            try:
                quality = self._funding_enhancer.get_quality_sync(symbol, direction)
                if quality is None:
                    sub_scores["funding"] = 0.7
                else:
                    # 质量分 [-1,1] 映射到子分 0.5~0.9（中性 0.7）
                    sub_scores["funding"] = 0.7 + 0.2 * quality
            except Exception:
                sub_scores["funding"] = 0.7

            weights = {
                "resonance": 0.25,
                "trend_strength": 0.20,
                "volume": 0.20,
                "bollinger": 0.15,
                "market_state": 0.10,
                "funding": 0.10,
            }

            composite = sum(sub_scores[k] * weights[k] for k in weights if k in sub_scores)

            return min(0.95, max(0.1, composite))
        except Exception as e:
            logger.debug(f"Composite signal quality error: {e}")
            return self._min_signal_quality

    # ===================== 强化：趋势追踪增强退出 =====================

    def _calculate_enhanced_trailing_stop(self, symbol: str, current_price: float) -> float:
        """增强追踪止损：基于ATR + 波动率 + 盈利保护
        1. 盈利越多，止盈位越远（让利润奔跑）
        2. 波动率越高，止损越宽
        3. 趋势越强，止损越宽
        """
        try:
            state = self._position_state.get(symbol)
            if not state:
                return 0.0

            direction = state["direction"]
            entry_price = state["entry_price"]
            atr = state.get("atr", 0.01)
            profit = state.get("current_profit", 0)

            indicators = {}
            for period in self._confirmation_periods:
                ind = self._indicator_cache.get(symbol, {}).get(period.upper())
                if ind:
                    indicators = ind
                    break

            adx = indicators.get("adx", 20)

            base_atr_multiplier = self._atr_multiplier

            if profit > 0.05:
                profit_protection_factor = 1.0 + min(0.5, profit * 4)
            elif profit > 0.02:
                profit_protection_factor = 1.0 + (profit - 0.02) * 5
            else:
                profit_protection_factor = 1.0

            if adx > 35:
                trend_factor = 1.3
            elif adx > 25:
                trend_factor = 1.1
            else:
                trend_factor = 1.0

            effective_multiplier = base_atr_multiplier * profit_protection_factor * trend_factor

            if direction == "long":
                trailing_stop = current_price - atr * effective_multiplier
                if profit > 0.02:
                    min_protection = entry_price * (1 + profit * 0.5)
                    trailing_stop = max(trailing_stop, min_protection)
            else:
                trailing_stop = current_price + atr * effective_multiplier
                if profit > 0.02:
                    min_protection = entry_price * (1 - profit * 0.5)
                    trailing_stop = min(trailing_stop, min_protection)

            return trailing_stop
        except Exception as e:
            logger.debug(f"Enhanced trailing stop error: {e}")
            return 0.0

    # ===================== 增强趋势确认 =====================

    async def _check_multi_timeframe_direction(self, symbol: str, direction: str) -> bool:
        """多时间框架方向确认：至少 2/3 周期 (1h, 4h, 1d) 方向一致

        Returns:
            bool: 是否通过多时间框架确认
        """
        try:
            mtf_periods = ["1H", "4H", "1D"]
            agree_count = 0
            total_checked = 0

            for period in mtf_periods:
                try:
                    klines = await self.okx_client.get_kline_async(symbol, period, limit=120)
                    if len(klines) < 50:
                        continue
                    indicators = self._calculate_all_indicators(klines, symbol)
                    if not indicators:
                        continue

                    ma20 = indicators.get("ma20", 0)
                    ma50 = indicators.get("ma50", 0)
                    adx = indicators.get("adx", 0)
                    plus_di = indicators.get("+di", 0)
                    minus_di = indicators.get("-di", 0)
                    recent_close = indicators.get("recent_close", 0)

                    # 判断该周期方向
                    if direction == "long":
                        # 多头确认：价格>MA20, MA20>MA50, +DI > -DI
                        period_bull = (recent_close > ma20 and ma20 > ma50) or (plus_di > minus_di and adx > 20)
                        if period_bull:
                            agree_count += 1
                    else:
                        # 空头确认：价格<MA20, MA20<MA50, -DI > +DI
                        period_bear = (recent_close < ma20 and ma20 < ma50) or (minus_di > plus_di and adx > 20)
                        if period_bear:
                            agree_count += 1
                    total_checked += 1
                except Exception:
                    continue

            # 至少检查了2个周期，且至少2个一致
            passed = total_checked >= 2 and agree_count >= 2
            if not passed:
                logger.debug(
                    f"MTF check {symbol}: {direction} agree={agree_count}/{total_checked} "
                    f"(need >= 2/3), passed={passed}"
                )
            return passed
        except Exception as e:
            logger.debug(f"Multi-timeframe direction check error for {symbol}: {e}")
            return True  # 出错时不阻塞，默认放行

    async def _check_volume_confirmation(self, symbol: str, direction: str) -> bool:
        """成交量确认：当前volume > 20周期均量

        Returns:
            bool: 是否通过成交量确认
        """
        try:
            # 获取1H K线数据
            klines = await self.okx_client.get_kline_async(symbol, "1H", limit=25)
            if len(klines) < 20:
                return True  # 数据不足，默认放行

            volumes = [float(k[5]) for k in klines]

            recent_volume = volumes[-1]
            avg_volume_20 = sum(volumes[-20:]) / 20

            if avg_volume_20 <= 0:
                return True  # 无法计算，默认放行

            passed = recent_volume > avg_volume_20
            if not passed:
                logger.debug(
                    f"Volume check {symbol}: recent_vol={recent_volume:.2f} <= "
                    f"avg_20={avg_volume_20:.2f}"
                )
            return passed
        except Exception as e:
            logger.debug(f"Volume confirmation error for {symbol}: {e}")
            return True  # 出错时不阻塞

    async def _check_adx_confirmation(self, symbol: str) -> bool:
        """ADX 确认：多周期取最大 ADX > 20（任一周期确认趋势强度即通过）。

        原实现只检查第一个有缓存指标的周期就返回，若该周期（如 4h）恰好弱趋势、
        而更短周期（1h/15m）已走强，会误杀信号。改为取所有周期最大 ADX 判定。
        """
        try:
            # 优先使用缓存：多周期取最大 ADX，避免首个周期弱趋势时误判
            max_adx = 0.0
            has_cache = False
            for period in self._confirmation_periods:
                indicators = self._indicator_cache.get(symbol, {}).get(period.upper())
                if indicators:
                    has_cache = True
                    adx = indicators.get("adx", 0)
                    if adx > max_adx:
                        max_adx = adx

            if has_cache:
                passed = max_adx > 20
                if not passed:
                    logger.debug(f"ADX check {symbol}: max ADX={max_adx:.1f} <= 20")
                return passed

            # 无缓存时实时计算
            klines = await self.okx_client.get_kline_async(symbol, "1H", limit=120)
            if len(klines) >= 50:
                indicators = self._calculate_all_indicators(klines, symbol)
                adx = indicators.get("adx", 0)
                passed = adx > 20
                if not passed:
                    logger.debug(f"ADX check {symbol}: ADX={adx:.1f} <= 20")
                return passed

            return True  # 数据不足，默认放行
        except Exception as e:
            logger.debug(f"ADX confirmation error for {symbol}: {e}")
            return True  # 出错时不阻塞

    async def _calculate_trend_confidence(self, symbol: str, direction: str, base_confidence: float,
                                     mtf_passed: bool = True, vol_passed: bool = True,
                                     adx_passed: bool = True) -> float:
        """综合趋势置信度计算

        组合以下维度：
        1. 多时间框架一致性 (0-0.4)
        2. 成交量确认 (0-0.2)
        3. ADX 强度 (0-0.2)
        4. 价格结构/HH-HL (0-0.2)

        Returns:
            float: 0-1 的置信度分数
        """
        try:
            score = 0.0

            # 1. 多时间框架一致性 (0-0.4)
            if mtf_passed:
                # 进一步细化：获取实际一致周期数
                mtf_detail = 0.2  # 基础分
                try:
                    mtf_periods = ["1H", "4H", "1D"]
                    agree_count = 0
                    total_checked = 0
                    for period in mtf_periods:
                        try:
                            klines = await self.okx_client.get_kline_async(symbol, period, limit=100)
                            if len(klines) >= 50:
                                indicators = self._calculate_all_indicators(klines, symbol)
                                if indicators:
                                    ma20 = indicators.get("ma20", 0)
                                    ma50 = indicators.get("ma50", 0)
                                    adx = indicators.get("adx", 0)
                                    plus_di = indicators.get("+di", 0)
                                    minus_di = indicators.get("-di", 0)
                                    recent_close = indicators.get("recent_close", 0)
                                    if direction == "long":
                                        if (recent_close > ma20 and ma20 > ma50) or (plus_di > minus_di and adx > 20):
                                            agree_count += 1
                                    else:
                                        if (recent_close < ma20 and ma20 < ma50) or (minus_di > plus_di and adx > 20):
                                            agree_count += 1
                                    total_checked += 1
                        except Exception:
                            continue
                    if total_checked >= 2:
                        agreement_ratio = agree_count / total_checked
                        mtf_detail = 0.2 + agreement_ratio * 0.2  # 0.2-0.4
                except Exception:
                    mtf_detail = 0.2
                score += mtf_detail
            else:
                score += 0.05  # 不通过也有一点基础分，不直接归零

            # 2. 成交量确认 (0-0.2)
            if vol_passed:
                try:
                    klines = await self.okx_client.get_kline_async(symbol, "1H", limit=25)
                    if len(klines) >= 20:
                        volumes = [float(k[5]) for k in klines]
                        recent_vol = volumes[-1]
                        avg_vol_20 = sum(volumes[-20:]) / 20
                        if avg_vol_20 > 0:
                            vol_ratio = recent_vol / avg_vol_20
                            vol_score = min(0.2, (vol_ratio - 1.0) * 0.2)  # 1x=0, 2x=0.2
                            score += max(0.0, vol_score)
                        else:
                            score += 0.1
                    else:
                        score += 0.1
                except Exception:
                    score += 0.1
            else:
                score += 0.02

            # 3. ADX 强度 (0-0.2)
            if adx_passed:
                try:
                    adx = 0
                    for period in self._confirmation_periods:
                        indicators = self._indicator_cache.get(symbol, {}).get(period.upper())
                        if indicators:
                            adx = indicators.get("adx", 0)
                            break
                    if adx <= 0:
                        klines = await self.okx_client.get_kline_async(symbol, "1H", limit=100)
                        if len(klines) >= 50:
                            indicators = self._calculate_all_indicators(klines, symbol)
                            adx = indicators.get("adx", 0)
                    if adx > 50:
                        adx_score = 0.2
                    elif adx > 35:
                        adx_score = 0.15
                    elif adx > 25:
                        adx_score = 0.10
                    elif adx > 20:
                        adx_score = 0.05
                    else:
                        adx_score = 0.0
                    score += adx_score
                except Exception:
                    score += 0.05
            else:
                score += 0.0

            # 4. 价格结构 HH/HL (0-0.2)
            try:
                klines = await self.okx_client.get_kline_async(symbol, "1H", limit=30)
                if len(klines) >= 20:
                    klines = sorted(klines, key=lambda k: int(k[0]))
                    closes = np.array([float(k[4]) for k in klines])
                    highs = np.array([float(k[2]) for k in klines])
                    lows = np.array([float(k[3]) for k in klines])

                    structure = self._analyze_market_structure(highs, lows, closes)
                    if direction == "long":
                        if structure == "strong_uptrend":
                            score += 0.2
                        elif structure == "uptrend":
                            score += 0.15
                        elif structure == "ranging":
                            score += 0.05
                        else:
                            score += 0.0
                    else:
                        if structure == "strong_downtrend":
                            score += 0.2
                        elif structure == "downtrend":
                            score += 0.15
                        elif structure == "ranging":
                            score += 0.05
                        else:
                            score += 0.0
                else:
                    score += 0.05
            except Exception:
                score += 0.05

            # 融合检测器置信度（含多周期一致 + ADX 强度 + 突破/回调）与多因子软评分，
            # 避免单一维度主导（修复 Bug：此前 base_confidence 被完全丢弃）
            detector_w = max(0.0, min(1.0, self._detector_confidence_weight))
            blended = detector_w * base_confidence + (1.0 - detector_w) * score
            return min(1.0, max(0.0, blended))
        except Exception as e:
            logger.debug(f"Trend confidence calculation error for {symbol}: {e}")
            return max(0.25, base_confidence)  # 出错时保守返回
