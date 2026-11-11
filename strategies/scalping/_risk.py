"""ScalpingStrategy mixin — 入场过滤/风控阈值/凯利与置信度计算。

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

class ScalpingRiskMixin:
    """入场过滤/风控阈值/凯利与置信度计算。"""

    def _check_stop_hunt(self, symbol: str, price: float, direction: str) -> bool:
        """成交量优先的停猎检测：异常放量 + 价格在关键位附近"""
        klines_1m = self._last_klines.get(symbol, {}).get("1m", [])
        if len(klines_1m) < 15:
            return False

        try:
            recent_volumes = np.array([float(k[5]) for k in klines_1m[:15]])
            recent_lows = np.array([float(k[3]) for k in klines_1m[:15]])
            recent_highs = np.array([float(k[2]) for k in klines_1m[:15]])
            np.array([float(k[4]) for k in klines_1m[:15]])

            # 计算 ATR（14周期）
            trs = []
            for i in range(1, min(15, len(klines_1m))):
                h = float(klines_1m[i][2]); l = float(klines_1m[i][3]); pc = float(klines_1m[i-1][4])
                trs.append(max(h - l, abs(h - pc), abs(l - pc)))
            atr = np.mean(trs[-14:]) if trs else price * 0.005

            # ATR 动态阈值：ATR/价格的 3 倍作为容忍度
            tol = min(max((atr / price) * 3, 0.002), 0.015)

            # 1. 成交量异常检测（核心条件）
            avg_volume = np.mean(recent_volumes[1:])  # 排除最新K线算均值
            latest_volume = recent_volumes[0]
            vol_spike_2x = avg_volume > 0 and latest_volume > avg_volume * 2.0
            vol_spike_3x = avg_volume > 0 and latest_volume > avg_volume * 3.0

            if not vol_spike_2x:
                return False  # 无异常放量，不过滤

            # 2. 价格位置检测（只在放量时检查）
            if direction == "long":
                # 支撑位：近期低点、10分位低点
                support = float(np.min(recent_lows))
                p10_low = float(np.percentile(recent_lows, 10))

                # 价格是否在支撑位附近
                at_support = abs(price - support) / price < tol
                at_p10 = abs(price - p10_low) / price < tol

                # 下影线检测（停猎常见特征）
                candle_low = float(klines_1m[0][3])
                candle_close = float(klines_1m[0][4])
                lower_wick = (min(candle_close, float(klines_1m[0][1])) - candle_low) / price
                long_wick = lower_wick > tol * 1.5

                # 3x 放量直接判定；2x 放量需要支撑位+影线同时确认
                if vol_spike_3x and at_support:
                    return True
                if vol_spike_2x and (at_support or at_p10) and long_wick:
                    return True
            else:
                resistance = float(np.max(recent_highs))
                p90_high = float(np.percentile(recent_highs, 90))

                at_resistance = abs(price - resistance) / price < tol
                at_p90 = abs(price - p90_high) / price < tol

                candle_high = float(klines_1m[0][2])
                candle_close = float(klines_1m[0][4])
                upper_wick = (candle_high - max(candle_close, float(klines_1m[0][1]))) / price
                long_wick = upper_wick > tol * 1.5

                if vol_spike_3x and at_resistance:
                    return True
                if vol_spike_2x and (at_resistance or at_p90) and long_wick:
                    return True
        except (ValueError, IndexError) as e:
            logger.debug(f"Stop hunt check failed for {symbol}: {e}")

        return False

    def _check_low_liquidity(self, symbol: str) -> bool:
        data = self.okx_client.get_order_book(symbol, 5)
        if not data:
            return False

        bids = data.get("bids", [])
        asks = data.get("asks", [])

        if len(bids) < 3 or len(asks) < 3:
            return True

        try:
            bid_depth = sum(float(b[1]) for b in bids[:3])
            ask_depth = sum(float(a[1]) for a in asks[:3])

            avg_depth = (bid_depth + ask_depth) / 2

            if avg_depth < 100:
                return True

            spread = float(asks[0][0]) - float(bids[0][0])
            price = float(bids[0][0])

            if spread / price > 0.002:
                return True
        except (ValueError, IndexError):
            pass

        return False

    async def _check_entry_filter(self, symbol: str, price: float, direction: str) -> bool:
        if self._check_stop_hunt(symbol, price, direction):
            logger.debug(f"Stop hunt detected for {symbol}, filtering signal")
            return False

        if await asyncio.to_thread(self._check_low_liquidity, symbol):
            logger.debug(f"Low liquidity detected for {symbol}, filtering signal")
            return False

        return True

    async def _check_trend_ready_for_entry(self, symbol: str, direction: str, price: float) -> bool:
        """P33: 趋势确认门禁 — 趋势确认后才允许入场，等位入场（拒绝追行情）

        - ADX > 20 且 DI 方向对齐
        - 做多：等回踩到低位（RSI < 40 或价格在近期低位 25% 区间）
        - 做空：等反弹到高位（RSI > 60 或价格在近期高位 75% 区间）
        """
        try:
            import numpy as np
            klines = await self.okx_client.get_kline_async(symbol, "15m", limit=50)
            if len(klines) < 20:
                return True  # 数据不足时放行

            highs = np.array([float(k[2]) for k in klines])
            lows = np.array([float(k[3]) for k in klines])
            closes = np.array([float(k[4]) for k in klines])

            if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or \
               np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or \
               np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
                return True

            # 计算简易 ADX
            plus_di_vals = []
            minus_di_vals = []
            tr_vals = []
            for i in range(1, len(highs)):
                tr = max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
                tr_vals.append(tr)
                up = highs[i] - highs[i-1] if highs[i] > highs[i-1] else 0
                # 修复：-DM 条件此前写反（lows[i] > lows[i-1]），导致 down 恒为 0、-DI 恒为 0，
                #       空头方向 100% 被拒。正确应为「最低价下跌」（lows[i-1] > lows[i]）。
                down = lows[i-1] - lows[i] if lows[i-1] > lows[i] else 0
                plus_di_vals.append(up if up > down else 0)
                minus_di_vals.append(down if down > up else 0)

            if len(plus_di_vals) < 14:
                return True

            atr14 = np.mean(tr_vals[-14:]) if len(tr_vals) >= 14 else np.mean(tr_vals)
            if atr14 <= 0:
                return True

            plus_di = np.mean(plus_di_vals[-14:]) / atr14 * 100
            minus_di = np.mean(minus_di_vals[-14:]) / atr14 * 100

            if not (math.isfinite(plus_di) and math.isfinite(minus_di)):
                return True

            dx = abs(plus_di - minus_di) / (plus_di + minus_di) * 100 if (plus_di + minus_di) > 0 else 0

            # 修复：原实现 adx = dx 仅用单根 K 线的 DX，噪声极大（常出现 ADX=0.0 或 4~8 的假低值），
            # 导致趋势信号被误拒。改为维护每 symbol 的 DX 历史并取均值（Wilder 平滑的简化），
            # 与 grid/trend 策略的 _calculate_adx 保持同一口径。
            if not math.isfinite(dx):
                dx = 0.0
            if symbol not in self._dx_history:
                self._dx_history[symbol] = []
            self._dx_history[symbol].append(dx)
            if len(self._dx_history[symbol]) > 14:
                self._dx_history[symbol] = self._dx_history[symbol][-14:]
            adx = float(np.mean(self._dx_history[symbol]))

            adx_floor = 20.0

            if direction == "long":
                if adx < adx_floor:
                    logger.debug(f"P33: Scalping {symbol} long rejected — ADX={adx:.1f} < {adx_floor}")
                    return False
                if plus_di <= minus_di:
                    logger.debug(f"P33: Scalping {symbol} long rejected — +DI={plus_di:.1f} <= -DI={minus_di:.1f}")
                    return False

                # 低位等位做多：价格在近期低位区间
                recent_high = float(np.max(highs[-20:]))
                recent_low = float(np.min(lows[-20:]))
                if recent_high > recent_low:
                    price_position = (price - recent_low) / (recent_high - recent_low)
                    if price_position > 0.65:
                        logger.debug(
                            f"P33: Scalping {symbol} long rejected — price at {price_position:.1%} "
                            f"of range (too high, wait for pullback)"
                        )
                        return False
            else:
                if adx < adx_floor:
                    logger.debug(f"P33: Scalping {symbol} short rejected — ADX={adx:.1f} < {adx_floor}")
                    return False
                if minus_di <= plus_di:
                    logger.debug(f"P33: Scalping {symbol} short rejected — -DI={minus_di:.1f} <= +DI={plus_di:.1f}")
                    return False

                # 高位等位开空：价格在近期高位区间
                recent_high = float(np.max(highs[-20:]))
                recent_low = float(np.min(lows[-20:]))
                if recent_high > recent_low:
                    price_position = (price - recent_low) / (recent_high - recent_low)
                    if price_position < 0.35:
                        logger.debug(
                            f"P33: Scalping {symbol} short rejected — price at {price_position:.1%} "
                            f"of range (too low, wait for rally)"
                        )
                        return False

            return True
        except Exception as e:
            logger.debug(f"P33: Scalping trend check error for {symbol}: {e}, rejecting entry (fail-closed)")
            return False

    def _check_position_correlation(self, symbol: str, direction: str) -> bool:
        open_positions = [p for p in self._positions.values() if p["status"] == "open"]

        if len(open_positions) == 0:
            return True

        same_direction_count = sum(1 for p in open_positions if p["direction"] == direction)
        # 剥头皮策略独立运行，放宽方向集中度限制（避免被趋势策略空单连累）
        max_same_direction = max(5, self._max_positions * 2)

        if same_direction_count >= max_same_direction:
            logger.debug(f"Too many {direction} positions, filtering signal for {symbol}")
            return False

        return True

    def _check_drawdown_limit(self) -> bool:
        max_drawdown = self.config["trading"].get("max_drawdown", 0.15)

        if self._current_drawdown >= max_drawdown:
            logger.warning(f"Maximum drawdown reached ({self._current_drawdown:.2%}), no new signals")
            return False

        return True

    def _check_daily_loss_limit(self) -> bool:
        daily_max_loss = self.config["trading"].get("daily_max_loss", 0.03)
        effective_capital = self._get_effective_capital()

        if self._daily_pnl < -daily_max_loss * effective_capital:
            logger.warning(f"Daily loss limit reached ({self._daily_pnl:.2f} USDT), no new signals")
            return False

        return True

    def _update_daily_pnl(self, pnl_usdt: float):
        self._daily_pnl += pnl_usdt

        current_equity = self._daily_start_equity + self._daily_pnl

        if current_equity < 0:
            current_equity = 0

        self._max_daily_equity = max(self._max_daily_equity, current_equity)

        if self._max_daily_equity > 0:
            self._current_drawdown = (self._max_daily_equity - current_equity) / self._max_daily_equity

            if self._current_drawdown > 1.0:
                self._current_drawdown = 1.0

    def _update_signal_performance(self, signal_type: str, pnl_usdt: float):
        """P0: 按信号类型累计企业级性能追踪（供 AdaptiveKelly 使用）。"""
        perf = self._signal_type_performance.setdefault(signal_type, {
            "wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0,
            "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0,
            "peak_equity": 0, "max_drawdown": 0,
        })
        perf["count"] = perf.get("count", 0) + 1
        perf["total_pnl"] = perf.get("total_pnl", 0) + pnl_usdt
        if pnl_usdt > 0:
            perf["wins"] = perf.get("wins", 0) + 1
            perf["total_profit"] = perf.get("total_profit", 0) + pnl_usdt
            perf["consecutive_wins"] = perf.get("consecutive_wins", 0) + 1
            perf["consecutive_losses"] = 0
        else:
            perf["losses"] = perf.get("losses", 0) + 1
            perf["total_loss"] = perf.get("total_loss", 0) + pnl_usdt
            perf["consecutive_losses"] = perf.get("consecutive_losses", 0) + 1
            perf["consecutive_wins"] = 0
        pnl_list = perf.setdefault("pnl_list", [])
        pnl_list.append(pnl_usdt)
        if len(pnl_list) > 200:
            perf["pnl_list"] = pnl_list[-200:]
        perf["peak_equity"] = max(perf.get("peak_equity", 0), perf["total_pnl"])
        drawdown = perf["peak_equity"] - perf["total_pnl"]
        perf["max_drawdown"] = max(perf.get("max_drawdown", 0), drawdown)

    def _calculate_kelly_position(self, base_position: float, symbol: str) -> float:
        """P0: 企业级凯利仓位调整（跨信号类型聚合后叠加在自适应仓位之上）。"""
        wins = sum(p.get("wins", 0) for p in self._signal_type_performance.values())
        losses = sum(p.get("losses", 0) for p in self._signal_type_performance.values())
        total = wins + losses
        if total < 10:
            return base_position

        total_profit = sum(p.get("total_profit", 0) for p in self._signal_type_performance.values())
        total_loss = sum(p.get("total_loss", 0) for p in self._signal_type_performance.values())
        total_pnl = sum(p.get("total_pnl", 0) for p in self._signal_type_performance.values())

        avg_win = total_profit / wins if wins > 0 else 0.0
        avg_loss = abs(total_loss) / losses if losses > 0 else 0.0
        if avg_win <= 0 or avg_loss <= 0:
            return base_position

        consecutive_wins = max(p.get("consecutive_wins", 0) for p in self._signal_type_performance.values())
        consecutive_losses = max(p.get("consecutive_losses", 0) for p in self._signal_type_performance.values())

        peak = max(p.get("peak_equity", 0) for p in self._signal_type_performance.values())
        drawdown = max(0.0, peak - total_pnl)
        drawdown_pct = drawdown / max(abs(peak), 0.01)

        regime = map_market_state_to_regime(self._market_state.get(symbol, {}).get("state", "unknown"))

        result = self._adaptive_kelly.compute_kelly(
            win_rate=wins / total,
            avg_win=avg_win,
            avg_loss=avg_loss,
            regime=regime,
            drawdown=drawdown_pct,
            consecutive_wins=int(consecutive_wins),
            consecutive_losses=int(consecutive_losses),
            trade_count=total,
        )
        final_kelly = result.get("final_kelly", 0.05)
        if final_kelly <= 0:
            adjusted = base_position * 0.5
        else:
            adjusted = base_position * (1.0 + (final_kelly - 0.05) * 4.0)
            adjusted = max(base_position * 0.3, min(adjusted, base_position * 2.0))
        return adjusted

    async def _init_daily_equity(self):
        try:
            account_info = await asyncio.to_thread(self.okx_client.get_account_info)
            if account_info:
                equity = float(account_info.get("totalEq", 0))
                if equity > 0:
                    self._daily_start_equity = equity
                    self._max_daily_equity = equity
                    self._daily_pnl = 0.0
                    self._current_drawdown = 0.0
                    self._daily_reset_date = datetime.now().date()
                    self._equity_initialized = True
                    logger.info(f"Scalping daily equity initialized: {equity:.2f} USDT (date={self._daily_reset_date}), drawdown reset to 0.0")
                    return
            logger.warning("Scalping _init_daily_equity: account_info empty or totalEq=0, fallback to 0")
        except Exception as e:
            logger.error(f"Scalping _init_daily_equity failed: {e}")

    def _check_daily_reset(self):
        """P0-2: 检测跨日，重置日内 PnL 基准。每日 0 点触发一次。"""
        today = datetime.now().date()
        if self._daily_reset_date is None:
            # 首次启动尚未初始化（理论上 start() 已调用 _init_daily_equity），不做同步重置
            return
        if today != self._daily_reset_date:
            logger.info(f"Scalping daily reset triggered: {self._daily_reset_date} -> {today}, re-initializing equity")
            # 触发异步重置（不阻塞当前循环），用 create_task 避免 await 阻塞
            asyncio.create_task(self._init_daily_equity())

    async def _check_momentum_reversal(self, symbol: str, direction: str) -> bool:
        klines_1m = self._last_klines.get(symbol, {}).get("1m", [])
        # P0-1: 数据不足不应获得"动量反转"加分，返回 False
        if len(klines_1m) < 5:
            return False

        recent_closes = [float(k[4]) for k in klines_1m[:5]]

        if direction == "long":
            if recent_closes[-1] > recent_closes[-2] and recent_closes[-2] < recent_closes[-3]:
                return True
        else:
            if recent_closes[-1] < recent_closes[-2] and recent_closes[-2] > recent_closes[-3]:
                return True

        return False

    async def _check_order_book_strength(self, symbol: str, direction: str) -> bool:
        data = await self.okx_client.get_order_book_async(symbol, 10)
        # P0-1: 数据不足不应获得"盘口强度"加分，返回 False
        if not data:
            return False

        bids = data.get("bids", [])
        asks = data.get("asks", [])

        if len(bids) < 5 or len(asks) < 5:
            return False

        bid_0_3 = sum(float(b[1]) for b in bids[:3])
        ask_0_3 = sum(float(a[1]) for a in asks[:3])
        bid_0_5 = sum(float(b[1]) for b in bids[:5])
        ask_0_5 = sum(float(a[1]) for a in asks[:5])

        bid_spread = float(bids[0][0]) - float(bids[4][0]) if len(bids) >= 5 else 0
        ask_spread = float(asks[4][0]) - float(asks[0][0]) if len(asks) >= 5 else 0
        current_price = float(bids[0][0]) if bids else 0

        depth_ratio = bid_0_5 / ask_0_5 if ask_0_5 > 0 else 1.0
        tightness_ratio = bid_spread / ask_spread if ask_spread > 0 else 1.0

        if direction == "long":
            if bid_0_3 > ask_0_3 * 1.15:
                return True
            if depth_ratio > 1.2 and tightness_ratio < 1.8:
                return True
            if bid_0_5 > ask_0_5 * 1.1 and current_price < float(asks[0][0]) * 1.0005:
                return True
            return False
        else:
            if ask_0_3 > bid_0_3 * 1.15:
                return True
            if depth_ratio < 0.83 and tightness_ratio > 0.55:
                return True
            if ask_0_5 > bid_0_5 * 1.1 and current_price > float(bids[0][0]) * 0.9995:
                return True
            return False

    async def _check_order_book_liquidity(self, symbol: str) -> bool:
        """盘口流动性检查：买卖5档名义深度均达到最小阈值，确保可成交性。

        用于均值回归等依赖价格偏离（RSI/布林带/VWAP）、不依赖盘口方向偏斜的信号类型。
        """
        data = await self.okx_client.get_order_book_async(symbol, 5)
        if not data:
            return False
        bids = data.get("bids", [])
        asks = data.get("asks", [])
        if len(bids) < 5 or len(asks) < 5:
            return False
        min_depth = float(self.config["strategies"]["scalping"].get("min_order_book_depth_usdt", 100.0))
        bid_depth = sum(float(b[0]) * float(b[1]) for b in bids[:5])
        ask_depth = sum(float(a[0]) * float(a[1]) for a in asks[:5])
        return bid_depth >= min_depth and ask_depth >= min_depth

    def _calculate_confidence(self, conditions: List[bool]) -> float:
        base_confidence = 0.5
        for condition in conditions:
            if condition:
                base_confidence += 0.07

        return min(0.95, base_confidence)

    def _map_indicators_for_quality(self, raw: Dict[str, Any], price: float) -> Dict[str, float]:
        """将 _momentum_cache 的键名映射为 evaluate_signal_quality 期望的格式"""
        mapped = {}

        # rsi: 使用 rsi_1m（最敏感的周期）
        if "rsi_1m" in raw:
            mapped["rsi"] = float(raw["rsi_1m"])

        # volume_delta: 键名一致，直接传递
        if "volume_delta" in raw:
            mapped["volume_delta"] = float(raw["volume_delta"])

        # vwap_distance: (price - vwap) / vwap
        vwap = raw.get("vwap_1m", price)
        if vwap > 0 and "vwap_1m" in raw:
            mapped["vwap_distance"] = (price - float(vwap)) / float(vwap)

        # momentum: 从 macd_hist 近似（macd柱状图本身就是动量指标）
        if "macd_hist" in raw:
            mapped["momentum"] = float(raw["macd_hist"])

        # macd_histogram: macd_hist → macd_histogram
        if "macd_hist" in raw:
            mapped["macd_histogram"] = float(raw["macd_hist"])

        # bb_position: (price - bb_lower) / (bb_upper - bb_lower)
        bb_upper = raw.get("bb_upper")
        bb_lower = raw.get("bb_lower")
        if bb_upper is not None and bb_lower is not None and float(bb_upper) > float(bb_lower):
            mapped["bb_position"] = (price - float(bb_lower)) / (float(bb_upper) - float(bb_lower))

        # stoch_k / stoch_d: 用 stoch_1m 近似（两者相同，简化处理）
        if "stoch_1m" in raw:
            mapped["stoch_k"] = float(raw["stoch_1m"])
            mapped["stoch_d"] = float(raw["stoch_1m"])

        # atr_ratio: atr_1m / price
        atr = raw.get("atr_1m")
        if atr is not None and price > 0:
            mapped["atr_ratio"] = float(atr) / price

        return mapped
