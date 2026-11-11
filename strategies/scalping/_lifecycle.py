"""ScalpingStrategy mixin — 启动/调度/行情缓存/交易所仓位校验/监控循环。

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

class ScalpingLifecycleMixin:
    """启动/调度/行情缓存/交易所仓位校验/监控循环。"""

    async def start(self):
        if not self._enabled:
            logger.info("Scalping strategy is disabled")
            return

        # P0-5: 初始化状态持久化（Redis 优先，JSON 兜底）
        self.init_state_persistence("scalping", self.redis_cache)
        # 恢复上次运行的状态（持仓、日内 PnL、回撤等）
        await self.load_state_async()
        # 启动周期性状态保存协程
        asyncio.create_task(self.periodic_save_loop())

        # P0-2: 启动时初始化日内权益基准（从 OKX 拉取实际权益）
        await self._init_daily_equity()

        logger.info("Starting Scalping Strategy")
        asyncio.create_task(self._schedule_loop())
        asyncio.create_task(self._monitor_loop())

    async def _schedule_loop(self):
        try:
            while True:
                now = datetime.now()
                hour = now.hour

                # 支持跨午夜时段（如 22:00-06:00）：start > end 时为跨午夜逻辑
                if self._run_hours_start <= self._run_hours_end:
                    is_within_hours = self._run_hours_start <= hour < self._run_hours_end
                else:
                    is_within_hours = hour >= self._run_hours_start or hour < self._run_hours_end

                if is_within_hours and not self._is_active:
                    logger.info("Scalping strategy activated")
                    self._is_active = True
                elif not is_within_hours and self._is_active:
                    logger.info("Scalping strategy deactivated (outside run hours)")
                    self._is_active = False
                    if self._force_close_outside_hours:
                        logger.info("force_close_outside_hours=true: closing all positions")
                        await self._close_all_positions()
                    else:
                        logger.info("force_close_outside_hours=false: positions left to natural exit (SL/TP)")

                await asyncio.sleep(300)  # R82: 3600→300
        except asyncio.CancelledError:
            logger.info("Scalping _schedule_loop cancelled")
            self._is_active = False
            # 取消时不关闭仓位，由外部控制

    async def _get_ticker_cached(self, symbol: str):
        now = datetime.now()
        if symbol in self._ticker_cache and (now - self._ticker_cache_time[symbol]).total_seconds() < 2:
            return self._ticker_cache[symbol]

        ticker = await self.okx_client.get_ticker_async(symbol)
        if ticker:
            self._ticker_cache[symbol] = ticker
            self._ticker_cache_time[symbol] = now

        return ticker

    async def _verify_exchange_position(self, symbol: str, direction: str) -> bool:
        """验证交易所是否实际持有该方向的持仓，用于防止幽灵仓位
        
        使用缓存机制，避免频繁调用get_positions API
        """
        now = time.time()
        cache_key = f"{symbol}:{direction}"
        if cache_key in self._position_verify_cache:
            cached_time, cached_result = self._position_verify_cache[cache_key]
            if now - cached_time < 1.5:  # 1.5秒缓存（缩短TTL防止幽灵仓位竞态）
                return cached_result

        try:
            positions = await self.okx_client.get_positions_async()
            found = False
            for pos_data in positions:
                pos = self.okx_client._parse_position(pos_data)
                if pos and pos.symbol == symbol and pos.side == direction and abs(pos.quantity) > 0:
                    found = True
                    break
            self._position_verify_cache[cache_key] = (now, found)
            return found
        except Exception as e:
            logger.error(f"Failed to verify exchange position for {symbol}: {e}")
            # 查询失败时保守处理：返回False，不冒51169风险
            return False

    def _invalidate_position_cache(self, symbol: str, direction: str = None):
        """平仓后立即失效缓存，防止幽灵仓位"""
        if direction:
            self._position_verify_cache.pop(f"{symbol}:{direction}", None)
        else:
            # 清除该symbol所有方向的缓存
            keys_to_remove = [k for k in self._position_verify_cache if k.startswith(f"{symbol}:")]
            for k in keys_to_remove:
                self._position_verify_cache.pop(k, None)

    async def verify_exchange_positions(self) -> Dict[str, Any]:
        """P22: 状态无漂移 - 校验本地self._positions与交易所真实仓位一致性
        
        每tick/每K线前由StrategyContainer调用，确保策略不依赖内存变量记仓位。
        检测到漂移时自动清理本地幽灵仓位记录。
        """
        corrections = []
        try:
            # 获取交易所真实仓位
            positions = None
            position_provider = getattr(self, "_position_provider", None)
            if position_provider:
                positions = position_provider()
            if not positions:
                positions = await self.okx_client.get_positions_async()

            if not positions:
                positions = []

            # 构建交易所仓位映射 {symbol: {direction: quantity}}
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

                direction = local_pos.get("direction", "")
                exchange_qty = exchange_positions.get(symbol, {}).get(direction, 0)

                if exchange_qty <= 0:
                    # 交易所不存在该仓位 → 幽灵仓位，清理
                    logger.warning(
                        f"P22: Ghost position detected in scalping: {symbol} {direction}, "
                        f"local status=open but exchange has no position. Cleaning up."
                    )
                    self._positions[symbol]["status"] = "closed"
                    self._positions[symbol]["close_reason"] = "ghost_position_cleaned"
                    self._positions[symbol]["pnl"] = local_pos.get("pnl", 0)
                    self._invalidate_position_cache(symbol, direction)
                    corrections.append({
                        "symbol": symbol,
                        "action": "ghost_cleaned",
                        "direction": direction,
                        "local_qty": local_pos.get("quantity", 0),
                    })

            # 清理超时未更新的"open"仓位（超过24小时无活动的视为幽灵）
            stale_threshold = time.time() - 86400
            for symbol, local_pos in list(self._positions.items()):
                if local_pos.get("status") == "open":
                    last_update = local_pos.get("last_update", 0)
                    if last_update < stale_threshold:
                        logger.warning(
                            f"P22: Stale position cleaned in scalping: {symbol}, "
                            f"last_update={last_update:.0f} ({time.time() - last_update:.0f}s ago)"
                        )
                        self._positions[symbol]["status"] = "closed"
                        self._positions[symbol]["close_reason"] = "stale_position_cleaned"
                        corrections.append({
                            "symbol": symbol,
                            "action": "stale_cleaned",
                            "age_seconds": time.time() - last_update,
                        })

            # ghost_close 专项 Phase 3: 成交回执丢失补偿 — 交易所已有仓位则反向物化 pending intent
            for symbol in list(self._pending_entries.keys()):
                entry = self._pending_entries[symbol]
                direction = entry.get("direction", "")
                exchange_qty = exchange_positions.get(symbol, {}).get(direction, 0)
                if exchange_qty > 0:
                    self._pending_entries.pop(symbol, None)
                    entry_price = entry.get("entry_price", 0)
                    self._positions[symbol] = {
                        "direction": direction,
                        "entry_price": entry_price,
                        "quantity": entry.get("quantity", exchange_qty),
                        "leverage": entry.get("leverage", 1),
                        "stop_loss": entry.get("stop_loss"),
                        "take_profit": entry.get("take_profit"),
                        "entry_time": datetime.now(),
                        "status": "open",
                        "peak_price": entry_price if direction == "long" else 0,
                        # 用 entry_price 作为 trough 初始值（有限值，避免 float('inf') 污染 JSON 持久化）；
                        # 多头 trough 作为 min 累加器，初始=入场价语义正确（最低价不会高于入场价）
                        "trough_price": entry_price,
                        "trailing_stop_initial": entry.get("stop_loss"),
                        "vwap_entry": entry.get("vwap_entry", entry_price),
                        "current_profit": 0.0,
                        "partial_closes": [],
                    }
                    logger.warning(
                        f"[ghost_close-P3] position materialized from exchange (fill callback lost): "
                        f"{symbol} {direction} qty={entry.get('quantity', exchange_qty)}"
                    )
                    corrections.append({
                        "symbol": symbol,
                        "action": "pending_compensated",
                        "direction": direction,
                    })

            # ghost_close 专项 Phase 2: 清理超时的 pending intent（限价单 TTL 后仍未成交）
            pending_ttl = self.config["strategies"]["scalping"].get("pending_ttl_seconds", 15)
            now_ts = time.time()
            for symbol in list(self._pending_entries.keys()):
                entry = self._pending_entries[symbol]
                if now_ts - entry.get("timestamp", 0) > pending_ttl:
                    logger.warning(
                        f"P22: Pending entry expired for {symbol} "
                        f"(age={now_ts - entry.get('timestamp', 0):.0f}s > {pending_ttl}s), dropping"
                    )
                    del self._pending_entries[symbol]
                    corrections.append({
                        "symbol": symbol,
                        "action": "pending_expired",
                    })
                    self._pending_timeout_cleaned += 1

            return {
                "drifted": len(corrections) > 0,
                "corrections": corrections,
                "exchange_positions": list(exchange_positions.keys()),
            }
        except Exception as e:
            logger.debug(f"P22: Scalping position verification error: {e}")
            return {"drifted": False, "corrections": [], "exchange_positions": []}

    async def _monitor_loop(self):
        _metrics_export_counter = 0
        try:
            while True:
                if not self._is_active:
                    await asyncio.sleep(10)
                    continue

                if not self._equity_initialized:
                    await asyncio.sleep(2)
                    continue

                self._check_daily_reset()

                # 定期清理过期缓存，防止内存泄漏
                now_ts = time.time()
                if now_ts - self._last_cache_cleanup > self._cache_cleanup_interval:
                    self._cleanup_stale_caches()

                now = datetime.now()
                if (now - self._last_kline_update).total_seconds() >= self._kline_update_interval:
                    await self._update_klines()
                    self._last_kline_update = now

                # CPU节流：仅在K线更新后重新计算指标，避免每0.5秒无效重算
                if self._indicators_dirty:
                    await self._calculate_indicators()
                    if self._adaptive_enabled:
                        await self._update_market_state()
                    self._indicators_dirty = False

                await self._scan_for_signals()
                await self._manage_positions()

                _metrics_export_counter += 1
                if _metrics_export_counter >= 60:
                    _metrics_export_counter = 0
                    self.export_metrics()

                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            logger.info("Scalping _monitor_loop cancelled")

    async def _update_klines(self):
        async def _fetch_symbol(symbol):
            if symbol not in self._last_klines:
                self._last_klines[symbol] = {}
            tasks = [self.okx_client.get_kline_async(symbol, tf, limit=120) for tf in ("1m", "5m", "15m")]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for tf, res in zip(("1m", "5m", "15m"), results):
                if isinstance(res, Exception):
                    continue
                if res and len(res) >= 2:
                    self._last_klines[symbol][tf] = res

        await asyncio.gather(*[_fetch_symbol(sym) for sym in self._scalping_symbols])
        self._indicators_dirty = True

    async def _calculate_indicators(self):
        for symbol in self._scalping_symbols:
            klines_1m = self._last_klines.get(symbol, {}).get("1m", [])
            klines_5m = self._last_klines.get(symbol, {}).get("5m", [])
            klines_15m = self._last_klines.get(symbol, {}).get("15m", [])

            if len(klines_1m) >= max(self._rsi_period, self._macd_slow, self._bb_period, self._atr_period) + 1:
                closes_1m = np.array([float(k[4]) for k in klines_1m])
                highs_1m = np.array([float(k[2]) for k in klines_1m])
                lows_1m = np.array([float(k[3]) for k in klines_1m])
                volumes_1m = np.array([float(k[5]) for k in klines_1m])

                rsi_1m = self._calculate_rsi(closes_1m)
                stoch_1m = self._calculate_stochastic(closes_1m)
                vwap_1m = self._calculate_vwap(klines_1m)
                volume_delta = self._calculate_volume_delta(klines_1m)
                macd, macd_signal, macd_hist = self._calculate_macd(closes_1m)
                bb_upper, bb_middle, bb_lower = self._calculate_bollinger_bands(closes_1m)
                atr_1m = self._calculate_atr(highs_1m, lows_1m, closes_1m)
                volume_spike = self._detect_volume_spike(volumes_1m)
                price_action_patterns = self._detect_price_action_patterns(klines_1m[:5])

                rsi_values = [self._calculate_rsi(closes_1m[i:i+self._rsi_period]) for i in range(len(closes_1m) - self._rsi_period + 1)]
                divergence = self._detect_rsi_divergence(klines_1m, rsi_values)
                trendline_break_long = self._detect_trendline_break(klines_1m, "long")
                trendline_break_short = self._detect_trendline_break(klines_1m, "short")
                volume_profile = self._check_volume_profile(klines_1m)

                self._momentum_cache[symbol] = {
                    "rsi_1m": rsi_1m,
                    "stoch_1m": stoch_1m,
                    "vwap_1m": vwap_1m,
                    "volume_delta": volume_delta,
                    "price_above_vwap": float(klines_1m[0][4]) > vwap_1m if klines_1m else False,
                    "macd": macd,
                    "macd_signal": macd_signal,
                    "macd_hist": macd_hist,
                    "bb_upper": bb_upper,
                    "bb_middle": bb_middle,
                    "bb_lower": bb_lower,
                    "atr_1m": atr_1m,
                    "volume_spike": volume_spike,
                    "price_action_patterns": price_action_patterns,
                    "divergence": divergence,
                    "trendline_break_long": trendline_break_long,
                    "trendline_break_short": trendline_break_short,
                    "support_zones": volume_profile["support_zones"],
                    "resistance_zones": volume_profile["resistance_zones"]
                }

            if len(klines_5m) >= max(self._rsi_period, self._macd_slow, self._bb_period) + 1:
                closes_5m = np.array([float(k[4]) for k in klines_5m])
                highs_5m = np.array([float(k[2]) for k in klines_5m])
                lows_5m = np.array([float(k[3]) for k in klines_5m])

                rsi_5m = self._calculate_rsi(closes_5m)
                macd_5m, macd_signal_5m, _ = self._calculate_macd(closes_5m)
                bb_upper_5m, bb_middle_5m, bb_lower_5m = self._calculate_bollinger_bands(closes_5m)
                atr_5m = self._calculate_atr(highs_5m, lows_5m, closes_5m)

                if symbol in self._momentum_cache:
                    self._momentum_cache[symbol]["rsi_5m"] = rsi_5m
                    self._momentum_cache[symbol]["macd_5m"] = macd_5m
                    self._momentum_cache[symbol]["macd_signal_5m"] = macd_signal_5m
                    self._momentum_cache[symbol]["bb_upper_5m"] = bb_upper_5m
                    self._momentum_cache[symbol]["bb_middle_5m"] = bb_middle_5m
                    self._momentum_cache[symbol]["bb_lower_5m"] = bb_lower_5m
                    self._momentum_cache[symbol]["atr_5m"] = atr_5m

            if len(klines_15m) >= self._rsi_period + 1:
                closes_15m = np.array([float(k[4]) for k in klines_15m])
                rsi_15m = self._calculate_rsi(closes_15m)

                if symbol in self._momentum_cache:
                    self._momentum_cache[symbol]["rsi_15m"] = rsi_15m

    async def _update_market_state(self):
        for symbol in self._scalping_symbols:
            klines_1m = self._last_klines.get(symbol, {}).get("1m", [])

            if len(klines_1m) >= self._market_state_lookback:
                prices = [float(k[4]) for k in klines_1m[-self._market_state_lookback:]]
                volumes = [float(k[5]) for k in klines_1m[-self._market_state_lookback:]]

                atr = self._get_atr(symbol)

                market_state = detect_market_state(prices, volumes, atr, self._market_state_lookback)
                self._market_state[symbol] = market_state

                adjusted_thresholds = adjust_signal_thresholds(self._base_thresholds, market_state)
                self._adjusted_thresholds[symbol] = adjusted_thresholds
