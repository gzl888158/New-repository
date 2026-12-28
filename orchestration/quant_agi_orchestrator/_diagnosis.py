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
from ._r292_action_start_closure import closure_alerts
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
from ._diagnostic_account_plugins import (
    ACCOUNT_HEALTH_PLUGINS,
    PORTFOLIO_LEVEL_PLUGINS,
    ACCOUNT_SIGNAL_PLUGINS,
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
        alerts.extend(closure_alerts(efficacy))

        # 统筹缺口/跨闭环联动诊断（r263：只读告警，不改变动作生成）
        try:
            from ._coordination import diagnose_coordination_gaps
            diagnose_coordination_gaps(self, perception, alerts)
        except Exception as exc:
            logger.warning(f"[AGI-Diagnose] coordination gap diagnosis failed (degraded): {exc}")

        # r281: 入场执行饥饿诊断（消费 opening_readiness.signal_rejections）
        try:
            self._diagnose_execution_starvation(perception, alerts)
        except Exception as exc:
            logger.warning(f"[AGI-Diagnose] execution starvation diagnosis failed: {exc}")

        logger.info(f"[AGI-Diagnose] {len(alerts)} alerts")
        return alerts


    def _diagnose_execution_starvation(
            self, perception: Dict[str, Any], alerts: List[Dict[str, Any]]) -> bool:
        """r281: 入场链路被拒诊断；命中时替代泛化 low_capital_utilization 告警。"""
        opening = _coerce_dict(perception.get("opening_readiness"))
        rejections = _coerce_dict(opening.get("signal_rejections"))
        total = safe_int(rejections.get("total"), 0)
        min_rejections = max(
            1, safe_int(getattr(self, "_execution_starvation_min_rejections", 100), 100))
        if total < min_rejections:
            return False
        raw_top = _coerce_dict(rejections.get("top_by_reason"))
        top_reasons = {
            str(k): safe_int(v, 0)
            for k, v in sorted(raw_top.items(), key=lambda kv: -safe_int(kv[1], 0))[:5]
            if safe_int(v, 0) > 0
        }
        raw_by_strategy = _coerce_dict(rejections.get("top_by_strategy_reason"))
        by_strategy: Dict[str, Dict[str, int]] = {}
        for sname, reasons in raw_by_strategy.items():
            reasons_dict = _coerce_dict(reasons)
            if not reasons_dict:
                continue
            by_strategy[str(sname)] = {
                str(k): safe_int(v, 0)
                for k, v in sorted(reasons_dict.items(), key=lambda kv: -safe_int(kv[1], 0))[:3]
                if safe_int(v, 0) > 0
            }
        if not top_reasons and not by_strategy:
            return False
        top_text = " / ".join(f"{k} {v}" for k, v in list(top_reasons.items())[:3])
        strat_text = "；".join(
            f"{s}: " + ", ".join(f"{k} {v}" for k, v in d.items())
            for s, d in list(by_strategy.items())[:2]
        )
        suggestion_map = {
            "anti_harvest_negative_net_expectancy": (
                "param_adjust", "成本/净期望过滤拦截，评估 anti_harvest 参数或降低交易频率/暂停低效策略"),
            "anti_harvest_cost_exceeds_spacing": (
                "param_adjust", "成本超过间距，评估 anti_harvest 成本与间距参数"),
            "high_value_symbol_low_equity": (
                "waive", "nano 权益下高价值品种门槛不可达，评估降门槛或显式豁免"),
            "capital_focus_symbol_not_focused": (
                "param_adjust", "评估聚焦品种白名单或聚焦阈值"),
            "risk_gate_blocked:L0_kill_switch": (
                "strategy_pause", "风控闸门 kill_switch 拦截，需人工确认后暂停或恢复"),
        }
        recommendations: List[Dict[str, Any]] = []
        for sname, reasons in by_strategy.items():
            for rname, count in list(reasons.items())[:1]:
                suggested, detail = suggestion_map.get(
                    rname, ("waive", "记录并观察，必要时人工评估"))
                recommendations.append({
                    "strategy": sname,
                    "reason": rname,
                    "count": count,
                    "suggested_action": suggested,
                    "detail": detail,
                })
        if not recommendations:
            for rname, count in list(top_reasons.items())[:3]:
                suggested, detail = suggestion_map.get(
                    rname, ("waive", "记录并观察，必要时人工评估"))
                recommendations.append({
                    "strategy": None,
                    "reason": rname,
                    "count": count,
                    "suggested_action": suggested,
                    "detail": detail,
                })
        alerts.append({
            "level": "warning",
            "type": "execution_starvation",
            "actionable": True,
            "rejection_total": total,
            "top_reasons": top_reasons,
            "top_by_strategy_reason": by_strategy,
            "recommendations": recommendations,
            "message": (
                f"开仓信号累计被拒 {total} 次（{top_text}）"
                + (f"；{strat_text}" if strat_text else "")
                + "；资金利用率低是结果而非原因，需先处理入场过滤/聚焦/风控闸门"
            ),
        })
        alerts[:] = [a for a in alerts if a.get("type") != "low_capital_utilization"]
        return True


    def _diagnose_account_health(
        self,
        perception: Dict[str, Any],
        equity: Any,
        equity_status: Dict[str, Any],
        mode: Any,
        alerts: List[Dict[str, Any]],
    ) -> None:
        """账户级健康诊断：权益状态、回撤加速、追涨抑制、资金利用率、杠杆、挂单保证金。

        全部守卫已迁移至 _diagnostic_plugins.ACCOUNT_HEALTH_PLUGINS（注册表驱动，
        执行顺序与原内联顺序一致）。
        """
        for plugin in ACCOUNT_HEALTH_PLUGINS:
            plugin(self, perception, equity, equity_status, mode, alerts)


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
        """组合级诊断：盈利集中度、尾部风险、协同效应、相关性、HHI 集中度等。

        盈利集中度/尾部风险为前置插件；其余守卫迁移至
        _diagnostic_plugins.PORTFOLIO_LEVEL_PLUGINS（注册表驱动，顺序与原内联一致，
        组合级共振位于相关性/集中度等维度守卫之后）。
        """
        # 组合级盈利集中度 + 趋势外推（插件化：_diagnostic_plugins 注册表）
        diagnose_profit_concentration(self, contrib, alerts)

        # 组合级尾部风险（CVaR 代理）+ 趋势外推（插件化）
        diagnose_tail_risk(self, contrib, alerts)

        for plugin in PORTFOLIO_LEVEL_PLUGINS:
            plugin(self, perception, contrib, alerts)


    def _diagnose_account_signals(
        self,
        perception: Dict[str, Any],
        equity: Any,
        equity_status: Dict[str, Any],
        mode: Any,
        alerts: List[Dict[str, Any]],
    ) -> None:
        """账户信号诊断：市场突变、落袋、目标规划、进攻机会、压力测试等。

        全部守卫已迁移至 _diagnostic_plugins.ACCOUNT_SIGNAL_PLUGINS（注册表驱动，
        执行顺序与原内联顺序一致）。
        """
        for plugin in ACCOUNT_SIGNAL_PLUGINS:
            plugin(self, perception, equity, equity_status, mode, alerts)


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

