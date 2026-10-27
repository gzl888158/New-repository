"""Mixin module for GridStrategy decomposition."""
import asyncio
import time
import numpy as np
from datetime import datetime
from loguru import logger



class RebalanceMixin:
    """RebalanceMixin — extracted from monolithic GridStrategy."""

    async def _multi_symbol_rebalance_loop(self):
        """多币种重新平衡循环"""
        while True:
            try:
                now = datetime.now()
                if self._last_rebalance_time and \
                   (now - self._last_rebalance_time).total_seconds() < self._rebalance_interval:
                    await asyncio.sleep(60)
                    continue

                await self._update_symbol_activity()
                await self._rebalance_grid_resources()
                self._last_rebalance_time = now
            except Exception as e:
                logger.error(f"Multi-symbol rebalance error: {e}")
            await asyncio.sleep(60)


    async def _update_symbol_activity(self):
        """更新币种活跃度"""
        for symbol in self._all_symbols:
            try:
                trade_count = len(self._trade_history.get(symbol, []))
                grid_utilization = 0
                grids = self._grids.get(symbol, [])
                if grids:
                    filled = sum(1 for g in grids if g["filled"])
                    grid_utilization = filled / len(grids)

                atr = self._get_fresh_atr(symbol, 0)
                ticker = await self.okx_client.get_ticker_async(symbol)
                current_price = float(ticker["last"]) if ticker else 0

                volatility = atr / current_price if current_price > 0 and atr > 0 else 0

                perf = self._grid_performance.get(symbol, {})
                win_rate = perf.get("win_rate", 0.5)

                activity_score = (
                    trade_count * 0.3 +
                    grid_utilization * 0.3 +
                    volatility * 10 * 0.2 +
                    win_rate * 0.2
                )

                self._symbol_activity[symbol] = {
                    "trade_count": trade_count,
                    "grid_utilization": grid_utilization,
                    "volatility": volatility,
                    "win_rate": win_rate,
                    "activity_score": activity_score,
                    "last_updated": datetime.now().isoformat()
                }
            except Exception as e:
                logger.debug(f"Error updating activity for {symbol}: {e}")


    async def _rebalance_grid_resources(self):
        """重新平衡网格资源：根据活跃度调整各币种网格密度"""
        if not self._multi_symbol_scheduling or not self._symbol_activity:
            return

        try:
            activity_scores = {
                s: a.get("activity_score", 0.5)
                for s, a in self._symbol_activity.items()
            }

            if not activity_scores:
                return

            max_score = max(activity_scores.values()) if activity_scores else 1
            if max_score <= 0:
                return

            for symbol in self._all_symbols:
                if self._trend_mode.get(symbol, False):
                    continue

                score = activity_scores.get(symbol, 0.5)
                normalized_score = score / max_score

                current_grids = self._grids.get(symbol, [])
                if not current_grids:
                    continue

                current_count = len(current_grids)

                if normalized_score > 0.7:
                    target_count = min(self._grid_count_max, current_count + 2)
                elif normalized_score < 0.3:
                    target_count = max(self._grid_count_min, current_count - 2)
                else:
                    target_count = current_count

                if target_count != current_count and target_count >= 3:
                    logger.info(f"Rebalancing grids for {symbol}: {current_count} -> {target_count} (score: {normalized_score:.2f})")
                    await self._adjust_grid_count(symbol, target_count)
        except Exception as e:
            logger.error(f"Error rebalancing grid resources: {e}")


    async def _check_volatility_adjust(self, symbol: str):
        # P23: 添加冷却时间，防止同一币种频繁调整网格（减少CPU和API消耗）
        now = time.time()
        last_adjust = self._last_vol_adjust_ts.get(symbol, 0)
        if now - last_adjust < self._vol_adjust_cooldown:
            return

        # P23: 使用异步kline接口，避免阻塞事件循环
        klines = await self.okx_client.get_kline_async(symbol, "1H", limit=24)
        if len(klines) < 24:
            return

        self._last_vol_adjust_ts[symbol] = now

        prices = np.array([float(kline[4]) for kline in klines])
        volatility = np.std(prices) / np.mean(prices)

        if volatility > self._volatility_threshold * 2.0:
            logger.info(f"Extreme volatility detected for {symbol}: {volatility:.2%}, entering extreme mode")
            await self._enter_extreme_volatility_mode(symbol, volatility)
        elif volatility > self._volatility_threshold:
            logger.debug(f"High volatility detected for {symbol}: {volatility:.2%}, expanding grid")
            await self._expand_grid(symbol, volatility)
        elif volatility < self._volatility_threshold * 0.5:
            logger.debug(f"Low volatility detected for {symbol}: {volatility:.2%}, contracting grid")
            await self._contract_grid(symbol, volatility=volatility)


    async def _enter_extreme_volatility_mode(self, symbol: str, volatility: float):
        # P0-3: 极端波动改为暂停而非主动开仓
        # 原逻辑会在极端波动时主动开仓追多/追空，小账户极易爆仓
        # 新逻辑：仅记录警告，暂停该 symbol 网格交易 30 分钟
        # 已有网格持仓保持不变，由 _check_stop_loss_orders 与止损单保护
        pause_seconds = 300  # R63: 600→300s (5分钟)
        self._extreme_vol_until[symbol] = time.time() + pause_seconds
        logger.warning(
            f"Extreme volatility detected for {symbol}: {volatility:.2%}. "
            f"Pausing grid trading for {pause_seconds/60:.0f} minutes. "
            f"Existing positions remain protected by stop-loss orders."
        )


