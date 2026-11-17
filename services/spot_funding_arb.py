"""现货长持的资金费率套保决策与计划（纯决策层：不联网、不下单、不写库）。

现货长持线（#40 趋势持久持仓 + #47 底仓保留）把仓位按住不吃往返，但持仓期间承担的是
纯方向性敞口。当永续对现货升水、资金费率为正时，用一张空头合约把 delta 削平，持有期
收益就从「赌方向」变成「吃结算费」。2026-11-17 只读实测（本系统 45 天内真实交易过的
15 个标的 × 近 100 次已结算费率，见 `docs/ops/daily_report_2026-11-17.md`）给出两条硬事实，
经济闸照它们写：

- 当期费率**大面积为负**（SOL −15.9%、XRP −7.1% 年化）：此刻空头是付费方，套保即送钱；
- 正费率一侧的结算均值最高只有 +11.5% 年化（SNDK）。按短腿 0.14% 一次往返成本折算，
  回本要持约 12 天——跟着单次结算抖动动手，赚的不够付手续费。

所以这里不做「费率>0 就套保」，而是三道闸同时过才建议对冲：均值达标、符号稳定
（窗口内正结算占比）、计划持有期内的净 carry 覆盖短腿一次往返成本。任何一道不过，
或费率/成本数据缺失 → 不对冲（fail-closed），与「接受零交易日」一致。

安全边界：本模块只产出建议与账目口径，没有任何执行路径——下单要走信号链与 RiskGate，
由调用方显式接线；`enabled` 默认 false，且实盘处于 KillSwitch 冻结态时不该被打开。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loguru import logger

from kernel.numeric import safe_float

# OKX 永续每 8 小时结算一次
SETTLEMENTS_PER_DAY = 3.0
DAYS_PER_YEAR = 365.0
# 趋势折减后仍然值得开腿的最小对冲比例：再低就既没削平 delta、也只吃到零星 carry，
# 却要付一次全额往返成本。不能用 min_hedge_ratio 当下限——费率刚达标时目标比例
# 恰好等于 min_hedge_ratio，任何趋势折减都会把它顶到线下，等于「有趋势就永不套保」。
MIN_EFFECTIVE_HEDGE_RATIO = 0.2

_NAN = float("nan")


@dataclass(frozen=True)
class FundingArbConfig:
    """`strategies.spot_grid.funding_arb` 的构造期快照。"""

    enabled: bool = False
    min_funding_rate: float = 0.0001      # 0.01%/8h ≈ 11% 年化：本宇宙结算均值的最好一档
    exit_funding_rate: float = 0.00003
    min_hedge_ratio: float = 0.5
    max_hedge_ratio: float = 1.0
    hedge_lookback: int = 3               # 用近 N 次结算均值决策，平滑单次抖动
    min_positive_share: float = 0.6       # 窗口内正结算占比下限，防「一次尖峰定终身」
    horizon_days: float = 7.0             # 短腿计划持有期：长持现货的对冲按周计

    @classmethod
    def from_config(cls, cfg: Optional[Dict[str, Any]]) -> "FundingArbConfig":
        cfg = cfg or {}

        def _rate(key: str, default: float) -> float:
            value = safe_float(cfg.get(key), default)
            # 阈值 ≤0 会让「任何非负费率都套保」，且下面 intensity 以它为分母 → 回退默认值
            return value if value > 0 and math.isfinite(value) else default

        min_rate = _rate("min_funding_rate", cls.min_funding_rate)
        exit_rate = _rate("exit_funding_rate", cls.exit_funding_rate)
        min_ratio = min(1.0, max(0.0, safe_float(cfg.get("min_hedge_ratio"), cls.min_hedge_ratio)))
        max_ratio = min(1.0, max(0.0, safe_float(cfg.get("max_hedge_ratio"), cls.max_hedge_ratio)))
        if exit_rate >= min_rate or max_ratio < min_ratio:
            logger.warning("[FUNDING_ARB] inconsistent funding_arb config, using rate/ratio defaults")
            exit_rate, min_ratio, max_ratio = cls.exit_funding_rate, cls.min_hedge_ratio, cls.max_hedge_ratio
        return cls(
            enabled=bool(cfg.get("enabled", cls.enabled)),
            min_funding_rate=min_rate,
            exit_funding_rate=exit_rate,
            min_hedge_ratio=min_ratio,
            max_hedge_ratio=max_ratio,
            hedge_lookback=max(1, int(safe_float(cfg.get("hedge_lookback"), cls.hedge_lookback))),
            min_positive_share=min(1.0, max(0.0, safe_float(cfg.get("min_positive_share"),
                                                                    cls.min_positive_share))),
            horizon_days=max(1.0, safe_float(cfg.get("horizon_days"), cls.horizon_days)),
        )


def funding_arb_block(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """热读 `strategies.spot_grid.funding_arb`（缺块=整条线停用）。"""
    strategies = (config or {}).get("strategies") or {}
    spot_grid = strategies.get("spot_grid") or {}
    block = spot_grid.get("funding_arb")
    return block if isinstance(block, dict) else {}


@dataclass(frozen=True)
class FundingArbDecision:
    """一次套保建议。`avg_funding_rate` 是决策实际采用的近 N 次结算均值。"""

    should_hedge: bool
    hedge_ratio: float
    avg_funding_rate: float
    current_funding_rate: float
    annualized_yield: float
    net_carry_rate: float          # 持有期内扣除短腿往返成本后的净收益率（占名义）
    breakeven_days: float          # 单靠 carry 覆盖往返成本所需天数；不可能覆盖为 inf
    positive_share: float
    samples: int
    horizon_days: float
    roundtrip_cost_rate: float
    exit_funding_rate: float
    reason: str

    @property
    def should_unwind(self) -> bool:
        """已挂上的空头是否该解除：跌破**本次决策实际生效的** exit 阈值才动，
        而不是类默认值——否则配置里的 exit_funding_rate 被静默忽略，亏钱的对冲撤不掉。"""
        return (not self.should_hedge) and self.avg_funding_rate < self.exit_funding_rate

    def to_dict(self) -> Dict[str, Any]:
        return {
            "should_hedge": self.should_hedge,
            "hedge_ratio": round(self.hedge_ratio, 4),
            "avg_funding_rate": round(self.avg_funding_rate, 8),
            "current_funding_rate": round(self.current_funding_rate, 8),
            "annualized_yield": round(self.annualized_yield, 6),
            "net_carry_rate": round(self.net_carry_rate, 8),
            "breakeven_days": (round(self.breakeven_days, 2)
                               if math.isfinite(self.breakeven_days) else None),
            "positive_share": round(self.positive_share, 4),
            "samples": self.samples,
            "horizon_days": self.horizon_days,
            "roundtrip_cost_rate": round(self.roundtrip_cost_rate, 8),
            "exit_funding_rate": self.exit_funding_rate,
            "should_unwind": self.should_unwind,
            "reason": self.reason,
        }


def _no_hedge(cfg: FundingArbConfig, *, avg: float = 0.0, current: float = 0.0,
              positive_share: float = 0.0, samples: int = 0, cost: float = 0.0,
              reason: str) -> FundingArbDecision:
    annualized = avg * SETTLEMENTS_PER_DAY * DAYS_PER_YEAR
    carry = avg * SETTLEMENTS_PER_DAY * cfg.horizon_days
    return FundingArbDecision(
        should_hedge=False, hedge_ratio=0.0, avg_funding_rate=avg,
        current_funding_rate=current, annualized_yield=annualized,
        net_carry_rate=carry - cost,
        breakeven_days=(cost / (avg * SETTLEMENTS_PER_DAY)) if avg > 0 else math.inf,
        positive_share=positive_share, samples=samples, horizon_days=cfg.horizon_days,
        roundtrip_cost_rate=cost, exit_funding_rate=cfg.exit_funding_rate, reason=reason,
    )


def decide_funding_hedge(
    current_rate: Optional[float],
    history_rates: Optional[Sequence[Any]] = None,
    roundtrip_cost_rate: Optional[float] = None,
    config: Optional[FundingArbConfig] = None,
    trend_score: Optional[float] = None,
) -> FundingArbDecision:
    """该不该用合约空头对冲这笔现货长持。

    `history_rates` 沿用交易所口径 **新→旧**（`/public/funding-rate-history` 原样返回），
    lookback 取前 N 条；顺序写反会让「近 3 次」变成「最久 3 次」，判定用陈旧费率。
    `roundtrip_cost_rate` 为短腿开+平一次的成本率（占名义），缺失即不建仓：无法证明
    赚钱的对冲就是亏钱的对冲。
    """
    cfg = config or FundingArbConfig()
    rates: List[float] = []
    for raw in (history_rates or []):
        value = safe_float(raw, _NAN)
        if math.isfinite(value):
            rates.append(value)
    current = safe_float(current_rate, _NAN)
    if not rates and math.isfinite(current):
        rates = [current]
    if not rates:
        return _no_hedge(cfg, reason="no_funding_data")

    recent = rates[:cfg.hedge_lookback]
    avg = sum(recent) / len(recent)
    positive_share = sum(1 for r in rates if r > 0.0) / len(rates)
    current_for_report = current if math.isfinite(current) else avg
    cost = safe_float(roundtrip_cost_rate, _NAN)

    if avg < cfg.exit_funding_rate:
        return _no_hedge(cfg, avg=avg, current=current_for_report, positive_share=positive_share,
                         samples=len(rates), cost=0.0 if not math.isfinite(cost) else cost,
                         reason="rate_below_exit")
    if avg < cfg.min_funding_rate:
        # 迟滞带 [exit, min)：不开新对冲，也不主动解除（由 should_unwind 按 exit 判定）
        return _no_hedge(cfg, avg=avg, current=current_for_report, positive_share=positive_share,
                         samples=len(rates), cost=0.0 if not math.isfinite(cost) else cost,
                         reason="rate_in_hysteresis_band")
    if not math.isfinite(cost) or cost < 0.0:
        return _no_hedge(cfg, avg=avg, current=current_for_report, positive_share=positive_share,
                         samples=len(rates), cost=0.0, reason="cost_unavailable")
    if positive_share < cfg.min_positive_share:
        return _no_hedge(cfg, avg=avg, current=current_for_report, positive_share=positive_share,
                         samples=len(rates), cost=cost, reason="funding_sign_unstable")

    net_carry = avg * SETTLEMENTS_PER_DAY * cfg.horizon_days - cost
    if net_carry <= 0.0:
        return _no_hedge(cfg, avg=avg, current=current_for_report, positive_share=positive_share,
                         samples=len(rates), cost=cost, reason="carry_below_roundtrip_cost")

    # 套保比例：费率越强套得越满；趋势越强套得越少（留住方向性涨幅，与底仓保留同向）
    intensity = (avg - cfg.min_funding_rate) / (cfg.min_funding_rate * 2.0)
    ratio = cfg.min_hedge_ratio + (cfg.max_hedge_ratio - cfg.min_hedge_ratio) * max(0.0, min(1.0, intensity))
    trend = safe_float(trend_score, 0.0)
    ratio *= 1.0 - max(0.0, min(1.0, trend)) * 0.5
    ratio = max(0.0, min(cfg.max_hedge_ratio, ratio))
    if ratio < MIN_EFFECTIVE_HEDGE_RATIO:
        # 趋势压出来的半吊子对冲：既没削平风险，又只吃到零星 carry，还要付一次全额往返成本
        return _no_hedge(cfg, avg=avg, current=current_for_report, positive_share=positive_share,
                         samples=len(rates), cost=cost, reason="hedge_ratio_below_min")

    return FundingArbDecision(
        should_hedge=True, hedge_ratio=ratio, avg_funding_rate=avg,
        current_funding_rate=current_for_report,
        annualized_yield=avg * SETTLEMENTS_PER_DAY * DAYS_PER_YEAR,
        net_carry_rate=net_carry,
        breakeven_days=cost / (avg * SETTLEMENTS_PER_DAY),
        positive_share=positive_share, samples=len(rates), horizon_days=cfg.horizon_days,
        roundtrip_cost_rate=cost, exit_funding_rate=cfg.exit_funding_rate,
        reason=f"net_carry:{net_carry:.4%}/{cfg.horizon_days:.0f}d",
    )


@dataclass(frozen=True)
class SpotHedgeAdvice:
    """一笔现货持仓的套保建议（含金额口径，便于运营直接读）。"""

    symbol: str
    spot_notional: float
    hedge_notional: float
    decision: FundingArbDecision

    def to_dict(self) -> Dict[str, Any]:
        net_usdt = self.decision.net_carry_rate * self.hedge_notional
        return {
            "symbol": self.symbol,
            "spot_notional": round(self.spot_notional, 4),
            "hedge_notional": round(self.hedge_notional, 4),
            "expected_net_carry_usdt": round(net_usdt, 6),
            **self.decision.to_dict(),
        }


def build_hedge_plan(
    spot_notional_by_symbol: Dict[str, float],
    funding_by_symbol: Dict[str, Tuple[Optional[float], Sequence[Any]]],
    cost_by_symbol: Dict[str, float],
    trend_by_symbol: Optional[Dict[str, float]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把「在手现货 + 费率 + 成本」三份输入合成一份可留痕的套保计划（纯计算，无副作用）。

    入参 key 都是**合约 instId**（如 `XRP-USDT-SWAP`）：现货与合约在同一标的上配对，
    调用方负责换算 symbol→instId，这里不接受两种口径混传。
    """
    cfg = FundingArbConfig.from_config(funding_arb_block(config))
    trends = trend_by_symbol or {}
    items: List[SpotHedgeAdvice] = []
    rejected: Dict[str, int] = {}
    rejects: List[Dict[str, Any]] = []
    considered = 0
    for symbol, notional_raw in (spot_notional_by_symbol or {}).items():
        notional = safe_float(notional_raw, 0.0)
        if not symbol or notional <= 0.0:
            # 空标的/零名义是「不在考虑范围」，不是「评估后拒绝」：计入 rejected 会把
            # 输入噪声（现金币种、地板下的碎仓）伪装成策略判断。
            continue
        considered += 1
        current, history = funding_by_symbol.get(symbol, (None, ())) if funding_by_symbol else (None, ())
        decision = decide_funding_hedge(
            current, history, cost_by_symbol.get(symbol) if cost_by_symbol else None,
            config=cfg, trend_score=trends.get(symbol),
        )
        if not decision.should_hedge:
            rejected[decision.reason] = rejected.get(decision.reason, 0) + 1
            # 逐标的留痕：只知道「3 个被拒」没法判断是费率环境还是口径出错
            rejects.append({
                "symbol": symbol,
                "spot_notional": round(notional, 4),
                "reason": decision.reason,
                "current_funding_rate": decision.current_funding_rate,
                "avg_funding_rate": decision.avg_funding_rate,
                "annualized_yield": decision.annualized_yield,
                "samples": decision.samples,
            })
            continue
        items.append(SpotHedgeAdvice(symbol=symbol, spot_notional=notional,
                                     hedge_notional=notional * decision.hedge_ratio,
                                     decision=decision))
    items.sort(key=lambda a: a.decision.net_carry_rate * a.hedge_notional, reverse=True)
    plan = {
        "generated_at": datetime.now().isoformat(),
        "config_enabled": cfg.enabled,
        "execution_wired": False,
        "horizon_days": cfg.horizon_days,
        "items": [item.to_dict() for item in items],
        "rejects": rejects,
        "summary": {
            "symbols_considered": considered,
            "symbols_to_hedge": len(items),
            "spot_notional": round(sum(i.spot_notional for i in items), 4),
            "hedge_notional": round(sum(i.hedge_notional for i in items), 4),
            "expected_net_carry_usdt": round(
                sum(i.decision.net_carry_rate * i.hedge_notional for i in items), 6),
            "rejected_by_reason": rejected,
        },
    }
    if not items:
        logger.info(f"[FUNDING_ARB] no hedge advised: rejected={rejected} "
                    f"enabled={cfg.enabled}")
    return plan
