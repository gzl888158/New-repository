"""ScalpingStrategy mixin — 平仓执行/成交回执/健康检查/状态持久化。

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

class ScalpingReportingMixin:
    """平仓执行/成交回执/健康检查/状态持久化。"""

    def _calculate_max_loss_price(self, entry_price: float, direction: str, quantity: float, max_loss_usdt: float) -> float:
        """根据单笔最大亏损USDT反算止损价格"""
        try:
            if quantity <= 0 or entry_price <= 0 or max_loss_usdt <= 0:
                return 0
            # max_loss_usdt = |price - entry_price| * quantity
            # => |price - entry_price| = max_loss_usdt / quantity
            loss_per_unit = max_loss_usdt / quantity
            if direction == "long":
                return entry_price - loss_per_unit
            else:
                return entry_price + loss_per_unit
        except Exception:
            return 0

    async def _close_position(self, symbol: str, reason: str):
        state = self._positions.get(symbol)
        if not state:
            return

        # 验证交易所实际持仓，防止幽灵仓位
        if not await self._verify_exchange_position(symbol, state["direction"]):
            logger.warning(f"Scalping ghost position detected for {symbol}, cleaning up internal state")
            self.cleanup_position(symbol, "scalping")
            return

        ticker = await self._get_ticker_cached(symbol)
        if not ticker:
            return

        price = float(ticker["last"])
        direction = state["direction"]
        close_direction = "sell" if direction == "long" else "buy"

        pnl = (price - state["entry_price"]) / state["entry_price"] if direction == "long" else (state["entry_price"] - price) / state["entry_price"]
        pnl_usdt = pnl * state["quantity"] * state["entry_price"]

        signal = Signal(
            symbol=symbol,
            strategy_name="scalping",
            signal_type=f"scalping_close_{reason}",
            direction=close_direction,
            price=price,
            quantity=state["quantity"],
            leverage=state["leverage"],
            confidence=0.9,
            timestamp=datetime.now()
        )

        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
                "exit_reason": reason,
                "direction": signal.direction,
                "price": signal.price,
                "quantity": signal.quantity,
                "leverage": signal.leverage,
                "stop_loss": None,
                "take_profit": None,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat()
            }
        })

        state["status"] = "closed"
        state["close_price"] = price
        state["close_time"] = datetime.now()
        state["pnl"] = pnl
        state["pnl_usdt"] = pnl_usdt

        self._update_daily_pnl(pnl_usdt)
        self._update_signal_performance(self._position_signal_type.get(symbol, "momentum"), pnl_usdt)

        # 企业级增强：出场埋点（按出场原因分类统计 + PnL 指标）
        self._record_metric("scalping_position_closed_total", 1.0,
                            {"reason": reason, "symbol": symbol, "direction": direction})
        self._record_metric("scalping_position_pnl", pnl_usdt,
                            {"reason": reason, "symbol": symbol})

        # 平仓后立即失效缓存，防止后续操作误判为幽灵仓位
        self._invalidate_position_cache(symbol, direction)

        logger.info(f"Scalping closed: {symbol}, reason: {reason}, price: {price:.4f}, PnL: {pnl_usdt:.2f} USDT ({pnl:.2%})")

    async def _close_all_positions(self):
        for symbol in list(self._positions.keys()):
            await self._close_position(symbol, "scheduled")

    def cleanup_position(self, symbol: str, strategy_name: str = ""):
        """清理指定symbol的持仓状态（用于订单执行失败时的状态同步）
        
        P5增强：同步清理数据库记录，防止幽灵仓位反复出现
        """
        # ghost_close 专项 Phase 2: 同步清理 pending intent，避免订单失败后阻塞 symbol
        self._pending_entries.pop(symbol, None)

        if symbol in self._positions:
            direction = self._positions[symbol].get("direction", "")
            del self._positions[symbol]
            logger.info(f"Scalping cleaned up ghost position for {symbol}")

            # P5: 同步清理数据库中的开仓记录
            try:
                if hasattr(self, 'sqlite_storage') and self.sqlite_storage:
                    # 将该symbol的开仓记录标记为已关闭
                    self.sqlite_storage.close_open_record(symbol, "scalping")
            except Exception as e:
                logger.debug(f"Failed to close DB record for ghost position {symbol}: {e}")

            # P5: 同步清理trade_journal
            try:
                if hasattr(self, 'trade_journal') and self.trade_journal:
                    self.trade_journal.mark_position_closed(symbol, "scalping", reason="ghost_close")
            except Exception as e:
                logger.debug(f"Failed to sync trade_journal for ghost position {symbol}: {e}")

            # P5: 失效缓存
            if direction:
                self._invalidate_position_cache(symbol, direction)

    def on_order_filled(self, fill_payload: Dict[str, Any]):
        """成交回执回调（ghost_close 专项 Phase 2）：匹配 pending intent 并物化仓位。

        仅处理 scalping 开仓成交；按 clOrdId 精确匹配，symbol 作为兜底（剥头皮单币种单仓）。
        """
        try:
            strategy_name = fill_payload.get("strategy_name", "")
            if strategy_name != "scalping":
                return
            if not self._use_fill_driven_position:
                return

            symbol = fill_payload.get("symbol", "")
            clordid = fill_payload.get("clOrdId", "")
            try:
                filled_qty = float(fill_payload.get("filled_qty", 0) or 0)
            except (TypeError, ValueError):
                filled_qty = 0.0
            try:
                avg_price = float(fill_payload.get("avg_price", 0) or 0)
            except (TypeError, ValueError):
                avg_price = 0.0

            pending = self._pending_entries.pop(symbol, None)
            if pending is None:
                return

            # clOrdId 精确匹配；不匹配则说明是旧单/其他信号，恢复 pending
            if clordid and pending.get("clOrdId") and clordid != pending.get("clOrdId"):
                self._pending_entries[symbol] = pending
                return

            direction = pending.get("direction", fill_payload.get("direction", ""))
            qty = filled_qty if filled_qty > 0 else pending.get("quantity", 0)
            entry_price = avg_price if avg_price > 0 else pending.get("entry_price", 0)

            self._positions[symbol] = {
                "direction": direction,
                "entry_price": entry_price,
                "quantity": qty,
                "leverage": pending.get("leverage", 1),
                "stop_loss": pending.get("stop_loss"),
                "take_profit": pending.get("take_profit"),
                "entry_time": datetime.now(),
                "status": "open",
                "peak_price": entry_price if direction == "long" else 0,
                "trough_price": entry_price,
                "trailing_stop_initial": pending.get("stop_loss"),
                "vwap_entry": pending.get("vwap_entry", entry_price),
                "current_profit": 0.0,
                "partial_closes": [],
            }
            logger.info(
                f"[ghost_close-P2] position materialized: {symbol} {direction} "
                f"qty={qty} avg_px={entry_price} clOrdId={clordid}"
            )
            self._fill_callback_hits += 1

            # P32: 日内交易计数——成交后才递增，避免信号空烧额度
            today = datetime.now().date()
            if self._daily_trade_reset_date != today:
                self._daily_trade_count = 0
                self._daily_trade_reset_date = today
            with self._daily_trade_lock:
                self._daily_trade_count += 1
                current_count = self._daily_trade_count
            logger.info(
                f"P32: Scalping fill counted {symbol} {direction} "
                f"(daily: {current_count}/"
                f"{self._max_daily_trades if self._max_daily_trades > 0 else '∞'})"
            )
        except Exception as e:
            logger.warning(f"on_order_filled error for scalping: {e}")

    def get_health(self) -> Dict[str, Any]:
        """企业级健康状态：暴露自适应参数与过滤埋点统计。"""
        open_positions = sum(1 for p in self._positions.values() if p["status"] == "open")
        return {
            "strategy": "scalping",
            "is_active": self._is_active,
            "open_positions": open_positions,
            "adaptive_enabled": self._adaptive_enabled,
            "min_signal_quality": self._min_signal_quality,
            "dynamic_min_quality": self._dynamic_min_quality(),
            "risk_lock_quality_boost": self._risk_lock_quality_boost,
            "filter_stats": dict(self._filter_stats),
            "daily_pnl": self._daily_pnl,
            "current_drawdown": self._current_drawdown,
        }

    def export_metrics(self):
        """周期性导出聚合指标到 MetricsPipeline（每30秒由 _monitor_loop 调用）。"""
        try:
            open_positions = sum(1 for p in self._positions.values() if p["status"] == "open")
            pending_count = len(self._pending_entries)

            self._record_metric("scalping_open_positions", float(open_positions))
            self._record_metric("scalping_daily_pnl", self._daily_pnl)
            self._record_metric("scalping_current_drawdown", self._current_drawdown)
            self._record_metric("scalping_pending_entries", float(pending_count))
            self._record_metric("scalping_fill_callback_hits", float(self._fill_callback_hits))
            self._record_metric("scalping_dynamic_min_quality", self._dynamic_min_quality())
        except Exception as e:
            logger.debug(f"Scalping export_metrics failed: {e}")

    def get_stats(self) -> Dict[str, Any]:
        open_positions = sum(1 for p in self._positions.values() if p["status"] == "open")
        closed_positions = sum(1 for p in self._positions.values() if p["status"] == "closed")

        total_pnl = sum(p.get("pnl_usdt", 0) for p in self._positions.values() if p["status"] == "closed")
        win_count = sum(1 for p in self._positions.values() if p["status"] == "closed" and p.get("pnl", 0) > 0)
        loss_count = sum(1 for p in self._positions.values() if p["status"] == "closed" and p.get("pnl", 0) <= 0)

        win_rate = win_count / (win_count + loss_count) if (win_count + loss_count) > 0 else 0

        winning_pnl = sum(p.get("pnl_usdt", 0) for p in self._positions.values() if p["status"] == "closed" and p.get("pnl", 0) > 0)
        losing_pnl = sum(p.get("pnl_usdt", 0) for p in self._positions.values() if p["status"] == "closed" and p.get("pnl", 0) <= 0)

        avg_win = winning_pnl / win_count if win_count > 0 else 0
        avg_loss = abs(losing_pnl) / loss_count if loss_count > 0 else 0
        # 无亏损时盈亏比无数学意义，用 None 表示「不适用」，避免 float('inf') 污染 JSON 输出
        profit_factor = avg_win / avg_loss if avg_loss > 0 else None

        active_symbols = [s for s in self._scalping_symbols if s in self._momentum_cache]

        return {
            "strategy": "scalping",
            "is_active": self._is_active,
            "open_positions": open_positions,
            "closed_positions": closed_positions,
            "total_pnl": total_pnl,
            "win_count": win_count,
            "loss_count": loss_count,
            "win_rate": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_factor": profit_factor,
            "monitored_symbols": len(active_symbols),
            "daily_pnl": self._daily_pnl,
            "current_drawdown": self._current_drawdown,
            "pending_entry_count": len(self._pending_entries),
            "fill_callback_hits": self._fill_callback_hits,
            "pending_timeout_cleaned": self._pending_timeout_cleaned,
            "ghost_close_count": sum(1 for p in self._positions.values() if p.get("close_reason") == "ghost_position_cleaned"),
        }

    # ===== P0-5: 状态持久化 =====

    def collect_persistent_state(self) -> Dict[str, Any]:
        """收集需要持久化的策略状态（持仓 + 日内 PnL 基准 + 回撤）。"""
        # 将 volatility_lockout_until 的 datetime 值序列化为字符串
        lockout_serialized = {}
        for sym, dt in self._volatility_lockout_until.items():
            lockout_serialized[sym] = dt.isoformat()
        return {
            "positions": self._positions,
            "daily_pnl": self._daily_pnl,
            "daily_start_equity": self._daily_start_equity,
            "max_daily_equity": self._max_daily_equity,
            "current_drawdown": self._current_drawdown,
            "daily_reset_date": self._daily_reset_date.isoformat() if self._daily_reset_date else None,
            "signal_type_performance": self._signal_type_performance,
            "position_signal_type": self._position_signal_type,
            "volatility_lockout_until": lockout_serialized,
        }

    def restore_persistent_state(self, state: Dict[str, Any]):
        """从持久化数据恢复策略状态。"""
        try:
            if "positions" in state and isinstance(state["positions"], dict):
                # 仅恢复仍处于 open 状态的持仓，closed 持仓无意义
                restored = {}
                for sym, pos in state["positions"].items():
                    if isinstance(pos, dict) and pos.get("status") == "open":
                        # 还原 datetime 字段（JSON 序列化时变为字符串）
                        # 注意：peak_price/trough_price 是价格（float），不是时间，不应在此解析
                        for key in ("entry_time", "close_time"):
                            if key in pos and isinstance(pos[key], str):
                                try:
                                    pos[key] = datetime.fromisoformat(pos[key])
                                except (ValueError, TypeError):
                                    pass
                        restored[sym] = pos
                self._positions = restored
                logger.info(f"Scalping restored {len(restored)} open positions")

            self._daily_pnl = float(state.get("daily_pnl", 0.0))
            self._daily_start_equity = float(state.get("daily_start_equity", 0.0))
            self._max_daily_equity = float(state.get("max_daily_equity", 0.0))
            self._current_drawdown = float(state.get("current_drawdown", 0.0))

            if self._current_drawdown < 0 or self._current_drawdown > 1.0:
                self._current_drawdown = 0.0

            reset_date_str = state.get("daily_reset_date")
            if reset_date_str:
                try:
                    self._daily_reset_date = datetime.fromisoformat(reset_date_str).date()
                except (ValueError, TypeError):
                    self._daily_reset_date = None

            if "signal_type_performance" in state and isinstance(state["signal_type_performance"], dict):
                self._signal_type_performance = state["signal_type_performance"]
                # P0: 补齐旧状态缺失的企业级追踪字段
                for _sig_type, _perf in self._signal_type_performance.items():
                    for _key in ("count", "pnl_list", "consecutive_wins", "consecutive_losses", "peak_equity", "max_drawdown"):
                        if _key not in _perf:
                            _perf[_key] = [] if _key == "pnl_list" else 0
            if "position_signal_type" in state and isinstance(state["position_signal_type"], dict):
                self._position_signal_type = state["position_signal_type"]

            # 恢复波动率锁仓状态
            if "volatility_lockout_until" in state and isinstance(state["volatility_lockout_until"], dict):
                self._volatility_lockout_until = {}
                for sym, dt_str in state["volatility_lockout_until"].items():
                    try:
                        lockout_dt = datetime.fromisoformat(dt_str)
                        if lockout_dt > datetime.now():
                            self._volatility_lockout_until[sym] = lockout_dt
                    except (ValueError, TypeError):
                        pass
                if self._volatility_lockout_until:
                    logger.info(f"Scalping restored {len(self._volatility_lockout_until)} volatility lockouts")

            self._equity_initialized = False
        except Exception as e:
            logger.error(f"Scalping restore_persistent_state failed: {e}")
