"""TrendStrategy mixin — 趋势检测/子策略评估/多周期分析与信号质量。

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


class TrendSignalMixin:
    """趋势检测/子策略评估/多周期分析与信号质量。"""

    async def _check_trend_signals(self):
        # P0: 并发持仓数限制 - 防止过度分散资金
        open_count = sum(1 for s, ps in self._position_state.items() if ps.get("status") == "open")
        if open_count >= self._max_concurrent_positions:
            if open_count > self._max_concurrent_positions:
                logger.warning(
                    f"Trend _check_trend_signals: open_count={open_count} exceeds "
                    f"max={self._max_concurrent_positions}, skipping signal generation"
                )
            return

        async def _check_one(symbol):
            now = datetime.now()
            last_signal = self._last_signal_time.get(symbol)

            if last_signal and (now - last_signal).total_seconds() / 3600 < 1:
                return

            pos_state = self._position_state.get(symbol)
            if pos_state and pos_state.get("status") == "open":
                return

            lockout = self._volatility_lockout_until.get(symbol)
            if lockout and datetime.now() < lockout:
                return

            trend_direction, confidence = await self._detect_trend(symbol)
            self._signal_starvation_stats["scanned"] += 1
            if trend_direction:
                self._signal_starvation_stats["detected"] += 1
                try:
                    sub = await self._evaluate_trend_sub_strategies(symbol)
                    if sub.get("available"):
                        macd_axis = sub.get("macd_axis")
                        if trend_direction == "long" and macd_axis == "bear":
                            confidence = max(0.0, confidence - 0.05)
                        elif trend_direction == "short" and macd_axis == "bull":
                            confidence = max(0.0, confidence - 0.05)
                        elif (trend_direction == "long" and macd_axis == "bull") or \
                                (trend_direction == "short" and macd_axis == "bear"):
                            confidence = min(0.95, confidence + 0.03)
                        ma_sig = sub.get("ma", {}).get("signal")
                        don_sig = sub.get("donchian", {}).get("signal")
                        agreement = sum(1 for s in (ma_sig, don_sig) if s == trend_direction)
                        if agreement >= 1:
                            confidence = min(0.95, confidence + 0.05 * agreement)
                        if sub.get("ma", {}).get("range_market") and ma_sig != trend_direction:
                            confidence = max(0.0, confidence - 0.05)
                        mom = sub.get("momentum", {}).get("composite", 0.0)
                        if (trend_direction == "long" and mom > 0) or (trend_direction == "short" and mom < 0):
                            confidence = min(0.95, confidence + 0.03)
                        elif (trend_direction == "long" and mom < 0) or (trend_direction == "short" and mom > 0):
                            confidence = max(0.0, confidence - 0.05)
                except Exception as e:
                    logger.debug(f"Trend {symbol}: sub-strategy confirmation error: {e}")

                self._signal_starvation_stats["macd_pass"] += 1

                try:
                    mtf_passed = await self._check_multi_timeframe_direction(symbol, trend_direction)
                    vol_passed = await self._check_volume_confirmation(symbol, trend_direction)
                    adx_passed = await self._check_adx_confirmation(symbol)

                    if mtf_passed:
                        self._signal_starvation_stats["mtf_pass"] += 1
                    if vol_passed:
                        self._signal_starvation_stats["vol_pass"] += 1
                    if adx_passed:
                        self._signal_starvation_stats["adx_pass"] += 1

                    confirmation_count = sum(1 for p in (mtf_passed, vol_passed, adx_passed) if p)
                    if confirmation_count < self._min_confirmation_count:
                        self._increment_metric("trend_gate_rejected_total", 1.0,
                                               {"gate": "min_confirmation", "symbol": symbol})
                        return

                    trend_confidence = await self._calculate_trend_confidence(
                        symbol, trend_direction, confidence,
                        mtf_passed=mtf_passed,
                        vol_passed=vol_passed,
                        adx_passed=adx_passed
                    )
                    if trend_confidence < self._confidence_threshold:
                        self._increment_metric("trend_gate_rejected_total", 1.0,
                                               {"gate": "confidence", "symbol": symbol})
                        return

                    confidence = trend_confidence
                except Exception as e:
                    logger.debug(f"Trend {symbol}: enhanced confirmation check error: {e}, using original confidence={confidence:.2f}")

                self._signal_starvation_stats["generated"] += 1
                await self._generate_trend_signal(symbol, trend_direction, confidence)

        await asyncio.gather(*[_check_one(sym) for sym in self._all_symbols])

        # 信号饥饿诊断：周期性汇总开单漏斗各层通过情况
        self._log_starvation_summary()

    def _log_starvation_summary(self):
        """周期性输出开单漏斗诊断摘要，定位"长时间不开单"的瓶颈层。

        每 `starvation_log_interval` 秒（默认 1800s=30min）打印一次各层通过计数，
        并复位计数，帮助运维快速判断信号卡在哪一层（检测/MTF/量/ADX/生成）。
        """
        now = datetime.now()
        if self._starvation_log_interval <= 0:
            return
        if (now - self._starvation_last_log).total_seconds() < self._starvation_log_interval:
            return
        s = self._signal_starvation_stats
        logger.info(
            f"Trend 开单漏斗诊断(近{self._starvation_log_interval // 60}分钟): "
            f"扫描={s['scanned']} 检测方向={s['detected']} MACD通过={s['macd_pass']} "
            f"MTF通过={s['mtf_pass']} 量通过={s['vol_pass']} ADX通过={s['adx_pass']} "
            f"进入下单={s['generated']}"
        )
        self._starvation_last_log = now
        for k in s:
            s[k] = 0

    async def _evaluate_trend_sub_strategies(self, symbol: str) -> Dict[str, Any]:
        """企业级趋势子策略综合评估（均线/唐奇安/MACD零轴/动量）。

        四类子策略均为辅助确认层，叠加在原有 `_detect_trend` 方向之上：
          - 均线趋势：MA5/MA20/MA60 金叉死叉 + 多均线排列 + ATR 震荡过滤
          - 唐奇安通道：N 周期高低点突破 + ATR 动态止盈止损
          - MACD 零轴：零轴上方只做多、零轴下方只做空（仅否决，不产生信号）
          - 动量：2h/4h 滚动涨跌幅 + 多品种相对强弱

        返回供 `_check_trend_signals` 使用的字典：
          {"available": bool, "ma": {...}, "donchian": {...},
           "macd_axis": 'bull'|'bear'|'neutral', "momentum": {"composite": float, ...}}
        """
        result: Dict[str, Any] = {
            "available": False,
            "ma": {},
            "donchian": {},
            "macd_axis": "neutral",
            "momentum": {"composite": 0.0},
        }
        try:
            klines = await self.okx_client.get_kline_async(symbol, self._sub_trend_bar, limit=120)
            if not klines or len(klines) < 30:
                return result

            # OKX 返回倒序（最新在前），按时间戳正序排序后再转数组
            klines = sorted(klines, key=lambda k: int(k[0]))
            closes = np.array([float(k[4]) for k in klines])
            highs = np.array([float(k[2]) for k in klines])
            lows = np.array([float(k[3]) for k in klines])

            # 1. 均线趋势（含 ATR 震荡过滤）
            result["ma"] = evaluate_ma_trend(
                closes, highs, lows,
                {"atr_pct_threshold": self._sub_ma_atr_threshold},
            )

            # 2. 唐奇安通道突破
            result["donchian"] = evaluate_donchian(
                highs, lows, closes,
                {
                    "donchian_period": self._sub_donchian_period,
                    "atr_sl_multiplier": self._sub_donchian_atr_sl,
                    "atr_tp_multiplier": self._sub_donchian_atr_tp,
                },
            )

            # 3. MACD 零轴（优先复用指标缓存，避免重复计算）
            ind = self._indicator_cache.get(symbol, {}).get(self._sub_trend_bar.upper())
            if ind:
                macd_val = float(ind.get("macd", 0.0))
                signal_val = float(ind.get("signal_line", 0.0))
            else:
                macd_val, signal_val, _ = self._calculate_macd(closes)
            result["macd_axis"] = macd_zero_axis(macd_val, signal_val)

            # 4. 动量（2h/4h 滚动涨跌幅 + 多品种相对强弱）
            result["momentum"] = await self._compute_momentum(symbol)

            result["available"] = True
        except Exception as e:
            logger.debug(f"Trend {symbol}: _evaluate_trend_sub_strategies error: {e}")
        return result

    async def _compute_momentum(self, symbol: str) -> Dict[str, Any]:
        """计算 2h/4h 动量 + 多品种相对强弱复合值。

        独立拉取 2H / 4H K线计算滚动涨跌幅（保持 2h/4h 语义，不依赖
        主评估周期），再叠加当前品种相对全场中位数的强弱（强者恒强），
        得到带符号的 composite。
        """
        ret_2h = 0.0
        ret_4h = 0.0
        for bar, limit in (("2H", 3), ("4H", 3)):
            try:
                k = await self.okx_client.get_kline_async(symbol, bar, limit=limit)
                if k and len(k) >= 2:
                    k = sorted(k, key=lambda x: int(x[0]))
                    c = np.array([float(x[4]) for x in k])
                    if bar == "2H":
                        ret_2h = rolling_return(c, 1)
                    else:
                        ret_4h = rolling_return(c, 1)
            except Exception:
                continue

        rank = await self._get_momentum_rank()
        rank_ret = rank.get(symbol, ret_4h)

        composite = 0.4 * ret_2h + 0.6 * ret_4h
        if rank:
            median = float(np.median(list(rank.values())))
            composite += 0.5 * (rank_ret - median)

        return {
            "composite": composite,
            "ret_2h": ret_2h,
            "ret_4h": ret_4h,
            "rank_ret": rank_ret,
        }

    async def _get_momentum_rank(self) -> Dict[str, float]:
        """多品种 4h 相对强弱排名（缓存 _momentum_rank_ttl 秒，减少 API 调用）。"""
        import time
        now = time.time()
        if self._momentum_rank_cache and (now - self._momentum_rank_ts) < self._momentum_rank_ttl:
            return self._momentum_rank_cache

        ranks: Dict[str, float] = {}
        for sym in self._all_symbols:
            try:
                k4 = await self.okx_client.get_kline_async(sym, "4H", limit=2)
                if k4 and len(k4) >= 2:
                    k4 = sorted(k4, key=lambda k: int(k[0]))
                    c = np.array([float(k[4]) for k in k4])
                    ranks[sym] = rolling_return(c, 1)
            except Exception:
                continue

        self._momentum_rank_cache = ranks
        self._momentum_rank_ts = now
        return ranks

    async def _detect_trend(self, symbol: str) -> tuple:
        if not self._validate_symbol(symbol):
            return None, 0
        try:
            signals = []
            trend_confidence = []
            period_scores = []

            for period in self._confirmation_periods:
                indicators = self._indicator_cache.get(symbol, {}).get(period.upper())
                if not indicators:
                    try:
                        klines = await self.okx_client.get_kline_async(symbol, period, limit=120)
                        if len(klines) < 50:
                            continue
                        indicators = self._calculate_all_indicators(klines, symbol)
                    except Exception as e:
                        logger.debug(f"Trend _detect_trend kline failed for {symbol} {period}: {e}")
                        continue

                # 提取原始K线数据用于背离检测和市场结构分析
                try:
                    klines_raw = await self.okx_client.get_kline_async(symbol, period, limit=100)
                except Exception:
                    klines_raw = []
                closes_arr = None
                highs_arr = None
                lows_arr = None
                if len(klines_raw) >= 30:
                    klines_raw = sorted(klines_raw, key=lambda k: int(k[0]))
                    closes_arr = np.array([float(k[4]) for k in klines_raw[-80:]])
                    highs_arr = np.array([float(k[2]) for k in klines_raw[-80:]])
                    lows_arr = np.array([float(k[3]) for k in klines_raw[-80:]])

                signal, confidence = self._analyze_period_with_indicators(
                    indicators, closes_arr, highs_arr, lows_arr
                )
                signals.append(signal)
                trend_confidence.append(confidence)
                period_scores.append({
                    "period": period,
                    "signal": signal,
                    "confidence": confidence,
                    "indicators": indicators,
                    "closes": closes_arr,
                    "highs": highs_arr,
                    "lows": lows_arr,
                })

            if not signals:
                return None, 0

            bull_periods = sum(1 for s in signals if s == "long")
            bear_periods = sum(1 for s in signals if s == "short")
            total_periods = len(signals)

            if self._multi_timeframe_confirmation:
                # P32: 降低多时间框架确认比例从60%到50%，允许更多信号通过
                bull_ratio = bull_periods / total_periods
                bear_ratio = bear_periods / total_periods

                if bull_ratio >= 0.5:
                    direction = "long"
                    base_confidence = sum(c for s, c in zip(signals, trend_confidence) if s == "long") / bull_periods if bull_periods > 0 else 0
                elif bear_ratio >= 0.5:
                    direction = "short"
                    base_confidence = sum(c for s, c in zip(signals, trend_confidence) if s == "short") / bear_periods if bear_periods > 0 else 0
                else:
                    return None, 0
            else:
                if bull_periods > bear_periods and bull_periods >= 1:
                    direction = "long"
                    base_confidence = sum(trend_confidence) / total_periods
                elif bear_periods > bull_periods and bear_periods >= 1:
                    direction = "short"
                    base_confidence = sum(trend_confidence) / total_periods
                else:
                    return None, 0

            if self._trend_strength_filter:
                adx_values = [ps["indicators"].get("adx", 0) for ps in period_scores if ps["signal"] == direction]
                if adx_values:
                    avg_adx = np.mean(adx_values)
                    dynamic_adx_threshold = self._get_dynamic_adx_threshold(symbol)
                    # 趋势识别精度强化：ADX 强度门槛从 0.5 倍提升至 0.8 倍，
                    # 将 normal 波动下的有效 ADX 下限从 12.5（噪声级）恢复到 20（真趋势级），
                    # 过滤震荡市弱趋势的磨损性入场，满足硬约束「ADX阈值≥20」。
                    if avg_adx < dynamic_adx_threshold * 0.8:
                        logger.debug(f"Trend strength too low for {symbol}: ADX={avg_adx:.1f} < {dynamic_adx_threshold*0.8:.1f}")
                        return None, 0
                    trend_strength_bonus = min(0.1, (avg_adx - dynamic_adx_threshold * 0.8) / 100)
                    base_confidence += trend_strength_bonus

            if self._breakout_confirmation:
                breakout_confirmed = self._check_breakout_confirmation(symbol, direction, period_scores)
                if breakout_confirmed:
                    base_confidence += 0.05

            if self._pullback_entry:
                pullback_score = self._check_pullback_entry(symbol, direction, period_scores)
                if pullback_score > 0:
                    base_confidence += pullback_score * 0.05

            # 共享趋势判断投票：与 MarketRegimeEngine 复用同一套 ADX+结构+EMA排列+DI 投票，
            # 对多周期方向做加权校准（正向强化、负向衰减，不硬否决）
            if self._shared_trend_vote_enabled:
                vote_alignment = self._compute_shared_trend_vote_alignment(period_scores, direction)
                if vote_alignment is not None:
                    base_confidence += vote_alignment * self._shared_trend_vote_weight

            final_confidence = min(0.95, max(0.4, base_confidence))

            self._record_metric(
                "trend_detect_direction",
                1.0 if direction == "long" else -1.0,
                {"symbol": symbol},
            )
            self._record_metric(
                "trend_detect_confidence",
                final_confidence,
                {"symbol": symbol, "direction": direction},
            )

            return direction, final_confidence
        except Exception as e:
            self._handle_exception(
                e,
                context={"symbol": symbol},
                module="TrendStrategy",
                function="_detect_trend",
                severity="medium",
                category="business",
            )
            return None, 0

    def _compute_shared_trend_vote_alignment(self, period_scores: List[Dict[str, Any]], direction: str) -> Optional[float]:
        """共享趋势投票与主方向的对齐度（-1..1）

        对每个周期用 compute_trend_vote 计算 ADX+结构+EMA排列+DI 的方向投票强度，
        以主方向为符号基准加权平均，返回与主方向的对齐程度：
        正=投票一致（强化），负=投票背离（衰减）。低 ADX 时强度趋近 0，影响最小。
        """
        sign = 1.0 if direction == "long" else -1.0
        weighted = 0.0
        count = 0
        for ps in period_scores:
            closes = ps.get("closes")
            highs = ps.get("highs")
            lows = ps.get("lows")
            if closes is None or highs is None or lows is None or len(closes) < 20:
                continue
            try:
                vote = compute_trend_vote(
                    closes, highs, lows,
                    adx_period=self._adx_period,
                    adx_floor=self._shared_vote_adx_floor,
                    adx_saturation=self._shared_vote_adx_saturation,
                )
            except Exception as e:
                logger.debug(f"Shared trend vote failed: {e}")
                continue
            aligned = vote["direction"] * vote["adx_strength"] * sign
            weighted += aligned
            count += 1
        if count == 0:
            return None
        return max(-1.0, min(1.0, weighted / count))

    def _check_breakout_confirmation(self, symbol: str, direction: str, period_scores: List[Dict[str, Any]]) -> bool:
        if not period_scores:
            return False

        latest = period_scores[-1]["indicators"]
        recent_close = latest.get("recent_close", 0)
        recent_high = latest.get("recent_high", 0)
        recent_low = latest.get("recent_low", 0)
        recent_volume = latest.get("recent_volume", 0)
        volume_ma20 = latest.get("volume_ma20", 0)

        if volume_ma20 <= 0:
            return False

        volume_ratio = recent_volume / volume_ma20

        if direction == "long":
            price_near_high = recent_close >= recent_high * 0.98
            volume_surge = volume_ratio >= self._breakout_volume_factor
            return price_near_high and volume_surge
        else:
            price_near_low = recent_close <= recent_low * 1.02
            volume_surge = volume_ratio >= self._breakout_volume_factor
            return price_near_low and volume_surge

    def _check_pullback_entry(self, symbol: str, direction: str, period_scores: List[Dict[str, Any]]) -> float:
        if len(period_scores) < 2:
            return 0

        latest = period_scores[-1]["indicators"]
        period_scores[-2]["indicators"] if len(period_scores) >= 2 else latest

        recent_close = latest.get("recent_close", 0)
        ma20 = latest.get("ma20", 0)

        if ma20 <= 0 or recent_close <= 0:
            return 0

        pullback_score = 0

        if direction == "long":
            if ma20 < recent_close:
                distance_to_ma = (recent_close - ma20) / ma20
                if 0 < distance_to_ma < self._pullback_depth:
                    pullback_score = 1.0 - distance_to_ma / self._pullback_depth
        else:
            if ma20 > recent_close:
                distance_to_ma = (ma20 - recent_close) / ma20
                if 0 < distance_to_ma < self._pullback_depth:
                    pullback_score = 1.0 - distance_to_ma / self._pullback_depth

        return pullback_score

    def _analyze_period_with_indicators(self, indicators: Dict[str, float],
                                         closes: np.ndarray = None,
                                         highs: np.ndarray = None,
                                         lows: np.ndarray = None) -> tuple:
        """多因子打分制趋势检测，替代原始严格条件链
        增强版：新增背离检测(10)和市场结构(11)因子
        """
        if not indicators:
            return None, 0

        def _g(key: str, default: float = 0.0) -> float:
            return self._safe_float(indicators.get(key), default)

        ma20 = _g("ma20")
        ma50 = _g("ma50")
        vwma20 = _g("vwma20")
        vwma50 = _g("vwma50")
        rsi = _g("rsi", 50.0)
        macd = _g("macd")
        signal_line = _g("signal_line")
        histogram = _g("histogram")
        adx = _g("adx")
        plus_di = _g("+di")
        minus_di = _g("-di")
        recent_close = _g("recent_close")
        recent_high = _g("recent_high")
        recent_low = _g("recent_low")
        recent_volume = _g("recent_volume")
        volume_ma20 = _g("volume_ma20")

        # 核心价格/均线数据缺失或无效时，趋势判断无意义，直接放弃
        if recent_close <= 0 or ma20 <= 0 or ma50 <= 0:
            return None, 0

        bull_score = 0.0
        bear_score = 0.0
        max_score = 13.0

        # 1. 均线排列 (+2)
        if ma20 > ma50 and recent_close > ma20:
            bull_score += 2
        elif ma20 < ma50 and recent_close < ma20:
            bear_score += 2
        elif recent_close > ma20:
            bull_score += 0.5
        elif recent_close < ma20:
            bear_score += 0.5

        # 2. VWMA确认 (+1)
        if recent_close > vwma20 and vwma20 > vwma50:
            bull_score += 1
        elif recent_close < vwma20 and vwma20 < vwma50:
            bear_score += 1

        # 3. 突破确认 (+2)
        if recent_high > 0 and recent_close >= recent_high * 0.98:
            bull_score += 2
        elif recent_low > 0 and recent_close <= recent_low * 1.02:
            bear_score += 2
        elif recent_high > 0 and recent_close >= recent_high * 0.99:
            bull_score += 1
        elif recent_low > 0 and recent_close <= recent_low * 1.01:
            bear_score += 1

        # 4. 成交量确认 (+1)
        if volume_ma20 > 0:
            if recent_volume >= volume_ma20 * 1.5:
                if recent_close > ma20:
                    bull_score += 1
                else:
                    bear_score += 1
            elif recent_volume >= volume_ma20 * 1.2:
                if recent_close > ma20:
                    bull_score += 0.5
                else:
                    bear_score += 0.5

        # 5. MACD方向 (+1)
        if macd > signal_line and histogram > 0:
            bull_score += 1
        elif macd < signal_line and histogram < 0:
            bear_score += 1

        # 6. ADX趋势强度 (+1)
        if adx > self._adx_threshold:
            if plus_di > minus_di:
                bull_score += 1
            else:
                bear_score += 1
        elif adx > 20:
            if plus_di > minus_di:
                bull_score += 0.5
            else:
                bear_score += 0.5

        # 7. RSI状态 (+1)
        if self._rsi_oversold < rsi < self._rsi_overbought:
            if rsi > 50:
                bull_score += 1
            else:
                bear_score += 1
        elif rsi <= self._rsi_oversold:
            bull_score += 0.5
        elif rsi >= self._rsi_overbought:
            bear_score += 0.5

        # 8. MACD柱状图动量 (+1)
        hist_threshold = recent_close * 0.0003
        if histogram > hist_threshold:
            bull_score += 1
        elif histogram < -hist_threshold:
            bear_score += 1

        # 9. DI差值 (+1)
        di_diff = abs(plus_di - minus_di)
        if plus_di > minus_di and di_diff > 5:
            bull_score += 1
        elif minus_di > plus_di and di_diff > 5:
            bear_score += 1

        # 10. 背离检测 (+1) — 顶背离=做空加分，底背离=做多加分
        if self._divergence_detection and closes is not None and highs is not None and lows is not None:
            rsi_seq = None
            if len(closes) >= 14:
                rsi_seq = np.array([self._calculate_rsi(closes[:i+1]) for i in range(14, len(closes))])

            divergence = self._detect_divergence(closes, highs, lows, rsi_seq)

            if divergence.get("rsi") == "bearish":
                bear_score += 1  # 顶背离，做空信号增强
            elif divergence.get("rsi") == "bullish":
                bull_score += 1  # 底背离，做多信号增强

            if divergence.get("macd") == "bearish":
                bear_score += 0.5
            elif divergence.get("macd") == "bullish":
                bull_score += 0.5

        # 11. 市场结构分析 (+1) — HH/HL=多头加分，LH/LL=空头加分
        if self._market_structure_enabled and highs is not None and lows is not None and closes is not None:
            structure = self._analyze_market_structure(highs, lows, closes)
            if structure == "strong_uptrend":
                bull_score += 1
            elif structure == "uptrend":
                bull_score += 0.7
            elif structure == "strong_downtrend":
                bear_score += 1
            elif structure == "downtrend":
                bear_score += 0.7

        threshold = max_score * 0.30  # P6-2: 从0.40降至0.30，激活更多趋势信号

        if bull_score >= threshold and bull_score > bear_score:
            confidence = min(0.95, 0.40 + bull_score / max_score * 0.55)
            return "long", confidence
        elif bear_score >= threshold and bear_score > bull_score:
            confidence = min(0.95, 0.40 + bear_score / max_score * 0.55)
            return "short", confidence

        return None, 0
