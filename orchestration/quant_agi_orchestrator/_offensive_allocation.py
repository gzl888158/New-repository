"""Mixin module for QuantAGIOrchestrator - auto-decomposed."""

import copy
from collections import deque
from typing import Any, Dict, List, Optional


from utils.helpers import safe_div, safe_finite, safe_float, safe_int

from risk.dynamic_allocator import MarketRegime


import copy
from collections import deque
from typing import Any, Dict, List, Optional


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




class OffensiveAllocationMixin:
    """Auto-decomposed mixin."""

    def _offensive_allocation_actions(self, decision: Dict[str, Any],
                                      alerts: List[Dict[str, Any]],
                                      projection: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """自主进攻性资金分配：offensive_opportunity → reallocate increase 加仓 A/B 策略。

        - 目标权重 = 当前目标权重 + boost_step，封顶 max_target（有界进攻，不梭哈）。
        - 进攻观察期冷却：同一策略在 min_interval_cycles 个周期内只加仓一次，
          防止 AGI 连续追高加仓（对应用户「消除追涨杀跌」诉求）。
        - 复用 reallocate 高风险动作：autonomous 模式受全局 Kill Switch 约束，非自主排队。
        """
        if not self._offensive_enabled:
            return []
        if any(
            a.get("type") == "capital_reconciliation_failed"
            for a in (alerts or [])
        ):
            return []
        # 市场状态突变进攻冷却：突变后 cooldown_cycles 个周期内暂停进攻，
        # 等新状态稳定、趋势重新确认后再加仓（对应用户「趋势确认后才开仓」诉求）
        if (
            self._regime_shift_guard_enabled
            and self._last_regime_shift_cycle is not None
            and self._cycle_count >= self._last_regime_shift_cycle
            and self._cycle_count - self._last_regime_shift_cycle < self._regime_shift_cooldown_cycles
        ):
            return []
        # 交易成本感知：手续费侵蚀过高 → 抑制进攻性加仓，降低交易频率
        if self._cost_awareness_enabled and any(
            a.get("type") == "high_trading_cost" for a in (alerts or [])
        ):
            return []
        # 追涨抑制：市场过热（连续上涨过多）→ 暂停进攻性加仓，不追高
        if self._momentum_guard_enabled and any(
            a.get("type") == "market_overheated" for a in (alerts or [])
        ):
            return []
        # 资金利用率过高收敛：敞口过高 → 暂停进攻性加仓，避免进一步放大杠杆
        if self._utilization_guard_enabled and any(
            a.get("type") == "high_capital_utilization" for a in (alerts or [])
        ):
            return []
        # 资金利用率趋势外推：杠杆/敞口持续放大 → 暂停进攻性加仓（事前，与阈值型对称）
        if self._utilization_trend_enabled and any(
            a.get("type") == "utilization_rising" for a in (alerts or [])
        ):
            return []
        # 回撤加速预警：回撤连续加深 → 暂停进攻，防止在趋势恶化时继续放大敞口
        if self._drawdown_accel_enabled and any(
            a.get("type") == "drawdown_accelerating" for a in (alerts or [])
        ):
            return []
        # 连续下跌收敛：权益持续失血 → 暂停进攻（不抄底），等止跌企稳再行动
        if self._downside_momentum_enabled and any(
            a.get("type") == "market_panicking" for a in (alerts or [])
        ):
            return []
        # 组合级尾部风险：组合最深回撤超阈值 → 暂停进攻性加仓，避免放大尾部暴露
        if self._tail_risk_enabled and any(
            a.get("type") == "high_tail_risk" for a in (alerts or [])
        ):
            return []
        # 组合级协同度：协同度低于阈值 → 暂停进攻性加仓（策略相关且一起亏）
        if self._synergy_enabled and any(
            a.get("type") == "low_synergy" for a in (alerts or [])
        ):
            return []
        # 组合级协同度趋势：协同度连续下降 → 暂停进攻性加仓（协同质量劣化）
        if self._synergy_trend_enabled and any(
            a.get("type") == "synergy_deteriorating" for a in (alerts or [])
        ):
            return []
        # 组合级资金效率趋势：资金效率连续下降 → 暂停进攻性加仓（资金利用效率劣化）
        if self._portfolio_efficiency_trend_enabled and any(
            a.get("type") == "efficiency_deteriorating" for a in (alerts or [])
        ):
            return []
        # 组合级风险共振：多维度组合风险同时恶化 → 暂停进攻性加仓（组合级全局收敛）
        if self._portfolio_resonance_enabled and any(
            a.get("type") == "portfolio_risk_resonance" for a in (alerts or [])
        ):
            return []
        # 组合级健康度阈值：组合整体健康度跌破健康线 → 暂停进攻性加仓（组合级健康度差）
        if self._portfolio_health_enabled and any(
            a.get("type") == "portfolio_health_low" for a in (alerts or [])
        ):
            return []
        # 组合级健康度趋势：组合整体健康度连续下降 → 暂停进攻性加仓（温水煮青蛙式衰退）
        if self._portfolio_health_trend_enabled and any(
            a.get("type") == "portfolio_health_deteriorating" for a in (alerts or [])
        ):
            return []
        # 组合级集中度趋势：集中度连续上升 → 暂停进攻性加仓（分散度被侵蚀）
        if self._portfolio_concentration_trend_enabled and any(
            a.get("type") == "portfolio_concentration_rising" for a in (alerts or [])
        ):
            return []
        # 组合级相关性趋势：相关性连续上升 → 暂停进攻性加仓（联动风险加剧）
        if self._portfolio_correlation_trend_enabled and any(
            a.get("type") == "portfolio_correlation_rising" for a in (alerts or [])
        ):
            return []
        # 组合级尾部风险趋势：尾部风险连续加深 → 暂停进攻性加仓（尾部暴露扩大）
        if self._portfolio_tail_risk_trend_enabled and any(
            a.get("type") == "tail_risk_rising" for a in (alerts or [])
        ):
            return []
        # 组合级盈利集中度趋势：盈利来源集中度连续上升 → 暂停进攻性加仓（单一盈利支柱风险加剧）
        if self._profit_concentration_trend_enabled and any(
            a.get("type") == "profit_concentration_rising" for a in (alerts or [])
        ):
            return []
        # 组合多空净敞口失衡：方向性失衡 → 暂停进攻性加仓（避免放大单边敞口）
        if self._net_exposure_enabled and any(
            a.get("type") == "directional_imbalance" for a in (alerts or [])
        ):
            return []
        # 账户级杠杆过高：杠杆逼近上限 → 暂停进攻性加仓（避免进一步放大杠杆、逼近强平）
        if self._account_leverage_enabled and any(
            a.get("type") == "high_account_leverage" for a in (alerts or [])
        ):
            return []
        # 挂单保证金过高：隐性挂单敞口过高 → 暂停进攻性加仓（避免挂单成交后敞口突增）
        if self._pending_margin_enabled and any(
            a.get("type") == "high_pending_margin" for a in (alerts or [])
        ):
            return []
        # 决策记忆质量低：近期决策盈利周期占比过低 → 暂停进攻（避免决策持续失误时继续进攻）
        # 死锁自愈：持续触发 recovery_after_cycles 周期后，不直接 return []，而是设置
        # recovery_boost_scale 缩放 boost_step，允许最小试探开单，给系统恢复出口。
        _dq_recovery_scale: Optional[float] = None
        if self._decision_quality_enabled:
            dq_alert = next(
                (a for a in (alerts or []) if a.get("type") == "decision_quality_low"),
                None,
            )
            if dq_alert is not None:
                if dq_alert.get("recovery_mode"):
                    # 已过冷却期 → 允许最小试探开单（缩放 boost_step）
                    _dq_recovery_scale = self._decision_quality_recovery_scale
                else:
                    return []
        # 组合压力测试失败：尾部场景压力损失超预算 → 暂停进攻（避免放大敞口）
        if self._stress_guard_enabled and any(
            a.get("type") == "stress_test_failed" for a in (alerts or [])
        ):
            return []
        # 进攻与账户可用保证金联动：可用保证金占总资金比例不足 → 暂停进攻加仓，
        # 避免保证金不足时强行加仓被拒/被动减仓（无法度量时放行，向后兼容）
        if self._offensive_margin_check_enabled:
            avail_ratio = self._available_margin_ratio()
            if avail_ratio is not None and avail_ratio < self._offensive_min_available_margin_ratio:
                return []
        # 胜率趋势恶化的策略集合（per-strategy gate）
        # 仅抑制这些策略的进攻加仓，不影响其他健康策略——胜率下降是策略级信号而非市场级
        wr_deteriorating: set = set()
        if self._win_rate_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "win_rate_deteriorating" and _a.get("strategy"):
                    wr_deteriorating.add(str(_a.get("strategy")))
        # 胜率绝对值过低的策略集合（per-strategy gate，胜率阈值维度）
        # 胜率低于阈值（长期低胜率）→ 不继续追高加仓放大低胜率敞口，先降杠杆收敛
        low_win_rate: set = set()
        if self._win_rate_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_win_rate" and _a.get("strategy"):
                    low_win_rate.add(str(_a.get("strategy")))
        # 夏普趋势恶化的策略集合（per-strategy gate，与胜率独立判定）
        # 夏普下降意味着单位风险收益递减，该策略不应继续追高加仓
        sr_deteriorating: set = set()
        if self._sharpe_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "sharpe_deteriorating" and _a.get("strategy"):
                    sr_deteriorating.add(str(_a.get("strategy")))
        # 连续亏损策略集合（per-strategy gate，与胜率/夏普独立判定）
        # 连续亏损达阈值是亏损侧硬信号——该策略不应继续追高加仓放大亏损
        cl_strategies: set = set()
        if self._consecutive_losses_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "strategy_losing_streak" and _a.get("strategy"):
                    cl_strategies.add(str(_a.get("strategy")))
        # 止损率过高的策略集合（per-strategy gate，与连续亏损独立判定）
        # 止损占比过高意味着入场时机差（追高开多/追低开空）——该策略不应继续追高加仓
        high_slr_strategies: set = set()
        if self._stop_loss_frequency_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "high_stop_loss_rate" and _a.get("strategy"):
                    high_slr_strategies.add(str(_a.get("strategy")))
        # 止盈止损比过低的策略集合（per-strategy gate，离场质量维度）
        # 止盈相对止损过少意味着善止损不善止盈（赚的时候不落袋）——该策略不应继续追高加仓
        low_tp_strategies: set = set()
        if self._take_profit_ratio_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_take_profit_ratio" and _a.get("strategy"):
                    low_tp_strategies.add(str(_a.get("strategy")))
        # 盈亏比过低的策略集合（per-strategy gate，单笔盈亏结构维度）
        # 平均盈利相对平均亏损过小（小赚大亏）→ 该策略不应继续追高加仓
        low_wlr_strategies: set = set()
        if self._win_loss_ratio_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_win_loss_ratio" and _a.get("strategy"):
                    low_wlr_strategies.add(str(_a.get("strategy")))
        # 止盈止损盈亏金额比过低的策略集合（per-strategy gate，累计金额仓位结构维度）
        # 止盈累计盈亏相对止损累计亏损过少（赚的时候轻仓、亏的时候重仓）→ 该策略不应继续追高加仓
        low_tppr_strategies: set = set()
        if self._take_profit_pnl_ratio_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_take_profit_pnl_ratio" and _a.get("strategy"):
                    low_tppr_strategies.add(str(_a.get("strategy")))
        # 盈亏比恶化的策略集合（per-strategy gate，与胜率/夏普/连续亏损独立判定）
        # profit_factor 连续下降意味着赢亏幅度比收窄——该策略不应继续追高加仓
        pf_deteriorating: set = set()
        if self._profit_factor_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "profit_factor_deteriorating" and _a.get("strategy"):
                    pf_deteriorating.add(str(_a.get("strategy")))
        # 最大回撤加深的策略集合（per-strategy gate，与前四子独立判定）
        # max_drawdown 连续上升意味着风险深度扩大——该策略不应继续追高加仓放大风险
        mdd_deteriorating: set = set()
        if self._max_drawdown_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "max_drawdown_deteriorating" and _a.get("strategy"):
                    mdd_deteriorating.add(str(_a.get("strategy")))
        # 最大回撤超阈值的策略集合（per-strategy gate，回撤深度阈值维度）
        # max_drawdown 已超阈值（深度回撤）→ 不继续追高加仓放大风险敞口，先降杠杆收敛
        high_mdd: set = set()
        if self._max_drawdown_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "high_max_drawdown" and _a.get("strategy"):
                    high_mdd.add(str(_a.get("strategy")))
        # 回撤持续时间拉长的策略集合（per-strategy gate，与回撤深度独立判定）
        # max_drawdown_duration_hours 连续上升意味着恢复能力下降——该策略不应继续追高加仓
        ddh_deteriorating: set = set()
        if self._drawdown_duration_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "drawdown_duration_deteriorating" and _a.get("strategy"):
                    ddh_deteriorating.add(str(_a.get("strategy")))
        # 资本回报率下降的策略集合（per-strategy gate，与前五子独立判定）
        # pnl_per_capital_pct 连续下降意味着资本配置效率恶化——该策略不应继续追高加仓
        cr_deteriorating: set = set()
        if self._capital_return_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "capital_return_deteriorating" and _a.get("strategy"):
                    cr_deteriorating.add(str(_a.get("strategy")))
        # 资本回报率过低的策略集合（per-strategy gate，资本效率阈值维度）
        # 单位资本产出低于绝对阈值 → 该策略不应继续追高加仓（阈值层，与 cr_deteriorating 趋势层互补）
        low_cr_strategies: set = set()
        if self._capital_return_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "capital_return_low" and _a.get("strategy"):
                    low_cr_strategies.add(str(_a.get("strategy")))
        # 波动率上升的策略集合（per-strategy gate，与前六子独立判定）
        # volatility 连续上升意味着单笔盈亏离散度扩大——该策略不应继续追高加仓放大不确定性
        vol_deteriorating: set = set()
        if self._volatility_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "volatility_deteriorating" and _a.get("strategy"):
                    vol_deteriorating.add(str(_a.get("strategy")))
        # 多守卫共振的策略集合（per-strategy gate，与六子独立判定）
        # 多维度同时衰退是最严重的衰退信号——该策略不应继续追高加仓
        resonance_strategies: set = set()
        if self._resonance_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "multi_guard_resonance" and _a.get("strategy"):
                    resonance_strategies.add(str(_a.get("strategy")))
        # 盈利集中度的主导策略集合（per-strategy gate，组合级维度）
        # 组合盈利过度依赖单一策略 → 不把资金进一步压到该支柱上，避免过度集中
        pc_dominant: set = set()
        if self._profit_concentration_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "profit_concentration" and _a.get("strategy"):
                    pc_dominant.add(str(_a.get("strategy")))
        # 浮盈占比过高的策略集合（per-strategy gate，收益侧盈利质量维度）
        # 账面盈利主要靠浮盈支撑 → 不继续加仓放大浮盈暴露，先锁定浮盈
        upr_concentrated: set = set()
        if self._unrealized_profit_ratio_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "unrealized_profit_concentration" and _a.get("strategy"):
                    upr_concentrated.add(str(_a.get("strategy")))
        # 浮盈占比持续上升的策略集合（per-strategy gate，收益侧盈利质量趋势维度）
        # 账面盈利越来越依赖浮盈 → 不继续追高加仓放大浮盈暴露，先锁定浮盈
        upr_rising: set = set()
        if self._unrealized_profit_ratio_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "unrealized_profit_ratio_rising" and _a.get("strategy"):
                    upr_rising.add(str(_a.get("strategy")))
        # 浮亏加深的策略集合（per-strategy gate，亏损侧趋势维度）
        # 浮亏连续加深 → 不继续追高加仓放大浮亏暴露，先止损收敛
        uld_deteriorating: set = set()
        if self._unrealized_loss_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "unrealized_loss_deteriorating" and _a.get("strategy"):
                    uld_deteriorating.add(str(_a.get("strategy")))
        # 手续费侵蚀过高的策略集合（per-strategy gate，交易频率维度）
        # 单策略交易过频消耗资金 → 不继续追高加仓放大换手，先降频收敛
        high_fee_strategies: set = set()
        if self._strategy_fee_ratio_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "high_strategy_fee" and _a.get("strategy"):
                    high_fee_strategies.add(str(_a.get("strategy")))
        # 手续费率持续上升的策略集合（per-strategy gate，交易频率趋势维度）
        # 手续费率连续上升 → 不继续追高加仓放大换手，先降频收敛
        high_fee_rising: set = set()
        if self._strategy_fee_ratio_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "strategy_fee_ratio_rising" and _a.get("strategy"):
                    high_fee_rising.add(str(_a.get("strategy")))
        # 资金费侵蚀过高的策略集合（per-strategy gate，持仓时间成本维度）
        # 单策略持仓过久被 funding 持续侵蚀 → 不继续追高加仓放大持仓敞口，先收敛持仓
        high_funding_strategies: set = set()
        if self._funding_cost_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "high_funding_cost" and _a.get("strategy"):
                    high_funding_strategies.add(str(_a.get("strategy")))
        # 资金费率持续上升的策略集合（per-strategy gate，持仓时间成本趋势维度）
        # 资金费率连续上升 → 不继续追高加仓放大持仓敞口，先收敛持仓（持仓时间成本事前预警）
        funding_rising: set = set()
        if self._funding_cost_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "funding_cost_rising" and _a.get("strategy"):
                    funding_rising.add(str(_a.get("strategy")))
        # 执行质量成本过高的策略集合（per-strategy gate，执行成本维度）
        # 单策略滑点/点差侵蚀过高（下单执行质量差）→ 不继续追高加仓放大敞口，先改善执行质量
        high_exec_cost_strategies: set = set()
        if self._execution_cost_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "high_execution_cost" and _a.get("strategy"):
                    high_exec_cost_strategies.add(str(_a.get("strategy")))
        # 执行成本率持续上升的策略集合（per-strategy gate，执行质量趋势维度）
        # 执行成本率连续上升 → 不继续追高加仓放大滑点敞口，先收敛（执行质量事前预警）
        exec_cost_rising: set = set()
        if self._execution_cost_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "execution_cost_rising" and _a.get("strategy"):
                    exec_cost_rising.add(str(_a.get("strategy")))
        # 多空方向失衡的策略集合（per-strategy gate，方向判断质量维度）
        # 单方向持续逆势亏损 → 不继续追高加仓放大逆势方向敞口，先降杠杆收敛
        imbalanced_strategies: set = set()
        if self._long_short_imbalance_enabled:
            for _a in (alerts or []):
                if _a.get("type") in ("long_side_losing", "short_side_losing") and _a.get("strategy"):
                    imbalanced_strategies.add(str(_a.get("strategy")))
        # 方向偏好失衡（单边笔数占比过高）→ 不继续追高加仓放大单边敞口，先降杠杆收敛
        direction_bias_strategies: set = set()
        if self._direction_bias_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "direction_bias" and _a.get("strategy"):
                    direction_bias_strategies.add(str(_a.get("strategy")))
        # PnL 动量趋势恶化的策略集合（per-strategy gate，收益趋势维度）
        # 近期（7日）PnL 相对中期（30日）持续收敛 → 盈利动能衰减 → 不继续追高加仓放大敞口
        pnl_momentum_deteriorating: set = set()
        if self._pnl_momentum_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "pnl_momentum_deteriorating" and _a.get("strategy"):
                    pnl_momentum_deteriorating.add(str(_a.get("strategy")))
        # PnL 动量衰竭的策略集合（per-strategy gate，增长动能衰竭维度）
        # 近期（7日）动量相对中期（30日）衰减到阈值以下 → 不继续追高加仓放大动能衰竭敞口
        pnl_momentum_faded_strategies: set = set()
        if self._pnl_momentum_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "pnl_momentum_faded" and _a.get("strategy"):
                    pnl_momentum_faded_strategies.add(str(_a.get("strategy")))
        # 单笔期望值持续下降的策略集合（per-strategy gate，交易质量维度）
        # pnl_per_trade 连续下降意味着每笔交易价值持续萎缩 → 该策略不应继续追高加仓
        pptr_deteriorating: set = set()
        if self._pnl_per_trade_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "pnl_per_trade_deteriorating" and _a.get("strategy"):
                    pptr_deteriorating.add(str(_a.get("strategy")))
        # 单笔期望值低于阈值的策略集合（per-strategy gate，单笔期望值阈值维度）
        # pnl_per_trade 低于阈值（每笔无正期望）→ 不继续追高加仓放大低质量敞口，先降杠杆收敛
        low_ppt: set = set()
        if self._pnl_per_trade_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_pnl_per_trade" and _a.get("strategy"):
                    low_ppt.add(str(_a.get("strategy")))
        # 推算预期为负的策略集合（per-strategy gate，前瞻期望维度）
        # 该策略未来 horizon 期望亏损 → 不追高加仓放大亏损敞口
        negative_projection_strategies: set = set()
        # bear_case fail-closed 策略集合（per-strategy gate，下行风险维度）
        # 该策略悲观场景 horizon 亏损超过 fail_closed_loss_threshold × equity → 不追高加仓放大下行敞口
        bear_case_fail_closed_strategies: set = set()
        if self._pnl_projection_enabled and projection and projection.get("available"):
            # 权益基准：从 decision 的 allocation_plan 间接取 total_equity
            _eq_base = 0.0
            _ap = decision.get("allocation_plan") if isinstance(decision, dict) else None
            if isinstance(_ap, dict):
                _eq_base = safe_float(_ap.get("total_equity"), 0.0)
            _bear_threshold_abs = -abs(
                safe_float(self._projection_fail_closed_loss, 0.05)
            ) * max(_eq_base, 0.0)
            for _n, _sp in (projection.get("per_strategy") or {}).items():
                if safe_float(_sp.get("corrected_expect"), 0.0) < -self._offensive_projection_loss_threshold:
                    negative_projection_strategies.add(str(_n))
                # bear_case horizon 低于阈值 → 加入 fail-closed gate
                # _eq_base<=0 时阈值退化为 0，仅 bear_case_horizon<0 即触发（安全降级）
                if safe_float(_sp.get("bear_case_horizon"), 0.0) < _bear_threshold_abs:
                    bear_case_fail_closed_strategies.add(str(_n))
        # 边际盈亏持续为负的策略集合（per-strategy gate，持续失血维度）
        # delta_pnl 连续为负意味着策略最近持续失血 → 该策略不应继续追高加仓
        dp_deteriorating: set = set()
        if self._delta_pnl_trend_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "delta_pnl_deteriorating" and _a.get("strategy"):
                    dp_deteriorating.add(str(_a.get("strategy")))
        # 单周期亏损急跌的策略集合（per-strategy gate，急跌尖峰维度）
        # delta_pnl 单周期大额急跌（突发大幅亏损）→ 该策略不应继续追高加仓放大急跌敞口
        delta_pnl_spike_strategies: set = set()
        if self._delta_pnl_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "delta_pnl_spike" and _a.get("strategy"):
                    delta_pnl_spike_strategies.add(str(_a.get("strategy")))
        # 风险调整后贡献过低的策略集合（per-strategy gate，风险收益比维度）
        # 盈利相对回撤过少（小赚大扛）→ 该策略不应继续追高加仓放大风险
        low_rac_strategies: set = set()
        if self._risk_adjusted_contribution_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_risk_adjusted_contribution" and _a.get("strategy"):
                    low_rac_strategies.add(str(_a.get("strategy")))
        # 闲置策略集合（per-strategy gate，资金闲置维度）
        # 曾活跃但长时间未交易 → 该策略不应继续追高加仓，先回收闲置资金
        stale_strategies: set = set()
        if self._strategy_staleness_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "strategy_stale" and _a.get("strategy"):
                    stale_strategies.add(str(_a.get("strategy")))
        # 健康度骤降的策略集合（per-strategy gate，健康恶化急信号维度）
        # 健康度单周期暴跌 → 该策略不应继续追高加仓，先降杠杆收敛
        health_crash_strategies: set = set()
        if self._health_crash_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "health_crash" and _a.get("strategy"):
                    health_crash_strategies.add(str(_a.get("strategy")))
        # 波动率超预算的策略集合（per-strategy gate，波动率绝对阈值维度）
        # 单笔盈亏标准差超预算 → 该策略不应继续追高加仓放大不确定性
        vol_budget_strategies: set = set()
        if self._volatility_budget_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "volatility_over_budget" and _a.get("strategy"):
                    vol_budget_strategies.add(str(_a.get("strategy")))
        # 负夏普策略集合（per-strategy gate，风险调整后负收益维度）
        # 夏普为负（风险调整后负收益）→ 该策略不应继续追高加仓放大风险敞口
        negative_sharpe_strategies: set = set()
        if self._sharpe_ratio_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "negative_sharpe" and _a.get("strategy"):
                    negative_sharpe_strategies.add(str(_a.get("strategy")))
        # 盈亏比过低策略集合（per-strategy gate，已实现净亏损维度）
        # 盈亏比<1（总亏损超过总盈利）→ 该策略不应继续追高加仓放大亏损敞口
        low_profit_factor_strategies: set = set()
        if self._profit_factor_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "low_profit_factor" and _a.get("strategy"):
                    low_profit_factor_strategies.add(str(_a.get("strategy")))
        # 回撤持续过久策略集合（per-strategy gate，资金时间价值维度）
        # 最长回撤持续过久（恢复能力差）→ 该策略不应继续追高加仓放大被套牢资金
        long_drawdown_duration_strategies: set = set()
        if self._drawdown_duration_guard_enabled:
            for _a in (alerts or []):
                if _a.get("type") == "long_drawdown_duration" and _a.get("strategy"):
                    long_drawdown_duration_strategies.add(str(_a.get("strategy")))
        actions: List[Dict[str, Any]] = []
        # ── 进攻归因周期过期（TTL）预清理 ──
        # 归因基线超过 attribution_ttl_cycles 未触发止盈/止损则自动清除，
        # 避免陈旧 entry_pnl 长期阻塞重新进攻（TTL=0 表示永不过期，向后兼容）。
        if self._offensive_attribution_ttl_cycles > 0 and self._offensive_attribution_cycle:
            for _name in list(self._offensive_attribution_cycle.keys()):
                _set_cycle = self._offensive_attribution_cycle.get(_name)
                if _set_cycle is not None and self._cycle_count - _set_cycle > self._offensive_attribution_ttl_cycles:
                    self._offensive_attribution.pop(_name, None)
                    self._offensive_attribution_cycle.pop(_name, None)
        # ── 进攻止盈回落预扫描 ──
        # 上次进攻加仓后策略累计盈亏超过阈值 → 落袋为安，减仓回落，
        # 闭环「进攻加仓→盈利达标→自动回落」，避免进攻敞口永远不收缩。
        profit_taken: set = set()
        if self._offensive_profit_take_enabled and self._offensive_attribution:
            for pt_name, entry_pnl in list(self._offensive_attribution.items()):
                pt_metrics = (decision.get("strategy_metrics") or {}).get(pt_name) or {}
                pt_current_pnl = safe_float(pt_metrics.get("total_pnl"), 0.0)
                pt_gain = pt_current_pnl - entry_pnl
                # 入场价快照模式：用当前价 vs 入场均价计算收益（更精准，不受历史仓位干扰）
                if self._offensive_entry_price_enabled and pt_name in self._offensive_entry_prices:
                    _epx = self._offensive_entry_prices[pt_name]
                    _cpx = safe_float(pt_metrics.get("current_price"), 0.0)
                    if _epx > 0 and _cpx > 0:
                        _pct = (_cpx - _epx) / _epx
                        pt_gain = _pct * self._offensive_profit_take_pnl_threshold * 2
                if pt_gain >= self._offensive_profit_take_pnl_threshold:
                    pt_base = self._base_weight_for(decision, pt_name)
                    # 阶梯式减仓：超出阈值越多，减仓幅度越大（多赚多减），封顶 revert_max_multiplier
                    pt_over_ratio = pt_gain / max(0.01, self._offensive_profit_take_pnl_threshold)
                    pt_mult = min(self._offensive_profit_take_revert_max_mult, pt_over_ratio)
                    pt_revert = self._offensive_profit_take_revert_step * pt_mult
                    pt_target = max(0.0, pt_base - pt_revert)
                    if pt_target < pt_base:
                        actions.append({
                            "type": "reallocate",
                            "strategy": pt_name,
                            "action": "decrease",
                            "target_allocation": pt_target,
                            "reason": (
                                f"offensive_allocation: 止盈回落 策略{pt_name}"
                                f"盈利{pt_gain:.2f}≥阈值{self._offensive_profit_take_pnl_threshold:.2f}"
                                f"，减仓回落到{pt_target:.1%}"
                            ),
                        })
                    # 无论是否生成动作，止盈后清除该策略的进攻归因（不再追踪已了结的进攻）
                    # 强化学习正反馈：止盈=上次进攻决策正确→EMA 记 +1，下次加大 boost
                    self._update_offensive_feedback(pt_name, 1.0, pnl_amount=pt_gain)
                    del self._offensive_attribution[pt_name]
                    self._offensive_attribution_cycle.pop(pt_name, None)
                    # 止盈了结 → 连续进攻计数归零（重新开始累积）
                    self._offensive_consecutive.pop(pt_name, None)
                    # 连续盈利加速：连胜+1、连亏归零
                    self._offensive_streak_wins[pt_name] = self._offensive_streak_wins.get(pt_name, 0) + 1
                    self._offensive_streak_losses.pop(pt_name, None)
                    # 序列学习：止盈=对，记录 1 到历史序列
                    if self._offensive_sequence_learning_enabled:
                        _seq = self._offensive_sequence_history.get(pt_name)
                        if _seq is None:
                            _seq = deque(maxlen=self._offensive_sequence_ngram)
                            self._offensive_sequence_history[pt_name] = _seq
                        _seq.append(1)
                    # 止盈了结 → 清除入场价快照
                    self._offensive_entry_prices.pop(pt_name, None)
                    # 记录止盈冷却周期：cooldown_cycles 内禁止重新进攻该策略
                    self._offensive_profit_take_cooldown[pt_name] = self._cycle_count
                    profit_taken.add(pt_name)
        # ── 进攻止损回落预扫描 ──
        # 上次进攻加仓后策略累计亏损超过阈值 → 止损减仓回落，
        # 与止盈回落对称，闭环进攻风控，避免亏损敞口持续放大。
        if self._offensive_stop_loss_enabled and self._offensive_attribution:
            for sl_name, sl_entry_pnl in list(self._offensive_attribution.items()):
                if sl_name in profit_taken:
                    continue
                sl_metrics = (decision.get("strategy_metrics") or {}).get(sl_name) or {}
                sl_current_pnl = safe_float(sl_metrics.get("total_pnl"), 0.0)
                sl_loss = sl_entry_pnl - sl_current_pnl  # 正数 = 亏损量
                # 入场价快照模式：用当前价 vs 入场均价计算亏损（更精准）
                if self._offensive_entry_price_enabled and sl_name in self._offensive_entry_prices:
                    _epx = self._offensive_entry_prices[sl_name]
                    _cpx = safe_float(sl_metrics.get("current_price"), 0.0)
                    if _epx > 0 and _cpx > 0:
                        _pct = (_epx - _cpx) / _epx
                        sl_loss = _pct * self._offensive_stop_loss_pnl_threshold * 2
                if sl_loss >= self._offensive_stop_loss_pnl_threshold:
                    sl_base = self._base_weight_for(decision, sl_name)
                    # 阶梯式减仓：超出阈值越多，减仓幅度越大（多亏多减、快速止血），封顶 revert_max_multiplier
                    sl_over_ratio = sl_loss / max(0.01, self._offensive_stop_loss_pnl_threshold)
                    sl_mult = min(self._offensive_stop_loss_revert_max_mult, sl_over_ratio)
                    sl_revert = self._offensive_stop_loss_revert_step * sl_mult
                    sl_target = max(0.0, sl_base - sl_revert)
                    if sl_target < sl_base:
                        actions.append({
                            "type": "reallocate",
                            "strategy": sl_name,
                            "action": "decrease",
                            "target_allocation": sl_target,
                            "reason": (
                                f"offensive_allocation: 止损回落 策略{sl_name}"
                                f"亏损{sl_loss:.2f}≥阈值{self._offensive_stop_loss_pnl_threshold:.2f}"
                                f"，减仓回落到{sl_target:.1%}"
                            ),
                        })
                    del self._offensive_attribution[sl_name]
                    self._offensive_attribution_cycle.pop(sl_name, None)
                    # 强化学习负反馈：止损=上次进攻决策错误→EMA 记 -1，下次缩小 boost
                    self._update_offensive_feedback(sl_name, -1.0, pnl_amount=-sl_loss)
                    # 止损了结 → 连续进攻计数归零（重新开始累积）
                    self._offensive_consecutive.pop(sl_name, None)
                    # 连续亏损加速：连亏+1、连胜归零
                    self._offensive_streak_losses[sl_name] = self._offensive_streak_losses.get(sl_name, 0) + 1
                    self._offensive_streak_wins.pop(sl_name, None)
                    # 序列学习：止损=错，记录 0 到历史序列
                    if self._offensive_sequence_learning_enabled:
                        _seq = self._offensive_sequence_history.get(sl_name)
                        if _seq is None:
                            _seq = deque(maxlen=self._offensive_sequence_ngram)
                            self._offensive_sequence_history[sl_name] = _seq
                        _seq.append(0)
                    # 止损了结 → 清除入场价快照
                    self._offensive_entry_prices.pop(sl_name, None)
                    # 记录止损冷却周期：cooldown_cycles 内禁止重新进攻该策略
                    self._offensive_stop_loss_cooldown[sl_name] = self._cycle_count
                    profit_taken.add(sl_name)
        # 账户级总进攻敞口：当前分配计划所有策略目标权重之和，作为加仓封顶的基数。
        # 随本轮每次加仓累加（每次加仓抬升组合总权重 boost_step），突破上限即停。
        # 注意：本轮止盈/止损减仓不抵扣基数——「刚止损就补仓」正是冷却守卫要禁止的，
        # 故保持基数保守（不减），避免同一周期内止损减仓又立刻被进攻加仓对冲掉。
        total_alloc = self._total_alloc_weight(decision)
        for alert in alerts or []:
            if alert.get("type") != "offensive_opportunity":
                continue
            boost_step = safe_float(alert.get("boost_step"), self._offensive_boost_step)
            # 震荡市进攻参数独立化：mode == range_bound 时用独立的 max_target/cooldown
            is_range_mode = alert.get("mode") == "range_bound"
            max_target = (self._offensive_range_bound_max_target if is_range_mode
                          else self._offensive_max_target)
            min_interval = (self._offensive_range_bound_min_interval_cycles if is_range_mode
                            else self._offensive_min_interval_cycles)
            # 自适应风险偏好：权益上升→接近全额进攻；下跌→按 min_boost_ratio 收敛
            if self._adaptive_risk_enabled:
                appetite = self._risk_appetite()
                boost_step *= (self._adaptive_risk_min_boost_ratio
                               + (1.0 - self._adaptive_risk_min_boost_ratio) * appetite)
            # 决策质量死锁自愈：持续触发 recovery_after_cycles 周期后，
            # 按 recovery_boost_scale 缩放 boost_step，允许最小试探开单
            if _dq_recovery_scale is not None:
                boost_step *= _dq_recovery_scale
            # 进攻最小增幅保护：缩放后加仓幅度过小 → 跳过整个告警（微调徒耗手续费，
            # 且避免污染归因/冷却/连续计数状态——这些微动作本会被 cost_guard 过滤）。
            if self._offensive_min_boost_delta > 0 and boost_step < self._offensive_min_boost_delta:
                continue
            for name in (alert.get("strategies") or []):
                # 震荡市进攻分桶：不同交易模式用不同 boost_step（覆盖 alert 默认值）
                _alert_boost = safe_float(alert.get("boost_step"), self._offensive_boost_step)
                if is_range_mode and self._offensive_range_buckets_enabled:
                    for _bucket_name, _bucket_cfg in self._offensive_range_buckets.items():
                        if name in _bucket_cfg.get("strategies", set()):
                            _alert_boost = _bucket_cfg["boost_step"]
                            break
                # 震荡市冷启动试探：冷启动候选统一按 cold_start_scale 缩放（含分桶覆盖后）
                if str(name) in (alert.get("cold_start") or []):
                    _alert_boost *= max(0.0, min(1.0, safe_float(
                        getattr(self, "_offensive_range_bound_cold_start_scale", 0.5), 0.5)))
                # 观察期冷却：距上次进攻不足 min_interval 个周期则跳过
                # 连续盈利加速：连胜→缩短冷却；连续亏损→延长冷却
                _eff_min_interval = min_interval
                if self._offensive_streak_enabled:
                    _streak_w = self._offensive_streak_wins.get(str(name), 0)
                    _streak_l = self._offensive_streak_losses.get(str(name), 0)
                    _streak_adj = min(
                        self._offensive_streak_max_adj,
                        _streak_w * self._offensive_streak_win_reduce
                        - _streak_l * self._offensive_streak_loss_extend,
                    )
                    _eff_min_interval = max(1, min_interval + _streak_adj)
                # （首次进攻 last is None，始终放行）
                last = self._last_offensive_cycle.get(str(name))
                if last is not None and self._cycle_count - last < _eff_min_interval:
                    continue
                # 本周期已止盈/止损回落 → 不在同周期重新加仓（避免「减了又加」自相矛盾）
                if str(name) in profit_taken:
                    continue
                # 止损后冷却期：刚亏了钱不加仓，避免频繁交易消耗资金
                sl_cd = self._offensive_stop_loss_cooldown.get(str(name))
                if sl_cd is not None and self._cycle_count - sl_cd < self._offensive_stop_loss_cooldown_cycles:
                    continue
                # 止盈后冷却期：刚止盈就再进同样是追涨，避免频繁交易消耗资金
                pt_cd = self._offensive_profit_take_cooldown.get(str(name))
                if pt_cd is not None and self._cycle_count - pt_cd < self._offensive_profit_take_cooldown_cycles:
                    continue
                # 决策震荡抑制：该策略最近刚被防守性减仓 → 不立即重新加仓（减了又加振荡）
                dr_cd = self._last_defensive_reduce_cycle.get(str(name))
                if (self._oscillation_enabled
                        and dr_cd is not None
                        and self._cycle_count - dr_cd < self._oscillation_cooldown_cycles):
                    continue
                # 胜率趋势恶化：该策略胜率连续下降 → 不追高加仓（per-strategy gate）
                if str(name) in wr_deteriorating:
                    continue
                # 胜率绝对值过低：该策略胜率低于阈值（长期低胜率）→ 不追高加仓（per-strategy gate）
                if str(name) in low_win_rate:
                    continue
                # 夏普趋势恶化：该策略夏普连续下降 → 不追高加仓（per-strategy gate）
                if str(name) in sr_deteriorating:
                    continue
                # 连续亏损：该策略 consecutive_losses 达阈值 → 不追高加仓（per-strategy gate）
                if str(name) in cl_strategies:
                    continue
                # 止损率过高：该策略入场时机差 → 不追高加仓（per-strategy gate）
                if str(name) in high_slr_strategies:
                    continue
                # 止盈止损比过低：该策略离场质量差（善止损不善止盈） → 不追高加仓（per-strategy gate）
                if str(name) in low_tp_strategies:
                    continue
                # 盈亏比过低：该策略平均盈利相对平均亏损过小（小赚大亏）→ 不追高加仓（per-strategy gate）
                if str(name) in low_wlr_strategies:
                    continue
                # 止盈止损盈亏金额比过低：该策略赚的时候轻仓、亏的时候重仓 → 不追高加仓（per-strategy gate）
                if str(name) in low_tppr_strategies:
                    continue
                # 盈亏比恶化：该策略 profit_factor 连续下降 → 不追高加仓（per-strategy gate）
                if str(name) in pf_deteriorating:
                    continue
                # 最大回撤加深：该策略 max_drawdown 连续上升 → 不追高加仓（per-strategy gate）
                if str(name) in mdd_deteriorating:
                    continue
                # 最大回撤超阈值：该策略深度回撤 → 不追高加仓放大风险敞口（per-strategy gate）
                if str(name) in high_mdd:
                    continue
                # 回撤持续时间拉长：该策略恢复能力下降 → 不追高加仓（per-strategy gate）
                if str(name) in ddh_deteriorating:
                    continue
                # 资本回报率下降：该策略 pnl_per_capital_pct 连续下降 → 不追高加仓（per-strategy gate）
                if str(name) in cr_deteriorating:
                    continue
                # 资本回报率过低：该策略单位资本产出低于绝对阈值 → 不追高加仓（per-strategy gate）
                if str(name) in low_cr_strategies:
                    continue
                # 波动率上升：该策略 volatility 连续上升 → 不追高加仓（per-strategy gate）
                if str(name) in vol_deteriorating:
                    continue
                # 多守卫共振：该策略多维度同时衰退 → 不追高加仓（per-strategy gate）
                if str(name) in resonance_strategies:
                    continue
                # 盈利集中度：该策略是组合盈利支柱 → 不追高加仓（组合级 per-strategy gate）
                if str(name) in pc_dominant:
                    continue
                # 浮盈占比过高：该策略账面盈利靠浮盈支撑 → 不追高加仓放大浮盈暴露（per-strategy gate）
                if str(name) in upr_concentrated:
                    continue
                # 浮盈占比持续上升：该策略盈利越来越依赖浮盈 → 不追高加仓放大浮盈暴露（per-strategy gate）
                if str(name) in upr_rising:
                    continue
                # 浮亏加深：该策略浮亏连续加深 → 不追高加仓放大浮亏暴露（per-strategy gate）
                if str(name) in uld_deteriorating:
                    continue
                # 手续费侵蚀过高：该策略交易过频 → 不追高加仓放大换手（per-strategy gate）
                if str(name) in high_fee_strategies:
                    continue
                # 手续费率持续上升：该策略交易成本侵蚀加剧 → 不追高加仓放大换手（per-strategy gate）
                if str(name) in high_fee_rising:
                    continue
                # 资金费侵蚀过高：该策略持仓过久被 funding 持续侵蚀 → 不追高加仓放大持仓（per-strategy gate）
                if str(name) in high_funding_strategies:
                    continue
                # 资金费率持续上升：该策略持仓时间成本侵蚀加剧 → 不追高加仓放大持仓（per-strategy gate）
                if str(name) in funding_rising:
                    continue
                # 执行质量成本过高：该策略滑点/点差侵蚀过大 → 不追高加仓放大敞口（per-strategy gate）
                if str(name) in high_exec_cost_strategies:
                    continue
                # 执行成本率持续上升：该策略执行质量持续恶化 → 不追高加仓放大滑点敞口（per-strategy gate）
                if str(name) in exec_cost_rising:
                    continue
                # 多空方向失衡：该策略单方向持续逆势亏损 → 不追高加仓放大逆势敞口（per-strategy gate）
                if str(name) in imbalanced_strategies:
                    continue
                # 方向偏好失衡：该策略单边笔数占比过高（方向单一）→ 不追高加仓放大单边敞口（per-strategy gate）
                if str(name) in direction_bias_strategies:
                    continue
                # PnL 动量趋势恶化：该策略近期盈利动能持续衰减 → 不追高加仓放大敞口（per-strategy gate）
                if str(name) in pnl_momentum_deteriorating:
                    continue
                # PnL 动量衰竭：该策略近期动能相对中期衰减到阈值以下 → 不追高加仓放大动能衰竭敞口（per-strategy gate）
                if str(name) in pnl_momentum_faded_strategies:
                    continue
                # 单笔期望值持续下降：该策略每笔交易价值持续萎缩 → 不追高加仓放大敞口（per-strategy gate）
                if str(name) in pptr_deteriorating:
                    continue
                # 单笔期望值低于阈值：该策略每笔无正期望（交易质量差）→ 不追高加仓放大低质量敞口（per-strategy gate）
                if str(name) in low_ppt:
                    continue
                # 推算预期为负：该策略未来 horizon 期望亏损 → 不追高加仓放大亏损敞口（per-strategy gate）
                if str(name) in negative_projection_strategies:
                    continue
                # bear_case fail-closed：该策略悲观场景 horizon 亏损超过阈值 → 不追高加仓放大下行敞口（per-strategy gate）
                if str(name) in bear_case_fail_closed_strategies:
                    continue
                # 边际盈亏持续为负：该策略最近持续失血 → 不追高加仓放大敞口（per-strategy gate）
                if str(name) in dp_deteriorating:
                    continue
                # 单周期亏损急跌：该策略单周期大额急跌（突发大幅亏损）→ 不追高加仓放大急跌敞口（per-strategy gate）
                if str(name) in delta_pnl_spike_strategies:
                    continue
                # 风险调整后贡献过低：该策略盈利相对回撤过少（小赚大扛）→ 不追高加仓放大风险（per-strategy gate）
                if str(name) in low_rac_strategies:
                    continue
                # 闲置策略：该策略长时间未交易 → 不追高加仓，先回收闲置资金（per-strategy gate）
                if str(name) in stale_strategies:
                    continue
                # 健康度骤降：该策略健康度单周期暴跌 → 不追高加仓，先降杠杆收敛（per-strategy gate）
                if str(name) in health_crash_strategies:
                    continue
                # 波动率超预算：该策略单笔盈亏标准差过大 → 不追高加仓放大不确定性（per-strategy gate）
                if str(name) in vol_budget_strategies:
                    continue
                # 负夏普：该策略风险调整后负收益 → 不追高加仓放大风险敞口（per-strategy gate）
                if str(name) in negative_sharpe_strategies:
                    continue
                # 盈亏比过低：该策略总亏损超过总盈利（已实现净亏损）→ 不追高加仓放大亏损敞口（per-strategy gate）
                if str(name) in low_profit_factor_strategies:
                    continue
                # 回撤持续过久：该策略最长回撤持续过久（恢复能力差）→ 不追高加仓放大被套牢资金（per-strategy gate）
                if str(name) in long_drawdown_duration_strategies:
                    continue
                # 连续进攻次数上限：无了结（未经历止盈/止损/防守减仓）连续加仓达上限 → 暂停，
                # 防止无了结地一路追高加仓（max_consecutive_offenses=0 表示不限）
                if self._offensive_max_consecutive > 0:
                    consec = self._offensive_consecutive.get(str(name), 0)
                    if consec >= self._offensive_max_consecutive:
                        continue
                # 决策效果归因：上次加仓后该策略累计盈亏转差 → 上次决策错误，本次不追高加仓
                metrics = (decision.get("strategy_metrics") or {}).get(name) or {}
                current_pnl = safe_float(metrics.get("total_pnl"), 0.0)
                entry_pnl = self._offensive_attribution.get(str(name))
                if entry_pnl is not None and current_pnl < entry_pnl:
                    continue
                base = self._base_weight_for(decision, name)
                # 进攻封顶守卫：当前目标权重已达/超过 max_target 时，进攻加仓无意义
                # （target = min(base+boost, max_target) 会 ≤ base，实际是减仓甚至反向），
                # 直接跳过，避免生成「标记 increase 实为 decrease」的无效动作。
                if base >= max_target:
                    continue
                # 账户级总进攻敞口封顶：本轮加仓后组合总权重突破 max_total_allocation 时跳过，
                # 避免多策略火力集中叠加把组合推到超配/杠杆状态（账户级总敞口守卫）。
                # 强化学习反馈缩放：该策略历史进攻胜率→调整 boost（对的加大、错的缩小）
                rl_mult = self._offensive_feedback_multiplier(str(name))
                strategy_boost = _alert_boost * rl_mult
                # 进攻方向自然对冲：组合净敞口偏多时优先加空策略、偏空时优先加多策略
                if self._offensive_natural_hedging_enabled:
                    _ne = _coerce_dict(decision.get("net_exposure"))
                    _long_e = safe_float(_ne.get("long"), 0.0)
                    _short_e = safe_float(_ne.get("short"), 0.0)
                    _gross_e = _long_e + _short_e
                    if _gross_e > 0:
                        _imbalance = (_long_e - _short_e) / _gross_e
                        _strat_dir = safe_float(metrics.get("direction_bias"), 0.0)
                        if abs(_imbalance) > self._offensive_natural_hedging_threshold:
                            if (_imbalance > 0 and _strat_dir < 0) or (
                                    _imbalance < 0 and _strat_dir > 0):
                                strategy_boost *= self._offensive_natural_hedging_mult
                # 进攻质量分数缩放：alert 携带的 quality_scores[name] → boost 倍率，
                # 质量越高加仓幅度越大（精准匹配信号质量，避免一刀切固定加仓）。
                # 与 momentum_mult / rl_mult / projection_mult 乘法叠加，各管一个维度。
                if self._offensive_quality_score_enabled:
                    _qs = safe_float(
                        (alert.get("quality_scores") or {}).get(str(name)), 0.5)
                    strategy_boost *= self._offense_quality_multiplier(_qs)
                # 进攻力度胜率自适应：按策略 win_rate 缩放 boost，
                # 胜率越高进攻倍率越大、胜率越低越收敛试探（策略级维度）。
                # 传原始值（保留 None 语义），缺失/NaN 在 helper 内回退中性 1.0。
                if self._offensive_win_rate_scaling_enabled:
                    strategy_boost *= self._offensive_win_rate_multiplier(
                        metrics.get("win_rate"))
                # 推算缩放：正期望高置信→加大 boost；负期望→缩小（前瞻期望维度）
                if self._pnl_projection_enabled and projection and projection.get("available"):
                    _sp = (projection.get("per_strategy") or {}).get(str(name)) or {}
                    _proj_mult = self._projection_boost_scale(
                        _sp.get("corrected_expect"), _sp.get("confidence"))
                    strategy_boost *= _proj_mult
                # 跨周期进攻序列学习：N-gram 预测下次进攻方向，连续对→加大、连续错→缩小
                if self._offensive_sequence_learning_enabled:
                    strategy_boost *= self._sequence_learning_multiplier(str(name))
                # 进攻最小硬门控：策略级 strategy_boost 低于阈值 → 完全阻止该策略进攻
                # （微调徒耗手续费且污染归因状态）。与 alert 级 min_boost_delta 叠加。
                if self._offensive_hard_gate_enabled and strategy_boost < self._offensive_hard_gate_min_boost:
                    continue
                if total_alloc + strategy_boost > self._offensive_max_total_allocation:
                    continue
                target = min(base + strategy_boost, max_target)
                actions.append({
                    "type": "reallocate",
                    "strategy": name,
                    "action": "increase",
                    "target_allocation": target,
                    "reason": (
                        f"offensive_allocation: {'震荡市高抛低吸' if is_range_mode else '趋势确认'}"
                        f"+健康策略 {name}，进攻加仓到 {target:.1%}"
                    ),
                })
                self._last_offensive_cycle[str(name)] = self._cycle_count
                self._offensive_attribution[str(name)] = current_pnl
                # 记录归因基线写入周期号（供 TTL 过期清理），并累计连续进攻次数
                self._offensive_attribution_cycle[str(name)] = self._cycle_count
                self._offensive_consecutive[str(name)] = self._offensive_consecutive.get(str(name), 0) + 1
                # 入场价快照：记录进攻时的入场均价（供 TP/SL 精准判断）
                if self._offensive_entry_price_enabled:
                    _entry_px = safe_float(metrics.get("entry_avg_price"), 0.0)
                    if _entry_px > 0:
                        self._offensive_entry_prices[str(name)] = _entry_px
                # 累计本轮已加仓抬升的组合总权重，供后续策略的账户级总敞口封顶判断
                total_alloc += strategy_boost
        return actions


    def _update_offensive_feedback(self, strategy: str, outcome: float,
                                     pnl_amount: float = 0.0) -> None:
        """强化学习反馈更新：outcome=+1（止盈/正确）或 -1（止损/错误），
        用 EMA 平滑为滚动分数 [-1,1]，存入 _offensive_feedback_score。
        首次记录直接取 outcome（无历史基线时 EMA 从 0 开始会过度平滑首样本）。
        Kelly 模式下额外追踪 win/loss 统计（供 EV 和 Kelly fraction 计算）。
        """
        key = str(strategy)
        if self._offensive_rl_feedback_enabled:
            old = self._offensive_feedback_score.get(key, 0.0)
            if key not in self._offensive_feedback_score:
                self._offensive_feedback_score[key] = max(-1.0, min(1.0, outcome))
            else:
                new = old + self._offensive_rl_ema_alpha * (outcome - old)
                self._offensive_feedback_score[key] = max(-1.0, min(1.0, new))
        if self._offensive_kelly_enabled and pnl_amount != 0.0:
            if pnl_amount > 0:
                self._offensive_rl_wins[key] = self._offensive_rl_wins.get(key, 0) + 1
                self._offensive_rl_win_sum[key] = (
                    self._offensive_rl_win_sum.get(key, 0.0) + pnl_amount)
            else:
                self._offensive_rl_losses[key] = self._offensive_rl_losses.get(key, 0) + 1
                self._offensive_rl_loss_sum[key] = (
                    self._offensive_rl_loss_sum.get(key, 0.0) + abs(pnl_amount))


    def _kelly_multiplier(self, strategy: str) -> float:
        """Kelly fraction 缩放倍率：基于策略历史 win_rate/avg_win/avg_loss 计算 EV，
        Kelly fraction = EV / avg_win（半 Kelly 更保守），映射到 [min_mult, max_mult]。
        样本不足（< floor_samples）→ 1.0 中性（不缩放），避免小样本噪声。
        """
        if not self._offensive_kelly_enabled:
            return 1.0
        key = str(strategy)
        wins = self._offensive_rl_wins.get(key, 0)
        losses = self._offensive_rl_losses.get(key, 0)
        total = wins + losses
        if total < self._offensive_kelly_floor_samples:
            return 1.0
        win_rate = wins / total
        avg_win = self._offensive_rl_win_sum.get(key, 0.0) / max(1, wins)
        avg_loss = self._offensive_rl_loss_sum.get(key, 0.0) / max(1, losses)
        if avg_win <= 0:
            return self._offensive_kelly_min_mult
        ev = win_rate * avg_win - (1.0 - win_rate) * avg_loss
        kelly = ev / avg_win
        kelly *= self._offensive_kelly_fraction
        kelly = max(0.0, min(1.0, kelly))
        return (self._offensive_kelly_min_mult
                + (self._offensive_kelly_max_mult - self._offensive_kelly_min_mult) * kelly)


    def _offensive_feedback_multiplier(self, strategy: str) -> float:
        """根据策略的强化学习反馈分数计算 boost 缩放倍率。

        Kelly 模式开启时：基于 win/loss 统计计算 EV 和 Kelly fraction，映射到倍率。
        Kelly 关闭、binary EMA 模式：score∈[-1,1] → mult∈[1-span, 1+span]，再 clamp。
        无历史分数：暖启动开启时用账户级 decision_quality 作为先验（dq∈[0,1]→score∈[-1,1]），
        让 RL 循环从首个进攻就有方向；关闭时 score=0→mult=1.0（向后兼容）。
        """
        if self._offensive_kelly_enabled:
            return self._kelly_multiplier(strategy)
        if not self._offensive_rl_feedback_enabled:
            return 1.0
        key = str(strategy)
        if key in self._offensive_feedback_score:
            score = self._offensive_feedback_score[key]
        elif self._offensive_rl_warm_start:
            dq = self._decision_quality_score()
            score = (dq - 0.5) * 2.0
        else:
            score = 0.0
        mult = 1.0 + score * self._offensive_rl_adaptation_span
        return max(self._offensive_rl_min_mult,
                   min(self._offensive_rl_max_mult, mult))


    def _sequence_learning_multiplier(self, strategy: str) -> float:
        """N-gram 序列学习缩放倍率：基于策略最近 N 次进攻结果序列（1=对/0=错），
        计算连续正确率，映射到 boost 倍率。连续对→加大 boost（趁热打铁）；
        连续错→缩小 boost（冷手收兵）。样本不足（< min_samples）→ 1.0 中性。
        与 streak_acceleration（调冷却）互补：streak 调「何时进攻」，sequence 调「进攻多少」。
        """
        if not self._offensive_sequence_learning_enabled:
            return 1.0
        key = str(strategy)
        seq = self._offensive_sequence_history.get(key)
        if not seq or len(seq) < self._offensive_sequence_min_samples:
            return 1.0
        correct_count = sum(seq)
        total_count = len(seq)
        correct_rate = correct_count / total_count
        # 映射：correct_rate ∈ [0,1] → mult ∈ [1-scale, 1+scale]
        # rate=0.5 → 1.0 中性；rate>0.5 → >1.0 加大；rate<0.5 → <1.0 缩小
        mult = 1.0 + (correct_rate - 0.5) * 2.0 * self._offensive_sequence_boost_scale
        return max(0.1, min(2.0, mult))


    def _offense_quality_score(self, c: Dict[str, Any]) -> float:
        """进攻信号多因子加权分数 [0,1]：health/win_rate/sharpe/pnl_per_capital 四维加权。

        sigmoid 把实数维度映射到 [0,1]：
        - sharpe_norm = 1/(1+exp(-sharpe/sharpe_scale))（sharpe=0 → 0.5 中性）
        - capital_norm = 1/(1+exp(-pnl_per_capital_pct/capital_scale))（0% → 0.5 中性）
        缺失维度回退中性 0.5，权重运行时归一化（全 0 回退等权 0.25）。
        """
        if not self._offensive_quality_score_enabled:
            return 0.5
        # 各维度归一化到 [0,1]，缺失回退中性 0.5
        health = max(0.0, min(1.0, safe_float(c.get("health_score"), 0.5)))
        win_rate = max(0.0, min(1.0, safe_float(c.get("win_rate"), 0.5)))
        # sigmoid(sharpe/scale)：缺 sharpe → 0.0 → sigmoid(0)=0.5 中性
        sharpe = safe_float(c.get("sharpe_ratio"), 0.0)
        sharpe_norm = 1.0 / (1.0 + pow(2.718281828459045,
                                       -sharpe / self._offensive_quality_sharpe_scale))
        # sigmoid(pnl_per_capital/capital_scale)：缺失 → 0.0 → 0.5 中性
        cap = safe_float(c.get("pnl_per_capital_pct"), 0.0)
        capital_norm = 1.0 / (1.0 + pow(2.718281828459045,
                                        -cap / self._offensive_quality_capital_scale))
        # 权重归一化（避免配置错误导致分数偏离 [0,1]）
        w_sum = (self._offensive_quality_w_health
                 + self._offensive_quality_w_win_rate
                 + self._offensive_quality_w_sharpe
                 + self._offensive_quality_w_capital)
        if w_sum <= 0.0:
            # 全 0 → 等权回退
            w_h = w_w = w_s = w_c = 0.25
        else:
            w_h = self._offensive_quality_w_health / w_sum
            w_w = self._offensive_quality_w_win_rate / w_sum
            w_s = self._offensive_quality_w_sharpe / w_sum
            w_c = self._offensive_quality_w_capital / w_sum
        score = (w_h * health + w_w * win_rate
                 + w_s * sharpe_norm + w_c * capital_norm)
        return max(0.0, min(1.0, score))


    def _offense_quality_multiplier(self, score: float) -> float:
        """进攻质量分数 → boost 缩放倍率：score∈[0,1] → mult∈[min_mult, max_mult] 线性映射。
        quality_to_boost 关闭时返回 1.0（不缩放）。"""
        if not self._offensive_quality_score_enabled or not self._offensive_quality_to_boost:
            return 1.0
        score = max(0.0, min(1.0, score))
        return (self._offensive_quality_min_mult
                + (self._offensive_quality_max_mult
                   - self._offensive_quality_min_mult) * score)


    def _offensive_win_rate_multiplier(self, win_rate) -> float:
        """进攻力度胜率缩放倍率：win_rate∈[floor,1] → mult∈[min_mult, max_mult] 线性映射；
        win_rate < floor → min_mult（不硬门控，硬门控交给 quality_score/min_boost_delta）。

        fail-closed：缺失(None)/NaN/Inf/非法值经 safe_float 回退 0.5（中性默认），
        再走 floor 逻辑——0.5 ≤ floor(默认 0.5) → min_mult。即未知胜率时保守缩小进攻
        （不放大未知质量的策略），而非中性放行。"""
        if not self._offensive_win_rate_scaling_enabled:
            return 1.0
        # safe_float 把 None/NaN/Inf/非法统一回退 0.5（fail-closed 保守默认）
        wr = safe_float(win_rate, 0.5)
        if wr < 0.0:
            wr = 0.0
        wr = min(1.0, wr)
        floor = self._offensive_win_rate_floor
        if floor >= 1.0:
            return self._offensive_win_rate_min_mult
        if wr <= floor:
            return self._offensive_win_rate_min_mult
        return (self._offensive_win_rate_min_mult
                + (self._offensive_win_rate_max_mult
                   - self._offensive_win_rate_min_mult)
                * (wr - floor) / (1.0 - floor))




    def _base_weight_for(self, decision: Dict[str, Any], name: str) -> float:
        """从分配计划/重分配建议中提取策略的当前目标权重，缺省回退 0.0。"""
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        if isinstance(allocs, dict):
            info = allocs.get(name)
            if isinstance(info, dict):
                w = safe_float(info.get("target_weight"), -1.0)
                if w >= 0.0:
                    return w
        for s in (decision.get("reallocation_suggestions") or []):
            if s.get("strategy") == name and s.get("target_allocation") is not None:
                return safe_float(s.get("target_allocation"), 0.0)
        return 0.0


    def _total_alloc_weight(self, decision: Dict[str, Any]) -> float:
        """计算分配计划中所有策略目标权重之和，用于账户级总进攻敞口上限守卫。"""
        plan = decision.get("allocation_plan") or {}
        allocs = plan.get("strategy_allocations") or {}
        total = 0.0
        if isinstance(allocs, dict):
            for info in allocs.values():
                if isinstance(info, dict):
                    w = safe_float(info.get("target_weight"), -1.0)
                    if w >= 0.0:
                        total += w
        return total

