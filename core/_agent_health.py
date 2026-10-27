"""
AgentHealthMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from loguru import logger
from core._agent_shared import (
    AgentDecision,
    AgentHealth,
    AlertSeverity,
)


class AgentHealthMixin:

    # ========== 错误报警 ==========

    def raise_alert(
        self,
        alert_id: str,
        severity: AlertSeverity,
        message: str,
        details: Optional[Dict] = None,
        cooldown_seconds: float = 300,
    ) -> bool:
        """触发分层报警

        Returns:
            True if alert was raised (not in cooldown)
        """
        now = time.time()
        if alert_id in self._alert_cooldowns:
            if now - self._alert_cooldowns[alert_id] < cooldown_seconds:
                return False

        self._alert_cooldowns[alert_id] = now
        self._active_alerts[alert_id] = {
            "severity": severity.value,
            "message": message,
            "details": details or {},
            "timestamp": datetime.now(),
            "count": self._active_alerts.get(alert_id, {}).get("count", 0) + 1,
        }

        log_func = {
            AlertSeverity.INFO: logger.info,
            AlertSeverity.WARNING: logger.warning,
            AlertSeverity.CRITICAL: logger.critical,
            AlertSeverity.EMERGENCY: logger.critical,
        }.get(severity, logger.warning)

        log_func(f"[AGENT-{severity.value.upper()}] {message}")

        # 推送至 AlertManager（WARNING 及以上级别实时通知运营）
        if self._alert_manager and severity in (
            AlertSeverity.WARNING, AlertSeverity.CRITICAL, AlertSeverity.EMERGENCY
        ):
            try:
                import asyncio
                severity_map = {
                    AlertSeverity.WARNING: "WARNING",
                    AlertSeverity.CRITICAL: "CRITICAL",
                    AlertSeverity.EMERGENCY: "CRITICAL",
                }
                loop = asyncio.get_running_loop()
                # 提取 symbol 和 metadata，其余作为 metadata 传入
                alert_details = details or {}
                symbol = alert_details.pop("symbol", "")
                loop.create_task(self._alert_manager.send_alert(
                    alert_type=f"agent_{alert_id}",
                    message=message,
                    severity=severity_map.get(severity, "WARNING"),
                    symbol=symbol,
                    metadata=alert_details,
                ))
            except Exception:
                pass

        return True

    def clear_alert(self, alert_id: str):
        """清除报警"""
        self._active_alerts.pop(alert_id, None)
        self._alert_cooldowns.pop(alert_id, None)

    def get_active_alerts(self) -> Dict[str, Dict]:
        """获取活跃报警"""
        return dict(self._active_alerts)

    # ========== P12: 决策记录与审计追踪 ==========

    def _record_decision(
        self,
        decision: AgentDecision,
        symbol: str,
        strategy_name: str,
        confidence: float,
    ):
        """记录决策到统计和审计追踪"""
        stats = self._decision_stats
        stats.total_audits += 1
        stats.last_audit_time = datetime.now()

        if decision.action == "approve":
            stats.approved += 1
            stats.last_approve_time = datetime.now()
            stats.consecutive_rejections = 0
        elif decision.action == "reject":
            stats.rejected += 1
            stats.consecutive_rejections += 1
            reason = decision.reason[:50]
            stats.rejection_reasons[reason] = stats.rejection_reasons.get(reason, 0) + 1
        elif decision.action == "reduce":
            stats.reduced += 1
            stats.consecutive_rejections = 0
        elif decision.action == "delay":
            stats.delayed += 1
            stats.consecutive_rejections = 0

        # 更新1小时拒绝率
        self._update_rejection_rate_1h()

        # 埋点：决策动作与拒绝率外发到 MetricsPipeline
        self._record_metric("agent_decision_total", 1.0, {"action": decision.action})
        total = stats.total_audits
        self._record_metric(
            "agent_reject_rate",
            stats.rejected / total if total > 0 else 0.0,
        )
        self._record_metric("agent_rejection_rate_1h", stats.rejection_rate_1h)
        self._record_metric("agent_consecutive_rejections", float(stats.consecutive_rejections))
        if decision.action == "reject":
            self._record_metric("agent_reject_reason_total", 1.0, {"reason": decision.reason[:50]})

        # 审计追踪
        audit_entry = {
            "decision_id": decision.decision_id,
            "timestamp": decision.timestamp.isoformat(),
            "symbol": symbol,
            "strategy": strategy_name,
            "action": decision.action,
            "reason": decision.reason[:200],
            "confidence": confidence,
            "source": decision.source,
            "level": decision.level.value,
            "details": {k: str(v) if isinstance(v, datetime) else v for k, v in decision.details.items()},
        }
        self._audit_trail.append(audit_entry)

        # 决策历史
        self._decision_history.append(decision)
        if decision.action == "reject":
            self._rejected_decisions.append(decision)

        if self._learning_memory is not None:
            try:
                regime = decision.details.get("regime", decision.details.get("regime_str", ""))
                if not regime and self._regime_engine is not None:
                    regime_data = self._regime_engine.get_symbol_regime(symbol)
                    regime = regime_data.get("regime", "") if isinstance(regime_data, dict) else ""
                self._learning_memory.record(
                    agent="intelligent_agent",
                    kind="signal_decision",
                    trace_id=decision.decision_id,
                    context={
                        "symbol": symbol,
                        "strategy": strategy_name,
                        "regime": regime,
                        "confidence": confidence,
                    },
                    decision=decision.action,
                    outcome={"reason": decision.reason[:200], "source": decision.source},
                    veto=decision.action == "reject",
                )
            except Exception as exc:
                logger.debug(f"Shared decision memory write failed: {exc}")

        # 必要时持久化
        if stats.total_audits % 50 == 0:
            self._save_state()

    def _update_rejection_rate_1h(self):
        """更新1小时滑动拒绝率"""
        cutoff = datetime.now() - timedelta(hours=1)
        recent_actions = 0
        recent_rejections = 0
        for entry in self._audit_trail:
            try:
                ts = datetime.fromisoformat(entry["timestamp"])
                if ts >= cutoff:
                    recent_actions += 1
                    if entry["action"] == "reject":
                        recent_rejections += 1
            except (ValueError, KeyError):
                pass
        if recent_actions > 0:
            self._decision_stats.rejection_rate_1h = recent_rejections / recent_actions

    def get_audit_trail(self, limit: int = 50) -> List[Dict]:
        """获取审计追踪（最近N条）"""
        trail = list(self._audit_trail)
        return trail[-limit:]

    def get_decision_stats(self) -> Dict[str, Any]:
        """获取决策统计摘要"""
        stats = self._decision_stats
        total = stats.total_audits
        return {
            "total_audits": total,
            "approved": stats.approved,
            "rejected": stats.rejected,
            "reduced": stats.reduced,
            "delayed": stats.delayed,
            "approve_rate": stats.approved / total if total > 0 else 0.0,
            "reject_rate": stats.rejected / total if total > 0 else 0.0,
            "rejection_rate_1h": stats.rejection_rate_1h,
            "consecutive_rejections": stats.consecutive_rejections,
            "top_rejection_reasons": sorted(stats.rejection_reasons.items(), key=lambda x: x[1], reverse=True)[:5],
            "last_audit_time": stats.last_audit_time.isoformat() if stats.last_audit_time else None,
            "last_approve_time": stats.last_approve_time.isoformat() if stats.last_approve_time else None,
        }

    # ========== P12: 健康监控与自愈 ==========

    def _maybe_health_check(self):
        """定期健康检查，自动检测并修复衰退状态"""
        now = datetime.now()
        if (now - self._last_health_check).total_seconds() < self._health_check_interval:
            return

        self._last_health_check = now
        previous_health = self._health

        # 检查1: 市场数据是否过期
        if self._last_market_update != datetime.min:
            stale_seconds = (now - self._last_market_update).total_seconds()
            if stale_seconds > self._stale_data_threshold:
                self._health = AgentHealth.STALE_DATA
                self.raise_alert(
                    "health_stale_data",
                    AlertSeverity.WARNING,
                    f"市场数据过期 {stale_seconds:.0f}s (阈值{self._stale_data_threshold}s)",
                    cooldown_seconds=600,
                )

        # 检查2: 拒绝率是否过高（累计 + 1小时滑动双口径）
        stats = self._decision_stats
        total = stats.total_audits
        cumulative_reject_rate = stats.rejected / total if total > 0 else 0.0
        over_rejecting = False
        if total >= self._min_audits_for_health_check:
            self._update_rejection_rate_1h()
            # 累计拒绝率检测长期停摆，弥补 1h 滑动在低活跃时段的盲区
            if cumulative_reject_rate > self._cumulative_reject_rate_threshold:
                over_rejecting = True
                alert_msg = (
                    f"累计拒绝率 {cumulative_reject_rate:.1%} ({stats.rejected}/{total}) "
                    f"超过阈值 {self._cumulative_reject_rate_threshold:.1%}，市场性停摆"
                )
            elif stats.rejection_rate_1h > self._max_rejection_rate:
                over_rejecting = True
                alert_msg = f"1小时拒绝率 {stats.rejection_rate_1h:.1%} 超过阈值 {self._max_rejection_rate:.1%}"
        if over_rejecting:
            self._health = AgentHealth.OVER_REJECTING
            self.raise_alert(
                "health_over_rejecting",
                AlertSeverity.CRITICAL,
                alert_msg,
                details={
                    "cumulative_reject_rate": cumulative_reject_rate,
                    "rejection_rate_1h": stats.rejection_rate_1h,
                },
                cooldown_seconds=600,
            )

        # 检查3: 连续拒绝检查
        if stats.consecutive_rejections > 50:
            self._health = AgentHealth.OVER_REJECTING
            self.raise_alert(
                "health_consecutive_rejections",
                AlertSeverity.WARNING,
                f"连续拒绝 {stats.consecutive_rejections} 次，可能阈值设置过严",
                cooldown_seconds=600,
            )

        # 检查4: 如果健康状态已恢复，标记为恢复中
        if previous_health != AgentHealth.HEALTHY and self._health == AgentHealth.HEALTHY:
            self._health = AgentHealth.RECOVERING
            logger.info(f"P12: Agent transitioning from {previous_health.value} to recovering")

        # 自动恢复
        if self._health != AgentHealth.HEALTHY and self._health != AgentHealth.RECOVERING:
            self._auto_reset()

        # 如果恢复中且满足条件，切回HEALTHY
        if self._health == AgentHealth.RECOVERING:
            self._update_rejection_rate_1h()
            market_ok = True
            if self._last_market_update != datetime.min:
                market_ok = (now - self._last_market_update).total_seconds() < self._stale_data_threshold
            if stats.rejection_rate_1h < 0.5 and market_ok:
                self._health = AgentHealth.HEALTHY
                logger.info("P12: Agent recovered to HEALTHY")

        # 健康状态变化时持久化
        if self._health != previous_health:
            self._save_state()

        # 埋点：健康状态与拒绝率治理外发到 MetricsPipeline（观测自愈/衰退迁移）
        self._record_metric("agent_health_state", 1.0, {"health": self._health.value})
        self._record_metric("agent_cumulative_reject_rate", cumulative_reject_rate)
        self._record_metric("agent_rejection_rate_1h", stats.rejection_rate_1h)

    def _auto_reset(self):
        """自动恢复机制

        当智能体处于异常状态时，尝试自动恢复：
        - STALE_DATA: 标记为等待数据恢复
        - OVER_REJECTING: 临时降低阈值，放宽审核
        - DEGRADED: 清除部分临时状态
        """
        now = datetime.now()
        cooldown = (now - self._last_reset_time).total_seconds()

        if cooldown < self._auto_reset_cooldown:
            return  # 冷却中

        self._last_reset_time = now

        # 埋点：自愈动作计数外发
        self._record_metric("agent_auto_reset_total", 1.0, {"health": self._health.value})

        if self._health == AgentHealth.OVER_REJECTING:
            # 降低自适应阈值以放宽审核
            old_threshold = self.min_confidence_threshold
            self.min_confidence_threshold = max(0.30, self.min_confidence_threshold - 0.05)
            self._record_metric("agent_min_confidence_threshold", self.min_confidence_threshold)
            logger.warning(
                f"P12: Auto-reset: lowered min_confidence_threshold "
                f"{old_threshold:.2f} -> {self.min_confidence_threshold:.2f}"
            )

            # P23: 同时降低学习参数中的阈值，打破过度拒绝的死循环
            for key in list(self._learned_params.keys()):
                if "_min_confidence_threshold" in key or "_min_signal_quality" in key:
                    old_val = self._learned_params[key]
                    if old_val > 0.40:
                        self._learned_params[key] = max(0.35, old_val - 0.05)
                        logger.warning(
                            f"P23: Auto-reset: lowered learned param {key} "
                            f"{old_val:.2f} -> {self._learned_params[key]:.2f}"
                        )

            # P24: 清除决策统计，重置拒绝计数器，避免持续被判定为over_rejecting
            self._decision_stats.consecutive_rejections = 0
            self._decision_stats.rejection_rate_1h = 0.0
            self._decision_stats.total_audits = 0
            self._decision_stats.approved = 0
            self._decision_stats.rejected = 0
            self._decision_stats.reduced = 0
            self._decision_stats.delayed = 0
            logger.info("P24: Auto-reset: cleared decision stats to prevent over_rejecting loop")

            self.raise_alert(
                "auto_reset_over_rejecting",
                AlertSeverity.WARNING,
                f"自动恢复: 降低置信度阈值至 {self.min_confidence_threshold:.2f}，已重置决策统计",
                cooldown_seconds=1800,
            )
            self._health = AgentHealth.HEALTHY

        elif self._health == AgentHealth.STALE_DATA:
            # 标记为恢复中，等待新数据
            self._health = AgentHealth.RECOVERING
            logger.info("P12: Auto-reset: waiting for fresh market data")

        elif self._health == AgentHealth.DEGRADED:
            # 清除过期数据，重置异常状态
            self._decision_stats.consecutive_rejections = 0
            self._health = AgentHealth.RECOVERING
            logger.info("P12: Auto-reset: cleared consecutive rejections, entering recovery")

        self._save_state()

    def get_adaptive_params_snapshot(self) -> Dict[str, Any]:
        """返回自适应智能体当前关键自适应参数快照（供仪表盘观测与参数回滚校验）。"""
        return {
            "min_confidence_threshold": self.min_confidence_threshold,
            "adaptive_confidence_cap": self._adaptive_conf_cap,
            "signal_quality_floors": dict(self._signal_quality_floors),
            "strategy_weights": dict(self._strategy_weights),
            "strategy_active": dict(self._strategy_active),
            "learned_params": dict(self._learned_params),
            "learning_epoch": self._learning_epoch,
            "hour_risk_multiplier": dict(self._hour_risk_multiplier),
            "high_risk_hours": sorted(self._high_risk_hours),
            "max_rejection_rate": self._max_rejection_rate,
            "cumulative_reject_rate_threshold": self._cumulative_reject_rate_threshold,
        }

    def get_health_status(self) -> Dict[str, Any]:
        """获取智能体健康状态完整快照"""
        now = datetime.now()
        stats = self._decision_stats

        # 市场数据新鲜度
        market_data_age = None
        if self._last_market_update != datetime.min:
            market_data_age = (now - self._last_market_update).total_seconds()

        self._update_rejection_rate_1h()

        return {
            "health": self._health.value,
            "is_healthy": self._health == AgentHealth.HEALTHY,
            "last_health_check": self._last_health_check.isoformat(),
            "market_data_age_seconds": market_data_age,
            "market_data_stale": market_data_age is not None and market_data_age > self._stale_data_threshold,
            "decision_stats": {
                "total_audits": stats.total_audits,
                "approve_rate": stats.approved / stats.total_audits if stats.total_audits > 0 else 0.0,
                "reject_rate": stats.rejected / stats.total_audits if stats.total_audits > 0 else 0.0,
                "rejection_rate_1h": stats.rejection_rate_1h,
                "consecutive_rejections": stats.consecutive_rejections,
                "reduce_rate": stats.reduced / stats.total_audits if stats.total_audits > 0 else 0.0,
                "delay_rate": stats.delayed / stats.total_audits if stats.total_audits > 0 else 0.0,
            },
            "blacklist_count": len([s for s in self._symbol_blacklist if self.is_symbol_blacklisted(s)]),
            "paused_strategies_count": len([s for s in self._strategy_pause if self.is_strategy_paused(s)]),
            "learning_epoch": self._learning_epoch,
            "learned_params_count": len(self._learned_params),
            "last_learning_time": self._last_learning_time.isoformat() if self._last_learning_time != datetime.min else None,
            "last_reset_time": self._last_reset_time.isoformat() if self._last_reset_time != datetime.min else None,
            "current_hour_risk": self._get_hour_risk_level(),
            "current_hour_multiplier": self.get_hour_risk_multiplier(),
            "audit_trail_size": len(self._audit_trail),
            "active_alerts": len(self._active_alerts),
            "health_check_interval": self._health_check_interval,
            "stale_data_threshold": self._stale_data_threshold,
            "max_rejection_rate": self._max_rejection_rate,
            "auto_reset_cooldown": self._auto_reset_cooldown,
            "metrics_pipeline_injected": self._metrics_pipeline is not None,
            "adaptive_params": self.get_adaptive_params_snapshot(),
        }

    def get_agent_status(self) -> Dict[str, Any]:
        health = self.get_health_status()
        return {
            "agent_name": "intelligent_agent",
            "healthy": health.get("is_healthy", False),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "metrics": health,
        }

    def is_healthy(self) -> bool:
        return self._health == AgentHealth.HEALTHY
