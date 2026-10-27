"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
import os
from collections import deque
from typing import Any, Dict, Optional


from utils.helpers import safe_div, safe_finite, safe_float, safe_int


import copy
import os
from collections import deque
from typing import Any, Dict, Optional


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




class ConfigInitMixin:
    """Auto-decomposed mixin."""

    def _init_core_config(self, agi_cfg: dict) -> None:
        """核心配置：冷却、阈值、仿真安全、循环熔断。"""
        self.cooldown_seconds = safe_float(agi_cfg.get("cooldown_seconds"), 300.0)
        if self.cooldown_seconds < 0:
            self.cooldown_seconds = 300.0
        self.utilization_low_threshold = safe_float(agi_cfg.get("utilization_low_threshold"), 0.10)
        # 市场状态突变告警的置信度门槛：低于该值只作「疑似变化」提示，不触发突变告警
        self.regime_confidence_threshold = safe_float(agi_cfg.get("regime_confidence_threshold"), 0.5)
        if not 0.0 <= self.regime_confidence_threshold <= 1.0:
            self.regime_confidence_threshold = 0.5
        # regime 强度低门槛：低于该值标注分配建议低置信度（strength 入分配）
        self.regime_strength_low_threshold = safe_float(agi_cfg.get("regime_strength_low_threshold"), 0.5)
        if not 0.0 <= self.regime_strength_low_threshold <= 1.0:
            self.regime_strength_low_threshold = 0.5
        # 资金分析阈值（集中度 HHI / 分散化得分 / 资金效率得分，均为 0-1）
        self.concentration_high_threshold = safe_float(agi_cfg.get("concentration_high_threshold"), 0.6)
        self.diversification_low_threshold = safe_float(agi_cfg.get("diversification_low_threshold"), 0.4)
        self.capital_efficiency_low_threshold = safe_float(agi_cfg.get("capital_efficiency_low_threshold"), 0.15)
        # 低风险闲置资金归集：闲置占比超过此阈值且存在 A/B 级核心策略时，自动生成归集动作
        self.idle_deploy_threshold = safe_float(agi_cfg.get("idle_deploy_threshold"), 0.10)
        # 健康度最小样本量：低于此成交数不评估健康度，判为 N/A（与 contribution_analyzer 口径一致）
        self.min_health_sample = int(safe_float(agi_cfg.get("min_health_sample"), 5))
        self.state_path = agi_cfg.get("state_path") or os.path.join("data", "agi_orchestrator_state.json")
        simulation_cfg = agi_cfg.get("simulation_safety") or {}
        paper_cfg = self.config.get("paper_trading") or {}
        self._simulation_safety_enabled = (
            isinstance(simulation_cfg, dict)
            and bool(simulation_cfg.get("enabled", False))
            and isinstance(paper_cfg, dict)
            and bool(paper_cfg.get("enabled", False))
            and str(paper_cfg.get("mode", "")).lower() == "sandbox"
        )
        self._simulation_fail_closed_threshold = max(
            1,
            int(safe_float(simulation_cfg.get("fail_closed_streak_threshold"), 3))
            if isinstance(simulation_cfg, dict) else 3,
        )
        self._simulation_bear_case_reduce_ratio = max(
            0.0,
            min(
                1.0,
                safe_float(simulation_cfg.get("bear_case_reduce_ratio"), 0.25)
                if isinstance(simulation_cfg, dict) else 0.25,
            ),
        )
        self._simulation_fail_closed_streak = 0
        self._simulation_kill_switch_enabled = False
        self._simulation_kill_switch_reason = ""

        # ── 循环失败熔断（cycle circuit breaker）──
        # run_cycle 连续失败超过阈值时自停，防止静默持续异常
        self._cycle_failure_streak = 0
        self._cycle_failure_threshold = max(
            3, safe_int(agi_cfg.get("cycle_failure_threshold"), 10)
        )
        self._cycle_halted = False
        self._cycle_halt_reason = ""


    def _init_guard_configs(self, agi_cfg: dict) -> None:
        """账户级与策略级阈值型守卫配置（profit_take 至 cost_guard）。"""
        # ── 账户级收益检测自动平仓（profit_take）──
        # AGI 综合账户整体浮盈，达到阈值后生成 profit_take_close 动作，
        # 由 RestrictedExecutionChannel 低风险自动执行（平仓降风险），
        # 与持仓级 ProfitLockEngine 互补：前者锁单仓微利，后者落袋账户级利润。
        pt_cfg = agi_cfg.get("profit_take", {}) or {}
        self._profit_take_enabled = bool(pt_cfg.get("enabled", False))
        self._profit_take_activation_pct = safe_float(pt_cfg.get("activation_pct"), 0.03)
        self._profit_take_max_pct = safe_float(pt_cfg.get("max_pct"), 0.10)
        self._profit_take_max_close_ratio = safe_float(pt_cfg.get("max_close_ratio"), 0.5)
        # 下限护栏：激活阈值不得低于往返手续费，避免无意义平仓
        self._profit_take_activation_pct = max(self._profit_take_activation_pct, 0.005)
        self._profit_take_max_pct = max(self._profit_take_max_pct, self._profit_take_activation_pct)
        self._profit_take_max_close_ratio = max(0.05, min(0.9, self._profit_take_max_close_ratio))

        # ── 主动风控响应（risk_response）──
        # 诊断到策略健康度 F / 连续亏损 / 趋势恶化时，主动生成 reallocate 减配动作，
        # 由 RestrictedExecutionChannel 落地（autonomous 模式），风险早期即收敛敞口，
        # 不再停留在「仅告警」。
        rr_cfg = agi_cfg.get("risk_response", {}) or {}
        self._risk_response_enabled = bool(rr_cfg.get("enabled", False))
        self._risk_response_reduce_target = safe_float(rr_cfg.get("reduce_target"), 0.0)
        self._risk_response_reduce_target = max(0.0, min(1.0, self._risk_response_reduce_target))

        # ── 市场状态自适应（regime_adaptive）──
        # profit_take 落袋力度按市场状态动态调整：趋势市让利润奔跑（放宽落袋），
        # 震荡市积极落袋（收紧落袋）。
        ra_cfg = agi_cfg.get("regime_adaptive", {}) or {}
        self._regime_adaptive_enabled = bool(ra_cfg.get("enabled", False))
        self._trend_profit_take_mult = safe_float(ra_cfg.get("trend_multiplier"), 1.3)
        self._range_profit_take_mult = safe_float(ra_cfg.get("range_multiplier"), 0.8)

        # ── 跨周期学习记忆（learning）──
        # 记录最近若干周期的决策结果（健康度/收益/市场状态），据健康度趋势自适应
        # 微调 profit_take 落袋阈值：改善→放宽（让利润跑）、恶化→收紧（积极落袋）。
        lr_cfg = agi_cfg.get("learning", {}) or {}
        self._learning_enabled = bool(lr_cfg.get("enabled", False))
        self._learning_memory_size = int(safe_float(lr_cfg.get("memory_size"), 10))
        self._learning_memory_size = max(3, min(50, self._learning_memory_size))
        self._learning_max_adjust_pct = safe_float(lr_cfg.get("max_adjust_pct"), 0.4)
        self._learning_max_adjust_pct = max(0.0, min(0.6, self._learning_max_adjust_pct))
        # 决策记忆指数衰减：近期周期权重更高，让 _decision_quality_score 对市场状态
        # 切换更快响应（旧记忆等权导致质量分数滞后于真实状态）。alpha=1.0 等价关闭
        # （默认关闭，向后兼容；仅在 learning 配置显式指定 memory_decay_alpha 时启用）。
        self._learning_memory_decay_alpha = safe_float(
            lr_cfg.get("memory_decay_alpha"), 1.0)
        self._learning_memory_decay_alpha = max(0.5, min(1.0, self._learning_memory_decay_alpha))
        self._decision_memory: deque = deque(maxlen=self._learning_memory_size)

        # ── 目标导向规划（goal_planning）──
        # 基于日/周收益目标与最大回撤约束，动态调整风险预算：
        # 收益达标 → 减仓落袋；接近回撤约束 → 降仓防守。
        gp_cfg = agi_cfg.get("goal_planning", {}) or {}
        self._goal_planning_enabled = bool(gp_cfg.get("enabled", False))
        self._goal_daily_target_pct = safe_float(gp_cfg.get("daily_target_return_pct"), 0.02)
        self._goal_max_drawdown_pct = safe_float(gp_cfg.get("max_drawdown_pct"), 0.08)
        self._goal_near_drawdown_ratio = safe_float(gp_cfg.get("near_drawdown_ratio"), 0.8)
        self._goal_reached_reduce_target = safe_float(gp_cfg.get("goal_reached_reduce_target"), 0.3)
        self._goal_reached_reduce_target = max(0.0, min(1.0, self._goal_reached_reduce_target))

        # ── 策略参数自适应（param_adaptation）──
        # AGI 对健康度 F / 趋势恶化的策略，生成 param_adjust 动作降低杠杆，
        # 由 scheduler 落地（调策略 update_config），实现参数级风险收敛。
        pa_cfg = agi_cfg.get("param_adaptation", {}) or {}
        self._param_adaptation_enabled = bool(pa_cfg.get("enabled", False))
        self._param_health_f_leverage = safe_float(pa_cfg.get("health_f_leverage"), 1.0)
        self._param_declining_leverage = safe_float(pa_cfg.get("declining_leverage"), 2.0)
        # 参数自适应限速：同一策略在 min_interval_cycles 个周期内只调整一次参数，
        # 防止 AGI 过度迭代（曾出现 sniper 在 1.5h 内迭代 20 版杠杆），让参数有
        # 时间沉淀验证后再调整。与 _offensive_min_interval_cycles 同构。
        self._param_adapt_min_interval_cycles = int(safe_float(
            pa_cfg.get("min_interval_cycles"), 3))
        self._param_adapt_min_interval_cycles = max(0, min(100, self._param_adapt_min_interval_cycles))
        # 参数自适应恢复（对称闭环）：此前 param_adaptation 只能降杠杆（单向），策略
        # 健康度 F 降到 1.0 后即使恢复 A/B，杠杆也永久停留低位 → 过度保守、错失盈利，
        # 违背「激进全自动」诉求。健康度恢复（strategy_recovered：grade A/B + improving）
        # 且无回吐/非暂停时，恢复杠杆到 restore_leverage。默认关（升杠杆风险高于降杠杆，
        # 向后兼容），生产按需开启。restore_min_interval_cycles 默认更长（更保守防振荡）。
        self._param_restore_enabled = bool(pa_cfg.get("restore_enabled", False))
        self._param_restore_leverage = safe_float(pa_cfg.get("restore_leverage"), 3.0)
        self._param_restore_leverage = max(0.0, self._param_restore_leverage)
        # 恢复分级：A 级（健康稳定）恢复到 restore_leverage 完整水平；B 级（刚恢复、
        # 尚不稳定）仅恢复到 restore_leverage_b 中间值（更保守），避免 B 级就完全升杠杆。
        self._param_restore_leverage_b = safe_float(pa_cfg.get("restore_leverage_b"), 2.0)
        self._param_restore_leverage_b = max(0.0, self._param_restore_leverage_b)
        self._param_restore_min_interval_cycles = int(safe_float(
            pa_cfg.get("restore_min_interval_cycles"), 5))
        self._param_restore_min_interval_cycles = max(
            0, min(100, self._param_restore_min_interval_cycles))

        # ── 逐币种精细杠杆守卫（symbol_param_guard）──
        # AGI 感知逐币种浮亏（account_manager.get_symbol_unrealized_pnl），单币种浮亏
        # 超阈值时对「该币种」单独精细下调杠杆（param_adjust + symbol 维度），落到
        # currencies.symbol_overrides，实现 ARB 等主流币种在 tier 默认参数之上单独定制
        # 更精细的杠杆/间距——「为 ARB 单独定制更精细的杠杆/间距参数，增强 AGI 能力」。
        spg_cfg = agi_cfg.get("symbol_param_guard", {}) or {}
        self._symbol_param_guard_enabled = bool(spg_cfg.get("enabled", False))
        self._symbol_loss_threshold = safe_float(spg_cfg.get("loss_threshold"), 5.0)
        self._symbol_loss_threshold = max(0.0, self._symbol_loss_threshold)
        self._symbol_reduce_leverage_step = safe_float(spg_cfg.get("reduce_leverage_step"), 1.0)
        self._symbol_reduce_leverage_step = max(0.0, self._symbol_reduce_leverage_step)
        self._symbol_min_leverage = safe_float(spg_cfg.get("min_leverage"), 1.0)
        self._symbol_min_leverage = max(0.0, self._symbol_min_leverage)
        self._symbol_cooldown_cycles = int(safe_float(spg_cfg.get("cooldown_cycles"), 5))
        self._symbol_cooldown_cycles = max(0, self._symbol_cooldown_cycles)

        # ── 现货持有守卫（spot_hold_guard）──
        # AGI 感知逐币种现货持币余额（account_manager.get_spot_holdings），
        # 对现货过度分散（持币种类超限）与现货策略累计盈利达标两种情况收敛现货敞口，
        # 实现「现货不占用过多资金、稳步增长」的现货侧闭环。
        shg_cfg = agi_cfg.get("spot_hold_guard", {}) or {}
        self._spot_hold_guard_enabled = bool(shg_cfg.get("enabled", False))
        self._spot_max_currencies = int(safe_float(shg_cfg.get("max_spot_currencies"), 3))
        self._spot_max_currencies = max(1, self._spot_max_currencies)
        self._spot_profit_take_pct = safe_float(shg_cfg.get("profit_take_pct"), 0.02)
        self._spot_profit_take_pct = max(0.0, self._spot_profit_take_pct)
        # 现货亏损止损回收：现货策略累计亏损占总资金比例达阈值时收敛现货（止损回收资金
        # 到合约），与 profit_take_pct（盈利止盈）对称——现货既「赚了落袋」也「亏了止损」，
        # 不长期占用资金，对应「现货不占用资金、增加合约资金占比」诉求。
        self._spot_loss_take_pct = safe_float(shg_cfg.get("loss_take_pct"), 0.02)
        self._spot_loss_take_pct = max(0.0, self._spot_loss_take_pct)
        self._spot_reduce_target = safe_float(shg_cfg.get("reduce_target"), 0.1)
        self._spot_reduce_target = max(0.0, min(1.0, self._spot_reduce_target))
        self._spot_strategies = ["spot_grid", "spot_martingale"]

        # ── 每小时盈利效率守卫（hourly_pnl_guard）──
        # AGI 感知策略「每小时盈利」（contribution_analyzer.pnl_per_hour），对活跃时长足够、
        # 交易量足够但每小时仍在持续失血（时间价值流失）的策略收敛资金权重，消除「长时间
        # 占用资金却负期望」的低效策略（与频繁交易/杀跌收敛同构，补齐时间维度缺口）。
        hpg_cfg = agi_cfg.get("hourly_pnl_guard", {}) or {}
        self._hourly_pnl_guard_enabled = bool(hpg_cfg.get("enabled", False))
        self._hourly_min_active_hours = safe_float(hpg_cfg.get("min_active_hours"), 24.0)
        self._hourly_min_active_hours = max(0.0, self._hourly_min_active_hours)
        self._hourly_min_trades = int(safe_float(hpg_cfg.get("min_trades"), 3))
        self._hourly_min_trades = max(1, self._hourly_min_trades)
        self._hourly_loss_threshold = safe_float(hpg_cfg.get("hourly_loss_threshold"), 0.5)
        self._hourly_loss_threshold = max(0.0, self._hourly_loss_threshold)
        self._hourly_reduce_target = safe_float(hpg_cfg.get("reduce_target"), 0.1)
        self._hourly_reduce_target = max(0.0, min(1.0, self._hourly_reduce_target))

        # ── 交易频率守卫（trade_frequency_guard）──
        # 与 hourly_pnl_guard（看「每小时盈亏」pnl_per_hour，时间价值流失）区分：本守卫看
        # 「每小时交易笔数」trades_per_hour = total_trades/active_hours——策略即使盈利、手续费
        # 不高，若开仓频率过高（高频刷单）仍属「频繁交易」，单笔滑点/手续费/冲击成本叠加侵蚀利润，
        # 直接对应「消除频繁交易消耗资金」诉求。仅在活跃时长达 min_active_hours 且笔数达 min_trades
        # 时评估。阈值型守卫（非趋势型），从当周期 contribution 读取，不持久化。
        tf_cfg = agi_cfg.get("trade_frequency_guard", {}) or {}
        self._trade_frequency_enabled = bool(tf_cfg.get("enabled", False))
        self._trade_frequency_min_active_hours = safe_float(tf_cfg.get("min_active_hours"), 24.0)
        self._trade_frequency_min_active_hours = max(0.0, self._trade_frequency_min_active_hours)
        self._trade_frequency_min_trades = int(safe_float(tf_cfg.get("min_trades"), 10))
        self._trade_frequency_min_trades = max(1, self._trade_frequency_min_trades)
        self._trade_frequency_threshold = safe_float(tf_cfg.get("frequency_threshold"), 2.0)
        self._trade_frequency_threshold = max(0.0, self._trade_frequency_threshold)
        self._trade_frequency_reduce_target = safe_float(tf_cfg.get("reduce_target"), 0.1)
        self._trade_frequency_reduce_target = max(0.0, min(1.0, self._trade_frequency_reduce_target))

        # ── 风险调整后贡献守卫（risk_adjusted_contribution_guard）──
        # AGI 感知策略「风险调整后贡献」（contribution_analyzer.risk_adjusted_contribution =
        # PnL / MaxDD），对仍盈利但盈利相对所承受回撤过少（小赚大扛，风险收益比失衡）的
        # 策略降杠杆收敛，消除「追涨杀跌、频繁交易」的收益/风险失衡特征。
        rac_cfg = agi_cfg.get("risk_adjusted_contribution_guard", {}) or {}
        self._risk_adjusted_contribution_enabled = bool(rac_cfg.get("enabled", False))
        self._risk_adjusted_contribution_min_trades = int(safe_float(rac_cfg.get("min_trades"), 10))
        self._risk_adjusted_contribution_min_trades = max(1, self._risk_adjusted_contribution_min_trades)
        self._risk_adjusted_contribution_min_ratio = safe_float(rac_cfg.get("min_risk_adjusted_ratio"), 1.0)
        self._risk_adjusted_contribution_min_ratio = max(0.0, self._risk_adjusted_contribution_min_ratio)
        self._risk_adjusted_contribution_leverage = safe_float(rac_cfg.get("deterioration_leverage"), 1.0)
        self._risk_adjusted_contribution_leverage = max(0.0, self._risk_adjusted_contribution_leverage)

        # ── 夏普比率绝对阈值守卫（sharpe_ratio_guard）──
        # AGI 感知策略「夏普比率」（contribution_analyzer.sharpe_ratio = 单笔盈亏均值/标准差），
        # 对「负夏普」（sharpe < min_sharpe_ratio，风险调整后为负收益）的策略降杠杆收敛。
        # 与 sharpe_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——一个策略
        # 夏普长期为负但未连续下降（平坦负值）时，趋势守卫不触发，但策略实际在「承担风险
        # 却负收益」，是纯亏损信号（均值负 = 平均每笔亏损）。构成夏普维度「阈值 + 趋势」双层
        # （与 volatility/资本回报/手续费等指标的阈值+趋势双层对称）。阈值型守卫，无跨周期状态。
        srg_cfg = agi_cfg.get("sharpe_ratio_guard", {}) or {}
        self._sharpe_ratio_enabled = bool(srg_cfg.get("enabled", False))
        self._sharpe_ratio_min_trades = int(safe_float(srg_cfg.get("min_trades"), 10))
        self._sharpe_ratio_min_trades = max(1, self._sharpe_ratio_min_trades)
        self._sharpe_ratio_min_ratio = safe_float(srg_cfg.get("min_sharpe_ratio"), 0.0)
        self._sharpe_ratio_leverage = safe_float(srg_cfg.get("deterioration_leverage"), 1.0)
        self._sharpe_ratio_leverage = max(0.0, self._sharpe_ratio_leverage)

        # ── 策略休眠资金回收守卫（strategy_staleness_guard）──
        # AGI 感知策略「距上次交易小时数」（contribution_analyzer.lifecycle_last_trade_age_hours），
        # 对曾活跃但长时间未交易（资金闲置）的策略回收资金（reallocate decrease），事前释放
        # 闲置资金到活跃策略，对应「资金利用率」诉求。
        ssg_cfg = agi_cfg.get("strategy_staleness_guard", {}) or {}
        self._strategy_staleness_enabled = bool(ssg_cfg.get("enabled", False))
        self._strategy_staleness_reclaim_idle_hours = safe_float(ssg_cfg.get("reclaim_idle_hours"), 48.0)
        self._strategy_staleness_reclaim_idle_hours = max(0.0, self._strategy_staleness_reclaim_idle_hours)
        self._strategy_staleness_min_trades = int(safe_float(ssg_cfg.get("min_trades"), 5))
        self._strategy_staleness_min_trades = max(1, self._strategy_staleness_min_trades)
        self._strategy_staleness_reclaim_target = safe_float(ssg_cfg.get("reclaim_target"), 0.05)
        self._strategy_staleness_reclaim_target = max(0.0, min(1.0, self._strategy_staleness_reclaim_target))

        # ── 健康度骤降守卫（health_crash_guard）──
        # AGI 感知策略「健康度增量」（contribution_analyzer.delta_health = 本周期 health_score
        # 相对上一快照的增量），对单周期健康度骤降（突然恶化）的策略降杠杆收敛。与
        # health_trend_guard（连续 window 周期渐降，事前慢信号）区分：本守卫看「单周期骤降」
        # （急信号）——健康度在一个周期内暴跌，即使尚未连续下降也应收敛。
        hc_cfg = agi_cfg.get("health_crash_guard", {}) or {}
        self._health_crash_enabled = bool(hc_cfg.get("enabled", False))
        self._health_crash_threshold = safe_float(hc_cfg.get("crash_threshold"), 20.0)
        self._health_crash_threshold = max(0.0, self._health_crash_threshold)
        self._health_crash_min_trades = int(safe_float(hc_cfg.get("min_trades"), 10))
        self._health_crash_min_trades = max(1, self._health_crash_min_trades)
        self._health_crash_leverage = safe_float(hc_cfg.get("deterioration_leverage"), 1.0)
        self._health_crash_leverage = max(0.0, self._health_crash_leverage)

        # ── 决策震荡抑制（decision_oscillation_guard）──
        # AGI 抑制「减了又加」的决策震荡：记录各策略上次被防守性减仓的周期号，进攻加仓前
        # 检查该策略是否在 cooldown_cycles 内刚被防守减仓，是则跳过（避免频繁交易消耗资金）。
        do_cfg = agi_cfg.get("decision_oscillation_guard", {}) or {}
        self._oscillation_enabled = bool(do_cfg.get("enabled", False))
        self._oscillation_cooldown_cycles = int(safe_float(do_cfg.get("cooldown_cycles"), 3))
        self._oscillation_cooldown_cycles = max(0, self._oscillation_cooldown_cycles)
        self._last_defensive_reduce_cycle: Dict[str, int] = {}

        # ── 组合多空净敞口监控（net_exposure_guard）──
        # AGI 感知账户多空敞口（account_manager.get_long_exposure/get_short_exposure），
        # 对方向性失衡（净敞口占毛敞口比例过高）收敛敞口，避免组合过度单边押注。
        ne_cfg = agi_cfg.get("net_exposure_guard", {}) or {}
        self._net_exposure_enabled = bool(ne_cfg.get("enabled", False))
        self._net_exposure_imbalance_threshold = safe_float(ne_cfg.get("imbalance_ratio_threshold"), 0.6)
        self._net_exposure_imbalance_threshold = max(0.0, min(1.0, self._net_exposure_imbalance_threshold))
        self._net_exposure_min_gross = safe_float(ne_cfg.get("min_gross_exposure"), 1.0)
        self._net_exposure_min_gross = max(0.0, self._net_exposure_min_gross)
        self._net_exposure_reduce_target = safe_float(ne_cfg.get("reduce_target"), 0.15)
        self._net_exposure_reduce_target = max(0.0, min(1.0, self._net_exposure_reduce_target))

        # ── 账户级杠杆守卫（account_leverage_guard）──
        # account_manager 已维护账户级总杠杆 _current_total_leverage = (已用保证金 + |未实现盈亏|)/权益，
        # 暴露 get_current_leverage()/get_account_summary()["current_leverage"]，且 _check_leverage_exposure
        # 在杠杆 ≥ max_total_leverage 时硬性减仓（事后被动、市场单有滑点）。但 AGI 编排层完全感知不到杠杆，
        # 只用 utilization = used_margin/equity 近似——忽略未实现浮亏对杠杆的放大（浮亏会抬高杠杆、更接近强平），
        # 且无「事前主动收敛 + 暂停进攻」软门控。本守卫补足：AGI 感知账户级杠杆，在杠杆 ≥ soft_threshold_ratio
        # （默认 0.8）× max_total_leverage 时，事前主动收敛最高敞口策略 + 暂停进攻，在硬减仓之前化解强平风险。
        al_cfg = agi_cfg.get("account_leverage_guard", {}) or {}
        self._account_leverage_enabled = bool(al_cfg.get("enabled", False))
        self._account_leverage_soft_ratio = safe_float(al_cfg.get("soft_threshold_ratio"), 0.8)
        self._account_leverage_soft_ratio = max(0.0, min(1.0, self._account_leverage_soft_ratio))
        self._account_leverage_reduce_target = safe_float(al_cfg.get("reduce_target"), 0.15)
        self._account_leverage_reduce_target = max(0.0, min(1.0, self._account_leverage_reduce_target))

        # ── 挂单保证金守卫（pending_margin_guard）──
        # account_manager 已维护挂单保证金 _pending_orders_margin（遍历 live/pending 挂单的
        # quantity×price/leverage 累加）并暴露 get_pending_margin()，且 _check_leverage_exposure
        # 把挂单保证金纳入杠杆计算（total_leverage_with_pending）。但 AGI 编排层感知不到挂单保证金——
        # _available_margin_ratio 用 used_margin（已成交持仓）计算，忽略挂单锁定的隐性资金，导致进攻门控
        # 高估可用资金、挂单成交后总敞口超预期。本守卫补足：AGI 感知挂单保证金占权益比例，占比过高
        # （大量未成交挂单锁定资金，如网格策略密集挂单）时事前收敛 + 暂停进攻，避免隐性敞口兑现时强平。
        pm_cfg = agi_cfg.get("pending_margin_guard", {}) or {}
        self._pending_margin_enabled = bool(pm_cfg.get("enabled", False))
        self._pending_margin_ratio_threshold = safe_float(pm_cfg.get("ratio_threshold"), 0.15)
        self._pending_margin_ratio_threshold = max(0.0, min(1.0, self._pending_margin_ratio_threshold))
        self._pending_margin_reduce_target = safe_float(pm_cfg.get("reduce_target"), 0.15)
        self._pending_margin_reduce_target = max(0.0, min(1.0, self._pending_margin_reduce_target))

        # ── 决策置信度自适应（confidence_adaptation）──
        # 使进攻置信门槛随账户状态联动：权益恶化（风险偏好低）→ 提高门槛（更保守），
        # 权益健康（风险偏好高）→ 保持基础门槛。避免账户回撤时仍低置信进攻。
        cfa_cfg = agi_cfg.get("confidence_adaptation", {}) or {}
        self._confidence_adaptation_enabled = bool(cfa_cfg.get("enabled", False))
        self._confidence_adapt_span = safe_float(cfa_cfg.get("adapt_span"), 0.15)
        self._confidence_adapt_span = max(0.0, min(1.0, self._confidence_adapt_span))

        # ── 成本预算自适应（cost_budget_adaptation）──
        # 滑点/资金费成本比例阈值随权益状态联动：权益健康 → 放宽预算（允许更高成本），
        # 权益恶化 → 收紧预算（更严格），与 confidence_adaptation 同构但方向相反。
        cba_cfg = agi_cfg.get("cost_budget_adaptation", {}) or {}
        self._cost_budget_adaptation_enabled = bool(cba_cfg.get("enabled", False))
        self._cost_budget_adapt_span = safe_float(cba_cfg.get("adapt_span"), 0.15)
        self._cost_budget_adapt_span = max(0.0, min(1.0, self._cost_budget_adapt_span))

        # ── 组合波动率预算守卫（volatility_budget_guard）──
        # AGI 感知策略「单笔盈亏标准差」（contribution_analyzer.volatility），对波动率超过
        # 预算（绝对阈值）的策略降杠杆收敛。与 volatility_trend_guard（波动率连续上升，趋势型）
        # 区分：本守卫看「绝对阈值」，构成波动率维度的「阈值 + 趋势」双层。
        vb_cfg = agi_cfg.get("volatility_budget_guard", {}) or {}
        self._volatility_budget_enabled = bool(vb_cfg.get("enabled", False))
        self._volatility_budget = safe_float(vb_cfg.get("volatility_budget"), 50.0)
        self._volatility_budget = max(0.0, self._volatility_budget)
        self._volatility_budget_min_trades = int(safe_float(vb_cfg.get("min_trades"), 10))
        self._volatility_budget_min_trades = max(1, self._volatility_budget_min_trades)
        self._volatility_budget_leverage = safe_float(vb_cfg.get("deterioration_leverage"), 1.0)
        self._volatility_budget_leverage = max(0.0, self._volatility_budget_leverage)

        # ── 决策记忆质量评估（decision_quality_guard）──
        # AGI 评估自身近期决策质量（盈利周期占比），质量过低时暂停进攻（避免在决策持续
        # 失误时继续进攻）。从 _decision_memory（每周期 total_pnl）计算盈利周期占比。
        dq_cfg = agi_cfg.get("decision_quality_guard", {}) or {}
        self._decision_quality_enabled = bool(dq_cfg.get("enabled", False))
        self._decision_quality_threshold = safe_float(dq_cfg.get("quality_threshold"), 0.4)
        self._decision_quality_threshold = max(0.0, min(1.0, self._decision_quality_threshold))
        self._decision_quality_min_samples = int(safe_float(dq_cfg.get("min_samples"), 3))
        self._decision_quality_min_samples = max(2, self._decision_quality_min_samples)
        # 死锁自愈：触发后完全暂停进攻会形成「不开仓→无盈利→质量分不变→继续暂停」
        # 死循环。recovery_after_cycles 个周期后允许最小试探开单（recovery_boost_scale ×
        # boost_step），给系统一个恢复出口。recovery_lock_count 记录持续触发周期数。
        self._decision_quality_recovery_cycles = int(
            safe_float(dq_cfg.get("recovery_after_cycles"), 8))
        self._decision_quality_recovery_cycles = max(1, self._decision_quality_recovery_cycles)
        self._decision_quality_recovery_scale = safe_float(
            dq_cfg.get("recovery_boost_scale"), 0.5)
        self._decision_quality_recovery_scale = max(
            0.0, min(1.0, self._decision_quality_recovery_scale))
        self._decision_quality_lock_count: int = 0
        # 市场状态条件化决策质量：按 regime（trend_bullish/trend_bearish/range_bound）分桶
        # 评估决策质量，避免不同市场状态的决策互相污染（趋势市的盈利掩盖震荡市的亏损，
        # 导致质量分偏高、guard 该触发却不触发）。当前 regime 样本不足 min_samples 时
        # 回退混合计算（保证 guard 仍能工作）。默认关闭，向后兼容。
        self._decision_quality_regime_conditioned = bool(
            dq_cfg.get("regime_conditioned", False))
        # 单周期盈亏增量（cycle_pnl delta）：_decision_memory 原存累计 total_pnl，
        # 跨周期不变时所有条目同值，导致质量分恒为 0（累计为负）或 1（累计为正），
        # 无法区分单周期决策好坏。改为记录本周期相对上周期的 closed-PnL 增量，
        # _compute_quality_score 据此判定「该周期决策是否盈利」。默认开启（修复语义），
        # 设为 false 回退到累计值（向后兼容旧行为）。
        self._decision_quality_use_cycle_pnl = bool(
            dq_cfg.get("use_cycle_pnl_delta", True))
        # 忽略无平仓周期（cycle_pnl==0）：震荡市长时间无平仓时，cycle_pnl 恒 0，若按
        # p>0 判定盈亏会把「无交易」误判为「非盈利」，导致质量分恒 0、guard 持续误触发
        # 暂停进攻（而实际是没交易，非决策错误）。开启后 cycle_pnl==0 的样本视为中性，
        # 从质量分计算中排除；全无平仓时返回 0.5（中性）。默认开启（修复误触发），
        # 设为 false 回退旧行为。
        self._decision_quality_ignore_zero_pnl = bool(
            dq_cfg.get("ignore_zero_cycle_pnl", True))
        self._last_decision_total_pnl: Optional[float] = None

        # ── 组合压力测试守卫（portfolio_stress_guard）──
        # AGI 对组合做尾部压力测试：假设所有敞口同时下跌 stress_scenario_pct（尾部场景），
        # 估算压力损失 = 毛敞口 × 场景跌幅；压力损失占权益比例 ≥ 预算时收敛敞口。
        ps_cfg = agi_cfg.get("portfolio_stress_guard", {}) or {}
        self._stress_guard_enabled = bool(ps_cfg.get("enabled", False))
        self._stress_scenario_pct = safe_float(ps_cfg.get("stress_scenario_pct"), 0.20)
        self._stress_scenario_pct = max(0.0, min(1.0, self._stress_scenario_pct))
        self._stress_loss_budget = safe_float(ps_cfg.get("stress_loss_budget"), 0.50)
        self._stress_loss_budget = max(0.0, min(1.0, self._stress_loss_budget))
        self._stress_reduce_target = safe_float(ps_cfg.get("reduce_target"), 0.15)
        self._stress_reduce_target = max(0.0, min(1.0, self._stress_reduce_target))
        # 压力场景多样化：除基础场景外增加「严重尾部场景」（更大幅度、更高预算），分级告警
        self._stress_severe_scenario_pct = safe_float(ps_cfg.get("severe_scenario_pct"), 0.40)
        self._stress_severe_scenario_pct = max(0.0, min(1.0, self._stress_severe_scenario_pct))
        self._stress_severe_loss_budget = safe_float(ps_cfg.get("severe_loss_budget"), 0.80)
        self._stress_severe_loss_budget = max(0.0, min(1.0, self._stress_severe_loss_budget))

        # ── 决策溯源与可观测性（decision_lineage）──
        # 每个周期产出 decision_id + 输入快照 + 决策依据(rationale) + 动作清单，
        # 追加到有界持久化历史，供 Dashboard 回溯每一条决策的完整依据链。
        dl_cfg = agi_cfg.get("decision_lineage", {}) or {}
        self._lineage_enabled = bool(dl_cfg.get("enabled", False))
        self._lineage_max_entries = int(safe_float(dl_cfg.get("max_entries"), 200))
        self._lineage_max_entries = max(10, min(2000, self._lineage_max_entries))
        self._lineage_path = dl_cfg.get("path") or os.path.join("data", "agi_decision_lineage.json")

        # ── 自主进攻性资金分配（offensive_allocation）──
        # 趋势确认（趋势市 + 足够强度）且账户健康（回撤受控）时，主动提升
        # A/B 级健康策略的资金权重（进攻加仓），补足「只减仓/归集」的进攻缺口。
        oa_cfg = agi_cfg.get("offensive_allocation", {}) or {}
        self._offensive_enabled = bool(oa_cfg.get("enabled", False))
        self._offensive_min_regime_strength = safe_float(oa_cfg.get("min_regime_strength"), 0.6)
        # 趋势强度上限（开单精准度）：strength 过高说明趋势已极端单边运行，此时追涨杀跌
        # 风险大（追高做多/追低做空）。与 min_regime_strength 构成「够强但不极端」的
        # 健康开单区间，对应用户「只趋势确认后开单、不追涨杀跌」诉求。默认 1.0 = 不设上限
        # （向后兼容），实盘设略低于 1.0 抑制趋势末端追涨杀跌。
        self._offensive_max_regime_strength = safe_float(oa_cfg.get("max_regime_strength"), 1.0)
        self._offensive_max_regime_strength = max(0.0, min(1.0, self._offensive_max_regime_strength))
        self._offensive_max_drawdown_pct = safe_float(oa_cfg.get("max_drawdown_pct"), 0.05)
        self._offensive_boost_step = safe_float(oa_cfg.get("boost_step"), 0.05)
        self._offensive_max_target = safe_float(oa_cfg.get("max_target"), 0.4)
        self._offensive_boost_step = max(0.0, self._offensive_boost_step)
        self._offensive_max_target = max(0.0, min(1.0, self._offensive_max_target))
        # 信号质量门槛强化：进攻开单不仅要趋势够强（strength），还要够确定（confidence）。
        self._offensive_min_regime_confidence = safe_float(oa_cfg.get("min_regime_confidence"), 0.0)
        self._offensive_min_regime_confidence = max(0.0, min(1.0, self._offensive_min_regime_confidence))
        # 信号共振过滤：进攻候选不仅健康度 A/B，还需趋势不衰退 + 累计盈利为正（多信号共振）
        self._signal_resonance_enabled = bool(oa_cfg.get("signal_resonance", False))
        # 开单时机校准：趋势确认周期——市场状态需持续 ≥ trend_confirmation_cycles 个周期才开单
        self._trend_confirmation_cycles = int(safe_float(oa_cfg.get("trend_confirmation_cycles"), 0))
        self._trend_confirmation_cycles = max(0, self._trend_confirmation_cycles)
        # 状态机：当前市场状态 + 已持续周期数（供趋势确认判断）
        # 注：独立变量名，避免与既有 regime_shift 检测使用的 _last_regime 冲突
        self._trend_confirmed_regime: Optional[str] = None
        self._trend_confirmed_streak: int = 0
        # 进攻观察期冷却：同一策略至少间隔 min_interval_cycles 个周期才能再次加仓，
        # 防止 AGI 连续追高加仓（对应用户「消除追涨杀跌」诉求）。
        self._offensive_min_interval_cycles = int(safe_float(oa_cfg.get("min_interval_cycles"), 5))
        self._offensive_min_interval_cycles = max(1, min(1000, self._offensive_min_interval_cycles))
        # 震荡市进攻（增强开单能力）：range_bound 下为震荡策略（grid 高抛低吸）生成进攻机会，
        # 补足「仅趋势市进攻」的开单缺口——震荡市是网格/震荡收割策略的主战场，低买高卖
        # 符合「低位开多、高位开空」原则，不追涨杀跌。
        self._offensive_range_bound_enabled = bool(oa_cfg.get("range_bound_enabled", False))
        self._offensive_range_bound_min_strength = safe_float(oa_cfg.get("range_bound_min_strength"), 0.3)
        rb_strats = oa_cfg.get("range_bound_strategies", ["grid", "oscillation_harvest"])
        if isinstance(rb_strats, str):
            rb_strats = [s.strip() for s in rb_strats.split(",") if s.strip()]
        self._offensive_range_bound_strategies = set(rb_strats)
        # 震荡市进攻参数独立化：震荡市「快进快出」节奏与趋势市「确认后持续加仓」不同，
        # 需更小幅试探（小 boost_step）、更低封顶（低 max_target）、更短冷却（机会转瞬即逝）。
        # 缺省回退到趋势市参数（向后兼容）。
        self._offensive_range_bound_boost_step = safe_float(
            oa_cfg.get("range_bound_boost_step"), self._offensive_boost_step)
        self._offensive_range_bound_max_target = safe_float(
            oa_cfg.get("range_bound_max_target"), self._offensive_max_target)
        self._offensive_range_bound_min_interval_cycles = int(safe_float(
            oa_cfg.get("range_bound_min_interval_cycles"), self._offensive_min_interval_cycles))
        self._offensive_range_bound_boost_step = max(0.0, self._offensive_range_bound_boost_step)
        self._offensive_range_bound_max_target = max(0.0, min(1.0, self._offensive_range_bound_max_target))
        self._offensive_range_bound_min_interval_cycles = max(1, min(1000, self._offensive_range_bound_min_interval_cycles))
        # 恢复期渐进进攻（recovery_offense）：账户从 EMERGENCY 恢复到 RECOVERY 后，默认 AGI 完全
        # 禁止进攻（mode not in decline/recovery/emergency）。本开关让 AGI 在 RECOVERY 恢复期
        # 利用 equity_monitor 的 position_multiplier（渐进加仓乘数）做谨慎渐进进攻——乘数从
        # floor 按 bar 回升到 ceiling，进攻力度随恢复进度逐步放大，而非「恢复期零进攻 →
        # NORMAL 满额进攻」的跳变，对应「稳步增长」诉求。
        self._recovery_offense_enabled = bool(oa_cfg.get("recovery_offense_enabled", False))
        self._recovery_offense_min_multiplier = max(0.0, safe_float(
            oa_cfg.get("recovery_offense_min_multiplier"), 0.1))
        # 恢复期多档渐进曲线（recovery_offense_gears）：按 position_multiplier 分档，
        # 每档独立 boost_scale 缩放进攻步长，实现「恢复进度→进攻力度」平滑映射。
        self._recovery_offense_gears_enabled = bool(oa_cfg.get("recovery_offense_gears_enabled", False))
        _gears_cfg = oa_cfg.get("recovery_offense_gears") or {}
        _emergency = _gears_cfg.get("emergency_resume") or {}
        _ramp = _gears_cfg.get("recovery_ramp") or {}
        self._recovery_gear_emergency_threshold = max(0.0, min(1.0, safe_float(
            _emergency.get("multiplier_threshold"), 0.5)))
        self._recovery_gear_emergency_scale = max(0.0, min(1.0, safe_float(
            _emergency.get("boost_scale"), 0.2)))
        self._recovery_gear_ramp_threshold = max(self._recovery_gear_emergency_threshold, min(1.0, safe_float(
            _ramp.get("multiplier_threshold"), 0.7)))
        self._recovery_gear_ramp_scale = max(0.0, min(1.0, safe_float(
            _ramp.get("boost_scale"), 0.6)))
        self._recovery_gear_full_threshold = max(self._recovery_gear_ramp_threshold, min(1.0, safe_float(
            _gears_cfg.get("full_threshold"), 0.9)))
        # 进攻火力集中：每周期最多同时对 max_offensive_strategies 个策略进攻加仓，
        # 按 health_score 降序取最优——避免资金撒网过宽（单策略加仓不足）且交易笔数过多
        # （手续费侵蚀）。集中优势火力到质量最高的策略，呼应「消除频繁交易消耗资金」。
        self._offensive_max_offensive_strategies = int(safe_float(
            oa_cfg.get("max_offensive_strategies"), 3))
        self._offensive_max_offensive_strategies = max(1, min(100, self._offensive_max_offensive_strategies))
        # 震荡市火力集中独立上限：震荡市「快进快出、机会转瞬即逝」更应集中到更少最优策略
        # （火力更集中），趋势市「确认后持续加仓」可略分散。缺省回退到 max_offensive_strategies
        # （向后兼容），与震荡市其他参数（boost_step/max_target/min_interval_cycles）分轨一致。
        self._offensive_range_bound_max_offensive_strategies = int(safe_float(
            oa_cfg.get("range_bound_max_offensive_strategies"), self._offensive_max_offensive_strategies))
        self._offensive_range_bound_max_offensive_strategies = max(
            1, min(100, self._offensive_range_bound_max_offensive_strategies))
        # 进攻止盈回落：上次进攻加仓后策略累计盈亏超过阈值 → 落袋为安，减仓回落，
        # 闭环「进攻加仓→盈利达标→自动回落」，避免进攻敞口永远不收缩、利润无法锁定。
        pt_cfg = oa_cfg.get("profit_take", {}) or {}
        self._offensive_profit_take_enabled = bool(pt_cfg.get("enabled", False))
        self._offensive_profit_take_pnl_threshold = safe_float(
            pt_cfg.get("pnl_threshold"), 5.0)
        self._offensive_profit_take_revert_step = safe_float(
            pt_cfg.get("revert_step"), self._offensive_boost_step)
        self._offensive_profit_take_pnl_threshold = max(0.0, self._offensive_profit_take_pnl_threshold)
        self._offensive_profit_take_revert_step = max(0.0, self._offensive_profit_take_revert_step)
        # 止盈阶梯式减仓：盈利远超阈值时按超阈值幅度放大减仓（多赚多减、锁定更多利润），
        # 封顶 revert_max_multiplier（默认 1.0 = 不缩放，向后兼容）。
        self._offensive_profit_take_revert_max_mult = max(1.0, safe_float(
            pt_cfg.get("revert_max_multiplier"), 1.0))
        # 止盈后冷却期：止盈后 cooldown_cycles 内禁止重新进攻该策略，
        # 与止损后冷却对称——「刚止盈就再进」同样是追涨、频繁交易消耗资金。
        self._offensive_profit_take_cooldown_cycles = int(safe_float(
            pt_cfg.get("cooldown_cycles"), 0))
        self._offensive_profit_take_cooldown_cycles = max(0, min(1000, self._offensive_profit_take_cooldown_cycles))
        # 进攻止损回落：上次进攻加仓后策略累计亏损超过阈值 → 止损减仓回落，
        # 与止盈回落对称，闭环进攻风控——避免亏损敞口持续放大、越亏越多。
        sl_cfg = oa_cfg.get("stop_loss", {}) or {}
        self._offensive_stop_loss_enabled = bool(sl_cfg.get("enabled", False))
        self._offensive_stop_loss_pnl_threshold = safe_float(
            sl_cfg.get("pnl_threshold"), 5.0)
        self._offensive_stop_loss_revert_step = safe_float(
            sl_cfg.get("revert_step"), self._offensive_boost_step)
        self._offensive_stop_loss_pnl_threshold = max(0.0, self._offensive_stop_loss_pnl_threshold)
        self._offensive_stop_loss_revert_step = max(0.0, self._offensive_stop_loss_revert_step)
        # 止损阶梯式减仓：亏损远超阈值时按超阈值幅度放大减仓（多亏多减、快速止血），
        # 封顶 revert_max_multiplier（默认 1.0 = 不缩放，向后兼容）。
        self._offensive_stop_loss_revert_max_mult = max(1.0, safe_float(
            sl_cfg.get("revert_max_multiplier"), 1.0))
        # 止损后冷却期：止损后 cooldown_cycles 内禁止重新进攻该策略，
        # 避免「刚亏就加」的频繁交易消耗资金。
        self._offensive_stop_loss_cooldown_cycles = int(safe_float(
            sl_cfg.get("cooldown_cycles"), 10))
        self._offensive_stop_loss_cooldown_cycles = max(1, min(1000, self._offensive_stop_loss_cooldown_cycles))
        # 进攻力度动量缩放：按 regime strength 归一化后映射到 [min_mult, max_mult]，
        # 强信号加大仓、弱信号小仓试——精准匹配信号质量，避免「一刀切」固定加仓。
        self._offensive_momentum_scaling_enabled = bool(oa_cfg.get("momentum_scaling_enabled", False))
        self._offensive_momentum_min_mult = safe_float(
            oa_cfg.get("momentum_scaling_min_multiplier"), 0.5)
        self._offensive_momentum_max_mult = safe_float(
            oa_cfg.get("momentum_scaling_max_multiplier"), 1.5)
        self._offensive_momentum_min_mult = max(0.0, self._offensive_momentum_min_mult)
        self._offensive_momentum_max_mult = max(self._offensive_momentum_min_mult, self._offensive_momentum_max_mult)
        # 账户级总进攻敞口上限：所有策略目标权重之和（总部署比例）不得突破该上限。
        # 单策略封顶（max_target）只约束「单点火力」，火力集中会同时加仓多策略，
        # 若无账户级总敞口封顶，多策略叠加仍可能把组合推到超配甚至杠杆状态——
        # 「进攻」也要有账户级总敞口封顶，呼应「稳健资金增长、不冒进」诉求。
        self._offensive_max_total_allocation = safe_float(oa_cfg.get("max_total_allocation"), 1.0)
        self._offensive_max_total_allocation = max(0.0, min(10.0, self._offensive_max_total_allocation))
        # 进攻归因周期过期（TTL）：entry_pnl 基线超过 attribution_ttl_cycles 未触发止盈/止损
        # 则自动过期清除，避免陈旧基线长期阻塞重新进攻（默认 0 = 永不过期，向后兼容）。
        self._offensive_attribution_ttl_cycles = int(safe_float(
            oa_cfg.get("attribution_ttl_cycles"), 0))
        self._offensive_attribution_ttl_cycles = max(0, min(10000, self._offensive_attribution_ttl_cycles))
        # 连续进攻次数上限：同一策略「无了结」（未经历止盈/止损/防守减仓）连续进攻加仓
        # 达到该上限后暂停，防止无了结地一路追高加仓（对应「消除追涨杀跌」）。
        # 默认 0 = 不限，向后兼容。
        self._offensive_max_consecutive = int(safe_float(
            oa_cfg.get("max_consecutive_offenses"), 0))
        self._offensive_max_consecutive = max(0, min(1000, self._offensive_max_consecutive))
        # 进攻与账户可用保证金联动：仅当账户可用保证金占总资金比例 ≥ min_available_margin_ratio
        # 时才进攻加仓，避免保证金不足时强行加仓被拒/被动减仓。默认 disabled，向后兼容。
        self._offensive_margin_check_enabled = bool(oa_cfg.get("available_margin_check_enabled", False))
        self._offensive_min_available_margin_ratio = safe_float(
            oa_cfg.get("min_available_margin_ratio"), 0.1)
        self._offensive_min_available_margin_ratio = max(0.0, self._offensive_min_available_margin_ratio)
        # 进攻最小增幅保护：动量缩放/自适应风险缩放后单次加仓幅度若低于 min_boost_delta 则跳过，
        # 避免微调（如 0.5% 仓位）徒耗手续费，且避免为「会被 cost_guard 过滤的微动作」污染
        # 归因基线/观察期冷却/连续进攻计数状态。默认 0 = 无下限，向后兼容。
        self._offensive_min_boost_delta = safe_float(oa_cfg.get("min_boost_delta"), 0.0)
        self._offensive_min_boost_delta = max(0.0, self._offensive_min_boost_delta)
        # 进攻强化学习反馈循环：止盈→正反馈（+1）、止损→负反馈（-1），EMA 平滑为
        # 滚动分数 [-1,1]，下次对该策略进攻时按分数缩放 boost_step——对的决策加大
        # 步长（奖励）、错的决策缩小步长（惩罚），形成「进攻→了结→学习→调整」闭环。
        # 与 attribution（控方向对错，binary gate）互补：attribution 是硬门控（转差就不加），
        # rl_feedback 是软调节（加多少按历史胜率调整）。默认关闭，向后兼容。
        self._offensive_rl_feedback_enabled = bool(oa_cfg.get("rl_feedback_enabled", False))
        self._offensive_rl_adaptation_span = safe_float(
            oa_cfg.get("rl_adaptation_span"), 0.1)
        self._offensive_rl_adaptation_span = max(0.0, min(1.0, self._offensive_rl_adaptation_span))
        self._offensive_rl_min_mult = safe_float(oa_cfg.get("rl_min_multiplier"), 0.5)
        self._offensive_rl_max_mult = safe_float(oa_cfg.get("rl_max_multiplier"), 1.5)
        self._offensive_rl_min_mult = max(0.0, self._offensive_rl_min_mult)
        self._offensive_rl_max_mult = max(self._offensive_rl_min_mult, self._offensive_rl_max_mult)
        self._offensive_rl_ema_alpha = safe_float(oa_cfg.get("rl_ema_alpha"), 0.3)
        self._offensive_rl_ema_alpha = max(0.01, min(1.0, self._offensive_rl_ema_alpha))
        # 进攻反馈暖启动：策略尚无进攻反馈历史时，用账户级 decision_quality 作为先验
        # 初始化其反馈倍率——避免所有新策略恒以 mult=1.0 起步（RL 循环需首次进攻了结
        # 才能学习，暖启动让循环从首个进攻就有方向）。映射：dq∈[0,1] → score∈[-1,1]。
        # 默认开启，可关闭回退到无历史=1.0。
        self._offensive_rl_warm_start = bool(oa_cfg.get("rl_warm_start_enabled", True))
        # Kelly 缩放：RL 反馈从 +1/-1 binary EMA 升级为 EV-based Kelly fraction。
        # 追踪每策略 win/loss 统计，计算 EV 和 Kelly fraction，映射到 boost 倍率。
        # 与 rl_feedback 共存：开启时 Kelly 替代 binary EMA，关闭时回退。
        self._offensive_kelly_enabled = bool(oa_cfg.get("kelly_scaling_enabled", False))
        self._offensive_kelly_fraction = max(0.01, min(1.0, safe_float(
            oa_cfg.get("kelly_fraction"), 0.5)))
        self._offensive_kelly_min_mult = max(0.0, safe_float(
            oa_cfg.get("kelly_min_multiplier"), 0.3))
        self._offensive_kelly_max_mult = max(
            self._offensive_kelly_min_mult, safe_float(
                oa_cfg.get("kelly_max_multiplier"), 2.0))
        self._offensive_kelly_floor_samples = max(2, int(safe_float(
            oa_cfg.get("kelly_floor_samples"), 5)))
        # 进攻方向自然对冲：组合净敞口偏多时优先加空策略、偏空时优先加多策略。
        self._offensive_natural_hedging_enabled = bool(oa_cfg.get("natural_hedging_enabled", False))
        self._offensive_natural_hedging_mult = max(0.5, safe_float(
            oa_cfg.get("natural_hedging_mult"), 1.3))
        self._offensive_natural_hedging_threshold = max(0.0, min(1.0, safe_float(
            oa_cfg.get("natural_hedging_threshold"), 0.2)))
        # 震荡市进攻分桶：不同交易模式用不同 boost_step。
        self._offensive_range_buckets_enabled = bool(oa_cfg.get("range_bound_buckets_enabled", False))
        rb_buckets_cfg = oa_cfg.get("range_bound_buckets") or {}
        self._offensive_range_buckets: Dict[str, Dict[str, Any]] = {}
        if isinstance(rb_buckets_cfg, dict):
            for bucket_name, bucket_cfg in rb_buckets_cfg.items():
                if not isinstance(bucket_cfg, dict):
                    continue
                strats = bucket_cfg.get("strategies", "")
                if isinstance(strats, str):
                    strats = {s.strip() for s in strats.split(",") if s.strip()}
                elif isinstance(strats, list):
                    strats = set(strats)
                else:
                    strats = set()
                self._offensive_range_buckets[str(bucket_name)] = {
                    "strategies": strats,
                    "boost_step": max(0.0, safe_float(
                        bucket_cfg.get("boost_step"), self._offensive_range_bound_boost_step)),
                }
        # 进攻连续盈利加速：连续盈利→缩短冷却，连续亏损→延长冷却。
        self._offensive_streak_enabled = bool(oa_cfg.get("streak_acceleration_enabled", False))
        self._offensive_streak_win_reduce = max(0, int(safe_float(
            oa_cfg.get("streak_win_reduce"), 1)))
        self._offensive_streak_loss_extend = max(0, int(safe_float(
            oa_cfg.get("streak_loss_extend"), 2)))
        self._offensive_streak_max_adj = max(0, int(safe_float(
            oa_cfg.get("streak_max_adjustment"), 3)))
        # 进攻入场价快照：止盈/止损从累计 PnL 升级为当前价 vs 入场均价。
        self._offensive_entry_price_enabled = bool(oa_cfg.get("entry_price_snapshot_enabled", False))
        # 进攻力度胜率自适应（win_rate_scaling）：momentum_scaling 仅按 regime strength
        # 缩放 boost_step，但同 regime 下不同策略胜率差异巨大（A 级 80% 胜率与 B 级 35%
        # 胜率不应同倍加仓）。开启后按策略 win_rate 线性映射到 [min_mult, max_mult]，
        # 胜率越高进攻倍率越大、胜率越低越收敛试探——与 momentum_scaling（市场级）
        # 乘法叠加，形成「市场级 × 策略级」双维缩放。默认关闭，向后兼容。
        self._offensive_win_rate_scaling_enabled = bool(
            oa_cfg.get("win_rate_scaling_enabled", False))
        self._offensive_win_rate_min_mult = safe_float(
            oa_cfg.get("win_rate_scaling_min_multiplier"), 0.5)
        self._offensive_win_rate_max_mult = safe_float(
            oa_cfg.get("win_rate_scaling_max_multiplier"), 1.5)
        self._offensive_win_rate_floor = safe_float(
            oa_cfg.get("win_rate_scaling_floor"), 0.5)
        self._offensive_win_rate_min_mult = max(0.0, self._offensive_win_rate_min_mult)
        self._offensive_win_rate_max_mult = max(
            self._offensive_win_rate_min_mult, self._offensive_win_rate_max_mult)
        # win_rate_floor 上限保护：>1.0 无意义（win_rate∈[0,1]，floor 应在 [0,1])
        self._offensive_win_rate_floor = max(0.0, min(1.0, self._offensive_win_rate_floor))
        # 进攻信号多因子加权分数（offense_quality_score）：signal_resonance 当前是
        # binary gate（health A/B + trend!=declining + total_pnl>0），粗糙——A 级+刚止跌+
        # 微利 与 A 级+持续上升+高夏普 都满足。升级为加权分数 [0,1]：
        #   score = w_health*health + w_win_rate*win_rate
        #         + w_sharpe*sigmoid(sharpe/scale) + w_capital*sigmoid(pnl_per_capital/scale)
        # 分数 < min_quality_score 不进入进攻候选；分数可映射到 boost 倍率 quality_mult。
        # 与 signal_resonance 共存：开启时由 quality_score 替代 binary gate；关闭回退。
        # 默认关闭，向后兼容。
        oqs_cfg = oa_cfg.get("offense_quality_score", {}) or {}
        self._offensive_quality_score_enabled = bool(
            oa_cfg.get("offense_quality_score_enabled", False))
        self._offensive_min_quality_score = safe_float(
            oqs_cfg.get("min_quality_score"), 0.0)
        self._offensive_min_quality_score = max(0.0, min(1.0, self._offensive_min_quality_score))
        self._offensive_quality_to_boost = bool(oqs_cfg.get("quality_to_boost", False))
        self._offensive_quality_min_mult = safe_float(
            oqs_cfg.get("quality_min_multiplier"), 0.5)
        self._offensive_quality_max_mult = safe_float(
            oqs_cfg.get("quality_max_multiplier"), 1.5)
        self._offensive_quality_min_mult = max(0.0, self._offensive_quality_min_mult)
        self._offensive_quality_max_mult = max(
            self._offensive_quality_min_mult, self._offensive_quality_max_mult)
        # 多因子权重：运行时归一化（总和=1），全 0 回退等权 0.25
        self._offensive_quality_w_health = safe_float(
            oqs_cfg.get("weight_health"), 0.4)
        self._offensive_quality_w_win_rate = safe_float(
            oqs_cfg.get("weight_win_rate"), 0.2)
        self._offensive_quality_w_sharpe = safe_float(
            oqs_cfg.get("weight_sharpe"), 0.2)
        self._offensive_quality_w_capital = safe_float(
            oqs_cfg.get("weight_capital_return"), 0.2)
        # 归一化尺度：sharpe/capital 是实数，sigmoid 映射到 [0,1]，
        # scale 越大映射越平缓（更宽容），scale 越小映射越陡（更敏感）。
        self._offensive_quality_sharpe_scale = max(
            0.01, safe_float(oqs_cfg.get("sharpe_scale"), 2.0))
        self._offensive_quality_capital_scale = max(
            0.01, safe_float(oqs_cfg.get("capital_return_scale"), 10.0))
        # 进攻最小硬门控（hard_gate）：alert 级 min_boost_delta 过滤后，策略级再硬门控——
        # 经 Kelly/质量/自然对冲等缩放后 strategy_boost 低于阈值则完全阻止该策略进攻
        # （微调徒耗手续费且污染归因状态）。与 alert 级 min_boost_delta 叠加。
        self._offensive_hard_gate_enabled = bool(oa_cfg.get("hard_gate_enabled", False))
        self._offensive_hard_gate_min_boost = max(0.0, safe_float(
            oa_cfg.get("hard_gate_min_boost"), 0.005))
        # 跨周期进攻序列学习（sequence_learning）：追踪各策略连续进攻结果序列（对/错），
        # 用 N-gram 模型预测下次进攻方向——连续 N 次对→加大 boost；连续 N 次错→缩小。
        # 与 streak_acceleration（调冷却）互补：streak 调「何时进攻」，sequence 调「进攻多少」。
        self._offensive_sequence_learning_enabled = bool(oa_cfg.get("sequence_learning_enabled", False))
        self._offensive_sequence_ngram = max(2, int(safe_float(
            oa_cfg.get("sequence_learning_ngram"), 3)))
        self._offensive_sequence_min_samples = max(1, int(safe_float(
            oa_cfg.get("sequence_learning_min_samples"), 5)))
        self._offensive_sequence_boost_scale = max(0.0, min(1.0, safe_float(
            oa_cfg.get("sequence_learning_boost_scale"), 0.3)))

        # ── 自主策略生命周期管理（strategy_lifecycle）──
        # 诊断到「永久冻结（试探耗尽）/ 休眠」策略时，主动生成 strategy_pause 动作，
        # 由 scheduler 落地（调 strategy_manager.pause_strategy 停开新仓），完成
        # 「诊断→执行」闭环，避免持续亏损/闲置策略继续占用算力与资金。
        sl_cfg = agi_cfg.get("strategy_lifecycle", {}) or {}
        self._strategy_lifecycle_enabled = bool(sl_cfg.get("enabled", False))
        self._pause_permanently_frozen = bool(sl_cfg.get("pause_permanently_frozen", True))
        self._pause_dormant = bool(sl_cfg.get("pause_dormant", True))
        # 自主恢复：AGI 暂停过的策略在健康度改善后自动 resume（补足 pause 的对称闭环）
        self._resume_recovered = bool(sl_cfg.get("resume_recovered", True))

        # ── 自适应风险偏好（adaptive_risk）──
        # 基于近期权益轨迹维护一个 [0,1] 的风险偏好：权益上升 → 偏好升高（进攻），
        # 权益下跌 → 偏好降低（收敛）。用于动态抑制进攻性加仓，使 AGI 从自身
        # 决策结果中学习，避免在账户回撤时继续进攻。
        ar_cfg = agi_cfg.get("adaptive_risk", {}) or {}
        self._adaptive_risk_enabled = bool(ar_cfg.get("enabled", False))
        self._adaptive_risk_window = int(safe_float(ar_cfg.get("window"), 5))
        self._adaptive_risk_window = max(3, min(50, self._adaptive_risk_window))
        self._adaptive_risk_min_appetite = safe_float(ar_cfg.get("min_appetite"), 0.2)
        self._adaptive_risk_min_boost_ratio = safe_float(ar_cfg.get("min_boost_ratio"), 0.3)
        self._adaptive_risk_min_appetite = max(0.0, min(1.0, self._adaptive_risk_min_appetite))
        self._adaptive_risk_min_boost_ratio = max(0.0, min(1.0, self._adaptive_risk_min_boost_ratio))
        # 回撤感知风险偏好：仅看权益斜率会忽略「回撤深度」——深度回撤未恢复时即使
        # 近期微升，斜率型偏好仍偏高，导致在回撤未恢复时过快加仓。开启后按当前回撤
        # 深度叠加乘法惩罚：drawdown_scale（默认 0.2）处回撤 20% → 惩罚归零（完全收敛）。
        self._adaptive_risk_drawdown_aware = bool(ar_cfg.get("drawdown_aware", True))
        self._adaptive_risk_drawdown_scale = safe_float(ar_cfg.get("drawdown_scale"), 0.2)
        self._adaptive_risk_drawdown_scale = max(
            0.01, min(1.0, self._adaptive_risk_drawdown_scale))

        # ── 动作冲突消解与优先级仲裁（action_reconciliation）──
        # 多个动作生成器（进攻加仓 / 风控减仓 / 停开新仓 / 降杠杆）在同一周期可能对
        # 同一策略产出相互矛盾的动作。按「风险收敛优先」原则仲裁：降风险动作拥有
        # 最高优先级，凡被降风险的策略，其进攻动作一律抑制；同策略 reallocate 去重。
        rc_cfg = agi_cfg.get("action_reconciliation", {}) or {}
        self._reconciliation_enabled = bool(rc_cfg.get("enabled", False))
        self._min_confidence = safe_float(rc_cfg.get("min_confidence"), 0.5)
        self._min_confidence = max(0.0, min(1.0, self._min_confidence))

        # ── 多时间尺度分层自治（timescale）──
        # 战略性决策（资金重分配/进攻加仓/目标规划/策略生命周期）需要长观察窗口，
        # 战术性决策（风险响应/参数自适应/收益落袋/归集）需要快速响应。二者在同一
        # cooldown 周期混跑会引入噪声震荡，故按快/慢尺度分层：慢尺度动作生成器仅在
        # 每 slow_cycle_interval 个周期执行一次。未启用时保持向后兼容（每周期全执行）。
        ts_cfg = agi_cfg.get("timescale", {}) or {}
        self._timescale_enabled = bool(ts_cfg.get("enabled", False))
        self._slow_cycle_interval = int(safe_float(ts_cfg.get("slow_cycle_interval"), 10))
        self._slow_cycle_interval = max(1, min(1000, self._slow_cycle_interval))

        # ── 组合级分散化响应（diversification）──
        # 诊断到「集中度过高（HHI 跨阈值）」时，主动降低最高权重策略的权重（分散化），
        # 补足「组合级风险诊断→响应」的缺口（此前 high_concentration 只告警不动作）。
        dv_cfg = agi_cfg.get("diversification", {}) or {}
        self._diversification_enabled = bool(dv_cfg.get("enabled", False))
        self._diversification_reduce_target = safe_float(dv_cfg.get("reduce_target"), 0.2)
        self._diversification_reduce_target = max(0.0, min(1.0, self._diversification_reduce_target))

        # ── 组合级相关性感知与响应（correlation）──
        # 感知 StrategyCorrelationAnalyzer 的策略间相关性（平均/最大 pair 相关性、
        # 有效 N 侵蚀），诊断到高相关/有效 N 侵蚀时降低最高权重策略权重，
        # 补足「组合级风险」的第二个维度（集中度之外的相关性风险）。
        corr_cfg = agi_cfg.get("correlation", {}) or {}
        self._correlation_enabled = bool(corr_cfg.get("enabled", False))
        self._correlation_high_threshold = safe_float(corr_cfg.get("high_corr_threshold"), 0.7)
        self._correlation_high_threshold = max(0.0, min(1.0, self._correlation_high_threshold))
        self._correlation_reduce_target = safe_float(corr_cfg.get("reduce_target"), 0.2)
        self._correlation_reduce_target = max(0.0, min(1.0, self._correlation_reduce_target))

        # ── 组合级资金效率响应（portfolio_efficiency_guard）──
        # 诊断到「资金效率偏低（low_capital_efficiency，efficiency_score 跨阈值）」时，
        # 主动降低最高权重策略的权重（收敛低效资金暴露），补足「组合级资金效率诊断→响应」
        # 缺口（此前 low_capital_efficiency 只告警不动作）。与 diversification（集中度）、
        # correlation（相关性）、synergy（协同度）、tail_risk（尾部风险）并列，是组合级
        # 「资金效率」维度的响应——效率低 = 资金未被高效利用（费率/资本回报/风险调整后
        # 收益综合偏弱），收敛最大敞口以释放低效占用资金。阈值型守卫，无跨周期状态。
        pe_cfg = agi_cfg.get("portfolio_efficiency_guard", {}) or {}
        self._portfolio_efficiency_enabled = bool(pe_cfg.get("enabled", False))
        self._portfolio_efficiency_reduce_target = safe_float(pe_cfg.get("reduce_target"), 0.15)
        self._portfolio_efficiency_reduce_target = max(0.0, min(1.0, self._portfolio_efficiency_reduce_target))

        # ── 组合级资金效率趋势外推（portfolio_efficiency_trend_guard）──
        # 与 portfolio_efficiency_guard（阈值型：efficiency_score 跌破阈值才收敛，事后）区分：
        # 本守卫追踪 efficiency_score 跨周期时序，检测连续 window 周期严格下降——资金效率
        # 持续劣化（费率/资本回报/风险调整后收益综合走弱）的事前预警，尚未跌破阈值即收敛。
        # 与 portfolio_health_trend（组合健康度下降，看收益/风险质量）区分：本守卫看「资金
        # 利用效率」下降（资金未高效利用），二者正交。至此组合级资金效率维度形成「阈值 +
        # 趋势」双层。仅在成交数 ≥ min_sample 时追踪（无成交时 efficiency 恒 0 稳定不下降）。
        pet_cfg = agi_cfg.get("portfolio_efficiency_trend_guard", {}) or {}
        self._portfolio_efficiency_trend_enabled = bool(pet_cfg.get("enabled", False))
        self._portfolio_efficiency_trend_window = int(safe_float(pet_cfg.get("window"), 3))
        self._portfolio_efficiency_trend_window = max(2, min(20, self._portfolio_efficiency_trend_window))
        self._portfolio_efficiency_trend_min_sample = int(safe_float(pet_cfg.get("min_sample"), 10))
        self._portfolio_efficiency_trend_min_sample = max(1, min(10000, self._portfolio_efficiency_trend_min_sample))
        self._portfolio_efficiency_trend_reduce_target = safe_float(pet_cfg.get("reduce_target"), 0.15)
        self._portfolio_efficiency_trend_reduce_target = max(0.0, min(1.0, self._portfolio_efficiency_trend_reduce_target))

        # ── 成本意识调仓门控（cost_guard）──
        # 对 AGI 生成的所有 reallocate 动作统一施加「最小调仓幅度」过滤：
        # 目标权重与当前权重差异小于 min_delta 时丢弃，避免微小调仓被手续费/滑点
        # 吞噬（对应用户「消除频繁交易消耗资金」诉求）。无法读取当前权重时放行
        # （向后兼容，不误杀）。
        cg_cfg = agi_cfg.get("cost_guard", {}) or {}
        self._cost_guard_enabled = bool(cg_cfg.get("enabled", False))
        self._cost_guard_min_delta = safe_float(cg_cfg.get("min_delta"), 0.02)
        self._cost_guard_min_delta = max(0.0, min(1.0, self._cost_guard_min_delta))


    def _init_strategy_trend_guard_configs(self, agi_cfg: dict) -> None:
        """策略级趋势型守卫与高级守卫配置（health_trend 至 equity_mode_guard）。"""
        # ── 策略健康度趋势外推（health_trend_guard）──
        # 从「反应式」升级到「预测式」：追踪各策略 health_score 跨周期时序，
        # 检测到连续 window 个周期健康度下降时（即使当前仍在 B/C 级），提前降杠杆，
        # 在策略真正掉到 F 之前收敛敞口（事前风控）。
        htg_cfg = agi_cfg.get("health_trend_guard", {}) or {}
        self._health_trend_enabled = bool(htg_cfg.get("enabled", False))
        self._health_trend_window = int(safe_float(htg_cfg.get("window"), 3))
        self._health_trend_window = max(2, min(20, self._health_trend_window))
        self._health_trend_leverage = safe_float(htg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略胜率趋势外推（win_rate_trend_guard）──
        # health_trend_guard 的兄弟守卫：追踪各策略 win_rate 跨周期时序，
        # 检测到连续 window 个周期胜率下降时（即使当前 PnL 仍为正、健康度仍 A/B），
        # 提前降杠杆——胜率下降是策略衰退的先行指标，在 PnL 转负之前收敛敞口。
        # 与 health_trend_guard 区分：后者看综合健康度（含 PnL/回撤/Sharpe），
        # 本方法单看胜率趋势——一个策略可能「赢少输多但单笔赢大于输」导致 PnL 正
        # 但胜率持续下滑，此时综合健康度尚未恶化，但策略实际已在劣化。
        wrtg_cfg = agi_cfg.get("win_rate_trend_guard", {}) or {}
        self._win_rate_trend_enabled = bool(wrtg_cfg.get("enabled", False))
        self._win_rate_trend_window = int(safe_float(wrtg_cfg.get("window"), 3))
        self._win_rate_trend_window = max(2, min(20, self._win_rate_trend_window))
        self._win_rate_trend_min_trades = int(safe_float(wrtg_cfg.get("min_trades"), 10))
        self._win_rate_trend_min_trades = max(1, min(1000, self._win_rate_trend_min_trades))
        self._win_rate_trend_leverage = safe_float(wrtg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略胜率绝对值守卫（win_rate_guard）──
        # 与 win_rate_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——策略胜率
        # 已低于 min_win_rate（默认0.35）但尚未连续下降（可能长期在低位徘徊）时趋势守卫不触发，
        # 但策略实际在「长期低胜率」状态（赢少输多，策略有效性存疑）。构成胜率维度「阈值+趋势」
        # 双层。仅在交易笔数达 min_trades 时评估（样本不足的胜率噪声大）。阈值型守卫（非趋势型），
        # 从当周期 contribution 读取 win_rate（已在 snapshot_to_dict 透出），无跨周期状态。
        wrg_cfg = agi_cfg.get("win_rate_guard", {}) or {}
        self._win_rate_guard_enabled = bool(wrg_cfg.get("enabled", False))
        self._win_rate_guard_min_trades = int(safe_float(wrg_cfg.get("min_trades"), 10))
        self._win_rate_guard_min_trades = max(1, self._win_rate_guard_min_trades)
        self._win_rate_guard_min_win_rate = safe_float(wrg_cfg.get("min_win_rate"), 0.35)
        self._win_rate_guard_min_win_rate = max(0.0, min(1.0, self._win_rate_guard_min_win_rate))
        self._win_rate_guard_leverage = safe_float(wrg_cfg.get("deterioration_leverage"), 1.0)
        self._win_rate_guard_leverage = max(0.0, self._win_rate_guard_leverage)

        # ── 策略夏普比率趋势外推（sharpe_trend_guard）──
        # health_trend_guard / win_rate_trend_guard 的第三个兄弟守卫：
        # 追踪各策略 sharpe_ratio 跨周期时序，连续下降 → 提前降杠杆。
        # 夏普度量「风险调整后收益」——夏普下降意味着策略在承担更多风险获取同等收益，
        # 这是 PnL 转负前的先行指标，且独立于胜率（胜率高但波动大 → 夏普低）。
        # 与 win_rate_trend 区分：胜率看「赢的频率」，夏普看「单位风险收益」——
        # 一个策略可能胜率高（0.7）但每笔赢小输大导致夏普低；或胜率低（0.3）但单笔赢大
        # 导致夏普高。两者各捕获一种衰退模式。
        stg_cfg = agi_cfg.get("sharpe_trend_guard", {}) or {}
        self._sharpe_trend_enabled = bool(stg_cfg.get("enabled", False))
        self._sharpe_trend_window = int(safe_float(stg_cfg.get("window"), 3))
        self._sharpe_trend_window = max(2, min(20, self._sharpe_trend_window))
        self._sharpe_trend_min_trades = int(safe_float(stg_cfg.get("min_trades"), 10))
        self._sharpe_trend_min_trades = max(1, min(1000, self._sharpe_trend_min_trades))
        self._sharpe_trend_leverage = safe_float(stg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级连续亏损收敛（consecutive_losses_guard）──
        # 填补「策略健康」与「冻结（≥5连续亏损）」之间的 AGI 响应空白：
        # 此前 consecutive_losses≥5 触发 FROZEN 是策略管理器级硬冻结，
        # AGI 应在 loss_threshold（默认3）时提前收敛——降杠杆+抑制进攻，
        # 在硬冻结前先收敛敞口。阈值型守卫（非趋势型），与三子趋势守卫互补。
        clg_cfg = agi_cfg.get("consecutive_losses_guard", {}) or {}
        self._consecutive_losses_enabled = bool(clg_cfg.get("enabled", False))
        self._consecutive_losses_threshold = int(safe_float(clg_cfg.get("loss_threshold"), 3))
        self._consecutive_losses_threshold = max(1, min(100, self._consecutive_losses_threshold))
        self._consecutive_losses_leverage = safe_float(clg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级止损频率收敛（stop_loss_frequency_guard）──
        # 止损率（stop_loss_count/total_trades）过高说明策略入场时机差——频繁触发止损往往
        # 是「追高开多/追低开空」的直接结果，直接对应「消除追涨杀跌、趋势确认后才开仓」诉求。
        # 与 consecutive_losses_guard（连续亏损笔数，看连败）区分：本守卫看「止损占比」——
        # 即使亏损不连续，只要止损交易占比过高，也说明开仓位置不佳。与 win_rate_trend_guard
        # （胜率下降，含所有亏损单）区分：本守卫单看「触及止损」的亏损（入场时机最差的一类）。
        # 阈值型守卫（非趋势型），从当周期 contribution 读取 stop_loss_count，不持久化。
        slfg_cfg = agi_cfg.get("stop_loss_frequency_guard", {}) or {}
        self._stop_loss_frequency_enabled = bool(slfg_cfg.get("enabled", False))
        self._stop_loss_frequency_ratio_threshold = safe_float(slfg_cfg.get("loss_ratio_threshold"), 0.5)
        self._stop_loss_frequency_ratio_threshold = max(0.0, min(1.0, self._stop_loss_frequency_ratio_threshold))
        self._stop_loss_frequency_min_trades = int(safe_float(slfg_cfg.get("min_trades"), 10))
        self._stop_loss_frequency_min_trades = max(1, min(10000, self._stop_loss_frequency_min_trades))
        self._stop_loss_frequency_leverage = safe_float(slfg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略盈亏比趋势外推（profit_factor_trend_guard）──
        # 事前风控趋势守卫的第四子：追踪各策略 profit_factor 跨周期时序，连续下降 → 提前降杠杆。
        # profit_factor（平均盈利/平均亏损）直接度量「赢的幅度 vs 输的幅度」，独立于胜率频率
        # 与夏普（风险调整收益）——一个策略可能胜率高（0.7）但每笔赢小输大导致 profit_factor<1
        # 亏损；或胜率低（0.3）但单笔赢大导致 profit_factor 很高。三者各捕获一种衰退模式：
        # win_rate 看频率、sharpe 看单位风险收益、profit_factor 看盈亏幅度比。
        pftg_cfg = agi_cfg.get("profit_factor_trend_guard", {}) or {}
        self._profit_factor_trend_enabled = bool(pftg_cfg.get("enabled", False))
        self._profit_factor_trend_window = int(safe_float(pftg_cfg.get("window"), 3))
        self._profit_factor_trend_window = max(2, min(20, self._profit_factor_trend_window))
        self._profit_factor_trend_min_trades = int(safe_float(pftg_cfg.get("min_trades"), 10))
        self._profit_factor_trend_min_trades = max(1, min(1000, self._profit_factor_trend_min_trades))
        self._profit_factor_trend_leverage = safe_float(pftg_cfg.get("deterioration_leverage"), 1.0)

        # ── 盈亏比绝对阈值守卫（profit_factor_guard）──
        # AGI 感知策略「盈亏比」（contribution_analyzer.profit_factor = 总盈利/总亏损），
        # 对「盈亏比 < 1」（总亏损 > 总盈利，已实现净亏损）的策略降杠杆收敛。
        # 与 profit_factor_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——一个策略
        # 盈亏比长期 <1 但未连续下降（平坦低位）时趋势守卫不触发，但策略实际在「总亏损超过总盈利」
        # （已实现交易净亏，频繁交易消耗资金的直接体现）。构成盈亏比维度「阈值 + 趋势」双层
        # （与 volatility/资本回报/手续费/夏普等指标的阈值+趋势双层对称）。阈值型守卫，无跨周期状态。
        pfag_cfg = agi_cfg.get("profit_factor_guard", {}) or {}
        self._profit_factor_guard_enabled = bool(pfag_cfg.get("enabled", False))
        self._profit_factor_guard_min_trades = int(safe_float(pfag_cfg.get("min_trades"), 10))
        self._profit_factor_guard_min_trades = max(1, self._profit_factor_guard_min_trades)
        self._profit_factor_guard_min_ratio = safe_float(pfag_cfg.get("min_profit_factor"), 1.0)
        self._profit_factor_guard_leverage = safe_float(pfag_cfg.get("deterioration_leverage"), 1.0)
        self._profit_factor_guard_leverage = max(0.0, self._profit_factor_guard_leverage)

        # ── 策略最大回撤趋势外推（max_drawdown_trend_guard）──
        # 事前风控趋势守卫的第五子：追踪各策略 max_drawdown 跨周期时序，连续上升（加深）→ 提前降杠杆。
        # max_drawdown 是纯风险维度的独立信号——一个策略可能 PnL 正、胜率高、夏普高、盈亏比高
        # 但回撤在持续加深（承担更大风险获取收益），这是前四子守卫（收益维度）无法捕获的。
        # 前四子看收益质量（health 综合/win_rate 频率/sharpe 单位风险收益/profit_factor 盈亏幅度），
        # 本守卫看回撤深度轨迹，构成「收益质量 + 风险深度」的双维度事前风控体系。
        mdtg_cfg = agi_cfg.get("max_drawdown_trend_guard", {}) or {}
        self._max_drawdown_trend_enabled = bool(mdtg_cfg.get("enabled", False))
        self._max_drawdown_trend_window = int(safe_float(mdtg_cfg.get("window"), 3))
        self._max_drawdown_trend_window = max(2, min(20, self._max_drawdown_trend_window))
        self._max_drawdown_trend_min_trades = int(safe_float(mdtg_cfg.get("min_trades"), 10))
        self._max_drawdown_trend_min_trades = max(1, min(1000, self._max_drawdown_trend_min_trades))
        self._max_drawdown_trend_leverage = safe_float(mdtg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略最大回撤绝对值守卫（max_drawdown_guard）──
        # 与 max_drawdown_trend_guard（连续加深，趋势型）区分：本守卫看「绝对阈值」——策略最大
        # 回撤已超过 max_drawdown_threshold（默认0.2，即20%）但尚未连续加深（可能长期在高位
        # 徘徊未恢复）时趋势守卫不触发，但策略实际在「深度回撤」状态（风险敞口过大、抗风险能力弱）。
        # 构成回撤深度维度「阈值+趋势」双层。仅在交易笔数达 min_trades 时评估（样本不足的回撤
        # 统计不稳定）。阈值型守卫（非趋势型），从当周期 contribution 读取 max_drawdown（已在
        # snapshot_to_dict 透出），无跨周期状态。
        mdg_cfg = agi_cfg.get("max_drawdown_guard", {}) or {}
        self._max_drawdown_guard_enabled = bool(mdg_cfg.get("enabled", False))
        self._max_drawdown_guard_min_trades = int(safe_float(mdg_cfg.get("min_trades"), 10))
        self._max_drawdown_guard_min_trades = max(1, self._max_drawdown_guard_min_trades)
        self._max_drawdown_guard_threshold = safe_float(mdg_cfg.get("max_drawdown_threshold"), 0.2)
        self._max_drawdown_guard_threshold = max(0.0, min(1.0, self._max_drawdown_guard_threshold))
        self._max_drawdown_guard_leverage = safe_float(mdg_cfg.get("deterioration_leverage"), 1.0)
        self._max_drawdown_guard_leverage = max(0.0, self._max_drawdown_guard_leverage)

        # ── 策略回撤持续时间趋势外推（drawdown_duration_trend_guard）──
        # 与 max_drawdown_trend_guard（回撤「深度」连续加深）区分：本守卫追踪各策略
        # max_drawdown_duration_hours（回撤「持续时长」）跨周期时序，检测连续 window 周期
        # 严格上升——回撤持续时间拉长（恢复能力下降），资金被套牢。回撤深度与回撤时长正交：
        # 一个策略可能回撤不深但长时间无法收复前高（阴跌、慢恢复），这是 max_drawdown 无法
        # 捕获的独立「资金时间价值」维度。仅在交易笔数 ≥ min_trades 时追踪，避免样本不足
        # 噪声误触发。
        ddg_cfg = agi_cfg.get("drawdown_duration_trend_guard", {}) or {}
        self._drawdown_duration_trend_enabled = bool(ddg_cfg.get("enabled", False))
        self._drawdown_duration_trend_window = int(safe_float(ddg_cfg.get("window"), 3))
        self._drawdown_duration_trend_window = max(2, min(20, self._drawdown_duration_trend_window))
        self._drawdown_duration_trend_min_trades = int(safe_float(ddg_cfg.get("min_trades"), 10))
        self._drawdown_duration_trend_min_trades = max(1, min(1000, self._drawdown_duration_trend_min_trades))
        self._drawdown_duration_trend_leverage = safe_float(ddg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略回撤持续时间绝对阈值守卫（drawdown_duration_guard）──
        # AGI 感知策略「最长回撤持续时长」（contribution_analyzer.max_drawdown_duration_hours =
        # 权益从峰值回落到恢复峰值的最长时间跨度），对「回撤持续过久」（恢复能力差、资金被套牢）
        # 的策略降杠杆收敛。与 drawdown_duration_trend_guard（连续拉长，趋势型）区分：本守卫看
        # 「绝对阈值」——一个策略历史最长回撤持续 ≥ max_drawdown_hours（默认168h=7天）但未连续
        # 拉长时趋势守卫不触发，但策略实际已证明「恢复能力差」（资金时间价值差），应提前收敛。
        # 构成回撤持续维度「阈值 + 趋势」双层（与回撤深度 max_drawdown_trend + tail_risk 双层对称）。
        # 阈值型守卫（非趋势型），从当周期 contribution 读取，不持久化、不纳入 _DECAY_ALERT_TYPES。
        ddug_cfg = agi_cfg.get("drawdown_duration_guard", {}) or {}
        self._drawdown_duration_guard_enabled = bool(ddug_cfg.get("enabled", False))
        self._drawdown_duration_guard_min_trades = int(safe_float(ddug_cfg.get("min_trades"), 10))
        self._drawdown_duration_guard_min_trades = max(1, self._drawdown_duration_guard_min_trades)
        self._drawdown_duration_guard_max_hours = safe_float(ddug_cfg.get("max_drawdown_hours"), 168.0)
        self._drawdown_duration_guard_leverage = safe_float(ddug_cfg.get("deterioration_leverage"), 1.0)
        self._drawdown_duration_guard_leverage = max(0.0, self._drawdown_duration_guard_leverage)

        # ── 资本回报率趋势外推（capital_return_trend_guard，第六子）──
        # 追踪各策略 pnl_per_capital_pct（资本回报率 = PnL / 配置资本）跨周期时序，连续下降
        # → 提前降杠杆。与前五子区分：前五子看策略自身收益/风险质量（health 综合/win_rate
        # 频率/sharpe 单位风险收益/profit_factor 盈亏幅度/max_drawdown 回撤深度），本守卫看
        # 「资本配置效率」——单位资本的产出。一个策略可能 health_grade=A（盈利、低回撤），但
        # 配置了过多资本导致单位资本产出持续递减（pnl_per_capital_pct 下降），这是资本配置
        # 效率恶化的独立先行指标，直接对应「稳定资金增长」诉求。仅在交易笔数 ≥ min_trades
        # 时追踪，避免样本不足噪声误触发。
        crtg_cfg = agi_cfg.get("capital_return_trend_guard", {}) or {}
        self._capital_return_trend_enabled = bool(crtg_cfg.get("enabled", False))
        self._capital_return_trend_window = int(safe_float(crtg_cfg.get("window"), 3))
        self._capital_return_trend_window = max(2, min(20, self._capital_return_trend_window))
        self._capital_return_trend_min_trades = int(safe_float(crtg_cfg.get("min_trades"), 10))
        self._capital_return_trend_min_trades = max(1, min(1000, self._capital_return_trend_min_trades))
        self._capital_return_trend_leverage = safe_float(crtg_cfg.get("deterioration_leverage"), 1.0)

        # ── 资本回报率阈值守卫（capital_return_guard，补足资本效率维度的「阈值层」）──
        # 与 capital_return_trend_guard（pnl_per_capital_pct 连续下降，趋势型）区分：本守卫看
        # 「绝对阈值」——单位资本产出低于阈值（如 -10%，即每配置 100 USDT 资本亏 10 USDT）即
        # 收敛，不必等待连续下降确认，构成资本效率维度「阈值 + 趋势」双层（与 volatility_budget
        # 补充 volatility_trend 对称）。仅在交易笔数达 min_trades 时评估。阈值型守卫，无跨周期状态。
        crg_cfg = agi_cfg.get("capital_return_guard", {}) or {}
        self._capital_return_guard_enabled = bool(crg_cfg.get("enabled", False))
        self._capital_return_threshold = safe_float(crg_cfg.get("capital_return_threshold"), -10.0)
        self._capital_return_min_trades = int(safe_float(crg_cfg.get("min_trades"), 10))
        self._capital_return_min_trades = max(1, min(1000, self._capital_return_min_trades))
        self._capital_return_leverage = safe_float(crg_cfg.get("deterioration_leverage"), 1.0)
        self._capital_return_leverage = max(0.0, self._capital_return_leverage)

        # ── 策略波动率趋势外推（volatility_trend_guard，第七子）──
        # 追踪各策略 volatility（单笔盈亏标准差）跨周期时序，连续上升（波动放大）→ 提前降杠杆。
        # 与前六子区分：前六子看收益质量（health 综合/win_rate 频率/sharpe 单位风险收益/
        # profit_factor 盈亏幅度）、风险深度（max_drawdown）、资本效率（capital_return），
        # 本守卫看「绝对不确定性」——波动率是纯风险维度的独立信号，与夏普正交：夏普持平但
        # 波动率上升 = 策略承担更多风险换取同等收益，这是夏普（比值）无法捕获的独立衰退模式。
        # 仅在交易笔数 ≥ min_trades 时追踪，避免样本不足噪声误触发。
        vtg_cfg = agi_cfg.get("volatility_trend_guard", {}) or {}
        self._volatility_trend_enabled = bool(vtg_cfg.get("enabled", False))
        self._volatility_trend_window = int(safe_float(vtg_cfg.get("window"), 3))
        self._volatility_trend_window = max(2, min(20, self._volatility_trend_window))
        self._volatility_trend_min_trades = int(safe_float(vtg_cfg.get("min_trades"), 10))
        self._volatility_trend_min_trades = max(1, min(1000, self._volatility_trend_min_trades))
        self._volatility_trend_leverage = safe_float(vtg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级 PnL 动量趋势外推（pnl_momentum_trend_guard）──
        # 与七子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/capital_return/volatility）
        # 区分：本守卫看「PnL 动量」——trend_pnl_7d_vs_30d（近7天 vs 近30天平均 PnL 比率，来自
        # contribution_analyzer 的趋势分解）。比率连续下降意味着策略近期盈利动量相对中期持续
        # 减弱（虽仍盈利但增长动能衰竭），是「从盈利走向停滞/转亏」的先行指标，独立于收益质量/
        # 风险深度/资本效率/波动率。仅在交易笔数达 min_trades 且比率>0（有数据）时追踪。
        pmtg_cfg = agi_cfg.get("pnl_momentum_trend_guard", {}) or {}
        self._pnl_momentum_trend_enabled = bool(pmtg_cfg.get("enabled", False))
        self._pnl_momentum_trend_window = int(safe_float(pmtg_cfg.get("window"), 3))
        self._pnl_momentum_trend_window = max(2, min(20, self._pnl_momentum_trend_window))
        self._pnl_momentum_trend_min_trades = int(safe_float(pmtg_cfg.get("min_trades"), 10))
        self._pnl_momentum_trend_min_trades = max(1, min(10000, self._pnl_momentum_trend_min_trades))
        self._pnl_momentum_trend_leverage = safe_float(pmtg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级 PnL 动量绝对阈值守卫（pnl_momentum_guard）──
        # AGI 感知策略「PnL 动量」（contribution_analyzer.trend_pnl_7d_vs_30d = 近7天 vs 近30天
        # 平均 PnL 比率），对「动量衰竭」（比率 < min_momentum_ratio，近期盈利动量相对中期明显减弱）
        # 的策略降杠杆收敛。与 pnl_momentum_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」
        # ——一个策略近期动量已衰减到中期 70% 以下但未连续下降（平坦低位）时趋势守卫不触发，但策略
        # 实际在「增长动能衰竭」（从盈利走向停滞/转亏的先行信号）。与 strategy_declining（需 grade D/F）
        # 区分：本守卫不看健康度——动量衰竭但健康度仍 A/B/C 的策略也应提前收敛。构成 PnL 动量维度
        # 「阈值 + 趋势」双层。阈值型守卫（非趋势型），无跨周期状态，不持久化、不纳入 _DECAY_ALERT_TYPES。
        pmg_cfg = agi_cfg.get("pnl_momentum_guard", {}) or {}
        self._pnl_momentum_guard_enabled = bool(pmg_cfg.get("enabled", False))
        self._pnl_momentum_guard_min_trades = int(safe_float(pmg_cfg.get("min_trades"), 10))
        self._pnl_momentum_guard_min_trades = max(1, self._pnl_momentum_guard_min_trades)
        self._pnl_momentum_guard_min_ratio = safe_float(pmg_cfg.get("min_momentum_ratio"), 0.7)
        self._pnl_momentum_guard_leverage = safe_float(pmg_cfg.get("deterioration_leverage"), 1.0)
        self._pnl_momentum_guard_leverage = max(0.0, self._pnl_momentum_guard_leverage)

        # ── 策略级单笔期望值趋势外推（pnl_per_trade_trend_guard）──
        # 与九子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/drawdown_duration/capital_return/
        # volatility/pnl_momentum）区分：本守卫看「单笔期望值」——pnl_per_trade（total_pnl/total_trades，
        # 每笔平均盈亏）连续下降，意味着策略「每笔交易的价值持续萎缩」（即使总盈亏仍增长，也是靠更多
        # 交易堆砌，规模换质量），是「交易质量恶化」的先行指标，独立于收益质量/风险深度/资本效率/波动率/
        # PnL 动量。仅在交易笔数达 min_trades 时追踪，避免小样本噪声误触发。
        pttrg_cfg = agi_cfg.get("pnl_per_trade_trend_guard", {}) or {}
        self._pnl_per_trade_trend_enabled = bool(pttrg_cfg.get("enabled", False))
        self._pnl_per_trade_trend_window = int(safe_float(pttrg_cfg.get("window"), 3))
        self._pnl_per_trade_trend_window = max(2, min(20, self._pnl_per_trade_trend_window))
        self._pnl_per_trade_trend_min_trades = int(safe_float(pttrg_cfg.get("min_trades"), 10))
        self._pnl_per_trade_trend_min_trades = max(1, min(10000, self._pnl_per_trade_trend_min_trades))
        self._pnl_per_trade_trend_leverage = safe_float(pttrg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级单笔期望值绝对值守卫（pnl_per_trade_guard）──
        # 与 pnl_per_trade_trend_guard（连续下降，趋势型）区分：本守卫看「绝对阈值」——策略
        # pnl_per_trade 已低于 min_pnl_per_trade（默认0.0，即每笔平均盈亏非正）但尚未连续下降
        # （可能长期在低位徘徊）时趋势守卫不触发，但策略实际在「每笔交易无正期望」状态（交易
        # 质量差，靠规模堆砌或亏损）。构成单笔期望值维度「阈值+趋势」双层。仅在交易笔数达
        # min_trades 时评估。阈值型守卫（非趋势型），从当周期 contribution 读取 pnl_per_trade
        # （已在 snapshot_to_dict 透出），无跨周期状态。
        pptg_cfg = agi_cfg.get("pnl_per_trade_guard", {}) or {}
        self._pnl_per_trade_guard_enabled = bool(pptg_cfg.get("enabled", False))
        self._pnl_per_trade_guard_min_trades = int(safe_float(pptg_cfg.get("min_trades"), 10))
        self._pnl_per_trade_guard_min_trades = max(1, self._pnl_per_trade_guard_min_trades)
        self._pnl_per_trade_guard_min_value = safe_float(pptg_cfg.get("min_pnl_per_trade"), 0.0)
        self._pnl_per_trade_guard_leverage = safe_float(pptg_cfg.get("deterioration_leverage"), 1.0)
        self._pnl_per_trade_guard_leverage = max(0.0, self._pnl_per_trade_guard_leverage)

        # ── 前瞻盈利推算与盈亏归因（pnl_projection）──
        # 在 run_cycle 中新增「归因→推算」步骤（diagnose 之后、decide 之前），构成
        # 「诊断→归因→推算→决策→执行→反思」六段式闭环。推算结果注入 _decide 和
        # _offensive_allocation_actions，影响资金分配与进攻性加仓 gate。
        # fail-closed：缺数据/异常时返回 available=false + correction_factor=1.0，不影响原闭环。
        pp_cfg = agi_cfg.get("pnl_projection", {}) or {}
        self._pnl_projection_enabled = bool(pp_cfg.get("enabled", False))
        self._projection_horizon = int(safe_float(pp_cfg.get("horizon_cycles"), 5))
        self._projection_horizon = max(1, min(50, self._projection_horizon))
        self._projection_accuracy_window = int(safe_float(pp_cfg.get("accuracy_window"), 20))
        self._projection_accuracy_window = max(1, self._projection_accuracy_window)
        self._projection_min_accuracy_samples = int(safe_float(pp_cfg.get("min_accuracy_samples"), 5))
        self._projection_min_accuracy_samples = max(1, self._projection_min_accuracy_samples)
        self._regime_correction_max_age_cycles = max(
            1, int(safe_float(pp_cfg.get("regime_correction_max_age_cycles"), 100))
        )
        self._projection_min_correction = safe_float(pp_cfg.get("min_correction"), 0.5)
        self._projection_max_correction = safe_float(pp_cfg.get("max_correction"), 2.0)
        self._projection_trend_weight = safe_float(pp_cfg.get("trend_weight"), 0.3)
        self._projection_max_trend_adj_ratio = safe_float(pp_cfg.get("max_trend_adj_ratio"), 0.5)
        self._projection_confidence_level = safe_float(pp_cfg.get("confidence_level"), 0.95)
        self._projection_adaptation_span = safe_float(pp_cfg.get("projection_adaptation_span"), 0.2)
        self._projection_min_mult = safe_float(pp_cfg.get("projection_min_mult"), 0.5)
        self._projection_max_mult = safe_float(pp_cfg.get("projection_max_mult"), 1.5)
        self._projection_fail_closed_loss = safe_float(pp_cfg.get("fail_closed_loss_threshold"), 0.05)
        self._offensive_projection_loss_threshold = safe_float(
            pp_cfg.get("offensive_projection_loss_threshold"), 0.0)
        self._projection_unit_pnl = safe_float(pp_cfg.get("projection_unit_pnl"), 1.0)
        self._projection_unit_pnl = max(0.0001, self._projection_unit_pnl)
        self._projection_min_attribution_trades = int(
            safe_float(pp_cfg.get("min_attribution_trades"), 20))
        self._projection_min_attribution_trades = max(1, self._projection_min_attribution_trades)
        self._projection_settlement_version = 2

        # ── 策略级边际盈亏趋势外推（delta_pnl_trend_guard）──
        # 与十子守卫（health/win_rate/sharpe/profit_factor/max_drawdown/drawdown_duration/capital_return/
        # volatility/pnl_momentum/pnl_per_trade）区分：本守卫看「边际盈亏」——delta_pnl（本周期 vs
        # 上一快照的盈亏增量）连续为负，意味着策略「最近持续失血」（即使历史累计 total_pnl 仍为正，
        # 近期也在亏），是「从盈利转亏损」的周期级先行指标，独立于累计盈亏/比率趋势/笔数连亏。
        # 仅在交易笔数达 min_trades 时追踪，避免小样本噪声误触发。
        dptg_cfg = agi_cfg.get("delta_pnl_trend_guard", {}) or {}
        self._delta_pnl_trend_enabled = bool(dptg_cfg.get("enabled", False))
        self._delta_pnl_trend_window = int(safe_float(dptg_cfg.get("window"), 3))
        self._delta_pnl_trend_window = max(2, min(20, self._delta_pnl_trend_window))
        self._delta_pnl_trend_min_trades = int(safe_float(dptg_cfg.get("min_trades"), 10))
        self._delta_pnl_trend_min_trades = max(1, min(10000, self._delta_pnl_trend_min_trades))
        self._delta_pnl_trend_leverage = safe_float(dptg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级单周期亏损急跌守卫（delta_pnl_guard）──
        # AGI 感知策略「边际盈亏」（contribution_analyzer.delta_pnl = 本周期 vs 上一快照盈亏增量），
        # 对「单周期大额急跌」（delta_pnl < 0 且 |delta_pnl|/equity ≥ loss_threshold，即单周期亏损
        # 占账户权益超阈值）的策略降杠杆收敛。与 delta_pnl_trend_guard（连续 N 周期为负，趋势型）
        # 区分：本守卫看「绝对阈值」——策略单周期突然大幅亏损（急跌尖峰）但未连续为负时趋势守卫
        # 不触发，但策略实际在「单周期急跌」（可能遭遇突发不利行情），是「从盈利转亏损」的即时
        # 硬信号。与 unrealized_loss_guard（浮亏占比，当前状态）区分：本守卫看「单周期盈亏增量」
        # （急跌幅度）；与 realized_loss_guard（已实现亏损，永久）区分：本守卫看单周期增量（含浮亏
        # 变动）。构成边际盈亏维度「阈值 + 趋势」双层。阈值型守卫（非趋势型），无跨周期状态。
        dpg_cfg = agi_cfg.get("delta_pnl_guard", {}) or {}
        self._delta_pnl_guard_enabled = bool(dpg_cfg.get("enabled", False))
        self._delta_pnl_guard_min_trades = int(safe_float(dpg_cfg.get("min_trades"), 10))
        self._delta_pnl_guard_min_trades = max(1, self._delta_pnl_guard_min_trades)
        self._delta_pnl_guard_loss_threshold = safe_float(dpg_cfg.get("loss_threshold"), 0.02)
        self._delta_pnl_guard_loss_threshold = max(0.0, min(1.0, self._delta_pnl_guard_loss_threshold))
        self._delta_pnl_guard_leverage = safe_float(dpg_cfg.get("deterioration_leverage"), 1.0)
        self._delta_pnl_guard_leverage = max(0.0, self._delta_pnl_guard_leverage)

        # ── 浮盈占比过高检测（unrealized_profit_ratio_guard）──
        # 收益侧闭环的「盈利质量」维度：当策略 total_pnl>0 但 unrealized_pnl 占比过高时，
        # 说明账面盈利主要靠未兑现浮盈支撑，一旦回撤浮盈快速蒸发。与 give_back（浮盈已
        # 从峰值回吐，事后/时序）区分：本守卫看「浮盈占比过高」（事前/结构），在回吐发生
        # 之前预警盈利脆弱性。与 profit_take（账户级浮盈落袋）区分：本守卫是策略级（单
        # 策略浮盈占比）。阈值型守卫，无跨周期状态，不持久化。
        uprg_cfg = agi_cfg.get("unrealized_profit_ratio_guard", {}) or {}
        self._unrealized_profit_ratio_enabled = bool(uprg_cfg.get("enabled", False))
        self._unrealized_profit_ratio_threshold = safe_float(uprg_cfg.get("ratio_threshold"), 0.8)
        self._unrealized_profit_ratio_threshold = max(0.5, min(1.0, self._unrealized_profit_ratio_threshold))
        self._unrealized_profit_ratio_reduce_target = safe_float(uprg_cfg.get("reduce_target"), 0.1)
        self._unrealized_profit_ratio_reduce_target = max(0.0, min(1.0, self._unrealized_profit_ratio_reduce_target))

        # ── 浮盈占比趋势外推（unrealized_profit_ratio_trend_guard）──
        # 与 unrealized_profit_ratio_guard（阈值型：浮盈占比超 ratio_threshold 才收敛，事后）区分：
        # 本守卫追踪各策略「浮盈占比」（unrealized_pnl/total_pnl）跨周期时序，检测连续 window
        # 周期严格上升——盈利质量持续劣化的轨迹（事前），尚未触及 ratio_threshold 即提前锁定
        # 浮盈。与 unrealized_loss_trend_guard（浮亏连续加深，亏损侧趋势）形成对称：浮亏侧看
        # 「亏损加深」，本守卫看「盈利变虚」（账面盈利越来越依赖未兑现浮盈），共同对应「稳定
        # 资金增长」诉求。
        uprtg_cfg = agi_cfg.get("unrealized_profit_ratio_trend_guard", {}) or {}
        self._unrealized_profit_ratio_trend_enabled = bool(uprtg_cfg.get("enabled", False))
        self._unrealized_profit_ratio_trend_window = int(safe_float(uprtg_cfg.get("window"), 3))
        self._unrealized_profit_ratio_trend_window = max(2, min(20, self._unrealized_profit_ratio_trend_window))
        self._unrealized_profit_ratio_trend_reduce_target = safe_float(uprtg_cfg.get("reduce_target"), 0.1)
        self._unrealized_profit_ratio_trend_reduce_target = max(0.0, min(1.0, self._unrealized_profit_ratio_trend_reduce_target))

        # ── 多守卫共振收敛（resonance_guard）──
        # 事前风控六子守卫各自独立检测单维度衰退，本守卫补足「多维度同时衰退」的升级响应：
        # 当同一策略在同一周期触发 ≥ resonance_threshold（默认2）个趋势守卫（health/win_rate/
        # sharpe/profit_factor/max_drawdown/capital_return 任意组合）时，判定为「多维度共振衰退」，
        # 比单维度衰退严重得多，升级为更大力度的降杠杆（resonance_leverage 默认0.5，比单守卫
        # 1.0 更保守）。无跨周期状态（直接从当周期告警统计），故不持久化。
        res_cfg = agi_cfg.get("resonance_guard", {}) or {}
        self._resonance_enabled = bool(res_cfg.get("enabled", False))
        self._resonance_threshold = int(safe_float(res_cfg.get("resonance_threshold"), 2))
        self._resonance_threshold = max(2, min(11, self._resonance_threshold))
        self._resonance_leverage = safe_float(res_cfg.get("resonance_leverage"), 0.5)

        # ── 恢复纯度门控（recovery_purity_guard）──
        # strategy_recovered（trend=improving 且 grade A/B）与趋势型衰退告警可能对同一策略
        # 同时触发（如 health_grade=A 但 health_score 连续下降），产生「已恢复」与「衰退中」
        # 矛盾信号，导致 _strategy_resume_actions 恢复开仓与 _health_trend_actions 降杠杆并存。
        # 本门控强化 strategy_recovered 判定：仅当本周期无任何趋势型衰退告警时才判定「已恢复」，
        # 消除矛盾信号与 pause/resume 震荡。
        rpg_cfg = agi_cfg.get("recovery_purity_guard", {}) or {}
        self._recovery_purity_enabled = bool(rpg_cfg.get("enabled", False))

        # ── 组合级盈利集中度收敛（profit_concentration_guard）──
        # 组合级新维度：盈利来源的集中度（单一盈利支柱风险）。与 correlation（策略间收益
        # 相关性）和 diversification（资金配置权重 HHI）区分——即使资金分散（HHI 低）、
        # 策略不相关，若组合盈利过度依赖单一策略，一旦该支柱衰退，组合将无支撑快速转亏。
        # 计算「最大盈利策略 total_pnl / 组合 total_pnl」，超过 threshold 时告警，
        # 并抑制对该支柱策略的进攻性加仓（避免把资金进一步压到单一支柱上）。
        pcg_cfg = agi_cfg.get("profit_concentration_guard", {}) or {}
        self._profit_concentration_enabled = bool(pcg_cfg.get("enabled", False))
        self._profit_concentration_threshold = safe_float(pcg_cfg.get("concentration_threshold"), 0.8)
        self._profit_concentration_threshold = max(0.5, min(2.0, self._profit_concentration_threshold))

        # ── 组合级尾部风险收敛（tail_risk_guard，CVaR 代理）──
        # 组合级风险四子维度之四：尾部风险（最坏情况下的极端亏损）。组合级 CVaR 的务实代理——
        # 以「组合中最深策略回撤 max(max_drawdown_i)」作为尾部亏损的保守下界（组合整体回撤
        # 至少等于最坏单策略回撤）。与 max_drawdown_trend_guard（单策略回撤趋势）区分：
        # 后者看单策略回撤的「趋势加深」，本守卫看组合级回撤的「绝对水平」——即使各策略
        # 回撤未在加深，只要组合中存在一个高回撤策略，尾部风险就高。
        trg_cfg = agi_cfg.get("tail_risk_guard", {}) or {}
        self._tail_risk_enabled = bool(trg_cfg.get("enabled", False))
        self._tail_risk_threshold = safe_float(trg_cfg.get("tail_risk_threshold"), 0.15)
        self._tail_risk_threshold = max(0.05, min(1.0, self._tail_risk_threshold))
        self._tail_risk_reduce_target = safe_float(trg_cfg.get("reduce_target"), 0.1)
        self._tail_risk_reduce_target = max(0.0, min(1.0, self._tail_risk_reduce_target))

        # ── 组合级协同度收敛（synergy_guard）──
        # 组合级第五个结构维度：协同质量（synergy_score，来自 ContributionAnalyzer）。与四子
        # 结构维度（correlation/weight_concentration/profit_concentration/tail_risk）区分——四子
        # 看风险（联动/集中/盈利集中/尾部），本守卫看「策略组合的协同质量」：低相关+正 PnL =
        # 高协同（互补），高相关+负 PnL = 低协同（相互拖累）。synergy_score 低于阈值说明策略
        # 组合在「相关地一起亏」（协同劣化），即使相关性未单独触发、各策略健康度尚可，也应收敛。
        sg_cfg = agi_cfg.get("synergy_guard", {}) or {}
        self._synergy_enabled = bool(sg_cfg.get("enabled", False))
        self._synergy_threshold = safe_float(sg_cfg.get("synergy_threshold"), 0.3)
        self._synergy_threshold = max(0.0, min(1.0, self._synergy_threshold))
        self._synergy_min_strategies = int(safe_float(sg_cfg.get("min_strategies"), 2))
        self._synergy_min_strategies = max(2, min(50, self._synergy_min_strategies))
        self._synergy_reduce_target = safe_float(sg_cfg.get("reduce_target"), 0.15)
        self._synergy_reduce_target = max(0.0, min(1.0, self._synergy_reduce_target))

        # ── 组合级协同度趋势外推（synergy_trend_guard）──
        # 与 synergy_guard（阈值型：synergy_score 跌破阈值才收敛，事后）区分：本守卫追踪
        # synergy_score 跨周期时序，检测连续 window 周期严格下降——协同质量持续劣化的轨迹
        # （事前），即使尚未跌破 synergy_threshold 也应收敛。与 portfolio_correlation_trend
        # （相关性上升，看联动）区分：本守卫看协同质量下降（相关性 + 盈亏同向性综合恶化），
        # 是更综合的联动劣化信号。至此组合级协同质量维度也形成「阈值 + 趋势」双层。
        stg_cfg = agi_cfg.get("synergy_trend_guard", {}) or {}
        self._synergy_trend_enabled = bool(stg_cfg.get("enabled", False))
        self._synergy_trend_window = int(safe_float(stg_cfg.get("window"), 3))
        self._synergy_trend_window = max(2, min(20, self._synergy_trend_window))
        self._synergy_trend_min_strategies = int(safe_float(stg_cfg.get("min_strategies"), 2))
        self._synergy_trend_min_strategies = max(2, min(50, self._synergy_trend_min_strategies))
        self._synergy_trend_reduce_target = safe_float(stg_cfg.get("reduce_target"), 0.15)
        self._synergy_trend_reduce_target = max(0.0, min(1.0, self._synergy_trend_reduce_target))

        # ── 组合级风险共振收敛（portfolio_risk_resonance_guard）──
        # 组合级风险四子维度（correlation / weight_concentration / profit_concentration /
        # tail_risk）各自独立响应，但缺「多维度同时恶化」的聚合升级。本守卫检测当周期
        # 触发的独立组合级风险维度数 ≥ resonance_threshold 时生成组合级共振告警，触发
        # 比单维度更保守的全局收敛。与策略级 resonance_guard（六子守卫共振）对称：
        # 策略级看单策略多维衰退，组合级看多维度组合风险同时恶化。
        prrg_cfg = agi_cfg.get("portfolio_risk_resonance_guard", {}) or {}
        self._portfolio_resonance_enabled = bool(prrg_cfg.get("enabled", False))
        self._portfolio_resonance_threshold = int(safe_float(prrg_cfg.get("resonance_threshold"), 2))
        self._portfolio_resonance_threshold = max(2, min(4, self._portfolio_resonance_threshold))
        self._portfolio_resonance_reduce_target = safe_float(prrg_cfg.get("reduce_target"), 0.1)
        self._portfolio_resonance_reduce_target = max(0.0, min(1.0, self._portfolio_resonance_reduce_target))

        # ── 组合级健康度收敛（portfolio_health_guard，阈值型）──
        # 组合级健康度双层之「阈值层」：策略级健康度有「阈值型（grade F/D → strategy_health_
        # critical/strategy_declining）+ 趋势型（health_score 下降 → health_deteriorating）」双层，
        # 组合级健康度此前只有趋势型（portfolio_health_trend_guard 追踪 overall_health_score
        # 连续下降），缺阈值型——组合整体健康度即使未在连续下降，只要已跌破健康线（绝对值差）
        # 就应收敛。本守卫检测 overall_health_score < health_threshold（默认45，对应 C 线以下
        # D/F 级）时生成 portfolio_health_low 告警并收敛组合敞口。仅在成交数 ≥ min_sample
        # （默认10，与 portfolio_health_trend_guard 口径一致）时评估，避免样本不足误触发。
        phg_cfg = agi_cfg.get("portfolio_health_guard", {}) or {}
        self._portfolio_health_enabled = bool(phg_cfg.get("enabled", False))
        self._portfolio_health_threshold = safe_float(phg_cfg.get("health_threshold"), 45.0)
        self._portfolio_health_threshold = max(0.0, min(100.0, self._portfolio_health_threshold))
        self._portfolio_health_min_sample = int(safe_float(phg_cfg.get("min_sample"), 10))
        self._portfolio_health_min_sample = max(1, min(1000, self._portfolio_health_min_sample))
        self._portfolio_health_reduce_target = safe_float(phg_cfg.get("reduce_target"), 0.15)
        self._portfolio_health_reduce_target = max(0.0, min(1.0, self._portfolio_health_reduce_target))

        # ── 组合级健康度趋势外推（portfolio_health_trend_guard）──
        # 策略级 health_trend_guard 追踪单策略 health_score 时序，本守卫追踪组合
        # overall_health_score 时序——捕获「所有策略都在轻微衰退，单策略均未触发」的
        # 温水煮青蛙式组合级衰退（组合整体健康度连续下降）。与策略级 health_trend 对称。
        phtg_cfg = agi_cfg.get("portfolio_health_trend_guard", {}) or {}
        self._portfolio_health_trend_enabled = bool(phtg_cfg.get("enabled", False))
        self._portfolio_health_trend_window = int(safe_float(phtg_cfg.get("window"), 3))
        self._portfolio_health_trend_window = max(2, min(20, self._portfolio_health_trend_window))
        self._portfolio_health_trend_min_sample = int(safe_float(phtg_cfg.get("min_sample"), 10))
        self._portfolio_health_trend_min_sample = max(1, min(1000, self._portfolio_health_trend_min_sample))
        self._portfolio_health_trend_reduce_target = safe_float(phtg_cfg.get("reduce_target"), 0.15)
        self._portfolio_health_trend_reduce_target = max(0.0, min(1.0, self._portfolio_health_trend_reduce_target))

        # ── 组合级集中度趋势外推（portfolio_concentration_trend_guard）──
        # 追踪组合 concentration（资金配置权重 HHI）跨周期时序，连续上升 → 组合分散度侵蚀预警。
        # 与 diversification（阈值型：HHI 超阈值才收敛，事后）区分：本守卫看「集中度持续上升」
        # 的轨迹（事前）——即使尚未触及 concentration_high_threshold，分散度正在被侵蚀也应
        # 提前收敛。与 portfolio_health_trend（组合健康度下降）区分：本守卫看资金配置集中度
        # （结构维度），健康度看综合收益/风险质量。二者正交。
        pctg_cfg = agi_cfg.get("portfolio_concentration_trend_guard", {}) or {}
        self._portfolio_concentration_trend_enabled = bool(pctg_cfg.get("enabled", False))
        self._portfolio_concentration_trend_window = int(safe_float(pctg_cfg.get("window"), 3))
        self._portfolio_concentration_trend_window = max(2, min(20, self._portfolio_concentration_trend_window))
        self._portfolio_concentration_trend_reduce_target = safe_float(pctg_cfg.get("reduce_target"), 0.2)
        self._portfolio_concentration_trend_reduce_target = max(0.0, min(1.0, self._portfolio_concentration_trend_reduce_target))

        # ── 组合级相关性趋势外推（portfolio_correlation_trend_guard）──
        # 追踪组合 max_pair_correlation（策略间最大成对相关性）跨周期时序，连续上升 →
        # 联动风险加剧预警。与 correlation（阈值型：max_pair 超阈值才收敛，事后）区分：
        # 本守卫看「相关性持续上升」轨迹（事前）——即使尚未触及 high_corr_threshold，策略
        # 收益趋同正在加剧也应提前收敛。与 portfolio_concentration_trend（资金配置集中度
        # 上升）区分：本守卫看策略间收益联动（相关性），集中度看资金配置权重（结构），二者正交。
        pctg2_cfg = agi_cfg.get("portfolio_correlation_trend_guard", {}) or {}
        self._portfolio_correlation_trend_enabled = bool(pctg2_cfg.get("enabled", False))
        self._portfolio_correlation_trend_window = int(safe_float(pctg2_cfg.get("window"), 3))
        self._portfolio_correlation_trend_window = max(2, min(20, self._portfolio_correlation_trend_window))
        self._portfolio_correlation_trend_reduce_target = safe_float(pctg2_cfg.get("reduce_target"), 0.2)
        self._portfolio_correlation_trend_reduce_target = max(0.0, min(1.0, self._portfolio_correlation_trend_reduce_target))

        # ── 组合级尾部风险趋势外推（portfolio_tail_risk_trend_guard）──
        # 追踪组合 tail_risk（max(max_drawdown_i)，最深单策略回撤）跨周期时序，连续上升 →
        # 尾部风险加深预警。与 tail_risk_guard（阈值型：max_dd 超阈值才收敛，事后）区分：
        # 本守卫看「尾部风险持续加深」轨迹（事前）——组合最深策略回撤在创新低，即使尚未触及
        # tail_risk_threshold 也应提前收敛。与 max_drawdown_trend_guard（单策略回撤趋势）区分：
        # 本守卫看组合级最深回撤（尾部），后者看每个策略自身回撤，二者响应粒度不同。
        ptrtg_cfg = agi_cfg.get("portfolio_tail_risk_trend_guard", {}) or {}
        self._portfolio_tail_risk_trend_enabled = bool(ptrtg_cfg.get("enabled", False))
        self._portfolio_tail_risk_trend_window = int(safe_float(ptrtg_cfg.get("window"), 3))
        self._portfolio_tail_risk_trend_window = max(2, min(20, self._portfolio_tail_risk_trend_window))
        self._portfolio_tail_risk_trend_reduce_target = safe_float(ptrtg_cfg.get("reduce_target"), 0.2)
        self._portfolio_tail_risk_trend_reduce_target = max(0.0, min(1.0, self._portfolio_tail_risk_trend_reduce_target))

        # ── 组合级盈利集中度趋势外推（profit_concentration_trend_guard）──
        # 追踪组合 profit_concentration（max(total_pnl_i) / total_pnl）跨周期时序，连续上升 →
        # 单一盈利支柱风险加剧预警。与 profit_concentration_guard（阈值型：concentration 超阈值
        # 才门控，事后）区分：本守卫看「盈利来源集中度持续上升」轨迹（事前）——即使尚未触及
        # concentration_threshold，盈利支柱正在单一化也应提前收敛。与 portfolio_concentration_
        # trend_guard（资金配置权重 HHI 上升，看配置结构）区分：本守卫看盈利来源集中（收益结构），
        # 二者正交。至此组合级四子维度（correlation/weight_concentration/profit_concentration/
        # tail_risk）均已形成「阈值型 + 趋势型」双层结构。
        pctg3_cfg = agi_cfg.get("profit_concentration_trend_guard", {}) or {}
        self._profit_concentration_trend_enabled = bool(pctg3_cfg.get("enabled", False))
        self._profit_concentration_trend_window = int(safe_float(pctg3_cfg.get("window"), 3))
        self._profit_concentration_trend_window = max(2, min(20, self._profit_concentration_trend_window))
        self._profit_concentration_trend_reduce_target = safe_float(pctg3_cfg.get("reduce_target"), 0.2)
        self._profit_concentration_trend_reduce_target = max(0.0, min(1.0, self._profit_concentration_trend_reduce_target))

        # ── 资金利用率趋势外推（utilization_trend_guard）──
        # 与 utilization_guard（阈值型，事后）区分：utilization_guard 在资金利用率
        # used_margin/equity 超过 high_utilization_threshold（默认0.8）时才收敛，本守卫
        # 追踪利用率跨周期时序，检测连续 window 周期严格上升——杠杆/敞口持续放大的
        # 轨迹，即使尚未触及强平危险线。与 drawdown_acceleration（回撤深度加深，亏损侧）
        # 区分：本守卫看利用率上升（杠杆侧），二者正交。
        utg_cfg = agi_cfg.get("utilization_trend_guard", {}) or {}
        self._utilization_trend_enabled = bool(utg_cfg.get("enabled", False))
        self._utilization_trend_window = int(safe_float(utg_cfg.get("window"), 3))
        self._utilization_trend_window = max(2, min(20, self._utilization_trend_window))
        self._utilization_trend_reduce_target = safe_float(utg_cfg.get("reduce_target"), 0.15)
        self._utilization_trend_reduce_target = max(0.0, min(1.0, self._utilization_trend_reduce_target))

        # ── 市场状态突变进攻冷却（regime_shift_guard）──
        # 市场状态突变说明趋势尚未确认，AGI 应在突变后冷却 cooldown_cycles 个周期
        # 暂停进攻性加仓，等新状态稳定、趋势重新确认后再行动（对应用户「趋势确认
        # 后才开仓」诉求）。仅高置信度突变触发；低置信度疑似变化不触发冷却。
        rsg_cfg = agi_cfg.get("regime_shift_guard", {}) or {}
        self._regime_shift_guard_enabled = bool(rsg_cfg.get("enabled", False))
        self._regime_shift_cooldown_cycles = int(safe_float(rsg_cfg.get("cooldown_cycles"), 3))
        self._regime_shift_cooldown_cycles = max(1, min(100, self._regime_shift_cooldown_cycles))

        # ── 策略级利润回吐保护（give_back_guard）──
        # 收益侧闭环：追踪各策略累计盈亏峰值，浮盈从峰值回吐超过 give_back_threshold
        # 时主动减仓锁利，避免「赚过又吐回去」（对应用户「稳定资金增长」诉求）。
        # 与 profit_take（账户级浮盈落袋）、ProfitLockEngine（持仓级锁微利）分层互补。
        # 分级响应：基础（20%→减仓10%）→ 严重（50%→减仓2%）→ 危急（80%→冻结停开仓），
        # 防止单一减仓力度不足以阻止「盈利全回吐」（如 sync 26.76→-0.40）。
        gbg_cfg = agi_cfg.get("give_back_guard", {}) or {}
        self._give_back_enabled = bool(gbg_cfg.get("enabled", False))
        self._give_back_threshold = safe_float(gbg_cfg.get("give_back_threshold"), 0.2)
        self._give_back_threshold = max(0.0, min(1.0, self._give_back_threshold))
        self._give_back_reduce_target = safe_float(gbg_cfg.get("reduce_target"), 0.1)
        self._give_back_reduce_target = max(0.0, min(1.0, self._give_back_reduce_target))
        # 严重回吐分级（默认关，向后兼容）
        self._give_back_severe_enabled = bool(gbg_cfg.get("severe_enabled", False))
        self._give_back_severe_threshold = safe_float(gbg_cfg.get("severe_threshold"), 0.5)
        self._give_back_severe_threshold = max(
            self._give_back_threshold, min(1.0, self._give_back_severe_threshold))
        self._give_back_severe_reduce_target = safe_float(
            gbg_cfg.get("severe_reduce_target"), 0.02)
        self._give_back_severe_reduce_target = max(
            0.0, min(1.0, self._give_back_severe_reduce_target))
        # 危急回吐分级（默认关，向后兼容）：回吐超阈值 → 暂停策略开新仓
        self._give_back_critical_enabled = bool(gbg_cfg.get("critical_enabled", False))
        self._give_back_critical_threshold = safe_float(gbg_cfg.get("critical_threshold"), 0.8)
        self._give_back_critical_threshold = max(
            self._give_back_severe_threshold, min(1.0, self._give_back_critical_threshold))
        # 峰值生命周期管理（防陈旧峰值反复触发 → 策略恢复后立即再次暂停的死锁）
        # reset_on_resume: 策略被 resume 后重置 peak=0（新周期从零计起）
        # reset_on_critical: 危急回吐清仓后重置 peak=0（仓位已清，旧峰值无意义）
        # peak_decay_cycles: peak 每 N 周期衰减一次（alpha=0.9），使近期表现权重更高
        self._give_back_peak_reset_on_resume = bool(
            gbg_cfg.get("peak_reset_on_resume", True))
        self._give_back_peak_reset_on_critical = bool(
            gbg_cfg.get("peak_reset_on_critical", True))
        self._give_back_peak_decay_cycles = int(
            gbg_cfg.get("peak_decay_cycles", 0))  # 默认 0=禁用衰减
        self._give_back_peak_decay_cycles = max(0, min(1000, self._give_back_peak_decay_cycles))
        self._give_back_peak_decay_alpha = 0.9  # 衰减因子：每轮 peak *= 0.9
        self._give_back_peak_last_decay_cycle: Dict[str, int] = {}

        # ── 交易成本感知与响应（cost_awareness）──
        # 手续费侵蚀度量：当账户累计手续费占毛利（手续费前利润）比例超过阈值时，
        # 说明交易过频、换手过度，主动抑制进攻性加仓（降低交易频率），
        # 与 cost_guard（事前防微小调仓）形成「事前+事后」双重成本控制。
        ca_cfg = agi_cfg.get("cost_awareness", {}) or {}
        self._cost_awareness_enabled = bool(ca_cfg.get("enabled", False))
        self._cost_awareness_threshold = safe_float(ca_cfg.get("fee_ratio_threshold"), 0.3)
        self._cost_awareness_threshold = max(0.0, min(1.0, self._cost_awareness_threshold))
        self._cost_awareness_reduce_target = safe_float(ca_cfg.get("reduce_target"), 0.1)
        self._cost_awareness_reduce_target = max(0.0, min(1.0, self._cost_awareness_reduce_target))

        # ── 追涨抑制（momentum_guard）──
        # 感知 EquityMonitor 的连续上涨周期数（consecutive_up），连续上涨过多说明市场
        # 过热，AGI 应暂停进攻性加仓（不追高），直接对应「消除追涨杀跌」诉求。
        mg_cfg = agi_cfg.get("momentum_guard", {}) or {}
        self._momentum_guard_enabled = bool(mg_cfg.get("enabled", False))
        self._momentum_max_consecutive_up = int(safe_float(mg_cfg.get("max_consecutive_up"), 3))
        self._momentum_max_consecutive_up = max(1, min(100, self._momentum_max_consecutive_up))

        # ── 资金利用率过高收敛（utilization_guard）──
        # 资金利用率（已用保证金/权益）过高说明敞口接近满仓/过度杠杆，有强平风险，
        # 主动抑制进攻性加仓（收敛敞口）。与 low_capital_utilization→idle_cash_deploy
        # （过低→归集）形成对称：过低归集，过高收敛。
        ug_cfg = agi_cfg.get("utilization_guard", {}) or {}
        self._utilization_guard_enabled = bool(ug_cfg.get("enabled", False))
        self._utilization_high_threshold = safe_float(ug_cfg.get("high_utilization_threshold"), 0.8)
        self._utilization_high_threshold = max(0.0, min(1.0, self._utilization_high_threshold))
        self._utilization_reduce_target = safe_float(ug_cfg.get("reduce_target"), 0.15)
        self._utilization_reduce_target = max(0.0, min(1.0, self._utilization_reduce_target))

        # ── 策略级浮亏止损（unrealized_loss_guard）──
        # 收益侧闭环（profit_take 账户浮盈 / give_back 策略回吐 / ProfitLock 持仓锁微利）
        # 已覆盖「保住利润」，本 guard 补足亏损侧闭环：单策略当前浮亏（unrealized_pnl<0）
        # 占账户权益比例超阈值 → 主动止损减仓，限制单策略亏损，对应用户「稳定资金增长」。
        ulg_cfg = agi_cfg.get("unrealized_loss_guard", {}) or {}
        self._unrealized_loss_enabled = bool(ulg_cfg.get("enabled", False))
        self._unrealized_loss_threshold = safe_float(ulg_cfg.get("loss_threshold"), 0.03)
        self._unrealized_loss_threshold = max(0.0, min(1.0, self._unrealized_loss_threshold))
        self._unrealized_loss_reduce_target = safe_float(ulg_cfg.get("reduce_target"), 0.0)
        self._unrealized_loss_reduce_target = max(0.0, min(1.0, self._unrealized_loss_reduce_target))

        # ── 策略级浮亏加深趋势外推（unrealized_loss_trend_guard）──
        # unrealized_loss_guard（阈值型，事后：浮亏占权益超阈值才清仓）的「事前」补充：
        # 追踪各策略 unrealized_pnl 跨周期时序，连续下降（浮亏加深）时提前收敛敞口，
        # 在浮亏触及 loss_threshold 之前止损，避免单策略亏损扩散。与 give_back（浮盈从
        # 峰值回吐，收益侧趋势）形成对称：give_back 看收益侧回吐，本守卫看亏损侧加深。
        ultg_cfg = agi_cfg.get("unrealized_loss_trend_guard", {}) or {}
        self._unrealized_loss_trend_enabled = bool(ultg_cfg.get("enabled", False))
        self._unrealized_loss_trend_window = int(safe_float(ultg_cfg.get("window"), 3))
        self._unrealized_loss_trend_window = max(2, min(20, self._unrealized_loss_trend_window))
        self._unrealized_loss_trend_reduce_target = safe_float(ultg_cfg.get("reduce_target"), 0.1)
        self._unrealized_loss_trend_reduce_target = max(0.0, min(1.0, self._unrealized_loss_trend_reduce_target))

        # ── 策略级已实现亏损守卫（realized_loss_guard）──
        # 与 unrealized_loss_guard（看「浮亏」unrealized_pnl<0，可能回本，事后止损）区分：本守卫看
        # 「已实现亏损」realized_pnl<0——已平仓交易累计为负（永久损失、不可逆）。一个策略即使当前
        # 浮盈（unrealized>0），若已实现亏损（realized<0）持续累积，说明它「平仓的都是亏的」，
        # 是「频繁交易消耗资金」的直接体现（频繁开平仓、每笔小亏、手续费叠加）。阈值型守卫，无跨周期状态。
        rlg_cfg = agi_cfg.get("realized_loss_guard", {}) or {}
        self._realized_loss_enabled = bool(rlg_cfg.get("enabled", False))
        self._realized_loss_threshold = safe_float(rlg_cfg.get("loss_threshold"), 0.03)
        self._realized_loss_threshold = max(0.0, min(1.0, self._realized_loss_threshold))
        self._realized_loss_reduce_target = safe_float(rlg_cfg.get("reduce_target"), 0.1)
        self._realized_loss_reduce_target = max(0.0, min(1.0, self._realized_loss_reduce_target))

        # ── 策略级手续费率守卫（strategy_fee_ratio_guard）──
        # 与 cost_awareness（账户级手续费占毛利比例过高，抑制进攻）区分：本守卫看「单策略」
        # 手续费侵蚀——单策略手续费占毛利（total_fees/(total_pnl+total_fees)）比例过高说明该
        # 策略交易过频、换手过度，直接对应「消除频繁交易消耗资金」诉求。阈值型守卫，无跨周期状态。
        sfrg_cfg = agi_cfg.get("strategy_fee_ratio_guard", {}) or {}
        self._strategy_fee_ratio_enabled = bool(sfrg_cfg.get("enabled", False))
        self._strategy_fee_ratio_threshold = safe_float(sfrg_cfg.get("fee_ratio_threshold"), 0.3)
        self._strategy_fee_ratio_threshold = max(0.0, min(1.0, self._strategy_fee_ratio_threshold))
        self._strategy_fee_ratio_reduce_target = safe_float(sfrg_cfg.get("reduce_target"), 0.1)
        self._strategy_fee_ratio_reduce_target = max(0.0, min(1.0, self._strategy_fee_ratio_reduce_target))

        # ── 策略级手续费率趋势外推（strategy_fee_ratio_trend_guard）──
        # 与 strategy_fee_ratio_guard（阈值型：fee_ratio 超 threshold 才收敛，事后）区分：本守卫
        # 追踪各策略「手续费率」（total_fees/(total_pnl+total_fees)）跨周期时序，检测连续 window
        # 周期严格上升——交易成本相对盈利持续恶化（换手/频率增加）的事前预警，尚未触及 threshold
        # 即降频收敛。与 cost_awareness（账户级，阈值型）区分：本守卫看单策略粒度的手续费率趋势。
        # 直接对应「消除频繁交易消耗资金」诉求。
        sfrtg_cfg = agi_cfg.get("strategy_fee_ratio_trend_guard", {}) or {}
        self._strategy_fee_ratio_trend_enabled = bool(sfrtg_cfg.get("enabled", False))
        self._strategy_fee_ratio_trend_window = int(safe_float(sfrtg_cfg.get("window"), 3))
        self._strategy_fee_ratio_trend_window = max(2, min(20, self._strategy_fee_ratio_trend_window))
        self._strategy_fee_ratio_trend_reduce_target = safe_float(sfrtg_cfg.get("reduce_target"), 0.1)
        self._strategy_fee_ratio_trend_reduce_target = max(0.0, min(1.0, self._strategy_fee_ratio_trend_reduce_target))

        # ── 策略级资金费率守卫（funding_cost_guard）──
        # 与 strategy_fee_ratio_guard（手续费 = 交易频率成本）区分：本守卫看「资金费率」——
        # OKX 永续合约特有的持仓时间成本。即使不交易，持仓过久（尤其隔夜单边持仓）也会被
        # funding 持续侵蚀，是独立于手续费的持仓侧成本维度。检测单策略资金费占毛利比例
        # （total_funding_cost/(total_pnl+total_fees)）过高（仅 total_pnl>0 且 funding_cost>0
        # 时评估，负资金费=收到资金费不算成本），直接对应「稳定资金增长」诉求。阈值型守卫，
        # 无跨周期状态。
        fcg_cfg = agi_cfg.get("funding_cost_guard", {}) or {}
        self._funding_cost_enabled = bool(fcg_cfg.get("enabled", False))
        self._funding_cost_ratio_threshold = safe_float(fcg_cfg.get("funding_ratio_threshold"), 0.3)
        self._funding_cost_ratio_threshold = max(0.0, min(1.0, self._funding_cost_ratio_threshold))
        self._funding_cost_reduce_target = safe_float(fcg_cfg.get("reduce_target"), 0.1)
        self._funding_cost_reduce_target = max(0.0, min(1.0, self._funding_cost_reduce_target))

        # ── 策略级资金费率趋势外推（funding_cost_trend_guard）──
        # 与 funding_cost_guard（阈值型：funding_ratio 超 threshold 才收敛，事后）区分：本守卫
        # 追踪各策略「资金费率」（total_funding_cost/(total_pnl+total_fees)）跨周期时序，检测连续
        # window 周期严格上升——持仓时间成本相对盈利持续恶化（持仓变久/资金费增加）的事前预警，
        # 尚未触及 threshold 即收敛持仓。与 strategy_fee_ratio_trend_guard（手续费率趋势，看换手）
        # 区分：本守卫看持仓时间成本趋势（funding），即使不交易持仓过久也持续侵蚀。直接对应
        # 「稳定资金增长」诉求。
        fctg_cfg = agi_cfg.get("funding_cost_trend_guard", {}) or {}
        self._funding_cost_trend_enabled = bool(fctg_cfg.get("enabled", False))
        self._funding_cost_trend_window = int(safe_float(fctg_cfg.get("window"), 3))
        self._funding_cost_trend_window = max(2, min(20, self._funding_cost_trend_window))
        self._funding_cost_trend_reduce_target = safe_float(fctg_cfg.get("reduce_target"), 0.1)
        self._funding_cost_trend_reduce_target = max(0.0, min(1.0, self._funding_cost_trend_reduce_target))

        # ── 策略级多空方向失衡守卫（long_short_imbalance_guard）──
        # 与收益质量/风险深度/成本/资本效率各维度守卫区分：本守卫看「方向判断质量」——策略
        # 多空两个方向都有交易，但某一方向（多或空）的累计盈亏为负且绝对亏损占两方向总毛利
        # （|long_pnl|+|short_pnl|）比例过高，说明该方向持续逆势开仓判断错误，直接对应
        # 「只在高位开空、低位开多、趋势确认后才开仓」诉求。阈值型守卫，无跨周期状态。
        # 仅当两个方向交易笔数均 ≥ min_trades 时评估（避免单边样本不足的噪声误触发）。
        lsig_cfg = agi_cfg.get("long_short_imbalance_guard", {}) or {}
        self._long_short_imbalance_enabled = bool(lsig_cfg.get("enabled", False))
        self._long_short_imbalance_min_trades = int(safe_float(lsig_cfg.get("min_trades"), 10))
        self._long_short_imbalance_min_trades = max(1, min(10000, self._long_short_imbalance_min_trades))
        self._long_short_imbalance_loss_ratio = safe_float(lsig_cfg.get("loss_ratio_threshold"), 0.3)
        self._long_short_imbalance_loss_ratio = max(0.0, min(1.0, self._long_short_imbalance_loss_ratio))
        self._long_short_imbalance_leverage = safe_float(lsig_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略方向偏好失衡守卫（strategy_direction_bias_guard）──
        # 与 long_short_imbalance_guard（看「方向盈亏」：多头/空头累计盈亏为负，事后亏损信号）区分：
        # 本守卫看「方向笔数失衡」——策略几乎只做多或只做空（单边笔数占比过高），方向过于单一、
        # 缺乏双向灵活性，是「追涨杀跌」的结构性风险（即使暂时未亏，行情反转时单边敞口无对冲）。
        # 仅在多空总笔数达 min_trades 时评估。阈值型守卫，无跨周期状态。
        sdb_cfg = agi_cfg.get("strategy_direction_bias_guard", {}) or {}
        self._direction_bias_enabled = bool(sdb_cfg.get("enabled", False))
        self._direction_bias_min_trades = int(safe_float(sdb_cfg.get("min_trades"), 10))
        self._direction_bias_min_trades = max(2, min(10000, self._direction_bias_min_trades))
        self._direction_bias_ratio_threshold = safe_float(sdb_cfg.get("bias_ratio_threshold"), 0.9)
        self._direction_bias_ratio_threshold = max(0.5, min(1.0, self._direction_bias_ratio_threshold))
        self._direction_bias_leverage = safe_float(sdb_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级止盈止损比守卫（take_profit_ratio_guard）──
        # 与 stop_loss_frequency_guard（止损率过高，看「入场时机差」）区分：本守卫看「离场质量」
        # ——止盈笔数相对止损笔数过少（take_profit_count/stop_loss_count < 阈值），说明策略「善止损
        # 不善止盈」，赚的时候不落袋、亏的时候才离场，是「稳定资金增长」的另一隐患。仅在有止损单
        # （stop_loss_count>0）且交易笔数达 min_trades 时评估。阈值型守卫，无跨周期状态。
        tprg_cfg = agi_cfg.get("take_profit_ratio_guard", {}) or {}
        self._take_profit_ratio_enabled = bool(tprg_cfg.get("enabled", False))
        self._take_profit_ratio_min_trades = int(safe_float(tprg_cfg.get("min_trades"), 10))
        self._take_profit_ratio_min_trades = max(1, min(10000, self._take_profit_ratio_min_trades))
        self._take_profit_ratio_min_ratio = safe_float(tprg_cfg.get("min_take_profit_ratio"), 0.5)
        self._take_profit_ratio_min_ratio = max(0.0, min(10.0, self._take_profit_ratio_min_ratio))
        self._take_profit_ratio_leverage = safe_float(tprg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级盈亏比守卫（win_loss_ratio_guard）──
        # 与 take_profit_ratio_guard（止盈笔数/止损笔数，看「离场笔数」质量）区分：本守卫看
        # 「单笔盈亏金额结构」——avg_win/avg_loss（平均盈利/平均亏损）低于阈值，说明赚的时候赚得
        # 少、亏的时候亏得多（追涨杀跌的典型盈亏结构：小赚就跑、亏了死扛），是「稳定资金增长」
        # 的另一隐患。仅在有盈亏单（avg_win>0 且 avg_loss>0）且交易笔数达 min_trades 时评估。
        # 阈值型守卫，无跨周期状态。
        wlrg_cfg = agi_cfg.get("win_loss_ratio_guard", {}) or {}
        self._win_loss_ratio_enabled = bool(wlrg_cfg.get("enabled", False))
        self._win_loss_ratio_min_trades = int(safe_float(wlrg_cfg.get("min_trades"), 10))
        self._win_loss_ratio_min_trades = max(1, min(10000, self._win_loss_ratio_min_trades))
        self._win_loss_ratio_min_ratio = safe_float(wlrg_cfg.get("min_win_loss_ratio"), 1.0)
        self._win_loss_ratio_min_ratio = max(0.0, min(10.0, self._win_loss_ratio_min_ratio))
        self._win_loss_ratio_leverage = safe_float(wlrg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级止盈止损盈亏金额比守卫（take_profit_pnl_ratio_guard）──
        # 与 take_profit_ratio_guard（止盈/止损「笔数」比）、win_loss_ratio_guard（平均「单笔」盈利/
        # 亏损比）区分：本守卫看「累计金额」——止盈单累计盈亏（take_profit_pnl）相对止损单累计亏损
        # （stop_loss_pnl 绝对值）过少，说明盈利单轻仓、亏损单重仓（追涨杀跌的仓位管理特征）。仅在
        # 有止盈盈利（take_profit_pnl>0）且有止损亏损（stop_loss_pnl<0）且交易笔数达 min_trades 时
        # 评估。阈值型守卫，无跨周期状态。
        tpprg_cfg = agi_cfg.get("take_profit_pnl_ratio_guard", {}) or {}
        self._take_profit_pnl_ratio_enabled = bool(tpprg_cfg.get("enabled", False))
        self._take_profit_pnl_ratio_min_trades = int(safe_float(tpprg_cfg.get("min_trades"), 10))
        self._take_profit_pnl_ratio_min_trades = max(1, min(10000, self._take_profit_pnl_ratio_min_trades))
        self._take_profit_pnl_ratio_min_ratio = safe_float(tpprg_cfg.get("min_take_profit_pnl_ratio"), 1.0)
        self._take_profit_pnl_ratio_min_ratio = max(0.0, min(10.0, self._take_profit_pnl_ratio_min_ratio))
        self._take_profit_pnl_ratio_leverage = safe_float(tpprg_cfg.get("deterioration_leverage"), 1.0)

        # ── 策略级执行质量成本守卫（execution_cost_guard）──
        # 与 strategy_fee_ratio_guard（手续费 = 交易频率成本）、funding_cost_guard（资金费 = 持仓
        # 时间成本）区分：本守卫看「执行质量成本」——滑点 + 点差（下单执行时点差/滑点损失），
        # 反映流动性、下单时机、市价 vs 限价的执行质量。三者构成交易成本三分类（频率/时间/执行）。
        # 检测单策略执行成本占毛利比例（(slippage+spread)/(total_pnl+total_fees)）过高（仅
        # total_pnl>0 时评估），直接对应「消除追涨杀跌」（追单多用市价单导致高滑点）。阈值型
        # 守卫，无跨周期状态。
        ecg_cfg = agi_cfg.get("execution_cost_guard", {}) or {}
        self._execution_cost_enabled = bool(ecg_cfg.get("enabled", False))
        self._execution_cost_ratio_threshold = safe_float(ecg_cfg.get("cost_ratio_threshold"), 0.3)
        self._execution_cost_ratio_threshold = max(0.0, min(1.0, self._execution_cost_ratio_threshold))
        self._execution_cost_reduce_target = safe_float(ecg_cfg.get("reduce_target"), 0.1)
        self._execution_cost_reduce_target = max(0.0, min(1.0, self._execution_cost_reduce_target))

        # ── 策略级执行成本趋势外推（execution_cost_trend_guard）──
        # 与 execution_cost_guard（阈值型：exec_ratio 超 threshold 才收敛，事后）区分：本守卫
        # 追踪各策略「执行成本率」（(slippage+spread)/(total_pnl+total_fees)）跨周期时序，检测
        # 连续 window 周期严格上升——执行质量持续恶化（滑点/点差相对盈利不断加剧）的事前预警，
        # 尚未触及 threshold 即收敛。与 strategy_fee_ratio_trend_guard（手续费率趋势，看换手频率）、
        # funding_cost_trend_guard（资金费率趋势，看持仓时间）区分：本守卫看执行质量成本趋势
        # （下单执行时点差/滑点损失），反映流动性、下单时机、市价 vs 限价的执行质量恶化。
        # 直接对应「消除追涨杀跌」（追单多用市价单导致高滑点）。
        ectg_cfg = agi_cfg.get("execution_cost_trend_guard", {}) or {}
        self._execution_cost_trend_enabled = bool(ectg_cfg.get("enabled", False))
        self._execution_cost_trend_window = int(safe_float(ectg_cfg.get("window"), 3))
        self._execution_cost_trend_window = max(2, min(20, self._execution_cost_trend_window))
        self._execution_cost_trend_reduce_target = safe_float(ectg_cfg.get("reduce_target"), 0.1)
        self._execution_cost_trend_reduce_target = max(0.0, min(1.0, self._execution_cost_trend_reduce_target))

        # ── 回撤加速预警（drawdown_acceleration_guard）──
        # 跟踪账户回撤跨周期时序，连续加深（每周期都在变差）时生成 drawdown_accelerating 告警，
        # 抑制进攻性加仓。与 equity_status mode（绝对状态）、near_drawdown_limit（接近约束）、
        # EquityMonitor drawdown_velocity（短窗口速率）互补：本 guard 是中周期轨迹维度的先行指标。
        dag_cfg = agi_cfg.get("drawdown_acceleration_guard", {}) or {}
        self._drawdown_accel_enabled = bool(dag_cfg.get("enabled", False))
        self._drawdown_accel_window = int(safe_float(dag_cfg.get("window"), 3))
        self._drawdown_accel_window = max(2, min(100, self._drawdown_accel_window))
        self._drawdown_accel_reduce_target = safe_float(dag_cfg.get("reduce_target"), 0.1)
        self._drawdown_accel_reduce_target = max(0.0, min(1.0, self._drawdown_accel_reduce_target))

        # ── 连续下跌收敛（downside_momentum_guard，momentum_guard 的镜像）──
        # momentum_guard 用 consecutive_up（连续上涨）抑制追涨；本 guard 用 consecutive_down
        # （连续下跌周期数）触发「杀跌」防御——权益持续失血时主动降杠杆收敛 + 暂停进攻（不抄底），
        # 对应用户「消除追涨杀跌」。与 drawdown_acceleration_guard 区分：后者看回撤深度时序加速，
        # 本 guard 看连续下跌周期的持续性（绝对值）。
        dmg_cfg = agi_cfg.get("downside_momentum_guard", {}) or {}
        self._downside_momentum_enabled = bool(dmg_cfg.get("enabled", False))
        self._downside_momentum_max_consecutive_down = int(safe_float(dmg_cfg.get("max_consecutive_down"), 3))
        self._downside_momentum_max_consecutive_down = max(1, min(100, self._downside_momentum_max_consecutive_down))
        self._downside_momentum_reduce_target = safe_float(dmg_cfg.get("reduce_target"), 0.1)
        self._downside_momentum_reduce_target = max(0.0, min(1.0, self._downside_momentum_reduce_target))

        # ── 权益状态机主动收敛（equity_mode_guard）──
        # equity_decline（DECLINE 衰退状态）/equity_emergency（EMERGENCY 紧急状态）告警此前仅
        # 由 EquityMonitor 生成（emergency 冻结新仓、decline 仅标 severity），orchestrator 侧
        # 只告警不动作。本守卫补足主动收敛侧：emergency → 全面降仓到 emergency_reduce_target
        # （默认0，清空敞口）；decline → 谨慎降仓到 decline_reduce_target（默认0.1）。降仓对象取
        # _used_margin_by_strategy() 中保证金占用最多（回退到 target_weight 最高）的策略。
        emg_cfg = agi_cfg.get("equity_mode_guard", {}) or {}
        self._equity_mode_enabled = bool(emg_cfg.get("enabled", False))
        self._equity_mode_emergency_reduce_target = safe_float(emg_cfg.get("emergency_reduce_target"), 0.0)
        self._equity_mode_emergency_reduce_target = max(0.0, min(1.0, self._equity_mode_emergency_reduce_target))
        self._equity_mode_decline_reduce_target = safe_float(emg_cfg.get("decline_reduce_target"), 0.1)
        self._equity_mode_decline_reduce_target = max(0.0, min(1.0, self._equity_mode_decline_reduce_target))


    def _init_runtime_state(self) -> None:
        """运行时状态初始化：计数器、时序队列、归因字典。"""
        # 状态
        self._cycle_count = 0
        self._last_run_ts: Optional[float] = None
        self._last_report: Optional[Dict[str, Any]] = None
        self._last_regime: Optional[str] = None
        self._last_health_score: Optional[float] = None  # 跨周期时序：上一轮健康度
        self._last_snapshot = None  # 本周期贡献快照（原始对象），供决策复用，避免重复 analyze 口径不一致

        # 逐币种精细杠杆守卫：{symbol: 上次下调杠杆的周期号}，冷却期内不重复下调。
        self._symbol_leverage_cooldown: Dict[str, int] = {}

        # 目标导向规划运行时状态：收益基准（首次权益/初始资本）与峰值权益，
        # 用于计算「收益达成度」与「距最大回撤约束的距离」。
        self._goal_baseline_equity: Optional[float] = None
        self._goal_peak_equity: float = 0.0

        # 决策溯源历史（有界 FIFO，跨重启续用）
        self._decision_lineage: deque = deque(maxlen=self._lineage_max_entries)

        # 权益轨迹（有界 FIFO，供自适应风险偏好计算权益斜率）
        self._equity_window: deque = deque(maxlen=self._adaptive_risk_window)

        # 本周期动作冲突消解审计结果（kept/dropped），供报告与决策溯源回填
        self._last_reconciliation: Optional[Dict[str, Any]] = None

        # 本周期决策置信度门控结果（低置信进攻动作被收敛），供报告与决策溯源回填
        self._last_confidence_gate: Optional[Dict[str, Any]] = None

        # 本周期时间尺度（slow/strategic 或 fast/tactical），供报告与决策溯源回填
        self._last_timescale: str = "fast"

        # AGI 已暂停（生成过 strategy_pause）的策略集合，供健康度改善后自主恢复
        self._paused_strategies: set = set()

        # 上一周期动作的执行结果（deployed/queued/rejected/notified），由 scheduler 在
        # route 后通过 report_execution_result 回调，供本周期诊断感知（决策→执行→反馈闭环）
        self._last_execution_result: Optional[Dict[str, Any]] = None
        self._execution_memory: deque = deque(maxlen=50)

        # 各策略上次进攻加仓的周期号（进攻观察期冷却：防连续追高加仓）
        self._last_offensive_cycle: Dict[str, int] = {}

        # 各策略上次参数自适应调整的周期号（param_adaptation 限速冷却：
        # 防过度迭代杠杆，让参数沉淀验证后再调整）
        self._param_adapt_last_cycle: Dict[str, int] = {}

        # 各策略上次进攻时的累计盈亏基线（决策效果归因：检测加仓后是否转差）
        self._offensive_attribution: Dict[str, float] = {}

        # 止损后冷却期：记录各策略上次止损周期，cooldown_cycles 内禁止重新进攻
        # （刚亏了钱不加仓，避免频繁交易消耗资金）
        self._offensive_stop_loss_cooldown: Dict[str, int] = {}

        # 止盈后冷却期：记录各策略上次止盈周期，cooldown_cycles 内禁止重新进攻
        # （刚止盈就再进同样是追涨、频繁交易消耗资金）
        self._offensive_profit_take_cooldown: Dict[str, int] = {}

        # 进攻归因周期过期（TTL）：记录各策略归因基线写入时的周期号，
        # 超过 attribution_ttl_cycles 未了结则自动过期清除，避免陈旧基线长期阻塞重新进攻
        self._offensive_attribution_cycle: Dict[str, int] = {}

        # 进攻强化学习反馈分数：各策略进攻了结结果的 EMA（止盈→+1/止损→-1），
        # 供下次进攻时缩放 boost_step（正分→加大、负分→缩小），形成学习闭环
        self._offensive_feedback_score: Dict[str, float] = {}

        # Kelly 缩放追踪：各策略 win/loss 统计（供 EV 和 Kelly fraction 计算）
        self._offensive_rl_wins: Dict[str, int] = {}
        self._offensive_rl_losses: Dict[str, int] = {}
        self._offensive_rl_win_sum: Dict[str, float] = {}
        self._offensive_rl_loss_sum: Dict[str, float] = {}

        # 进攻连续盈亏追踪（streak_acceleration）：各策略连续盈利/亏损次数
        self._offensive_streak_wins: Dict[str, int] = {}
        self._offensive_streak_losses: Dict[str, int] = {}

        # 进攻入场价快照（entry_price_snapshot）：各策略进攻时的入场均价
        self._offensive_entry_prices: Dict[str, float] = {}

        # 进攻序列学习（sequence_learning）：各策略连续进攻结果序列（1=对/0=错），
        # 有界 deque 保留最近 N 次结果，供 N-gram 模型预测下次方向。
        self._offensive_sequence_history: Dict[str, deque] = {}

        # 连续进攻次数：记录各策略「无了结」连续进攻加仓次数，
        # 达到 max_consecutive_offenses 上限后暂停（防止一路追高加仓）
        self._offensive_consecutive: Dict[str, int] = {}

        # 进攻信号多因子加权分数快照：各策略最近一次进攻时的 offense_quality_score
        # （每周期刷新，供跨周期审计与未来趋势外推扩展；跨重启续用）
        # 注：状态字典名加 _snapshot 后缀，避免与同名方法 _offense_quality_score() 冲突。
        self._offensive_quality_score_snapshot: Dict[str, float] = {}

        # 本周期策略相关性快照（average/max_pair correlation、有效 N 侵蚀），供报告审计
        self._last_correlation: Dict[str, Any] = {}

        # 本周期成本意识调仓门控结果（微小调仓被丢弃），供报告与决策溯源回填
        self._last_cost_guard: Optional[Dict[str, Any]] = None

        # 各策略 health_score 跨周期时序（供健康度趋势外推：连续下降 → 事前降杠杆）
        self._strategy_health_history: Dict[str, deque] = {}

        # 上次高置信度市场状态突变的周期号（供进攻冷却：突变后暂停进攻等趋势确认）
        self._last_regime_shift_cycle: Optional[int] = None

        # 各策略累计盈亏峰值（供利润回吐保护：浮盈从峰值回吐超阈值 → 减仓锁利）
        self._strategy_pnl_peak: Dict[str, float] = {}

        # 账户回撤跨周期时序（供回撤加速预警：连续加深 → 抑制进攻，先行指标）
        self._drawdown_history: deque = deque(maxlen=self._drawdown_accel_window)

        # 组合 overall_health_score 跨周期时序（供组合级健康度趋势外推：连续下降 → 收敛组合）
        self._portfolio_health_history: deque = deque(maxlen=self._portfolio_health_trend_window)

        # 组合 concentration（HHI）跨周期时序（供组合级集中度趋势外推：连续上升 → 收敛组合）
        self._portfolio_concentration_history: deque = deque(maxlen=self._portfolio_concentration_trend_window)

        # 组合 max_pair_correlation 跨周期时序（供组合级相关性趋势外推：连续上升 → 收敛组合）
        self._portfolio_correlation_history: deque = deque(maxlen=self._portfolio_correlation_trend_window)

        # 组合 tail_risk（max(max_drawdown_i)）跨周期时序（供组合级尾部风险趋势外推：连续上升 → 收敛组合）
        self._portfolio_tail_risk_history: deque = deque(maxlen=self._portfolio_tail_risk_trend_window)

        # 组合 profit_concentration（max_pnl/total_pnl）跨周期时序（供组合级盈利集中度趋势外推：连续上升 → 收敛主导盈利策略）
        self._portfolio_profit_concentration_history: deque = deque(maxlen=self._profit_concentration_trend_window)

        # 组合 synergy_score 跨周期时序（供组合级协同度趋势外推：连续下降 → 收敛组合）
        self._portfolio_synergy_history: deque = deque(maxlen=self._synergy_trend_window)

        # 组合 efficiency_score 跨周期时序（供组合级资金效率趋势外推：连续下降 → 收敛组合）
        self._portfolio_efficiency_history: deque = deque(maxlen=self._portfolio_efficiency_trend_window)

        # 资金利用率（used_margin/equity）跨周期时序（供利用率趋势外推：连续上升 → 收敛敞口）
        self._utilization_history: deque = deque(maxlen=self._utilization_trend_window)

        # 各策略 win_rate 跨周期时序（供胜率趋势外推：连续下降 → 事前降杠杆）
        self._strategy_win_rate_history: Dict[str, deque] = {}

        # 各策略 sharpe_ratio 跨周期时序（供夏普趋势外推：连续下降 → 事前降杠杆）
        self._strategy_sharpe_history: Dict[str, deque] = {}

        # 各策略 profit_factor 跨周期时序（供盈亏比趋势外推：连续下降 → 事前降杠杆）
        self._strategy_profit_factor_history: Dict[str, deque] = {}

        # 各策略 max_drawdown 跨周期时序（供最大回撤趋势外推：连续加深 → 事前降杠杆）
        self._strategy_max_drawdown_history: Dict[str, deque] = {}

        # 各策略 max_drawdown_duration_hours 跨周期时序（供回撤持续时间趋势外推：连续拉长 → 事前降杠杆）
        self._strategy_drawdown_duration_history: Dict[str, deque] = {}

        # 各策略 pnl_per_capital_pct 跨周期时序（供资本回报率趋势外推：连续下降 → 事前降杠杆）
        self._strategy_capital_return_history: Dict[str, deque] = {}

        # 各策略 volatility 跨周期时序（供波动率趋势外推：连续上升 → 事前降杠杆）
        self._strategy_volatility_history: Dict[str, deque] = {}

        # 各策略 trend_pnl_7d_vs_30d 跨周期时序（供 PnL 动量趋势外推：连续下降 → 事前降杠杆）
        self._strategy_pnl_momentum_history: Dict[str, deque] = {}

        # 各策略 pnl_per_trade 跨周期时序（供单笔期望值趋势外推：连续下降 → 事前降杠杆）
        self._strategy_pnl_per_trade_history: Dict[str, deque] = {}

        # 各策略 delta_pnl 跨周期时序（供边际盈亏趋势外推：连续为负 → 事前降杠杆）
        self._strategy_delta_pnl_history: Dict[str, deque] = {}

        # 各策略 unrealized_pnl 跨周期时序（供浮亏加深趋势外推：连续下降 → 提前止损）
        self._strategy_unrealized_loss_history: Dict[str, deque] = {}

        # 各策略 浮盈占比（unrealized_pnl/total_pnl）跨周期时序（供浮盈占比趋势外推：连续上升 → 锁定浮盈）
        self._strategy_unrealized_profit_ratio_history: Dict[str, deque] = {}

        # 各策略 手续费率（total_fees/(total_pnl+total_fees)）跨周期时序（供手续费率趋势外推：连续上升 → 降频收敛）
        self._strategy_fee_ratio_history: Dict[str, deque] = {}

        # 各策略 资金费率（total_funding_cost/(total_pnl+total_fees)）跨周期时序（供资金费率趋势外推：连续上升 → 收敛持仓）
        self._strategy_funding_cost_history: Dict[str, deque] = {}

        # 各策略 执行成本率（(slippage+spread)/(total_pnl+total_fees)）跨周期时序（供执行成本趋势外推：连续上升 → 收敛）
        self._strategy_execution_cost_history: Dict[str, deque] = {}

        # 推算准确度跨周期时序（供下一周期 _project_pnl 的 correction_factor 计算）
        self._projection_accuracy: deque = deque(maxlen=self._projection_accuracy_window)
        # 上一周期推算结果（供本周期 _track_projection_accuracy 对比实际）
        self._last_projection: Optional[Dict[str, Any]] = None
        # 待结算推算：仅在预测 horizon 到期后才计入校准，避免高频循环把零 PnL
        # 误作为已验证的预测误差。
        self._pending_projection_settlements: deque = deque(
            maxlen=self._projection_accuracy_window
        )
        # 当前校正系数（由 _track_projection_accuracy 写入，供 _project_pnl 读取）
        self._correction_factor: float = 1.0
        # 按 regime 分桶的校正系数（条件化准确度：不同 regime 推算偏差不同）
        # regime → correction；缺失/过期 regime 时回退到全局 _correction_factor
        self._correction_factor_by_regime: Dict[str, float] = {}
        self._correction_factor_by_regime_updated_cycle: Dict[str, int] = {}

