"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int


import copy
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from risk.dynamic_allocator import MarketRegime
from utils.atomic_writer import atomic_write_json
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict
from ._proxy_feedback import build_proxy_feedback
from ._r292_action_start_closure import annotate_pending_execution, summarize_cycle_closure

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

class LifecycleReflectionMixin:
    """Auto-decomposed mixin."""

    def _reflect(self, report: Dict[str, Any], perception: Dict[str, Any],
                 alerts: List[Dict[str, Any]]) -> None:
        # r279: 低成交期代理反馈（感知阶段已挂载则复用，否则按上周期状态补算）
        proxy = perception.get("proxy_feedback")
        if not isinstance(proxy, dict):
            proxy = build_proxy_feedback(
                perception,
                self._last_report if isinstance(getattr(self, "_last_report", None), dict) else {},
                last_execution_result=getattr(self, "_last_execution_result", None),
                prev_alert_types=getattr(self, "_prev_alert_types", None),
                cur_alert_types=getattr(self, "_last_alert_types", None),
                prev_util_gap=getattr(self, "_last_utilization_gap", None),
                prev_projection_accuracy=getattr(self, "_last_projection_accuracy", None),
            )
        report["reflection"]["proxy_feedback"] = copy.deepcopy(proxy)
        # 动作效果闭环：记录评估摘要，并为本周期新动作登记效果基线
        report["efficacy"] = copy.deepcopy(perception.get("efficacy") or {})
        if report.get("actions"):
            self._efficacy_register(
                report["actions"], perception, int(report.get("cycle") or 0),
                str(report.get("decision_id") or ""),
            )

        contrib = _coerce_dict(perception.get("contribution"))
        health = safe_float(contrib.get("overall_health_score"), 0.0)
        total_trades = safe_int(contrib.get("total_trades"), 0)
        # 区分「数据不足」与「健康度差」：成交数低于最小样本量时不得评估健康度。
        # overall_health_score 在无 active contribs 时返回 0.0，若直接套等级会
        # 把「样本不足」误判为「健康度 F」，进而在顶层联动里反复触发 health_degraded。
        if total_trades < self.min_health_sample:
            grade = "N/A"
        else:
            grade = _health_grade_for(health)

        # 跨周期时序：健康度趋势（仅样本充足时才有意义，±2 分为滞回带）
        health_trend = "stable"
        if total_trades >= self.min_health_sample:
            if self._last_health_score is not None:
                delta = health - self._last_health_score
                if delta >= 2.0:
                    health_trend = "improving"
                elif delta <= -2.0:
                    health_trend = "declining"
            self._last_health_score = health

        report["reflection"]["health_score"] = health
        report["reflection"]["health_grade"] = grade
        report["reflection"]["health_trend"] = health_trend
        report["reflection"]["alerts_count"] = len(alerts)
        report["reflection"]["cycle_summary"] = (
            f"cycle={report['cycle']} health={grade}({health:.0f}) trend={health_trend} "
            f"trades={total_trades} alerts={len(alerts)}"
        )
        logger.info(
            f"[AGI-Reflect] health={health:.0f} grade={grade} trend={health_trend} "
            f"trades={total_trades} alerts={len(alerts)}"
        )
        cur_total_pnl = safe_float(contrib.get("total_pnl"), 0.0)

        # 跨周期学习记忆：记录本周期决策结果（供后续周期自适应微调落袋阈值）
        if self._learning_enabled:
            # cycle_pnl = 本周期相对上周期的 closed-PnL 增量（而非累计值），
            # 使 _decision_quality_score 能区分单周期决策的盈亏；
            # 首周期无上期基线时记 0（中性，既非盈也非亏）。
            if (self._last_decision_total_pnl is not None
                    and self._decision_quality_use_cycle_pnl):
                cycle_pnl = cur_total_pnl - self._last_decision_total_pnl
            else:
                cycle_pnl = 0.0
            self._last_decision_total_pnl = cur_total_pnl
            self._decision_memory.append({
                "cycle": report.get("cycle"),
                "health_score": health,
                "total_pnl": cur_total_pnl,
                "cycle_pnl": cycle_pnl,
                "equity": safe_float(perception.get("equity"), 0.0),
                "regime": (perception.get("market_regime") or {}).get("regime"),
            })

        # 自适应风险偏好：记录本周期权益轨迹（供下一周期风险偏好计算）
        self._equity_window.append(safe_float(perception.get("equity"), 0.0))
        health_measurable = total_trades >= self.min_health_sample
        base_appetite = self._risk_appetite()
        regime_for_quality = (perception.get("market_regime") or {}).get("regime")
        base_quality = self._decision_quality_score(regime_for_quality)
        proxy_score = proxy.get("score") if proxy.get("available") else None
        score_source = "health" if health_measurable else "neutral"
        if (not health_measurable) and proxy_score is not None:
            # r279: 健康度不可测时由代理反馈温和驱动决策质量/风险偏好（有界，不激进）
            proxy_quality = max(0.2, min(0.8, 0.5 + (safe_float(proxy_score, 0.5) - 0.5) * 0.6))
            if abs(base_quality - 0.5) < 1e-9:
                decision_quality = proxy_quality
            else:
                decision_quality = round(0.5 * base_quality + 0.5 * proxy_quality, 4)
            proxy_appetite = max(0.4, min(0.6, 0.5 + (safe_float(proxy_score, 0.5) - 0.5) * 0.2))
            risk_appetite = max(0.0, min(1.0, 0.5 * base_appetite + 0.5 * proxy_appetite))
            score_source = "proxy"
        else:
            decision_quality = base_quality
            risk_appetite = base_appetite
        report["reflection"]["risk_appetite"] = risk_appetite
        report["reflection"]["decision_quality"] = decision_quality
        report["reflection"]["score_source"] = score_source
        report["reflection"]["health_measurable"] = health_measurable

        # 开单时机校准：更新市场状态持续周期（供下一周期进攻的趋势确认判断）
        regime = (perception.get("market_regime") or {}).get("regime")
        if regime == self._trend_confirmed_regime:
            self._trend_confirmed_streak += 1
        else:
            self._trend_confirmed_regime = regime
            self._trend_confirmed_streak = 1

        # 决策执行结果反馈：记录上一周期动作的执行结果（供 Dashboard/溯源审计）
        report["reflection"]["execution_result"] = (
            copy.deepcopy(self._last_execution_result)
            if self._last_execution_result is not None else None
        )

        # 推算准确度追踪（闭环：实际 vs 上次推算），用于校准未来推算
        if self._pnl_projection_enabled and self._last_projection is not None:
            try:
                accuracy = self._track_projection_accuracy(perception)
                report["reflection"]["projection_accuracy"] = accuracy
                self._last_projection_accuracy = accuracy
            except Exception as e:
                logger.warning(f"[AGI-Reflect] projection accuracy failed: {e}")
        # 本周期推算结果保存为下一周期准确度追踪基线
        self._last_projection = report.get("projection") or None
        if self._pnl_projection_enabled:
            self._queue_projection_settlement(self._last_projection, cur_total_pnl)
        # r279: 记录本周期告警类型与利用率 gap，供下一周期代理反馈计算消除/收敛率
        self._prev_alert_types = set(getattr(self, "_last_alert_types", None) or set())
        self._last_alert_types = {
            str(a.get("type")) for a in (alerts or [])
            if isinstance(a, dict) and a.get("type")
        }
        util = _coerce_dict(perception.get("capital_utilization"))
        if util and util.get("available") is not False:
            gap_raw = util.get("utilization_gap")
            if gap_raw is None:
                gap_raw = safe_float(util.get("current_utilization"), 0.0) - safe_float(
                    util.get("dynamic_target"), 0.0)
            self._last_utilization_gap = abs(safe_float(gap_raw, 0.0))

    # ─────────────────────────────────────────────────────────────
    # 持久化与 JSON 安全清洗
    # ─────────────────────────────────────────────────────────────


    def _persist_state(self, report: Dict[str, Any]) -> None:
        """持久化闭环状态到 data/agi_orchestrator_state.json（atomic write，fail-closed）。"""
        try:
            state = dict(report)
            # 学习型状态（跨重启续用）：进攻归因/观察期冷却/利润峰值/健康度时序/突变冷却
            state["learning_state"] = self._serialize_learning_state()
            if atomic_write_json(self.state_path, state, default=str):
                logger.debug(f"[AGI-Reflect] state persisted to {self.state_path}")
            else:
                logger.error(f"[AGI-Reflect] state persist failed (fail-closed): {self.state_path}")
        except Exception as e:
            logger.error(f"[AGI-Reflect] state persist failed (fail-closed): {e}")


    def _sanitize(self, obj: Any) -> Any:
        """递归清洗，保证 json.dumps 无 NaN/Infinity，且不污染调用方数据结构。"""
        if obj is None:
            return None
        if isinstance(obj, bool):
            return obj
        if isinstance(obj, int):
            return int(obj)
        if isinstance(obj, float):
            return safe_finite(obj, 0.0)
        if isinstance(obj, str):
            return obj
        if isinstance(obj, dict):
            return {str(k): self._sanitize(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._sanitize(v) for v in obj]
        # 兜底：numpy 数值 / 枚举 / datetime 等
        try:
            return safe_finite(float(obj), 0.0)
        except (TypeError, ValueError):
            return str(obj)


    def get_last_report(self) -> Optional[Dict[str, Any]]:
        """返回最近一次闭环报告的副本（供外部观测，不暴露内部引用）。"""
        if self._last_report is None:
            return None
        return copy.deepcopy(self._last_report)


    def get_bear_case_open_block_reason(self, strategy_name: str) -> Optional[str]:
        """Return the latest AGI reason that makes a new opening unsafe."""
        provider = self._opening_readiness_provider
        if callable(provider):
            try:
                readiness = provider()
            except Exception as exc:
                logger.warning("[AGI-Open] readiness provider failed: {}", exc)
                return "opening_readiness_unavailable"
            if not isinstance(readiness, dict):
                return "opening_readiness_unavailable"
            hard_block_reason = str(readiness.get("hard_block_reason") or "").strip()
            if hard_block_reason:
                return f"execution_unavailable:{hard_block_reason}"

        if not self._pnl_projection_enabled or not strategy_name:
            return None

        report = self._last_report
        if not isinstance(report, dict):
            return None
        projection = report.get("projection")
        if not isinstance(projection, dict) or not projection.get("available"):
            return None
        per_strategy = projection.get("per_strategy")
        if not isinstance(per_strategy, dict):
            return None
        strategy_projection = per_strategy.get(str(strategy_name))
        if not isinstance(strategy_projection, dict):
            return None

        perception = report.get("perception")
        equity = safe_float(
            perception.get("equity"), 0.0
        ) if isinstance(perception, dict) else 0.0
        if equity <= 0:
            return None

        bear_case_horizon = safe_float(
            strategy_projection.get("bear_case_horizon"), 0.0
        )
        threshold = -abs(safe_float(self._projection_fail_closed_loss, 0.05)) * equity
        if bear_case_horizon < threshold:
            return (
                f"bear_case_horizon={bear_case_horizon:.8g} "
                f"below_threshold={threshold:.8g}"
            )
        return None


    def _apply_simulation_safety(self, report: Dict[str, Any]) -> None:
        """Attach paper-sandbox-only risk simulations without creating executable actions."""
        if not self._simulation_safety_enabled:
            return

        if report.get("status") == "fail_closed":
            self._simulation_fail_closed_streak += 1
        else:
            self._simulation_fail_closed_streak = 0

        if (
            self._simulation_fail_closed_streak >= self._simulation_fail_closed_threshold
            and not self._simulation_kill_switch_enabled
        ):
            self._simulation_kill_switch_enabled = True
            self._simulation_kill_switch_reason = (
                "consecutive_agi_fail_closed:"
                f"{self._simulation_fail_closed_streak}"
            )
            logger.warning(
                "[AGI-Simulation] simulated Kill Switch threshold reached "
                f"(streak={self._simulation_fail_closed_streak})"
            )

        simulated_reductions = []
        perception = report.get("perception")
        projection = report.get("projection")
        equity = (
            safe_float(perception.get("equity"), 0.0)
            if isinstance(perception, dict) else 0.0
        )
        if (
            report.get("status") != "fail_closed"
            and equity > 0
            and isinstance(projection, dict)
            and projection.get("available")
        ):
            threshold = (
                -abs(self._projection_fail_closed_loss) * equity
            )
            per_strategy = projection.get("per_strategy")
            if isinstance(per_strategy, dict):
                for strategy, metrics in per_strategy.items():
                    if not isinstance(metrics, dict):
                        continue
                    bear_case_horizon = safe_float(
                        metrics.get("bear_case_horizon"), 0.0
                    )
                    if bear_case_horizon >= threshold:
                        continue
                    simulated_reductions.append({
                        "type": "simulated_bear_case_reduction",
                        "strategy": str(strategy),
                        "reduce_ratio": self._simulation_bear_case_reduce_ratio,
                        "bear_case_horizon": bear_case_horizon,
                        "simulated_bear_case_horizon_after_reduction": (
                            bear_case_horizon
                            * (1.0 - self._simulation_bear_case_reduce_ratio)
                        ),
                        "simulation_assumption": "linear_exposure_scaling",
                        "threshold": threshold,
                        "reason": "bear_case_projection_below_loss_threshold",
                        "simulation_only": True,
                        "execution_applied": False,
                    })

        report["simulation_actions"] = simulated_reductions
        report["simulation_safety"] = {
            "enabled": True,
            "mode": "paper_sandbox",
            "state_scope": "process",
            "fail_closed_streak": self._simulation_fail_closed_streak,
            "fail_closed_threshold": self._simulation_fail_closed_threshold,
            "simulated_kill_switch": {
                "enabled": self._simulation_kill_switch_enabled,
                "would_block_new_openings": self._simulation_kill_switch_enabled,
                "reason": self._simulation_kill_switch_reason,
                "execution_applied": False,
            },
            "execution_applied": False,
        }


    def reset_simulated_kill_switch(self) -> None:
        """Reset the in-memory simulation latch; never changes the production Kill Switch."""
        self._simulation_kill_switch_enabled = False
        self._simulation_kill_switch_reason = ""
        self._simulation_fail_closed_streak = 0


    def reset_cycle_circuit_breaker(self) -> None:
        """Reset the cycle failure circuit breaker after operator intervention."""
        self._cycle_halted = False
        self._cycle_halt_reason = ""
        self._cycle_failure_streak = 0
        logger.info("[AGI] cycle circuit breaker manually reset")


    def get_decision_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        """返回最近决策溯源历史（深拷贝，最新在前），供 Dashboard 回溯决策依据链。"""
        items = list(self._decision_lineage)
        limit = max(1, min(1000, int(limit)))
        return [copy.deepcopy(x) for x in reversed(items[-limit:])]


    def get_risk_appetite(self) -> float:
        """返回当前自适应风险偏好 [0,1]（供外部观测/联动用）。"""
        return self._risk_appetite()


    def report_execution_result(self, result: Dict[str, Any]) -> None:
        """接收上一周期动作的执行结果（由 scheduler 在 route 后回调）。

        形成「决策→执行→反馈」闭环：本周期诊断可感知上一周期动作是否被
        deployed/queued/rejected（如被 Kill Switch 拒绝），据此收敛进攻。
        """
        if not isinstance(result, dict):
            return
        action_results = []
        raw_actions = result.get("action_results")
        if isinstance(raw_actions, list):
            for item in raw_actions[-100:]:
                if not isinstance(item, dict):
                    continue
                action_results.append({
                    "trace_id": str(item.get("trace_id") or ""),
                    "type": str(item.get("type") or "unknown"),
                    "status": str(item.get("status") or "unknown"),
                    "reason": str(item.get("reason") or item.get("previous_status") or "")[:200],
                    "result": {
                        key: self._sanitize(item["result"][key])
                        for key in ("deployed", "status", "reason", "detail")
                        if isinstance(item.get("result"), dict) and key in item["result"]
                    },
                })

        self._last_execution_result = {
            "queued": safe_int(result.get("queued"), 0),
            "deployed": safe_int(result.get("deployed"), 0),
            "rejected": safe_int(result.get("rejected"), 0),
            "notified": safe_int(result.get("notified"), 0),
            "skipped": safe_int(result.get("skipped"), 0),
            "action_results": action_results,
        }
        pending, _ = self._efficacy_state()
        annotate_pending_execution(pending, result.get("decision_id"), action_results)
        self._last_execution_result["closure"] = summarize_cycle_closure(
            (self._last_report or {}).get("actions"), self._last_execution_result
        )
        memory_item = {
            "cycle": safe_int(result.get("cycle"), 0),
            "decision_id": str(result.get("decision_id") or ""),
            "timestamp": datetime.now().isoformat(),
            "result": copy.deepcopy(self._last_execution_result),
            "closure": copy.deepcopy(self._last_execution_result["closure"]),
        }
        self._execution_memory.append(memory_item)
        if self._last_report is not None:
            self._last_report.setdefault("reflection", {})["execution_result"] = copy.deepcopy(
                self._last_execution_result
            )
            self._persist_state(self._last_report)


    def get_execution_result(self) -> Optional[Dict[str, Any]]:
        """返回上一周期动作执行结果（深拷贝，供 Dashboard 观测）。"""
        if self._last_execution_result is None:
            return None
        return copy.deepcopy(self._last_execution_result)


    def get_execution_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Return recent per-cycle execution feedback, newest first."""
        limit = max(1, min(50, int(limit)))
        return [copy.deepcopy(item) for item in list(self._execution_memory)[-limit:][::-1]]

