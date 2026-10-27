"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
from collections import deque
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int

from risk.dynamic_allocator import MarketRegime


import copy
from collections import deque
from typing import Any, Dict, List, Optional

from loguru import logger

from risk.dynamic_allocator import MarketRegime
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict
from ._diagnostic_plugins import (
    diagnose_profit_concentration,
    diagnose_strategy_cost_guards,
    diagnose_strategy_direction_guards,
    diagnose_strategy_fee_trend_guards,
    diagnose_strategy_loss_quality_guards,
    diagnose_strategy_unrealized_profit_guards,
    diagnose_strategy_recovery_guards,
    diagnose_strategy_resonance_guards,
    diagnose_strategy_drawdown_guards,
    diagnose_strategy_delta_pnl_guards,
    diagnose_strategy_risk_quality_guards,
    diagnose_strategy_dormant_guards,
    diagnose_strategy_volatility_guards,
    diagnose_strategy_quality_trend_guards,
    diagnose_strategy_momentum_guards,
    diagnose_tail_risk,
)

# regime_engine 输出值 → DynamicAllocator 的 MarketRegime（仅编排映射，不重算）
_REGIME_TO_ALLOCATOR: Dict[str, MarketRegime] = {
    "trend_bullish": MarketRegime.TRENDING_UP,
    "trend_bearish": MarketRegime.TRENDING_DOWN,
    "breakout": MarketRegime.BREAKOUT,
    "breakdown": MarketRegime.BREAKDOWN,
    "reversal": MarketRegime.REVERSAL,
    "trend_up": MarketRegime.TRENDING_UP,
    "trend_down": MarketRegime.TRENDING_DOWN,
    "range_bound": MarketRegime.RANGING,
    "ranging": MarketRegime.RANGING,
    "range": MarketRegime.RANGING,
    "extreme_volatility": MarketRegime.HIGH_VOLATILITY,
    "funding_crush": MarketRegime.HIGH_VOLATILITY,
    "liquidity_crisis": MarketRegime.HIGH_VOLATILITY,
}

_PROJECTION_REGIME_ALIASES = {
    "trend_bullish": "trend_up",
    "trending_up": "trend_up",
    "trend_up": "trend_up",
    "bullish": "trend_up",
    "trend_bearish": "trend_down",
    "trending_down": "trend_down",
    "trend_down": "trend_down",
    "bearish": "trend_down",
    "range": "range_bound",
    "ranging": "range_bound",
    "range_bound": "range_bound",
    "extreme_volatility": "high_volatility",
    "funding_crush": "high_volatility",
    "liquidity_crisis": "high_volatility",
    "high_volatility": "high_volatility",
    "low_volatility": "low_volatility",
}


def _canonical_projection_regime(regime_value: Any) -> str:
    """Canonical regime key shared by forecast and accuracy samples."""
    regime = str(regime_value or "unknown").strip().lower()
    return _PROJECTION_REGIME_ALIASES.get(regime, regime or "unknown")


def _map_regime(regime_value: Any) -> MarketRegime:
    """把 regime_engine 的 regime 字符串映射到 DynamicAllocator 的枚举，未知回退 UNKNOWN。"""
    if regime_value is None:
        return MarketRegime.UNKNOWN
    s = str(regime_value)
    mapped = _REGIME_TO_ALLOCATOR.get(s)
    if mapped is not None:
        return mapped
    try:
        return MarketRegime(s)
    except ValueError:
        return MarketRegime.UNKNOWN


def _health_grade_for(score: float) -> str:
    """健康度评分 → 等级（与 ContributionAnalyzer 口径一致）。"""
    score = safe_float(score, 0.0)
    if score >= 80:
        return "A"
    if score >= 60:
        return "B"
    if score >= 45:
        return "C"
    if score >= 25:
        return "D"
    return "F"





# 动作优先级（越大越优先保留/执行）：风险收敛方向 > 进攻方向 > 通知型。
# 供 _apply_decision_quality 稳定排序，并与 _reconcile_actions 的冲突消解衔接。
_ACTION_PRIORITY = {
    "strategy_pause": 100,   # 停开新仓（防持续亏损，最高）
    "param_adjust": 90,      # 降杠杆
    "profit_take_close": 85,  # 落袋平仓
    "reallocate": 70,        # 资金重分配（decrease 优先于 increase，由冲突消解细化）
    "idle_cash_deploy": 50,  # 闲置资金归集
    "self_heal": 40,         # 通知型自愈事件
    "allocation_auto_action": 30,
    "allocation_recommendation": 30,
    "alert_action": 10,      # 告警（仅通知）
}

# 事前风控趋势守卫的告警类型集合（供多守卫共振检测：同一策略多维度同时衰退 → 升级收敛）
# 注意：consecutive_losses（strategy_losing_streak）是阈值型守卫，不纳入共振维度，
# 共振只统计「趋势型守卫」——health/win_rate/sharpe/profit_factor/max_drawdown/capital_return/
# volatility/pnl_momentum/pnl_per_trade/delta_pnl 各看一种衰退模式。
_DECAY_ALERT_TYPES = frozenset({
    "health_deteriorating",
    "win_rate_deteriorating",
    "sharpe_deteriorating",
    "profit_factor_deteriorating",
    "max_drawdown_deteriorating",
    "drawdown_duration_deteriorating",
    "capital_return_deteriorating",
    "volatility_deteriorating",
    "pnl_momentum_deteriorating",
    "pnl_per_trade_deteriorating",
    "delta_pnl_deteriorating",
})

# 组合级风险共振检测的维度映射（供 portfolio_risk_resonance_guard 检测多维度同时恶化）。
# 组合级风险四个独立维度：correlation（策略间相关性）、weight_concentration（资金配置权重
# 集中）、profit_concentration（盈利来源集中）、tail_risk（尾部深度）。每个维度可能对应多个
# 告警类型（含阈值型与趋势型），按维度去重后统计触发的维度数——避免同一维度多个告警重复
# 计数（如 high_concentration 与 low_diversification 同为「权重集中」维度，portfolio_
# concentration_rising 也同属该维度的趋势层）。
_PORTFOLIO_RISK_DIMENSIONS = {
    "correlation": frozenset({"high_correlation", "diversification_eroding", "portfolio_correlation_rising"}),
    "weight_concentration": frozenset({"high_concentration", "low_diversification", "portfolio_concentration_rising"}),
    "profit_concentration": frozenset({"profit_concentration", "profit_concentration_rising"}),
    "tail_risk": frozenset({"high_tail_risk", "tail_risk_rising"}),
}




