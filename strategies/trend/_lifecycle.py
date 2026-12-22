"""TrendStrategy mixin — 启动/仓位同步/状态持久化/监控与指标刷新循环。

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


class TrendLifecycleMixin:
    """启动/仓位同步/状态持久化/监控与指标刷新循环。"""

    async def start(self):
        if not self._enabled:
            logger.info("Trend strategy is disabled")
            return

        logger.info("Starting Trend Strategy")
        # P0-4: 启动时尝试恢复持久化状态（失败不阻塞启动）
        try:
            await self.load_state_async()
        except Exception as e:
            logger.warning(f"Trend state load failed, starting fresh: {e}")

        # P7-1: 启动后同步交易所实际持仓，清理不在交易所的幽灵仓位
        await self._sync_positions_with_exchange()

        asyncio.create_task(self._monitor_loop())
        # P0-4: 启动周期性状态保存协程
        asyncio.create_task(self.periodic_save_loop())

    async def _release_cooldown_if_unsubmitted(self, symbol: str, clordid: str) -> bool:
        """r217：pending过期后仅在交易所明确无单/终端未成交时释放冷却，查询失败保持原冷却。"""
        maker = getattr(self.okx_client, "_make_request", None)
        if not clordid or not callable(maker):
            return False
        try:
            raw = await asyncio.to_thread(
                maker, "GET", f"/api/v5/trade/order?instId={symbol}&clOrdId={clordid}")
        except Exception:
            return False
        if not isinstance(raw, dict):
            return False
        code = str(raw.get("code", ""))
        if code == "51603":
            return True
        if code != "0":
            return False
        data = raw.get("data") or []
        if not data or not isinstance(data[0], dict):
            return False
        return str(data[0].get("state", "")).lower() in {
            "canceled", "mmp_canceled", "rejected", "failed"}

    async def _sync_positions_with_exchange(self):
        """P7-1: 同步交易所实际持仓，清理已不存在的恢复仓位"""
        if not self._position_state and not self._pending_entries:
            return
        try:
            positions = await self.okx_client.get_positions_async()
            # 空列表 = 交易所当前无持仓（合法响应），不可与"抓取失败"混为一谈；
            # 否则交易所净敞口为 0 时，本地幽灵仓位永远无法被清理。
            if positions is None:
                logger.warning("Trend _sync_positions_with_exchange: failed to fetch positions")
                return

            exchange_positions: Dict[str, Dict[str, float]] = {}
            for pos in positions:
                sym = pos.get("instId", "")
                side = pos.get("posSide", "")
                qty = abs(float(pos.get("pos", 0) or 0))
                if sym and side and qty > 0:
                    exchange_positions.setdefault(sym, {})[side] = qty
            exchange_symbols = set(exchange_positions.keys())

            # #234: 读执行器平仓拒绝事件，交易所仍报仓但执行器连续无法平仓的
            # 幽灵仓（量太小被取整为0）强制清理，终结无限重试循环。
            force_remove_symbols = self._consume_close_reject_events(threshold=3)
            exchange_symbols -= force_remove_symbols

            stale = []
            for sym in list(self._position_state.keys()):
                if self._position_state[sym].get("status") == "open" and sym not in exchange_symbols:
                    stale.append(sym)
                    del self._position_state[sym]
                    # 清理相关状态
                    self._last_signal_time.pop(sym, None)
                    self._volatility_lockout_until.pop(sym, None)
                    self._position_entry_times.pop(sym, None)

            if stale:
                logger.info(f"Trend _sync_positions_with_exchange: removed {len(stale)} stale positions: {stale}")
                open_count = sum(1 for ps in self._position_state.values() if ps.get("status") == "open")
                logger.info(f"Trend active positions after sync: {open_count} (max={self._max_concurrent_positions})")

            # ghost_close 专项 Phase 4: 成交回执丢失补偿 — 交易所已有仓位则反向物化 pending intent
            for sym in list(self._pending_entries.keys()):
                entry = self._pending_entries[sym]
                direction = entry.get("position", {}).get("direction", "")
                if exchange_positions.get(sym, {}).get(direction, 0) > 0:
                    pos = self._pending_entries.pop(sym).get("position", {})
                    self._position_state[sym] = pos
                    self._position_entry_times[sym] = pos.get("entry_time")
                    logger.warning(
                        f"[ghost_close-P4] trend position materialized from exchange (fill lost): {sym} {direction}"
                    )

            # ghost_close 专项 Phase 4: 清理超时的 pending intent
            pending_ttl = self.config["strategies"]["trend"].get("pending_ttl_seconds", 15)
            now_ts = time.time()
            for sym in list(self._pending_entries.keys()):
                entry = self._pending_entries[sym]
                if now_ts - entry.get("timestamp", 0) > pending_ttl:
                    release = await self._release_cooldown_if_unsubmitted(
                        sym, str(entry.get("clOrdId") or ""))
                    del self._pending_entries[sym]
                    logger.warning(f"[ghost_close-P4] trend pending expired: {sym}")
                    self._pending_timeout_cleaned += 1
                    if release:
                        # 未被受理/终端未成交：60分钟冷却缩短为可配置的失败退避(默认5分钟)。
                        trend_cfg = (self.config.get("strategies", {}) or {}).get("trend", {}) or {}
                        backoff = max(0.0, float(trend_cfg.get("rejected_signal_backoff_seconds", 300.0)))
                        self._last_signal_time[sym] = datetime.now() - timedelta(seconds=max(0.0, 3600.0 - backoff))
                        logger.info(f"[r217] released unsubmitted trend cooldown: {sym} backoff={backoff:.0f}s")
        except Exception as e:
            logger.warning(f"Trend _sync_positions_with_exchange failed: {e}")

    def _consume_close_reject_events(self, threshold: int = 3) -> set:
        """#234: 读 data/close_reject_events.jsonl，返回连续拒绝次数 >= threshold 的 symbol 集合。

        读后截断文件，避免重复计数。TrendLifecycleMixin 专属版本，策略名硬编码为 "trend"。
        """
        import json
        from pathlib import Path
        from collections import Counter
        path = Path("data/close_reject_events.jsonl")
        if not path.exists():
            return set()
        try:
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            if not lines:
                return set()
            counter = Counter()
            for line in lines:
                try:
                    event = json.loads(line)
                    sym = event.get("symbol", "")
                    strat = event.get("strategy", "")
                    if sym and strat == "trend":
                        counter[sym] += 1
                except (json.JSONDecodeError, KeyError):
                    continue
            try:
                path.write_text("", encoding="utf-8")
            except Exception:
                pass
            return {sym for sym, cnt in counter.items() if cnt >= threshold}
        except Exception as e:
            logger.debug(f"Trend _consume_close_reject_events error: {e}")
            return set()

    # P0-4: 状态持久化 - 收集/恢复
    def collect_persistent_state(self) -> Dict[str, Any]:
        """收集需要持久化的状态。"""
        return {
            "_position_state": self._position_state,
            "_last_signal_time": self._last_signal_time,
            "_volatility_lockout_until": self._volatility_lockout_until,
            "_position_entry_times": self._position_entry_times,
            "_trend_performance": self._trend_performance,
        }

    def restore_persistent_state(self, state: Dict[str, Any]):
        """从持久化数据恢复状态。"""
        # 恢复 _position_state，并解析 entry_time 字段（JSON 序列化为字符串）
        raw_pos_state = state.get("_position_state", {}) or {}
        self._position_state = {}
        for sym, ps in raw_pos_state.items():
            if not isinstance(ps, dict):
                continue
            entry_time = ps.get("entry_time")
            if isinstance(entry_time, str):
                try:
                    ps["entry_time"] = datetime.fromisoformat(entry_time)
                except (ValueError, TypeError):
                    try:
                        ps["entry_time"] = datetime.strptime(entry_time, "%Y-%m-%d %H:%M:%S.%f")
                    except (ValueError, TypeError):
                        ps["entry_time"] = datetime.now()
            self._position_state[sym] = ps

        # 恢复 _last_signal_time（Dict[str, datetime]）
        raw_last_signal = state.get("_last_signal_time", {}) or {}
        self._last_signal_time = {}
        for sym, ts in raw_last_signal.items():
            if isinstance(ts, datetime):
                self._last_signal_time[sym] = ts
            elif isinstance(ts, str):
                try:
                    self._last_signal_time[sym] = datetime.fromisoformat(ts)
                except (ValueError, TypeError):
                    try:
                        self._last_signal_time[sym] = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f")
                    except (ValueError, TypeError):
                        pass

        # 恢复 _volatility_lockout_until
        raw_lockout = state.get("_volatility_lockout_until", {}) or {}
        self._volatility_lockout_until = {}
        for sym, ts in raw_lockout.items():
            if isinstance(ts, datetime):
                self._volatility_lockout_until[sym] = ts
            elif isinstance(ts, str):
                try:
                    self._volatility_lockout_until[sym] = datetime.fromisoformat(ts)
                except (ValueError, TypeError):
                    pass

        # 恢复 _position_entry_times
        raw_entry_times = state.get("_position_entry_times", {}) or {}
        self._position_entry_times = {}
        for sym, ts in raw_entry_times.items():
            if isinstance(ts, datetime):
                self._position_entry_times[sym] = ts
            elif isinstance(ts, str):
                try:
                    self._position_entry_times[sym] = datetime.fromisoformat(ts)
                except (ValueError, TypeError):
                    pass

        # P33: 恢复趋势性能追踪（兼容旧数据缺失字段）
        raw_perf = state.get("_trend_performance") or {}
        if isinstance(raw_perf, dict):
            default_perf = {
                "wins": 0, "losses": 0, "total_pnl": 0, "count": 0,
                "pnl_list": [], "total_profit": 0, "total_loss": 0,
                "consecutive_wins": 0, "consecutive_losses": 0,
                "peak_equity": 0, "max_drawdown": 0,
            }
            for k, v in default_perf.items():
                raw_perf.setdefault(k, v)
            self._trend_performance = raw_perf

        logger.info(
            f"Trend state restored: {len(self._position_state)} positions, "
            f"{len(self._last_signal_time)} signal times, "
            f"{len(self._volatility_lockout_until)} lockouts, "
            f"{len(self._position_entry_times)} entry times"
        )

    async def _monitor_loop(self):
        while True:
            try:
                await self._update_indicators()
                if self._adaptive_enabled:
                    await self._update_market_state()
                await self._check_trend_signals()
                await self._manage_positions()

                # 每小时清理一次 _last_signal_time 中已不在监控范围内的symbol
                now = datetime.now()
                if (now - self._last_cleanup_time).total_seconds() >= 3600:
                    stale = [s for s in self._last_signal_time if s not in self._all_symbols]
                    for s in stale:
                        del self._last_signal_time[s]
                    if stale:
                        logger.debug(f"Cleaned up {len(stale)} stale entries from _last_signal_time")
                    self._last_cleanup_time = now

                # P7-1: 定期同步交易所持仓，清理幽灵仓位
                # #234: 移除超限守卫——原逻辑仅在 open_count > max 时同步，
                # 导致正常持仓下幽灵仓永远不被清理，平仓信号每小时被拒一次无终止态。
                # 现在无条件按 sync_interval 周期同步（300s 或 30s），ghost 仓最多存活一个周期。
                sync_interval = 30 if self._pending_entries else 300
                if (now - self._last_exchange_sync_time).total_seconds() >= sync_interval:
                    self._last_exchange_sync_time = now
                    await self._sync_positions_with_exchange()
                    open_count = sum(1 for ps in self._position_state.values() if ps.get("status") == "open")
                    if open_count > self._max_concurrent_positions:
                        logger.warning(
                            f"Trend position count ({open_count}) still exceeds max "
                            f"({self._max_concurrent_positions}) after sync - "
                            f"positions exist on exchange but exceed limit"
                        )

                await asyncio.sleep(60)
            except asyncio.CancelledError:
                logger.info("Trend _monitor_loop cancelled")
                raise
            except Exception as e:
                # 单点异常（脏数据/接口异常）不得终止监控循环，记录后继续
                logger.error(f"Trend _monitor_loop error: {e}", exc_info=True)
                await asyncio.sleep(60)

    async def _update_indicators(self):
        async def _fetch_symbol(symbol):
            if symbol not in self._indicator_cache:
                self._indicator_cache[symbol] = {}
            for period in self._confirmation_periods:
                try:
                    klines = await self.okx_client.get_kline_async(symbol, period, limit=120)
                    if len(klines) >= 50:
                        self._indicator_cache[symbol][period.upper()] = self._calculate_all_indicators(klines, symbol)  # 键大写规范化：读取方用"1H"/"4H"，小写写入会令 ADX 读空恒 0
                except Exception as e:
                    logger.debug(f"Trend _update_indicators failed for {symbol} {period}: {e}")

        await asyncio.gather(*[_fetch_symbol(sym) for sym in self._all_symbols])

    async def _update_market_state(self):
        async def _fetch_state(symbol):
            try:
                klines = await self.okx_client.get_kline_async(symbol, "1H", limit=self._market_state_lookback + 10)
                if len(klines) >= self._market_state_lookback:
                    klines = sorted(klines, key=lambda k: int(k[0]))
                    prices = [float(k[4]) for k in klines[-self._market_state_lookback:]]
                    volumes = [float(k[5]) for k in klines[-self._market_state_lookback:]]
                    atr = self._indicator_cache.get(symbol, {}).get("1H", {}).get("atr", 0)
                    market_state = detect_market_state(prices, volumes, atr, self._market_state_lookback)
                    self._market_state[symbol] = market_state
            except Exception as e:
                logger.debug(f"Trend _update_market_state failed for {symbol}: {e}")

        await asyncio.gather(*[_fetch_state(sym) for sym in self._all_symbols])
