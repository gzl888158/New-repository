"""Mixin module for GridStrategy decomposition."""
import asyncio
import time
import numpy as np
from typing import Dict, Any, Optional, List
from loguru import logger



class IndicatorsMixin:
    """IndicatorsMixin — extracted from monolithic GridStrategy."""

    async def _update_indicators_loop(self):
        while True:
            for symbol in self._all_symbols:
                await self._update_atr(symbol)
                await self._update_volume_profile(symbol)
            await asyncio.sleep(300)

    # ── 卫生层-3: 缓存新鲜度检查 ──

    def _get_fresh_atr(self, symbol: str, default: float = 0.0) -> float:
        """获取 ATR 缓存值；过期或不存在时返回 default 并记录日志。"""
        ts = self._atr_cache_ts.get(symbol, 0)
        age = time.time() - ts if ts > 0 else float("inf")
        ttl = getattr(self, "_atr_cache_ttl", 600)
        if age > ttl:
            if ts > 0:
                logger.debug(
                    f"Hygiene-3: ATR cache STALE for {symbol} "
                    f"(age={age:.0f}s > ttl={ttl:.0f}s), using default={default}"
                )
            return default
        return self._atr_cache.get(symbol, default)


    async def _update_atr(self, symbol: str):
        # P0-24: limit 必须>=60，否则 len(closes)<50 时 EMA50 退化为最新收盘价，
        # trend_strength 变成 |EMA20-现价|/现价（非趋势强度），方向感知网格被误导
        klines = await self.okx_client.get_kline_async(symbol, "1H", limit=max(60, self._atr_period + 10))
        if len(klines) < self._atr_period + 1:
            return
        # P0-1: 记录K线新鲜度（1H bar=3600s），供开仓门控 fail-closed
        self._mark_market_data(symbol, klines, 3600)

        try:
            highs = np.array([float(kline[2]) for kline in klines])
            lows = np.array([float(kline[3]) for kline in klines])
            closes = np.array([float(kline[4]) for kline in klines])

            if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or \
               np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or \
               np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
                return

            tr_values = []
            for i in range(1, len(highs)):
                tr = max(highs[i] - lows[i],
                         abs(highs[i] - closes[i-1]),
                         abs(lows[i] - closes[i-1]))
                tr_values.append(tr)

            if not tr_values:
                return

            # P1-25: 改用 Wilder 平滑（与 donchian_breakout_strategy._wilder_adx 同口径）。
            # 原简单均值 SMA-ATR 与 Wilder-ATR 差 10-15%，导致 _get_effective_martingale_layers
            # 的 atr_ratio 阈值(0.02/0.03)与各模块 ATR 判断口径不一致。
            atr = tr_values[0]
            wilder_n = max(1, self._atr_period)
            for tr in tr_values[1:]:
                atr = (atr * (wilder_n - 1) + tr) / wilder_n

            if np.isnan(atr) or np.isinf(atr) or atr <= 0:
                return

            self._atr_cache[symbol] = atr
            self._atr_cache_ts[symbol] = time.time()  # 卫生层-3: 记录写入时间

            # 顺便计算EMA20/EMA50用于趋势方向过滤
            # P0-24 修复：原实现三重错误——(1) seed 用 closes[-1]（最新价）而非序列起点；
            # (2) limit=24 根K线导致 len(closes)>=50 永不成立，ema50 直接退化为最新收盘价；
            # (3) trend_strength 实际度量的是 |EMA20-现价|/现价 而非 EMA20-EMA50 趋势强度，
            #     阈值 0.005 极易误触发，方向感知网格(P32)与信号质量趋势分被系统性误导。
            # 修正：seed=closes[0]，从旧到新标准 EMA 递推；limit 已提升至 60 根保证 warmup。
            try:
                if len(closes) >= 50:
                    alpha20 = 2.0 / (20 + 1)
                    alpha50 = 2.0 / (50 + 1)
                    ema20 = float(closes[0])
                    ema50 = float(closes[0])
                    for c in closes:
                        ema20 = alpha20 * c + (1 - alpha20) * ema20
                        ema50 = alpha50 * c + (1 - alpha50) * ema50
                    # 趋势强度：|EMA20-EMA50|/EMA50
                    if ema50 > 0:
                        trend_strength = abs(ema20 - ema50) / ema50
                        # 趋势方向: 1=上涨, -1=下跌, 0=震荡
                        if trend_strength < 0.005:
                            trend_dir = 0
                        elif ema20 > ema50:
                            trend_dir = 1
                        else:
                            trend_dir = -1
                        self._trend_bias_cache[symbol] = {
                            "direction": trend_dir,
                            "strength": trend_strength,
                            "ema20": ema20,
                            "ema50": ema50,
                        }
                        self._trend_bias_cache_ts[symbol] = time.time()  # 卫生层-3
            except Exception:
                pass
        except (ValueError, IndexError):
            return


    def _get_fresh_trend_bias(self, symbol: str) -> Optional[Dict[str, Any]]:
        """获取 trend_bias 缓存值；过期或不存在时返回 None 并记录日志。"""
        ts = self._trend_bias_cache_ts.get(symbol, 0)
        age = time.time() - ts if ts > 0 else float("inf")
        ttl = getattr(self, "_trend_bias_cache_ttl", 300)
        if age > ttl:
            if ts > 0:
                logger.debug(
                    f"Hygiene-3: trend_bias cache STALE for {symbol} "
                    f"(age={age:.0f}s > ttl={ttl:.0f}s), rejecting"
                )
            return None
        return self._trend_bias_cache.get(symbol)


    async def _update_volume_profile(self, symbol: str):
        klines = await self.okx_client.get_kline_async(symbol, "1H", limit=self._volume_profile_period)
        if len(klines) < 20:
            return

        try:
            prices = np.array([float(kline[4]) for kline in klines])
            volumes = np.array([float(kline[5]) for kline in klines])

            if np.any(np.isnan(prices)) or np.any(np.isinf(prices)) or \
               np.any(np.isnan(volumes)) or np.any(np.isinf(volumes)) or \
               np.any(volumes < 0):
                return

            min_price = np.min(prices)
            max_price = np.max(prices)
            price_range = max_price - min_price

            if np.isnan(price_range) or np.isinf(price_range) or price_range == 0:
                return

            bins = 20
            bin_width = price_range / bins

            volume_by_bin = np.zeros(bins)
            price_by_bin = np.zeros(bins)

            for i in range(bins):
                lower = min_price + i * bin_width
                upper = min_price + (i + 1) * bin_width
                mask = (prices >= lower) & (prices < upper)
                if np.any(mask):
                    volume_by_bin[i] = np.sum(volumes[mask])
                    price_by_bin[i] = np.mean(prices[mask])

            max_volume_bin = np.argmax(volume_by_bin)

            total_volume = np.sum(volumes)
            if total_volume <= 0:
                return

            vwap_price = np.sum(prices * volumes) / total_volume

            if np.isnan(vwap_price) or np.isinf(vwap_price):
                vwap_price = np.mean(prices)

            poc_price = price_by_bin[max_volume_bin]
            if np.isnan(poc_price) or np.isinf(poc_price):
                poc_price = np.mean(prices)

            self._volume_profile_cache[symbol] = {
                "poc_price": poc_price,
                "vwap_price": vwap_price,
                "min_price": min_price,
                "max_price": max_price,
                "high_volume_zones": self._identify_high_volume_zones(bin_width, price_by_bin, volume_by_bin)
            }
        except (ValueError, IndexError):
            return


    def _identify_high_volume_zones(self, bin_width: float, price_by_bin: np.ndarray, volume_by_bin: np.ndarray) -> List[Dict[str, float]]:
        zones = []
        avg_volume = np.mean(volume_by_bin)
        threshold = avg_volume * 1.5

        in_zone = False
        zone_start = 0

        for i, volume in enumerate(volume_by_bin):
            if volume >= threshold and not in_zone:
                in_zone = True
                zone_start = price_by_bin[i] - bin_width / 2
            elif volume < threshold and in_zone:
                in_zone = False
                zones.append({
                    "start": zone_start,
                    "end": price_by_bin[i] + bin_width / 2
                })

        if in_zone:
            zones.append({
                "start": zone_start,
                "end": price_by_bin[-1] + bin_width / 2
            })

        return zones
