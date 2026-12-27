"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
import os
from collections import deque
from typing import Any, Dict, Optional

from risk.dynamic_allocator import MarketRegime
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._config_schema import AGIGuardConfigs, AGITrendGuardConfigs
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
        # r281: alert_action 通知冷却周期数（同一 alert_type+strategy 冷却内不重复通知；critical 始终放行）
        self._alert_action_cooldown_cycles = max(
            0, safe_int(agi_cfg.get("alert_action_cooldown_cycles"), 12))
        self._alert_action_last_cycle: dict = {}
        self._last_alert_throttle = None
        # r281: 入场信号被拒达到该阈值时诊断 execution_starvation（替代泛化低利用率告警）
        self._execution_starvation_min_rejections = max(
            1, safe_int(agi_cfg.get("execution_starvation_min_rejections"), 100))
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
        """账户级与策略级阈值型守卫配置（profit_take 至 cost_guard）。

        阈值、转换与钳制由 _config_schema.AGIGuardConfigs 声明式装配（与原手写装配
        逐字段等价，经对照测试验证）；此处仅保留运行时状态与过程化装配。
        """
        AGIGuardConfigs.from_agi_cfg(agi_cfg).apply_to(self)
        self._decision_memory: deque = deque(maxlen=self._learning_memory_size)
        self._spot_strategies = ["spot_grid", "spot_martingale"]
        self._last_defensive_reduce_cycle: Dict[str, int] = {}
        self._decision_quality_lock_count: int = 0
        self._last_decision_total_pnl: Optional[float] = None
        self._trend_confirmed_regime: Optional[str] = None
        self._trend_confirmed_streak: int = 0
        # 震荡市进攻策略集合与分桶：过程化装配（字符串/列表归一 + 逐桶解析）
        oa_cfg = agi_cfg.get("offensive_allocation", {}) or {}
        rb_strats = oa_cfg.get("range_bound_strategies", ["grid", "oscillation_harvest"])
        if isinstance(rb_strats, str):
            rb_strats = [s.strip() for s in rb_strats.split(",") if s.strip()]
        self._offensive_range_bound_strategies = set(rb_strats)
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
        # r262: 震荡市冷启动进攻（无 24h 成交的震荡策略在充分评估 + 区间质量达标时试探入选）
        self._offensive_range_bound_cold_start_enabled = bool(
            oa_cfg.get("range_bound_cold_start_enabled", True))
        self._offensive_range_bound_cold_start_scale = max(0.0, min(1.0, safe_float(
            oa_cfg.get("range_bound_cold_start_scale"), 0.5)))
        self._offensive_range_bound_cold_start_min_range_quality = safe_float(
            oa_cfg.get("range_bound_cold_start_min_range_quality"), 0.5)
        self._offensive_range_bound_cold_start_min_evaluations = max(1, safe_int(
            oa_cfg.get("range_bound_cold_start_min_evaluations"), 10))
        # r283: 低数据期代理反馈冷启动与参数自适应兜底
        self._offensive_proxy_cold_start_enabled = bool(
            oa_cfg.get("proxy_cold_start_enabled", True))
        self._offensive_proxy_cold_start_min_score = safe_float(
            oa_cfg.get("proxy_cold_start_min_score"), 0.5)
        pa_cfg = agi_cfg.get("param_adaptation", {}) or {}
        if not isinstance(pa_cfg, dict):
            pa_cfg = {}
        self._param_adapt_proxy_enabled = bool(
            pa_cfg.get("proxy_fallback_enabled", True))
        self._param_adapt_proxy_low_score = safe_float(
            pa_cfg.get("proxy_low_score"), 0.35)
        self._last_proxy_feedback = None
        # r263: AGI 统筹（跨闭环联动 / 待确认队列 / 启用策略覆盖缺口）
        coord_cfg = agi_cfg.get("coordination", {}) or {}
        if not isinstance(coord_cfg, dict):
            coord_cfg = {}
        self._coordination_pending_stale_seconds = max(0.0, safe_float(
            coord_cfg.get("pending_stale_seconds"), 3600.0))
        self._coordination_coverage_alert_enabled = bool(
            coord_cfg.get("coverage_alert_enabled", True))
        self._coordination_linkage_alert_enabled = bool(
            coord_cfg.get("linkage_alert_enabled", True))


    def _init_strategy_trend_guard_configs(self, agi_cfg: dict) -> None:
        """策略级趋势型守卫与高级守卫配置（health_trend 至 equity_mode_guard）。

        阈值、转换与钳制由 _config_schema.AGITrendGuardConfigs 声明式装配。
        """
        AGITrendGuardConfigs.from_agi_cfg(agi_cfg).apply_to(self)
        self._projection_settlement_version = 2
        # peak 衰减周期：保留严格 int 语义（非法值抛错），不纳入 lenient schema
        gbg_cfg = agi_cfg.get("give_back_guard", {}) or {}
        self._give_back_peak_decay_cycles = int(
            gbg_cfg.get("peak_decay_cycles", 0))  # 默认 0=禁用衰减
        self._give_back_peak_decay_cycles = max(0, min(1000, self._give_back_peak_decay_cycles))
        self._give_back_peak_decay_alpha = 0.9  # 衰减因子：每轮 peak *= 0.9
        self._give_back_peak_last_decay_cycle: Dict[str, int] = {}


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

