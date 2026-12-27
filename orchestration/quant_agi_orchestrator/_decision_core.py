"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int

from risk.dynamic_allocator import MarketRegime


import copy
import inspect
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from risk.dynamic_allocator import MarketRegime
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict
from ._range_strategy import apply_range_bound_selection
from ._coordination import apply_coordination_to_decision, reconcile_plan_with_live_weights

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




class DecisionCoreMixin:
    """Auto-decomposed mixin."""

    async def _decide(self, perception: Dict[str, Any],
                      projection: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            return await self._decide_impl(perception, projection=projection)
        except Exception as exc:
            perception_fields = sorted(perception) if isinstance(perception, dict) else []
            contribution = _coerce_dict(perception.get("contribution")) if isinstance(perception, dict) else {}
            projection_available = bool(
                projection.get("available") if isinstance(projection, dict) else False
            )
            logger.bind(
                cycle=self._cycle_count,
                perception_fields=perception_fields,
                contribution_available=bool(contribution.get("available")),
                projection_available=projection_available,
                exception_type=type(exc).__name__,
            ).exception(
                "[AGI-Decide] unhandled decision failure; returning degraded decision"
            )
            return {
                "allocation_plan": None,
                "reallocation_suggestions": [],
                "market_regime": "unknown",
                "market_regime_subtype": "unknown",
                "market_regime_strength": 0.0,
                "market_regime_confidence": 0.0,
                "strategy_names": [],
                "strategy_metrics": {},
                "rationale": ["决策阶段异常，未生成资金分配计划"],
                "fail_closed": True,
                "error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
            }


    async def _decide_impl(self, perception: Dict[str, Any],
                           projection: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        equity = perception.get("equity")
        total_capital = perception.get("total_capital")
        contrib = _coerce_dict(perception.get("contribution"))

        strategies = self._get_deployable_strategy_names(contrib)

        market_regime = perception.get("market_regime") or {}
        regime_str = market_regime.get("regime")
        allocator_regime = _map_regime(regime_str)

        decision: Dict[str, Any] = {
            "allocation_plan": None,
            "reallocation_suggestions": [],
            "market_regime": str(regime_str or "unknown"),
            "market_regime_subtype": str(market_regime.get("subtype") or "unknown"),
            "market_regime_strength": safe_float(market_regime.get("strength"), 0.0),
            "market_regime_confidence": safe_float(market_regime.get("confidence"), 0.0),
            "strategy_names": list(strategies),
            "strategy_metrics": {},
            "rationale": [],
            "capital_utilization": copy.deepcopy(perception.get("capital_utilization") or {}),
        }
        rationale: List[str] = decision["rationale"]

        # 震荡市策略选择：把感知阶段排序选出的震荡策略带入决策（审计字段 + 理由）
        apply_range_bound_selection(decision, perception, rationale)

        # fail-closed：无法确认权益（None 或 <=0）→ 保守空计划，不调用分配器
        if equity is None or safe_float(equity, 0.0) <= 0:
            logger.warning("[AGI-Decide] equity unavailable/non-positive; fail-closed, no allocation plan")
            rationale.append("权益不可用或非正，fail-closed 中止分配")
            decision["allocation_plan"] = {
                "timestamp": datetime.now().isoformat(),
                "total_capital": safe_float(total_capital, 0.0),
                "total_equity": safe_float(equity, 0.0) if equity is not None else 0.0,
                "warnings": ["equity unavailable or non-positive; allocation aborted (fail-closed)"],
                "strategy_allocations": {},
            }
            apply_coordination_to_decision(self, decision, perception, rationale)
            return decision

        # 贡献归因 → 资金重分配建议
        if self.contribution_analyzer is not None:
            try:
                sugg = getattr(self.contribution_analyzer, "get_capital_reallocation_suggestions", None)
                if callable(sugg):
                    raw = sugg(snapshot=getattr(self, "_last_snapshot", None))
                    if isinstance(raw, list):
                        decision["reallocation_suggestions"] = [
                            dict(s) for s in raw if isinstance(s, dict)
                        ]
                    logger.info(
                        f"[AGI-Decide] {len(decision['reallocation_suggestions'])} reallocation suggestions"
                    )
                    if decision["reallocation_suggestions"]:
                        rationale.append(
                            f"贡献归因生成 {len(decision['reallocation_suggestions'])} 条资金重分配建议"
                        )
            except Exception as e:
                logger.warning(f"[AGI-Decide] reallocation suggestions failed (degraded): {e}")

        # 动态分配计划
        if self.dynamic_allocator is not None:
            try:
                compute = getattr(self.dynamic_allocator, "compute_allocation_plan", None)
                if callable(compute):
                    metrics = build_strategy_metrics(contrib)
                    # 推算结果注入 strategy_metrics（供 DynamicAllocator 优先级评分参考）
                    if self._pnl_projection_enabled and projection and projection.get("available"):
                        # 全局 bear_case fail-closed 阈值（相对权益的亏损比例）
                        _bear_threshold_abs = -abs(
                            safe_float(self._projection_fail_closed_loss, 0.05)
                        ) * safe_float(equity, 0.0)
                        for _n, _sp in (projection.get("per_strategy") or {}).items():
                            if _n in metrics:
                                metrics[_n]["projected_pnl_per_cycle"] = _sp["corrected_expect"]
                                metrics[_n]["projection_confidence"] = _sp["confidence"]
                                # bear_case 场景 horizon 注入（供 allocator 评估下行风险）
                                _bc_h = safe_float(_sp.get("bear_case_horizon"), 0.0)
                                metrics[_n]["bear_case_horizon"] = _bc_h
                                # per-strategy bear_case fail-closed：悲观场景下预期亏损超过阈值 → 标记
                                metrics[_n]["bear_case_fail_closed"] = bool(
                                    _bc_h < _bear_threshold_abs
                                )
                    current_weights = self._current_weights(strategies)
                    used_margin = self._used_margin_by_strategy()

                    result = compute(
                        total_capital=safe_float(total_capital, safe_float(equity, 0.0)),
                        total_equity=safe_float(equity, 0.0),
                        strategy_names=list(strategies),
                        strategy_metrics=metrics,
                        market_regime=allocator_regime,
                        current_weights=current_weights,
                        used_margin_by_strategy=used_margin,
                        persist_last_plan=False,
                    )
                    if inspect.isawaitable(result):
                        plan = await result
                    else:
                        plan = result

                    decision["allocation_plan"] = self._plan_to_dict(plan)
                    # r279: 统一 plan 与实际部署权重口径（冷启动策略按实时权重观测纳入）
                    if isinstance(decision["allocation_plan"], dict):
                        reconcile_names = list(strategies)
                        view = _coerce_dict(perception.get("orchestration_view"))
                        enabled = view.get("enabled_strategies")
                        if view.get("enabled_available") and isinstance(enabled, list):
                            reconcile_names = [
                                str(n) for n in enabled if str(n).strip()]
                        reconcile_plan_with_live_weights(
                            decision["allocation_plan"], reconcile_names, perception, rationale)
                    decision["strategy_metrics"] = metrics
                    # strength 入分配：低强度 regime 信号时标注分配建议低置信度（不改权重，仅告警）
                    strength = safe_float(market_regime.get("strength"), 0.0)
                    if strength < self.regime_strength_low_threshold and isinstance(decision["allocation_plan"], dict):
                        warnings = decision["allocation_plan"].setdefault("warnings", [])
                        warnings.append(
                            f"low regime strength {strength:.2f} (< {self.regime_strength_low_threshold:.2f}); "
                            "allocation suggestion is low-confidence"
                        )
                    logger.info(f"[AGI-Decide] allocation plan computed for {len(strategies)} strategies")
                    rationale.append(
                        f"动态分配器为 {len(strategies)} 个策略生成资金配置计划"
                        f"(regime={allocator_regime.value})"
                    )
                else:
                    logger.debug("[AGI-Decide] dynamic_allocator lacks compute_allocation_plan; skipping")
            except Exception as e:
                logger.warning(f"[AGI-Decide] allocation plan failed (degraded): {e}")
                decision["allocation_plan"] = None
        else:
            logger.debug("[AGI-Decide] no dynamic_allocator; skipping")

        apply_coordination_to_decision(self, decision, perception, rationale)
        return decision


    def _current_weights(self, strategy_names: List[str]) -> Dict[str, float]:
        weights: Dict[str, float] = {}
        try:
            getter = getattr(self.dynamic_allocator, "get_strategy_allocations", None)
            if callable(getter):
                allocs = getter()
                if isinstance(allocs, dict):
                    for name, info in allocs.items():
                        if isinstance(info, dict) and str(name) in strategy_names:
                            weights[str(name)] = safe_float(info.get("target_weight"), 0.0)
        except Exception as e:
            logger.debug(f"[AGI-Decide] current weights query failed: {e}")

        if not weights and self.capital_allocator is not None:
            try:
                gsa = getattr(self.capital_allocator, "get_strategy_allocation", None)
                if callable(gsa):
                    for name in strategy_names:
                        weights[str(name)] = safe_float(gsa(name), 0.0)
            except Exception as e:
                logger.debug(f"[AGI-Decide] capital allocation fallback failed: {e}")
        return weights


    def _used_margin_by_strategy(self) -> Dict[str, float]:
        used: Dict[str, float] = {}
        try:
            getter = getattr(self.dynamic_allocator, "get_strategy_allocations", None)
            if callable(getter):
                allocs = getter()
                if isinstance(allocs, dict):
                    for name, info in allocs.items():
                        if isinstance(info, dict):
                            used[str(name)] = safe_float(info.get("used_margin"), 0.0)
        except Exception as e:
            logger.debug(f"[AGI-Decide] used margin query failed: {e}")
        return used


    def _enabled_strategy_names_from_config(self) -> List[str]:
        strategies = self.config.get("strategies") or {}
        names: List[str] = []
        if isinstance(strategies, dict):
            for name, sec in strategies.items():
                if isinstance(sec, dict) and sec.get("enabled", True):
                    names.append(str(name))
        return names


    def _get_deployable_strategy_names(self, contribution: Dict[str, Any]) -> List[str]:
        """Return runtime-deployable strategies, falling back only when unavailable.

        Strategy configuration also contains filters and enhancers that are not
        capital-owning strategies. Once Scheduler injects StrategyManager's
        runtime view, an empty view is authoritative and deliberately produces
        no allocation candidates during fail-closed startup.
        """
        provider = self._deployable_strategy_names_provider
        if callable(provider):
            try:
                raw_names = provider()
            except Exception as exc:
                logger.warning(
                    "[AGI-Decide] deployable strategy provider failed; "
                    "using an empty allocation universe: {}",
                    exc,
                )
                return []
            if not isinstance(raw_names, (list, tuple, set)):
                logger.warning(
                    "[AGI-Decide] deployable strategy provider returned an invalid "
                    "universe; using an empty allocation universe"
                )
                return []
            deployable = {
                str(name).strip()
                for name in raw_names
                if str(name).strip()
            }
            contribution_names = [
                str(name) for name in _coerce_dict(contribution.get("strategies")).keys()
                if str(name) in deployable
            ]
            return contribution_names or sorted(deployable)

        strategies = list(_coerce_dict(contribution.get("strategies")).keys())
        return strategies or self._enabled_strategy_names_from_config()

    @staticmethod

    @staticmethod
    def _plan_to_dict(plan: Any) -> Optional[Dict[str, Any]]:
        if plan is None:
            return None
        if isinstance(plan, dict):
            return copy.deepcopy(plan)
        to_dict = getattr(plan, "to_dict", None)
        if callable(to_dict):
            try:
                d = to_dict()
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return None

    # ─────────────────────────────────────────────────────────────
    # 4. 执行 Act（只产出动作指令，不直接下单）
    # ─────────────────────────────────────────────────────────────


    def _is_slow_cycle(self) -> bool:
        """判断本周期是否为慢尺度（strategic）决策周期。

        未启用时间尺度分层时返回 True（每个周期都执行全部决策，向后兼容）。
        启用后：仅当 cycle_count 为 slow_cycle_interval 的整数倍时执行慢尺度决策。
        """
        if not self._timescale_enabled:
            return True
        return self._cycle_count % self._slow_cycle_interval == 0


