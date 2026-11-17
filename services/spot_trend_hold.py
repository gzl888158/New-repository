"""趋势驱动的现货持久持仓判定（纯决策层，不触碰交易所）。

现货网格原本只按 ATR 止盈把整仓卖光：趋势刚起来就被自家 TP 拆掉底仓，随后要么高价
回补（retain 30%）、要么永久踏空。本模块把 `MarketRegimeEngine` 的 ADX/DI 趋势明细与
regime 新鲜度收敛成一个可持久化的模式机，输出四件事：是否守住底仓（core_ratio）、
是否允许整仓止盈、是否允许新开仓，以及判据本身。

安全边界（不可让渡）：
- 只压制 take_profit，永不压制 stop_loss——止损在调用方 `_check_position_pnl` 里独立分支。
- 行情陈旧/趋势明细缺失 → 返回中性 HARVEST 且不改动已持久化的模式（fail-open 到"按原逻辑落袋"，
  绝不因数据缺失而无限期锁住现货仓位）。
- 升档到 PERSISTENT 需要连续 `confirm_cycles` 轮同向确认；降档到 REDUCE/BLOCKED 单轮立即生效。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional

from loguru import logger


class HoldMode(str, Enum):
    """现货持仓的趋势模式。"""

    PERSISTENT = "persistent_hold"   # 强上升：守底仓，不落整仓
    HARVEST = "harvest"              # 中性/震荡：按原逻辑止盈落袋
    REDUCE = "reduce"                # 趋势转弱：放开止盈、逐步释放底仓
    BLOCKED = "blocked"              # 强下降：禁止新开仓并放开止盈


@dataclass(frozen=True)
class TrendHoldThresholds:
    enter_score: float = 0.25      # 升档 PERSISTENT 的趋势得分门槛
    exit_score: float = 0.10       # PERSISTENT 维持所需的最低趋势得分
    reduce_score: float = -0.10    # 低于此值 → REDUCE
    block_score: float = -0.30     # 低于此值 → BLOCKED
    confirm_cycles: int = 2        # 升档/回中性所需的连续确认轮数
    core_ratio: float = 0.5        # PERSISTENT 下必须守住的最小底仓比例
    # 开关闭合时底仓恒为 core_ratio；打开后按趋势强度在 [core_ratio, 1.0] 线性加码，
    # 极强趋势下网格完全停止落袋（与「底仓是用来守的、不是每轮收割的」同向）。
    dynamic_core_ratio: bool = False
    # 资金费率加码上限：只在 PERSISTENT 且**套保经济上成立**时生效（见 carry_uplift）。
    # 0 = 资金费率完全不参与底仓决策（默认）。
    carry_uplift_max: float = 0.0
    carry_ref_annualized: float = 0.11   # 满额加码对应的净 carry 年化（与 funding_arb 开腿门槛同源）

    @classmethod
    def from_config(cls, cfg: Optional[Dict[str, Any]]) -> "TrendHoldThresholds":
        cfg = cfg or {}
        def _num(key: str, default: float) -> float:
            value = _to_float(cfg.get(key), default)
            return value if math.isfinite(value) else default
        thresholds = cls(
            enter_score=_num("enter_score", cls.enter_score),
            exit_score=_num("exit_score", cls.exit_score),
            reduce_score=_num("reduce_score", cls.reduce_score),
            block_score=_num("block_score", cls.block_score),
            confirm_cycles=max(1, int(_to_float(cfg.get("confirm_cycles"), cls.confirm_cycles))),
            core_ratio=min(1.0, max(0.0, _num("core_ratio", cls.core_ratio))),
            dynamic_core_ratio=bool(cfg.get("dynamic_core_ratio", cls.dynamic_core_ratio)),
            carry_uplift_max=min(1.0, max(0.0, _num("carry_uplift_max", cls.carry_uplift_max))),
            carry_ref_annualized=max(1e-6, _num("carry_ref_annualized", cls.carry_ref_annualized)),
        )
        # 阈值必须单调（enter>exit>reduce>block），配置写反时回退默认值而不是静默错判
        if not (thresholds.enter_score > thresholds.exit_score > thresholds.reduce_score > thresholds.block_score):
            logger.warning("[TREND_HOLD] inconsistent thresholds, using defaults")
            return cls(confirm_cycles=cls.confirm_cycles, core_ratio=min(1.0, max(0.0, _num("core_ratio", cls.core_ratio))))
        return thresholds

    @property
    def carry_credit_enabled(self) -> bool:
        """资金费率是否参与底仓：动态比例与加码上限**两个开关都开**才值得发取数请求。"""
        return bool(self.dynamic_core_ratio and self.carry_uplift_max > 0.0)


@dataclass(frozen=True)
class TrendHoldDecision:
    mode: HoldMode
    trend_score: float
    core_ratio: float
    allow_take_profit: bool
    allow_new_entry: bool
    reason: str
    stale: bool = False
    evidence: Dict[str, float] = field(default_factory=dict)

    @property
    def sellable_ratio(self) -> float:
        """本轮允许卖出的持仓比例上限（底仓之外的部分才可落袋）。"""
        return max(0.0, 1.0 - self.core_ratio)


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def compute_trend_score(trend_detail: Optional[Dict[str, Any]]) -> Optional[float]:
    """direction × adx_strength 的趋势得分（-1..1）；明细缺失/非法返回 None。

    ADX 强度作为方向的乘数：震荡里方向读数再大也不构成趋势，避免用噪声锁住底仓。
    """
    if not isinstance(trend_detail, dict):
        return None
    direction = trend_detail.get("direction")
    strength = trend_detail.get("adx_strength")
    if direction is None or strength is None:
        return None
    direction = _to_float(direction, float("nan"))
    strength = _to_float(strength, float("nan"))
    if not math.isfinite(direction) or not math.isfinite(strength):
        return None
    return max(-1.0, min(1.0, direction * max(0.0, min(1.0, strength))))


def classify_score(score: Optional[float], thresholds: TrendHoldThresholds) -> HoldMode:
    """单轮趋势得分 → 模式（滞回在 policy 里做，这里只给即时判定）。"""
    if score is None:
        return HoldMode.HARVEST
    if score >= thresholds.enter_score:
        return HoldMode.PERSISTENT
    if score <= thresholds.block_score:
        return HoldMode.BLOCKED
    if score <= thresholds.reduce_score:
        return HoldMode.REDUCE
    return HoldMode.HARVEST


def carry_uplift(carry_annualized: Optional[float],
                 thresholds: TrendHoldThresholds) -> float:
    """资金费率给底仓的加码量（年化净 carry → 额外守仓比例）。

    **只在套保真能收钱时加码**：入参由 `services.spot_carry_cache` 提供，其取值已经是
    `decide_funding_hedge()` 判定 `should_hedge=True` 之后的年化净 carry（已扣短腿往返
    成本）；判定不成立/数据缺失一律传 0.0。因此本函数不需要、也拿不到「未扣成本的毛费率」，
    杜绝用一份并不存在的收入去多锁住现货仓。

    负 carry（空头付费的市场）不会把比例压到趋势判定以下——**本项只加码、不减码，
    永远不允许多卖**，与「数据不可信就按原逻辑落袋」的 fail-open 方向一致。
    """
    rate = _to_float(carry_annualized, 0.0)
    if rate <= 0.0 or thresholds.carry_uplift_max <= 0.0:
        return 0.0
    ref = thresholds.carry_ref_annualized if thresholds.carry_ref_annualized > 0 else 0.11
    return thresholds.carry_uplift_max * min(1.0, rate / ref)


def compute_dynamic_core_ratio(trend_score: Optional[float],
                               mode: HoldMode,
                               thresholds: TrendHoldThresholds,
                               carry_annualized: Optional[float] = None) -> float:
    """动态底仓比例：趋势越强、守仓比例越高；趋势转弱时逐步释放。

    PERSISTENT 下 core_ratio 在 [enter_score, 1.0] 区间线性映射到 [core_ratio, 1.0]：
    刚达标的趋势只守基础底仓，极强趋势（score→1）守住全部底仓、网格完全停止落袋。
    迟滞带 [exit, enter) 内仍维持 PERSISTENT，比例钳到基础底仓——守仓资格已经给了，
    但不因为「还在迟滞带里」就加码。
    非 PERSISTENT 模式返回 0（按原逻辑落袋）：**资金费率不得单独解锁守仓**，
    否则下跌趋势里会因 carry 好看而拒绝止盈，那是把套保账算成方向性扛单。
    """
    if mode is not HoldMode.PERSISTENT or trend_score is None:
        return 0.0
    base = thresholds.core_ratio
    enter = thresholds.enter_score
    if enter >= 1.0:
        return min(1.0, base + carry_uplift(carry_annualized, thresholds))
    normalized = max(0.0, min(1.0, (trend_score - enter) / (1.0 - enter)))
    ratio = base + (1.0 - base) * normalized
    return min(1.0, ratio + carry_uplift(carry_annualized, thresholds))



def neutral_decision(reason: str, stale: bool = False) -> TrendHoldDecision:
    """中性放行判定：调用方拿不到可信趋势数据时的唯一出口（按原逻辑止盈/开仓）。"""
    return _neutral(reason, stale)


def _neutral(reason: str, stale: bool) -> TrendHoldDecision:
    return TrendHoldDecision(
        mode=HoldMode.HARVEST, trend_score=0.0, core_ratio=0.0,
        allow_take_profit=True, allow_new_entry=True, reason=reason, stale=stale,
    )


class SpotTrendHoldPolicy:
    """按 symbol 的趋势持仓模式机（带确认轮数与可持久化状态）。"""

    def __init__(self, thresholds: Optional[TrendHoldThresholds] = None, enabled: bool = True):
        self.thresholds = thresholds or TrendHoldThresholds()
        self.enabled = bool(enabled)
        self._modes: Dict[str, HoldMode] = {}
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._updated_at: Dict[str, str] = {}

    def decide(self, symbol: str, trend_detail: Optional[Dict[str, Any]],
               regime: Optional[Dict[str, Any]] = None,
               carry_annualized: Optional[float] = None) -> TrendHoldDecision:
        """当前轮趋势判定；数据不可信时中性放行且不改动已确认模式。

        `carry_annualized` 是**已扣短腿往返成本、且套保判定成立**的年化净 carry，
        缺省/0 表示「这笔底仓不靠资金费率加码」（调用方不必自己先判，传原始费率会被
        误当成收入，所以取数侧必须过 `services.spot_carry_cache`）。
        """
        if not self.enabled:
            return _neutral("disabled", stale=False)
        if not isinstance(trend_detail, dict) or (regime or {}).get("data_stale"):
            return _neutral("trend_unavailable" if not isinstance(trend_detail, dict) else "data_stale", stale=True)
        score = compute_trend_score(trend_detail)
        if score is None:
            return _neutral("score_uncomputable", stale=True)
        target = classify_score(score, self.thresholds)
        mode = self._apply_hysteresis(symbol, target, score)
        is_persistent = mode is HoldMode.PERSISTENT
        uplift = 0.0
        if not is_persistent:
            core_ratio = 0.0
        elif self.thresholds.dynamic_core_ratio:
            core_ratio = compute_dynamic_core_ratio(score, mode, self.thresholds, carry_annualized)
            uplift = carry_uplift(carry_annualized, self.thresholds)
        else:
            core_ratio = self.thresholds.core_ratio
        decision = TrendHoldDecision(
            mode=mode,
            trend_score=score,
            core_ratio=core_ratio,
            allow_take_profit=not is_persistent,
            allow_new_entry=mode is not HoldMode.BLOCKED,
            reason=f"{mode.value}:{score:+.3f}",
            evidence={
                "direction": _to_float(trend_detail.get("direction"), 0.0),
                "adx": _to_float(trend_detail.get("adx"), 0.0),
                "adx_strength": _to_float(trend_detail.get("adx_strength"), 0.0),
                "carry_annualized": _to_float(carry_annualized, 0.0),
                "carry_uplift": uplift,
            },
        )
        return decision

    def _apply_hysteresis(self, symbol: str, target: HoldMode, score: float) -> HoldMode:
        """升档需连续确认；降档到 REDUCE/BLOCKED 立即生效；PERSISTENT 跌破 exit_score 才降。"""
        current = self._modes.get(symbol, HoldMode.HARVEST)
        if target is HoldMode.PERSISTENT:
            if current is HoldMode.PERSISTENT:
                self._pending.pop(symbol, None)
                return current
            streak = self._bump(symbol, target)
            if streak >= self.thresholds.confirm_cycles:
                self._commit(symbol, target)
                logger.info(f"[TREND_HOLD] {symbol}: {current.value} -> persistent_hold "
                            f"(confirmed x{streak})")
                return target
            return current
        if target in (HoldMode.REDUCE, HoldMode.BLOCKED):
            if current is not target:
                self._commit(symbol, target)
                logger.info(f"[TREND_HOLD] {symbol}: {current.value} -> {target.value} (immediate)")
            return target
        # target == HARVEST：迟滞带 [exit_score, enter_score) 内维持守仓，跌破 exit_score 才开始
        # 计票释放底仓——否则 enter 阈值附近的正常回踩每轮翻转止盈开关，落袋节奏被噪声打断。
        if current is HoldMode.PERSISTENT:
            if score >= self.thresholds.exit_score:
                self._pending.pop(symbol, None)
                return current
            streak = self._bump(symbol, target)
            if streak >= self.thresholds.confirm_cycles:
                self._commit(symbol, target)
                logger.info(f"[TREND_HOLD] {symbol}: persistent_hold -> harvest (confirmed x{streak})")
                return target
            return current
        self._pending.pop(symbol, None)
        return target

    def _bump(self, symbol: str, target: HoldMode) -> int:
        state = self._pending.get(symbol)
        if not state or state.get("mode") != target:
            self._pending[symbol] = {"mode": target, "count": 1}
            return 1
        state["count"] = int(state.get("count", 0)) + 1
        return int(state["count"])

    def _commit(self, symbol: str, mode: HoldMode) -> None:
        self._modes[symbol] = mode
        self._pending.pop(symbol, None)
        self._updated_at[symbol] = datetime.now().isoformat()

    def mode_of(self, symbol: str) -> HoldMode:
        return self._modes.get(symbol, HoldMode.HARVEST)

    def collect_state(self) -> Dict[str, Any]:
        """持久化已确认模式：重启后趋势刚起来时不该立刻把底仓卖光。"""
        return {
            "modes": {sym: mode.value for sym, mode in self._modes.items()},
            "updated_at": dict(self._updated_at),
        }

    def restore_state(self, state: Optional[Dict[str, Any]]) -> None:
        if not isinstance(state, dict):
            return
        modes = state.get("modes")
        if isinstance(modes, dict):
            for sym, value in modes.items():
                try:
                    self._modes[str(sym)] = HoldMode(str(value))
                except ValueError:
                    logger.debug(f"[TREND_HOLD] drop unknown persisted mode {sym}={value!r}")
        updated = state.get("updated_at")
        if isinstance(updated, dict):
            self._updated_at = {str(k): str(v) for k, v in updated.items()}
        if self._modes:
            logger.info(f"[TREND_HOLD] restored {len(self._modes)} symbol mode(s) from state")
