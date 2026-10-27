"""
AgentStrategyLifecycleMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
from datetime import datetime, timedelta
from typing import Dict, Optional
from loguru import logger
from core.strategy_audit import get_strategy_audit_logger


class AgentStrategyLifecycleMixin:

    # ========== P11-2: 策略暂停管理 ==========

    def pause_strategy(self, strategy_name: str, reason: str, hours: int = None):
        """暂停策略开仓"""
        if hours is None:
            hours = self._auto_pause_hours
        self._strategy_pause[strategy_name] = {
            "reason": reason,
            "until": datetime.now() + timedelta(hours=hours),
            "paused_at": datetime.now(),
        }
        logger.warning(f"P11-2: {strategy_name} auto-paused for {hours}h: {reason}")
        self._save_state()
        # P2-12: 审计留痕
        try:
            get_strategy_audit_logger().log("pause", strategy_name, reason=reason, hours=hours)
        except Exception as e:
            logger.debug(f"Strategy audit (pause) error: {e}")

    def resume_strategy(self, strategy_name: str):
        """手动恢复策略（P2-12: 已退出策略不可恢复，需先 reinstate）"""
        if strategy_name in self._strategy_exit:
            logger.warning(
                f"P2-12: Cannot resume '{strategy_name}' — strategy is PERMANENTLY EXITED. "
                f"Use reinstate_strategy() to manually re-enable."
            )
            return
        if strategy_name in self._strategy_pause:
            del self._strategy_pause[strategy_name]
            logger.info(f"P11-2: {strategy_name} manually resumed")
            self._save_state()
            # P2-12: 审计留痕
            try:
                get_strategy_audit_logger().log("resume", strategy_name)
            except Exception as e:
                logger.debug(f"Strategy audit (resume) error: {e}")

    def is_strategy_paused(self, strategy_name: str) -> bool:
        """检查策略是否被暂停"""
        if strategy_name not in self._strategy_pause:
            return False
        return self._strategy_pause[strategy_name]["until"] > datetime.now()

    def exit_strategy(self, strategy_name: str, reason: str, cumulative_pnl: float = 0.0):
        """永久退出策略（不再自动恢复，需人工确认后手动恢复）

        Args:
            strategy_name: 策略名称
            reason: 退出原因
            cumulative_pnl: 累计盈亏
        """
        self._strategy_exit[strategy_name] = {
            "reason": reason,
            "exited_at": datetime.now(),
            "cumulative_pnl": cumulative_pnl,
            "recovery_count": self._strategy_recovery_count.get(strategy_name, 0),
        }
        logger.error(
            f"P2-12: Strategy '{strategy_name}' PERMANENTLY EXITED: {reason} "
            f"(cumulative PnL={cumulative_pnl:.4f}, "
            f"recovery_attempts={self._strategy_recovery_count.get(strategy_name, 0)})"
        )
        self._save_state()
        # P2-12: 审计留痕
        try:
            get_strategy_audit_logger().log(
                "exit", strategy_name, reason=reason, cumulative_pnl=cumulative_pnl,
                recovery_count=self._strategy_recovery_count.get(strategy_name, 0),
            )
        except Exception as e:
            logger.debug(f"Strategy audit (exit) error: {e}")

    def reinstate_strategy(self, strategy_name: str) -> bool:
        """手动恢复已退出的策略（需人工确认）"""
        if strategy_name in self._strategy_exit:
            exited_info = self._strategy_exit.pop(strategy_name)
            self._strategy_recovery_count.pop(strategy_name, None)
            # P2-12: 恢复后进入观察期，期间跳过永久退出判定，让新交易有机会积累正向统计
            self._reinstate_grace_until[strategy_name] = (
                datetime.now() + timedelta(hours=self._reinstate_grace_hours)
            )
            logger.warning(
                f"P2-12: Strategy '{strategy_name}' MANUALLY REINSTATED "
                f"(was exited since {exited_info['exited_at'].isoformat()}, "
                f"reason: {exited_info['reason']})"
            )
            self._save_state()
            # P2-12: 审计留痕
            try:
                get_strategy_audit_logger().log(
                    "reinstate", strategy_name, reason=exited_info.get("reason", "")
                )
            except Exception as e:
                logger.debug(f"Strategy audit (reinstate) error: {e}")
            return True
        return False

    def is_strategy_exited(self, strategy_name: str) -> bool:
        """检查策略是否已被永久退出"""
        return strategy_name in self._strategy_exit

    def _maybe_auto_reinstate(self, strategy_name: str) -> bool:
        """P3-1: 冷却期满后自动恢复已退出策略（带观察期）。

        背景：原设计退出后必须人工 reinstate，但 deployability=exited_factor(0.0)
        会把策略权重归零且重启不解除——唯一启用策略被退出 = 全系统永久零开单。

        安全约束（防止退出/恢复振荡）：
          - 冷却期：退出满 auto_reinstate_cooldown_hours 才允许恢复
          - 次数上限：累计恢复次数 >= _max_recovery_attempts 后仍需人工介入
          - 观察期：恢复后进入 reinstate_grace_hours 观察期，期间跳过退出判定
        """
        if not self._auto_reinstate_enabled:
            return False
        info = self._strategy_exit.get(strategy_name)
        if not info:
            return False
        exited_at = info.get("exited_at")
        if not isinstance(exited_at, datetime):
            return False
        if datetime.now() - exited_at < timedelta(hours=self._auto_reinstate_cooldown_hours):
            return False
        recovery_count = self._strategy_recovery_count.get(strategy_name, 0)
        if recovery_count >= self._max_recovery_attempts:
            return False  # 超限后仍需人工确认，防止无限振荡

        exited_info = self._strategy_exit.pop(strategy_name)
        self._strategy_recovery_count[strategy_name] = recovery_count + 1
        self._reinstate_grace_until[strategy_name] = (
            datetime.now() + timedelta(hours=self._reinstate_grace_hours)
        )
        logger.warning(
            f"P3-1: Strategy '{strategy_name}' AUTO-REINSTATED after "
            f"{self._auto_reinstate_cooldown_hours}h cooldown "
            f"(was exited since {exited_info['exited_at'].isoformat()}, "
            f"reason: {exited_info['reason']}, recovery #{recovery_count + 1}/{self._max_recovery_attempts}, "
            f"grace {self._reinstate_grace_hours}h)"
        )
        self._save_state()
        try:
            get_strategy_audit_logger().log(
                "auto_reinstate", strategy_name,
                reason=exited_info.get("reason", ""),
                recovery_count=recovery_count + 1,
            )
        except Exception as e:
            logger.debug(f"Strategy audit (auto_reinstate) error: {e}")
        return True

    def is_in_reinstate_grace(self, strategy_name: str) -> bool:
        """检查策略是否处于恢复观察期（grace 期），期间跳过永久退出判定。

        reinstate 后旧 24h 窗口内仍残留亏损成交，若立即重新判定会再次触发永久退出；
        观察期内跳过 exit 判定，让新交易积累正向统计后再恢复正常的退出监控。
        """
        until = self._reinstate_grace_until.get(strategy_name)
        if until is None:
            return False
        if until > datetime.now():
            return True
        # 观察期已过，清理过期标记
        self._reinstate_grace_until.pop(strategy_name, None)
        return False

    def get_exited_strategies(self) -> Dict[str, Dict]:
        """获取已退出策略列表"""
        result = {}
        for name, info in self._strategy_exit.items():
            result[name] = {
                "reason": info["reason"],
                "exited_at": info["exited_at"].isoformat(),
                "cumulative_pnl": info["cumulative_pnl"],
                "recovery_count": info["recovery_count"],
            }
        return result

    def record_recovery_attempt(self, strategy_name: str) -> int:
        """记录一次自动恢复尝试，返回当前恢复次数"""
        count = self._strategy_recovery_count.get(strategy_name, 0) + 1
        self._strategy_recovery_count[strategy_name] = count
        logger.warning(
            f"P2-12: Strategy '{strategy_name}' recovery attempt #{count} "
            f"(max={self._max_recovery_attempts})"
        )
        return count

    def check_exit_conditions(self, strategy_name: str, win_rate: float,
                              cumulative_pnl: float, trade_count: int,
                              profit_factor: Optional[float] = None) -> bool:
        """检查策略是否满足退出条件

        Args:
            strategy_name: 策略名称
            win_rate: 胜率
            cumulative_pnl: 累计盈亏
            trade_count: 交易笔数
            profit_factor: 盈亏比（毛利/毛损，None 表示未提供，跳过盈亏比条件）

        Returns:
            True 如果策略应被永久退出
        """
        recovery_count = self._strategy_recovery_count.get(strategy_name, 0)
        avg_pnl = cumulative_pnl / trade_count if trade_count > 0 else 0.0

        # 条件1: 自动恢复次数超限且仍亏损
        if recovery_count >= self._max_recovery_attempts and cumulative_pnl < 0:
            self.exit_strategy(
                strategy_name,
                f"自动恢复 {recovery_count} 次后仍亏损 (PnL={cumulative_pnl:.4f})",
                cumulative_pnl,
            )
            return True

        # 条件2: 累计亏损超过阈值 + 胜率过低 + 足够交易量
        if (cumulative_pnl <= self._exit_cumulative_pnl_threshold
                and win_rate < self._exit_min_win_rate
                and trade_count >= self._exit_min_trades):
            self.exit_strategy(
                strategy_name,
                f"累计亏损 {cumulative_pnl:.2f} USDT, 胜率 {win_rate:.1%}, "
                f"{trade_count} 笔交易 — 负期望策略永久退出",
                cumulative_pnl,
            )
            return True

        # 条件2b: 盈亏比过低（毛利远小于毛损）+ 足够交易量
        if (profit_factor is not None
                and profit_factor < self._exit_min_profit_factor
                and trade_count >= self._exit_min_trades
                and cumulative_pnl < 0):
            self.exit_strategy(
                strategy_name,
                f"盈亏比过低 {profit_factor:.2f} (< {self._exit_min_profit_factor:.2f}) "
                f"且累计亏损 {cumulative_pnl:.2f} USDT ({trade_count}笔) — 永久退出",
                cumulative_pnl,
            )
            return True

        # 条件2c: 负期望（平均每笔亏损）+ 足够交易量 + 胜率低于盈亏平衡
        if (avg_pnl < 0
                and win_rate < 0.5
                and trade_count >= self._exit_negative_expectation_trades
                and cumulative_pnl < 0):
            self.exit_strategy(
                strategy_name,
                f"负期望策略：平均每笔 {avg_pnl:.4f} USDT, 胜率 {win_rate:.1%}, "
                f"{trade_count} 笔 — 永久退出",
                cumulative_pnl,
            )
            return True

        # 条件3: 策略暂停/恢复循环 ≥ 5 次（反复失败）
        if recovery_count >= 5:
            self.exit_strategy(
                strategy_name,
                f"反复暂停/恢复 {recovery_count} 次，判定为失效策略",
                cumulative_pnl,
            )
            return True

        return False

    def get_paused_strategies(self) -> Dict[str, Dict]:
        """获取暂停策略列表"""
        result = {}
        for name, info in self._strategy_pause.items():
            if info["until"] > datetime.now():
                result[name] = {
                    "reason": info["reason"],
                    "until": info["until"].isoformat(),
                    "remaining_hours": (info["until"] - datetime.now()).total_seconds() / 3600,
                }
        return result
