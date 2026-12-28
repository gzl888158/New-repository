"""Main orchestrator module - auto-decomposed."""

import asyncio
import copy
import time
from datetime import datetime
from typing import Any, Dict

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int

from risk.dynamic_allocator import MarketRegime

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




from ._config_init import ConfigInitMixin
from ._learning_state import LearningStateMixin
from ._perception import PerceptionMixin
from ._diagnosis import DiagnosisMixin
from ._decision_core import DecisionCoreMixin
from ._action_dispatch import ActionDispatchMixin
from ._guard_actions import GuardActionsMixin
from ._pnl_attribution import PnLAttributionMixin
from ._offensive_allocation import OffensiveAllocationMixin
from ._utilization_allocation import UtilizationAllocationMixin
from ._lifecycle_reflection import LifecycleReflectionMixin
from ._action_efficacy import ActionEfficacyMixin
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict


class QuantAGIOrchestrator(
    ConfigInitMixin,
    LearningStateMixin,
    PerceptionMixin,
    DiagnosisMixin,
    DecisionCoreMixin,
    ActionDispatchMixin,
    GuardActionsMixin,
    PnLAttributionMixin,
    OffensiveAllocationMixin,
    UtilizationAllocationMixin,
    LifecycleReflectionMixin,
    ActionEfficacyMixin,
):
    """Unified autonomous coordinator - decomposed into mixins."""

    def __init__(
        self,
        config: Dict = None,
        regime_engine=None,
        contribution_analyzer=None,
        capital_allocator=None,
        dynamic_allocator=None,
        account_manager=None,
        equity_monitor=None,
        strategy_correlation=None,
        regime_arbiter=None,
        rl_agent=None,
        # r229: scheduler has passed this injection point since 2026-12-08, but the
        # constructor did not accept it, so the whole enabled AGI orchestrator failed
        # assembly with TypeError on every boot. Keep it as an explicit optional
        # dependency (future data-plane wiring) instead of breaking the assembly.
        okx_client=None,
    ):
        # 不污染调用方：config 先 copy
        self.config = dict(config or {})
        agi_cfg = self.config.get("agi_orchestrator") or {}
        self._init_core_config(agi_cfg)

        self._init_guard_configs(agi_cfg)

        self._init_strategy_trend_guard_configs(agi_cfg)

        self.regime_engine = regime_engine
        # RegimeArbiter：融合主引擎+检测器输出，None 时 _perceive 透明回退 regime_engine
        self.regime_arbiter = regime_arbiter
        self.contribution_analyzer = contribution_analyzer
        self.capital_allocator = capital_allocator
        self.dynamic_allocator = dynamic_allocator
        self.account_manager = account_manager
        self.equity_monitor = equity_monitor
        self.strategy_correlation = strategy_correlation
        self.rl_agent = rl_agent
        self.okx_client = okx_client
        self._deployable_strategy_names_provider = None
        self._opening_readiness_provider = None
        self._capital_reconciliation_provider = None
        self._strategy_health_provider = None
        self._top_level_linkage_provider = None
        self._pending_actions_provider = None
        self._capital_utilization_provider = None
        self._allocation_weights_provider = None
        self._allocation_target_clearer = None

        self._init_runtime_state()

        logger.info(
            f"QuantAGIOrchestrator initialized: cooldown={self.cooldown_seconds:.0f}s, "
            f"regime_engine={'on' if self.regime_engine else 'off'}, "
            f"contribution_analyzer={'on' if self.contribution_analyzer else 'off'}, "
            f"capital_allocator={'on' if self.capital_allocator else 'off'}, "
            f"dynamic_allocator={'on' if self.dynamic_allocator else 'off'}, "
            f"profit_take={'on' if self._profit_take_enabled else 'off'}"
            f"(act={self._profit_take_activation_pct:.1%},max={self._profit_take_max_pct:.1%},"
            f"close<= {self._profit_take_max_close_ratio:.0%}), "
            f"risk_response={'on' if self._risk_response_enabled else 'off'}"
            f"(reduce_to={self._risk_response_reduce_target:.0%}), "
            f"regime_adaptive={'on' if self._regime_adaptive_enabled else 'off'}"
            f"(trend={self._trend_profit_take_mult:.1f}x,range={self._range_profit_take_mult:.1f}x), "
            f"learning={'on' if self._learning_enabled else 'off'}"
            f"(mem={self._learning_memory_size},max_adj={self._learning_max_adjust_pct:.0%}), "
            f"goal_planning={'on' if self._goal_planning_enabled else 'off'}"
            f"(target={self._goal_daily_target_pct:.1%},max_dd={self._goal_max_drawdown_pct:.1%}), "
            f"param_adaptation={'on' if self._param_adaptation_enabled else 'off'}"
        )

        # 跨周期学习记忆：从 state 文件恢复历史决策（跨重启续用）
        self._load_learning_memory()

        # 已暂停策略集合：从 state 文件恢复（跨重启续用，供健康度改善后自主恢复）
        self._load_paused_strategies()

        # 决策溯源历史：从 lineage 文件恢复（跨重启续用）
        self._load_decision_lineage()

        # 学习型状态（进攻归因基线/利润峰值/健康度时序/突变冷却）：从 state 文件恢复（跨重启续用）
        self._load_learning_state()


    def set_deployable_strategy_names_provider(self, provider) -> None:
        """Inject the runtime source of strategies that can receive capital."""
        self._deployable_strategy_names_provider = provider


    def set_opening_readiness_provider(self, provider) -> None:
        """Inject a read-only execution-readiness provider for opening signals."""
        self._opening_readiness_provider = provider


    def set_capital_reconciliation_provider(self, provider) -> None:
        """Inject a read-only account/ledger reconciliation provider."""
        self._capital_reconciliation_provider = provider


    def set_strategy_health_provider(self, provider) -> None:
        """Inject a read-only per-strategy runtime health provider (r262)."""
        self._strategy_health_provider = provider


    def set_top_level_linkage_provider(self, provider) -> None:
        """Inject a read-only TopLevelAGI linkage state provider (r263)."""
        self._top_level_linkage_provider = provider


    def set_pending_actions_provider(self, provider) -> None:
        """Inject a read-only pending-action queue summary provider (r263)."""
        self._pending_actions_provider = provider

    def set_capital_utilization_provider(self, provider) -> None:
        """Inject a read-only capital utilization snapshot provider (r276)."""
        self._capital_utilization_provider = provider

    def set_allocation_weights_provider(self, provider) -> None:
        """Inject a read-only live allocation weights provider (r278, live HHI)."""
        self._allocation_weights_provider = provider

    def set_allocation_target_clearer(self, clearer) -> None:
        self._allocation_target_clearer = clearer

    async def run_cycle(self) -> Dict[str, Any]:
        """执行一个自治闭环 tick，返回结构化的 decision_report。"""
        now = time.monotonic()

        # 幂等 + 冷却：冷却期内直接返回缓存报告
        if (
            self._last_report is not None
            and self._last_run_ts is not None
            and (now - self._last_run_ts) < self.cooldown_seconds
        ):
            cached = copy.deepcopy(self._last_report)
            cached["status"] = "cooldown"
            cached["cooldown"] = True
            logger.debug(f"[AGI] cooldown active ({self.cooldown_seconds:.0f}s), returning cached report")
            return cached

        self._cycle_count += 1

        # 循环熔断检查：连续失败超过阈值后拒绝执行
        if self._cycle_halted:
            report_halted: Dict[str, Any] = {
                "decision_id": f"agi-halted-{self._cycle_count}",
                "timestamp": datetime.now().isoformat(),
                "cycle": self._cycle_count,
                "status": "halted",
                "cooldown": False,
                "halt_reason": self._cycle_halt_reason,
                "failure_streak": self._cycle_failure_streak,
                "perception": {},
                "diagnosis": {"alerts": []},
                "decision": {"allocation_plan": None, "reallocation_suggestions": [],
                             "market_regime": "unknown", "strategy_names": [], "strategy_metrics": {}},
                "actions": [],
                "projection": {},
                "attribution": {},
                "errors": [{"stage": "circuit_breaker", "type": "CycleHalted",
                            "message": self._cycle_halt_reason}],
                "reflection": {"health_score": 0.0, "health_grade": "HALTED",
                               "alerts_count": 0, "cycle_summary": self._cycle_halt_reason},
            }
            return report_halted

        decision_id = f"agi-dec-{self._cycle_count}-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        report: Dict[str, Any] = {
            "decision_id": decision_id,
            "timestamp": datetime.now().isoformat(),
            "cycle": self._cycle_count,
            "status": "ok",
            "cooldown": False,
            "perception": {},
            "diagnosis": {"alerts": []},
            "decision": {
                "allocation_plan": None,
                "reallocation_suggestions": [],
                "market_regime": "unknown",
                "strategy_names": [],
                "strategy_metrics": {},
            },
            "actions": [],
            "projection": {},
            "attribution": {},
            "errors": [],
            "reflection": {
                "health_score": 0.0,
                "health_grade": "N/A",
                "alerts_count": 0,
                "cycle_summary": "",
            },
        }

        # 1. 感知 Perceive
        try:
            perception = await self._perceive()
            if not isinstance(perception, dict):
                raise TypeError("perception stage must return a dictionary")
        except Exception as exc:
            logger.exception("[AGI] perception stage failed")
            perception = {}
            report["errors"].append({
                "stage": "perception",
                "type": type(exc).__name__,
                "message": str(exc),
            })
        report["perception"] = perception

        # 2. 诊断 Diagnose
        try:
            alerts = self._diagnose(perception)
        except Exception as exc:
            logger.exception("[AGI] diagnosis stage failed")
            alerts = []
            report["errors"].append({
                "stage": "diagnosis",
                "type": type(exc).__name__,
                "message": str(exc),
            })
        report["diagnosis"]["alerts"] = alerts

        # 2.5 归因+推算（前瞻盈利推算）
        try:
            attribution = self._attribute_pnl(perception)
        except Exception as exc:
            logger.exception("[AGI] PnL attribution stage failed")
            attribution = {}
            report["errors"].append({
                "stage": "attribution",
                "type": type(exc).__name__,
                "message": str(exc),
            })
        try:
            projection = self._project_pnl(perception, attribution)
        except Exception as exc:
            logger.exception("[AGI] PnL projection stage failed")
            projection = {}
            report["errors"].append({
                "stage": "projection",
                "type": type(exc).__name__,
                "message": str(exc),
            })
        report["attribution"] = attribution
        report["projection"] = projection

        # 3. 决策 Decide
        try:
            decision = await self._decide(perception, projection=projection)
            if not isinstance(decision, dict):
                raise TypeError("decision stage must return a dictionary")
        except Exception as exc:
            logger.exception("[AGI-Decide] decision stage failed; failing closed")
            decision = {
                "allocation_plan": None,
                "reallocation_suggestions": [],
                "market_regime": "unknown",
                "strategy_names": [],
                "strategy_metrics": {},
                "rationale": ["决策阶段异常，未生成资金分配计划"],
                "fail_closed": True,
                "error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
            }
            report["errors"].append({
                "stage": "decision",
                "type": type(exc).__name__,
                "message": str(exc),
            })
        decision_error = decision.get("error")
        if isinstance(decision_error, dict) and not any(
            error.get("stage") == "decision" for error in report["errors"]
        ):
            report["errors"].append({
                "stage": "decision",
                "type": str(decision_error.get("type", "DecisionError")),
                "message": str(decision_error.get("message", "decision failed")),
            })
        report["decision"] = decision

        if decision.get("fail_closed") is True:
            report["status"] = "fail_closed"
            report["actions"] = []
            report["timescale"] = self._last_timescale
            self._apply_simulation_safety(report)
            # 循环失败熔断：decide 阶段 fail_closed 也算一次失败（仅内存计数，不持久化）
            if report.get("errors"):
                self._cycle_failure_streak += 1
                if self._cycle_failure_streak >= self._cycle_failure_threshold:
                    self._cycle_halted = True
                    self._cycle_halt_reason = (
                        f"consecutive_cycle_failures:{self._cycle_failure_streak}"
                    )
                    logger.error(
                        f"[AGI] cycle circuit breaker tripped (decide fail_closed): "
                        f"{self._cycle_failure_streak} consecutive failures"
                    )
            report = self._sanitize(report)
            return report

        # 4. 执行 Act（只生成动作指令，不直接下单）
        if isinstance(decision_error, dict):
            report["actions"] = []
        else:
            try:
                report["actions"] = self._act(decision, alerts, projection=projection)
            except Exception as exc:
                logger.exception("[AGI] action generation stage failed")
                report["actions"] = []
                report["errors"].append({
                    "stage": "actions",
                    "type": type(exc).__name__,
                    "message": str(exc),
                })

        # 5. 反馈 Reflect
        try:
            self._reflect(report, perception, alerts)
        except Exception as exc:
            logger.exception("[AGI] reflection stage failed")
            report["errors"].append({
                "stage": "reflection",
                "type": type(exc).__name__,
                "message": str(exc),
            })

        # 终态判定
        equity = perception.get("equity")
        if equity is None or safe_float(equity, 0.0) <= 0:
            report["status"] = "fail_closed"
            report["actions"] = []  # 无法确认权益时清空动作指令，绝不放行
        elif isinstance(decision_error, dict) or report["errors"]:
            report["status"] = "degraded"
        elif self._has_partial_dependency():
            report["status"] = "degraded"
        else:
            report["status"] = "ok"

        # 动作冲突消解审计信息（fail_closed 已清空动作，不回填审计）
        if (
            self._reconciliation_enabled
            and self._last_reconciliation is not None
            and report["status"] != "fail_closed"
        ):
            report["reconciliation"] = self._last_reconciliation

        # 决策置信度门控审计信息（fail_closed 已清空动作，不回填审计）
        if (
            self._reconciliation_enabled
            and self._last_confidence_gate is not None
            and report["status"] != "fail_closed"
        ):
            report["confidence_gate"] = self._last_confidence_gate

        # 成本意识调仓门控审计信息（fail_closed 已清空动作，不回填审计）
        if (
            self._cost_guard_enabled
            and self._last_cost_guard is not None
            and report["status"] != "fail_closed"
        ):
            report["cost_guard"] = self._last_cost_guard

        # 本周期时间尺度（slow/strategic 或 fast/tactical），供 Dashboard/溯源审计
        report["timescale"] = self._last_timescale

        self._apply_simulation_safety(report)

        # JSON 安全清洗 + 持久化 + 缓存
        report = self._sanitize(report)
        if self._learning_enabled:
            report["decision_memory"] = [dict(m) for m in self._decision_memory]
        # 已暂停策略集合（sorted list 保证 JSON 可序列化，跨重启续用）
        report["paused_strategies"] = sorted(self._paused_strategies)

        # 循环失败熔断：连续 fail_closed 且有 errors 时累计，超过阈值则自停
        has_errors = bool(report.get("errors"))
        is_fail_closed = report.get("status") == "fail_closed"
        if has_errors and is_fail_closed:
            self._cycle_failure_streak += 1
            if self._cycle_failure_streak >= self._cycle_failure_threshold:
                self._cycle_halted = True
                self._cycle_halt_reason = (
                    f"consecutive_cycle_failures:{self._cycle_failure_streak}"
                )
                logger.error(
                    f"[AGI] cycle circuit breaker tripped: "
                    f"{self._cycle_failure_streak} consecutive failures, "
                    f"threshold={self._cycle_failure_threshold}"
                )
        else:
            self._cycle_failure_streak = 0

        self._persist_state(report)
        await asyncio.to_thread(self._append_decision_lineage, report)  # 整份重写实测 126→236ms，不压事件循环
        self._last_report = copy.deepcopy(report)
        self._last_run_ts = time.monotonic()
        return report


    def _has_partial_dependency(self) -> bool:
        return (
            self.regime_engine is None
            or self.contribution_analyzer is None
            or self.capital_allocator is None
            or self.dynamic_allocator is None
        )


    def get_dashboard_snapshot(self) -> Dict[str, Any]:
        """Return a detached, JSON-safe snapshot for dashboard consumers."""
        report = self._last_report if isinstance(self._last_report, dict) else {}
        decision = _coerce_dict(report.get("decision"))
        projection = report.get("projection")
        allocation_plan = decision.get("allocation_plan")

        return {
            "projection": copy.deepcopy(projection) if isinstance(projection, dict) else {},
            "attribution": copy.deepcopy(report.get("attribution"))
            if isinstance(report.get("attribution"), dict) else {},
            "allocation_plan": (
                copy.deepcopy(allocation_plan) if isinstance(allocation_plan, dict) else {}
            ),
            "projection_accuracy": [
                {
                    "cycle": safe_int(item.get("cycle"), 0),
                    "projected": safe_finite(item.get("projected"), 0.0),
                    "actual": safe_finite(item.get("actual"), 0.0),
                    "bias_ratio": safe_finite(item.get("bias_ratio"), 1.0),
                    "regime": str(item.get("regime", "unknown")),
                }
                for item in self._projection_accuracy
                if isinstance(item, dict)
            ],
            "correction_factor_by_regime": {
                str(key): safe_finite(value, 1.0)
                for key, value in self._correction_factor_by_regime.items()
            },
            "correction_factor_by_regime_updated_cycle": {
                str(key): int(value)
                for key, value in self._correction_factor_by_regime_updated_cycle.items()
            },
        }

    # ─────────────────────────────────────────────────────────────
    # 1. 感知 Perceive
    # ─────────────────────────────────────────────────────────────
