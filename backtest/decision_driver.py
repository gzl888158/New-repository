"""回测侧决策驱动器（P2-1 / M2）。

职责：
1. 把 1m K 线按固定窗口聚合为 1H / 4H / 1D；
2. 在每个 bar 收盘时刻构造不可变的 `GridDecisionContext`；
3. 调用与实盘共享的纯决策核 `strategies.grid_strategy.decision_core.evaluate`；
4. 记录「决策序列 + ctx_hash」，供一致性比对与复现。

约束：
- 严格 no look-ahead：决策点只使用 `close_ts <= now_ms` 的 bar；
- 不 import 交易执行层、风控、交易所客户端，因此不会误触发真实下单；
- 时间推进完全由入参 bar 驱动，不读取系统时钟。

注意：本模块是**测试/回测适配层**，不参与实盘运行路径。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from strategies.grid_strategy.decision_core import evaluate
from strategies.grid_strategy.decision_types import (
    CapitalSnapshot,
    GridDecision,
    GridDecisionConfig,
    GridDecisionContext,
    GridLayerState,
    GridStatePatch,
    MinuteRebound,
    QualityInputs,
    TickSnapshot,
    TrendBias,
)

__all__ = [
    "Bar",
    "DecisionRecord",
    "DriverResult",
    "DecisionDriver",
    "aggregate_bars",
    "atr",
    "ema",
    "build_trend_bias",
    "build_symmetric_layers",
    "ctx_hash",
]

ONE_MINUTE_MS = 60_000
ONE_HOUR_MS = 3_600_000
FOUR_HOUR_MS = 14_400_000
ONE_DAY_MS = 86_400_000


@dataclass(frozen=True)
class Bar:
    """K 线。`ts_ms` 为**收盘**时间戳（毫秒），便于直接作为决策时刻。"""

    ts_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def open_ts_ms(self) -> int:
        return self.ts_ms - ONE_MINUTE_MS + 1


@dataclass(frozen=True)
class DecisionRecord:
    """一次 tick 决策的可复现记录。"""

    ts_ms: int
    ctx_hash: str
    decision: GridDecision

    def key(self) -> Tuple[Any, ...]:
        """5 层断言中的 L1 比较键（不含数量/时间戳/clOrdId）。"""
        intents = tuple(
            (
                self.ts_ms,
                intent.symbol,
                intent.side,
                intent.grid_index,
                round(intent.grid_price, 8),
                round(intent.confidence, 4),
                tuple(intent.reason_codes),
            )
            for intent in self.decision.intents
        )
        return intents


@dataclass(frozen=True)
class DriverResult:
    symbol: str
    records: Tuple[DecisionRecord, ...]
    warmup_bars: int
    bars_used: int
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    @property
    def intents(self) -> Tuple[Tuple[Any, ...], ...]:
        result: List[Tuple[Any, ...]] = []
        for record in self.records:
            result.extend(record.key())
        return tuple(result)


# ─────────────────────────── 指标 ───────────────────────────
def aggregate_bars(bars: Sequence[Bar], bucket_ms: int) -> List[Bar]:
    """把细粒度 bar 聚合为 bucket_ms 粒度（按收盘时间分桶，右闭合）。

    例：1m 聚合 1H 时，13:00:00.000-13:59:59.999 的 bar 归入收盘时刻 13:59:59.999。
    """
    if bucket_ms <= 0:
        raise ValueError("bucket_ms 必须为正数")
    buckets: Dict[int, List[Bar]] = {}
    for bar in bars:
        index = (bar.ts_ms + 1) // bucket_ms
        buckets.setdefault(index, []).append(bar)

    result: List[Bar] = []
    for index in sorted(buckets):
        group = buckets[index]
        result.append(
            Bar(
                ts_ms=((index + 1) * bucket_ms) - 1,
                open=group[0].open,
                high=max(b.high for b in group),
                low=min(b.low for b in group),
                close=group[-1].close,
                volume=sum(b.volume for b in group),
            )
        )
    return result


def _true_ranges(bars: Sequence[Bar]) -> List[float]:
    ranges: List[float] = []
    for index, bar in enumerate(bars):
        if index == 0:
            ranges.append(bar.high - bar.low)
            continue
        prev_close = bars[index - 1].close
        ranges.append(
            max(bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close))
        )
    return ranges


def atr(bars: Sequence[Bar], period: int = 14) -> float:
    """简单平均真实波幅（与回测现有实现口径一致，不使用 Wilder 平滑）。"""
    if len(bars) < 2 or period <= 0:
        return 0.0
    ranges = _true_ranges(bars)[-period:]
    if not ranges:
        return 0.0
    value = sum(ranges) / len(ranges)
    return value if math.isfinite(value) and value > 0 else 0.0


def ema(values: Sequence[float], period: int) -> float:
    """指数移动平均；数据不足返回最后一个值。"""
    if not values:
        return 0.0
    if period <= 1 or len(values) < period:
        return float(values[-1])
    alpha = 2.0 / (period + 1.0)
    result = float(values[0])
    for value in values[1:]:
        result = alpha * float(value) + (1.0 - alpha) * result
    return result


def build_trend_bias(closes: Sequence[float], now_ms: int) -> Optional[TrendBias]:
    """用 1H 收盘价构造 EMA20/EMA50 趋势偏置；数据不足返回 None。"""
    if len(closes) < 50:
        return None
    fast = ema(closes[-50:], 20)
    slow = ema(closes[-50:], 50)
    if slow <= 0:
        return None
    strength = abs(fast - slow) / slow
    if strength <= 0:
        return TrendBias(direction=0, strength=0.0, ts_ms=now_ms)
    direction = 1 if fast > slow else -1
    return TrendBias(direction=direction, strength=strength, ts_ms=now_ms)


def build_symmetric_layers(
    ref_price: float,
    levels_per_side: int = 5,
    step_pct: float = 0.005,
) -> Tuple[GridLayerState, ...]:
    """构造对称网格层（买层在下方、卖层在上方），仅用于回测/一致性测试。"""
    layers: List[GridLayerState] = []
    index = 0
    for level in range(levels_per_side, 0, -1):
        layers.append(
            GridLayerState(
                index=index,
                price=ref_price * (1.0 - step_pct * level),
                side="buy",
            )
        )
        index += 1
    for level in range(1, levels_per_side + 1):
        layers.append(
            GridLayerState(
                index=index,
                price=ref_price * (1.0 + step_pct * level),
                side="sell",
            )
        )
        index += 1
    return tuple(layers)


# ─────────────────────────── ctx 哈希 ───────────────────────────
def _canonical(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _canonical(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, float):
        if not math.isfinite(value):
            return "nonfinite"
        return round(value, 10)
    if isinstance(value, dict):
        return {str(key): _canonical(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    return value


def ctx_hash(ctx: GridDecisionContext) -> str:
    """对决策上下文做规范化哈希，用于分歧复现。"""
    payload = _canonical(
        {
            "now_ms": ctx.now_ms,
            "symbol": ctx.symbol,
            "tick": ctx.tick,
            "last_tick_price": ctx.last_tick_price,
            "layers": ctx.layers,
            "atr_1h": ctx.atr_1h,
            "trend_bias": ctx.trend_bias,
            "unified_trend": ctx.unified_trend,
            "quality": ctx.quality,
            "minute_rebound": ctx.minute_rebound,
            "pending_count": ctx.pending_count,
            "capital": ctx.capital,
            "side_circuit_broken": ctx.side_circuit_broken,
            "risk_hour_margin": ctx.risk_hour_margin,
            "long_only": ctx.long_only,
            "stale_count": ctx.stale_count,
            "paused": ctx.paused,
            "extreme_vol_until_ms": ctx.extreme_vol_until_ms,
            "daily_loss_limit_hit": ctx.daily_loss_limit_hit,
            "market_data_stale": ctx.market_data_stale,
            "blocked_reason": ctx.blocked_reason,
        }
    )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ─────────────────────────── 驱动器 ───────────────────────────
def apply_state_patch(
    layers: Tuple[GridLayerState, ...],
    patch: GridStatePatch,
    stale_count: int,
) -> Tuple[Tuple[GridLayerState, ...], int]:
    """把状态补丁应用到内存网格状态（回测侧的最小实现）。"""
    updated: List[GridLayerState] = []
    marking = set(patch.mark_filled_pending)
    cooldowns: Dict[int, int] = {}
    for index, now_ms in patch.mark_pending:
        cooldowns[index] = now_ms
    resetting = set(patch.reset_retry)

    for layer in layers:
        if layer.index in marking:
            updated.append(
                GridLayerState(
                    index=layer.index,
                    price=layer.price,
                    side=layer.side,
                    filled="pending",
                    retry_count=0 if layer.index in resetting else layer.retry_count,
                    retry_first_ms=0,
                    rollback_cooldown_until_ms=layer.rollback_cooldown_until_ms,
                )
            )
        elif layer.index in resetting:
            updated.append(
                GridLayerState(
                    index=layer.index,
                    price=layer.price,
                    side=layer.side,
                    filled=layer.filled,
                    retry_count=0,
                    retry_first_ms=0,
                    rollback_cooldown_until_ms=layer.rollback_cooldown_until_ms,
                )
            )
        else:
            updated.append(layer)

    if patch.reset_stale_count:
        stale_count = 0
    elif patch.increment_stale_count:
        stale_count += 1

    return tuple(updated), max(0, stale_count)


class DecisionDriver:
    """把 K 线序列驱动为决策序列。

    参数：
    - symbol：交易标的；
    - cfg：决策核参数；
    - layers_factory：初始网格层构造器（入参为参考价）；
    - warmup_bars：指标预热 bar 数（预热期不产生决策记录）；
    - quality_spread_pct：回测假设的买卖价差（实盘由 ticker 提供）；
    - unified_trend_fn：可选的统一趋势提供器（入参为 1H bars，返回 UnifiedTrendDetail 或 None）。
    """

    def __init__(
        self,
        symbol: str,
        cfg: Optional[GridDecisionConfig] = None,
        layers_factory: Optional[Callable[[float], Tuple[GridLayerState, ...]]] = None,
        warmup_bars: int = 60,
        quality_spread_pct: Optional[float] = 0.0005,
        atr_period: int = 14,
        unified_trend_fn: Optional[Callable[[Sequence[Bar]], Any]] = None,
    ) -> None:
        self.symbol = symbol
        self.cfg = cfg or GridDecisionConfig()
        self.layers_factory = layers_factory or build_symmetric_layers
        self.warmup_bars = max(0, warmup_bars)
        self.quality_spread_pct = quality_spread_pct
        self.atr_period = atr_period
        self.unified_trend_fn = unified_trend_fn

    def make_context(
        self,
        bars: Sequence[Bar],
        bars_1h: Sequence[Bar],
        index: int,
        layers: Tuple[GridLayerState, ...],
        last_price: float,
        quality_spread_pct: Optional[float] = None,
    ) -> GridDecisionContext:
        """构造第 index 根 1m bar 收盘时刻的决策上下文（单一构造入口）。

        `run()` 与一致性比对工具共用本方法，避免两套 ctx 构造口径。
        """
        bar = bars[index]
        price = bar.close
        now_ms = bar.ts_ms
        history_1h = [item for item in bars_1h if item.ts_ms <= now_ms]
        closes_1h = [item.close for item in history_1h]

        recent_volumes = tuple(item.volume for item in bars[max(0, index - 4): index + 1])
        minute_rebound = None
        if index >= 3:
            ref = bars[index - 3].close
            if ref > 0:
                minute_rebound = MinuteRebound(
                    rise=max(0.0, (price - ref) / ref),
                    drop=max(0.0, (ref - price) / ref),
                )

        spread = self.quality_spread_pct if quality_spread_pct is None else quality_spread_pct
        return GridDecisionContext(
            now_ms=now_ms,
            symbol=self.symbol,
            tick=TickSnapshot(
                price=price,
                bid=price,
                ask=price,
                bid_volume=bar.volume,
                ask_volume=bar.volume,
                volume=bar.volume,
                ts_ms=now_ms,
            ),
            last_tick_price=last_price,
            layers=layers,
            atr_1h=atr(history_1h, self.atr_period),
            trend_bias=build_trend_bias(closes_1h, now_ms),
            unified_trend=(
                self.unified_trend_fn(history_1h) if self.unified_trend_fn else None
            ),
            quality=QualityInputs(
                vol_24h=sum(item.volume for item in bars[max(0, index - 1439): index + 1]),
                recent_trade_volumes=recent_volumes,
                spread_pct=spread,
                market_state_known=True,
                extreme_vol_active=False,
            ),
            minute_rebound=minute_rebound,
            pending_count=sum(1 for layer in layers if layer.filled == "pending"),
            capital=CapitalSnapshot(),
        )

    def run(
        self,
        bars_1m: Sequence[Bar],
        initial_layers: Optional[Tuple[GridLayerState, ...]] = None,
    ) -> DriverResult:
        bars = [bar for bar in bars_1m if math.isfinite(bar.close) and bar.close > 0]
        if not bars:
            return DriverResult(symbol=self.symbol, records=(), warmup_bars=self.warmup_bars, bars_used=0)

        bars_1h = aggregate_bars(bars, ONE_HOUR_MS)
        if not bars_1h:
            return DriverResult(symbol=self.symbol, records=(), warmup_bars=self.warmup_bars, bars_used=0)

        layers = initial_layers or self.layers_factory(bars[0].close)
        stale_count = 0
        records: List[DecisionRecord] = []
        emissions = 0
        blocked = 0
        last_price = 0.0

        for index, bar in enumerate(bars):
            price = bar.close
            ctx = self.make_context(bars, bars_1h, index, layers, last_price)

            if index < self.warmup_bars:
                last_price = price
                continue

            decision = evaluate(ctx, self.cfg)
            records.append(
                DecisionRecord(ts_ms=bar.ts_ms, ctx_hash=ctx_hash(ctx), decision=decision)
            )

            if decision.blocked_reason:
                blocked += 1
            emissions += len(decision.intents)
            layers, stale_count = apply_state_patch(layers, decision.state_patch, stale_count)
            last_price = price

        return DriverResult(
            symbol=self.symbol,
            records=tuple(records),
            warmup_bars=self.warmup_bars,
            bars_used=len(bars),
            diagnostics={
                "intent_count": emissions,
                "blocked_count": blocked,
                "final_layers": len(layers),
                "final_stale_count": stale_count,
            },
        )
