"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int

from risk.dynamic_allocator import MarketRegime


import copy
from typing import Any, Dict, List, Optional

from loguru import logger

from risk.dynamic_allocator import MarketRegime
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict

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




class GuardActionsMixin:
    """Auto-decomposed mixin."""

    def _unrealized_loss_trend_actions(self, decision: Dict[str, Any],
                                       alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级浮亏加深趋势动作：unrealized_loss_deteriorating → reallocate decrease 提前止损。"""
        return self._simple_reduce_actions(
            self._unrealized_loss_trend_enabled,
            alerts,
            "unrealized_loss_deteriorating",
            self._unrealized_loss_trend_reduce_target,
            "unrealized_loss_trend_guard",
        )


    def _funding_cost_trend_actions(self, decision: Dict[str, Any],
                                    alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级资金费率趋势动作：funding_cost_rising → reallocate decrease 提前收敛持仓。"""
        return self._simple_reduce_actions(
            self._funding_cost_trend_enabled,
            alerts,
            "funding_cost_rising",
            self._funding_cost_trend_reduce_target,
            "funding_cost_trend_guard",
        )


    def _execution_cost_trend_actions(self, decision: Dict[str, Any],
                                      alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级执行成本趋势动作：execution_cost_rising → reallocate decrease 提前收敛敞口。"""
        return self._simple_reduce_actions(
            self._execution_cost_trend_enabled,
            alerts,
            "execution_cost_rising",
            self._execution_cost_trend_reduce_target,
            "execution_cost_trend_guard",
        )


    def _long_short_imbalance_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级多空方向失衡动作：long_side_losing / short_side_losing → param_adjust 降杠杆。

        - 某方向持续逆势开仓（该方向累计盈亏为负）时，提前降低该策略杠杆（低风险自动执行），
          收敛逆势方向的敞口，直接对应「只在高位开空、低位开多、趋势确认后才开仓」诉求。
        - 与 _consecutive_losses_actions（连续亏损，看连败时序）区分：本方法看「方向」——
          即使亏损不连续，单方向持续亏损也说明该方向开仓判断错误。
        - 同一策略去重，只生成一条降杠杆动作（可能同时触发 long/short 两个告警）。
        """
        if not self._long_short_imbalance_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") not in ("long_side_losing", "short_side_losing"):
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._long_short_imbalance_leverage,
                "reason": f"long_short_imbalance_guard: {alert.get('message', '')}",
            })
        return actions


    def _direction_bias_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略方向偏好失衡动作：direction_bias → param_adjust 降杠杆。

        - 策略几乎只做多或只做空（单边笔数占比过高，方向单一缺乏对冲）时，提前降低该策略
          杠杆（低风险自动执行），收敛方向偏好带来的反转风险，对应「消除追涨杀跌」诉求。
        - 同一策略去重，只生成一条降杠杆动作。
        """
        if not self._direction_bias_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "direction_bias":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._direction_bias_leverage,
                "reason": f"strategy_direction_bias_guard: {alert.get('message', '')}",
            })
        return actions


    def _strategy_fee_ratio_trend_actions(self, decision: Dict[str, Any],
                                          alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级手续费率趋势动作：strategy_fee_ratio_rising → reallocate decrease 提前降频收敛。"""
        return self._simple_reduce_actions(
            self._strategy_fee_ratio_trend_enabled,
            alerts,
            "strategy_fee_ratio_rising",
            self._strategy_fee_ratio_trend_reduce_target,
            "strategy_fee_ratio_trend_guard",
        )


    def _unrealized_profit_ratio_actions(self, decision: Dict[str, Any],
                                         alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """浮盈占比过高动作：unrealized_profit_concentration → reallocate decrease 锁定浮盈。"""
        return self._simple_reduce_actions(
            self._unrealized_profit_ratio_enabled,
            alerts,
            "unrealized_profit_concentration",
            self._unrealized_profit_ratio_reduce_target,
            "unrealized_profit_ratio_guard",
        )


    def _unrealized_profit_ratio_trend_actions(self, decision: Dict[str, Any],
                                               alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """浮盈占比趋势动作：unrealized_profit_ratio_rising → reallocate decrease 锁定浮盈。"""
        return self._simple_reduce_actions(
            self._unrealized_profit_ratio_trend_enabled,
            alerts,
            "unrealized_profit_ratio_rising",
            self._unrealized_profit_ratio_trend_reduce_target,
            "unrealized_profit_ratio_trend_guard",
        )


    def _downside_momentum_actions(self, decision: Dict[str, Any],
                                   alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """连续下跌收敛动作：market_panicking → reallocate decrease 降杠杆。

        - momentum_guard 的镜像：consecutive_up（连续上涨）抑制追涨，本方法响应
          consecutive_down（连续下跌）触发的 market_panicking 告警，主动降低保证金占用
          最多（回退到 target_weight 最高）策略的权重，权益持续失血时收敛敞口（不抄底）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._downside_momentum_enabled:
            return []
        if not any(a.get("type") == "market_panicking" for a in (alerts or [])):
            return []

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}

        target_name: Optional[str] = None
        used_margin = self._used_margin_by_strategy()
        if used_margin:
            target_name = max(
                used_margin,
                key=lambda n: safe_float(used_margin.get(n), 0.0),
            )
        elif isinstance(allocs, dict) and allocs:
            target_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
        if not target_name:
            return []

        current_weight = safe_float(
            (allocs.get(target_name) or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(target_name), dict) else 0.0
        if current_weight <= self._downside_momentum_reduce_target:
            return []

        return [{
            "type": "reallocate",
            "strategy": target_name,
            "action": "decrease",
            "target_allocation": self._downside_momentum_reduce_target,
            "reason": (
                f"downside_momentum_guard: 连续下跌收敛，降低 {target_name} 权重 "
                f"{current_weight:.0%} → {self._downside_momentum_reduce_target:.0%}"
            ),
        }]


    def _drawdown_acceleration_actions(self, decision: Dict[str, Any],
                                       alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """回撤加速收敛动作：drawdown_accelerating → reallocate decrease 降杠杆。

        - drawdown_acceleration_guard 此前仅抑制进攻性加仓（被动门控），本方法补足其主动
          收敛侧（与 _downside_momentum_actions 对称）：回撤连续加深（中周期轨迹先行指标）
          时，主动降低保证金占用最多（回退到 target_weight 最高）策略的权重，在回撤趋势
          恶化时收敛敞口，而非仅等待不再加仓。
        - 与 _downside_momentum_actions（market_panicking，连续下跌周期绝对值）区分：
          本方法看回撤深度时序加速。二者均为账户级风险主动收敛。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._drawdown_accel_enabled:
            return []
        if not any(a.get("type") == "drawdown_accelerating" for a in (alerts or [])):
            return []

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}

        target_name: Optional[str] = None
        used_margin = self._used_margin_by_strategy()
        if used_margin:
            target_name = max(
                used_margin,
                key=lambda n: safe_float(used_margin.get(n), 0.0),
            )
        elif isinstance(allocs, dict) and allocs:
            target_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
        if not target_name:
            return []

        current_weight = safe_float(
            (allocs.get(target_name) or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(target_name), dict) else 0.0
        if current_weight <= self._drawdown_accel_reduce_target:
            return []

        return [{
            "type": "reallocate",
            "strategy": target_name,
            "action": "decrease",
            "target_allocation": self._drawdown_accel_reduce_target,
            "reason": (
                f"drawdown_acceleration_guard: 回撤连续加深，降低 {target_name} 权重 "
                f"{current_weight:.0%} → {self._drawdown_accel_reduce_target:.0%}"
            ),
        }]


    def _high_trading_cost_actions(self, decision: Dict[str, Any],
                                   alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """交易成本侵蚀主动降仓：high_trading_cost → reallocate decrease 降杠杆。

        - cost_awareness 此前仅抑制进攻性加仓（被动门控 `return []`），本方法补足其主动
          收敛侧（与 _drawdown_acceleration_actions / _utilization_reduce_actions 对称）：
          账户手续费占毛利比例过高（交易过频）时，主动降低保证金占用最多（回退到 target_weight
          最高）策略的权重，收敛换手、降低交易频率，直接对应用户「消除频繁交易消耗资金」诉求。
        - 降仓对象：优先 _used_margin_by_strategy() 中占用保证金最多的策略（交易最活跃、手续费
          贡献最高的代理）；无法获取时回退到 allocation_plan 中 target_weight 最高的策略。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._cost_awareness_enabled:
            return []
        if not any(a.get("type") == "high_trading_cost" for a in (alerts or [])):
            return []

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}

        target_name: Optional[str] = None
        used_margin = self._used_margin_by_strategy()
        if used_margin:
            target_name = max(
                used_margin,
                key=lambda n: safe_float(used_margin.get(n), 0.0),
            )
        elif isinstance(allocs, dict) and allocs:
            target_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
        if not target_name:
            return []

        current_weight = safe_float(
            (allocs.get(target_name) or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(target_name), dict) else 0.0
        if current_weight <= self._cost_awareness_reduce_target:
            return []

        return [{
            "type": "reallocate",
            "strategy": target_name,
            "action": "decrease",
            "target_allocation": self._cost_awareness_reduce_target,
            "reason": (
                f"cost_awareness: 手续费侵蚀过高（交易过频），降低 {target_name} 权重 "
                f"{current_weight:.0%} → {self._cost_awareness_reduce_target:.0%}"
            ),
        }]


    def _equity_mode_actions(self, decision: Dict[str, Any],
                             alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """权益状态机主动收敛：equity_emergency/equity_decline → reallocate decrease 降杠杆。

        - equity_emergency（EMERGENCY 紧急）/equity_decline（DECLINE 衰退）告警此前仅由
          EquityMonitor 生成（emergency 冻结新仓、decline 仅标 severity），orchestrator 侧
          只告警不动作。本方法补足主动收敛侧（与 _drawdown_acceleration_actions /
          _utilization_reduce_actions / _high_trading_cost_actions 同构）：权益状态进入
          紧急/衰退时，主动降低保证金占用最多（回退到 target_weight 最高）策略的权重，收敛敞口，
          而非仅靠「不再开新仓」被动等待。
        - 力度分层：emergency → emergency_reduce_target（默认0，全面清空）；decline →
          decline_reduce_target（默认0.1，谨慎收敛）。与 drawdown_acceleration（回撤深度加速）、
          downside_momentum（连续下跌持续性）区分：本方法看「权益状态机的绝对状态」。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._equity_mode_enabled:
            return []
        emergency = any(a.get("type") == "equity_emergency" for a in (alerts or []))
        decline = any(a.get("type") == "equity_decline" for a in (alerts or []))
        if not emergency and not decline:
            return []
        target = (
            self._equity_mode_emergency_reduce_target if emergency
            else self._equity_mode_decline_reduce_target
        )

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}

        target_name: Optional[str] = None
        used_margin = self._used_margin_by_strategy()
        if used_margin:
            target_name = max(
                used_margin,
                key=lambda n: safe_float(used_margin.get(n), 0.0),
            )
        elif isinstance(allocs, dict) and allocs:
            target_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
        if not target_name:
            return []

        current_weight = safe_float(
            (allocs.get(target_name) or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(target_name), dict) else 0.0
        if current_weight <= target:
            return []

        state_label = "EMERGENCY 紧急" if emergency else "DECLINE 衰退"
        return [{
            "type": "reallocate",
            "strategy": target_name,
            "action": "decrease",
            "target_allocation": target,
            "reason": (
                f"equity_mode_guard: {state_label}，降低 {target_name} 权重 "
                f"{current_weight:.0%} → {target:.0%}"
            ),
        }]


    def _utilization_reduce_actions(self, decision: Dict[str, Any],
                                    alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """资金利用率过高主动降仓：high_capital_utilization → reallocate decrease。

        - 补足资金利用率对称闭环的「过高→收敛」动作侧：此前 high_capital_utilization
          仅抑制进攻性加仓（被动门控），本方法主动降低保证金占用最多的策略权重，
          把敞口降下来，缓解强平风险。
        - 降仓对象：优先 _used_margin_by_strategy() 中占用保证金最多的策略（精准降杠杆）；
          无法获取保证金占用时回退到 allocation_plan 中 target_weight 最高的策略。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        与 low_capital_utilization→idle_cash_deploy（过低→归集）形成对称闭环。
        """
        if not self._utilization_guard_enabled:
            return []
        triggered = any(
            alert.get("type") == "high_capital_utilization"
            for alert in (alerts or [])
        )
        if not triggered:
            return []

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}

        # 降仓对象：优先保证金占用最多的策略，回退到权重最高的策略
        target_name: Optional[str] = None
        used_margin = self._used_margin_by_strategy()
        if used_margin:
            target_name = max(
                used_margin,
                key=lambda n: safe_float(used_margin.get(n), 0.0),
            )
        elif isinstance(allocs, dict) and allocs:
            target_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
        if not target_name:
            return []

        current_weight = safe_float(
            (allocs.get(target_name) or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(target_name), dict) else 0.0
        # 已足够低则无需降仓（避免无谓调仓）
        if current_weight <= self._utilization_reduce_target:
            return []

        return [{
            "type": "reallocate",
            "strategy": target_name,
            "action": "decrease",
            "target_allocation": self._utilization_reduce_target,
            "reason": (
                f"utilization_guard: 资金利用率过高，降低 {target_name} 权重 "
                f"{current_weight:.0%} → {self._utilization_reduce_target:.0%}"
            ),
        }]


    def _utilization_trend_actions(self, decision: Dict[str, Any],
                                   alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """资金利用率趋势响应：utilization_rising → 收敛保证金占用最多的策略。

        - utilization_rising 告警说明资金利用率（杠杆/敞口）连续 window 周期上升，
          即使尚未触及 high_utilization_threshold，也属「杠杆持续放大」的先行信号，
          需主动收敛敞口防强平。
        - 降仓对象：优先 _used_margin_by_strategy() 中占用保证金最多的策略（精准降杠杆）；
          无法获取保证金占用时回退到 allocation_plan 中 target_weight 最高的策略。
        - 与 _utilization_reduce_actions（阈值型，事后）对称：本方法对应趋势型（事前）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._utilization_trend_enabled:
            return []
        triggered = any(
            alert.get("type") == "utilization_rising"
            for alert in (alerts or [])
        )
        if not triggered:
            return []

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}

        # 降仓对象：优先保证金占用最多的策略，回退到权重最高的策略
        target_name: Optional[str] = None
        used_margin = self._used_margin_by_strategy()
        if used_margin:
            target_name = max(
                used_margin,
                key=lambda n: safe_float(used_margin.get(n), 0.0),
            )
        elif isinstance(allocs, dict) and allocs:
            target_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
        if not target_name:
            return []

        current_weight = safe_float(
            (allocs.get(target_name) or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(target_name), dict) else 0.0
        # 已足够低则无需降仓（避免无谓调仓）
        if current_weight <= self._utilization_trend_reduce_target:
            return []

        return [{
            "type": "reallocate",
            "strategy": target_name,
            "action": "decrease",
            "target_allocation": self._utilization_trend_reduce_target,
            "reason": (
                f"utilization_trend: 资金利用率持续上升，降低 {target_name} 权重 "
                f"{current_weight:.0%} → {self._utilization_trend_reduce_target:.0%}"
            ),
        }]


    def _diversification_actions(self, decision: Dict[str, Any],
                                 alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级分散化响应：集中度过高（HHI 跨阈值）→ 降低最高权重策略的权重。

        - 从 decision.allocation_plan.strategy_allocations 找出 target_weight 最高的策略，
          生成 reallocate decrease 动作将其降到 reduce_target（分散化）。
        - 仅当最高权重 > reduce_target 时才生成（否则已足够分散，无需动作）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        补足「组合级风险诊断→响应」的缺口（此前 high_concentration 只告警不动作）。
        """
        if not self._diversification_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        for alert in alerts or []:
            if alert.get("type") != "high_concentration":
                continue
            plan = decision.get("allocation_plan") or {}
            allocs = plan.get("strategy_allocations") or {}
            if not isinstance(allocs, dict) or not allocs:
                continue
            top_name = max(
                allocs,
                key=lambda n: safe_float(
                    (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                    0.0,
                ),
            )
            top_weight = safe_float(
                (allocs[top_name] or {}).get("target_weight"), 0.0
            ) if isinstance(allocs.get(top_name), dict) else 0.0
            if top_weight <= self._diversification_reduce_target:
                continue
            actions.append({
                "type": "reallocate",
                "strategy": top_name,
                "action": "decrease",
                "target_allocation": self._diversification_reduce_target,
                "reason": (
                    f"diversification: 集中度过高，降低 {top_name} 权重 "
                    f"{top_weight:.0%} → {self._diversification_reduce_target:.0%}"
                ),
            })
        return actions


    def _correlation_response_actions(self, decision: Dict[str, Any],
                                      alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级相关性响应：高相关 / 有效 N 侵蚀 → 降低最高权重策略的权重。

        - 从 decision.allocation_plan.strategy_allocations 找出 target_weight 最高的策略，
          生成 reallocate decrease 动作降到 reduce_target（降低相关性集中暴露）。
        - 仅当最高权重 > reduce_target 时才生成（否则已足够保守，无需动作）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        与 diversification（集中度 HHI）互补，覆盖组合级风险的相关性维度。
        """
        if not self._correlation_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        triggered = any(
            alert.get("type") in ("high_correlation", "diversification_eroding")
            for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._correlation_reduce_target:
            return []
        actions.append({
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._correlation_reduce_target,
            "reason": (
                f"correlation: 策略间高相关/有效N侵蚀，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._correlation_reduce_target:.0%}"
            ),
        })
        return actions


    def _portfolio_efficiency_actions(self, decision: Dict[str, Any],
                                      alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级资金效率响应：资金效率偏低 → 收敛最高权重策略。

        - low_capital_efficiency 告警说明组合整体资金效率（efficiency_score）低于阈值——
          费率效率、资本回报、风险调整后收益综合偏弱，资金未被高效利用。生成 reallocate
          decrease 将最高权重策略降到 reduce_target，收敛低效资金暴露、释放占用资金。
        - 与 _diversification_actions（集中度过高）、_correlation_response_actions（高相关）、
          _synergy_actions（协同劣化）、_tail_risk_actions（尾部风险）区分：前四者看组合
          结构/联动/尾部维度，本方法看「资金效率」维度（资金是否被高效利用）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_efficiency_enabled:
            return []
        triggered = any(
            alert.get("type") == "low_capital_efficiency" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_efficiency_reduce_target:
            return []
        actions: List[Dict[str, Any]] = []
        actions.append({
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_efficiency_reduce_target,
            "reason": (
                f"portfolio_efficiency: 组合资金效率偏低，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_efficiency_reduce_target:.0%}"
            ),
        })
        return actions


    def _synergy_actions(self, decision: Dict[str, Any],
                         alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级协同度响应：协同度低于阈值 → 收敛最高权重策略。

        - low_synergy 告警说明组合协同度（synergy_score）低于阈值——策略「相关且一起亏」
          （协同劣化），生成 reallocate decrease 将最高权重策略降到 reduce_target，收敛
          组合敞口防相互拖累。
        - 与 _correlation_response_actions（高相关/有效N侵蚀）区分：后者看策略间收益联动
          （相关性），本方法看综合相关性 + 盈亏同向性的「协同质量」（低协同 = 相关 + 一起亏），
          是更严重的联动风险信号。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._synergy_enabled:
            return []
        triggered = any(
            alert.get("type") == "low_synergy" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._synergy_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._synergy_reduce_target,
            "reason": (
                f"synergy: 组合协同度低于阈值，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._synergy_reduce_target:.0%}"
            ),
        }]
        return actions


    def _tail_risk_actions(self, decision: Dict[str, Any],
                           alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级尾部风险响应：high_tail_risk → 降低尾部暴露最高的策略权重。

        - high_tail_risk 告警已记录「最深回撤策略」（tail_strategy），直接对该策略生成
          reallocate decrease 降到 reduce_target，收敛尾部暴露。
        - 仅当该策略当前权重 > reduce_target 时才生成（否则已足够收敛）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        与 max_drawdown_trend_guard（单策略回撤趋势）互补，覆盖组合级回撤绝对水平维度。
        """
        if not self._tail_risk_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        for alert in alerts or []:
            if alert.get("type") != "high_tail_risk":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            info = allocs.get(strategy) if isinstance(allocs, dict) else None
            current = safe_float(info.get("target_weight"), 1.0) if isinstance(info, dict) else 1.0
            if current <= self._tail_risk_reduce_target:
                continue
            actions.append({
                "type": "reallocate",
                "strategy": strategy,
                "action": "decrease",
                "target_allocation": self._tail_risk_reduce_target,
                "reason": f"tail_risk: {alert.get('message', '')}",
            })
        return actions


    def _portfolio_resonance_actions(self, decision: Dict[str, Any],
                                     alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级风险共振响应：多维度组合风险同时恶化 → 更保守的全局收敛。

        - 组合级四子维度（相关性/权重集中/盈利集中/尾部风险）≥ resonance_threshold 个
          同时触发时，生成 reallocate decrease 将最高权重策略降到 reduce_target（默认0.1，
          比单维度 reduce_target 0.2 更保守）。
        - 与策略级 _resonance_actions（单策略多维度衰退 → 降杠杆 0.5）对称：组合级共振
          说明组合结构整体恶化，需要更大力度的收敛。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_resonance_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        triggered = any(
            alert.get("type") == "portfolio_risk_resonance" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_resonance_reduce_target:
            return []
        actions.append({
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_resonance_reduce_target,
            "reason": (
                f"portfolio_resonance: 组合级风险多维度共振，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_resonance_reduce_target:.0%}"
            ),
        })
        return actions


    def _portfolio_health_actions(self, decision: Dict[str, Any],
                                  alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级健康度阈值响应：组合整体健康度跌破健康线 → 收敛最高权重策略。

        - portfolio_health_low 告警说明组合整体健康度（overall_health_score）已跌破
          health_threshold（绝对值差），生成 reallocate decrease 将最高权重策略降到
          reduce_target，收敛组合敞口防恶化。
        - 与 _portfolio_health_trend_actions（趋势型：连续下降）区分：本方法看组合整体健康度
          的绝对水平（阈值型）；与策略级 _health_trend_actions（param_adjust 降杠杆）对称：
          策略级降单策略杠杆，组合级收敛组合敞口（无单一策略目标，故降最高权重策略）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_health_enabled:
            return []
        triggered = any(
            alert.get("type") == "portfolio_health_low" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_health_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_health_reduce_target,
            "reason": (
                f"portfolio_health: 组合整体健康度低于阈值，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_health_reduce_target:.0%}"
            ),
        }]
        return actions


    def _portfolio_health_trend_actions(self, decision: Dict[str, Any],
                                        alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级健康度趋势响应：组合整体健康度连续下降 → 收敛最高权重策略。

        - portfolio_health_deteriorating 告警说明组合整体健康度连续 window 周期下降
          （温水煮青蛙式组合级衰退），生成 reallocate decrease 将最高权重策略降到
          reduce_target，收敛组合敞口防恶化。
        - 与策略级 _health_trend_actions（param_adjust 降杠杆）对称：策略级降单策略杠杆，
          组合级收敛组合敞口（无单一策略目标，故降最高权重策略）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_health_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        triggered = any(
            alert.get("type") == "portfolio_health_deteriorating" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_health_trend_reduce_target:
            return []
        actions.append({
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_health_trend_reduce_target,
            "reason": (
                f"portfolio_health_trend: 组合整体健康度连续下降，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_health_trend_reduce_target:.0%}"
            ),
        })
        return actions


    def _portfolio_concentration_trend_actions(self, decision: Dict[str, Any],
                                               alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级集中度趋势响应：集中度连续上升 → 收敛最高权重策略。

        - portfolio_concentration_rising 告警说明组合资金配置集中度（HHI）连续 window 周期
          上升（分散度被侵蚀），生成 reallocate decrease 将最高权重策略降到 reduce_target，
          收敛集中敞口防风险堆积。
        - 与 _diversification_actions（阈值型：HHI 超阈值才收敛，事后）区分：本方法在集中度
          上升轨迹中提前收敛（事前）；与 _portfolio_health_trend_actions（健康度下降）区分：
          本方法看结构维度的集中度，后者看综合质量。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_concentration_trend_enabled:
            return []
        triggered = any(
            alert.get("type") == "portfolio_concentration_rising" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_concentration_trend_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_concentration_trend_reduce_target,
            "reason": (
                f"portfolio_concentration_trend: 组合集中度连续上升，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_concentration_trend_reduce_target:.0%}"
            ),
        }]
        return actions


    def _portfolio_correlation_trend_actions(self, decision: Dict[str, Any],
                                             alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级相关性趋势响应：相关性连续上升 → 收敛最高权重策略。

        - portfolio_correlation_rising 告警说明策略间最大成对相关性（max_pair_correlation）
          连续 window 周期上升（收益趋同、联动风险加剧），生成 reallocate decrease 将最高
          权重策略降到 reduce_target，收敛敞口防同步下跌。
        - 与 _correlation_response_actions（阈值型：max_pair 超阈值才收敛，事后）区分：
          本方法在相关性上升轨迹中提前收敛（事前）；与 _portfolio_concentration_trend_actions
          （集中度上升）区分：本方法看收益联动（相关性），后者看资金配置权重，二者正交。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_correlation_trend_enabled:
            return []
        triggered = any(
            alert.get("type") == "portfolio_correlation_rising" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_correlation_trend_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_correlation_trend_reduce_target,
            "reason": (
                f"portfolio_correlation_trend: 组合相关性连续上升，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_correlation_trend_reduce_target:.0%}"
            ),
        }]
        return actions


    def _portfolio_tail_risk_trend_actions(self, decision: Dict[str, Any],
                                           alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级尾部风险趋势响应：尾部风险连续加深 → 收敛最高权重策略。

        - tail_risk_rising 告警说明组合最深单策略回撤（tail_risk = max(max_drawdown_i)）连续
          window 周期加深（尾部暴露扩大），生成 reallocate decrease 将最高权重策略降到
          reduce_target，收敛敞口防尾部亏损扩散。
        - 与 _tail_risk_actions（阈值型：max_dd 超阈值才收敛，事后）区分：本方法在尾部风险
          加深轨迹中提前收敛（事前）；与 _max_drawdown_trend_actions（单策略回撤趋势，降单
          策略杠杆）区分：本方法看组合级最深回撤，收敛组合敞口。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_tail_risk_trend_enabled:
            return []
        triggered = any(
            alert.get("type") == "tail_risk_rising" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_tail_risk_trend_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_tail_risk_trend_reduce_target,
            "reason": (
                f"portfolio_tail_risk_trend: 组合尾部风险连续加深，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_tail_risk_trend_reduce_target:.0%}"
            ),
        }]
        return actions


    def _profit_concentration_trend_actions(self, decision: Dict[str, Any],
                                            alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级盈利集中度趋势响应：盈利来源集中度连续上升 → 收敛主导盈利策略。

        - profit_concentration_rising 告警说明组合盈利来源集中度（max(total_pnl_i)/total_pnl）
          连续 window 周期上升（单一盈利支柱风险加剧），生成 reallocate decrease 将主导盈利
          策略（告警 strategy）降到 reduce_target，收敛支柱暴露防单一支柱塌陷。
        - 与 profit_concentration_guard（阈值型：concentration 超阈值才门控，且仅抑制该支柱
          进攻不加仓、无 reallocate）区分：本方法在集中度上升轨迹中提前主动收敛主导策略权重
          （事前）；与 _portfolio_concentration_trend_actions（资金配置权重 HHI 上升，降最高权重
          策略）区分：本方法看盈利来源集中（收益结构），降主导盈利策略，后者看配置结构，正交。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._profit_concentration_trend_enabled:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "profit_concentration_rising":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            info = allocs.get(strategy) if isinstance(allocs, dict) else None
            current = safe_float(info.get("target_weight"), 1.0) if isinstance(info, dict) else 1.0
            if current <= self._profit_concentration_trend_reduce_target:
                continue
            actions.append({
                "type": "reallocate",
                "strategy": strategy,
                "action": "decrease",
                "target_allocation": self._profit_concentration_trend_reduce_target,
                "reason": (
                    f"profit_concentration_trend: 组合盈利来源集中度连续上升，降低主导盈利策略 "
                    f"{strategy} 权重 {current:.0%} → {self._profit_concentration_trend_reduce_target:.0%}"
                ),
            })
        return actions


    def _synergy_trend_actions(self, decision: Dict[str, Any],
                               alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级协同度趋势响应：协同度连续下降 → 收敛最高权重策略。

        - synergy_deteriorating 告警说明组合协同度（synergy_score）连续 window 周期下降
          （协同质量劣化轨迹），生成 reallocate decrease 将最高权重策略降到 reduce_target，
          收敛组合敞口防相互拖累。
        - 与 _synergy_actions（阈值型：跌破阈值才收敛）区分：本方法在协同度下降轨迹中提前
          收敛（事前）；与其他组合级趋势守卫（portfolio_concentration_trend 等）同构：无单一
          策略目标，故降最高权重策略。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._synergy_trend_enabled:
            return []
        triggered = any(
            alert.get("type") == "synergy_deteriorating" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._synergy_trend_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._synergy_trend_reduce_target,
            "reason": (
                f"synergy_trend: 组合协同度连续下降，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._synergy_trend_reduce_target:.0%}"
            ),
        }]
        return actions


    def _portfolio_efficiency_trend_actions(self, decision: Dict[str, Any],
                                            alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合级资金效率趋势响应：资金效率连续下降 → 收敛最高权重策略。

        - efficiency_deteriorating 告警说明组合资金效率（efficiency_score）连续 window 周期
          下降（资金利用效率劣化轨迹），生成 reallocate decrease 将最高权重策略降到
          reduce_target，收敛低效资金暴露、释放占用资金。
        - 与 _portfolio_efficiency_actions（阈值型：跌破阈值才收敛）区分：本方法在资金效率
          下降轨迹中提前收敛（事前）；与其他组合级趋势守卫（synergy_trend 等）同构：无单一
          策略目标，故降最高权重策略。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._portfolio_efficiency_trend_enabled:
            return []
        triggered = any(
            alert.get("type") == "efficiency_deteriorating" for alert in (alerts or [])
        )
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._portfolio_efficiency_trend_reduce_target:
            return []
        actions: List[Dict[str, Any]] = [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._portfolio_efficiency_trend_reduce_target,
            "reason": (
                f"portfolio_efficiency_trend: 组合资金效率连续下降，降低 {top_name} 权重 "
                f"{top_weight:.0%} → {self._portfolio_efficiency_trend_reduce_target:.0%}"
            ),
        }]
        return actions


    def _goal_planning_actions(self, decision: Dict[str, Any],
                               alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """目标导向规划动作：据收益/回撤约束动态调整风险。

        - goal_reached（收益达标）→ 复用 profit_take_close 落袋减仓（低风险自动执行）。
        - near_drawdown_limit（接近回撤约束）→ 对每个策略生成 reallocate 减配动作，
          目标权重回落到 risk_response 的 defensive 目标（完全自主模式下降仓防守）。
        """
        if not self._goal_planning_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        for alert in alerts or []:
            atype = alert.get("type")
            if atype == "goal_reached":
                actions.append({
                    "type": "profit_take_close",
                    "close_ratio": self._goal_reached_reduce_target,
                    "reason": (
                        f"goal_planning: 收益达标 {alert.get('return_pct', 0):.1%}，"
                        f"落袋 {self._goal_reached_reduce_target:.0%} 仓位"
                    ),
                })
            elif atype == "near_drawdown_limit":
                for name in decision.get("strategy_names") or []:
                    actions.append({
                        "type": "reallocate",
                        "strategy": name,
                        "action": "decrease",
                        "target_allocation": self._risk_response_reduce_target,
                        "reason": (
                            f"goal_planning: 回撤接近约束，策略 {name} 降仓防守"
                        ),
                    })
        return actions


    def _symbol_param_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """逐币种精细杠杆守卫动作：单币种浮亏超阈值 → 该币种单独下调 leverage_default。

        与 _param_adjust_actions 区分：后者按「策略」维度降杠杆（strategy-level），
        本方法按「币种」维度精细下调（symbol-level），落到 currencies.symbol_overrides，
        实现 ARB 等币种在 tier 默认参数之上单独定制更精细的杠杆。复用 param_adjust
        低风险自动执行通道（scheduler 的 _param_adjust_deployer 支持 symbol 维度落地）。
        """
        if not self._symbol_param_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        for alert in alerts or []:
            if alert.get("type") != "symbol_losing":
                continue
            symbol = alert.get("symbol")
            if not symbol:
                continue
            # 冷却期内不重复下调（与 min_interval_cycles 同构：控频率防反复降杠杆）
            cd = self._symbol_leverage_cooldown.get(symbol)
            if cd is not None and self._symbol_cooldown_cycles > 0:
                if self._cycle_count - cd < self._symbol_cooldown_cycles:
                    continue
            # 当前有效杠杆（含 symbol_overrides 覆盖），向下夹紧到 min_leverage
            try:
                from configs.settings import get_symbol_config
                ts = get_symbol_config(symbol, self.config)
            except Exception:
                ts = {}
            cur = safe_float(ts.get("leverage_default"), safe_float(alert.get("leverage"), 0.0))
            if cur <= 0:
                cur = 1.0
            new_lev = max(self._symbol_min_leverage, cur - self._symbol_reduce_leverage_step)
            if new_lev >= cur:
                continue  # 已在杠杆下限，不再下调
            self._symbol_leverage_cooldown[symbol] = self._cycle_count
            actions.append({
                "type": "param_adjust",
                "symbol": symbol,
                "param": "leverage_default",
                "value": new_lev,
                "reason": (
                    f"symbol_param_guard: {symbol} 浮亏 {safe_float(alert.get('upl'), 0.0):.2f} "
                    f"超阈值，杠杆 {cur:.0f}x -> {new_lev:.0f}x"
                ),
            })
        return actions


    def _spot_hold_actions(
        self,
        alerts: List[Dict[str, Any]],
        executable_strategies: Optional[set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """现货持有守卫动作：spot_overweight / spot_profit → reallocate decrease 收敛现货。

        - 现货过度分散（持币种类超限）或现货累计盈利达标时，降低现货策略
          （spot_grid/spot_martingale）资金权重到 reduce_target，兑现「现货不占用
          过多资金、稳步增长」。
        - 复用 reallocate 高风险通道，autonomous 模式受 Kill Switch 约束。
        - 若调用方提供本周期可执行策略集合，跳过未纳入资金计划的现货策略；
          保留原告警，避免 AGI 生成必然被执行层拒绝的伪动作。
        """
        if not self._spot_hold_guard_enabled:
            return []
        triggered = {a.get("type") for a in alerts or []}
        if not ({"spot_overweight", "spot_profit", "spot_loss"} & triggered):
            return []
        actions: List[Dict[str, Any]] = []
        if "spot_overweight" in triggered:
            reason = "spot_hold_guard: 现货过度分散，收敛敞口"
        elif "spot_loss" in triggered:
            reason = "spot_hold_guard: 现货累计亏损达标，止损回收资金到合约"
        else:
            reason = "spot_hold_guard: 现货累计盈利达标，止盈落袋"
        eligible = self._spot_strategies
        if executable_strategies is not None:
            eligible = [s for s in eligible if s in executable_strategies]
            skipped = sorted(set(self._spot_strategies) - set(eligible))
            if skipped:
                logger.info(
                    "[AGI-Act] spot hold reallocation skipped for strategies "
                    "outside the active allocation plan: {}",
                    skipped,
                )
        for s in eligible:
            actions.append({
                "type": "reallocate",
                "strategy": s,
                "action": "decrease",
                "target_allocation": self._spot_reduce_target,
                "reason": reason,
            })
        return actions


    def _hourly_pnl_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """每小时盈利效率守卫动作：hourly_pnl_negative → reallocate decrease 收敛资金权重。"""
        return self._simple_reduce_actions(
            self._hourly_pnl_guard_enabled,
            alerts,
            "hourly_pnl_negative",
            self._hourly_reduce_target,
            "hourly_pnl_guard",
        )


    def _trade_frequency_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """交易频率守卫动作：high_trade_frequency → reallocate decrease 收敛资金权重。"""
        return self._simple_reduce_actions(
            self._trade_frequency_enabled,
            alerts,
            "high_trade_frequency",
            self._trade_frequency_reduce_target,
            "trade_frequency_guard",
        )


    def _health_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """健康度趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控）。

        - 与 _param_adjust_actions 区分：前者响应「已 F / 已趋势恶化」（事后），
          本方法响应「health_deteriorating」告警（健康度连续下降、仍处 B/C 级时），
          在策略真正掉到 F 之前收敛敞口。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._health_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "health_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._health_trend_leverage,
                "reason": f"health_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _win_rate_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """胜率趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控）。

        - 与 _health_trend_actions 互补：后者看综合健康度（含 PnL/回撤/Sharpe），
          本方法单看胜率趋势——一个策略可能 PnL 正、健康度 A/B 但胜率持续下滑
          （赢少输多但单笔赢大于输），此时综合健康度尚未恶化，但策略实际已在劣化。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._win_rate_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "win_rate_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._win_rate_trend_leverage,
                "reason": f"win_rate_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _win_rate_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """胜率绝对值守卫动作：low_win_rate → param_adjust 提前降杠杆（阈值型风控）。

        - 与 _win_rate_trend_actions（连续下降，趋势型）区分：本方法看「绝对阈值」——
          胜率已低于 min_win_rate 但尚未连续下降（可能长期在低位徘徊）时也应降杠杆收敛，
          构成胜率维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        - 同一策略去重，只生成一条降杠杆动作。
        """
        if not self._win_rate_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_win_rate":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._win_rate_guard_leverage,
                "reason": f"win_rate_guard: {alert.get('message', '')}",
            })
        return actions


    def _sharpe_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """夏普趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控）。

        - 与 _health_trend_actions / _win_rate_trend_actions 互补：
          health_trend 看综合健康度，win_rate_trend 看胜率频率，本方法看风险调整后收益。
          夏普下降意味着策略在承担更多风险获取同等收益——一个策略可能胜率高、
          PnL 正、健康度 A/B 但夏普持续下滑（波动增大），此时其他守卫尚未告警，
          但策略实际已在劣化（单位风险收益递减）。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._sharpe_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "sharpe_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._sharpe_trend_leverage,
                "reason": f"sharpe_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _sharpe_ratio_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """夏普比率绝对阈值动作：negative_sharpe → param_adjust 提前降杠杆（事前风控）。

        - 与 _sharpe_trend_actions（连续下降，趋势型）区分：本方法看「绝对阈值」——负夏普
          （风险调整后负收益）是纯亏损硬信号，即使未连续下降也应提前收敛敞口，避免在
          硬冻结/深度回撤前继续「承担风险却负收益」。构成夏普维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._sharpe_ratio_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "negative_sharpe":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._sharpe_ratio_leverage,
                "reason": f"sharpe_ratio_guard: {alert.get('message', '')}",
            })
        return actions


    def _consecutive_losses_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """连续亏损收敛动作：strategy_losing_streak → param_adjust 提前降杠杆（事前风控）。

        - 与事前风控三子守卫（health_trend/win_rate_trend/sharpe_trend）互补：
          三者看趋势（连续下降），本方法看阈值（consecutive_losses 直接达 loss_threshold）。
          连续亏损是亏损侧的硬信号——即使健康度/胜率/夏普尚未趋势恶化，连续亏损达阈值
          即应提前收敛敞口，避免在硬冻结（≥5）前继续放大亏损。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._consecutive_losses_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "strategy_losing_streak":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._consecutive_losses_leverage,
                "reason": f"consecutive_losses_guard: {alert.get('message', '')}",
            })
        return actions


    def _stop_loss_frequency_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """止损频率收敛动作：high_stop_loss_rate → param_adjust 提前降杠杆（事前风控）。

        - 与 _consecutive_losses_actions（连续亏损达阈值）互补：后者看连败（亏损连续），
          本方法看止损占比（即使亏损不连续，止损交易占比过高也说明入场时机差）。止损频繁
          往往是「追高开多/追低开空」的直接结果——收敛杠杆倒逼改善入场时机。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._stop_loss_frequency_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "high_stop_loss_rate":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._stop_loss_frequency_leverage,
                "reason": f"stop_loss_frequency_guard: {alert.get('message', '')}",
            })
        return actions


    def _take_profit_ratio_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """止盈止损比收敛动作：low_take_profit_ratio → param_adjust 提前降杠杆（事前风控）。

        - 与 _stop_loss_frequency_actions（止损率过高，看入场时机差）互补：后者看「止损占比」，
          本方法看「止盈/止损比」（离场质量）——策略善止损不善止盈、赚的时候不落袋，收敛杠杆
          倒逼改善离场纪律。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._take_profit_ratio_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_take_profit_ratio":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._take_profit_ratio_leverage,
                "reason": f"take_profit_ratio_guard: {alert.get('message', '')}",
            })
        return actions


    def _win_loss_ratio_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """盈亏比收敛动作：low_win_loss_ratio → param_adjust 提前降杠杆（事前风控）。

        - 与 _take_profit_ratio_actions（止盈止损笔数比，看离场「笔数」质量）互补：本方法看
          「单笔盈亏金额结构」——平均盈利相对平均亏损过小（小赚大亏），是追涨杀跌的典型盈亏
          特征，收敛杠杆倒逼改善盈亏结构。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._win_loss_ratio_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_win_loss_ratio":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._win_loss_ratio_leverage,
                "reason": f"win_loss_ratio_guard: {alert.get('message', '')}",
            })
        return actions


    def _take_profit_pnl_ratio_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """止盈止损盈亏金额比收敛动作：low_take_profit_pnl_ratio → param_adjust 提前降杠杆。

        - 与 _take_profit_ratio_actions（止盈/止损笔数比）、_win_loss_ratio_actions（单笔盈亏金额比）
          互补：本方法看「累计金额」——止盈单总赚的少于止损单总亏的（盈利单轻仓、亏损单重仓），
          是追涨杀跌的仓位管理特征，收敛杠杆倒逼改善仓位纪律。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._take_profit_pnl_ratio_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_take_profit_pnl_ratio":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._take_profit_pnl_ratio_leverage,
                "reason": f"take_profit_pnl_ratio_guard: {alert.get('message', '')}",
            })
        return actions


    def _risk_adjusted_contribution_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """风险调整后贡献守卫动作：low_risk_adjusted_contribution → param_adjust 提前降杠杆。

        - 与 _max_drawdown_trend_actions（回撤深度趋势，事前）、tail_risk_guard（回撤绝对水平，
          阈值）区分：本方法看「风险调整后贡献」（PnL/MaxDD 比值）——策略仍盈利但盈利相对
          所承受回撤过少（小赚大扛），是风险收益比失衡，收敛杠杆倒逼改善盈亏质量。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._risk_adjusted_contribution_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_risk_adjusted_contribution":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._risk_adjusted_contribution_leverage,
                "reason": f"risk_adjusted_contribution_guard: {alert.get('message', '')}",
            })
        return actions


    def _strategy_staleness_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略休眠资金回收动作：strategy_stale → reallocate decrease 回收闲置资金。"""
        return self._simple_reduce_actions(
            self._strategy_staleness_enabled,
            alerts,
            "strategy_stale",
            self._strategy_staleness_reclaim_target,
            "strategy_staleness_guard",
        )


    def _health_crash_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """健康度骤降动作：health_crash → param_adjust 提前降杠杆（急信号）。

        - 与 _health_trend_actions（连续 window 周期渐降，慢信号）区分：本方法响应「单周期
          骤降」（delta_health 暴跌），在健康度突然恶化时立即收敛，不必等待连续下降确认。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._health_crash_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "health_crash":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._health_crash_leverage,
                "reason": f"health_crash_guard: {alert.get('message', '')}",
            })
        return actions


    def _net_exposure_actions(self, decision: Dict[str, Any],
                              alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合多空净敞口响应：directional_imbalance → 降低最高权重策略敞口。

        - 方向性失衡（净敞口占毛敞口比例过高）时，降低保证金占用最多（回退到 target_weight
          最高）策略的权重，收敛组合单边敞口，避免过度单边押注。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._net_exposure_enabled:
            return []
        triggered = any(a.get("type") == "directional_imbalance" for a in (alerts or []))
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._net_exposure_reduce_target:
            return []
        return [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._net_exposure_reduce_target,
            "reason": "net_exposure_guard: 组合方向性失衡，收敛最高权重策略敞口",
        }]


    def _account_leverage_actions(self, decision: Dict[str, Any],
                                  alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """账户级高杠杆响应：high_account_leverage → 降低最高权重策略敞口。

        - 账户级杠杆逼近 max_total_leverage（soft_threshold_ratio 触发）时，降低保证金占用
          最多（回退到 target_weight 最高）策略的权重，事前收敛总敞口，避免触发
          account_manager 硬性减仓（市场单、有滑点损失）。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._account_leverage_enabled:
            return []
        triggered = any(a.get("type") == "high_account_leverage" for a in (alerts or []))
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._account_leverage_reduce_target:
            return []
        return [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._account_leverage_reduce_target,
            "reason": "account_leverage_guard: 账户杠杆逼近上限，收敛最高权重策略敞口",
        }]


    def _pending_margin_actions(self, decision: Dict[str, Any],
                                alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """挂单保证金响应：high_pending_margin → 降低最高权重策略敞口。

        - 挂单锁定保证金占权益比例过高（大量未成交挂单，如网格密集挂单）时，降低保证金占用
          最多（回退到 target_weight 最高）策略的权重，事前收敛总敞口，避免挂单成交后敞口突增。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._pending_margin_enabled:
            return []
        triggered = any(a.get("type") == "high_pending_margin" for a in (alerts or []))
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._pending_margin_reduce_target:
            return []
        return [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._pending_margin_reduce_target,
            "reason": "pending_margin_guard: 隐性挂单敞口过高，收敛最高权重策略敞口",
        }]


    def _stress_actions(self, decision: Dict[str, Any],
                        alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合压力测试响应：stress_test_failed → 降低最高权重策略敞口。

        - 尾部压力测试失败（压力损失占权益超预算）时，降低最高权重策略权重，收敛总敞口。
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        """
        if not self._stress_guard_enabled:
            return []
        triggered = any(a.get("type") in ("stress_test_failed", "severe_stress_test_failed")
                        for a in (alerts or []))
        if not triggered:
            return []
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if not isinstance(allocs, dict) or not allocs:
            return []
        top_name = max(
            allocs,
            key=lambda n: safe_float(
                (allocs[n] or {}).get("target_weight") if isinstance(allocs[n], dict) else 0.0,
                0.0,
            ),
        )
        top_weight = safe_float(
            (allocs[top_name] or {}).get("target_weight"), 0.0
        ) if isinstance(allocs.get(top_name), dict) else 0.0
        if top_weight <= self._stress_reduce_target:
            return []
        return [{
            "type": "reallocate",
            "strategy": top_name,
            "action": "decrease",
            "target_allocation": self._stress_reduce_target,
            "reason": "portfolio_stress_guard: 尾部压力测试失败，收敛最高权重策略敞口",
        }]


    def _volatility_budget_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """组合波动率预算动作：volatility_over_budget → param_adjust 提前降杠杆。

        - 与 _volatility_trend_actions（波动率连续上升，趋势型）互补：本方法看「绝对阈值」——
          单笔盈亏标准差超预算即收敛，不必等待连续上升确认，构成波动率维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._volatility_budget_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "volatility_over_budget":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._volatility_budget_leverage,
                "reason": f"volatility_budget_guard: {alert.get('message', '')}",
            })
        return actions


    def _profit_factor_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """盈亏比趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控）。

        - 与 _health_trend_actions / _win_rate_trend_actions / _sharpe_trend_actions 互补：
          health_trend 看综合健康度，win_rate_trend 看胜率频率，sharpe_trend 看风险调整后收益，
          本方法看盈亏幅度比（profit_factor）。profit_factor 下降意味着策略在「赢的幅度
          相对输的幅度」收窄——即使胜率高、PnL 正、健康度 A/B，盈亏比持续下滑也说明
          策略盈利质量在恶化（赢小输大），是独立于夏普的又一先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._profit_factor_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "profit_factor_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._profit_factor_trend_leverage,
                "reason": f"profit_factor_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _profit_factor_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """盈亏比绝对阈值动作：low_profit_factor → param_adjust 提前降杠杆（事前风控）。

        - 与 _profit_factor_trend_actions（连续下降，趋势型）区分：本方法看「绝对阈值」——盈亏比
          长期 <1（总亏损超过总盈利，已实现净亏损）是纯亏损硬信号，即使未连续下降也应提前收敛
          敞口，避免在硬冻结/深度回撤前继续「频繁交易消耗资金」。构成盈亏比维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._profit_factor_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_profit_factor":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._profit_factor_guard_leverage,
                "reason": f"profit_factor_guard: {alert.get('message', '')}",
            })
        return actions


    def _max_drawdown_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """最大回撤趋势外推动作：连续加深 → param_adjust 提前降杠杆（事前风控）。

        - 与前四子守卫（health_trend/win_rate_trend/sharpe_trend/profit_factor_trend）互补：
          前四子看收益质量维度（综合健康度/胜率频率/风险调整收益/盈亏幅度比），
          本方法看风险深度维度（max_drawdown）。max_drawdown 连续加深意味着策略在承担
          更大风险获取同等收益——即使收益指标全部健康，回撤持续扩大也说明风险敞口
          在劣化，是收益维度守卫无法捕获的独立先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._max_drawdown_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "max_drawdown_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._max_drawdown_trend_leverage,
                "reason": f"max_drawdown_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _max_drawdown_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """最大回撤绝对值守卫动作：high_max_drawdown → param_adjust 提前降杠杆（阈值型风控）。

        - 与 _max_drawdown_trend_actions（连续加深，趋势型）区分：本方法看「绝对阈值」——
          max_drawdown 已超过阈值但尚未连续加深（可能长期在高位徘徊未恢复）时也应降杠杆收敛，
          构成回撤深度维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        - 同一策略去重，只生成一条降杠杆动作。
        """
        if not self._max_drawdown_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "high_max_drawdown":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._max_drawdown_guard_leverage,
                "reason": f"max_drawdown_guard: {alert.get('message', '')}",
            })
        return actions


    def _drawdown_duration_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """回撤持续时间趋势外推动作：连续拉长 → param_adjust 提前降杠杆（事前风控）。

        - 与 _max_drawdown_trend_actions（回撤「深度」连续加深）互补：后者看回撤幅度，
          本方法看回撤「时长」（max_drawdown_duration_hours）。回撤时长连续拉长意味着策略
          长时间无法收复前高、恢复能力下降——即使回撤不深，资金被套牢也是「资金时间价值」
          的损失，是回撤深度守卫无法捕获的独立先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._drawdown_duration_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "drawdown_duration_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._drawdown_duration_trend_leverage,
                "reason": f"drawdown_duration_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _drawdown_duration_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """回撤持续时间绝对阈值动作：long_drawdown_duration → param_adjust 提前降杠杆（事前风控）。

        - 与 _drawdown_duration_trend_actions（连续拉长，趋势型）区分：本方法看「绝对阈值」——最长
          回撤持续已达阈值（恢复能力差、资金被套牢过久）是「资金时间价值」的硬信号，即使未连续
          拉长也应提前收敛敞口。构成回撤持续维度「阈值 + 趋势」双层（与回撤深度双层对称）。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._drawdown_duration_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "long_drawdown_duration":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._drawdown_duration_guard_leverage,
                "reason": f"drawdown_duration_guard: {alert.get('message', '')}",
            })
        return actions


    def _capital_return_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """资本回报率趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控，第六子）。

        - 与前五子守卫互补：前五子看策略自身收益/风险质量（health 综合/win_rate 频率/
          sharpe 单位风险收益/profit_factor 盈亏幅度/max_drawdown 回撤深度），本方法看
          「资本配置效率」（pnl_per_capital_pct = PnL / 配置资本）。资本回报率连续下降
          意味着单位资本产出在递减——即使策略健康度 A/B（盈利、低回撤），配置过多资本
          也会导致资本效率恶化，是收益/风险维度守卫无法捕获的独立先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._capital_return_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "capital_return_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._capital_return_trend_leverage,
                "reason": f"capital_return_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _capital_return_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """资本回报率阈值动作：capital_return_low → param_adjust 降杠杆收敛。

        - 与 _capital_return_trend_actions（连续下降，趋势型）互补：本方法看「绝对阈值」——
          单位资本产出低于阈值即收敛，不必等待连续下降确认，构成资本效率维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._capital_return_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "capital_return_low":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._capital_return_leverage,
                "reason": f"capital_return_guard: {alert.get('message', '')}",
            })
        return actions


    def _volatility_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """波动率趋势外推动作：连续上升 → param_adjust 提前降杠杆（事前风控，第七子）。

        - 与前六子守卫互补：前六子看收益质量（health 综合/win_rate 频率/sharpe 单位风险收益/
          profit_factor 盈亏幅度）、风险深度（max_drawdown）、资本效率（capital_return），
          本方法看「绝对不确定性」（volatility = 单笔盈亏标准差）。波动率连续上升意味着单笔
          盈亏离散度扩大——即使策略 PnL 正、胜率高、健康度 A/B、夏普持平，承担更多不确定性
          换取同等收益也是独立衰退模式，是前六子（含夏普比值）无法捕获的。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._volatility_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "volatility_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._volatility_trend_leverage,
                "reason": f"volatility_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _pnl_momentum_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """PnL 动量趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控）。

        - 与七子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/capital_return/volatility）
          互补：本方法看「PnL 动量」——trend_pnl_7d_vs_30d 连续下降意味着策略近期盈利动能相对
          中期持续衰竭（虽仍盈利但增长停滞），是「从盈利走向转亏」的先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._pnl_momentum_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "pnl_momentum_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._pnl_momentum_trend_leverage,
                "reason": f"pnl_momentum_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _pnl_momentum_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """PnL 动量绝对阈值动作：pnl_momentum_faded → param_adjust 提前降杠杆（事前风控）。

        - 与 _pnl_momentum_trend_actions（连续下降，趋势型）区分：本方法看「绝对阈值」——动量已衰减到
          阈值以下（近期盈利动能相对中期明显减弱）是「增长动能衰竭」的硬信号，即使未连续下降也应提前
          收敛。与 strategy_declining（需 grade D/F）区分：本方法不看健康度。构成 PnL 动量「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._pnl_momentum_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "pnl_momentum_faded":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._pnl_momentum_guard_leverage,
                "reason": f"pnl_momentum_guard: {alert.get('message', '')}",
            })
        return actions


    def _pnl_per_trade_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """单笔期望值趋势外推动作：连续下降 → param_adjust 提前降杠杆（事前风控）。

        - 与九子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/drawdown_duration/capital_return/
          volatility/pnl_momentum）互补：本方法看「单笔期望值」——pnl_per_trade 连续下降意味着策略
          每笔交易价值持续萎缩（靠更多交易堆砌总利润，规模换质量），是「交易质量恶化」的先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._pnl_per_trade_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "pnl_per_trade_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._pnl_per_trade_trend_leverage,
                "reason": f"pnl_per_trade_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _pnl_per_trade_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """单笔期望值绝对值守卫动作：low_pnl_per_trade → param_adjust 提前降杠杆（阈值型风控）。

        - 与 _pnl_per_trade_trend_actions（连续下降，趋势型）区分：本方法看「绝对阈值」——
          pnl_per_trade 已低于 min_pnl_per_trade 但尚未连续下降（可能长期在低位徘徊）时也应
          降杠杆收敛，构成单笔期望值维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        - 同一策略去重，只生成一条降杠杆动作。
        """
        if not self._pnl_per_trade_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "low_pnl_per_trade":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._pnl_per_trade_guard_leverage,
                "reason": f"pnl_per_trade_guard: {alert.get('message', '')}",
            })
        return actions

    # ─────────────────────────────────────────────────────────────
    # 前瞻盈利推算与盈亏归因（pnl_projection）
    # ─────────────────────────────────────────────────────────────


    def _delta_pnl_trend_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """边际盈亏趋势外推动作：连续为负 → param_adjust 提前降杠杆（事前风控）。

        - 与十子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/drawdown_duration/capital_return/
          volatility/pnl_momentum/pnl_per_trade）互补：本方法看「边际盈亏」——delta_pnl 连续为负
          意味着策略最近持续失血（即使累计 total_pnl 仍为正，近期也在亏），是「从盈利转亏损」的
          周期级先行指标。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._delta_pnl_trend_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "delta_pnl_deteriorating":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._delta_pnl_trend_leverage,
                "reason": f"delta_pnl_trend_guard: {alert.get('message', '')}",
            })
        return actions


    def _delta_pnl_guard_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """单周期亏损急跌动作：delta_pnl_spike → param_adjust 提前降杠杆（事前风控）。

        - 与 _delta_pnl_trend_actions（连续 N 周期为负，趋势型）区分：本方法看「绝对阈值」——单周期
          大额急跌（|delta_pnl|/equity ≥ loss_threshold）是突发大幅亏损的硬信号，即使未连续为负也应
          提前收敛敞口。构成边际盈亏维度「阈值 + 趋势」双层。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._delta_pnl_guard_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "delta_pnl_spike":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._delta_pnl_guard_leverage,
                "reason": f"delta_pnl_guard: {alert.get('message', '')}",
            })
        return actions


    def _resonance_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """多守卫共振收敛动作：multi_guard_resonance → param_adjust 升级降杠杆（事前风控）。

        - 与六子守卫（单维度趋势衰退 → 降杠杆 1.0）区分：本方法响应「多维度同时衰退」，
          降杠杆力度更大（resonance_leverage 默认0.5），因为多维度共振衰退意味着策略在
          多个独立维度同时劣化，风险远高于单维度衰退，需要更大力度的敞口收敛。
        - 复用 param_adjust 低风险自动执行通道（scheduler 热重载杠杆），不直接下单。
        """
        if not self._resonance_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "multi_guard_resonance":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": self._resonance_leverage,
                "reason": f"resonance_guard: {alert.get('message', '')}",
            })
        return actions


    def _self_heal_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """风险自愈闭环：冻结策略观察期/缩量试探 → self_heal 事件（通知型）。

        将「自动解冻状态机」的进展（观察期等待 / 缩量试探中）显式化为动作，
        使自愈进程可被决策溯源历史与 Dashboard 追踪。该动作为通知型，不触碰资金。
        """
        actions: List[Dict[str, Any]] = []
        for alert in alerts or []:
            atype = alert.get("type")
            strategy = alert.get("strategy")
            if atype in ("strategy_probing", "strategy_frozen_observing") and strategy:
                actions.append({
                    "type": "self_heal",
                    "strategy": strategy,
                    "reason": f"self_heal:{atype}: {alert.get('message', '')}",
                })
        return actions


    def _strategy_lifecycle_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """自主策略生命周期管理：永久冻结/休眠 → strategy_pause 动作。

        - strategy_permanently_frozen（试探耗尽，需人工）→ 暂停停开新仓。
        - strategy_dormant（休眠）→ 暂停回收算力/资金。
        均属降风险方向，由 RestrictedExecutionChannel 低风险自动执行。
        """
        if not self._strategy_lifecycle_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            atype = alert.get("type")
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            if atype == "strategy_permanently_frozen" and self._pause_permanently_frozen:
                pass
            elif atype == "strategy_dormant" and self._pause_dormant:
                pass
            else:
                continue
            seen.add(strategy)
            actions.append({
                "type": "strategy_pause",
                "strategy": strategy,
                "reason": f"strategy_lifecycle:{atype}: {alert.get('message', '')}",
            })
            # 记录 AGI 已暂停策略，供健康度改善后自主恢复（_strategy_resume_actions）
            self._paused_strategies.add(str(strategy))
        return actions


    def _strategy_resume_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """自主策略恢复：AGI 暂停过的策略健康度改善 → strategy_resume 动作。

        - 仅恢复本实例此前生成过 strategy_pause 的策略（_paused_strategies 追踪），
          避免误恢复从未被 AGI 暂停的策略。
        - 触发条件：
          1) strategy_recovered（健康度改善至 A/B）alert；
          2) strategy_health_insufficient（样本不足，grade N/A）alert ——
             数据不足以判定健康度时，不应维持「因健康度差而暂停」的锁存状态，
             否则暂停→无新交易→健康度永远无法改善→永久死锁。
        - 生成 resume 后从集合移除（幂等：同周期只恢复一次）。
        由 RestrictedExecutionChannel 低风险自动执行（strategy_manager.resume_strategy
        有 P2-12 prelaunch_gate 兜底），不直接下单。
        """
        if not self._strategy_lifecycle_enabled or not self._resume_recovered:
            return []
        actions: List[Dict[str, Any]] = []
        resume_types = {"strategy_recovered", "strategy_health_insufficient"}
        for alert in alerts or []:
            if alert.get("type") not in resume_types:
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy not in self._paused_strategies:
                continue
            self._paused_strategies.discard(strategy)
            # 策略恢复开仓 → 重置回吐峰值，新周期从零计起，避免陈旧峰值立即重新触发回吐
            if self._give_back_peak_reset_on_resume:
                self._strategy_pnl_peak[str(strategy)] = 0.0
                self._give_back_peak_last_decay_cycle.pop(str(strategy), None)
            actions.append({
                "type": "strategy_resume",
                "strategy": strategy,
                "reason": f"strategy_lifecycle: {alert.get('message', '健康度/样本条件满足，恢复开仓')}",
            })
        return actions


