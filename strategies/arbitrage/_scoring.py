"""ArbitrageStrategy mixin — 凯利仓位/ATR 止损/市场状态/机会与相关性评分。

由 strategies/arbitrage_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import time
import uuid
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from collections import deque
import numpy as np
from loguru import logger

from core.models import Signal
from core.enums import MarketRegime
from configs.settings import get_currency_tier
from risk.dynamic_allocator import AdaptiveKelly


class ArbitrageScoringMixin:
    """凯利仓位/ATR 止损/市场状态/机会与相关性评分。"""

    def _calculate_kelly_position(self, arbitrage_type: str, base_position: float, symbol: str = "") -> float:
        """企业级凯利仓位计算（P32：接入 AdaptiveKelly）

        用企业级凯利引擎替代简单点估计：
        - 贝叶斯胜率收缩（向 50% 先验）+ 赔率收缩（向盈亏平衡 b=1 先验）
        - 市场状态调整 + 回撤惩罚 + 连续盈亏调整 + 样本量折扣
        - 下行半方差 / 负偏度惩罚（连续凯利，用于 PnL 序列稳健估计）

        Returns:
            调整后的仓位 = base_position × 企业级凯利乘数
        """
        if not self._kelly_enabled:
            return base_position

        perf = self._arbitrage_performance.get(arbitrage_type, {})
        total = perf.get("wins", 0) + perf.get("losses", 0)

        if total < self.KELLY_MIN_SAMPLES:
            return base_position

        win_rate = perf["wins"] / total if total > 0 else 0
        if win_rate < self.KELLY_MIN_WIN_RATE:
            return base_position * 0.5  # 胜率过低，减半仓位

        pnl_list = perf.get("pnl_list", [])
        if len(pnl_list) < 5:
            return base_position

        wins_pnl = [p for p in pnl_list if p > 0]
        losses_pnl = [abs(p) for p in pnl_list if p < 0]

        if not wins_pnl or not losses_pnl:
            return base_position

        avg_win = float(np.mean(wins_pnl))
        avg_loss = float(np.mean(losses_pnl))

        if avg_loss <= 0:
            return base_position

        # ── 市场状态（套利为市场中性的，regime 影响较弱，但作为风险因子传入）──
        regime = self._market_regimes.get(symbol, MarketRegime.UNKNOWN) if symbol else MarketRegime.UNKNOWN

        # ── 回撤（相对总权益的当前回撤比例）──
        peak_equity = float(perf.get("peak_equity", 0.0))
        cum_pnl = float(sum(pnl_list))
        total_equity = self._get_effective_capital()
        drawdown_pct = max(0.0, (peak_equity - cum_pnl) / total_equity) if total_equity > 0 else 0.0

        # ── 连续盈亏 ──
        consec_wins = int(perf.get("consecutive_wins", 0))
        consec_losses = int(perf.get("consecutive_losses", 0))

        # ── 企业级凯利引擎 ──
        result = self._adaptive_kelly.compute_kelly(
            win_rate=win_rate,
            avg_win=avg_win,
            avg_loss=avg_loss,
            regime=regime,
            drawdown=drawdown_pct,
            consecutive_wins=consec_wins,
            consecutive_losses=consec_losses,
            trade_count=total,
        )
        final_kelly = result["final_kelly"]
        shrunk_win_rate = result["wilson_win_rate"]
        shrunk_b = result["shrunk_odds"]

        # ── 仓位乘数：以中性凯利(5%)为基准映射 ──
        if final_kelly <= 0:
            adjusted = base_position * 0.5  # 无边际优势，减半
        else:
            adjusted = base_position * (1.0 + (final_kelly - 0.05) * 4.0)
            adjusted = max(base_position * 0.3, min(adjusted, base_position * 2.0))

        logger.debug(
            f"Enterprise Kelly sizing [{arbitrage_type}]: win_rate={win_rate:.2%} "
            f"→ shrunk={shrunk_win_rate:.2%}, b={shrunk_b:.2f}, kelly={final_kelly:.3f}, "
            f"regime={regime}, dd={drawdown_pct:.2%}, base={base_position:.2f}, adjusted={adjusted:.2f}"
        )
        return adjusted

    def _calculate_dynamic_stop_loss(self, symbol: str, entry_price: float, direction: str) -> Tuple[float, float]:
        """ATR动态止损止盈计算

        Returns:
            (stop_loss_price, take_profit_price)
        """
        if not self._atr_stop_enabled:
            # 回退到固定百分比
            if direction == "long":
                return (entry_price * (1 - self._stop_loss_pct),
                        entry_price * (1 + self._take_profit_pct))
            else:
                return (entry_price * (1 + self._stop_loss_pct),
                        entry_price * (1 - self._take_profit_pct))

        atr = self._atr_cache.get(symbol, entry_price * self._stop_loss_pct)
        regime = self._market_regimes.get(symbol, MarketRegime.UNKNOWN)

        # 根据市场状态调整ATR倍数
        if regime == MarketRegime.HIGH_VOLATILITY:
            stop_mult = min(self._atr_stop_mult * 1.5, self.ATR_MAX_MULTIPLIER)
            tp_mult = self.ATR_TAKE_PROFIT_MULTIPLIER * 1.3
        elif regime == MarketRegime.LOW_VOLATILITY:
            stop_mult = max(self._atr_stop_mult * 0.7, self.ATR_MIN_MULTIPLIER)
            tp_mult = self.ATR_TAKE_PROFIT_MULTIPLIER * 0.8
        else:
            stop_mult = self._atr_stop_mult
            tp_mult = self.ATR_TAKE_PROFIT_MULTIPLIER

        stop_distance = atr * stop_mult
        tp_distance = atr * tp_mult

        if direction == "long":
            return (entry_price - stop_distance, entry_price + tp_distance)
        else:
            return (entry_price + stop_distance, entry_price - tp_distance)

    # ============================================================
    # 市场状态检测
    # ============================================================

    def _detect_market_regime(self, symbol: str) -> str:
        """检测市场状态：趋势、震荡、高波动、低波动"""
        prices = list(self._price_history.get(symbol, []))
        volumes = self._volume_history.get(symbol, [])

        if len(prices) < self.REGIME_EMA_SLOW:
            return MarketRegime.UNKNOWN

        prices_arr = np.array(prices[-self.REGIME_EMA_SLOW:])

        # 趋势强度：EMA快慢线差值
        ema_fast = self._ema(prices_arr, self.REGIME_EMA_FAST)
        ema_slow = self._ema(prices_arr, self.REGIME_EMA_SLOW)
        trend_strength = abs(ema_fast - ema_slow) / ema_slow if ema_slow > 0 else 0

        # 波动率检测
        if len(prices) >= self.REGIME_VOL_LOOKBACK:
            recent = prices_arr[-self.REGIME_VOL_LOOKBACK:]
            with np.errstate(divide="ignore", invalid="ignore"):
                returns = np.diff(recent) / recent[:-1]
            returns = returns[np.isfinite(returns)]
            vol = float(np.std(returns)) if returns.size > 1 else 0

            if len(prices) >= self.REGIME_VOL_LOOKBACK * 2:
                window = prices_arr[-self.REGIME_VOL_LOOKBACK * 2:]
                with np.errstate(divide="ignore", invalid="ignore"):
                    hist_returns = np.diff(window) / window[:-1]
                hist_returns = hist_returns[np.isfinite(hist_returns)]
                historical_vol = float(np.std(hist_returns)) if hist_returns.size > 1 else 0
                vol_ratio = vol / historical_vol if historical_vol > 0 else 1
            else:
                vol_ratio = 1.0

            if vol_ratio > self.REGIME_HIGH_VOL_THRESHOLD:
                return MarketRegime.HIGH_VOLATILITY
            if vol_ratio < 0.5:
                return MarketRegime.LOW_VOLATILITY

        # 趋势判定
        if trend_strength > 0.02:
            if ema_fast > ema_slow:
                return MarketRegime.TRENDING_UP
            return MarketRegime.TRENDING_DOWN

        # 成交量确认
        if volumes and len(volumes) >= 10:
            recent_vol = np.mean(volumes[-5:])
            avg_vol = np.mean(volumes[-20:]) if len(volumes) >= 20 else recent_vol
            if avg_vol > 0 and recent_vol / avg_vol > 2.0:
                return MarketRegime.HIGH_VOLATILITY

        return MarketRegime.RANGING

    def _ema(self, data: np.ndarray, period: int) -> float:
        """计算EMA"""
        if len(data) < period:
            return float(np.mean(data))
        alpha = 2 / (period + 1)
        result = data[0]
        for val in data[1:]:
            result = alpha * val + (1 - alpha) * result
        return float(result)

    def _update_atr(self, symbol: str, price: float):
        """更新ATR缓存"""
        prices = self._price_history.get(symbol, deque(maxlen=self.ATR_PERIOD + 2))
        if len(prices) < 2:
            return

        # 使用简化ATR：最近N根K线的高低差均值
        if len(prices) >= self.ATR_PERIOD + 1:
            price_list = list(prices)
            true_ranges = []
            for i in range(1, min(len(price_list), self.ATR_PERIOD + 1)):
                tr = abs(price_list[i] - price_list[i - 1])
                true_ranges.append(tr)
            if true_ranges:
                atr = np.mean(true_ranges)
                self._atr_cache[symbol] = atr

    # ============================================================
    # 机会评分（增强版）
    # ============================================================

    def _calculate_opportunity_score(self, symbol: str, rate: float, arbitrage_type: str,
                                     volume_data: Dict[str, Any] = None) -> float:
        """增强版机会评分：包含成交量加权、O/I变化、市场状态"""
        history = self._funding_history.get(symbol, [])

        if not history:
            return 0.5

        avg_rate = np.mean(history)
        std_rate = np.std(history) if len(history) > 1 else abs(avg_rate) * 0.1

        score = 0.0

        # ---- 1. 费率偏离度 (40%) ----
        abs_rate = abs(rate)
        threshold = self._funding_rate_threshold

        if abs_rate >= threshold:
            score += 0.40
        elif abs_rate >= threshold * 0.7:
            score += 0.25
        elif abs_rate >= threshold * 0.5:
            score += 0.10

        # ---- 2. Z-score统计显著性 (20%) ----
        if std_rate > 0:
            z_score = abs(abs_rate - abs(avg_rate)) / std_rate
            score += min(0.20, z_score * 0.08)

        # ---- 3. 连续同向周期 (15%) ----
        consecutive_count = 0
        sign = 1 if rate > 0 else -1
        for r in reversed(history):
            if r * sign > 0:
                consecutive_count += 1
            else:
                break
        score += min(0.15, consecutive_count * 0.04)

        # ---- 4. 预测方向确认 (15%) ----
        forecast = self._rate_forecast_cache.get(symbol, rate)
        if abs(forecast) > abs(rate) * 1.1:
            score += 0.15
        elif abs(forecast) > abs(rate) * 0.9:
            score += 0.08

        # ---- 5. 成交量确认 (10%) ----
        if volume_data:
            try:
                float(volume_data.get("vol24h", 0))
                vol_usd_24h = float(volume_data.get("volCcy24h", 0))
                if vol_usd_24h > 500000:  # 24h成交额 > 50万USDT
                    score += 0.05
                if vol_usd_24h > 5000000:  # > 500万USDT
                    score += 0.05
            except (ValueError, TypeError):
                pass

        # ---- 6. 历史表现修正 (±10%) ----
        perf = self._arbitrage_performance.get(arbitrage_type, {})
        total = perf.get("wins", 0) + perf.get("losses", 0)
        if total >= 5:
            win_rate = perf["wins"] / total
            score += (win_rate - 0.5) * 0.10

        # ---- 7. 市场状态调整 ----
        regime = self._market_regimes.get(symbol, MarketRegime.UNKNOWN)
        if regime == MarketRegime.HIGH_VOLATILITY:
            score *= 0.7  # 高波动降低信心
        elif regime == MarketRegime.LOW_VOLATILITY:
            score *= 1.1  # 低波动略微增加信心
        elif regime == MarketRegime.RANGING:
            score *= 0.9

        return min(1.0, max(0.0, score))

    def _calculate_basis_score(self, symbol: str, basis: float) -> float:
        """基差套利机会评分"""
        history = self._basis_history.get(symbol, [])
        if len(history) < 5:
            return 0.5

        avg_basis = np.mean(history)
        std_basis = np.std(history) if len(history) >= 8 else abs(avg_basis) * 0.3

        score = 0.0

        # 偏离度
        if std_basis > 0:
            z_score = abs(basis - avg_basis) / std_basis
            score += min(0.5, z_score * 0.2)

        # 绝对值
        if abs(basis) >= self._basis_threshold:
            score += 0.3
        elif abs(basis) >= self._basis_threshold * 0.5:
            score += 0.15

        # 费率预测辅助
        forecast = self._rate_forecast_cache.get(symbol, 0)
        if basis > 0 and forecast < 0:
            score += 0.1
        elif basis < 0 and forecast > 0:
            score += 0.1

        regime = self._market_regimes.get(symbol, MarketRegime.UNKNOWN)
        if regime == MarketRegime.HIGH_VOLATILITY:
            score *= 0.6
        elif regime == MarketRegime.RANGING:
            score *= 1.15  # 震荡市基差套利更可靠

        return min(1.0, max(0.0, score))

    def _calculate_correlation_score(self, z_score: float, pair_key: str) -> float:
        """相关性套利机会评分"""
        score = 0.0

        abs_z = abs(z_score)
        if abs_z >= 3.0:
            score += 0.5
        elif abs_z >= 2.5:
            score += 0.4
        elif abs_z >= 2.0:
            score += 0.25

        # 相关性强度
        corr = self._get_pair_correlation(pair_key)
        if corr is not None and abs(corr) > 0.8:
            score += 0.3
        elif corr is not None and abs(corr) > 0.6:
            score += 0.15

        # 历史表现
        perf = self._arbitrage_performance.get("correlation", {})
        total = perf.get("wins", 0) + perf.get("losses", 0)
        if total >= 5:
            win_rate = perf["wins"] / total
            score += (win_rate - 0.5) * 0.15

        return min(1.0, max(0.0, score))

    # ============================================================
    # 相关性矩阵缓存
    # ============================================================

    def _get_pair_correlation(self, pair_key: str) -> Optional[float]:
        """获取缓存的相关性系数"""
        now = time.time()
        if now - self._correlation_cache_time > self.CORRELATION_CACHE_TTL:
            self._correlation_matrix = {}
            self._correlation_cache_time = 0

        sym_a, sym_b = pair_key.split(":")
        if sym_a in self._correlation_matrix and sym_b in self._correlation_matrix[sym_a]:
            return self._correlation_matrix[sym_a][sym_b]
        return None

    def _set_pair_correlation(self, sym_a: str, sym_b: str, corr: float):
        """设置相关性系数缓存"""
        if sym_a not in self._correlation_matrix:
            self._correlation_matrix[sym_a] = {}
        self._correlation_matrix[sym_a][sym_b] = corr
        self._correlation_cache_time = time.time()

    async def _update_correlation_matrix(self, pairs: List[Tuple[str, str]]):
        """更新相关性矩阵"""
        all_symbols = set()
        for a, b in pairs:
            all_symbols.add(a)
            all_symbols.add(b)

        # 收集价格数据
        price_data: Dict[str, List[float]] = {}
        for sym in all_symbols:
            try:
                klines = await asyncio.to_thread(self.okx_client.get_klines, sym, bar=self.CORRELATION_KLINE_BAR,
                                                     limit=self.CORRELATION_LOOKBACK)
                if klines and len(klines) >= 10:
                    price_data[sym] = [float(k[4]) for k in klines]  # 收盘价
            except Exception:
                continue

        # 计算相关性
        for sym_a, sym_b in pairs:
            if sym_a not in price_data or sym_b not in price_data:
                continue
            prices_a = np.array(price_data[sym_a], dtype=float)
            prices_b = np.array(price_data[sym_b], dtype=float)

            # 过滤非正价格（脏数据防御），避免 np.log 产生 nan/-inf
            valid_mask = (prices_a > 0) & (prices_b > 0)
            prices_a = prices_a[valid_mask]
            prices_b = prices_b[valid_mask]

            min_len = min(len(prices_a), len(prices_b))
            if min_len < 10:
                continue

            # 使用对数收益率计算相关性
            with np.errstate(divide="ignore", invalid="ignore"):
                returns_a = np.diff(np.log(prices_a[:min_len]))
                returns_b = np.diff(np.log(prices_b[:min_len]))
            returns_a = returns_a[np.isfinite(returns_a)]
            returns_b = returns_b[np.isfinite(returns_b)]
            if returns_a.size < 2 or returns_b.size < 2:
                continue

            with np.errstate(divide="ignore", invalid="ignore"):
                corr_matrix = np.corrcoef(returns_a, returns_b)
            if corr_matrix.shape == (2, 2):
                corr = float(corr_matrix[0, 1])
                if not np.isfinite(corr):
                    continue
                self._set_pair_correlation(sym_a, sym_b, corr)
                logger.debug(f"Correlation {sym_a}-{sym_b}: {corr:.4f}")

    # ============================================================
    # 告警集成
    # ============================================================

    def _send_alert(self, severity: str, message: str, metrics: Dict[str, Any] = None):
        """通过AlertRegistry发送告警"""
        if not self._alert_integration or not self._alert_registry:
            return

        try:
            alert_metrics = {
                "arbitrage." + (metrics.get("metric", "status") if metrics else "status"):
                    metrics.get("value", 1) if metrics else 1
            }
            self._alert_registry.evaluate(alert_metrics)
            logger.warning(f"[Arbitrage Alert] [{severity}] {message}")
        except Exception as e:
            logger.debug(f"Alert send failed (non-critical): {e}")
