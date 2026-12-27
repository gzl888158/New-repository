"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
import math
from collections import deque
from datetime import datetime
from typing import Any, Dict, List

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int


import copy
import math
from collections import deque
from datetime import datetime
from typing import Any, Dict, List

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




class PnLAttributionMixin:
    """Auto-decomposed mixin."""

    def _attribute_pnl(self, perception: Dict[str, Any]) -> Dict[str, Any]:
        """盈亏归因分析：将 total_pnl 按策略 / regime / 方向 / 退出原因四维分解。

        - 归因先于推算：_project_pnl 依赖 by_regime 提供 regime 历史表现作为先验。
        - fail-closed：contribution 不可用时返回 available=false，不影响后续推算/决策。
        """
        contrib = _coerce_dict(perception.get("contribution"))
        if not contrib.get("available"):
            return {"available": False, "total_pnl": 0.0, "by_strategy": {},
                    "by_regime": {}, "by_direction": {}, "by_exit_reason": {},
                    "excluded_trades": 0, "excluded_pnl": 0.0,
                    "attribution_quality": 0.0, "dominant_strategy": None,
                    "worst_strategy": None, "timestamp": datetime.now().isoformat()}

        raw_strategies = _coerce_dict(contrib.get("strategies"))
        strategies = {
            str(name): _coerce_dict(strategy)
            for name, strategy in raw_strategies.items()
            if isinstance(strategy, dict)
        }
        degraded_dimensions = ["strategy_records"] if len(strategies) != len(raw_strategies) else []
        total_pnl = safe_float(contrib.get("total_pnl"), 0.0)
        total_trades = safe_int(contrib.get("total_trades"), 0)

        # ── 按策略归因 ──
        by_strategy: Dict[str, Any] = {}
        try:
            abs_sum = sum(
                abs(safe_float(c.get("total_pnl"), 0.0))
                for c in strategies.values()
            )
            for name, c in strategies.items():
                pnl = safe_float(c.get("total_pnl"), 0.0)
                share = abs(pnl) / abs_sum if abs_sum > 0 else 0.0
                hs = safe_float(c.get("health_score"), 0.0)
                risk_adj = share / max(hs / 100.0, 0.01) if hs > 0 else share
                by_strategy[str(name)] = {
                    "pnl": pnl,
                    "share": share,
                    "risk_adjusted_share": risk_adj,
                    "health_score": hs,
                    "lifecycle": str(c.get("lifecycle", "unknown")),
                    # r120: 该策略被账单吸收污染排除的样本量（pnl 已剔除，不静默混入归因）
                    "excluded_trades": safe_int(c.get("integrity_excluded_trades"), 0),
                    "excluded_pnl": safe_float(c.get("integrity_excluded_pnl"), 0.0),
                }
            dominant = (
                max(by_strategy, key=lambda k: by_strategy[k]["pnl"])
                if by_strategy else None
            )
            worst = (
                min(by_strategy, key=lambda k: by_strategy[k]["pnl"])
                if by_strategy else None
            )
        except Exception:
            logger.exception("[AGI-PnL] strategy attribution failed")
            by_strategy = {}
            dominant = None
            worst = None
            degraded_dimensions.append("by_strategy")

        # ── 按 regime 归因（从 _decision_memory 取跨周期记录） ──
        by_regime: Dict[str, Any] = {}
        try:
            if self._learning_enabled and len(self._decision_memory) > 0:
                regime_buckets: Dict[str, List[float]] = {}
                for mem in self._decision_memory:
                    if not isinstance(mem, dict):
                        continue
                    r = str(mem.get("regime") or "unknown")
                    regime_buckets.setdefault(r, []).append(
                        safe_float(mem.get("cycle_pnl"), 0.0)
                    )
                for r, pnls in regime_buckets.items():
                    cycles = len(pnls)
                    total = sum(pnls)
                    by_regime[r] = {
                        "pnl": total,
                        "cycles": cycles,
                        "avg_per_cycle": total / cycles if cycles > 0 else 0.0,
                        "low_confidence": cycles < 3,
                    }
        except Exception:
            logger.exception("[AGI-PnL] regime attribution failed")
            by_regime = {}
            degraded_dimensions.append("by_regime")

        # ── 按方向归因 ──
        by_direction = {
            "long_pnl": 0.0, "long_share": 0.0, "long_trades": 0,
            "short_pnl": 0.0, "short_share": 0.0, "short_trades": 0,
            "long_short_ratio": 0.0,
        }
        try:
            long_pnl_sum = sum(
                safe_float(c.get("long_pnl"), 0.0) for c in strategies.values()
            )
            short_pnl_sum = sum(
                safe_float(c.get("short_pnl"), 0.0) for c in strategies.values()
            )
            long_trades_sum = sum(
                safe_int(c.get("long_trades"), 0) for c in strategies.values()
            )
            short_trades_sum = sum(
                safe_int(c.get("short_trades"), 0) for c in strategies.values()
            )
            dir_abs = abs(long_pnl_sum) + abs(short_pnl_sum)
            by_direction = {
                "long_pnl": long_pnl_sum,
                "long_share": abs(long_pnl_sum) / dir_abs if dir_abs > 0 else 0.0,
                "long_trades": long_trades_sum,
                "short_pnl": short_pnl_sum,
                "short_share": abs(short_pnl_sum) / dir_abs if dir_abs > 0 else 0.0,
                "short_trades": short_trades_sum,
                "long_short_ratio": (
                    long_pnl_sum / short_pnl_sum if short_pnl_sum != 0 else 0.0
                ),
            }
        except Exception:
            logger.exception("[AGI-PnL] direction attribution failed")
            degraded_dimensions.append("by_direction")

        # ── 按退出原因归因 ──
        by_exit_reason = {
            "take_profit": {"pnl": 0.0, "count": 0, "share": 0.0},
            "stop_loss": {"pnl": 0.0, "count": 0, "share": 0.0},
            "realized": {"pnl": 0.0, "share": 0.0},
            "unrealized": {"pnl": 0.0, "share": 0.0},
        }
        try:
            tp_pnl = sum(
                safe_float(c.get("take_profit_pnl"), 0.0)
                for c in strategies.values()
            )
            sl_pnl = sum(
                safe_float(c.get("stop_loss_pnl"), 0.0)
                for c in strategies.values()
            )
            tp_count = sum(
                safe_int(c.get("take_profit_count"), 0)
                for c in strategies.values()
            )
            sl_count = sum(
                safe_int(c.get("stop_loss_count"), 0)
                for c in strategies.values()
            )
            realized = sum(
                safe_float(c.get("realized_pnl"), 0.0)
                for c in strategies.values()
            )
            unrealized = sum(
                safe_float(c.get("unrealized_pnl"), 0.0)
                for c in strategies.values()
            )
            exit_abs = abs(tp_pnl) + abs(sl_pnl) + 1e-9
            total_ru = abs(realized) + abs(unrealized) + 1e-9
            by_exit_reason = {
                "take_profit": {
                    "pnl": tp_pnl, "count": tp_count, "share": tp_pnl / exit_abs,
                },
                "stop_loss": {
                    "pnl": sl_pnl, "count": sl_count, "share": sl_pnl / exit_abs,
                },
                "realized": {"pnl": realized, "share": realized / total_ru},
                "unrealized": {"pnl": unrealized, "share": unrealized / total_ru},
            }
        except Exception:
            logger.exception("[AGI-PnL] exit-reason attribution failed")
            degraded_dimensions.append("by_exit_reason")

        quality = min(1.0, total_trades / self._projection_min_attribution_trades)
        # r120b：顶层排除合计（逐策略明细之外再给一个总口径，供快照/告警直接消费）
        excluded_trades_total = sum(v["excluded_trades"] for v in by_strategy.values())
        excluded_pnl_total = sum(v["excluded_pnl"] for v in by_strategy.values())

        return {
            "available": True,
            "total_pnl": total_pnl,
            "by_strategy": by_strategy,
            "by_regime": by_regime,
            "by_direction": by_direction,
            "by_exit_reason": by_exit_reason,
            "excluded_trades": excluded_trades_total,
            "excluded_pnl": excluded_pnl_total,
            "attribution_quality": quality,
            "dominant_strategy": dominant,
            "worst_strategy": worst,
            "timestamp": datetime.now().isoformat(),
            "degraded_dimensions": degraded_dimensions,
        }


    def _project_pnl(
        self,
        perception: Dict[str, Any],
        attribution: Dict[str, Any],
    ) -> Dict[str, Any]:
        """前瞻盈利推算：基于历史表现 + 趋势调整 + regime 调整估算未来 N 周期预期盈亏。

        - 按策略逐个推算后聚合为组合级推算。
        - fail-closed：缺数据/异常返回 available=false + correction_factor=1.0。
        """
        if not self._pnl_projection_enabled:
            return {"available": False, "horizon_cycles": self._projection_horizon,
                    "regime": "unknown", "correction_factor": 1.0,
                    "total": {}, "per_strategy": {},
                    "projection_cycle": self._cycle_count,
                    "timestamp": datetime.now().isoformat()}

        contrib = _coerce_dict(perception.get("contribution"))
        if not contrib.get("available"):
            return {"available": False, "horizon_cycles": self._projection_horizon,
                    "regime": "unknown", "correction_factor": self._correction_factor,
                    "total": {}, "per_strategy": {},
                    "projection_cycle": self._cycle_count,
                    "timestamp": datetime.now().isoformat()}

        raw_strategies = _coerce_dict(contrib.get("strategies"))
        strategies = {
            str(name): _coerce_dict(strategy)
            for name, strategy in raw_strategies.items()
            if isinstance(strategy, dict)
        }
        market_regime = _coerce_dict(perception.get("market_regime"))
        regime_str = str(market_regime.get("regime") or "unknown")
        regime_key = _canonical_projection_regime(regime_str)
        regime_conf = safe_float(market_regime.get("confidence"), 0.5)
        horizon = self._projection_horizon
        # regime 条件化准确度：优先用对应 regime 分桶的 correction，缺失时回退全局
        regime_sample_count = sum(
            1 for sample in self._projection_accuracy
            if isinstance(sample, dict)
            and _canonical_projection_regime(sample.get("regime")) == regime_key
        )
        regime_correction_updated_cycle = (
            self._correction_factor_by_regime_updated_cycle.get(regime_key)
        )
        if (
            regime_sample_count >= self._projection_min_accuracy_samples
            and regime_key in self._correction_factor_by_regime
            and regime_correction_updated_cycle is not None
            and 0 <= self._cycle_count - regime_correction_updated_cycle
            <= self._regime_correction_max_age_cycles
        ):
            correction = self._correction_factor_by_regime[regime_key]
        else:
            correction = self._correction_factor

        # regime 乘子（复用 regime_adaptive 的 trend/range 乘子）
        if regime_key in ("trend_up", "trend_down", "trending"):
            regime_mult = self._trend_profit_take_mult
        elif regime_key == "range_bound":
            regime_mult = self._range_profit_take_mult
        else:
            regime_mult = 1.0
        # confidence 低于阈值时按比例衰减
        if regime_conf < 0.8:
            regime_mult *= max(0.1, regime_conf)

        per_strategy: Dict[str, Any] = {}
        total_base_per_cycle = 0.0
        total_vol = 0.0
        # bear_case 场景乘数（与 _scenario 中 bear_case 一致）
        bear_mult = self._range_profit_take_mult / max(regime_mult, 0.01)

        for name, c in strategies.items():
            wr = safe_float(c.get("win_rate"), 0.0)
            aw = safe_float(c.get("avg_win"), 0.0)
            al = safe_float(c.get("avg_loss"), 0.0)
            trades = safe_int(c.get("total_trades"), 0)
            vol = safe_float(c.get("volatility"), 0.0)
            ppt = safe_float(c.get("pnl_per_trade"), 0.0)
            momentum = safe_float(c.get("trend_pnl_7d_vs_30d"), 0.0)

            # 基础期望：EV = win_rate × avg_win - (1-win_rate) × avg_loss
            if wr > 0 or aw > 0 or al > 0:
                base_expect = wr * aw - (1.0 - wr) * abs(al)
            elif ppt != 0:
                # 兜底：用 pnl_per_trade 作为期望值近似
                base_expect = ppt
            else:
                base_expect = 0.0

            # 趋势调整：从 history deque 取线性回归斜率
            trend_adj = 0.0
            ppt_hist = self._strategy_pnl_per_trade_history.get(str(name))
            if ppt_hist and len(ppt_hist) >= 2:
                slope = self._deque_linear_slope(ppt_hist)
                max_adj = self._projection_max_trend_adj_ratio * abs(base_expect + 1e-9)
                trend_adj = max(-max_adj, min(max_adj, slope * self._projection_trend_weight))
            # trend_pnl_7d_vs_30d 次级修正
            if momentum > 0:
                trend_adj += abs(trend_adj) * 0.1
            elif momentum < 0:
                trend_adj -= abs(trend_adj) * 0.1

            # regime 调整 + 准确度校正
            corrected = (base_expect + trend_adj) * regime_mult * correction

            # 推算置信度（样本量 + 波动率稳定性）
            conf = min(1.0, trades / 20.0) * (1.0 - min(0.5, vol / max(abs(base_expect), 1.0, 1e-9)))
            conf = max(0.0, min(1.0, conf))

            per_strategy[str(name)] = {
                "base_expect": base_expect,
                "trend_adjustment": trend_adj,
                "regime_mult": regime_mult,
                "corrected_expect": corrected,
                "horizon": corrected * horizon,
                "bear_case_horizon": corrected * horizon * bear_mult,
                "confidence": conf,
            }
            total_base_per_cycle += corrected
            total_vol += vol

        # 场景推演及 95% 置信区间（±1.96 × vol × √horizon）
        def _scenario(mult: float, conf_scale: float) -> Dict[str, Any]:
            per_cycle = total_base_per_cycle * mult
            sc_horizon = per_cycle * horizon
            sc_sigma = max(total_vol, abs(per_cycle) * 0.5) * (horizon ** 0.5) * conf_scale
            return {
                "per_cycle": per_cycle,
                "horizon": sc_horizon,
                "ci_lower": sc_horizon - 1.96 * sc_sigma,
                "ci_upper": sc_horizon + 1.96 * sc_sigma,
            }

        base_case = _scenario(1.0, 1.0)
        bear_case = _scenario(self._range_profit_take_mult / max(regime_mult, 0.01), 1.5)
        bull_case = _scenario(1.0 + 0.2, 0.8)

        return {
            "available": True,
            "horizon_cycles": horizon,
            "regime": regime_key,
            "correction_factor": correction,
            "total": {
                "base_case": base_case,
                "bear_case": bear_case,
                "bull_case": bull_case,
            },
            "per_strategy": per_strategy,
            "projection_cycle": self._cycle_count,
            "timestamp": datetime.now().isoformat(),
        }

    @staticmethod

    @staticmethod
    def _deque_linear_slope(d: deque) -> float:
        """对 deque 做简单线性回归斜率（用于趋势调整）。"""
        n = len(d)
        if n < 2:
            return 0.0
        vals = [safe_float(x, 0.0) for x in d]
        x_mean = (n - 1) / 2.0
        y_mean = sum(vals) / n
        num = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(vals))
        den = sum((i - x_mean) ** 2 for i in range(n))
        return num / den if den != 0 else 0.0


    def _track_projection_accuracy(self, perception: Dict[str, Any]) -> Dict[str, Any]:
        """追踪历史推算准确度（实际 vs 上次推算），用于校准未来推算。

        自适应学习闭环：仅在预测 horizon 到期后，将实际已实现 PnL 相对预测创建时的
        基线进行结算。未到期预测不会写入 accuracy 样本，避免高频 AGI 周期把零变化
        错当为有效误差并污染 correction_factor。
        """
        contrib = _coerce_dict(perception.get("contribution"))
        cur_total_pnl = safe_float(contrib.get("total_pnl"), 0.0)

        pending = getattr(self, "_pending_projection_settlements", None)
        if pending is None:
            pending = deque(maxlen=self._projection_accuracy_window)
            self._pending_projection_settlements = pending
        due = [
            item for item in pending
            if safe_int(item.get("due_cycle"), 0) <= self._cycle_count
        ]
        self._pending_projection_settlements = deque(
            [
                item for item in pending
                if safe_int(item.get("due_cycle"), 0) > self._cycle_count
            ],
            maxlen=self._projection_accuracy_window,
        )
        last_bias = 1.0
        for item in due:
            projected = safe_float(item.get("projected_per_cycle"), 0.0)
            actual = cur_total_pnl - safe_float(item.get("baseline_total_pnl"), cur_total_pnl)
            bias = actual / projected if abs(projected) > 1e-9 else 1.0
            if not (math.isfinite(bias) and abs(bias) < 1000):
                bias = 1.0
            last_bias = bias
            self._projection_accuracy.append({
                "cycle": self._cycle_count,
                "forecast_cycle": safe_int(item.get("forecast_cycle"), 0),
                "due_cycle": safe_int(item.get("due_cycle"), 0),
                "projected": projected,
                "actual": actual,
                "bias_ratio": bias,
                "regime": _canonical_projection_regime(item.get("regime")),
                "settled": True,
            })

        # Backward-compatible direct invocation for callers/tests that explicitly
        # provide a legacy forecast but have not queued a settlement yet.
        if not due and not pending and self._last_projection is not None:
            last_total = (self._last_projection.get("total") or {}).get("base_case") or {}
            projected = safe_float(last_total.get("per_cycle"), 0.0)
            if (self._last_decision_total_pnl is not None
                    and self._decision_quality_use_cycle_pnl):
                actual = cur_total_pnl - self._last_decision_total_pnl
            else:
                actual = 0.0
            bias = actual / projected if abs(projected) > 1e-9 else 1.0
            if not (math.isfinite(bias) and abs(bias) < 1000):
                bias = 1.0
            last_bias = bias
            # r282: 零活动周期（actual=0）不写入准确度窗口，避免 legacy 直调分支用 -0.0 污染中位数
            if abs(actual) > 1e-9:
                self._projection_accuracy.append({
                    "cycle": self._cycle_count,
                    "forecast_cycle": safe_int(self._last_projection.get("projection_cycle"), 0),
                    "due_cycle": self._cycle_count,
                    "projected": projected,
                    "actual": actual,
                    "bias_ratio": bias,
                    "regime": _canonical_projection_regime(self._last_projection.get("regime")),
                    "settled": True,
                })

        # r282: 仅以有效样本（有实际盈亏变动）计算准确度/校正系数；
        # 排除历史遗留的 actual=0 退化样本，low_confidence 按有效样本数判定
        samples_raw = len(self._projection_accuracy)
        effective_samples = [
            x for x in self._projection_accuracy
            if isinstance(x, dict)
            and ("actual" not in x or abs(safe_float(x.get("actual"), 0.0)) > 1e-9)
        ]
        samples = len(effective_samples)
        if samples < self._projection_min_accuracy_samples:
            correction = 1.0
            low_conf = True
            median_bias = 1.0
        else:
            biases = sorted(safe_float(x.get("bias_ratio"), 1.0)
                           for x in effective_samples)
            mid = len(biases) // 2
            median_bias = biases[mid]
            correction = max(self._projection_min_correction,
                             min(self._projection_max_correction, median_bias))
            low_conf = False

        self._correction_factor = correction

        # regime 条件化准确度：按 regime 分桶维护独立 correction
        # 不同 regime 下推算偏差不同（趋势市推算更准、震荡市偏差大），分桶校正更精确
        regimes = {
            _canonical_projection_regime(sample.get("regime"))
            for sample in effective_samples
            if isinstance(sample, dict)
        }
        for regime in set(self._correction_factor_by_regime) | regimes:
            regime_samples = [
                sample for sample in effective_samples
                if _canonical_projection_regime(sample.get("regime")) == regime
            ]
            if len(regime_samples) < self._projection_min_accuracy_samples:
                # r282: 有效样本不足时清除历史被零活动样本污染的分桶校正
                if regime in self._correction_factor_by_regime:
                    self._correction_factor_by_regime[regime] = 1.0
                continue
            r_biases = sorted(
                safe_float(sample.get("bias_ratio"), 1.0)
                for sample in regime_samples
            )
            r_median = r_biases[len(r_biases) // 2]
            self._correction_factor_by_regime[regime] = max(
                self._projection_min_correction,
                min(self._projection_max_correction, r_median),
            )
            self._correction_factor_by_regime_updated_cycle[regime] = (
                self._cycle_count
            )

        return {
            "last_bias_ratio": last_bias,
            "median_bias_ratio": median_bias,
            "correction_factor": correction,
            "sample_count": samples,
            "raw_sample_count": samples_raw,
            "low_confidence": low_conf,
            "settled_count": len(due),
            "pending_count": len(self._pending_projection_settlements),
            "history": [safe_float(x.get("bias_ratio"), 1.0)
                       for x in effective_samples],
        }

    def _queue_projection_settlement(
        self, projection: Dict[str, Any], baseline_total_pnl: float
    ) -> None:
        """Queue a forecast for horizon-based, realized-PnL settlement."""
        if not isinstance(projection, dict) or not projection.get("available"):
            return
        total = _coerce_dict(projection.get("total"))
        base_case = _coerce_dict(total.get("base_case"))
        forecast_cycle = safe_int(projection.get("projection_cycle"), self._cycle_count)
        horizon = max(1, safe_int(projection.get("horizon_cycles"), self._projection_horizon))
        self._pending_projection_settlements.append({
            "forecast_cycle": forecast_cycle,
            "due_cycle": forecast_cycle + horizon,
            "projected_per_cycle": safe_float(base_case.get("per_cycle"), 0.0),
            "baseline_total_pnl": safe_float(baseline_total_pnl, 0.0),
            "regime": _canonical_projection_regime(projection.get("regime")),
        })


    def _projection_boost_scale(self, expect: float, confidence: float) -> float:
        """推算缩放因子 [min_mult, max_mult]：正期望高置信→加大，负→缩小。

        - 与 _offensive_feedback_multiplier 同构：不生成新动作类型，仅缩放 boost_step。
        - fail-closed：expect=None 或 disabled 时返回 1.0（不影响原有 boost）。
        """
        if not self._pnl_projection_enabled or expect is None:
            return 1.0
        sign = 1.0 if safe_float(expect, 0.0) >= 0 else -1.0
        mag = min(1.0, abs(safe_float(expect, 0.0)) / self._projection_unit_pnl)
        conf = max(0.0, min(1.0, safe_float(confidence, 0.5)))
        scale = 1.0 + sign * mag * conf * self._projection_adaptation_span
        return max(self._projection_min_mult,
                   min(self._projection_max_mult, scale))
