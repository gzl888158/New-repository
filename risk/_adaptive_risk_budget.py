"""
风险预算 mixin（从 adaptive_controller.py 提取）
- 每笔交易前风险预算检查（fail-closed）
- 风险消耗记录 / 连续亏损熔断与恢复
- 风险预算动态转移 / 状态持久化与恢复
仅依赖 self.* 状态（在 AdaptiveController.__init__ 初始化），不单独实例化。
"""
import json
import math
import os
from datetime import datetime
from typing import Any, Dict, Tuple

import numpy as np
from loguru import logger


class AdaptiveRiskBudgetMixin:
    """风险预算系统：核心检查与执行"""

    def check_trade_risk_budget(self, strategy_name: str, symbol: str,
                                 trade_risk_usdt: float, equity: float) -> Tuple[bool, str]:
        """在每笔交易前检查风险预算是否允许

        Args:
            strategy_name: 策略名称
            symbol: 交易币种
            trade_risk_usdt: 该笔交易的预估风险(USDT)
            equity: 当前总权益

        Returns:
            (是否允许, 原因说明)
        """
        if not self._risk_budget_enabled:
            return True, "risk_budget_disabled"

        # fail-closed：无法确认权益/风险敞口时一律拒绝，禁止静默放行
        try:
            equity = float(equity)
            trade_risk_usdt = float(trade_risk_usdt)
        except (TypeError, ValueError):
            return False, "invalid_risk_inputs"
        if not np.isfinite(equity) or equity <= 0:
            return False, "invalid_equity"
        if not np.isfinite(trade_risk_usdt) or trade_risk_usdt < 0:
            return False, "invalid_trade_risk"

        # 1. 连续亏损熔断：等待期内完全阻断，之后只允许极小风险观察单。
        streak_probe = False
        if self._streak_lock_active:
            lock_started = self._streak_lock_started_at or datetime.now()
            lock_age = max(0.0, (datetime.now() - lock_started).total_seconds())
            probe_limit = equity * self._streak_probe_risk_pct
            if lock_age < self._streak_probe_after_seconds:
                return False, f"loss_streak_lock: consecutive_losses={self._consecutive_loss_count}"
            if self._streak_probe_risk_pct <= 0.0 or trade_risk_usdt > probe_limit:
                return False, (
                    f"loss_streak_probe_limit: risk={trade_risk_usdt:.4f} "
                    f"limit={probe_limit:.4f}"
                )
            streak_probe = True

        # 2. 单笔风险上限检查
        max_per_trade_risk = equity * self._max_per_trade_risk_pct
        if trade_risk_usdt > max_per_trade_risk:
            return False, f"per_trade_risk_exceeded: {trade_risk_usdt:.4f} > {max_per_trade_risk:.4f}"

        # 3. 策略当日风险预算检查
        budget_ratio = self._strategy_risk_limits.get(strategy_name, 0.2)
        daily_budget_usdt = equity * self._daily_risk_budget_pct * budget_ratio
        consumed = abs(self._daily_risk_consumed.get(strategy_name, 0))

        if consumed + trade_risk_usdt > daily_budget_usdt:
            remaining = max(0, daily_budget_usdt - consumed)
            return False, (f"strategy_risk_budget_exhausted: {strategy_name} "
                          f"consumed={consumed:.4f}/{daily_budget_usdt:.4f}, "
                          f"remaining={remaining:.4f}, needed={trade_risk_usdt:.4f}")

        # 4. 单币种集中度检查
        symbol_exposure = self._symbol_risk_exposure.get(symbol, 0)
        max_symbol_risk = equity * self._max_symbol_risk_pct
        if symbol_exposure + trade_risk_usdt > max_symbol_risk:
            return False, (f"symbol_concentration_exceeded: {symbol} "
                          f"exposure={symbol_exposure:.4f}, "
                          f"adding={trade_risk_usdt:.4f}, limit={max_symbol_risk:.4f}")

        # 5. 每小时亏损上限检查
        if self._hourly_pnl < -equity * self._hourly_max_loss_pct:
            return False, (f"hourly_loss_limit: pnl={self._hourly_pnl:.4f}, "
                          f"limit={-equity * self._hourly_max_loss_pct:.4f}")

        return True, "loss_streak_probe_approved" if streak_probe else "approved"

    def record_risk_consumption(self, strategy_name: str, symbol: str,
                                 pnl: float, risk_amount: float):
        """记录风险消耗（每次交易完成后调用）"""
        if not self._risk_budget_enabled:
            return

        # 数值防御：None/NaN/非数值输入统一处理，避免比较与 round 抛 TypeError
        try:
            pnl = float(pnl) if pnl is not None else 0.0
            risk_amount = float(risk_amount) if risk_amount is not None else 0.0
        except (TypeError, ValueError):
            logger.warning(f"record_risk_consumption: invalid pnl/risk_amount for {strategy_name} {symbol}, skipped")
            return
        if not np.isfinite(pnl):
            pnl = 0.0
        if not np.isfinite(risk_amount):
            risk_amount = 0.0

        # 累计当日风险消耗（亏损才算消耗）
        if pnl < 0:
            self._daily_risk_consumed[strategy_name] = \
                self._daily_risk_consumed.get(strategy_name, 0) + abs(pnl)

        # 更新币种风险敞口
        if pnl < 0:
            self._symbol_risk_exposure[symbol] = \
                self._symbol_risk_exposure.get(symbol, 0) + risk_amount

        # 更新连续盈亏计数 + 小时盈亏（锁保护）
        with self._risk_state_lock:
            if pnl < 0:
                self._consecutive_loss_count += 1
                self._consecutive_win_count = 0
                # 连续亏损熔断检查
                if (
                    self._consecutive_loss_count >= self._max_consecutive_losses
                    and not self._streak_lock_active
                ):
                    self._streak_lock_active = True
                    self._streak_lock_started_at = datetime.now()
                    self._apply_loss_streak_lock()
            elif pnl > 0:
                self._consecutive_win_count += 1
                self._consecutive_loss_count = 0
                # 连续盈利恢复检查
                if self._streak_lock_active and \
                   self._consecutive_win_count >= self._streak_recovery_wins:
                    self._release_loss_streak_lock()

            # 更新小时盈亏
            self._hourly_pnl += pnl
            now = datetime.now()
            if (now - self._hour_start).total_seconds() >= 3600:
                self._hourly_pnl = 0
                self._hour_start = now

            # 日志记录
            self._risk_budget_log.append({
                "timestamp": now.isoformat(),
                "strategy": strategy_name,
                "symbol": symbol,
                "pnl": round(pnl, 4),
                "risk_amount": round(risk_amount, 4),
                "daily_consumed": round(self._daily_risk_consumed.get(strategy_name, 0), 4),
                "consecutive_losses": self._consecutive_loss_count,
                "streak_lock": self._streak_lock_active,
            })
            if len(self._risk_budget_log) > 200:
                self._risk_budget_log = self._risk_budget_log[-200:]

        # 风控状态变更后立即持久化，重启可恢复（锁外执行，避免持锁I/O）
        self._persist_risk_budget_state()

    def _apply_loss_streak_lock(self):
        """连续亏损熔断：削减所有策略风险预算"""
        reduce_pct = self._streak_reduce_pct
        for sname in self._strategy_risk_limits:
            old_budget = self._risk_budget.get(sname, 0)
            self._risk_budget[sname] = old_budget * (1 - reduce_pct)

        logger.warning(f"[RISK_BUDGET] Loss streak lock activated: "
                       f"{self._consecutive_loss_count} consecutive losses, "
                       f"budgets reduced by {reduce_pct:.0%}")
        self._risk_budget_log.append({
            "timestamp": datetime.now().isoformat(),
            "event": "streak_lock_activated",
            "consecutive_losses": self._consecutive_loss_count,
            "new_budgets": dict(self._risk_budget),
        })

    def _release_loss_streak_lock(self):
        """连续盈利恢复：恢复原始风险预算"""
        self._streak_lock_active = False
        self._streak_lock_started_at = None
        strategy_budgets = self.config.get("risk_budget", {}).get("strategy_budgets", {})
        for sname in self._strategy_risk_limits:
            self._risk_budget[sname] = float(strategy_budgets.get(sname, self._strategy_risk_limits.get(sname, 0.2)))

        logger.info(f"[RISK_BUDGET] Loss streak lock released: "
                    f"{self._consecutive_win_count} consecutive wins, budgets restored")
        self._risk_budget_log.append({
            "timestamp": datetime.now().isoformat(),
            "event": "streak_lock_released",
            "consecutive_wins": self._consecutive_win_count,
        })

    async def _reallocate_risk_budgets(self):
        """风险预算转移：从表现差的策略转出预算给表现好的策略"""
        if not self._risk_budget_enabled or not self._rb_realloc_enabled:
            return

        now = datetime.now()
        if (now - self._last_risk_realloc).total_seconds() < self._rb_realloc_interval:
            return
        self._last_risk_realloc = now

        strategy_perf = self._analyze_strategy_performance()
        transfers = []

        # 找出需要转出的策略（表现差）
        donors = []
        receivers = []
        for sname, perf in strategy_perf.items():
            if perf["total_trades"] < self._rb_min_trades_shift:
                continue
            wr = perf.get("win_rate", 0.5)
            dd = perf.get("max_drawdown", 0)
            pf = perf.get("profit_factor", 1.0)

            # 转出条件
            if wr < self._rb_transfer_out_wr or dd > self._rb_transfer_out_dd:
                donors.append((sname, wr, dd))
            # 接收条件
            if wr >= self._rb_transfer_in_wr and pf >= self._rb_transfer_in_pf:
                receivers.append((sname, wr, pf))

        if not donors or not receivers:
            return

        # 执行转移：每个donor转出max_shift给最好的receiver
        best_receiver = max(receivers, key=lambda x: x[1])[0]

        for donor_name, donor_wr, donor_dd in donors:
            donor_budget = self._risk_budget.get(donor_name, 0)
            shift = min(donor_budget * 0.5, self._rb_max_shift)
            if shift < 0.01:
                continue

            self._risk_budget[donor_name] = donor_budget - shift
            self._risk_budget[best_receiver] = self._risk_budget.get(best_receiver, 0) + shift
            transfers.append({
                "from": donor_name,
                "to": best_receiver,
                "amount": round(shift, 4),
                "reason": f"donor_wr={donor_wr:.1%}, dd={donor_dd:.1%}"
            })

        # 归一化
        total = sum(self._risk_budget.values())
        if total > 0:
            for sname in self._risk_budget:
                self._risk_budget[sname] /= total

        if transfers:
            logger.info(f"[RISK_BUDGET_REALLOC] {len(transfers)} transfers: {transfers}")
            self._risk_budget_log.append({
                "timestamp": now.isoformat(),
                "event": "reallocation",
                "transfers": transfers,
                "new_budgets": {s: round(v, 4) for s, v in self._risk_budget.items()},
            })
            self._persist_risk_budget_state()

    def update_symbol_exposure(self, symbol: str, risk_usdt: float, action: str = "add"):
        """更新单币种风险敞口

        Args:
            symbol: 交易币种
            risk_usdt: 风险敞口变化量
            action: 'add' 增加, 'remove' 减少
        """
        if action == "add":
            self._symbol_risk_exposure[symbol] = \
                self._symbol_risk_exposure.get(symbol, 0) + risk_usdt
        elif action == "remove":
            self._symbol_risk_exposure[symbol] = \
                max(0, self._symbol_risk_exposure.get(symbol, 0) - risk_usdt)

    def _reset_daily_risk_counters(self):
        """每日重置风险计数器（跨日时调用）"""
        today = datetime.now().strftime("%Y-%m-%d")
        if not hasattr(self, '_last_reset_date'):
            self._last_reset_date = today
        if self._last_reset_date != today:
            logger.info(f"[RISK_BUDGET] Daily reset: {self._last_reset_date} -> {today} "
                       f"(consumed={sum(self._daily_risk_consumed.values()):.4f})")
            self._daily_risk_consumed = {}
            self._hourly_pnl = 0.0
            self._hour_start = datetime.now()
            self._symbol_risk_exposure = {}
            self._last_reset_date = today

    def get_risk_budget_status(self) -> Dict[str, Any]:
        """获取风险预算状态（供 API 和策略查询）"""
        total_equity = self._capital_utilization.get("total_equity", 0)
        try:
            total_equity = float(total_equity) if total_equity is not None else 0.0
        except (TypeError, ValueError):
            total_equity = 0.0
        if not np.isfinite(total_equity) or total_equity <= 0:
            fallback = self.config.get("trading", {}).get("total_capital", 559.29)
            try:
                total_equity = float(fallback) if fallback is not None else 0.0
            except (TypeError, ValueError):
                total_equity = 0.0
            if not np.isfinite(total_equity):
                total_equity = 0.0

        strategy_status = {}
        for sname in self._strategy_risk_limits:
            budget_ratio = self._risk_budget.get(sname, self._strategy_risk_limits.get(sname, 0))
            daily_limit = total_equity * self._daily_risk_budget_pct * budget_ratio
            consumed = abs(self._daily_risk_consumed.get(sname, 0))
            strategy_status[sname] = {
                "budget_ratio": round(budget_ratio, 4),
                "daily_limit_usdt": round(daily_limit, 4),
                "consumed_usdt": round(consumed, 4),
                "remaining_usdt": round(max(0, daily_limit - consumed), 4),
                "usage_pct": round(consumed / daily_limit * 100, 1) if daily_limit > 0 else 0,
                "healthy": consumed < daily_limit * 0.8,
            }

        return {
            "enabled": self._risk_budget_enabled,
            "total_equity": round(total_equity, 2),
            "daily_total_budget": round(total_equity * self._daily_risk_budget_pct, 4),
            "total_consumed": round(sum(abs(v) for v in self._daily_risk_consumed.values()), 4),
            "max_per_trade_risk": round(total_equity * self._max_per_trade_risk_pct, 4),
            "streak_lock_active": self._streak_lock_active,
            "streak_lock_started_at": (
                self._streak_lock_started_at.isoformat()
                if self._streak_lock_started_at else None
            ),
            "streak_probe_after_seconds": self._streak_probe_after_seconds,
            "streak_probe_risk_pct": self._streak_probe_risk_pct,
            "consecutive_losses": self._consecutive_loss_count,
            "consecutive_wins": self._consecutive_win_count,
            "hourly_pnl": round(self._hourly_pnl, 4),
            "strategy_status": strategy_status,
            "symbol_exposure": {s: round(v, 4) for s, v in self._symbol_risk_exposure.items()},
            "last_update": datetime.now().isoformat(),
        }

    def _persist_risk_budget_state(self):
        """持久化熔断锁和风险预算状态，供重启恢复及 dashboard 查询。"""
        try:
            state = self.get_risk_budget_status()
            state["risk_budget"] = dict(self._risk_budget)
            state_path = self._risk_budget_state_path
            parent_dir = os.path.dirname(state_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
        except Exception as e:
            logger.debug(f"Persist risk budget state error: {e}")

    def _restore_risk_budget_state(self) -> None:
        """恢复熔断锁；重启不能隐式解除尚未满足恢复条件的连续亏损熔断。"""
        try:
            if not os.path.exists(self._risk_budget_state_path):
                return
            with open(self._risk_budget_state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                return

            self._streak_lock_active = bool(state.get("streak_lock_active", False))
            self._consecutive_loss_count = max(0, int(state.get("consecutive_losses", 0)))
            self._consecutive_win_count = max(0, int(state.get("consecutive_wins", 0)))
            started_at = state.get("streak_lock_started_at")
            if self._streak_lock_active:
                try:
                    self._streak_lock_started_at = datetime.fromisoformat(started_at) if started_at else datetime.now()
                except (TypeError, ValueError):
                    self._streak_lock_started_at = datetime.now()
                saved_budgets = state.get("risk_budget", {})
                restored_budget = False
                if isinstance(saved_budgets, dict):
                    for strategy, saved_budget in saved_budgets.items():
                        if strategy in self._strategy_risk_limits:
                            budget = float(saved_budget)
                            if math.isfinite(budget) and budget >= 0.0:
                                self._risk_budget[strategy] = budget
                                restored_budget = True
                if not restored_budget:
                    for strategy in self._strategy_risk_limits:
                        self._risk_budget[strategy] = (
                            self._risk_budget.get(strategy, 0.0) * (1 - self._streak_reduce_pct)
                        )
                logger.warning(
                    f"[RISK_BUDGET] Restored active loss-streak lock "
                    f"({self._consecutive_loss_count} consecutive losses)"
                )
            else:
                self._streak_lock_started_at = None
        except Exception as e:
            self._streak_lock_active = True
            self._streak_lock_started_at = datetime.now()
            self._consecutive_loss_count = max(
                self._consecutive_loss_count, self._max_consecutive_losses
            )
            for strategy in self._strategy_risk_limits:
                self._risk_budget[strategy] = (
                    self._risk_budget.get(strategy, 0.0) * (1 - self._streak_reduce_pct)
                )
            logger.error(
                f"[RISK_BUDGET] State restore failed; activating fail-closed streak lock: {e}"
            )
