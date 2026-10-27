"""Mixin module for GridStrategy decomposition."""
import math
import time
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from loguru import logger



class PerformanceMixin:
    """PerformanceMixin — extracted from monolithic GridStrategy."""

    def update_grid_performance(self, symbol: str, is_profit: bool, pnl: float):
        """更新网格绩效（由交易引擎回调）"""
        if symbol not in self._grid_performance:
            self._grid_performance[symbol] = {
                "wins": 0,
                "losses": 0,
                "total_pnl": 0,
                "total_trades": 0,
                "total_profit": 0,
                "total_loss": 0,
                "count": 0,
                "pnl_list": [],
                "consecutive_wins": 0,
                "consecutive_losses": 0,
                "peak_equity": 0,
                "max_drawdown": 0,
            }

        perf = self._grid_performance[symbol]
        perf["total_trades"] += 1
        perf["count"] = perf.get("count", 0) + 1
        perf["total_pnl"] = perf.get("total_pnl", 0) + pnl

        # P1: 日内亏损追踪（跨币种累计，用于熔断）
        self._track_daily_pnl(pnl)

        if is_profit:
            perf["wins"] += 1
            perf["total_profit"] = perf.get("total_profit", 0) + pnl
            perf["consecutive_wins"] = perf.get("consecutive_wins", 0) + 1
            perf["consecutive_losses"] = 0
        else:
            perf["losses"] += 1
            perf["total_loss"] = perf.get("total_loss", 0) + pnl
            perf["consecutive_losses"] = perf.get("consecutive_losses", 0) + 1
            perf["consecutive_wins"] = 0

        pnl_list = perf.setdefault("pnl_list", [])
        pnl_list.append(pnl)
        if len(pnl_list) > 200:
            perf["pnl_list"] = pnl_list[-200:]

        perf["peak_equity"] = max(perf.get("peak_equity", 0), perf["total_pnl"])
        drawdown = perf["peak_equity"] - perf["total_pnl"]
        perf["max_drawdown"] = max(perf.get("max_drawdown", 0), drawdown)

        total = perf["wins"] + perf["losses"]
        if total > 0:
            perf["win_rate"] = perf["wins"] / total

        # 企业级：Grid 自适应利用率引擎追踪
        if self._grid_adaptive_engine:
            try:
                self._grid_adaptive_engine.update_trade(symbol, is_profit, pnl)
            except Exception as e:
                logger.debug(f"Grid adaptive update_trade error: {e}")


    def _load_pnl_history_from_journal(self):
        """LowProfitPairs 冷启动：从 TradeJournal 灌入窗口内 grid 平仓 pnl。

        仅执行一次；journal 未注入/查询失败 → 保持空序列（fail-open，随实盘重新积累）。
        """
        if self._low_profit_history_loaded:
            return
        self._low_profit_history_loaded = True
        try:
            journal = getattr(self, "_trade_journal", None)
            get_since = getattr(journal, "get_trades_since", None) if journal else None
            if not get_since:
                return
            since = datetime.now() - timedelta(hours=self._low_profit_window_hours)
            rows = get_since(since, limit=1000) or []
            loaded = 0
            for t in rows:
                if t.get("strategy_name") != "grid":
                    continue
                sym = t.get("symbol", "")
                try:
                    pnl_val = float(t.get("pnl_usdt", 0) or 0)
                except (TypeError, ValueError):
                    continue
                exit_raw = t.get("exit_time", "")
                try:
                    ts = datetime.fromisoformat(str(exit_raw)).timestamp() if exit_raw else 0.0
                except (ValueError, TypeError):
                    ts = 0.0
                if sym and math.isfinite(pnl_val) and ts > 0:
                    self._symbol_exit_pnl.setdefault(sym, []).append((ts, pnl_val))
                    loaded += 1
            if loaded:
                logger.info(f"LowProfitPairs: 冷启动载入 {loaded} 笔 grid 历史平仓 pnl")
        except Exception as e:
            logger.debug(f"LowProfitPairs history load error: {e}")


    def _evaluate_symbol_expectancy(self, symbol: str) -> Optional[float]:
        """修剪窗口并返回该 symbol 每笔平均 pnl（USDT）；样本不足返回 None。"""
        window = self._symbol_exit_pnl.get(symbol)
        if not window:
            return None
        now = time.time()
        cutoff = now - self._low_profit_window_hours * 3600
        window[:] = [
            (ts, pnl_val) for ts, pnl_val in window
            if math.isfinite(ts) and math.isfinite(pnl_val) and cutoff <= ts <= now
        ]
        if len(window) < self._low_profit_min_trades:
            return None
        return sum(pnl_val for _, pnl_val in window) / len(window)

    # AGI-Enh1: 成本生存力门禁 — 近期已实现交易成本率 vs 网格期望利润

    def _check_cost_viability(self, symbol: str, price: float, grid_spacing: float) -> bool:
        """拒绝「预期利润 < 近期已实现成本」的网格开仓。

        根因：亏损交易波幅仅 0.02-0.10%，但总成本率（slippage+spread+fees）达 0.05-0.11%，
        利润空间为负。本门禁从最近 N 笔已平仓记录中计算平均成本率，若超过 grid_spacing 的
        70%（即成本吃掉大部分利润），直接拒绝开仓。
        """
        try:
            # 从 trade_records 获取最近 10 笔已平仓记录的成本数据
            if not hasattr(self, '_cost_viability_cache'):
                self._cost_viability_cache: Dict[str, Dict[str, Any]] = {}
            cache = self._cost_viability_cache.get(symbol, {})
            cache_ts = cache.get("ts", 0)
            # 缓存 5 分钟，避免每 tick 查库
            if time.time() - cache_ts < 300 and "avg_cost_rate" in cache:
                avg_cost_rate = cache["avg_cost_rate"]
            else:
                rows = self.sqlite_storage.execute_query(
                    """SELECT slippage_cost, spread_cost, fees, price, quantity, leverage
                       FROM trade_records
                       WHERE symbol = ? AND status = 'closed' AND price > 0 AND quantity > 0
                       ORDER BY close_time DESC LIMIT 10""",
                    (symbol,),
                ) if hasattr(self.sqlite_storage, 'execute_query') else []
                if not rows or len(rows) < 3:
                    # 样本不足，放行
                    return True
                cost_rates = []
                for r in rows:
                    slip = float(r.get("slippage_cost") or 0)
                    spread = float(r.get("spread_cost") or 0)
                    fee = float(r.get("fees") or 0)
                    px = float(r.get("price") or 0)
                    qty = float(r.get("quantity") or 0)
                    lev = int(r.get("leverage") or 1)
                    if px <= 0 or qty <= 0:
                        continue
                    notional = px * qty / lev
                    if notional <= 0:
                        continue
                    total_cost = slip + spread + fee
                    cost_rates.append(total_cost / notional)
                if len(cost_rates) < 3:
                    return True
                avg_cost_rate = sum(cost_rates) / len(cost_rates)
                self._cost_viability_cache[symbol] = {"ts": time.time(), "avg_cost_rate": avg_cost_rate}

            # 成本率 > 网格利润的 70% → 拒绝（预期净利为负或极薄）
            cost_threshold = grid_spacing * 0.70
            if avg_cost_rate > cost_threshold:
                logger.info(
                    f"AGI-Enh1: Grid {symbol} rejected — avg_cost_rate={avg_cost_rate:.4%} > "
                    f"threshold={cost_threshold:.4%} (spacing={grid_spacing:.4%}×0.70), "
                    f"expected profit insufficient vs realized costs"
                )
                return False
            return True
        except Exception as e:
            logger.debug(f"AGI-Enh1: cost viability check failed for {symbol}: {e}, allowing")
            return True


    def _is_symbol_low_profit_locked(self, symbol: str, side: str) -> bool:
        """LowProfitPairs 门控：窗口内样本足够且每笔期望低于阈值 → 锁定该 symbol。

        锁定期内直接拒绝；锁定期满用最新窗口重评：仍低于阈值续锁，恢复则自动解锁。
        """
        if not self._low_profit_enabled:
            return False
        self._load_pnl_history_from_journal()
        now = time.time()
        locked_until = self._low_profit_locked_until.get(symbol, 0)
        if locked_until > now:
            logger.info(
                f"LowProfitPairs: Grid {symbol} {side} 低/负期望熔断中 — "
                f"{locked_until - now:.0f}s remaining"
            )
            return True
        # 锁定期满（或从未锁定）：用最新窗口重评
        expectancy = self._evaluate_symbol_expectancy(symbol)
        if expectancy is None:
            return False
        if expectancy < self._low_profit_exp_threshold:
            self._low_profit_locked_until[symbol] = now + self._low_profit_relock_sec
            logger.warning(
                f"LowProfitPairs: Grid {symbol} 近 {self._low_profit_window_hours:.0f}h "
                f"{len(self._symbol_exit_pnl.get(symbol, []))} 笔平均期望 {expectancy:.4f}U "
                f"< 阈值 {self._low_profit_exp_threshold:.4f}U，熔断锁定 "
                f"{self._low_profit_relock_sec:.0f}s 禁止开新仓"
            )
            return True
        # 期望恢复：清理历史锁
        self._low_profit_locked_until.pop(symbol, None)
        return False


    def on_close_pnl(self, strategy_name: str, symbol: str, pnl: float):
        """P1: 执行层平仓盈亏回调（由 OrderExecutor 平仓成交后触发）。

        用于日内亏损熔断：仅处理 grid 策略的平仓 PnL，累计到当日盈亏。
        P0-2: 同时写入退出冷却时间戳。此前 _last_exit_time 仅在 51169 幽灵清理
        （cleanup_position）中写入，交易所端止损/止盈正常成交路径从不写入，
        post_exit_cooldown=300 形同虚设（实测止损后 99s 即同方向重开）。
        symbol 级冷却同时禁止反方向立即追入，符合"不追涨杀跌"纪律。
        """
        if strategy_name != "grid":
            return
        try:
            pnl_val = float(pnl)
            # LowProfitPairs: 全口径（含止盈）记录逐币平仓期望，供滚动熔断判定
            _pnl_window = self._symbol_exit_pnl.setdefault(symbol, [])
            _pnl_window.append((time.time(), pnl_val))
            if len(_pnl_window) > 500:
                _pnl_window[:] = _pnl_window[-500:]
            # P0-2: 亏损退出（止损类）才写硬冷却；止盈/部分止盈不写，保持网格高频再部署。
            # 此前 _last_exit_time 仅在 51169 幽灵清理（cleanup_position）中写入，
            # 交易所端止损正常成交路径从不写入，post_exit_cooldown=300 形同虚设
            # （实测止损后 99s 即同方向重开）。symbol 级冷却同时禁止反方向立即追入。
            if pnl_val < 0:
                self._last_exit_time[symbol] = time.time()
                # StoplossGuard: 交易所端止损/止盈平仓也计入连击（主路径，执行层回调必经）
                self._record_stoploss_and_guard(symbol)
            self._track_daily_pnl(pnl_val)
        except Exception as e:
            logger.debug(f"Grid on_close_pnl error: {e}")


    def _track_daily_pnl(self, pnl_usdt: float):
        """P1: 累计当日盈亏，跨日自动重置。"""
        today = datetime.now().date()
        if self._daily_pnl_date != today:
            self._daily_pnl = 0.0
            self._daily_pnl_date = today
        self._daily_pnl += pnl_usdt


    def _check_daily_loss_limit(self) -> bool:
        """P1: 当日亏损达到熔断阈值则返回 False（停摆开仓）。"""
        today = datetime.now().date()
        if self._daily_pnl_date != today:
            self._daily_pnl = 0.0
            self._daily_pnl_date = today
        if self._max_daily_loss_usdt > 0 and self._daily_pnl <= -self._max_daily_loss_usdt:
            logger.warning(f"Grid daily loss limit reached ({self._daily_pnl:.2f} <= -{self._max_daily_loss_usdt} USDT), pausing new entries")
            return False
        return True


    def _calculate_kelly_position(self, base_position: float, symbol: str) -> float:
        """P0: 企业级凯利仓位调整（基于逐币种网格绩效叠加在基础仓位之上）。"""
        perf = self._grid_performance.get(symbol, {})
        wins = perf.get("wins", 0)
        losses = perf.get("losses", 0)
        total = wins + losses
        if total < 10:
            return base_position

        avg_win = perf.get("total_profit", 0) / wins if wins > 0 else 0.0
        avg_loss = abs(perf.get("total_loss", 0)) / losses if losses > 0 else 0.0
        if avg_win <= 0 or avg_loss <= 0:
            return base_position

        total_pnl = perf.get("total_pnl", 0)
        peak = perf.get("peak_equity", 0)
        drawdown = max(0.0, peak - total_pnl)
        drawdown_pct = drawdown / max(abs(peak), 0.01)

        # 网格本质是区间策略；趋势模式下切换到趋势 regime 以降低仓位
        regime = "trending_up" if self._trend_mode.get(symbol, False) else "ranging"

        result = self._adaptive_kelly.compute_kelly(
            win_rate=wins / total,
            avg_win=avg_win,
            avg_loss=avg_loss,
            regime=regime,
            drawdown=drawdown_pct,
            consecutive_wins=int(perf.get("consecutive_wins", 0)),
            consecutive_losses=int(perf.get("consecutive_losses", 0)),
            trade_count=total,
        )
        final_kelly = result.get("final_kelly", 0.05)
        if final_kelly <= 0:
            adjusted = base_position * 0.5
        else:
            adjusted = base_position * (1.0 + (final_kelly - 0.05) * 4.0)
            adjusted = max(base_position * 0.3, min(adjusted, base_position * 2.0))
        return adjusted


    def get_stats(self) -> Dict[str, Any]:
        total_trades = sum(len(history) for history in self._trade_history.values())
        trend_mode_count = sum(1 for tm in self._trend_mode.values() if tm)

        grid_stats = []
        for symbol in self._all_symbols:
            grids = self._grids.get(symbol, [])
            if grids:
                filled_count = sum(1 for g in grids if g["filled"])
                pending_count = len(self._pending_orders.get(symbol, []))
                has_sl = symbol in self._stop_loss_orders and self._stop_loss_orders[symbol]["status"] == "active"
                activity = self._symbol_activity.get(symbol, {})
                perf = self._grid_performance.get(symbol, {})
                grid_stats.append({
                    "symbol": symbol,
                    "total_grids": len(grids),
                    "filled_grids": filled_count,
                    "martingale": self._martingale_state.get(symbol, 0),
                    "trend_mode": self._trend_mode.get(symbol, False),
                    "atr": self._get_fresh_atr(symbol, 0),
                    "pending_orders": pending_count,
                    "active_stop_loss": has_sl,
                    "activity_score": activity.get("activity_score", 0),
                    "win_rate": perf.get("win_rate", 0),
                    "total_trades_symbol": perf.get("total_trades", 0),
                    # 生产级：逐币健康状态
                    "paused": self._coin_paused.get(symbol, False),
                    "health": self._coin_health.get(symbol, {}),
                    "lifecycle_events": len(self._coin_lifecycle.get(symbol, [])),
                })

        # 生产级：逐币健康汇总
        coin_health_summary = {}
        for symbol in self._all_symbols:
            health = self._coin_health.get(symbol, {})
            coin_health_summary[symbol] = {
                "status": health.get("status", "unknown"),
                "integrity_score": health.get("grid_integrity_score"),
                "error_count": health.get("error_count", 0),
                "paused": self._coin_paused.get(symbol, False),
                "last_check": health.get("last_check"),
            }

        return {
            "strategy": "grid",
            "is_enabled": self._enabled,
            "total_trades": total_trades,
            "trend_mode_count": trend_mode_count,
            "grid_stats": grid_stats,
            "total_pending_orders": sum(len(orders) for orders in self._pending_orders.values()),
            "active_stop_loss_orders": sum(1 for o in self._stop_loss_orders.values() if o["status"] == "active"),
            "dynamic_grid_count": self._dynamic_grid_count,
            "volatility_adaptive_spacing": self._volatility_adaptive_spacing,
            "multi_symbol_scheduling": self._multi_symbol_scheduling,
            "grid_performance_summary": {
                "total_symbols": len(self._grid_performance),
                "total_wins": sum(p.get("wins", 0) for p in self._grid_performance.values()),
                "total_losses": sum(p.get("losses", 0) for p in self._grid_performance.values()),
                "total_pnl": sum(p.get("total_pnl", 0) for p in self._grid_performance.values())
            },
            # 生产级：逐币健康汇总
            "coin_health_summary": coin_health_summary,
            "paused_coins": [s for s, p in self._coin_paused.items() if p],
            "total_lifecycle_events": sum(len(events) for events in self._coin_lifecycle.values()),
            # ghost_close 专项 Phase 4: 观测指标
            "use_fill_driven_position": self._use_fill_driven_position,
            "pending_entry_count": sum(len(v) for v in self._grid_pending_at.values()),
            "fill_callback_hits": self._fill_callback_hits,
            "pending_timeout_cleaned": self._pending_timeout_cleaned,
            "ghost_close_count": self._ghost_close_count,
        }

