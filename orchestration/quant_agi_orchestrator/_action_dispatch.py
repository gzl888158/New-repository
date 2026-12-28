"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
from typing import Any, Dict, List, Optional

from loguru import logger

from decision.rl_agent import StateEncoding
from risk.dynamic_allocator import MarketRegime
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict
from ._range_strategy import _enabled_strategy_names
# r285: 外部同步/手工占位标签不属于资金池策略，不得生成或参与 AGI 权重调仓仲裁
_PLACEHOLDER_STRATEGIES = frozenset({"sync", "unknown", "manual_override"})
def _is_placeholder_strategy(strategy: Any) -> bool:
    return str(strategy or "").strip().lower() in _PLACEHOLDER_STRATEGIES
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




class ActionDispatchMixin:
    """Auto-decomposed mixin."""

    def _act(self, decision: Dict[str, Any], alerts: List[Dict[str, Any]],
             projection: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        actions: List[Dict[str, Any]] = []

        # 慢尺度（strategic）：战略性决策仅在慢周期执行，避免短窗口噪声震荡
        slow = self._is_slow_cycle()
        self._last_timescale = "slow" if slow else "fast"

        plan = decision.get("allocation_plan") or {}
        if slow:
            for a in plan.get("auto_actions") or []:
                actions.append({"type": "allocation_auto_action", "detail": str(a)})
            for r in plan.get("recommendations") or []:
                actions.append({"type": "allocation_recommendation", "detail": str(r)})

            for s in decision.get("reallocation_suggestions") or []:
                actions.append({
                    "type": "reallocate",
                    "strategy": s.get("strategy"),
                    "action": s.get("action"),
                    "target_allocation": s.get("target_allocation"),
                    "reason": s.get("reason"),
                })

        # 快尺度（tactical）：以下动作每个周期都评估，保证风险响应/落袋的及时性
        # 低风险闲置资金自动归集：仅流入 A/B 级核心策略（无需人工确认）
        actions.extend(self._idle_cash_deploy_actions(decision, alerts))

        # 账户级收益检测自动平仓：profit_take_signal → profit_take_close 动作（低风险自动执行）
        for alert in alerts or []:
            if alert.get("type") == "profit_take_signal":
                actions.append({
                    "type": "profit_take_close",
                    "close_ratio": safe_float(alert.get("close_ratio"), 0.0),
                    "unrealized_pnl_pct": safe_float(alert.get("unrealized_pnl_pct"), 0.0),
                    "reason": alert.get("message"),
                })

        # 主动风控响应：诊断到风险策略时主动减配（而非仅告警）
        actions.extend(self._risk_reduce_actions(alerts))

        # 资金利用率过高收敛：敞口过高 → 主动降低保证金占用最多的策略权重（对称闭环）
        actions.extend(self._utilization_reduce_actions(decision, alerts))

        # 资金利用率趋势外推：杠杆/敞口持续放大 → 提前收敛（与阈值型 utilization_guard 对称）
        actions.extend(self._utilization_trend_actions(decision, alerts))

        # r276: AGI 接管利用率分配——按利用率缺口/容量/策略目标产出有界 reallocate
        actions.extend(self._utilization_allocation_actions(decision, alerts))

        # 利润回吐保护：浮盈从峰值回吐超阈值 → 减仓锁利（收益侧闭环）
        actions.extend(self._give_back_actions(alerts))

        # 策略级浮亏止损：单策略浮亏超阈值 → 止损减仓（亏损侧闭环，与收益侧对称）
        actions.extend(self._unrealized_loss_actions(alerts))

        # 策略级已实现亏损：已平仓交易累计永久损失超阈值 → 收敛资金权重
        actions.extend(self._realized_loss_actions(alerts))

        # 策略级浮亏加深趋势：浮亏连续加深 → 提前止损（亏损侧趋势，与收益侧 give_back 对称）
        actions.extend(self._unrealized_loss_trend_actions(decision, alerts))

        # 策略级手续费率守卫：单策略手续费侵蚀过高 → 降低过度交易策略权重（消除频繁交易）
        actions.extend(self._strategy_fee_ratio_actions(decision, alerts))

        # 策略级资金费率守卫：单策略资金费侵蚀过高 → 收敛持仓过久策略（持仓时间成本）
        actions.extend(self._funding_cost_actions(decision, alerts))

        # 策略级执行质量成本守卫：单策略滑点/点差侵蚀过高 → 收敛执行质量差策略（执行成本）
        actions.extend(self._execution_cost_actions(decision, alerts))

        # 策略级手续费率趋势：手续费率连续上升 → 提前降频收敛（消除频繁交易的事前预警）
        actions.extend(self._strategy_fee_ratio_trend_actions(decision, alerts))

        # 策略级资金费率趋势：资金费率连续上升 → 提前收敛持仓（持仓时间成本的事前预警）
        actions.extend(self._funding_cost_trend_actions(decision, alerts))

        # 策略级执行成本趋势：执行成本率连续上升 → 提前收敛敞口（执行质量的事前预警）
        actions.extend(self._execution_cost_trend_actions(decision, alerts))

        # 浮盈占比过高：单策略账面盈利靠浮盈支撑 → 减仓锁定浮盈（收益侧闭环，与亏损侧对称）
        actions.extend(self._unrealized_profit_ratio_actions(decision, alerts))

        # 浮盈占比趋势：浮盈占比连续上升 → 提前锁定浮盈（收益侧趋势，与浮亏加深对称）
        actions.extend(self._unrealized_profit_ratio_trend_actions(decision, alerts))

        # 连续下跌收敛：权益持续失血 → 主动降杠杆（momentum_guard 的镜像，消除杀跌）
        actions.extend(self._downside_momentum_actions(decision, alerts))

        # 回撤加速收敛：回撤连续加深 → 主动降杠杆（中周期轨迹先行指标的主动收敛侧）
        actions.extend(self._drawdown_acceleration_actions(decision, alerts))

        # 交易成本侵蚀主动降仓：手续费占毛利比例过高 → 主动降低交易最活跃策略权重（消除频繁交易）
        actions.extend(self._high_trading_cost_actions(decision, alerts))

        # 权益状态机主动收敛：emergency/decline → 主动降杠杆（账户级权益状态收敛）
        actions.extend(self._equity_mode_actions(decision, alerts))

        # 策略参数自适应：健康度 F / 趋势恶化 → 降低杠杆（参数级风险收敛）
        actions.extend(self._param_adjust_actions(alerts, decision))

        # 策略参数自适应恢复：健康度恢复 A/B → 恢复杠杆（降杠杆的对称闭环，防永久低杠杆）
        actions.extend(self._param_restore_actions(alerts))

        # 逐币种精细杠杆守卫：单币种浮亏超阈值 → 该币种单独下调杠杆（symbol-level 参数收敛）
        actions.extend(self._symbol_param_actions(alerts))

        # 现货持有守卫：仅对本周期资金计划中可执行的现货策略生成调仓动作。
        # 已禁用或未纳入资金池的策略保留告警，但不能产生必然失败的执行请求。
        planned_allocations = plan.get("strategy_allocations") or {}
        executable_strategies = (
            set(planned_allocations)
            if isinstance(planned_allocations, dict)
            else set()
        )
        actions.extend(self._spot_hold_actions(alerts, executable_strategies))

        # 每小时盈利效率守卫：每小时持续失血 → 收敛资金权重（消除时间价值流失的低效策略）
        actions.extend(self._hourly_pnl_actions(alerts))

        # 交易频率守卫：每小时交易笔数过高 → 收敛资金权重（消除高频刷单侵蚀利润）
        actions.extend(self._trade_frequency_actions(alerts))

        # 风险调整后贡献守卫：盈利但风险收益比失衡（小赚大扛）→ 提前降杠杆
        actions.extend(self._risk_adjusted_contribution_actions(alerts))

        # 策略休眠资金回收守卫：曾活跃但长时间未交易 → 回收闲置资金到活跃策略
        actions.extend(self._strategy_staleness_actions(alerts))

        # 健康度骤降守卫：健康度单周期骤降（突然恶化）→ 提前降杠杆
        actions.extend(self._health_crash_actions(alerts))

        # 组合多空净敞口监控：方向性失衡 → 收敛最高权重策略敞口
        actions.extend(self._net_exposure_actions(decision, alerts))

        # 账户级杠杆守卫：杠杆逼近上限 → 收敛最高权重策略敞口
        actions.extend(self._account_leverage_actions(decision, alerts))

        # 挂单保证金守卫：隐性挂单敞口过高 → 收敛最高权重策略敞口
        actions.extend(self._pending_margin_actions(decision, alerts))

        # 组合压力测试：尾部压力测试失败 → 收敛最高权重策略敞口
        actions.extend(self._stress_actions(decision, alerts))

        # 组合波动率预算守卫：单笔盈亏标准差超预算 → 提前降杠杆
        actions.extend(self._volatility_budget_actions(alerts))

        # 健康度趋势外推：连续下降 → 提前降杠杆（事前风控，独立于 param_adaptation 开关）
        actions.extend(self._health_trend_actions(alerts))

        # 胜率趋势外推：连续下降 → 提前降杠杆（事前风控，与 health_trend 互补）
        actions.extend(self._win_rate_trend_actions(alerts))

        # 胜率绝对值：胜率低于阈值 → 提前降杠杆（阈值型，长期低胜率硬信号）
        actions.extend(self._win_rate_guard_actions(alerts))

        # 夏普趋势外推：连续下降 → 提前降杠杆（事前风控，风险调整后收益恶化先行指标）
        actions.extend(self._sharpe_trend_actions(alerts))

        # 夏普比率绝对阈值：负夏普（风险调整后负收益）→ 提前降杠杆（事前风控，纯亏损硬信号）
        actions.extend(self._sharpe_ratio_actions(alerts))

        # 连续亏损收敛：consecutive_losses 达阈值 → 提前降杠杆（事前风控，硬冻结前收敛）
        actions.extend(self._consecutive_losses_actions(alerts))

        # 止损频率收敛：止损率过高 → 提前降杠杆（事前风控，入场时机差收敛）
        actions.extend(self._stop_loss_frequency_actions(alerts))

        # 止盈止损比收敛：止盈相对止损过少 → 提前降杠杆（离场质量差收敛）
        actions.extend(self._take_profit_ratio_actions(alerts))

        # 盈亏比收敛：平均盈利/平均亏损过低 → 提前降杠杆（单笔盈亏结构差收敛）
        actions.extend(self._win_loss_ratio_actions(alerts))

        # 止盈止损盈亏金额比收敛：止盈累计相对止损累计过少 → 提前降杠杆（仓位管理失衡收敛）
        actions.extend(self._take_profit_pnl_ratio_actions(alerts))

        # 多空方向失衡收敛：单方向持续逆势亏损 → 提前降杠杆（方向判断质量收敛）
        actions.extend(self._long_short_imbalance_actions(alerts))

        # 策略方向偏好失衡收敛：单边笔数占比过高 → 提前降杠杆（方向单一缺乏对冲）
        actions.extend(self._direction_bias_actions(alerts))

        # 盈亏比趋势外推：连续下降 → 提前降杠杆（事前风控，赢亏幅度比恶化先行指标）
        actions.extend(self._profit_factor_trend_actions(alerts))

        # 盈亏比绝对阈值：总亏损超过总盈利（已实现净亏损）→ 提前降杠杆（事前风控，纯亏损硬信号）
        actions.extend(self._profit_factor_guard_actions(alerts))

        # 最大回撤趋势外推：连续加深 → 提前降杠杆（事前风控，风险深度扩大先行指标）
        actions.extend(self._max_drawdown_trend_actions(alerts))

        # 最大回撤绝对值：回撤超阈值 → 提前降杠杆（阈值型，深度回撤硬信号）
        actions.extend(self._max_drawdown_guard_actions(alerts))

        # 回撤持续时间趋势外推：连续拉长 → 提前降杠杆（事前风控，恢复能力下降先行指标）
        actions.extend(self._drawdown_duration_trend_actions(alerts))

        # 回撤持续时间绝对阈值：最长回撤持续过久（恢复能力差）→ 提前降杠杆（事前风控，资金时间价值差）
        actions.extend(self._drawdown_duration_guard_actions(alerts))

        # 资本回报率趋势外推：连续下降 → 提前降杠杆（事前风控，资本配置效率恶化先行指标）
        actions.extend(self._capital_return_trend_actions(alerts))

        # 资本回报率阈值：单位资本产出低于绝对阈值 → 降杠杆收敛（阈值层，与趋势层互补）
        actions.extend(self._capital_return_actions(alerts))

        # 波动率趋势外推：连续上升 → 提前降杠杆（事前风控，绝对不确定性放大先行指标）
        actions.extend(self._volatility_trend_actions(alerts))

        # PnL 动量趋势外推：连续下降 → 提前降杠杆（事前风控，盈利动能衰竭先行指标）
        actions.extend(self._pnl_momentum_trend_actions(alerts))

        # PnL 动量绝对阈值：近期动能相对中期明显减弱 → 提前降杠杆（事前风控，增长动能衰竭硬信号）
        actions.extend(self._pnl_momentum_guard_actions(alerts))

        # 单笔期望值趋势外推：连续下降 → 提前降杠杆（事前风控，交易质量恶化先行指标）
        actions.extend(self._pnl_per_trade_trend_actions(alerts))

        # 单笔期望值绝对值：低于阈值 → 提前降杠杆（阈值型，每笔无正期望硬信号）
        actions.extend(self._pnl_per_trade_guard_actions(alerts))

        # 边际盈亏趋势外推：连续为负 → 提前降杠杆（事前风控，持续失血先行指标）
        actions.extend(self._delta_pnl_trend_actions(alerts))

        # 单周期亏损急跌：单周期大额急跌（突发大幅亏损）→ 提前降杠杆（事前风控，急跌尖峰硬信号）
        actions.extend(self._delta_pnl_guard_actions(alerts))

        # 多守卫共振收敛：多维度同时衰退 → 升级降杠杆（事前风控，比单守卫更大力度的收敛）
        actions.extend(self._resonance_actions(alerts))

        # 组合级健康度阈值收敛：组合整体健康度跌破健康线 → 收敛最高权重策略（组合级阈值风控）
        actions.extend(self._portfolio_health_actions(decision, alerts))

        # 组合级健康度趋势外推：组合整体健康度连续下降 → 收敛最高权重策略（组合级事前风控）
        actions.extend(self._portfolio_health_trend_actions(decision, alerts))

        # 组合级集中度趋势外推：集中度连续上升 → 收敛最高权重策略（组合级事前风控）
        actions.extend(self._portfolio_concentration_trend_actions(decision, alerts))

        # 组合级相关性趋势外推：相关性连续上升 → 收敛最高权重策略（组合级事前风控）
        actions.extend(self._portfolio_correlation_trend_actions(decision, alerts))

        # 组合级尾部风险趋势外推：尾部风险连续加深 → 收敛最高权重策略（组合级事前风控）
        actions.extend(self._portfolio_tail_risk_trend_actions(decision, alerts))

        # 组合级盈利集中度趋势外推：盈利来源集中度连续上升 → 收敛主导盈利策略（组合级事前风控）
        actions.extend(self._profit_concentration_trend_actions(decision, alerts))

        # 组合级协同度趋势外推：协同度连续下降 → 收敛最高权重策略（组合级事前风控）
        actions.extend(self._synergy_trend_actions(decision, alerts))

        # 组合级资金效率趋势外推：资金效率连续下降 → 收敛最高权重策略（组合级事前风控）
        actions.extend(self._portfolio_efficiency_trend_actions(decision, alerts))

        # 风险自愈闭环：冻结策略观察期/缩量试探 → 自愈事件（通知型，流入决策溯源）
        actions.extend(self._self_heal_actions(alerts))

        # 慢尺度（strategic）：目标规划 / 进攻加仓 / 策略生命周期
        if slow:
            # 目标导向规划：收益达标 → 减仓落袋；接近回撤约束 → 降仓防守
            actions.extend(self._goal_planning_actions(decision, alerts))

            # 组合级分散化响应：集中度过高 → 降低最高权重策略（分散化）
            actions.extend(self._diversification_actions(decision, alerts))

            # 组合级相关性响应：高相关/有效N侵蚀 → 降低最高权重策略（相关性风险）
            actions.extend(self._correlation_response_actions(decision, alerts))

            # 组合级资金效率响应：资金效率偏低 → 降低最高权重策略（资金效率风险）
            actions.extend(self._portfolio_efficiency_actions(decision, alerts))

            # 组合级协同度响应：协同度低于阈值 → 降低最高权重策略（协同劣化风险）
            actions.extend(self._synergy_actions(decision, alerts))

            # 组合级尾部风险响应：组合最深回撤超阈值 → 降尾部暴露最高策略（尾部风险）
            actions.extend(self._tail_risk_actions(decision, alerts))

            # 组合级风险共振响应：多维度组合风险同时恶化 → 更保守全局收敛（组合级共振）
            actions.extend(self._portfolio_resonance_actions(decision, alerts))

            # 自主进攻性资金分配：趋势确认+账户健康 → 进攻加仓 A/B 策略
            actions.extend(self._offensive_allocation_actions(decision, alerts, projection))

            # 自主策略生命周期管理：永久冻结/休眠 → strategy_pause 停开新仓
            actions.extend(self._strategy_lifecycle_actions(alerts))

            # 自主策略恢复：AGI 暂停过的策略健康度改善 → strategy_resume 恢复开仓
            actions.extend(self._strategy_resume_actions(alerts))

        for alert in alerts or []:
            if alert.get("level") in ("critical", "warning"):
                actions.append({
                    "type": "alert_action",
                    "level": alert.get("level"),
                    "alert_type": alert.get("type"),
                    "strategy": alert.get("strategy"),
                    "detail": alert.get("message"),
                })

        # 动作冲突消解与优先级仲裁：风险收敛优先，抑制与降风险动作矛盾的进攻动作
        actions = self._reconcile_actions(actions)

        # 成本意识调仓门控：过滤调仓幅度过小（< min_delta）的 reallocate 动作，避免频繁交易消耗资金
        actions = self._apply_cost_guard(actions, decision)

        # 决策质量仲裁：附 priority + confidence，门控低置信进攻动作，稳定排序
        actions = self._apply_decision_quality(actions, decision)

        # r281: alert_action 通知冷却去重（持续态不每周期重复通知）
        actions = self._throttle_alert_actions(actions)

        # 决策可解释审计：为每条动作指令补 rationale（若未显式标注），
        # 使动作依据可追溯到 reason/detail/message，形成完整审计链。
        for a in actions:
            if not a.get("rationale"):
                a["rationale"] = (
                    a.get("reason") or a.get("detail") or a.get("message") or ""
                )

        logger.info(
            f"[AGI-Act] {len(actions)} action directives generated "
            f"(scale={self._last_timescale}, no direct order execution)"
        )
        return actions


    def _throttle_alert_actions(
            self, actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """r281: alert_action 通知冷却去重。

        同一 (alert_type, strategy) 在 cooldown_cycles 内只通知一次；critical 始终放行。
        被抑制的通知记入 _last_alert_throttle 与 _last_reconciliation.alert_throttle 供审计。
        """
        cooldown = max(0, safe_int(getattr(self, "_alert_action_cooldown_cycles", 12), 12))
        if cooldown <= 0:
            return actions
        last_map = getattr(self, "_alert_action_last_cycle", None)
        if not isinstance(last_map, dict):
            last_map = {}
            self._alert_action_last_cycle = last_map
        cycle = safe_int(getattr(self, "_cycle_count", 0), 0)
        kept: List[Dict[str, Any]] = []
        suppressed: List[Dict[str, Any]] = []
        for action in actions:
            if not isinstance(action, dict) or action.get("type") != "alert_action":
                kept.append(action)
                continue
            if str(action.get("level") or "") == "critical":
                kept.append(action)
                continue
            key = f"{action.get('alert_type') or ''}:{action.get('strategy') or ''}"
            last = last_map.get(key)
            if last is not None and cycle - int(last) < cooldown:
                suppressed.append({
                    "alert_type": action.get("alert_type"),
                    "strategy": action.get("strategy"),
                    "cycles_since_last": cycle - int(last),
                })
                continue
            last_map[key] = cycle
            kept.append(action)
        self._last_alert_throttle = {
            "cooldown_cycles": cooldown,
            "suppressed_count": len(suppressed),
            "suppressed": suppressed[:10],
        }
        reconciliation = getattr(self, "_last_reconciliation", None)
        if isinstance(reconciliation, dict):
            reconciliation["alert_throttle"] = self._last_alert_throttle
        return kept


    def _reconcile_actions(self, actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """动作冲突消解与优先级仲裁（风险收敛优先）。

        多个动作生成器（进攻加仓 / 风控减仓 / 停开新仓 / 降杠杆）在同一周期可能对
        同一策略产出相互矛盾的动作。仲裁规则：
          1. 降风险动作（reallocate decrease / param_adjust 降杠杆 / strategy_pause）
             拥有最高优先级；凡被降风险的策略，其进攻动作（reallocate increase /
             idle_cash_deploy）一律被抑制。
          2. 同策略 reallocate 去重：保留目标权重最小（最保守）的一条；当
             increase 与 decrease 并存时 decrease 优先。
          2b. r230: 同目标 param_adjust 去重：保留数值最小（最保守）的一条。
              实盘15:14-16:44同时生成 param_adaptation(leverage→2.0) 与多个
              guard(leverage→1.0)动作，gateway按首个写入/冷却导致最终值在1/2间
              每5min振荡。策略/币种/参数相同则先取最小目标；被丢弃动作记审计。
          3. 账户级/通知型动作（alert / self_heal / profit_take_close / allocation_*）
             不参与冲突，原样保留。
        被抑制的动作记入 self._last_reconciliation，供报告与决策溯源审计。
        """
        if not self._reconciliation_enabled:
            self._last_reconciliation = None
            return actions

        def _is_risk_reduce(a: Dict[str, Any]) -> bool:
            atype = a.get("type")
            if atype == "reallocate":
                return a.get("action") == "decrease"
            if atype == "param_adjust":
                return safe_float(a.get("value"), 0.0) <= 1.0
            return atype == "strategy_pause"

        def _is_offensive(a: Dict[str, Any]) -> bool:
            atype = a.get("type")
            if atype == "reallocate":
                return a.get("action") == "increase"
            return atype == "idle_cash_deploy"

        # 1. 识别被降风险的策略集合（先全量扫描，确保顺序无关）
        risk_reduced: set = set()
        for a in actions:
            strat = a.get("strategy")
            if strat and _is_risk_reduce(a) and not _is_placeholder_strategy(strat):
                risk_reduced.add(str(strat))

        # 清除被降风险策略的进攻归因基线：防守性减仓（或进攻加仓被仲裁丢弃）意味着该策略
        # 的「进攻仓位」已被了结，entry_pnl 基线不再有效，清除之避免陈旧基线误判后续进攻。
        # 注意：进攻止盈/止损减仓已在 _offensive_allocation_actions 内清除归因，此处为幂等 no-op；
        # 观察期冷却 _last_offensive_cycle 保留——防守减仓后仍应冷却，避免立即重新进攻振荡。
        for _strat in risk_reduced:
            self._offensive_attribution.pop(_strat, None)
            self._offensive_attribution_cycle.pop(_strat, None)
            # 防守减仓同样「了结」了进攻仓位 → 连续进攻计数归零
            self._offensive_consecutive.pop(_strat, None)
            # 决策震荡抑制：记录本次防守减仓周期，供下一周期进攻加仓前检查（减了又加振荡）
            self._last_defensive_reduce_cycle[_strat] = self._cycle_count

        kept: List[Dict[str, Any]] = []
        dropped: List[Dict[str, Any]] = []
        best_realloc: Dict[str, Dict[str, Any]] = {}
        best_param: Dict[tuple, Dict[str, Any]] = {}

        for a in actions:
            atype = a.get("type")
            strat = a.get("strategy")

            # r285: 占位标签（sync/manual_override）不在资金池内，不生成可部署权重动作
            if atype in ("reallocate", "param_adjust") and _is_placeholder_strategy(strat):
                dropped.append({**a, "dropped_reason": "placeholder_strategy_not_in_pool"})
                continue

            # 2. 抑制进攻动作：目标策略已被降风险
            if strat and _is_offensive(a) and str(strat) in risk_reduced:
                dropped.append({**a, "dropped_reason": "risk_reduce_priority"})
                continue

            # 3. 同策略 reallocate 去重（decrease 优先，同方向取更小 target）
            if atype == "reallocate" and strat:
                key = str(strat)
                if key in best_realloc:
                    existing = best_realloc[key]
                    if a.get("action") == "decrease" and existing.get("action") != "decrease":
                        dropped.append({**existing, "dropped_reason": "reallocate_dedup"})
                        best_realloc[key] = a
                    elif a.get("action") == existing.get("action"):
                        ta = safe_float(a.get("target_allocation"), 1.0)
                        te = safe_float(existing.get("target_allocation"), 1.0)
                        if ta < te:
                            dropped.append({**existing, "dropped_reason": "reallocate_dedup"})
                            best_realloc[key] = a
                        else:
                            dropped.append({**a, "dropped_reason": "reallocate_dedup"})
                    else:
                        # increase 与已有 decrease 冲突 → 丢弃 increase
                        dropped.append({**a, "dropped_reason": "reallocate_dedup"})
                    continue
                best_realloc[key] = a
                continue

            # 4. 同目标 param_adjust 去重：保留最保守（数值最小）目标。
            #    scheduler 的 ParamGateway 对同策略首个写入生效并带冷却，若同周期
            #    同时保留 2.0 与 1.0，动作顺序决定下一值 → 1/2 周期振荡。
            if atype == "param_adjust":
                target = str(strat or a.get("symbol") or "").strip()
                if target:
                    pkey = (target, str(a.get("symbol") or "").strip(),
                            str(a.get("param") or "leverage").strip())
                    existing = best_param.get(pkey)
                    if existing is None:
                        best_param[pkey] = a
                    else:
                        new_v = safe_finite(a.get("value"), float("inf"))
                        old_v = safe_finite(existing.get("value"), float("inf"))
                        if new_v < old_v:
                            dropped.append({**existing, "dropped_reason": "param_adjust_dedup"})
                            best_param[pkey] = a
                        else:
                            dropped.append({**a, "dropped_reason": "param_adjust_dedup"})
                    continue

            kept.append(a)

        # 4b. r280: risk_response 优先，抑制集中度驱动的对手策略减仓
        risk_priority = self._suppress_concentration_under_risk_response(best_realloc, dropped)

        # 合并去重后的 reallocate 动作
        kept.extend(best_realloc.values())
        # 合并去重后的 param_adjust 动作
        kept.extend(best_param.values())

        # 5. r279: 全启用策略同周期集体减仓死锁 → 目标按比例归一到和为 1
        renormalized = self._renormalize_all_enabled_decreases(best_realloc)

        self._last_reconciliation = {
            "kept_count": len(kept),
            "dropped_count": len(dropped),
            "dropped": dropped,
            "renormalized_decrease": renormalized,
            "risk_response_priority_strategies": risk_priority,
        }
        logger.info(
            f"[AGI-Act] reconciliation: kept={len(kept)}, dropped={len(dropped)}"
        )
        return kept


    def _suppress_concentration_under_risk_response(
            self, best_realloc: Dict[str, Dict[str, Any]],
            dropped: List[Dict[str, Any]]) -> List[str]:
        """r280/r283: risk_response 减仓优先，抑制对手策略的任何减仓。

        两策略池中对手减仓（集中度、净敞口守卫等）会把 risk_response 释放的权重
        倒回对手策略或触发 r279 归一稀释目标，导致风险收敛目标（如 grid→0.1）
        永远达不到；以 risk_response 为最高优先级，被抑制动作记 dropped_reason 供审计。
        """
        enabled = _enabled_strategy_names(self)
        risk_strategies = sorted({
            str(a.get("strategy"))
            for a in best_realloc.values()
            if a.get("strategy")
            and not _is_placeholder_strategy(a.get("strategy"))
            and (not enabled or str(a.get("strategy")) in enabled)
            and a.get("action") == "decrease"
            and str(a.get("reason") or "").startswith("risk_response:")
        })
        if not risk_strategies:
            return []
        risk_set = set(risk_strategies)
        suppressed: List[str] = []
        for key in list(best_realloc.keys()):
            action = best_realloc[key]
            reason = str(action.get("reason") or "")
            if (action.get("action") == "decrease"
                    and str(action.get("strategy")) not in risk_set):
                is_concentration = reason.startswith(
                    ("diversification:", "portfolio_concentration_trend:"))
                dropped.append({
                    **action,
                    "dropped_reason": (
                        "risk_response_priority_concentration" if is_concentration
                        else "risk_response_priority_decrease"
                    ),
                })
                best_realloc.pop(key, None)
                suppressed.append(str(action.get("strategy")))
        if suppressed:
            logger.info(
                "[AGI-Act] risk_response priority: suppressed counterpart decrease "
                f"for {suppressed} (risk_response={risk_strategies})"
            )
        return risk_strategies


    def _renormalize_all_enabled_decreases(
            self, best_realloc: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """r279: 全启用策略同周期集体减仓死锁 → 目标按比例归一到和为 1。

        权重和恒为 1 时，grid→0.1 与 ema_trend→0.2 会互相把释放权重倒给对手，
        导致目标永不收敛、每周期重复部署。按比例归一保留相对减仓意图并消除振荡。
        """
        renormalized: List[Dict[str, Any]] = []
        try:
            enabled = _enabled_strategy_names(self)
            if not enabled:
                return renormalized
            decreases = [
                a for a in best_realloc.values()
                if a.get("action") == "decrease"
                and str(a.get("strategy") or "") in enabled
            ]
            if len(decreases) < 2 or len(decreases) != len(enabled):
                return renormalized
            raw_targets = {
                str(a.get("strategy")): max(
                    0.0, safe_float(a.get("target_allocation"), 0.0))
                for a in decreases
            }
            total = sum(raw_targets.values())
            if not (0.0 < total < 1.0 - 1e-9):
                return renormalized
            for a in decreases:
                sname = str(a.get("strategy"))
                raw_t = raw_targets[sname]
                new_t = round(raw_t / total, 4)
                a["target_allocation_raw"] = raw_t
                a["target_allocation"] = new_t
                a["reconciled_reason"] = "all_enabled_decrease_renormalized"
                renormalized.append({
                    "strategy": sname,
                    "raw_target": raw_t,
                    "target": new_t,
                })
            logger.info(
                "[AGI-Act] all-enabled decrease deadlock renormalized: "
                f"{raw_targets} -> "
                f"{ {r['strategy']: r['target'] for r in renormalized} }"
            )
        except Exception as exc:
            logger.debug(f"[AGI-Act] decrease renormalization skipped: {exc}")
        return renormalized


    def _apply_cost_guard(self, actions: List[Dict[str, Any]],
                          decision: Dict[str, Any]) -> List[Dict[str, Any]]:
        """成本意识调仓门控：过滤调仓幅度低于 min_delta 的 reallocate 动作。

        - 对每个 reallocate 动作，从 decision.allocation_plan.strategy_allocations 读取
          该策略当前 target_weight；目标权重与当前权重差异 < min_delta 时丢弃。
        - 无法读取当前权重（策略不在 allocations / 结构异常）时放行（向后兼容，不误杀）。
        - 仅门控 reallocate 类型；非调仓动作（profit_take_close/param_adjust 等）不受影响。
        被丢弃动作记入 self._last_cost_guard，供决策溯源审计。
        """
        if not self._cost_guard_enabled:
            self._last_cost_guard = None
            return actions

        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        kept: List[Dict[str, Any]] = []
        dropped: List[Dict[str, Any]] = []
        for a in actions:
            if a.get("type") != "reallocate":
                kept.append(a)
                continue
            strategy = a.get("strategy")
            info = allocs.get(strategy) if isinstance(allocs, dict) else None
            current = safe_float(info.get("target_weight"), -1.0) if isinstance(info, dict) else -1.0
            if current < 0.0:
                kept.append(a)  # 无法读取当前权重 → 放行
                continue
            target = safe_float(a.get("target_allocation"), current)
            delta = abs(target - current)
            if delta < self._cost_guard_min_delta:
                dropped.append({
                    "strategy": strategy,
                    "current_weight": current,
                    "target_allocation": target,
                    "delta": round(delta, 4),
                    "reason": a.get("reason") or "",
                })
                continue
            kept.append(a)

        self._last_cost_guard = {
            "kept_count": len(kept),
            "dropped_count": len(dropped),
            "dropped": dropped,
        }
        logger.info(
            f"[AGI-Act] cost_guard: kept={len(kept)}, dropped={len(dropped)}"
        )
        return kept


    def _action_confidence(self, action: Dict[str, Any],
                           decision: Dict[str, Any]) -> float:
        """计算动作的量化置信度 [0,1]。

        - 降风险/收敛方向（暂停/降杠杆/落袋/减仓）：方向安全，天然高置信。
        - 通知型：中高置信（无资金风险）。
        - 进攻动作（reallocate increase / idle_cash_deploy）：需证据支撑，置信度
          = 0.3 基础 + 0.3 市场强度 + 0.2 盈亏因子 + 0.2 Sharpe 代理，
          证据不足（弱趋势/无正收益）时置信度走低，供 _apply_decision_quality 门控。
        """
        atype = action.get("type")
        if atype in ("strategy_pause", "param_adjust", "profit_take_close"):
            return 0.95
        if atype == "reallocate" and action.get("action") == "decrease":
            return 0.9
        if atype in ("self_heal", "alert_action",
                     "allocation_auto_action", "allocation_recommendation"):
            return 0.8

        # 进攻动作：reallocate increase / idle_cash_deploy
        strength = safe_float(decision.get("market_regime_strength"), 0.0)
        name = action.get("strategy")
        metrics = (decision.get("strategy_metrics") or {}).get(name) or {}
        pf = safe_float(metrics.get("profit_factor"), 1.0)
        sharpe = safe_float(metrics.get("sharpe_ratio"), 0.0)
        conf = (
            0.3
            + 0.3 * max(0.0, min(1.0, strength))
            + 0.2 * max(0.0, min(1.0, pf - 1.0))
            + 0.2 * max(0.0, min(1.0, sharpe))
        )
        return max(0.0, min(1.0, conf))


    def _apply_decision_quality(self, actions: List[Dict[str, Any]],
                                decision: Dict[str, Any]) -> List[Dict[str, Any]]:
        """决策质量仲裁：为动作附 priority + confidence，门控低置信进攻动作，稳定排序。

        - 进攻动作（reallocate increase / idle_cash_deploy）置信度低于 min_confidence
          时被 fail-closed 收敛（丢弃），绝不低置信进攻。
        - 降风险/通知型动作不受门控（方向安全，天然保留）。
        - 最终按 priority 降序稳定排序，风险收敛动作先执行。
        被丢弃动作记入 self._last_confidence_gate，供决策溯源审计。
        """
        # 决策置信度自适应：权益恶化（风险偏好低）→ 提高置信门槛（更保守）；
        # 权益健康（风险偏好高）→ 保持基础门槛。使「要不要进攻」与账户状态联动。
        effective_min_confidence = self._min_confidence
        if self._confidence_adaptation_enabled:
            appetite = self._risk_appetite()
            effective_min_confidence = self._min_confidence + (
                1.0 - appetite
            ) * self._confidence_adapt_span
            effective_min_confidence = max(0.0, min(1.0, effective_min_confidence))

        kept: List[Dict[str, Any]] = []
        dropped: List[Dict[str, Any]] = []
        for a in actions:
            atype = a.get("type")
            a["priority"] = int(_ACTION_PRIORITY.get(atype, 0))
            a["confidence"] = round(self._action_confidence(a, decision), 3)

            offensive = (
                (atype == "reallocate" and a.get("action") == "increase")
                or atype == "idle_cash_deploy"
            )
            # 门控仅在与冲突消解同开关（action_reconciliation.enabled）时生效，
            # 避免默认配置下误杀低置信进攻动作。
            if (
                self._reconciliation_enabled
                and offensive
                and a["confidence"] < effective_min_confidence
            ):
                dropped.append({**a, "dropped_reason": "low_confidence"})
                continue
            kept.append(a)

        # 稳定排序：priority 降序（同级保持原相对顺序）
        kept.sort(key=lambda a: -int(a.get("priority", 0)))

        self._last_confidence_gate = {
            "kept_count": len(kept),
            "dropped_count": len(dropped),
            "min_confidence": round(effective_min_confidence, 3),
            "dropped": dropped,
        } if self._reconciliation_enabled else None
        if dropped:
            logger.info(
                f"[AGI-Act] confidence gate: dropped={len(dropped)} low-confidence actions"
            )
        return kept


    def _simple_reduce_actions(
        self,
        enabled: bool,
        alerts: List[Dict[str, Any]],
        alert_type: str,
        target_allocation: float,
        reason_prefix: str,
    ) -> List[Dict[str, Any]]:
        """通用策略降仓动作生成器：过滤指定类型告警，按策略去重，生成 reallocate decrease。

        用于 40+ 同构守卫动作方法（浮亏/已实现亏损/费用侵蚀/趋势外推等），消除重复代码。
        """
        if not enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != alert_type:
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            seen.add(strategy)
            actions.append({
                "type": "reallocate",
                "strategy": strategy,
                "action": "decrease",
                "target_allocation": target_allocation,
                "reason": f"{reason_prefix}: {alert.get('message', '')}",
            })
        return actions


    def _risk_reduce_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """主动风控响应：诊断到风险策略时，生成 reallocate 减配动作。

        健康度 F → 减配到 0；连续亏损/累计亏损/趋势恶化 → 减配到 reduce_target。
        动作经 RestrictedExecutionChannel 落地（autonomous 模式），风险早期即收敛敞口，
        不再停留在「仅告警」。同一策略去重，只生成一条减配动作。
        """
        if not self._risk_response_enabled:
            return []
        risk_types = (
            "strategy_health_critical", "consecutive_losses",
            "possible_consecutive_losses", "strategy_declining",
        )
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        for alert in alerts or []:
            atype = alert.get("type")
            strategy = alert.get("strategy")
            if not strategy or atype not in risk_types or strategy in seen:
                continue
            seen.add(strategy)
            target = 0.0 if atype == "strategy_health_critical" else self._risk_response_reduce_target
            actions.append({
                "type": "reallocate",
                "strategy": strategy,
                "action": "decrease",
                "target_allocation": target,
                "reason": f"risk_response:{atype}: {alert.get('message', '')}",
            })
        return actions


    def _give_back_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """利润回吐保护动作：pnl_give_back → reallocate decrease 减仓锁利。

        - 收益侧闭环：策略浮盈从峰值回吐超阈值时，主动降低该策略资金权重，
          把已赚利润部分落袋，避免「赚过又吐回去」。
        - 分级响应：
          * pnl_give_back（基础）→ reallocate decrease 到 reduce_target（默认 10%）
          * pnl_give_back_severe（严重）→ reallocate decrease 到 severe_reduce_target（默认 2%）
          * pnl_give_back_critical（危急）→ reallocate decrease 到 0.0 + strategy_pause 暂停开新仓
        - 复用 reallocate 高风险动作：autonomous 模式受 Kill Switch 约束，非自主排队。
        - 同一策略去重，只生成一条减仓动作（取最严重级别）。
        """
        if not self._give_back_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        # 收集每个策略的最严重回吐级别：critical > severe > basic
        rank_map = {"pnl_give_back": 1, "pnl_give_back_severe": 2,
                    "pnl_give_back_critical": 3}
        worst_rank: Dict[str, int] = {}
        for alert in alerts or []:
            atype = alert.get("type")
            if atype not in rank_map:
                continue
            strategy = alert.get("strategy")
            if not strategy:
                continue
            rank = rank_map[atype]
            if rank > worst_rank.get(strategy, 0):
                worst_rank[strategy] = rank
        inv_rank = {v: k for k, v in rank_map.items()}
        for strategy, rank in worst_rank.items():
            atype = inv_rank[rank]
            if atype == "pnl_give_back_critical" and self._give_back_critical_enabled:
                # 危急：清仓 + 暂停开新仓
                actions.append({
                    "type": "reallocate",
                    "strategy": strategy,
                    "action": "decrease",
                    "target_allocation": 0.0,
                    "reason": "give_back_guard_critical: 利润危急回吐，清仓止血",
                })
                actions.append({
                    "type": "strategy_pause",
                    "strategy": strategy,
                    "reason": "give_back_guard_critical: 利润危急回吐，暂停开新仓",
                })
                self._paused_strategies.add(str(strategy))
                # 危急回吐已清仓 → 重置峰值，避免旧峰值在策略恢复后立即重新触发回吐
                if self._give_back_peak_reset_on_critical:
                    self._strategy_pnl_peak[str(strategy)] = 0.0
                    self._give_back_peak_last_decay_cycle.pop(str(strategy), None)
            elif atype == "pnl_give_back_severe" and self._give_back_severe_enabled:
                actions.append({
                    "type": "reallocate",
                    "strategy": strategy,
                    "action": "decrease",
                    "target_allocation": self._give_back_severe_reduce_target,
                    "reason": "give_back_guard_severe: 利润严重回吐，大幅减仓",
                })
            else:
                actions.append({
                    "type": "reallocate",
                    "strategy": strategy,
                    "action": "decrease",
                    "target_allocation": self._give_back_reduce_target,
                    "reason": "give_back_guard: 利润回吐，减仓锁利",
                })
        return actions


    def _unrealized_loss_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级浮亏止损动作：strategy_floating_loss → reallocate decrease 止损。"""
        return self._simple_reduce_actions(
            self._unrealized_loss_enabled,
            alerts,
            "strategy_floating_loss",
            self._unrealized_loss_reduce_target,
            "unrealized_loss_guard",
        )


    def _realized_loss_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级已实现亏损动作：realized_loss → reallocate decrease 收敛资金权重。"""
        return self._simple_reduce_actions(
            self._realized_loss_enabled,
            alerts,
            "realized_loss",
            self._realized_loss_reduce_target,
            "realized_loss_guard",
        )


    def _strategy_fee_ratio_actions(self, decision: Dict[str, Any],
                                    alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级手续费率动作：high_strategy_fee → reallocate decrease 降低过度交易策略权重。"""
        return self._simple_reduce_actions(
            self._strategy_fee_ratio_enabled,
            alerts,
            "high_strategy_fee",
            self._strategy_fee_ratio_reduce_target,
            "strategy_fee_ratio_guard",
        )


    def _funding_cost_actions(self, decision: Dict[str, Any],
                              alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级资金费率动作：high_funding_cost → reallocate decrease 收敛持仓过久策略。"""
        return self._simple_reduce_actions(
            self._funding_cost_enabled,
            alerts,
            "high_funding_cost",
            self._funding_cost_reduce_target,
            "funding_cost_guard",
        )


    def _execution_cost_actions(self, decision: Dict[str, Any],
                                alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """策略级执行质量成本动作：high_execution_cost → reallocate decrease 收敛执行质量差策略。"""
        return self._simple_reduce_actions(
            self._execution_cost_enabled,
            alerts,
            "high_execution_cost",
            self._execution_cost_reduce_target,
            "execution_cost_guard",
        )


    def _param_adjust_actions(
        self,
        alerts: List[Dict[str, Any]],
        decision: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """策略参数自适应动作：健康度 F → 降到 health_f_leverage；
        趋势恶化 → 降到 declining_leverage。由 scheduler 落地（策略热重载杠杆）。

        限速冷却：同一策略距上次调整不足 min_interval_cycles 周期则跳过，防止
        AGI 过度迭代杠杆（曾出现 1.5h 迭代 20 版），让参数沉淀验证后再调整。
        """
        if not self._param_adaptation_enabled:
            return []
        actions: List[Dict[str, Any]] = []
        seen: set = set()
        # r283: 低数据期（health N/A）代理反馈兜底：仅允许防御性降杠杆，不升杠杆
        proxy = getattr(self, "_last_proxy_feedback", None)
        proxy_low = False
        proxy_score: Optional[float] = None
        if (getattr(self, "_param_adapt_proxy_enabled", True)
                and isinstance(proxy, dict) and proxy.get("available")
                and proxy.get("score") is not None):
            proxy_score = safe_float(proxy.get("score"), 1.0)
            proxy_low = proxy_score < safe_float(
                getattr(self, "_param_adapt_proxy_low_score", 0.35), 0.35)
        for alert in alerts or []:
            atype = alert.get("type")
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            if atype == "strategy_health_critical":
                value = self._param_health_f_leverage
            elif atype == "strategy_declining":
                value = self._param_declining_leverage
            elif (proxy_low
                  and atype in ("possible_consecutive_losses", "strategy_losing_streak")):
                atype = "proxy_feedback_low"
                # r283 修正：代理兜底只做防御性降杠杆，目标固定为最低杠杆 1.0，
                # 避免 _param_declining_leverage（2.0）把 1x 策略反向抬到 2x
                value = 1.0
            else:
                continue
            # 限速冷却：距上次调整不足 min_interval_cycles 周期则跳过
            if self._param_adapt_min_interval_cycles > 0:
                last = self._param_adapt_last_cycle.get(str(strategy))
                if (last is not None
                        and self._cycle_count - last < self._param_adapt_min_interval_cycles):
                    continue

            if self.rl_agent is not None:
                decision_data = decision or {}
                metrics = _coerce_dict(decision_data.get("strategy_metrics"))
                strategy_metrics = _coerce_dict(metrics.get(strategy))
                state = StateEncoding(
                    market_regime=str(decision_data.get("market_regime") or "unknown"),
                    volatility_percentile=safe_float(
                        strategy_metrics.get("volatility_percentile"), 0.5
                    ),
                    trend_strength=safe_float(
                        strategy_metrics.get("trend_strength"),
                        safe_float(decision_data.get("market_regime_strength"), 0.0),
                    ),
                    current_drawdown_pct=safe_float(
                        strategy_metrics.get("max_drawdown"), 0.0
                    ),
                    position_count=safe_int(strategy_metrics.get("position_count"), 0),
                    strategy_id=str(strategy),
                    regime_confidence=safe_float(
                        decision_data.get("market_regime_confidence"), 0.0
                    ),
                    decision_id=str(decision_data.get("decision_id") or ""),
                )
                try:
                    recommended = safe_float(
                        self.rl_agent.get_parameter_adjustment("leverage", value, state),
                        value,
                    )
                    value = min(value, recommended)
                except Exception as exc:
                    logger.warning( f"[AGI] RL leverage recommendation failed for {strategy}; " f"keeping risk target: {exc}" )

            seen.add(strategy)
            self._param_adapt_last_cycle[str(strategy)] = self._cycle_count
            reason = f"param_adaptation:{atype}: {alert.get('message', '')}"
            if atype == "proxy_feedback_low" and proxy_score is not None:
                reason += f" (proxy_score={proxy_score:.2f})"
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": value,
                "reason": reason,
            })
        return actions


    def _param_restore_actions(self, alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """参数自适应恢复动作（降杠杆的对称闭环）：健康度恢复 → 恢复杠杆到 restore_leverage。

        - 补足 param_adaptation 的「单向降杠杆」缺陷：策略健康度 F 降到 1.0 后，
          即使恢复 A/B，杠杆也永久停留低位 → 过度保守、错失盈利。
        - 触发：strategy_recovered（grade A/B + trend improving + 恢复纯度门控已通过）。
        - 安全门控（升杠杆风险高于降杠杆，三重保护）：
          1) 策略未被 AGI 暂停（_paused_strategies 之外，暂停策略不升杠杆）
          2) 本周期该策略无回吐告警（pnl_give_back*，避免回吐中升杠杆）
          3) 冷却：距上次 param 调整不足 restore_min_interval_cycles 周期则跳过
             （与降杠杆共用 _param_adapt_last_cycle，天然防「降了又升」振荡）
        - 由 scheduler 落地后仍受 ParameterRollbackGuard 30 分钟验证（效果差回滚），
          双保险兜底。
        """
        if not self._param_restore_enabled:
            return []
        # 动作起效率过低时暂停进攻型动作（杠杆恢复属增险方向，实测改进率 0%）
        if self._efficacy_growth_suppressed():
            logger.info("[AGI] param_restore suppressed: action efficacy too low")
            return []
        actions: List[Dict[str, Any]] = []
        # 本周期有回吐告警的策略集合（回吐中不升杠杆）
        giving_back = {
            a.get("strategy") for a in alerts or []
            if a.get("type") in ("pnl_give_back", "pnl_give_back_severe",
                                 "pnl_give_back_critical")
        }
        seen: set = set()
        for alert in alerts or []:
            if alert.get("type") != "strategy_recovered":
                continue
            strategy = alert.get("strategy")
            if not strategy or strategy in seen:
                continue
            # 安全门控 1：暂停策略不升杠杆
            if str(strategy) in self._paused_strategies:
                continue
            # 安全门控 2：回吐中不升杠杆
            if strategy in giving_back:
                continue
            # 安全门控 3：冷却（与降杠杆共用 _param_adapt_last_cycle）
            if self._param_restore_min_interval_cycles > 0:
                last = self._param_adapt_last_cycle.get(str(strategy))
                if (last is not None and
                        self._cycle_count - last < self._param_restore_min_interval_cycles):
                    continue
            seen.add(strategy)
            self._param_adapt_last_cycle[str(strategy)] = self._cycle_count
            # 恢复分级：A 级完整恢复，B 级（或未知）保守恢复到中间值
            grade = alert.get("grade")
            restore_value = (
                self._param_restore_leverage if grade == "A"
                else self._param_restore_leverage_b
            )
            actions.append({
                "type": "param_adjust",
                "strategy": strategy,
                "param": "leverage",
                "value": restore_value,
                "reason": f"param_adaptation:restore: {alert.get('message', '健康度恢复，恢复杠杆')}",
            })
        return actions


    def _idle_cash_deploy_actions(
        self, decision: Dict[str, Any], alerts: List[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """低风险闲置资金自动归集动作。

        触发条件：
        - 闲置资金占比 > idle_deploy_threshold（默认 10%）
        - 存在可承接资金的目标策略：
          1) 优先 health_grade ∈ {A, B} 的核心策略
          2) 无 A/B 级时，兜底识别「资金池内正收益策略」
             （profit_factor > 1 且 total_pnl > 0）做缩量试探归集，
             打破「无 A/B 级 → 不归集 → 无交易 → 无评级」死锁

        该动作被 RestrictedExecutionChannel 判为低风险自动执行（调用 deployer），
        不进入人工确认队列；实际下单仍受下游 RiskGate 六层约束。
        """
        if any(
            alert.get("type") == "capital_reconciliation_failed"
            for alert in (alerts or [])
        ):
            return []

        plan = decision.get("allocation_plan") or {}
        idle_cash = safe_float(plan.get("idle_cash"), 0.0)
        total_equity = safe_float(plan.get("total_equity"), 0.0)
        if idle_cash <= 0 or total_equity <= 0:
            return []
        idle_pct = idle_cash / total_equity
        if idle_pct <= self.idle_deploy_threshold:
            return []

        # 资金池策略集合：reallocation_suggestions 已过滤 sync/manual_override 等非资金池标签
        pool_strategies = {
            str(s.get("strategy"))
            for s in (decision.get("reallocation_suggestions") or [])
            if s.get("strategy")
        }

        # 1) 优先 A/B 级核心策略（原有逻辑）
        core = [
            s for s in (decision.get("reallocation_suggestions") or [])
            if s.get("health_grade") in ("A", "B")
        ]

        # 2) 兜底：无 A/B 级时，识别资金池内「正收益策略」做缩量试探，打破死锁
        if not core:
            metrics = decision.get("strategy_metrics") or {}
            for name, m in metrics.items():
                if name not in pool_strategies:
                    continue  # 排除 sync/manual_override 等非资金池标签（无法被 deployer 落地）
                pf = safe_float(m.get("profit_factor"), 1.0)
                pnl = safe_float(m.get("total_pnl"), 0.0)
                if pf > 1.0 and pnl > 0:
                    core.append({
                        "strategy": name,
                        "health_grade": "positive",
                        "target_allocation": None,
                    })

        if not core:
            return []

        actions: List[Dict[str, Any]] = []
        for s in core:
            grade = s.get("health_grade")
            actions.append({
                "type": "idle_cash_deploy",
                "strategy": s.get("strategy"),
                "health_grade": grade,
                "target_allocation": s.get("target_allocation"),
                "detail": (
                    f"deploy idle cash ({idle_cash:.1f} USDT, {idle_pct:.0%}) "
                    f"to {s.get('strategy')} "
                    f"(grade {grade}{' positive-return probe' if grade == 'positive' else ''})"
                ),
            })
        return actions

    # ─────────────────────────────────────────────────────────────
    # 5. 反馈 Reflect
    # ─────────────────────────────────────────────────────────────
