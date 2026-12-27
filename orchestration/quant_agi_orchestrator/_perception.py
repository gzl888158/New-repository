"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import asyncio
import copy
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

from utils.helpers import safe_div, safe_finite, safe_float, safe_int


import copy
from typing import Any, Dict, Optional

from loguru import logger

from risk.dynamic_allocator import MarketRegime
from utils.helpers import safe_div, safe_finite, safe_float, safe_int
from ._serialization import _coerce_dict, build_strategy_metrics, snapshot_to_dict
from ._range_strategy import build_strategy_activity
from ._coordination import build_orchestration_view
from ._proxy_feedback import build_proxy_feedback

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




class PerceptionMixin:
    """Auto-decomposed mixin."""

    def _apply_live_concentration(self, contrib: Dict[str, Any],
                                  perception: Optional[Dict[str, Any]] = None) -> None:
        """r278/r279: 用实时部署权重覆盖陈旧 HHI，并把实时权重写入 perception 供口径统一。"""
        if not isinstance(contrib, dict):
            return
        provider = getattr(self, "_allocation_weights_provider", None)
        if not callable(provider):
            contrib.setdefault("concentration_source", "contribution_snapshot")
            return
        try:
            snap = provider()
            weights = snap.get("weights") if isinstance(snap, dict) else snap
            if not isinstance(weights, dict):
                contrib.setdefault("concentration_source", "contribution_snapshot")
                return
            vals = [safe_float(w, 0.0) for w in weights.values() if safe_float(w, 0.0) > 0]
            if not vals:
                contrib.setdefault("concentration_source", "contribution_snapshot")
                return
            total = sum(vals)
            hhi = sum((v / total) ** 2 for v in vals)
            hhi = max(1.0 / len(vals), min(1.0, hhi))
            ts = (
                (snap.get("timestamp") if isinstance(snap, dict) else None)
                or datetime.now().isoformat()
            )
            contrib["concentration"] = round(hhi, 4)
            contrib["concentration_source"] = "live_allocations"
            contrib["concentration_timestamp"] = ts
            if isinstance(perception, dict):
                perception["allocation_weights"] = {
                    "available": True,
                    "weights": {
                        str(k): round(safe_float(v, 0.0), 6)
                        for k, v in weights.items() if safe_float(v, 0.0) > 0
                    },
                    "timestamp": ts,
                }
        except Exception as exc:
            logger.debug(f"[AGI-Perceive] live concentration failed: {exc}")
            contrib.setdefault("concentration_source", "contribution_snapshot")

    def _attach_proxy_feedback(self, perception: Dict[str, Any]) -> None:
        """r279: 感知阶段挂载低成交期代理反馈（基于上周期执行/告警/推算与本周实时权重）。"""
        try:
            last_report = self._last_report if isinstance(
                getattr(self, "_last_report", None), dict) else {}
            cfg = self.config.get("agi_orchestrator") if isinstance(
                getattr(self, "config", None), dict) else {}
            min_gap = safe_float(
                ((cfg or {}).get("utilization_allocation") or {}).get("min_gap"), 0.05)
            proxy = build_proxy_feedback(
                perception, last_report,
                last_execution_result=getattr(self, "_last_execution_result", None),
                prev_alert_types=getattr(self, "_prev_alert_types", None),
                cur_alert_types=getattr(self, "_last_alert_types", None),
                prev_util_gap=getattr(self, "_last_utilization_gap", None),
                prev_projection_accuracy=getattr(self, "_last_projection_accuracy", None),
                min_utilization_gap=min_gap,
            )
            perception["proxy_feedback"] = proxy
            self._last_proxy_feedback = proxy
        except Exception as exc:
            logger.debug(f"[AGI-Perceive] proxy feedback failed: {exc}")
            perception["proxy_feedback"] = {
                "available": False, "score": None, "components": {}, "sample_count": 0,
            }
            self._last_proxy_feedback = perception["proxy_feedback"]

    async def _perceive(self) -> Dict[str, Any]:
        perception: Dict[str, Any] = {
            "market_regime": None,
            "contribution": None,
            "equity": None,
            "total_capital": None,
            "used_margin": None,
            "unrealized_pnl": None,
            "freeze_state": {},
            "equity_status": {},
            "correlation": {},
            "opening_readiness": {},
            "capital_reconciliation": {},
            "capital_utilization": {},
            "allocation_weights": {"available": False, "weights": {}, "timestamp": None},
        }

        # 市场状态：优先 RegimeArbiter（融合主引擎+检测器），None 时回退 regime_engine
        source = self.regime_arbiter or self.regime_engine
        if source is not None:
            try:
                # arbiter 有 arbitrate()，主引擎有 get_regime()
                get_regime = getattr(source, "arbitrate", None) or getattr(source, "get_regime", None)
                if callable(get_regime):
                    regime = get_regime()
                    if isinstance(regime, dict):
                        perception["market_regime"] = copy.deepcopy(regime)
                    else:
                        perception["market_regime"] = {"regime": str(regime)}
                    logger.info(
                        f"[AGI-Perceive] regime={perception['market_regime'].get('regime')}"
                    )
                else:
                    logger.debug("[AGI-Perceive] regime source lacks get_regime/arbitrate; skipping")
            except Exception as e:
                logger.warning(f"[AGI-Perceive] regime perception failed (degraded): {e}")
        else:
            logger.debug("[AGI-Perceive] no regime_engine; skipping")

        # 策略贡献
        if self.contribution_analyzer is not None:
            try:
                analyze = getattr(self.contribution_analyzer, "analyze", None)
                if callable(analyze):
                    snapshot = await asyncio.to_thread(analyze, window="24h")  # #416 analyze→get_positions 同步 REST 压在循环上
                    self._last_snapshot = snapshot  # 保留原始快照供决策复用（口径一致）
                    perception["contribution"] = snapshot_to_dict(snapshot)
                    contrib = perception["contribution"]
                    # r278: 集中度改用实时部署权重计算，避免小时级快照陈旧（启动瞬间 HHI=100%）
                    self._apply_live_concentration(contrib, perception)
                    logger.info(
                        f"[AGI-Perceive] contribution total_pnl={contrib.get('total_pnl')}, "
                        f"strategies={len(contrib.get('strategies') or {})}"
                    )
                else:
                    logger.debug("[AGI-Perceive] contribution_analyzer lacks analyze; skipping")
            except Exception as e:
                logger.warning(f"[AGI-Perceive] contribution perception failed (degraded): {e}")
        else:
            logger.debug("[AGI-Perceive] no contribution_analyzer; skipping")

        # 权益 / 总资金
        if self.capital_allocator is not None:
            try:
                get_equity = getattr(self.capital_allocator, "get_equity", None)
                if callable(get_equity):
                    eq = get_equity()
                    perception["equity"] = None if eq is None else safe_finite(eq, 0.0)
                get_capital = getattr(self.capital_allocator, "get_total_capital", None)
                if callable(get_capital):
                    cap = get_capital()
                    perception["total_capital"] = None if cap is None else safe_finite(cap, 0.0)
                logger.info(f"[AGI-Perceive] equity={perception['equity']}")
            except Exception as e:
                logger.warning(f"[AGI-Perceive] capital perception failed (degraded): {e}")
        else:
            logger.debug("[AGI-Perceive] no capital_allocator; equity unknown")

        # 账户级未实现盈亏（供收益检测自动平仓）
        if self.account_manager is not None:
            try:
                get_upl = getattr(self.account_manager, "get_total_unrealized_pnl", None)
                if callable(get_upl):
                    perception["unrealized_pnl"] = safe_finite(get_upl(), 0.0)
                    logger.info(f"[AGI-Perceive] unrealized_pnl={perception['unrealized_pnl']}")
            except Exception as e:
                logger.warning(f"[AGI-Perceive] unrealized_pnl perception failed (degraded): {e}")

        # 已用保证金（供诊断「资金利用率过低」）
        perception["used_margin"] = self._total_used_margin()

        provider = self._capital_reconciliation_provider
        if callable(provider):
            try:
                reconciliation = provider()
                if isinstance(reconciliation, dict):
                    perception["capital_reconciliation"] = copy.deepcopy(reconciliation)
                else:
                    logger.warning("[AGI-Perceive] capital reconciliation provider returned invalid data")
            except Exception as exc:
                logger.warning("[AGI-Perceive] capital reconciliation perception failed: {}", exc)

        # r276: 资金利用率快照（AGI 接管利用率分配：目标/缺口/容量/策略目标）
        util_provider = getattr(self, "_capital_utilization_provider", None)
        if callable(util_provider):
            try:
                util_snap = util_provider()
                perception["capital_utilization"] = (
                    copy.deepcopy(util_snap) if isinstance(util_snap, dict) else {"available": False}
                )
            except Exception as exc:
                logger.warning("[AGI-Perceive] capital utilization perception failed: {}", exc)
                perception["capital_utilization"] = {"available": False}

        # 冻结策略观察期/缩量试探状态（AGI 能力：感知自动解冻状态机）
        perception["freeze_state"] = self._perceive_freeze_state()

        # 账户状态机（EquityMonitor 的 NORMAL/GROWTH/DECLINE/RECOVERY/EMERGENCY）
        perception["equity_status"] = self._perceive_equity_status()

        # 策略间相关性（StrategyCorrelationAnalyzer 的平均/最大 pair 相关性、有效 N 侵蚀）
        perception["correlation"] = self._perceive_correlation()

        # 逐币种未实现盈亏（供逐币种精细杠杆/间距守卫）
        perception["symbol_pnl"] = self._perceive_symbol_pnl()

        # 逐币种现货持币余额（供现货持有守卫）
        perception["spot_holdings"] = self._perceive_spot_holdings()

        # 账户多空敞口（供组合多空净敞口监控）
        perception["net_exposure"] = self._perceive_net_exposure()

        # 账户级杠杆（供 account_leverage_guard 事前收敛高杠杆）
        perception["account_leverage"] = self._perceive_account_leverage()

        # 挂单保证金（供 pending_margin_guard 事前收敛隐性挂单敞口）
        perception["pending_margin"] = self._perceive_pending_margin()

        # 开仓执行就绪度：只读感知交易门、鉴权/巡检阻断和信号拒绝分布。
        # 其结果既用于 AGI 诊断，也作为 SignalProcessor 的开仓前硬门来源。
        provider = self._opening_readiness_provider
        if callable(provider):
            try:
                readiness = provider()
                if isinstance(readiness, dict):
                    perception["opening_readiness"] = copy.deepcopy(readiness)
                else:
                    perception["opening_readiness"] = {
                        "available": False,
                        "hard_block_reason": "invalid_opening_readiness",
                    }
            except Exception as exc:
                logger.warning( "[AGI-Perceive] opening readiness perception failed: {}", exc )
                perception["opening_readiness"] = {
                    "available": False,
                    "hard_block_reason": "opening_readiness_unavailable",
                }

        # 策略活动 + 震荡市策略排序选择（r262：感知→决策可追溯链路）
        try:
            perception["strategy_activity"] = build_strategy_activity(self, perception)
        except Exception as exc:
            logger.warning("[AGI-Perceive] strategy activity perception failed: {}", exc)
            perception["strategy_activity"] = {}

        # 统筹视图（r263：启用策略全集/贡献覆盖/顶层联动/待确认队列，只读 fail-closed）
        try:
            perception["orchestration_view"] = build_orchestration_view(self, perception)
        except Exception as exc:
            logger.warning("[AGI-Perceive] orchestration view failed: {}", exc)
            perception["orchestration_view"] = {}

        # r283: 感知缺口显式化（correlation/freeze 等空数据不再静默为 {}）
        gaps: Dict[str, str] = {}
        if not perception.get("correlation"):
            gaps["correlation"] = "unavailable: no_ready_strategy_correlation"
        if not perception.get("freeze_state"):
            gaps["freeze_state"] = "unavailable: no_freeze_state_data"
        perception["perception_gaps"] = gaps

        # 低成交期代理反馈（r279：健康度不可测时驱动反思/效果闭环）
        self._attach_proxy_feedback(perception)

        return perception


    def _perceive_spot_holdings(self) -> Dict[str, Any]:
        """感知逐币种现货持币余额（供 spot_hold_guard 收敛过度分散现货敞口）。"""
        am = getattr(self, "account_manager", None)
        if am is None:
            return {"currencies": {}, "count": 0}
        try:
            getter = getattr(am, "get_spot_holdings", None)
            if callable(getter):
                data = getter()
                if isinstance(data, dict):
                    return {"currencies": data, "count": len(data)}
        except Exception as e:
            logger.debug(f"[AGI-Perceive] spot_holdings perception failed (degraded): {e}")
        return {"currencies": {}, "count": 0}


    def _perceive_symbol_pnl(self) -> Dict[str, float]:
        """感知逐币种未实现盈亏 {symbol: upl}（供 symbol_param_guard 精细下调杠杆）。"""
        am = getattr(self, "account_manager", None)
        if am is None:
            return {}
        try:
            getter = getattr(am, "get_symbol_unrealized_pnl", None)
            if callable(getter):
                data = getter()
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.debug(f"[AGI-Perceive] symbol_pnl perception failed (degraded): {e}")
        return {}


    def _perceive_net_exposure(self) -> Dict[str, float]:
        """感知账户多空敞口 {long, short}（供 net_exposure_guard 收敛方向性失衡）。"""
        am = getattr(self, "account_manager", None)
        if am is None:
            return {}
        try:
            get_long = getattr(am, "get_long_exposure", None)
            get_short = getattr(am, "get_short_exposure", None)
            long_exp = safe_float(get_long(), 0.0) if callable(get_long) else 0.0
            short_exp = safe_float(get_short(), 0.0) if callable(get_short) else 0.0
            return {"long": long_exp, "short": short_exp}
        except Exception as e:
            logger.debug(f"[AGI-Perceive] net_exposure perception failed (degraded): {e}")
            return {}


    def _perceive_account_leverage(self) -> Dict[str, float]:
        """感知账户级总杠杆 {current, max}（供 account_leverage_guard 事前收敛高杠杆）。

        读 account_manager.get_current_leverage() 取当前杠杆，max 从
        get_account_summary()["max_leverage"] 取（与 account_manager 硬减仓阈值同源）。
        依赖缺失或无法获取时返回空 dict（向后兼容，守卫放行）。
        """
        am = getattr(self, "account_manager", None)
        if am is None:
            return {}
        try:
            get_lev = getattr(am, "get_current_leverage", None)
            current = safe_float(get_lev(), 0.0) if callable(get_lev) else 0.0
            max_lev = 0.0
            get_summary = getattr(am, "get_account_summary", None)
            if callable(get_summary):
                summary = get_summary()
                if isinstance(summary, dict):
                    max_lev = safe_float(summary.get("max_leverage"), 0.0)
            return {"current": current, "max": max_lev}
        except Exception as e:
            logger.debug(f"[AGI-Perceive] account_leverage perception failed (degraded): {e}")
            return {}


    def _perceive_pending_margin(self) -> Dict[str, float]:
        """感知账户挂单保证金 {pending}（供 pending_margin_guard 收敛隐性挂单敞口）。

        读 account_manager.get_pending_margin() 取挂单锁定保证金（live/pending 挂单的
        quantity×price/leverage 累加）。依赖缺失或无法获取时返回空 dict（向后兼容，守卫放行）。
        """
        am = getattr(self, "account_manager", None)
        if am is None:
            return {}
        try:
            getter = getattr(am, "get_pending_margin", None)
            pending = safe_float(getter(), 0.0) if callable(getter) else 0.0
            return {"pending": pending}
        except Exception as e:
            logger.debug(f"[AGI-Perceive] pending_margin perception failed (degraded): {e}")
            return {}


    def _perceive_correlation(self) -> Dict[str, Any]:
        """感知 StrategyCorrelationAnalyzer 的策略间相关性快照（同步 get_summary）。

        读取 average_correlation / max_pair_correlation / correlation_regime /
        effective_n / diversification_erosion，供诊断高相关组合风险。
        依赖缺失或尚无数据时返回空 dict（向后兼容，不阻塞闭环）。
        """
        self._last_correlation = {}
        if self.strategy_correlation is None:
            return {}
        try:
            getter = getattr(self.strategy_correlation, "get_summary", None)
            if not callable(getter):
                return {}
            result = getter()
            if not isinstance(result, dict) or result.get("status") != "ready":
                return {}
            summary = {
                "average_correlation": safe_float(result.get("average_correlation"), 0.0),
                "max_pair_correlation": safe_float(result.get("max_pair_correlation"), 0.0),
                "correlation_regime": result.get("correlation_regime"),
                "effective_n": safe_float(result.get("effective_n"), 0.0),
                "diversification_erosion": bool(result.get("diversification_erosion", False)),
            }
            self._last_correlation = summary
            return summary
        except Exception as e:
            logger.debug(f"[AGI-Perceive] correlation query failed: {e}")
            return {}


    def _perceive_equity_status(self) -> Dict[str, Any]:
        """感知 EquityMonitor 的账户状态机（mode/回撤/权益乘数）。"""
        if self.equity_monitor is None:
            return {}
        try:
            getter = getattr(self.equity_monitor, "get_equity_status", None)
            if not callable(getter):
                return {}
            result = getter()
            return result if isinstance(result, dict) else {}
        except Exception as e:
            logger.debug(f"[AGI-Perceive] equity status query failed: {e}")
            return {}


    def _perceive_freeze_state(self) -> Dict[str, Any]:
        """感知 dynamic_allocator 的冻结状态机（观察期/缩量试探/永久冻结）。"""
        if self.dynamic_allocator is None:
            return {}
        try:
            getter = getattr(self.dynamic_allocator, "get_freeze_state", None)
            if not callable(getter):
                return {}
            result = getter()
            return result if isinstance(result, dict) else {}
        except Exception as e:
            logger.debug(f"[AGI-Perceive] freeze state query failed: {e}")
            return {}


    def _total_used_margin(self) -> Optional[float]:
        """汇总 dynamic_allocator 各策略已用保证金；无法获取时返回 None。"""
        if self.dynamic_allocator is None:
            return None
        try:
            getter = getattr(self.dynamic_allocator, "get_strategy_allocations", None)
            if not callable(getter):
                return None
            allocs = getter()
            if not isinstance(allocs, dict):
                return None
            total = 0.0
            for info in allocs.values():
                if isinstance(info, dict):
                    total += safe_float(info.get("used_margin"), 0.0)
            return total
        except Exception as e:
            logger.debug(f"[AGI-Perceive] used_margin query failed: {e}")
            return None


    def _available_margin_ratio(self) -> Optional[float]:
        """账户可用保证金占总资金比例 = (权益 - 已用保证金) / 总资金。

        供进攻与账户可用保证金联动检查使用。权益/总资金/已用保证金任一无法获取时
        返回 None（守卫放行，向后兼容——无法度量则不阻断进攻）。
        """
        equity = None
        total_capital = None
        if self.capital_allocator is not None:
            get_equity = getattr(self.capital_allocator, "get_equity", None)
            get_cap = getattr(self.capital_allocator, "get_total_capital", None)
            if callable(get_equity):
                try:
                    eq = get_equity()
                    if eq is not None:
                        equity = safe_finite(eq, 0.0)
                except Exception:
                    equity = None
            if callable(get_cap):
                try:
                    cap = get_cap()
                    if cap is not None:
                        total_capital = safe_finite(cap, 0.0)
                except Exception:
                    total_capital = None
        used = self._total_used_margin()
        if equity is None or used is None or not total_capital or total_capital <= 0:
            return None
        return (equity - used) / total_capital

    # ─────────────────────────────────────────────────────────────
    # 2. 诊断 Diagnose
    # ─────────────────────────────────────────────────────────────

