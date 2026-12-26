"""ArbitrageStrategy mixin — 启动/主循环/市场状态与相关性更新/仓位校验/费率预测。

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


class ArbitrageMonitorMixin:
    """启动/主循环/市场状态与相关性更新/仓位校验/费率预测。"""

    # ============================================================
    # 策略启动与主循环
    # ============================================================

    async def start(self):
        if not self._enabled:
            logger.info("Arbitrage strategy is disabled")
            return

        # 状态持久化初始化
        self.init_state_persistence("arbitrage", self.redis_cache)
        await self.load_state_async()
        asyncio.create_task(self.periodic_save_loop())

        # 对冲完整性检查
        asyncio.create_task(self._hedge_integrity_loop())

        # 市场状态更新
        asyncio.create_task(self._market_regime_loop())

        # 相关性矩阵更新
        asyncio.create_task(self._correlation_update_loop())

        logger.info("Starting Production-Grade Arbitrage Strategy v2.0")
        asyncio.create_task(self._monitor_loop())
        asyncio.create_task(self._forecast_loop())

    async def _market_regime_loop(self):
        """定期更新市场状态"""
        while True:
            try:
                for symbol in self._all_symbols:
                    regime = self._detect_market_regime(symbol)
                    self._market_regimes[symbol] = regime
                logger.debug(f"Market regimes updated: {len(self._market_regimes)} symbols")
            except Exception as e:
                logger.error(f"Market regime update error: {e}")
            await asyncio.sleep(300)  # 每5分钟更新

    async def _correlation_update_loop(self):
        """定期更新相关性矩阵"""
        correlation_pairs = [
            ("BTC-USDT-SWAP", "ETH-USDT-SWAP"),
            ("BTC-USDT-SWAP", "SOL-USDT-SWAP"),
            ("ETH-USDT-SWAP", "BNB-USDT-SWAP"),
            ("LTC-USDT-SWAP", "BTC-USDT-SWAP"),
            ("LINK-USDT-SWAP", "UNI-USDT-SWAP"),
            ("ADA-USDT-SWAP", "AVAX-USDT-SWAP"),
        ]
        while True:
            try:
                await self._update_correlation_matrix(correlation_pairs)
                logger.debug(f"Correlation matrix updated for {len(correlation_pairs)} pairs")
            except Exception as e:
                logger.error(f"Correlation update error: {e}")
            await asyncio.sleep(self.CORRELATION_CACHE_TTL)

    async def verify_exchange_positions(self) -> Dict[str, Any]:
        """P22: 状态无漂移 - 校验本地self._positions与交易所真实仓位一致性
        
        每tick/每K线前由StrategyContainer调用，确保套利策略不依赖内存变量记仓位。
        检测到漂移时自动清理本地幽灵仓位记录。
        """
        corrections = []
        try:
            positions = None
            if self._position_provider:
                try:
                    positions = self._position_provider()
                except Exception:
                    positions = None
            if positions is None:
                try:
                    positions = await self.okx_client.get_positions_async()
                except Exception:
                    positions = None
            if positions is None:
                # fail-closed: 无法获取交易所仓位时，不执行幽灵清理，避免误清真实持仓
                logger.warning("[arbitrage] P22 无法获取交易所仓位，跳过幽灵仓位校验（fail-closed）")
                return {"drifted": False, "corrections": [], "exchange_positions": []}
            if not positions:
                positions = []

            # 构建交易所仓位映射
            exchange_positions: Dict[str, Dict[str, float]] = {}
            for pos_data in positions:
                try:
                    pos = self.okx_client._parse_position(pos_data)
                    if pos and abs(pos.quantity) > 0:
                        exchange_positions.setdefault(pos.symbol, {})[pos.side] = abs(pos.quantity)
                except Exception:
                    continue

            # 校验本地self._positions中标记为"open"的仓位
            for symbol, local_pos in list(self._positions.items()):
                if local_pos.get("status") != "open":
                    continue
                # 相关性套利持仓 key 为 "A:B"，方向为 "long/short" 组合，无法映射交易所单一仓位结构，
                # 跳过幽灵仓位判定，避免误清理合法双腿持仓。
                if local_pos.get("arbitrage_type") == "correlation":
                    continue
                direction = local_pos.get("direction", "")
                exchange_qty = exchange_positions.get(symbol, {}).get(direction, 0)
                if exchange_qty <= 0:
                    logger.warning(
                        f"P22: Ghost position detected in arbitrage: {symbol} {direction}, "
                        f"local status=open but exchange has no position. Cleaning up."
                    )
                    self._positions[symbol]["status"] = "closed"
                    self._positions[symbol]["close_reason"] = "ghost_position_cleaned"
                    corrections.append({
                        "symbol": symbol,
                        "action": "ghost_cleaned",
                        "direction": direction,
                    })

            # 清理超时未更新的"open"仓位（超过24小时无活动视为幽灵）
            stale_threshold = time.time() - 86400
            for symbol, local_pos in list(self._positions.items()):
                if local_pos.get("status") == "open":
                    last_update = local_pos.get("last_update", 0)
                    if last_update < stale_threshold:
                        logger.warning(
                            f"P22: Stale position cleaned in arbitrage: {symbol}, "
                            f"age={time.time() - last_update:.0f}s"
                        )
                        self._positions[symbol]["status"] = "closed"
                        self._positions[symbol]["close_reason"] = "stale_position_cleaned"
                        corrections.append({
                            "symbol": symbol,
                            "action": "stale_cleaned",
                            "age_seconds": time.time() - last_update,
                        })

            return {
                "drifted": len(corrections) > 0,
                "corrections": corrections,
                "exchange_positions": list(exchange_positions.keys()),
            }
        except Exception as e:
            logger.debug(f"P22: Arbitrage position verification error: {e}")
            return {"drifted": False, "corrections": [], "exchange_positions": []}

    async def _monitor_loop(self):
        while True:
            if self._emergency_stop:
                logger.warning("Arbitrage emergency stop active, skipping monitor cycle")
                await asyncio.sleep(self._check_interval)
                continue

            try:
                # 净敞口硬限制检查（最高优先级）
                exposure_ok = await self._check_net_exposure_hard_limit()
                if not exposure_ok:
                    logger.warning("Net exposure hard limit triggered, skipping new opportunities this cycle")
                    await self._manage_positions()
                    await asyncio.sleep(self._check_interval)
                    continue

                open_count = sum(1 for p in self._positions.values() if p.get("status") == "open")
                if open_count < self._max_concurrent_arbitrage:
                    if "funding" in self._arbitrage_types_enabled:
                        await self._check_funding_rates()
                    if "basis" in self._arbitrage_types_enabled:
                        await self._check_basis_arbitrage()
                    if "correlation" in self._arbitrage_types_enabled:
                        await self._check_correlation_arbitrage()
                await self._manage_positions()
            except Exception as e:
                logger.error(f"Arbitrage monitor loop error: {e}")
                self._send_alert("warning", f"Monitor loop error: {e}", {"metric": "monitor_error", "value": 1})
            await asyncio.sleep(self._check_interval)

    # ============================================================
    # 对冲完整性检查
    # ============================================================

    async def _hedge_integrity_loop(self):
        """周期性对账任务，每5分钟检查净敞口"""
        while True:
            try:
                await asyncio.sleep(300)
                await self._check_hedge_integrity()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Arbitrage hedge integrity loop error: {e}")
                await asyncio.sleep(60)

    async def _check_hedge_integrity(self):
        """检查净敞口，非0则告警并自动修复"""
        for symbol, pos in list(self._positions.items()):
            if pos.get("status") != "open":
                continue
            arb_type = pos.get("arbitrage_type", "funding")
            if arb_type == "correlation":
                continue

            if symbol not in self._hedge_positions:
                logger.warning(f"[Hedge Integrity] {symbol} ({arb_type}) 主仓open但缺失对冲仓，净敞口={pos.get('quantity', 0)}，立即平仓主仓")
                self._send_alert("critical",
                    f"Hedge missing for {symbol}, closing main position",
                    {"metric": "hedge_missing", "value": 1})
                try:
                    await self._close_position(symbol, "hedge_missing")
                except Exception as e:
                    logger.error(f"[Hedge Integrity] 关闭 {symbol} 主仓失败: {e}")
                continue

            hedge = self._hedge_positions[symbol]
            main_qty = float(pos.get("quantity", 0))
            hedge_qty = float(hedge.get("quantity", 0))
            net_exposure = abs(main_qty - hedge_qty)

            if main_qty > 0 and net_exposure / main_qty > 0.05:
                logger.warning(
                    f"[Hedge Integrity] {symbol} ({arb_type}) 净敞口失衡: "
                    f"main={main_qty:.6f}, hedge={hedge_qty:.6f}, net={net_exposure:.6f} "
                    f"({net_exposure/main_qty:.2%})"
                )
                self._send_alert("warning",
                    f"Hedge imbalance for {symbol}: {net_exposure/main_qty:.2%}",
                    {"metric": "hedge_imbalance", "value": net_exposure / main_qty})

    # ============================================================
    # 费率预测
    # ============================================================

    async def _forecast_loop(self):
        while True:
            try:
                await self._update_rate_forecasts()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Arbitrage forecast loop error: {e}")
            await asyncio.sleep(self._forecast_interval)

    async def _update_rate_forecasts(self):
        for symbol in self._all_symbols:
            try:
                history = self._funding_history.get(symbol, [])
                if len(history) >= self._rate_forecast_window:
                    oi_history = self._oi_history.get(symbol, None)
                    forecast = self._predict_next_rate(history, oi_history)
                    self._rate_forecast_cache[symbol] = forecast
            except Exception as e:
                logger.debug(f"[arbitrage] forecast update failed for {symbol}: {e}")

    def _predict_next_rate(self, history: List[float], oi_history: List[float] = None) -> float:
        if len(history) < 3:
            return history[-1] if history else 0

        recent = np.array(history[-self._rate_forecast_window:])

        avg_rate = np.mean(recent)
        std_rate = np.std(recent)

        weights = np.linspace(0.5, 1.5, len(recent))
        weights = weights / np.sum(weights)
        weighted_avg = np.sum(recent * weights)

        if len(recent) >= 5:
            x = np.arange(len(recent))
            slope, _ = np.polyfit(x, recent, 1)
        else:
            slope = 0

        recent_slope = 0
        if len(recent) >= 4:
            recent_slope = (recent[-1] - recent[-4]) / 3

        trend_weight = 0.6
        if oi_history and len(oi_history) >= 2:
            oi_change = (oi_history[-1] - oi_history[-2]) / max(abs(oi_history[-2]), 1)
            if oi_change > 0:
                trend_weight = min(1.0, trend_weight * 1.15)

        trend_component = slope * trend_weight + recent_slope * (1.0 - trend_weight)
        momentum = recent[-1] - avg_rate
        mean_reversion = -momentum * 0.3

        predicted = weighted_avg + trend_component + mean_reversion
        return max(min(predicted, avg_rate + std_rate * 2.5), avg_rate - std_rate * 2.5)

    # ============================================================
    # 资金费率套利
    # ============================================================

    async def _check_funding_rates(self):
        # r265 有限套利：有限槽位下先收集候选、按净收益率排序后再执行（不再先到先得）
        open_count = sum(1 for p in self._positions.values() if p.get("status") == "open")
        target_slots = max(0, int(getattr(self, "_max_concurrent_arbitrage", 5)) - open_count)
        if target_slots <= 0:
            return

        ranking_notional = max(0.0, self._get_effective_capital())
        if ranking_notional <= 0:
            ranking_notional = 1.0
        candidates: List[Dict[str, Any]] = []

        for symbol in self._all_symbols:
            if symbol in self._positions:
                continue

            funding_data = await self.okx_client.get_funding_rate_async(symbol)
            if not funding_data:
                continue

            rate = self._safe_float(funding_data.get("fundingRate"))

            if symbol not in self._funding_history:
                self._funding_history[symbol] = []

            self._funding_history[symbol].append(rate)
            if len(self._funding_history[symbol]) > self._consecutive_periods * 2:
                self._funding_history[symbol] = self._funding_history[symbol][-self._consecutive_periods * 2:]

            # 收集OI数据
            try:
                oi_data = funding_data.get("openInterest")
                if oi_data is not None:
                    if symbol not in self._oi_history:
                        self._oi_history[symbol] = []
                    self._oi_history[symbol].append(float(oi_data))
                    if len(self._oi_history[symbol]) > self._rate_forecast_window * 2:
                        self._oi_history[symbol] = self._oi_history[symbol][-self._rate_forecast_window * 2:]
            except Exception:
                pass

            if await self._check_arbitrage_condition(symbol, rate):
                # 获取成交量数据用于评分
                volume_data = None
                try:
                    ticker = await self.okx_client.get_ticker_async(symbol)
                    if ticker:
                        volume_data = ticker
                except Exception:
                    pass

                opportunity_score = self._calculate_opportunity_score(symbol, rate, "funding", volume_data)
                if opportunity_score < self._dynamic_min_opportunity_score():
                    continue
                forecast_rate = self._rate_forecast_cache.get(symbol, rate)
                net_est = self._funding_net_or_filter(symbol, rate, forecast_rate, ranking_notional)
                if net_est is None:
                    continue
                candidates.append({
                    "symbol": symbol,
                    "rate": rate,
                    "opportunity_score": opportunity_score,
                    "net_pct": net_est["net_pct"],
                    "passes": True,
                })

        await self._open_limited_funding_candidates(candidates, target_slots)

    async def _check_arbitrage_condition(self, symbol: str, rate: float) -> bool:
        history = self._funding_history.get(symbol, [])

        if len(history) < max(3, self._consecutive_periods // 2):
            return False

        forecast_rate = self._rate_forecast_cache.get(symbol, rate)

        recent = history[-min(self._consecutive_periods, len(history)):]
        avg_recent = np.mean(recent)

        same_direction_count = sum(1 for r in recent if r * rate > 0)
        direction_ratio = same_direction_count / len(recent) if recent else 0

        avg_above = abs(avg_recent) >= self._funding_rate_threshold * 0.6
        current_above = abs(rate) >= self._funding_rate_threshold * 0.8
        forecast_above = abs(forecast_rate) >= self._funding_rate_threshold * 0.4

        if symbol in self._positions:
            return False

        return direction_ratio >= 0.6 and (avg_above or current_above) and forecast_above
