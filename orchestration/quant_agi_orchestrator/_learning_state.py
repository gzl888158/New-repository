"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
import json
import os
from collections import deque
from typing import Any, Dict, List, Optional

from loguru import logger

from kernel.external_trade_flow import NON_ENGINE_STRATEGIES
from risk.dynamic_allocator import MarketRegime
from utils.atomic_writer import atomic_write_json
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict


def _sanitize_learning_state(ls: Dict[str, Any]) -> int:
    """r286: 丢弃占位策略键并返回状态口径版本。"""
    for k, v in list(ls.items()):
        if isinstance(v, dict):
            ls[k] = {kk: vv for kk, vv in v.items() if str(kk).strip().lower() not in NON_ENGINE_STRATEGIES}
    return safe_int(ls.get("strategy_scope_version"), 0)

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


class LearningStateMixin:
    """Auto-decomposed mixin."""

    def _load_learning_state(self) -> None:
        """从 state 文件恢复学习型状态（进攻归因基线 / 观察期冷却 / 止损止盈冷却 /
        利润峰值 / 健康度时序 / 突变冷却），使「从自身决策结果中学习」跨重启续用，
        不因重启失忆——尤其止损/止盈后冷却期跨重启保留，防止「刚亏就加」因重启而失效。"""
        try:
            if not os.path.exists(self.state_path):
                return
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            ls = state.get("learning_state")
            if not isinstance(ls, dict):
                return
            scope_version = _sanitize_learning_state(ls)
            self._cycle_count = max(self._cycle_count, safe_int(ls.get("cycle_count", state.get("cycle")), 0))
            self._offensive_attribution = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("offensive_attribution") or {}).items()
            }
            self._last_offensive_cycle = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("last_offensive_cycle") or {}).items()
            }
            self._param_adapt_last_cycle = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("param_adapt_last_cycle") or {}).items()
            }
            self._offensive_stop_loss_cooldown = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_stop_loss_cooldown") or {}).items()
            }
            self._offensive_profit_take_cooldown = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_profit_take_cooldown") or {}).items()
            }
            self._offensive_attribution_cycle = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_attribution_cycle") or {}).items()
            }
            self._offensive_consecutive = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_consecutive") or {}).items()
            }
            self._offensive_feedback_score = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("offensive_feedback_score") or {}).items()
            }
            self._offensive_rl_wins = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_rl_wins") or {}).items()
            }
            self._offensive_rl_losses = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_rl_losses") or {}).items()
            }
            self._offensive_rl_win_sum = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("offensive_rl_win_sum") or {}).items()
            }
            self._offensive_rl_loss_sum = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("offensive_rl_loss_sum") or {}).items()
            }
            self._offensive_streak_wins = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_streak_wins") or {}).items()
            }
            self._offensive_streak_losses = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("offensive_streak_losses") or {}).items()
            }
            self._offensive_entry_prices = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("offensive_entry_prices") or {}).items()
            }
            # 动作效果闭环恢复：pending/history 跨重启续用，避免重启清空评估窗口
            pending_dq, history_dq = self._efficacy_state()
            pending_dq.clear()
            history_dq.clear()
            for item in ls.get("efficacy_pending") or []:
                if isinstance(item, dict) and "due_cycle" in item and "metric" in item:
                    pending_dq.append(item)
            # r283: 迁移/归档 r277 前遗留样本（通知类动作、0→0 健康度零信号样本）
            archived_legacy = 0
            for item in ls.get("efficacy_history") or []:
                if not isinstance(item, dict) or "verdict" not in item:
                    continue
                legacy_type = str(item.get("action_type") or "")
                legacy_metric = str(item.get("metric") or "")
                if legacy_type in ("alert_action", "allocation_recommendation"):
                    archived_legacy += 1
                    continue
                if (legacy_metric in ("strategy_health", "portfolio_health")
                        and item.get("verdict") == "unchanged"
                        and abs(safe_float(item.get("baseline"), 0.0)) <= 1e-12
                        and abs(safe_float(item.get("current"), 0.0)) <= 1e-12):
                    archived_legacy += 1
                    continue
                history_dq.append(item)
            self._efficacy_legacy_archived_count = archived_legacy
            # 进攻序列学习历史恢复（sequence_learning）：跨重启续用
            for k, v in (ls.get("offensive_sequence_history") or {}).items():
                if isinstance(v, list):
                    self._offensive_sequence_history[str(k)] = deque(
                        [int(safe_float(x, 0.0)) for x in v],
                        maxlen=self._offensive_sequence_ngram,
                    )
            # 进攻质量分数快照恢复（offense_quality_score）：跨重启续用
            self._offensive_quality_score_snapshot = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("offense_quality_score") or {}).items()
            }
            # 恢复决策质量单周期增量基线（无则保持 None，首周期 cycle_pnl=0）
            _ldtp = ls.get("last_decision_total_pnl") if scope_version >= 2 else None
            if _ldtp is not None:
                _val = safe_float(_ldtp, None)
                # safe_finite 仅接受有限数值，NaN/Inf 回退 None
                self._last_decision_total_pnl = safe_finite(_val, None) if _val is not None else None
            self._strategy_pnl_peak = {
                str(k): safe_float(v, 0.0)
                for k, v in (ls.get("strategy_pnl_peak") or {}).items()
            }
            self._give_back_peak_last_decay_cycle = {
                str(k): int(safe_float(v, 0.0))
                for k, v in (ls.get("give_back_peak_last_decay_cycle") or {}).items()
            }
            for k, v in (ls.get("strategy_health_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_health_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._health_trend_window,
                    )
            for k, v in (ls.get("strategy_win_rate_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_win_rate_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._win_rate_trend_window,
                    )
            for k, v in (ls.get("strategy_sharpe_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_sharpe_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._sharpe_trend_window,
                    )
            for k, v in (ls.get("strategy_profit_factor_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_profit_factor_history[str(k)] = deque(
                        [safe_float(x, 1.0) for x in v],
                        maxlen=self._profit_factor_trend_window,
                    )
            for k, v in (ls.get("strategy_max_drawdown_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_max_drawdown_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._max_drawdown_trend_window,
                    )
            for k, v in (ls.get("strategy_drawdown_duration_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_drawdown_duration_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._drawdown_duration_trend_window,
                    )
            for k, v in (ls.get("strategy_capital_return_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_capital_return_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._capital_return_trend_window,
                    )
            for k, v in (ls.get("strategy_volatility_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_volatility_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._volatility_trend_window,
                    )
            for k, v in (ls.get("strategy_pnl_momentum_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_pnl_momentum_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._pnl_momentum_trend_window,
                    )
            for k, v in (ls.get("strategy_pnl_per_trade_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_pnl_per_trade_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._pnl_per_trade_trend_window,
                    )
            for k, v in (ls.get("strategy_delta_pnl_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_delta_pnl_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._delta_pnl_trend_window,
                    )
            for k, v in (ls.get("strategy_unrealized_loss_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_unrealized_loss_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._unrealized_loss_trend_window,
                    )
            for k, v in (ls.get("strategy_unrealized_profit_ratio_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_unrealized_profit_ratio_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._unrealized_profit_ratio_trend_window,
                    )
            for k, v in (ls.get("strategy_fee_ratio_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_fee_ratio_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._strategy_fee_ratio_trend_window,
                    )
            for k, v in (ls.get("strategy_funding_cost_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_funding_cost_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._funding_cost_trend_window,
                    )
            for k, v in (ls.get("strategy_execution_cost_history") or {}).items():
                if isinstance(v, list):
                    self._strategy_execution_cost_history[str(k)] = deque(
                        [safe_float(x, 0.0) for x in v],
                        maxlen=self._execution_cost_trend_window,
                    )
            rs = ls.get("last_regime_shift_cycle")
            rs_value = int(safe_float(rs, 0.0)) if rs is not None else None
            current_cycle = int(getattr(self, "_cycle_count", 0) or 0)
            if rs_value is None:
                self._last_regime_shift_cycle = None
            elif current_cycle > 0 and rs_value > current_cycle:
                # Persisted learning state may come from a later run / future snapshot;
                # keep the stored value when we do not yet know the live cycle counter.
                self._last_regime_shift_cycle = None
            else:
                self._last_regime_shift_cycle = rs_value
            dh = ls.get("drawdown_history")
            if isinstance(dh, list):
                self._drawdown_history = deque(
                    [safe_float(x, 0.0) for x in dh],
                    maxlen=self._drawdown_accel_window,
                )
            ph = ls.get("portfolio_health_history")
            if isinstance(ph, list):
                self._portfolio_health_history = deque(
                    [safe_float(x, 0.0) for x in ph],
                    maxlen=self._portfolio_health_trend_window,
                )
            pch = ls.get("portfolio_concentration_history")
            if isinstance(pch, list):
                self._portfolio_concentration_history = deque(
                    [safe_float(x, 0.0) for x in pch],
                    maxlen=self._portfolio_concentration_trend_window,
                )
            pcorr = ls.get("portfolio_correlation_history")
            if isinstance(pcorr, list):
                self._portfolio_correlation_history = deque(
                    [safe_float(x, 0.0) for x in pcorr],
                    maxlen=self._portfolio_correlation_trend_window,
                )
            ptr = ls.get("portfolio_tail_risk_history")
            if isinstance(ptr, list):
                self._portfolio_tail_risk_history = deque(
                    [safe_float(x, 0.0) for x in ptr],
                    maxlen=self._portfolio_tail_risk_trend_window,
                )
            ppc = ls.get("portfolio_profit_concentration_history")
            if isinstance(ppc, list):
                self._portfolio_profit_concentration_history = deque(
                    [safe_float(x, 0.0) for x in ppc],
                    maxlen=self._profit_concentration_trend_window,
                )
            psy = ls.get("portfolio_synergy_history")
            if isinstance(psy, list):
                self._portfolio_synergy_history = deque(
                    [safe_float(x, 0.0) for x in psy],
                    maxlen=self._synergy_trend_window,
                )
            pef = ls.get("portfolio_efficiency_history")
            if isinstance(pef, list):
                self._portfolio_efficiency_history = deque(
                    [safe_float(x, 0.0) for x in pef],
                    maxlen=self._portfolio_efficiency_trend_window,
                )
            uh = ls.get("utilization_history")
            if isinstance(uh, list):
                self._utilization_history = deque(
                    [safe_float(x, 0.0) for x in uh],
                    maxlen=self._utilization_trend_window,
                )
            pa = ls.get("projection_accuracy")
            if isinstance(pa, list):
                self._projection_accuracy = deque(
                    [
                        {
                            "cycle": int(x.get("cycle", 0)) if isinstance(x, dict) else 0,
                            "projected": safe_float(x.get("projected"), 0.0) if isinstance(x, dict) else 0.0,
                            "actual": safe_float(x.get("actual"), 0.0) if isinstance(x, dict) else 0.0,
                            "bias_ratio": safe_float(x.get("bias_ratio"), 1.0) if isinstance(x, dict) else 1.0,
                            "regime": _canonical_projection_regime(
                                x.get("regime", "unknown") if isinstance(x, dict) else "unknown"
                            ),
                        }
                        for x in pa
                    ],
                    maxlen=self._projection_accuracy_window,
                )
            lp = ls.get("last_projection")
            state_version = safe_int(ls.get("projection_settlement_version"), 0)
            self._last_projection = (
                dict(lp) if state_version >= self._projection_settlement_version
                and isinstance(lp, dict) else None
            )
            pending_settlements = ls.get("pending_projection_settlements")
            if isinstance(pending_settlements, list):
                self._pending_projection_settlements = deque(
                    [
                        {
                            "forecast_cycle": safe_int(item.get("forecast_cycle"), 0),
                            "due_cycle": safe_int(item.get("due_cycle"), 0),
                            "projected_per_cycle": safe_float(item.get("projected_per_cycle"), 0.0),
                            "baseline_total_pnl": safe_float(item.get("baseline_total_pnl"), 0.0),
                            "regime": _canonical_projection_regime(item.get("regime")),
                        }
                        for item in pending_settlements
                        if isinstance(item, dict)
                    ][-self._projection_accuracy_window:],
                    maxlen=self._projection_accuracy_window,
                )
            cf = safe_float(ls.get("correction_factor"), 1.0)
            self._correction_factor = max(self._projection_min_correction,
                                          min(self._projection_max_correction, cf))
            # regime 分桶 correction 恢复
            cfbr = ls.get("correction_factor_by_regime")
            cfbr_updated = ls.get("correction_factor_by_regime_updated_cycle")
            if isinstance(cfbr, dict):
                normalized_corrections: Dict[str, List[float]] = {}
                for key, value in cfbr.items():
                    canonical_key = _canonical_projection_regime(key)
                    normalized_corrections.setdefault(canonical_key, []).append(
                        safe_float(value, 1.0)
                    )
                self._correction_factor_by_regime = {
                    key: max(
                        self._projection_min_correction,
                        min(
                            self._projection_max_correction,
                            sum(values) / len(values),
                        ),
                    )
                    for key, values in normalized_corrections.items()
                }
                if isinstance(cfbr_updated, dict):
                    normalized_updated_cycles: Dict[str, List[int]] = {}
                    for key, value in cfbr_updated.items():
                        canonical_key = _canonical_projection_regime(key)
                        normalized_updated_cycles.setdefault(canonical_key, []).append(
                            safe_int(value, -1)
                        )
                    self._correction_factor_by_regime_updated_cycle = {
                        key: max(cycles)
                        for key, cycles in normalized_updated_cycles.items()
                        if cycles and max(cycles) >= 0
                    }
                else:
                    # Legacy state can recover freshness from the retained accuracy samples.
                    recovered_update_cycles = {
                        regime: max(
                            (
                                safe_int(sample.get("cycle"), -1)
                                for sample in self._projection_accuracy
                                if _canonical_projection_regime(sample.get("regime")) == regime
                            ),
                            default=-1,
                        )
                        for regime in self._correction_factor_by_regime
                    }
                    self._correction_factor_by_regime_updated_cycle = {
                        regime: cycle
                        for regime, cycle in recovered_update_cycles.items()
                        if cycle >= 0
                    }
            execution_memory = ls.get("execution_memory")
            if isinstance(execution_memory, list):
                self._execution_memory = deque(
                    [item for item in execution_memory if isinstance(item, dict)][-50:],
                    maxlen=50,
                )
                if self._execution_memory:
                    self._last_execution_result = copy.deepcopy(
                        self._execution_memory[-1].get("result")
                    )
            sks = ls.get("simulation_kill_switch")
            if isinstance(sks, dict) and sks.get("enabled"):
                self._simulation_kill_switch_enabled = True
                self._simulation_kill_switch_reason = str(sks.get("reason", "persisted_from_previous_session"))
                self._simulation_fail_closed_streak = safe_int(sks.get("fail_closed_streak"), 0)
                logger.warning(
                    f"[AGI-Simulation] simulated Kill Switch restored from persistence: "
                    f"reason={self._simulation_kill_switch_reason}, streak={self._simulation_fail_closed_streak}"
                )
            ccb = ls.get("cycle_circuit_breaker")
            if isinstance(ccb, dict):
                self._cycle_failure_streak = safe_int(ccb.get("failure_streak"), 0)
                if ccb.get("halted"):
                    self._cycle_halted = True
                    self._cycle_halt_reason = str(ccb.get("halt_reason", "consecutive_cycle_failures"))
                    logger.warning(
                        f"[AGI] cycle circuit breaker restored: halted=True, "
                        f"reason={self._cycle_halt_reason}, streak={self._cycle_failure_streak}"
                    )
            logger.info("[AGI] learning state restored")
        except Exception as e:
            logger.debug(f"[AGI] load learning state failed: {e}")

    def _serialize_learning_state(self) -> Dict[str, Any]:
        """把学习型状态序列化为 JSON 安全的 dict（deque → list，数值 safe_finite）。"""
        return {
            "strategy_scope_version": 2,
            "efficacy_pending": [dict(item) for item in self._efficacy_state()[0]],
            "efficacy_history": [dict(item) for item in self._efficacy_state()[1]],
            "offensive_attribution": {
                str(k): safe_finite(v, 0.0) for k, v in self._offensive_attribution.items()
            },
            "last_offensive_cycle": {
                str(k): int(v) for k, v in self._last_offensive_cycle.items()
            },
            "param_adapt_last_cycle": {
                str(k): int(v) for k, v in self._param_adapt_last_cycle.items()
            },
            "offensive_stop_loss_cooldown": {
                str(k): int(v) for k, v in self._offensive_stop_loss_cooldown.items()
            },
            "offensive_profit_take_cooldown": {
                str(k): int(v) for k, v in self._offensive_profit_take_cooldown.items()
            },
            "offensive_attribution_cycle": {
                str(k): int(v) for k, v in self._offensive_attribution_cycle.items()
            },
            "offensive_consecutive": {
                str(k): int(v) for k, v in self._offensive_consecutive.items()
            },
            "offensive_feedback_score": {
                str(k): safe_finite(v, 0.0)
                for k, v in self._offensive_feedback_score.items()
            },
            "offensive_rl_wins": {
                str(k): int(v) for k, v in self._offensive_rl_wins.items()
            },
            "offensive_rl_losses": {
                str(k): int(v) for k, v in self._offensive_rl_losses.items()
            },
            "offensive_rl_win_sum": {
                str(k): safe_finite(v, 0.0) for k, v in self._offensive_rl_win_sum.items()
            },
            "offensive_rl_loss_sum": {
                str(k): safe_finite(v, 0.0) for k, v in self._offensive_rl_loss_sum.items()
            },
            "offensive_streak_wins": {
                str(k): int(v) for k, v in self._offensive_streak_wins.items()
            },
            "offensive_streak_losses": {
                str(k): int(v) for k, v in self._offensive_streak_losses.items()
            },
            "offensive_entry_prices": {
                str(k): safe_finite(v, 0.0) for k, v in self._offensive_entry_prices.items()
            },
            # 进攻序列学习历史（sequence_learning）：跨重启续用，deque → list
            "offensive_sequence_history": {
                str(k): [int(x) for x in v]
                for k, v in self._offensive_sequence_history.items()
            },
            # 进攻质量分数快照（offense_quality_score）：跨重启续用，供跨周期审计与
            # 未来趋势外推扩展（连续下降 → 不进攻等深化方向）。每周期刷新覆盖。
            "offense_quality_score": {
                str(k): safe_finite(v, 0.0)
                for k, v in self._offensive_quality_score_snapshot.items()
            },
            # 决策质量单周期增量基线：跨重启保留，避免重启后首个周期 cycle_pnl=0 丢失连续性
            "last_decision_total_pnl": (
                safe_finite(self._last_decision_total_pnl, None)
                if self._last_decision_total_pnl is not None else None
            ),
            "strategy_pnl_peak": {
                str(k): safe_finite(v, 0.0) for k, v in self._strategy_pnl_peak.items()
            },
            "give_back_peak_last_decay_cycle": {
                str(k): int(v) for k, v in self._give_back_peak_last_decay_cycle.items()
            },
            "strategy_health_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_health_history.items()
            },
            "strategy_win_rate_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_win_rate_history.items()
            },
            "strategy_sharpe_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_sharpe_history.items()
            },
            "strategy_profit_factor_history": {
                str(k): [safe_finite(x, 1.0) for x in v]
                for k, v in self._strategy_profit_factor_history.items()
            },
            "strategy_max_drawdown_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_max_drawdown_history.items()
            },
            "strategy_drawdown_duration_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_drawdown_duration_history.items()
            },
            "strategy_capital_return_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_capital_return_history.items()
            },
            "strategy_volatility_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_volatility_history.items()
            },
            "strategy_pnl_momentum_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_pnl_momentum_history.items()
            },
            "strategy_pnl_per_trade_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_pnl_per_trade_history.items()
            },
            "strategy_delta_pnl_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_delta_pnl_history.items()
            },
            "strategy_unrealized_loss_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_unrealized_loss_history.items()
            },
            "strategy_unrealized_profit_ratio_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_unrealized_profit_ratio_history.items()
            },
            "strategy_fee_ratio_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_fee_ratio_history.items()
            },
            "strategy_funding_cost_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_funding_cost_history.items()
            },
            "strategy_execution_cost_history": {
                str(k): [safe_finite(x, 0.0) for x in v]
                for k, v in self._strategy_execution_cost_history.items()
            },
            "last_regime_shift_cycle": self._last_regime_shift_cycle,
            "drawdown_history": [safe_finite(x, 0.0) for x in self._drawdown_history],
            "portfolio_health_history": [safe_finite(x, 0.0) for x in self._portfolio_health_history],
            "portfolio_concentration_history": [safe_finite(x, 0.0) for x in self._portfolio_concentration_history],
            "portfolio_correlation_history": [safe_finite(x, 0.0) for x in self._portfolio_correlation_history],
            "portfolio_tail_risk_history": [safe_finite(x, 0.0) for x in self._portfolio_tail_risk_history],
            "portfolio_profit_concentration_history": [safe_finite(x, 0.0) for x in self._portfolio_profit_concentration_history],
            "portfolio_synergy_history": [safe_finite(x, 0.0) for x in self._portfolio_synergy_history],
            "portfolio_efficiency_history": [safe_finite(x, 0.0) for x in self._portfolio_efficiency_history],
            "utilization_history": [safe_finite(x, 0.0) for x in self._utilization_history],
            "projection_accuracy": [
                {
                    "cycle": int(x.get("cycle", 0)),
                    "projected": safe_finite(x.get("projected"), 0.0),
                    "actual": safe_finite(x.get("actual"), 0.0),
                    "bias_ratio": safe_finite(x.get("bias_ratio"), 1.0),
                    "regime": str(x.get("regime", "unknown")),
                }
                for x in self._projection_accuracy
            ],
            "projection_settlement_version": self._projection_settlement_version,
            "pending_projection_settlements": [
                {
                    "forecast_cycle": safe_int(item.get("forecast_cycle"), 0),
                    "due_cycle": safe_int(item.get("due_cycle"), 0),
                    "projected_per_cycle": safe_finite(item.get("projected_per_cycle"), 0.0),
                    "baseline_total_pnl": safe_finite(item.get("baseline_total_pnl"), 0.0),
                    "regime": str(item.get("regime", "unknown")),
                }
                for item in self._pending_projection_settlements
            ],
            "last_projection": (
                None if self._last_projection is None
                else {
                    "total": self._last_projection.get("total"),
                    "projection_cycle": self._last_projection.get("projection_cycle"),
                    "horizon_cycles": self._last_projection.get("horizon_cycles"),
                }
            ),
            "correction_factor": safe_finite(self._correction_factor, 1.0),
            "correction_factor_by_regime": {
                str(k): safe_finite(v, 1.0)
                for k, v in self._correction_factor_by_regime.items()
            },
            "correction_factor_by_regime_updated_cycle": {
                str(k): int(v)
                for k, v in self._correction_factor_by_regime_updated_cycle.items()
            },
            "cycle_count": int(self._cycle_count),
            "execution_memory": [
                copy.deepcopy(item) for item in self._execution_memory
            ],
            "simulation_kill_switch": {
                "enabled": self._simulation_kill_switch_enabled,
                "reason": self._simulation_kill_switch_reason,
                "fail_closed_streak": int(self._simulation_fail_closed_streak),
            },
            "cycle_circuit_breaker": {
                "failure_streak": int(self._cycle_failure_streak),
                "halted": self._cycle_halted,
                "halt_reason": self._cycle_halt_reason,
            },
        }


    def _load_paused_strategies(self) -> None:
        """从 state 文件恢复 AGI 已暂停策略集合（跨重启续用）。"""
        try:
            if not os.path.exists(self.state_path):
                return
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            paused = state.get("paused_strategies")
            if isinstance(paused, list):
                self._paused_strategies = {str(s) for s in paused if isinstance(s, str)}
                if self._paused_strategies:
                    logger.info(
                        f"[AGI] paused strategies restored: {sorted(self._paused_strategies)}"
                    )
        except Exception as e:
            logger.debug(f"[AGI] load paused strategies failed: {e}")



    def _load_learning_memory(self) -> None:
        """从 state 文件恢复决策记忆（跨重启续用学习状态）。"""
        if not self._learning_enabled:
            return
        try:
            if not os.path.exists(self.state_path):
                return
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            scope_version = safe_int((state.get("learning_state") or {}).get("strategy_scope_version"), 0)
            if scope_version < 2:
                logger.info("[AGI] legacy decision memory skipped: non-engine scope v2")
                return
            mem = state.get("decision_memory")
            if isinstance(mem, list):
                self._decision_memory = deque(
                    [m for m in mem if isinstance(m, dict)][-self._learning_memory_size:],
                    maxlen=self._learning_memory_size,
                )
                if self._decision_memory:
                    logger.info(
                        f"[AGI] learning memory restored: {len(self._decision_memory)} entries"
                    )
        except Exception as e:
            logger.debug(f"[AGI] load learning memory failed: {e}")


    def _load_decision_lineage(self) -> None:
        """从 lineage 文件恢复决策溯源历史（跨重启续用）。"""
        if not self._lineage_enabled:
            return
        try:
            if not os.path.exists(self._lineage_path):
                return
            with open(self._lineage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self._decision_lineage = deque(
                    [d for d in data if isinstance(d, dict)][-self._lineage_max_entries:],
                    maxlen=self._lineage_max_entries,
                )
        except Exception as e:
            logger.debug(f"[AGI] load decision lineage failed: {e}")


    def _save_decision_lineage(self) -> None:
        """原子落盘溯源历史：裸 open("w") 中途被杀会截断，而加载侧静默吞异常＝丢掉全部历史。"""
        if not self._lineage_enabled:
            return
        ok = atomic_write_json(self._lineage_path, list(self._decision_lineage), indent=2, default=str)
        if not ok:
            logger.warning(f"[AGI] save decision lineage failed: {self._lineage_path}")

    @staticmethod

    @staticmethod
    def _guard_from_reason(reason: Any) -> Optional[str]:
        """从动作 reason 提取触发守卫名（reason 形如 "guard_name: message"），供可解释审计。"""
        if not reason:
            return None
        return str(reason).split(":")[0].strip() or None


    def _append_decision_lineage(self, report: Dict[str, Any]) -> None:
        """把本周期决策摘要追加到溯源历史（输入快照 + rationale + 动作清单）。"""
        if not self._lineage_enabled:
            return
        try:
            decision = report.get("decision") or {}
            reflection = report.get("reflection") or {}
            perception = report.get("perception") or {}
            entry = {
                "decision_id": report.get("decision_id"),
                "cycle": report.get("cycle"),
                "timestamp": report.get("timestamp"),
                "status": report.get("status"),
                "inputs": {
                    "equity": safe_float(perception.get("equity"), 0.0),
                    "regime": (perception.get("market_regime") or {}).get("regime"),
                    "health_grade": reflection.get("health_grade"),
                },
                "rationale": decision.get("rationale") or [],
                "summary": {
                    "alerts": len((report.get("diagnosis") or {}).get("alerts") or []),
                    "actions": len(report.get("actions") or []),
                    "decision_quality": reflection.get("decision_quality"),
                },
                "actions": [
                    {
                        "type": a.get("type"),
                        "strategy": a.get("strategy"),
                        "action": a.get("action"),
                        "param": a.get("param"),
                        "value": a.get("value"),
                        "target_allocation": a.get("target_allocation"),
                        "guard": self._guard_from_reason(a.get("reason")),
                        "reason": a.get("reason"),
                        "confidence": a.get("confidence"),
                        "priority": a.get("priority"),
                        "rationale": a.get("rationale"),
                    }
                    for a in (report.get("actions") or [])
                ],
            }
            self._decision_lineage.append(entry)
            self._save_decision_lineage()
        except Exception as e:
            logger.debug(f"[AGI] append decision lineage failed: {e}")

    # ─────────────────────────────────────────────────────────────
    # 核心闭环入口
    # ─────────────────────────────────────────────────────────────

