"""ScalpingStrategy mixin — 缓存清理/孤儿仓位恢复/仓位检查调度。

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

class ScalpingRecoveryMixin:
    """缓存清理/孤儿仓位恢复/仓位检查调度。"""

    def _cleanup_stale_caches(self):
        """定期清理过期缓存，防止内存泄漏
        
        清理目标：
        - _signal_cooldown: 超过10分钟的冷却记录
        - _position_verify_cache: 超过30秒的验证缓存
        - _ticker_cache / _ticker_cache_time: 超过60秒的ticker缓存
        - _volatility_lockout_until: 已过期的波动率锁仓记录
        - _positions: closed 状态超过30分钟的持仓记录
        """
        now = time.time()

        # 清理过期冷却记录（10分钟阈值）
        stale_cooldowns = []
        for symbol, cooldown_time in self._signal_cooldown.items():
            if (datetime.now() - cooldown_time).total_seconds() > 600:
                stale_cooldowns.append(symbol)
        for symbol in stale_cooldowns:
            self._signal_cooldown.pop(symbol, None)
        if stale_cooldowns:
            logger.debug(f"Scalping cache cleanup: removed {len(stale_cooldowns)} stale cooldowns")

        # 清理过期持仓验证缓存（30秒阈值）
        stale_verifies = []
        for cache_key, (cached_time, _) in self._position_verify_cache.items():
            if now - cached_time > 30:
                stale_verifies.append(cache_key)
        for key in stale_verifies:
            self._position_verify_cache.pop(key, None)

        # 清理过期ticker缓存（60秒阈值）
        stale_tickers = []
        for symbol, ticker_time in self._ticker_cache_time.items():
            if (datetime.now() - ticker_time).total_seconds() > 60:
                stale_tickers.append(symbol)
        for symbol in stale_tickers:
            self._ticker_cache.pop(symbol, None)
            self._ticker_cache_time.pop(symbol, None)

        # 清理过期波动率锁仓记录
        now_dt = datetime.now()
        stale_lockouts = [sym for sym, dt in self._volatility_lockout_until.items() if dt <= now_dt]
        for sym in stale_lockouts:
            self._volatility_lockout_until.pop(sym, None)

        # 清理已平仓记录（closed 状态超过30分钟的从 _positions 中移除，防止内存累积）
        stale_closed = []
        for sym, pos in self._positions.items():
            if pos.get("status") == "closed":
                close_time = pos.get("close_time")
                if isinstance(close_time, datetime) and (now_dt - close_time).total_seconds() > 1800:
                    stale_closed.append(sym)
        for sym in stale_closed:
            self._positions.pop(sym, None)

        total_cleaned = len(stale_cooldowns) + len(stale_verifies) + len(stale_tickers) + len(stale_lockouts) + len(stale_closed)
        if total_cleaned > 0:
            logger.debug(f"Scalping cache cleanup: {total_cleaned} stale entries removed "
                        f"(cooldowns={len(stale_cooldowns)}, verifies={len(stale_verifies)}, tickers={len(stale_tickers)}, "
                        f"lockouts={len(stale_lockouts)}, closed={len(stale_closed)})")

        self._last_cache_cleanup = now

    def _recover_orphan_positions(self):
        """从数据库恢复孤儿持仓：DB 中 open 但内存 self._positions 缺失的 scalping 持仓。

        场景：策略重启后内存状态丢失，但交易所仍持有真实仓位（DB open 记录未关闭）。
        若不物化，这些持仓将永远不被止损/超时检查，成为「僵尸仓」。

        物化后进入 _manage_positions 的止损/超时检查链：
        - _verify_exchange_position 会在 30s 内校验交易所是否仍持有该仓位，
          若交易所已无仓位则 2 次失败后 cleanup_position 关闭 DB 记录（自愈）。
        - 若交易所仍有仓位，则止损/超时逻辑正常接管。
        """
        if not self.sqlite_storage:
            return
        now_ts = time.time()
        if now_ts - self._orphan_recovery_last_ts < 60:
            return
        self._orphan_recovery_last_ts = now_ts

        try:
            open_records = self.sqlite_storage.get_all_open_records() or []
        except Exception as e:
            logger.warning(f"Scalping orphan recovery: failed to query open records: {e}")
            return

        recovered = 0
        for rec in open_records:
            try:
                if str(rec.get("strategy_name", "")).strip().lower() != "scalping":
                    continue
                symbol = rec.get("symbol", "")
                if not symbol:
                    continue
                # 已存在 open 持仓则跳过，避免覆盖内存中的实时状态
                if symbol in self._positions and self._positions[symbol].get("status") == "open":
                    continue

                # 归一化方向：side 可能存 long/short 或 buy/sell
                side = str(rec.get("side", "")).strip().lower()
                if side in ("long", "buy"):
                    direction = "long"
                elif side in ("short", "sell"):
                    direction = "short"
                else:
                    logger.debug(f"Scalping orphan recovery: unknown side '{side}' for {symbol}, skip")
                    continue

                entry_price = float(rec.get("filled_price") or rec.get("price") or 0)
                if entry_price <= 0:
                    logger.warning(f"Scalping orphan recovery: no entry price for {symbol}, skip")
                    continue
                quantity = float(rec.get("quantity", 0) or 0)
                if quantity <= 0:
                    logger.warning(f"Scalping orphan recovery: no quantity for {symbol}, skip")
                    continue

                entry_time = rec.get("create_time")
                if isinstance(entry_time, str):
                    try:
                        entry_time = datetime.fromisoformat(entry_time)
                    except (ValueError, TypeError):
                        entry_time = datetime.now()
                if not isinstance(entry_time, datetime):
                    entry_time = datetime.now()

                stop_loss = entry_price * (1 - self._stop_loss) if direction == "long" else entry_price * (1 + self._stop_loss)
                take_profit = entry_price * (1 + self._profit_target_min) if direction == "long" else entry_price * (1 - self._profit_target_min)

                self._positions[symbol] = {
                    "direction": direction,
                    "entry_price": entry_price,
                    "quantity": quantity,
                    "leverage": rec.get("leverage", 1) or 1,
                    "stop_loss": stop_loss,
                    "take_profit": take_profit,
                    "entry_time": entry_time,
                    "status": "open",
                    "peak_price": entry_price if direction == "long" else 0,
                    "trough_price": entry_price,
                    "trailing_stop_initial": stop_loss,
                    "vwap_entry": entry_price,
                    "current_profit": 0.0,
                    "partial_closes": [],
                    "_orphan_recovered": True,
                }
                recovered += 1
                logger.warning(
                    f"Scalping orphan recovered: {symbol} {direction} qty={quantity} "
                    f"entry={entry_price:.4f} held since {entry_time} (from DB open record)"
                )
            except Exception as e:
                logger.warning(f"Scalping orphan recovery: failed to recover record {rec.get('id', '?')}: {e}")

        if recovered:
            logger.warning(f"Scalping orphan recovery: materialized {recovered} orphan position(s) from DB")

    async def _run_position_check(self, symbol: str, check_fn, *args):
        """执行单个持仓检查；持仓已在上一检查中被平掉时安全跳过。

        修复反复出现的 KeyError：_manage_positions 对同一 symbol 依次调用多个
        _check_* 方法，前一个方法可能 _close_position/_close_partial 平仓并触发
        cleanup_position 删除 _positions[symbol]，后一个方法直接下标会抛 KeyError
        （历史 crash_log 多次出现 XRP/SOL/DOGE KeyError）。此处统一在调用前做存在性守卫。
        """
        if symbol not in self._positions:
            return
        await check_fn(symbol, *args)