class DiagnosisMixin:
    """Auto-decomposed mixin."""

    def _diagnose(self, perception: Dict[str, Any]) -> List[Dict[str, Any]]:
        alerts: List[Dict[str, Any]] = []

        # 动作效果闭环：先评估到期动作，结果回灌 perception 供本周期诊断消费
        try:
            efficacy = self._efficacy_evaluate(perception, int(getattr(self, "_cycle_count", 0)))
            if efficacy:
                perception["efficacy"] = efficacy
        except Exception:
            logger.exception("[AGI] action efficacy evaluation failed")

        equity = perception.get("equity")
        equity_status = perception.get("equity_status") or {}
        mode = equity_status.get("mode")
        opening_readiness = _coerce_dict(perception.get("opening_readiness"))
        opening_block_reason = str(
            opening_readiness.get("hard_block_reason") or ""
        ).strip()
        if opening_block_reason:
            alerts.append({
                "level": "critical",
                "type": "opening_execution_blocked",
                "reason": opening_block_reason,
                "message": (
                    "开仓执行链路不可用，AGI 保持开仓 fail-closed："
                    f"{opening_block_reason}"
                ),
            })

        reconciliation = _coerce_dict(perception.get("capital_reconciliation"))
        if reconciliation.get("margin_reconciliation_ok") is False:
            alerts.append({
                "level": "critical",
                "type": "capital_reconciliation_failed",
                "account_used_margin": safe_float(
                    reconciliation.get("account_used_margin"), 0.0
                ),
                "strategy_used_margin": safe_float(
                    reconciliation.get("strategy_used_margin"), 0.0
                ),
                "delta": safe_float(reconciliation.get("margin_reconciliation_delta"), 0.0),
                "message": (
                    "账户保证金与策略账本对账失败；禁止进攻性资金调配，"
                    "等待权威暴露状态恢复一致"
                ),
            })

        # 策略级贡献度数据（跨子方法共享）
        contrib = _coerce_dict(perception.get("contribution"))
        # 成本预算自适应阈值（权益状态联动：健康放宽、恶化收紧）
        adaptive_funding_threshold = self._adaptive_cost_threshold(self._funding_cost_ratio_threshold)
        adaptive_exec_cost_threshold = self._adaptive_cost_threshold(self._execution_cost_ratio_threshold)

        self._diagnose_account_health(perception, equity, equity_status, mode, alerts)
        self._diagnose_strategy_metrics(
            perception, equity, contrib,
            adaptive_funding_threshold, adaptive_exec_cost_threshold, alerts,
        )
        self._diagnose_portfolio_level(perception, contrib, alerts)
        self._diagnose_account_signals(perception, equity, equity_status, mode, alerts)

        efficacy = _coerce_dict(perception.get("efficacy"))
        if efficacy.get("alert"):
            alerts.append({
                "level": str(efficacy.get("alert_level") or "warning"),
                "type": "action_inefficacy",
                "samples": int(efficacy.get("samples") or 0),
                "improvement_rate": safe_float(efficacy.get("improvement_rate"), 0.0),
                "message": str(efficacy.get("message") or "动作起效率偏低"),
            })

        logger.info(f"[AGI-Diagnose] {len(alerts)} alerts")
        return alerts


    def _diagnose_account_health(
        self,
        perception: Dict[str, Any],
        equity: Any,
        equity_status: Dict[str, Any],
        mode: Any,
        alerts: List[Dict[str, Any]],
    ) -> None:
        """账户级健康诊断：权益状态、回撤加速、追涨抑制、资金利用率、杠杆、挂单保证金。"""
        # 权益非正 → 最高优先级告警
        if equity is not None and safe_float(equity, 0.0) <= 0:
            alerts.append({
                "level": "critical",
                "type": "non_positive_equity",
                "message": "账户权益 <= 0，自治闭环进入 fail-closed 状态",
            })

        # 账户状态机（EquityMonitor 的 mode）：按状态分层收敛/进攻
        if mode == "emergency":
            alerts.append({
                "level": "critical",
                "type": "equity_emergency",
                "mode": mode,
                "message": "账户处于 EMERGENCY 紧急状态，全面收敛（禁开新仓）",
            })
        elif mode == "decline":
            alerts.append({
                "level": "warning",
                "type": "equity_decline",
                "mode": mode,
                "message": "账户处于 DECLINE 衰退状态，谨慎收敛敞口",
            })
        elif mode == "recovery":
            alerts.append({
                "level": "info",
                "type": "equity_recovery",
                "mode": mode,
                "message": "账户处于 RECOVERY 恢复期，渐进恢复（谨慎进攻）",
            })

        # 回撤加速预警：跟踪 max_drawdown_pct 跨周期时序，连续加深 → 先行指标抑制进攻
        if self._drawdown_accel_enabled:
            dd = safe_float(equity_status.get("max_drawdown_pct"), 0.0)
            self._drawdown_history.append(dd)
            if (
                len(self._drawdown_history) == self._drawdown_accel_window
                and all(
                    self._drawdown_history[i] > self._drawdown_history[i - 1]
                    for i in range(1, len(self._drawdown_history))
                )
                and self._drawdown_history[-1] > 0  # 确有回撤（非全 0）
            ):
                alerts.append({
                    "level": "warning",
                    "type": "drawdown_accelerating",
                    "current_drawdown": dd,
                    "window": self._drawdown_accel_window,
                    "message": (
                        f"账户回撤连续 {self._drawdown_accel_window} 周期加深"
                        f"（当前 {dd:.1%}），趋势恶化，暂停进攻防扩散"
                    ),
                })

        # 追涨抑制：连续上涨周期过多 → 市场过热，暂停进攻性加仓（不追高）
        if self._momentum_guard_enabled:
            consecutive_up = safe_int(equity_status.get("consecutive_up"), 0)
            if consecutive_up >= self._momentum_max_consecutive_up:
                alerts.append({
                    "level": "warning",
                    "type": "market_overheated",
                    "consecutive_up": consecutive_up,
                    "message": (
                        f"账户连续上涨 {consecutive_up} 周期（≥ "
                        f"{self._momentum_max_consecutive_up}），市场过热，"
                        f"暂停追高加仓"
                    ),
                })

        # 连续下跌收敛（momentum_guard 的镜像）：连续下跌周期过多 → 权益持续失血，
        # 主动降杠杆收敛 + 暂停进攻（不抄底），对应用户「消除追涨杀跌」
        if self._downside_momentum_enabled:
            consecutive_down = safe_int(equity_status.get("consecutive_down"), 0)
            if consecutive_down >= self._downside_momentum_max_consecutive_down:
                alerts.append({
                    "level": "warning",
                    "type": "market_panicking",
                    "consecutive_down": consecutive_down,
                    "message": (
                        f"账户连续下跌 {consecutive_down} 周期（≥ "
                        f"{self._downside_momentum_max_consecutive_down}），权益持续失血，"
                        f"主动降杠杆收敛"
                    ),
                })

        # 资金利用率过低
        used_margin = perception.get("used_margin")
        if equity is not None and safe_float(equity, 0.0) > 0 and used_margin is not None:
            utilization = safe_div(used_margin, equity, 1.0)
            if utilization < self.utilization_low_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "low_capital_utilization",
                    "utilization": utilization,
                    "message": (
                        f"资金利用率 {utilization:.1%} 低于阈值 "
                        f"{self.utilization_low_threshold:.0%}，存在闲置资金"
                    ),
                })
            # 资金利用率过高：敞口接近满仓/过度杠杆，有强平风险
            if self._utilization_guard_enabled and utilization > self._utilization_high_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "high_capital_utilization",
                    "utilization": utilization,
                    "message": (
                        f"资金利用率 {utilization:.1%} 超过阈值 "
                        f"{self._utilization_high_threshold:.0%}，敞口过高需收敛"
                    ),
                })
            # 资金利用率趋势外推：追踪 utilization 时序，连续上升 → 杠杆/敞口持续放大预警。
            # 与 utilization_guard（阈值型，事后）区分：本守卫看「杠杆持续放大」的轨迹，
            # 即使尚未触及 high_utilization_threshold。与 drawdown_acceleration（回撤深度
            # 加深，亏损侧）区分：本守卫看利用率上升（杠杆侧），二者正交。
            if self._utilization_trend_enabled:
                self._utilization_history.append(utilization)
                if (
                    len(self._utilization_history) == self._utilization_trend_window
                    and all(
                        self._utilization_history[i] > self._utilization_history[i - 1]
                        for i in range(1, len(self._utilization_history))
                    )
                ):
                    alerts.append({
                        "level": "warning",
                        "type": "utilization_rising",
                        "utilization": utilization,
                        "message": (
                            f"资金利用率连续 {self._utilization_trend_window} 周期上升"
                            f"（当前 {utilization:.1%}），杠杆持续放大，收敛敞口防强平"
                        ),
                    })

        # 账户级杠杆守卫：当前杠杆 ≥ soft_threshold_ratio × max_total_leverage → 事前收敛高杠杆。
        # 与 utilization_guard（used_margin/equity，保证金占用率）区分：本守卫看「杠杆倍数」
        # （含未实现浮亏放大），更直接反映强平风险——浮亏抬杠杆时 utilization 未必高，但杠杆已逼近上限。
        if self._account_leverage_enabled:
            al = _coerce_dict(perception.get("account_leverage"))
            cur_lev = safe_float(al.get("current"), 0.0)
            max_lev = safe_float(al.get("max"), 0.0)
            if cur_lev > 0 and max_lev > 0 and cur_lev >= self._account_leverage_soft_ratio * max_lev:
                alerts.append({
                    "level": "warning",
                    "type": "high_account_leverage",
                    "current_leverage": cur_lev,
                    "max_leverage": max_lev,
                    "leverage_ratio": cur_lev / max_lev,
                    "message": (
                        f"账户级杠杆 {cur_lev:.2f}x 达到上限 {max_lev:.2f}x 的 "
                        f"{self._account_leverage_soft_ratio:.0%}（{cur_lev / max_lev:.0%}），"
                        f"事前收敛敞口避免强平"
                    ),
                })

        # 挂单保证金守卫：挂单锁定保证金占权益比例过高 → 事前收敛隐性挂单敞口。
        # 与 utilization_guard（已成交持仓的 used_margin/equity）区分：本守卫看「未成交挂单」锁定的
        # 隐性保证金——大量挂单（如网格密集挂单）会锁定资金，成交后敞口立即兑现、杠杆突增，
        # 但 utilization/leverage 都感知不到（它们只看已成交持仓）。与 account_manager._check_leverage_exposure
        # （把挂单保证金纳入杠杆的硬减仓）区分：本守卫在挂单保证金占比过高时「事前主动」收敛 + 暂停进攻。
        if self._pending_margin_enabled:
            pm = _coerce_dict(perception.get("pending_margin"))
            pending = safe_float(pm.get("pending"), 0.0)
            if equity is not None and safe_float(equity, 0.0) > 0 and pending > 0:
                pending_ratio = pending / safe_float(equity, 0.0)
                if pending_ratio >= self._pending_margin_ratio_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_pending_margin",
                        "pending_margin": pending,
                        "pending_margin_ratio": pending_ratio,
                        "message": (
                            f"挂单保证金 {pending:.2f} 占权益 {pending_ratio:.0%} ≥ "
                            f"{self._pending_margin_ratio_threshold:.0%}，隐性挂单敞口过高，"
                            f"事前收敛避免成交后敞口突增"
                        ),
                    })


    def _diagnose_strategy_metrics(
        self,
        perception: Dict[str, Any],
        equity: Any,
        contrib: Dict[str, Any],
        adaptive_funding_threshold: float,
        adaptive_exec_cost_threshold: float,
        alerts: List[Dict[str, Any]],
    ) -> None:
        """策略级诊断：浮亏/已实现亏损、费用侵蚀、健康趋势、胜率/夏普/回撤等 30+ 守卫。"""
        # 策略衰退 / 休眠 / 健康度恶化 / 疑似连续亏损
        # 成本预算自适应阈值（权益状态联动：健康放宽、恶化收紧）
        diagnose_strategy_risk_quality_guards(self, perception, equity, contrib, alerts)

        diagnose_strategy_dormant_guards(self, perception, equity, contrib, alerts)

        diagnose_strategy_volatility_guards(self, perception, equity, contrib, alerts)

        diagnose_strategy_delta_pnl_guards(self, perception, equity, contrib, alerts)
        diagnose_strategy_unrealized_profit_guards(self, perception, equity, contrib, alerts)

        diagnose_strategy_drawdown_guards(self, perception, equity, contrib, alerts)

        # 策略级亏损与离场质量守卫（插件化）
        diagnose_strategy_loss_quality_guards(self, perception, equity, contrib, alerts)

        # 策略级方向/交易质量守卫（插件化）
        diagnose_strategy_direction_guards(self, perception, equity, contrib, alerts)
        diagnose_strategy_fee_trend_guards(self, perception, equity, contrib, alerts)
        diagnose_strategy_quality_trend_guards(self, perception, equity, contrib, alerts)

        # 策略级动量/期望守卫（插件化）
        diagnose_strategy_momentum_guards(self, perception, equity, contrib, alerts)

        # 策略级成本守卫（插件化：手续费/资金费/执行成本）
        diagnose_strategy_cost_guards(
            self, contrib, adaptive_funding_threshold, adaptive_exec_cost_threshold, alerts
        )
        # 共振检测必须最后执行（需扫描本周期全部策略级告警）
        diagnose_strategy_resonance_guards(self, perception, equity, contrib, alerts)
        diagnose_strategy_recovery_guards(self, perception, equity, contrib, alerts)

        # 策略级守卫已全部迁移至 _diagnostic_plugins（注册表驱动）



    def _diagnose_portfolio_level(
        self,
        perception: Dict[str, Any],
        contrib: Dict[str, Any],
        alerts: List[Dict[str, Any]],
    ) -> None:
        """组合级诊断：盈利集中度、尾部风险、协同效应、相关性、HHI 集中度等。"""
        # 组合级盈利集中度 + 趋势外推（插件化：_diagnostic_plugins 注册表）
        diagnose_profit_concentration(self, contrib, alerts)

        # 组合级尾部风险（CVaR 代理）+ 趋势外推（插件化）
        diagnose_tail_risk(self, contrib, alerts)

        # 连续亏损（借助 dynamic_allocator 的 streaks 检测，若可用）
        if self.dynamic_allocator is not None and _coerce_dict(contrib.get("strategies")):
            try:
                check = getattr(self.dynamic_allocator, "check_consecutive_streaks", None)
                if callable(check):
                    streaks = check(build_strategy_metrics(contrib))
                    for name, s in (streaks or {}).items():
                        if isinstance(s, dict) and s.get("action") == "decrease":
                            alerts.append({
                                "level": "warning",
                                "type": "consecutive_losses",
                                "strategy": name,
                                "message": f"策略 {name} 连续亏损，建议减配",
                                "detail": {k: safe_finite(v, 0.0) if isinstance(v, (int, float)) else v
                                           for k, v in s.items()},
                            })
            except Exception as e:
                logger.debug(f"[AGI-Diagnose] consecutive streaks check failed: {e}")

        # 冻结策略观察期 / 缩量试探 / 永久冻结（AGI 能力：感知自动解冻状态机）
        freeze_state = _coerce_dict(perception.get("freeze_state"))
        for name, fs in freeze_state.items():
            if not isinstance(fs, dict):
                continue
            reason = fs.get("reason", "")
            probing = bool(fs.get("probing", False))
            attempts = safe_int(fs.get("probe_attempts"), 0)
            max_attempts = safe_int(fs.get("probe_max_attempts"), 0)
            remaining = safe_float(fs.get("remaining_seconds"), 0.0)
            if fs.get("permanently_frozen"):
                alerts.append({
                    "level": "warning",
                    "type": "strategy_permanently_frozen",
                    "strategy": name,
                    "message": f"策略 {name} 缩量试探 {max_attempts} 次仍未恢复，永久冻结需人工确认",
                })
            elif probing:
                alerts.append({
                    "level": "info",
                    "type": "strategy_probing",
                    "strategy": name,
                    "message": f"策略 {name} 缩量试探中（第 {attempts}/{max_attempts} 次）",
                })
            else:
                alerts.append({
                    "level": "info",
                    "type": "strategy_frozen_observing",
                    "strategy": name,
                    "message": (
                        f"策略 {name} 已冻结（{reason}），"
                        f"观察期剩余 {remaining / 60:.0f} 分钟"
                    ),
                })

        # 资金集中度 / 分散化 / 资金效率（贡献快照跨策略指标）
        if contrib:
            concentration = safe_float(contrib.get("concentration"), 0.0)
            diversification = safe_float(contrib.get("diversification_score"), 0.0)
            efficiency = safe_float(contrib.get("efficiency_score"), 0.0)
            total_trades = safe_int(contrib.get("total_trades"), 0)

            if concentration > self.concentration_high_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "high_concentration",
                    "concentration": concentration,
                    "message": (
                        f"资金集中度过高 {concentration:.0%}（HHI > "
                        f"{self.concentration_high_threshold:.0%}），单一策略风险敞口过大"
                    ),
                })
            # 仅当存在多个策略时，分散化评分才有意义
            if len(_coerce_dict(contrib.get("strategies"))) > 1 and diversification < self.diversification_low_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "low_diversification",
                    "diversification_score": diversification,
                    "message": (
                        f"策略分散化不足 {diversification:.0%}（< "
                        f"{self.diversification_low_threshold:.0%}），组合相关性风险偏高"
                    ),
                })
            # 无成交时效率恒为 0，仅在存在成交记录时才评估资金效率
            if total_trades > 0 and efficiency < self.capital_efficiency_low_threshold:
                alerts.append({
                    "level": "info",
                    "type": "low_capital_efficiency",
                    "efficiency_score": efficiency,
                    "message": (
                        f"资金效率偏低 {efficiency:.0%}（< "
                        f"{self.capital_efficiency_low_threshold:.0%}）"
                    ),
                })

            # 交易成本感知：手续费占毛利比例过高 → 交易过频侵蚀利润
            if self._cost_awareness_enabled:
                total_fees = safe_float(contrib.get("total_fees"), 0.0)
                total_pnl = safe_float(contrib.get("total_pnl"), 0.0)
                gross = total_pnl + total_fees  # 毛利（手续费前利润）
                if gross > 0 and total_fees > 0:
                    fee_ratio = total_fees / gross
                    if fee_ratio >= self._cost_awareness_threshold:
                        alerts.append({
                            "level": "warning",
                            "type": "high_trading_cost",
                            "fee_ratio": fee_ratio,
                            "total_fees": total_fees,
                            "message": (
                                f"手续费侵蚀过高（{fee_ratio:.0%} ≥ "
                                f"{self._cost_awareness_threshold:.0%}），交易过频消耗资金，"
                                f"建议降低交易频率"
                            ),
                        })

        # 策略间相关性（StrategyCorrelationAnalyzer）：高相关 / 有效 N 侵蚀 → 组合相关性风险
        if self._correlation_enabled:
            corr = perception.get("correlation") or {}
            max_pair = safe_float(corr.get("max_pair_correlation"), 0.0)
            avg_corr = safe_float(corr.get("average_correlation"), 0.0)
            if max_pair >= self._correlation_high_threshold:
                alerts.append({
                    "level": "warning",
                    "type": "high_correlation",
                    "max_pair_correlation": max_pair,
                    "average_correlation": avg_corr,
                    "message": (
                        f"策略间相关性过高（最大 pair {max_pair:.0%} ≥ "
                        f"{self._correlation_high_threshold:.0%}），组合分散失效"
                    ),
                })
            if bool(corr.get("diversification_erosion", False)):
                alerts.append({
                    "level": "warning",
                    "type": "diversification_eroding",
                    "effective_n": safe_float(corr.get("effective_n"), 0.0),
                    "message": (
                        "有效 N 持续侵蚀（策略收益趋同），组合实际分散度下降"
                    ),
                })

        # 组合级相关性趋势外推：追踪 max_pair_correlation 时序，连续上升 → 联动风险加剧预警。
        # 与 correlation（阈值型：max_pair 超阈值才收敛）区分：本守卫在相关性触及阈值之前
        # 收敛（事前）。与 portfolio_concentration_trend（集中度上升）区分：本守卫看策略间
        # 收益联动（相关性），集中度看资金配置权重，二者正交。
        if self._portfolio_correlation_trend_enabled:
            corr = perception.get("correlation") or {}
            max_pair = safe_float(corr.get("max_pair_correlation"), 0.0)
            self._portfolio_correlation_history.append(max_pair)
            if (
                len(self._portfolio_correlation_history) == self._portfolio_correlation_trend_window
                and all(
                    self._portfolio_correlation_history[i] > self._portfolio_correlation_history[i - 1]
                    for i in range(1, len(self._portfolio_correlation_history))
                )
            ):
                alerts.append({
                    "level": "warning",
                    "type": "portfolio_correlation_rising",
                    "max_pair_correlation": max_pair,
                    "message": (
                        f"策略间相关性连续 {self._portfolio_correlation_trend_window} 周期上升"
                        f"（当前 max pair {max_pair:.0%}），联动风险加剧，收敛敞口防同步下跌"
                    ),
                })

        # 组合级风险共振：多维度组合风险同时恶化 → 升级全局收敛。
        # 与策略级 resonance_guard（单策略多维衰退共振）对称：组合级看多维度组合风险
        # （相关性/权重集中/盈利集中/尾部风险）同时触发，比单维度风险严重得多，需要
        # 更保守的全局收敛。按独立维度去重计数（避免同一维度多告警重复计数）。
        if self._portfolio_resonance_enabled:
            triggered_dims = {
                dim for dim, types in _PORTFOLIO_RISK_DIMENSIONS.items()
                if any(a.get("type") in types for a in alerts)
            }
            if len(triggered_dims) >= self._portfolio_resonance_threshold:
                alerts.append({
                    "level": "critical",
                    "type": "portfolio_risk_resonance",
                    "dimensions": sorted(triggered_dims),
                    "message": (
                        f"组合级风险多维度共振（{len(triggered_dims)} 维："
                        f"{'、'.join(sorted(triggered_dims))}），升级全局收敛"
                    ),
                })

        # 组合级健康度阈值收敛：overall_health_score 跌破健康线（绝对值差）→ 组合级健康度差。
        # 与 portfolio_health_trend_guard（趋势型：连续下降）区分：本守卫看组合整体健康度的
        # 「绝对水平」——即使未在连续下降，只要已跌破 health_threshold 就应收敛。与策略级
        # strategy_health_critical/strategy_declining（grade F/D 阈值型）对称：组合级补足阈值层。
        if self._portfolio_health_enabled:
            total_trades = safe_int(contrib.get("total_trades"), 0)
            if total_trades >= self._portfolio_health_min_sample:
                oh = safe_float(contrib.get("overall_health_score"), 0.0)
                if oh < self._portfolio_health_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "portfolio_health_low",
                        "health_score": oh,
                        "message": (
                            f"组合整体健康度 {oh:.0f} 低于阈值 {self._portfolio_health_threshold:.0f}"
                            f"，组合级健康度差，收敛敞口防恶化"
                        ),
                    })

        # 组合级健康度趋势外推：追踪 overall_health_score 时序，连续下降 → 组合级衰退预警。
        # 与策略级 health_trend_guard 对称：策略级看单策略 health_score 连续下降，本守卫看
        # 组合整体健康度连续下降（可能所有策略轻微衰退，单策略均未触发）——温水煮青蛙式
        # 组合级衰退。仅在成交数达 min_sample 时追踪，避免样本不足的噪声误触发。
        if self._portfolio_health_trend_enabled:
            total_trades = safe_int(contrib.get("total_trades"), 0)
            if total_trades >= self._portfolio_health_trend_min_sample:
                oh = safe_float(contrib.get("overall_health_score"), 0.0)
                self._portfolio_health_history.append(oh)
                if (
                    len(self._portfolio_health_history) == self._portfolio_health_trend_window
                    and all(
                        self._portfolio_health_history[i] < self._portfolio_health_history[i - 1]
                        for i in range(1, len(self._portfolio_health_history))
                    )
                ):
                    alerts.append({
                        "level": "warning",
                        "type": "portfolio_health_deteriorating",
                        "health_score": oh,
                        "message": (
                            f"组合整体健康度连续 {self._portfolio_health_trend_window} 周期下降"
                            f"（当前 {oh:.0f}），组合级衰退，收敛敞口防恶化"
                        ),
                    })

        # 组合级集中度趋势外推：追踪 concentration（HHI）时序，连续上升 → 分散度侵蚀预警。
        # 与 portfolio_health_trend（健康度下降）区分：本守卫看资金配置集中度（结构维度）。
        # HHI 是结构性指标，无需成交数门控（无成交时 concentration 为 0，稳定不上升）。
        if self._portfolio_concentration_trend_enabled:
            concentration = safe_float(contrib.get("concentration"), 0.0)
            self._portfolio_concentration_history.append(concentration)
            if (
                len(self._portfolio_concentration_history) == self._portfolio_concentration_trend_window
                and all(
                    self._portfolio_concentration_history[i] > self._portfolio_concentration_history[i - 1]
                    for i in range(1, len(self._portfolio_concentration_history))
                )
            ):
                alerts.append({
                    "level": "warning",
                    "type": "portfolio_concentration_rising",
                    "concentration": concentration,
                    "message": (
                        f"组合集中度连续 {self._portfolio_concentration_trend_window} 周期上升"
                        f"（当前 HHI {concentration:.0%}），分散度被侵蚀，收敛敞口防集中"
                    ),
                })


    def _diagnose_account_signals(
        self,
        perception: Dict[str, Any],
        equity: Any,
        equity_status: Dict[str, Any],
        mode: Any,
        alerts: List[Dict[str, Any]],
    ) -> None:
        """账户信号诊断：市场突变、落袋、目标规划、进攻机会、压力测试等。"""
        # 市场状态突变（结合置信度过滤：低置信度只作「疑似变化」提示，不触发突变告警）
        market_regime = perception.get("market_regime") or {}
        regime = market_regime.get("regime")
        confidence = safe_float(market_regime.get("confidence"), 0.0)
        if regime:
            if self._last_regime is not None and regime != self._last_regime:
                if confidence >= self.regime_confidence_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "regime_shift",
                        "confidence": confidence,
                        "message": (
                            f"市场状态突变：{self._last_regime} → {regime} "
                            f"(置信度 {confidence:.0%})"
                        ),
                    })
                    # 记录突变周期，供进攻冷却（突变后暂停进攻，等趋势重新确认）
                    self._last_regime_shift_cycle = self._cycle_count
                else:
                    # 低置信度的“疑似变化”不应保留上一段真实突变的冷却记录；
                    # 这类事件仅提示，不触发进攻冷却。
                    self._last_regime_shift_cycle = None
                    alerts.append({
                        "level": "info",
                        "type": "regime_shift_low_confidence",
                        "confidence": confidence,
                        "message": (
                            f"市场状态疑似变化：{self._last_regime} → {regime}，"
                            f"置信度偏低 {confidence:.0%}，暂不触发突变告警"
                        ),
                    })
            self._last_regime = str(regime)

        # 账户级收益检测自动平仓（profit_take）：账户整体浮盈达阈值 → 生成平仓建议
        if self._profit_take_enabled:
            upl = safe_float(perception.get("unrealized_pnl"), 0.0)
            eq = safe_float(perception.get("equity"), 0.0)
            if eq > 0 and upl > 0:
                upl_pct = upl / eq
                # 市场状态自适应 + 学习记忆：动态调整落袋激活阈值
                regime_now = (perception.get("market_regime") or {}).get("regime")
                activation_pct = self._effective_profit_take_activation(regime_now)
                if upl_pct >= activation_pct:
                    span = max(self._profit_take_max_pct - activation_pct, 1e-6)
                    intensity = min(1.0, (upl_pct - activation_pct) / span)
                    close_ratio = self._profit_take_max_close_ratio * intensity
                    alerts.append({
                        "level": "info",
                        "type": "profit_take_signal",
                        "unrealized_pnl": upl,
                        "unrealized_pnl_pct": upl_pct,
                        "close_ratio": close_ratio,
                        "activation_pct": activation_pct,
                        "message": (
                            f"账户整体浮盈 {upl_pct:.1%}，建议落袋 {close_ratio:.0%} 仓位"
                        ),
                    })

        # 目标导向规划（goal_planning）：收益目标达成 / 接近最大回撤约束
        if self._goal_planning_enabled:
            eq = safe_float(perception.get("equity"), 0.0)
            if eq > 0:
                gs = self._update_goal_planning_state(eq, perception.get("total_capital"))
                if gs["return_pct"] >= self._goal_daily_target_pct:
                    alerts.append({
                        "level": "info",
                        "type": "goal_reached",
                        "return_pct": gs["return_pct"],
                        "target_pct": self._goal_daily_target_pct,
                        "message": (
                            f"收益目标达成 {gs['return_pct']:.1%} "
                            f"(目标 {self._goal_daily_target_pct:.1%})，建议减仓落袋"
                        ),
                    })
                near_dd = self._goal_max_drawdown_pct * self._goal_near_drawdown_ratio
                if gs["drawdown"] >= near_dd:
                    alerts.append({
                        "level": "warning",
                        "type": "near_drawdown_limit",
                        "drawdown_pct": gs["drawdown"],
                        "limit_pct": self._goal_max_drawdown_pct,
                        "message": (
                            f"回撤 {gs['drawdown']:.1%} 接近约束 "
                            f"{self._goal_max_drawdown_pct:.1%}，建议降仓防守"
                        ),
                    })

        # 自主进攻性资金分配：趋势确认 + 账户健康 + A/B 健康策略 + 风险偏好充足 → 进攻机会
        if self._offensive_enabled:
            regime = (perception.get("market_regime") or {}).get("regime")
            strength = safe_float((perception.get("market_regime") or {}).get("strength"), 0.0)
            # 账户状态机门控：DECLINE/EMERGENCY 下收敛不进攻；RECOVERY 下默认不进攻，
            # 但启用 recovery_offense 且恢复期乘数达标时允许渐进进攻（谨慎恢复）。
            # mode 未知时放行（向后兼容）。
            offense_allowed = mode not in ("decline", "recovery", "emergency")
            recovery_multiplier: Optional[float] = None
            recovery_gear_scale: float = 1.0
            if mode == "recovery" and self._recovery_offense_enabled:
                _pm = safe_float(equity_status.get("position_multiplier"), 0.0)
                if _pm >= self._recovery_offense_min_multiplier:
                    offense_allowed = True
                    recovery_multiplier = _pm
                    # 恢复期多档渐进曲线：按 position_multiplier 分档缩放 boost
                    if self._recovery_offense_gears_enabled:
                        if _pm < self._recovery_gear_emergency_threshold:
                            recovery_gear_scale = self._recovery_gear_emergency_scale
                        elif _pm < self._recovery_gear_ramp_threshold:
                            recovery_gear_scale = self._recovery_gear_ramp_scale
                        elif _pm < self._recovery_gear_full_threshold:
                            # 线性插值：ramp_threshold → full_threshold 之间从 ramp_scale → 1.0
                            _span = self._recovery_gear_full_threshold - self._recovery_gear_ramp_threshold
                            if _span > 0:
                                _ratio = (_pm - self._recovery_gear_ramp_threshold) / _span
                                recovery_gear_scale = (
                                    self._recovery_gear_ramp_scale
                                    + (1.0 - self._recovery_gear_ramp_scale) * _ratio
                                )
                            else:
                                recovery_gear_scale = 1.0
                        # else: _pm >= full_threshold → recovery_gear_scale = 1.0 (default)
            # 趋势市进攻：趋势确认（趋势市 + 足够强度）且不极端（≤ max_regime_strength，
            # 避免趋势末端追涨杀跌）
            trend_offense = (
                regime in ("trend_bullish", "trend_bearish")
                and strength >= self._offensive_min_regime_strength
                and strength <= self._offensive_max_regime_strength
            )
            # 震荡市进攻：range_bound 下为震荡策略（grid 高抛低吸）开单，强度要求略低
            range_offense = (
                self._offensive_range_bound_enabled
                and regime == "range_bound"
                and strength >= self._offensive_range_bound_min_strength
            )
            # 信号质量门槛强化：进攻开单还需市场状态置信度达标（够确定才开单）
            regime_conf = safe_float(
                (perception.get("market_regime") or {}).get("confidence"), 0.0)
            confident = regime_conf >= self._offensive_min_regime_confidence
            # 开单时机校准：趋势确认周期——市场状态需持续 ≥ trend_confirmation_cycles 个周期
            confirmed_streak = (
                (self._trend_confirmed_streak + 1)
                if regime == self._trend_confirmed_regime else 1
            )
            regime_confirmed = (
                self._trend_confirmation_cycles <= 0
                or confirmed_streak >= self._trend_confirmation_cycles
            )
            if offense_allowed and (trend_offense or range_offense) and confident and regime_confirmed:
                eq = safe_float(perception.get("equity"), 0.0)
                if eq > 0 and self._risk_appetite() >= self._adaptive_risk_min_appetite:
                    gs = self._update_goal_planning_state(eq, perception.get("total_capital"))
                    if gs["drawdown"] <= self._offensive_max_drawdown_pct:
                        contrib = _coerce_dict(perception.get("contribution"))
                        strat_map = _coerce_dict(contrib.get("strategies"))
                        # 信号共振过滤：进攻候选不仅健康度 A/B，还需趋势不衰退 + 累计盈利为正
                        # 进攻质量分数（offense_quality_score）：开启后由加权分数替代 binary gate，
                        # 分数 < min_quality_score 的策略不进入候选；关闭时回退 binary 共振过滤。
                        healthy = []
                        quality_scores: Dict[str, float] = {}
                        for name, c in strat_map.items():
                            if c.get("health_grade") not in ("A", "B"):
                                continue
                            if self._offensive_quality_score_enabled:
                                # 多因子加权分数门控（替代 binary signal_resonance）
                                qs = self._offense_quality_score(c)
                                if qs < self._offensive_min_quality_score:
                                    continue
                                quality_scores[str(name)] = qs
                            elif self._signal_resonance_enabled:
                                if c.get("trend") == "declining":
                                    continue
                                if safe_float(c.get("total_pnl"), 0.0) <= 0:
                                    continue
                            healthy.append(name)
                        # 震荡市只进攻震荡策略（grid/oscillation_harvest），趋势市进攻所有 A/B 策略
                        is_range = bool(range_offense and not trend_offense)
                        if is_range:
                            healthy = [
                                n for n in healthy
                                if n in self._offensive_range_bound_strategies
                            ]
                        # 进攻火力集中：按质量分数（开启）/ 健康度（关闭）降序取前 N 个，
                        # 集中优势火力到质量最高的策略，避免撒网过宽。
                        # 震荡市独立火力集中上限（range_bound_max_offensive_strategies）
                        # ——震荡市「快进快出、机会转瞬即逝」更应集中到更少最优策略，趋势市可略分散。
                        max_offensive = (
                            self._offensive_range_bound_max_offensive_strategies if is_range
                            else self._offensive_max_offensive_strategies
                        )
                        if self._offensive_quality_score_enabled:
                            healthy = sorted(
                                healthy,
                                key=lambda n: quality_scores.get(str(n), 0.0),
                                reverse=True,
                            )[: max_offensive]
                        else:
                            healthy = sorted(
                                healthy,
                                key=lambda n: safe_float(
                                    (strat_map.get(n) or {}).get("health_score"), 0.0),
                                reverse=True,
                            )[: max_offensive]
                        # 刷新 quality_score 快照（仅保留当前周期通过门控的策略，供跨周期审计）
                        if self._offensive_quality_score_enabled:
                            self._offensive_quality_score_snapshot = {
                                str(n): quality_scores.get(str(n), 0.0)
                                for n in healthy
                            }
                        if healthy:
                            mode_label = "震荡市高抛低吸" if is_range else "趋势确认"
                            # 进攻力度动量缩放：按 regime strength 归一化后映射到 [min_mult, max_mult]
                            raw_boost = (
                                self._offensive_range_bound_boost_step if is_range
                                else self._offensive_boost_step
                            )
                            if self._offensive_momentum_scaling_enabled:
                                min_str = (
                                    self._offensive_range_bound_min_strength if is_range
                                    else self._offensive_min_regime_strength
                                )
                                norm = max(0.0, min(1.0,
                                    (strength - min_str) / max(0.01, 1.0 - min_str)))
                                scaled_boost = raw_boost * (
                                    self._offensive_momentum_min_mult
                                    + (self._offensive_momentum_max_mult
                                       - self._offensive_momentum_min_mult) * norm
                                )
                            else:
                                scaled_boost = raw_boost
                            # 恢复期渐进进攻：RECOVERY 模式按 position_multiplier 缩放进攻力度，
                            # 恢复期乘数越低（刚脱离 EMERGENCY）进攻越保守，随恢复进度逐步放大。
                            if recovery_multiplier is not None:
                                scaled_boost *= recovery_multiplier
                            # 恢复期多档渐进曲线：按 position_multiplier 分档缩放 boost_step
                            # （recovery_gear_scale 默认 1.0，仅在 recovery_offense_gears 开启
                            # 且处于恢复期时 <1.0；在此处应用，避免在 _offensive_allocation_actions
                            # 中引用作用域外变量）。
                            scaled_boost *= recovery_gear_scale
                            alerts.append({
                                "level": "info",
                                "type": "offensive_opportunity",
                                "strategies": healthy,
                                "mode": "range_bound" if is_range else "trend",
                                "boost_step": scaled_boost,
                                "quality_scores": dict(quality_scores) if healthy else {},
                                "message": (
                                    f"{mode_label}({regime},强度{strength:.0%}) + 账户健康，"
                                    f"进攻性加仓 A/B 策略 {healthy}"
                                ),
                            })

        # 决策执行结果反馈：上一周期动作被 fail-closed 拒绝（如 Kill Switch 熔断）→ 收敛告警
        exec_result = self._last_execution_result
        if exec_result and safe_int(exec_result.get("rejected"), 0) > 0:
            alerts.append({
                "level": "warning",
                "type": "execution_rejected",
                "rejected": safe_int(exec_result.get("rejected"), 0),
                "message": (
                    f"上一周期 {safe_int(exec_result.get('rejected'), 0)} 条动作被执行通道拒绝"
                    f"（可能因 Kill Switch 熔断），建议收敛进攻"
                ),
            })

        # 逐币种精细杠杆守卫（symbol_param_guard）：单币种浮亏超阈值 → 该币种单独下调杠杆
        if self._symbol_param_guard_enabled:
            symbol_pnl = perception.get("symbol_pnl") or {}
            for symbol, upl in symbol_pnl.items():
                upl_f = safe_float(upl, 0.0)
                if upl_f < -self._symbol_loss_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "symbol_losing",
                        "symbol": symbol,
                        "upl": upl_f,
                        "message": (
                            f"币种 {symbol} 浮亏 {upl_f:.2f} 超过阈值 "
                            f"{self._symbol_loss_threshold:.2f}，精细下调该币种杠杆"
                        ),
                    })

        # 现货持有守卫（spot_hold_guard）：现货过度分散 / 现货累计盈利达标 → 收敛现货敞口
        if self._spot_hold_guard_enabled:
            spot = perception.get("spot_holdings") or {}
            spot_count = safe_int(spot.get("count"), 0)
            if spot_count > self._spot_max_currencies:
                alerts.append({
                    "level": "warning",
                    "type": "spot_overweight",
                    "spot_count": spot_count,
                    "message": (
                        f"现货持币种类 {spot_count} 超过上限 {self._spot_max_currencies}，"
                        f"收敛现货敞口（现货不占用过多资金）"
                    ),
                })
            # 现货策略累计盈亏达阈值 → 止盈落袋（稳步增长）
            contrib = _coerce_dict(perception.get("contribution"))
            strategies = _coerce_dict(contrib.get("strategies"))
            spot_pnl = sum(
                safe_float(strategies.get(s, {}).get("total_pnl"), 0.0)
                for s in self._spot_strategies
            )
            equity = safe_float(perception.get("equity"), 0.0)
            if equity > 0 and spot_pnl / equity >= self._spot_profit_take_pct:
                alerts.append({
                    "level": "info",
                    "type": "spot_profit",
                    "spot_pnl": spot_pnl,
                    "message": (
                        f"现货策略累计盈亏 {spot_pnl:.2f} 占比达阈值 "
                        f"{self._spot_profit_take_pct:.1%}，止盈落袋锁定稳步增长"
                    ),
                })
            # 现货策略累计亏损达阈值 → 止损回收（现货不占用资金、腾挪到合约），与 spot_profit 对称
            if equity > 0 and self._spot_loss_take_pct > 0 and spot_pnl / equity <= -self._spot_loss_take_pct:
                alerts.append({
                    "level": "warning",
                    "type": "spot_loss",
                    "spot_pnl": spot_pnl,
                    "message": (
                        f"现货策略累计亏损 {spot_pnl:.2f} 占比达阈值 "
                        f"{self._spot_loss_take_pct:.1%}，止损回收资金到合约（现货不占用资金）"
                    ),
                })

        # 每小时盈利效率守卫（hourly_pnl_guard）：活跃时长与交易量足够但每小时持续失血 → 收敛
        if self._hourly_pnl_guard_enabled:
            contrib = _coerce_dict(perception.get("contribution"))
            strategies = _coerce_dict(contrib.get("strategies"))
            for name, s in strategies.items():
                active_h = safe_float(s.get("active_hours"), 0.0)
                trades = safe_int(s.get("total_trades"), 0)
                pph = safe_float(s.get("pnl_per_hour"), 0.0)
                if (active_h >= self._hourly_min_active_hours
                        and trades >= self._hourly_min_trades
                        and pph < -self._hourly_loss_threshold):
                    alerts.append({
                        "level": "warning",
                        "type": "hourly_pnl_negative",
                        "strategy": name,
                        "pnl_per_hour": pph,
                        "active_hours": active_h,
                        "message": (
                            f"策略 {name} 每小时盈利 {pph:.2f} 低于 "
                            f"-{self._hourly_loss_threshold:.2f}"
                            f"（活跃 {active_h:.1f}h / {trades} 笔），时间价值持续流失，收敛资金权重"
                        ),
                    })

        # 交易频率守卫（trade_frequency_guard）：活跃时长与交易量足够但每小时交易笔数过高 → 高频交易收敛
        if self._trade_frequency_enabled:
            contrib = _coerce_dict(perception.get("contribution"))
            strategies = _coerce_dict(contrib.get("strategies"))
            for name, s in strategies.items():
                active_h = safe_float(s.get("active_hours"), 0.0)
                trades = safe_int(s.get("total_trades"), 0)
                if active_h <= 0 or trades < self._trade_frequency_min_trades:
                    continue
                if active_h < self._trade_frequency_min_active_hours:
                    continue
                tph = trades / active_h
                if tph >= self._trade_frequency_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "high_trade_frequency",
                        "strategy": name,
                        "trades_per_hour": tph,
                        "active_hours": active_h,
                        "total_trades": trades,
                        "message": (
                            f"策略 {name} 交易频率 {tph:.2f} 笔/小时 ≥ "
                            f"{self._trade_frequency_threshold:.2f}（{trades} 笔 / {active_h:.1f}h），"
                            f"高频刷单侵蚀利润，收敛资金权重"
                        ),
                    })

        # 组合多空净敞口监控：净敞口占毛敞口比例过高 → 方向性失衡收敛
        if self._net_exposure_enabled:
            ne = _coerce_dict(perception.get("net_exposure"))
            long_exp = safe_float(ne.get("long"), 0.0)
            short_exp = safe_float(ne.get("short"), 0.0)
            gross = long_exp + short_exp
            if gross >= self._net_exposure_min_gross:
                imbalance = abs(long_exp - short_exp) / gross
                if imbalance >= self._net_exposure_imbalance_threshold:
                    alerts.append({
                        "level": "warning",
                        "type": "directional_imbalance",
                        "long_exposure": long_exp,
                        "short_exposure": short_exp,
                        "imbalance_ratio": imbalance,
                        "message": (
                            f"组合净敞口方向性失衡（{'多' if long_exp > short_exp else '空'}头 "
                            f"{max(long_exp, short_exp):.2f} vs 反向 {min(long_exp, short_exp):.2f}，"
                            f"净占比 {imbalance:.0%} ≥ {self._net_exposure_imbalance_threshold:.0%}），收敛敞口"
                        ),
                    })

        # 决策记忆质量评估：近期决策盈利周期占比过低 → 暂停进攻
        # 死锁自愈：持续触发 recovery_after_cycles 周期后，标记 recovery_mode=True，
        # 允许最小试探开单（recovery_boost_scale × boost_step），给系统恢复出口。
        if self._decision_quality_enabled:
            _cur_regime = (perception.get("market_regime") or {}).get("regime")
            score = self._decision_quality_score(_cur_regime)
            if (len(self._decision_memory) >= self._decision_quality_min_samples
                    and score < self._decision_quality_threshold):
                self._decision_quality_lock_count += 1
                in_recovery = (
                    self._decision_quality_lock_count >= self._decision_quality_recovery_cycles
                )
                alerts.append({
                    "level": "warning",
                    "type": "decision_quality_low",
                    "score": score,
                    "lock_count": self._decision_quality_lock_count,
                    "recovery_mode": in_recovery,
                    "message": (
                        f"近期决策质量过低（盈利周期占比 {score:.0%} < "
                        f"{self._decision_quality_threshold:.0%}），"
                        + ("已进入恢复试探" if in_recovery else "暂停进攻")
                    ),
                })
            else:
                # 质量回升 → 重置锁计数
                self._decision_quality_lock_count = 0

        # 组合压力测试：尾部场景下毛敞口压力损失占权益比例超预算 → 收敛敞口
        if self._stress_guard_enabled:
            ne = _coerce_dict(perception.get("net_exposure"))
            gross = safe_float(ne.get("long"), 0.0) + safe_float(ne.get("short"), 0.0)
            equity = safe_float(perception.get("equity"), 0.0)
            if gross > 0 and equity > 0:
                stress_loss = gross * self._stress_scenario_pct
                if stress_loss / equity >= self._stress_loss_budget:
                    alerts.append({
                        "level": "warning",
                        "type": "stress_test_failed",
                        "stress_loss": stress_loss,
                        "gross_exposure": gross,
                        "message": (
                            f"组合压力测试失败：尾部场景（-{self._stress_scenario_pct:.0%}）"
                            f"压力损失 {stress_loss:.2f} 占权益 {stress_loss/equity:.0%} ≥ "
                            f"预算 {self._stress_loss_budget:.0%}，收敛敞口"
                        ),
                    })
                # 严重尾部场景（多样化）：更大幅度、更高预算，分级告警（critical）
                severe_loss = gross * self._stress_severe_scenario_pct
                if severe_loss / equity >= self._stress_severe_loss_budget:
                    alerts.append({
                        "level": "critical",
                        "type": "severe_stress_test_failed",
                        "stress_loss": severe_loss,
                        "gross_exposure": gross,
                        "message": (
                            f"组合严重压力测试失败：严重尾部场景（-{self._stress_severe_scenario_pct:.0%}）"
                            f"压力损失 {severe_loss:.2f} 占权益 {severe_loss/equity:.0%} ≥ "
                            f"预算 {self._stress_severe_loss_budget:.0%}，紧急收敛敞口"
                        ),
                    })


    def _effective_profit_take_activation(self, regime: Optional[str]) -> float:
        """计算经过市场状态自适应 + 学习记忆调整后的 profit_take 激活阈值。

        市场状态自适应：趋势市放大阈值（让利润奔跑）、震荡市缩小阈值（积极落袋）。
        学习记忆：健康度趋势改善 → 放大阈值（让利润跑）；恶化 → 缩小阈值（积极落袋）。
        两者连乘，最终钳制在 [0.005, 0.50]，避免阈值失控。
        """
        activation = self._profit_take_activation_pct
        if self._regime_adaptive_enabled and regime:
            r = str(regime)
            if r in ("trend_bullish", "trend_bearish"):
                activation *= self._trend_profit_take_mult
            elif r == "range_bound":
                activation *= self._range_profit_take_mult
        if self._learning_enabled:
            activation *= self._learning_profit_take_adjust()
        return max(0.005, min(0.50, activation))


    def _learning_profit_take_adjust(self) -> float:
        """学习记忆：据最近决策的健康度趋势，返回 profit_take 阈值调整乘数。

        健康度持续改善 → 放宽落袋（>1，让利润跑）；持续恶化 → 收紧落袋（<1，积极落袋）。
        用首尾差值斜率判断趋势；样本不足或平稳时返回 1.0（不调整）。
        """
        if len(self._decision_memory) < 3:
            return 1.0
        healths = [safe_float(m.get("health_score"), 0.0) for m in self._decision_memory]
        n = len(healths)
        span = n - 1
        if span <= 0:
            return 1.0
        slope = (healths[-1] - healths[0]) / span
        # 健康度每周期变化 < 0.5 分视为平稳，不调整
        if abs(slope) < 0.5:
            return 1.0
        norm = max(-1.0, min(1.0, slope / 5.0))
        return 1.0 + self._learning_max_adjust_pct * norm


    def _update_goal_planning_state(self, equity: float,
                                    total_capital: Optional[float]) -> Dict[str, float]:
        """更新目标导向规划运行时状态，返回收益达成度与当前回撤。

        收益基准：优先用初始资本 total_capital（>0 时），否则用首次观察到的权益。
        峰值权益：跨周期单调上升（只在外部资金变动等重建场景由感知层重置，本编排器
        不主动重建，避免把正常波动误判为基准漂移）。
        """
        eq = safe_float(equity, 0.0)
        if self._goal_baseline_equity is None:
            base = safe_float(total_capital, 0.0)
            self._goal_baseline_equity = base if base > 0 else eq
        if self._goal_baseline_equity is None or self._goal_baseline_equity <= 0:
            self._goal_baseline_equity = eq if eq > 0 else 1.0
        self._goal_peak_equity = max(self._goal_peak_equity, eq)

        baseline = self._goal_baseline_equity
        return_pct = (eq - baseline) / baseline if baseline > 0 else 0.0
        drawdown = (self._goal_peak_equity - eq) / self._goal_peak_equity if self._goal_peak_equity > 0 else 0.0
        return {
            "return_pct": max(return_pct, 0.0),
            "drawdown": max(drawdown, 0.0),
            "baseline": baseline,
            "peak": self._goal_peak_equity,
        }


    def _risk_appetite(self) -> float:
        """自适应风险偏好 [0,1]：基于近期权益轨迹斜率 + 回撤深度惩罚。

        权益上升 → 偏好升高（进攻）；权益下跌 → 偏好降低（收敛）。
        样本不足（<2）时返回中性 0.5。斜率归一化：±10% 权益变动映射到 [0,1]。

        回撤感知（drawdown_aware）：斜率只看窗口首尾，会忽略「回撤深度」——
        深度回撤未恢复时即使近期微升，斜率型偏好仍偏高。故叠加乘法惩罚：
        penalty = 1 - drawdown / drawdown_scale（drawdown_scale 处回撤 → 惩罚归零）。
        """
        if not self._adaptive_risk_enabled or len(self._equity_window) < 2:
            return 0.5
        arr = list(self._equity_window)
        start = arr[0]
        if start <= 0:
            return 0.5
        slope = (arr[-1] - start) / start
        appetite = 0.5 + slope / 0.10
        # 回撤感知：从窗口内峰值回撤越深，风险偏好越低（clamp 到 [0,1]）
        if self._adaptive_risk_drawdown_aware:
            peak = max(arr)
            if peak > 0:
                drawdown = (peak - arr[-1]) / peak
                penalty = max(0.0, 1.0 - drawdown / self._adaptive_risk_drawdown_scale)
                appetite *= penalty
        return max(0.0, min(1.0, appetite))


    def _decision_quality_score(self, regime: Optional[str] = None) -> float:
        """评估决策记忆质量 [0,1]：最近决策中「盈利周期」加权占比。

        决策记忆（_decision_memory）记录每周期 total_pnl/health_score/equity/regime；
        这里用「盈利周期占比」度量决策质量——最近决策导致盈利的比例越高，决策质量越好。
        样本不足（< min_samples）时返回 0.5（中性）。

        指数衰减加权：近期周期权重 = alpha^(n-1-i)（i 从旧到新），让质量分数对市场状态
        切换更快响应——旧市场状态下的决策不应等权拉低/抬高当前质量评估。alpha=1.0
        退化为等权（向后兼容）。

        regime 条件化（可选）：传 regime 时按该市场状态分桶过滤样本，仅用同 regime 的
        决策评估质量，避免不同市场状态互相污染。同 regime 样本不足 min_samples 时回退
        混合计算（保证 guard 仍能工作）。
        """
        # regime 条件化分桶：过滤同 regime 样本
        if (self._decision_quality_regime_conditioned and regime is not None):
            bucket = [m for m in self._decision_memory
                      if (m.get("regime") or None) == regime]
            if len(bucket) >= self._decision_quality_min_samples:
                return self._compute_quality_score(bucket)
            # 同 regime 样本不足 → 回退混合计算
        if len(self._decision_memory) < self._decision_quality_min_samples:
            return 0.5
        return self._compute_quality_score(self._decision_memory)


    def _compute_quality_score(self, memory) -> float:
        """从给定决策记忆（list/deque）计算盈利周期加权占比，复用指数衰减加权。

        优先用 cycle_pnl（单周期 closed-PnL 增量）判定该周期决策盈亏——累计 total_pnl
        跨周期不变会导致质量分恒为 0/1。旧持久化条目无 cycle_pnl 字段时回退 total_pnl
        （向后兼容）。

        ignore_zero_cycle_pnl（默认开）：cycle_pnl==0 表示「本周期无平仓」（中性，既非
        盈也非亏），不应计入质量分——震荡市长时间无平仓时若按 p>0 判定会把「无交易」
        误判为「非盈利」拉低质量分。过滤后全无平仓 → 返回 0.5（中性，不做判定）。
        """
        if self._decision_quality_use_cycle_pnl:
            pnl_list = [
                safe_float(m.get("cycle_pnl", m.get("total_pnl", 0.0)), 0.0)
                for m in memory
            ]
            if self._decision_quality_ignore_zero_pnl:
                pnl_list = [p for p in pnl_list if p != 0.0]
                if not pnl_list:
                    return 0.5  # 全无平仓 → 中性，不做盈亏判定
        else:
            pnl_list = [safe_float(m.get("total_pnl"), 0.0) for m in memory]
        alpha = self._learning_memory_decay_alpha
        n = len(pnl_list)
        # 权重从旧到新：alpha^(n-1), alpha^(n-2), ..., alpha^0
        weights = [alpha ** (n - 1 - i) for i in range(n)]
        total_w = sum(weights)
        if total_w <= 0:
            # 退化保护：全零权重时回退等权
            wins = sum(1 for p in pnl_list if p > 0)
            return wins / n
        win_w = sum(w for w, p in zip(weights, pnl_list, strict=True) if p > 0)
        return win_w / total_w


    def _adaptive_cost_threshold(self, base: float) -> float:
        """成本预算自适应：权益健康 → 放宽成本预算（允许更高滑点/资金费）；权益恶化 → 收紧。

        返回调整后的成本比例阈值（[0.05, 0.9]）。与 confidence_adaptation 同构但方向相反：
        置信门槛在恶化时提高，成本预算在恶化时收紧（更严格）。
        """
        if not self._cost_budget_adaptation_enabled:
            return base
        appetite = self._risk_appetite()
        adjusted = base + (appetite - 0.5) * self._cost_budget_adapt_span
        return max(0.05, min(0.9, adjusted))

    # ─────────────────────────────────────────────────────────────
    # 3. 决策 Decide
    # ─────────────────────────────────────────────────────────────

