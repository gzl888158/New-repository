"""grid 策略纯决策核（Pure Decision Core）。

职责：把「一个 tick 上是否触发某个网格层」的判定，从 GridStrategy 里剥离成
无副作用纯函数。本模块：
- 不 import okx_client / redis_cache / risk / execution / loguru；
- 不读取系统时间（唯一时间来自 `ctx.now_ms`）；
- 不写任何状态（只返回 `GridStatePatch` 建议）；
- 不产生日志（只返回原因码与诊断字段）。

判定顺序与线上 `GridStrategy._process_tick` 严格一致，逐段对应关系见下方注释。
数量与报单价不在此计算：数量归资金/Kelly 层，报单价归执行层（post_only/等位挂单）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple

from strategies.grid_strategy.decision_types import (
    EntryPenalty,
    GridDecision,
    GridDecisionConfig,
    GridDecisionContext,
    GridIntent,
    GridLayerState,
    GridRejection,
    GridStatePatch,
    QualityBreakdown,
    ReasonCode,
    ValidationResult,
)

__all__ = [
    "evaluate",
    "effective_buy_threshold",
    "effective_sell_threshold",
    "signal_quality",
    "entry_penalty",
    "validate_layer",
    "validate_spacing",
    "validate_order_price",
]

# 线上硬编码常量（迁移时保持数值不变，避免语义漂移）
_COUNTER_TREND_THRESHOLD_ADD = 0.03   # _effective_buy_threshold: 强下跌逆势加严
_SHORT_PREMIUM_BASE = 0.10            # _effective_sell_threshold: 默认做空溢价
_SHORT_PREMIUM_DOWNTREND = 0.05       # 强下跌时做空溢价下调
_MAX_PENDING_MIN = 1


def _safe_float(value: Any, default: float = 0.0) -> float:
    """容错取数：非法/NaN/Inf 一律回退默认值，保证核内不抛异常。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _bias_of(ctx: GridDecisionContext):
    """返回 (direction, strength)；无 bias 时返回 (0, 0.0)。"""
    bias = ctx.trend_bias
    if bias is None:
        return 0, 0.0
    return int(bias.direction), _safe_float(bias.strength, 0.0)


def _side_index(side: str) -> Optional[int]:
    """buy=0 / sell=1，其余返回 None。"""
    normalized = str(side or "").lower()
    if normalized == "buy":
        return 0
    if normalized == "sell":
        return 1
    return None


# ─────────────────────────────────────────────────────────────
# 阈值
# ─────────────────────────────────────────────────────────────
def effective_buy_threshold(ctx: GridDecisionContext, cfg: GridDecisionConfig) -> float:
    """买侧质量门槛 = 基础阈值 + 高风险叠加 + 逆势加严 - 顺势放宽 - 放松量。

    对应线上 `GridStrategy._effective_buy_threshold`。
    """
    threshold = cfg.min_signal_quality + _safe_float(ctx.risk_hour_margin, 0.0)

    direction, strength = _bias_of(ctx)
    if direction == -1 and strength > cfg.bias_counter_threshold:
        threshold += _COUNTER_TREND_THRESHOLD_ADD
    if (
        cfg.directional_bias_enabled
        and direction == 1
        and strength > cfg.directional_bias_strength
    ):
        threshold -= cfg.directional_bias_relief

    threshold -= max(0.0, _safe_float(ctx.capital.relaxation, 0.0))
    return max(cfg.buy_threshold_floor, threshold)


def effective_sell_threshold(ctx: GridDecisionContext, cfg: GridDecisionConfig) -> float:
    """卖侧质量门槛 = 基础阈值 + 做空溢价（方向自适应）+ 高风险叠加 - 放松量。

    对应线上 `GridStrategy._effective_sell_threshold`，结果钳制在
    [min_signal_quality, sell_signal_quality_cap]。
    """
    short_premium = _SHORT_PREMIUM_BASE

    direction, strength = _bias_of(ctx)
    if direction == -1 and strength > cfg.bias_counter_threshold:
        short_premium = _SHORT_PREMIUM_DOWNTREND
    if (
        cfg.directional_bias_enabled
        and direction == 1
        and strength > cfg.directional_bias_strength
    ):
        short_premium += cfg.directional_bias_penalty

    threshold = (
        cfg.min_signal_quality
        + short_premium
        + _safe_float(ctx.risk_hour_margin, 0.0)
    )
    threshold -= max(0.0, _safe_float(ctx.capital.relaxation, 0.0))
    return max(cfg.min_signal_quality, min(threshold, cfg.sell_signal_quality_cap))


# ─────────────────────────────────────────────────────────────
# 信号质量（0..1，六项分解）
# ─────────────────────────────────────────────────────────────
def signal_quality(
    ctx: GridDecisionContext,
    side: str,
    cfg: Optional[GridDecisionConfig] = None,
) -> QualityBreakdown:
    """网格信号质量评分，对应线上 `_calculate_grid_signal_quality`。

    六项：成交量确认 0.25 / 动量对齐 0.25 / 价差 0.25 / 市场状态 0.15 /
    近期成交率 0.10 / 统一趋势明细 ±0.10。
    缺数据时的兜底分沿用线上 P1-1 口径（0.05 / 0.08 / 0.02）。
    """
    cfg = cfg or GridDecisionConfig()
    normalized_side = str(side or "").lower()
    price = _safe_float(ctx.tick.price, 0.0)

    # 1. 成交量确认（0-0.25）
    volumes = ctx.quality.recent_trade_volumes
    recent = [_safe_float(v, 0.0) for v in volumes[-5:]] if len(volumes) >= 5 else []
    avg_vol = sum(recent) / len(recent) if recent else 0.0
    if len(recent) >= 5 and avg_vol > 0:
        if ctx.quality.spread_pct is not None:
            vol_24h = max(0.0, _safe_float(ctx.quality.vol_24h, 0.0))
            if vol_24h > avg_vol * 0.5:
                volume_score = 0.25 * min(1.0, vol_24h / (avg_vol * 2))
            else:
                volume_score = 0.05
        else:
            volume_score = 0.05
    else:
        volume_score = 0.05

    # 2. 价格动量对齐（0-0.25）——注意用的是「上一 tick 价」，与线上一致
    last_price = _safe_float(ctx.last_tick_price, 0.0)
    if last_price > 0 and price > 0:
        momentum = (price - last_price) / last_price
        if normalized_side == "buy" and momentum < 0:
            momentum_score = min(0.25, abs(momentum) * 50)
        elif normalized_side == "sell" and momentum > 0:
            momentum_score = min(0.25, momentum * 50)
        elif abs(momentum) < 0.0001:
            momentum_score = 0.15
        else:
            momentum_score = 0.05
    else:
        momentum_score = 0.05

    # 3. 价差检查（0-0.25）
    spread = ctx.quality.spread_pct
    if spread is None:
        spread_score = 0.05
    else:
        spread_value = _safe_float(spread, -1.0)
        if spread_value < 0:
            spread_score = 0.05
        elif spread_value < 0.001:
            spread_score = 0.25
        elif spread_value < 0.002:
            spread_score = 0.15
        elif spread_value < 0.005:
            spread_score = 0.08
        else:
            spread_score = 0.02

    # 4. 市场状态兼容（0-0.15）
    if not ctx.quality.market_state_known:
        market_state_score = 0.08
    elif ctx.quality.extreme_vol_active:
        market_state_score = 0.0
    else:
        market_state_score = 0.15

    # 5. 近期成交率（0-0.10）
    if ctx.layers:
        total = len(ctx.layers)
        filled = sum(1 for layer in ctx.layers if not layer.is_open_slot)
        fill_rate_score = 0.10 * (filled / total)
    else:
        fill_rate_score = 0.02

    # 6. 统一趋势明细（±0.10）
    unified_score = 0.0
    detail = ctx.unified_trend
    if detail is not None:
        direction = _safe_float(detail.direction, 0.0)
        adx_strength = _safe_float(detail.adx_strength, 0.0)
        if math.isfinite(direction) and math.isfinite(adx_strength):
            aligned = (normalized_side == "buy" and direction > 0) or (
                normalized_side == "sell" and direction < 0
            )
            opposing = (normalized_side == "buy" and direction < 0) or (
                normalized_side == "sell" and direction > 0
            )
            weight = max(0.0, min(1.0, adx_strength))
            if aligned:
                unified_score = 0.10 * weight
            elif opposing:
                unified_score = -0.10 * weight

    total_score = (
        volume_score
        + momentum_score
        + spread_score
        + market_state_score
        + fill_rate_score
        + unified_score
    )
    total_score = min(1.0, max(0.0, total_score))

    return QualityBreakdown(
        total=total_score,
        volume=volume_score,
        momentum=momentum_score,
        spread=spread_score,
        market_state=market_state_score,
        fill_rate=fill_rate_score,
        unified_trend=unified_score,
    )


# ─────────────────────────────────────────────────────────────
# 入场惩罚（扣分制）
# ─────────────────────────────────────────────────────────────
def entry_penalty(
    ctx: GridDecisionContext,
    side: str,
    cfg: Optional[GridDecisionConfig] = None,
) -> EntryPenalty:
    """入场确认惩罚，对应线上 `_confirm_grid_entry`（扣分制）。

    - 单方向连续止损熔断：硬性否决（hard_reject=True，返回 -1 语义）；
    - 强趋势逆势、分钟级反转、低量、薄盘：按项扣分。
    """
    cfg = cfg or GridDecisionConfig()
    normalized_side = str(side or "").lower()
    reason_codes: List[str] = []
    components: Dict[str, float] = {}

    side_index = _side_index(normalized_side)
    if side_index is not None and side_index < len(ctx.side_circuit_broken):
        if ctx.side_circuit_broken[side_index]:
            return EntryPenalty(
                penalty=-1.0,
                hard_reject=True,
                reason_codes=(ReasonCode.SIDE_CIRCUIT_BROKEN,),
                components={ReasonCode.SIDE_CIRCUIT_BROKEN: -1.0},
            )

    penalty = 0.0

    # 强趋势逆势扣分
    direction, strength = _bias_of(ctx)
    if strength > cfg.bias_penalty_threshold:
        is_counter = (direction == 1 and normalized_side == "sell") or (
            direction == -1 and normalized_side == "buy"
        )
        if is_counter:
            value = min(
                cfg.counter_trend_penalty_cap,
                cfg.counter_trend_penalty_base + strength * cfg.counter_trend_penalty_scale,
            )
            penalty += value
            components[ReasonCode.PENALTY_COUNTER_TREND] = value
            reason_codes.append(ReasonCode.PENALTY_COUNTER_TREND)

    # 分钟级反转扣分（metrics 缺失/阈值为 0 时视为放行，与线上一致）
    if cfg.minute_rebound_threshold > 0 and ctx.minute_rebound is not None:
        rise = max(0.0, _safe_float(ctx.minute_rebound.rise, 0.0))
        drop = max(0.0, _safe_float(ctx.minute_rebound.drop, 0.0))
        blocked = (
            rise >= cfg.minute_rebound_threshold
            if normalized_side == "sell"
            else drop >= cfg.minute_rebound_threshold
        )
        if blocked:
            penalty += cfg.minute_rebound_penalty
            components[ReasonCode.PENALTY_MINUTE_REBOUND] = cfg.minute_rebound_penalty
            reason_codes.append(ReasonCode.PENALTY_MINUTE_REBOUND)

    # 成交量确认扣分
    volume = _safe_float(ctx.tick.volume, 0.0)
    volumes = ctx.quality.recent_trade_volumes
    recent = [_safe_float(v, 0.0) for v in volumes[-5:]] if len(volumes) >= 5 else []
    avg_vol = sum(recent) / len(recent) if recent else 0.0
    if volume > 0 and len(recent) >= 5 and avg_vol > 0 and volume < avg_vol * 0.1:
        penalty += cfg.low_volume_penalty
        components[ReasonCode.PENALTY_LOW_VOLUME] = cfg.low_volume_penalty
        reason_codes.append(ReasonCode.PENALTY_LOW_VOLUME)

    # 买卖盘压力扣分
    bid_volume = _safe_float(ctx.tick.bid_volume, 0.0)
    ask_volume = _safe_float(ctx.tick.ask_volume, 0.0)
    if normalized_side == "buy":
        if ask_volume > 0 and bid_volume / ask_volume < 0.2:
            penalty += cfg.thin_book_penalty
            components[ReasonCode.PENALTY_THIN_BOOK] = cfg.thin_book_penalty
            reason_codes.append(ReasonCode.PENALTY_THIN_BOOK)
    else:
        if bid_volume > 0 and ask_volume / bid_volume < 0.2:
            penalty += cfg.thin_book_penalty
            components[ReasonCode.PENALTY_THIN_BOOK] = cfg.thin_book_penalty
            reason_codes.append(ReasonCode.PENALTY_THIN_BOOK)

    return EntryPenalty(
        penalty=penalty,
        hard_reject=False,
        reason_codes=tuple(reason_codes),
        components=components,
    )


# ─────────────────────────────────────────────────────────────
# 层级校验
# ─────────────────────────────────────────────────────────────
def validate_layer(
    ctx: GridDecisionContext,
    side: str,
    layer: GridLayerState,
    cfg: Optional[GridDecisionConfig] = None,
) -> ValidationResult:
    """网格层校验，对应线上 `_validate_grid_signal`。

    检查顺序（与线上一致）：
    1. 网格价与现价距离（超过 6×ATR 判无效；极端偏离或连续 stale 建议重建）；
    2. 层冷却与最大重试；
    3. 网格方向与趋势偏置兼容性。
    """
    cfg = cfg or GridDecisionConfig()
    normalized_side = str(side or "").lower()
    price = _safe_float(ctx.tick.price, 0.0)
    atr = _safe_float(ctx.atr_1h, 0.0)
    grid_price = _safe_float(layer.price, 0.0)

    if atr > 0 and price > 0 and grid_price > 0:
        distance = abs(grid_price - price) / price
        max_reasonable = atr * cfg.atr_distance_multiple / price
        if distance > max_reasonable:
            detail = {
                "distance": distance,
                "max_reasonable": max_reasonable,
                "grid_price": grid_price,
                "price": price,
                "atr": atr,
            }
            if distance > cfg.extreme_deviation_threshold:
                return ValidationResult(
                    is_valid=False,
                    reason_code=ReasonCode.GRID_PRICE_EXTREME_DEVIATION,
                    detail=detail,
                    suggest_rebuild=True,
                )
            if ctx.stale_count >= cfg.stale_rebuild_count:
                return ValidationResult(
                    is_valid=False,
                    reason_code=ReasonCode.GRID_PRICE_TOO_FAR,
                    detail=detail,
                    suggest_rebuild=True,
                )
            return ValidationResult(
                is_valid=False,
                reason_code=ReasonCode.GRID_PRICE_TOO_FAR,
                detail=detail,
                suggest_rebuild=False,
                reset_stale_count=False,
            )
        reset_stale = True
    else:
        reset_stale = False

    if layer.rollback_cooldown_until_ms > ctx.now_ms:
        return ValidationResult(
            is_valid=False,
            reason_code=ReasonCode.LAYER_ROLLBACK_COOLDOWN,
            detail={
                "cooldown_until_ms": layer.rollback_cooldown_until_ms,
                "now_ms": ctx.now_ms,
            },
            reset_stale_count=reset_stale,
        )

    if layer.retry_count >= cfg.max_retries:
        return ValidationResult(
            is_valid=False,
            reason_code=ReasonCode.LAYER_MAX_RETRIES,
            detail={"retry_count": layer.retry_count, "max_retries": cfg.max_retries},
            reset_stale_count=reset_stale,
        )

    direction, strength = _bias_of(ctx)
    if direction != 0 and strength > cfg.bias_counter_threshold:
        if direction == 1 and normalized_side == "sell":
            return ValidationResult(
                is_valid=False,
                reason_code=ReasonCode.TREND_INCOMPATIBLE,
                detail={"direction": direction, "strength": strength, "side": normalized_side},
                reset_stale_count=reset_stale,
            )
        if direction == -1 and normalized_side == "buy":
            return ValidationResult(
                is_valid=False,
                reason_code=ReasonCode.TREND_INCOMPATIBLE,
                detail={"direction": direction, "strength": strength, "side": normalized_side},
                reset_stale_count=reset_stale,
            )

    return ValidationResult(
        is_valid=True,
        reason_code=ReasonCode.GRID_PRICE_VALID,
        reset_stale_count=reset_stale,
    )


# ─────────────────────────────────────────────────────────────
# 执行侧纯计算门禁（P2-1 / M3：只依赖 ctx 已有数据，故上移进核）
# ─────────────────────────────────────────────────────────────
def validate_spacing(
    ctx: GridDecisionContext,
    cfg: Optional[GridDecisionConfig] = None,
) -> ValidationResult:
    """P32 网格最小间距门禁，对应线上 `_trigger_grid_order` 头部检查。

    口径：``min_profitable_spacing = taker_fee * 2 * 4``（双边手续费 × 4）。
    间距不足时每格利润覆盖不了手续费，属于结构性亏损，必须在开仓前拦下。
    该检查与具体网格层无关，但放在逐层判定内以保持与线上「执行前最后一道」的顺序一致。
    """
    cfg = cfg or GridDecisionConfig()
    spacing = _safe_float(ctx.actual_grid_spacing, 0.0)
    min_profitable = _safe_float(cfg.taker_fee_rate, 0.0) * cfg.spacing_fee_multiple
    detail = {
        "actual_spacing": spacing,
        "min_profitable_spacing": min_profitable,
        "taker_fee_rate": _safe_float(cfg.taker_fee_rate, 0.0),
        "spacing_fee_multiple": cfg.spacing_fee_multiple,
    }
    if spacing <= 0 or spacing <= min_profitable:
        return ValidationResult(
            is_valid=False,
            reason_code=ReasonCode.GRID_SPACING_TOO_TIGHT,
            detail=detail,
        )
    return ValidationResult(is_valid=True, reason_code=ReasonCode.SPACING_OK, detail=detail)


def validate_order_price(
    ctx: GridDecisionContext,
    grid_price: float,
    cfg: Optional[GridDecisionConfig] = None,
) -> ValidationResult:
    """P28 报单价偏离门禁，对应线上 `_trigger_grid_order` 的最终价格复核。

    线上用「下单前重新拉取的 ticker 现价」复核；Adapter 已把最新价放进
    `ctx.tick.price`，故此处是纯比较：偏离 > 10% 直接拒绝并建议重建网格。
    符号极性用绝对值，买卖两侧对称。
    """
    cfg = cfg or GridDecisionConfig()
    market_price = _safe_float(ctx.tick.price, 0.0)
    target = _safe_float(grid_price, 0.0)
    if market_price <= 0 or target <= 0:
        # 价格不可用时不在此处否决，由上游 tick 校验与质量门槛兜底
        return ValidationResult(
            is_valid=True,
            reason_code=ReasonCode.ORDER_PRICE_VALID,
            detail={"skipped": "invalid_price", "market_price": market_price, "grid_price": target},
        )

    distance = abs(target - market_price) / market_price
    detail = {
        "grid_price": target,
        "market_price": market_price,
        "distance": distance,
        "max_deviation": cfg.max_order_price_deviation,
    }
    if distance > cfg.max_order_price_deviation:
        return ValidationResult(
            is_valid=False,
            reason_code=ReasonCode.ORDER_PRICE_DEVIATION,
            detail=detail,
        )
    return ValidationResult(
        is_valid=True,
        reason_code=ReasonCode.ORDER_PRICE_VALID,
        detail=detail,
    )


# ─────────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────────
def _blocked(reason_code: str, detail: Optional[Dict[str, Any]] = None) -> GridDecision:
    return GridDecision(
        blocked_reason=reason_code,
        diagnostics={"reason": reason_code, **(detail or {})},
    )


def _effective_retry_count(
    ctx: GridDecisionContext,
    layer: GridLayerState,
    cfg: GridDecisionConfig,
) -> Tuple[int, bool]:
    """返回 (有效重试次数, 是否触发 1 小时重置)。"""
    if layer.retry_first_ms > 0 and ctx.now_ms - layer.retry_first_ms > cfg.retry_reset_ms:
        return 0, True
    return int(layer.retry_count), False


@dataclass(frozen=True)
class _LayerOutcome:
    """单层判定结果（供 `evaluate` 聚合，避免主入口变成巨石函数）。"""

    rejection: Optional[GridRejection] = None
    intent: Optional[GridIntent] = None
    reset_retry: bool = False
    increment_stale: bool = False
    reset_stale: bool = False
    rebuild_suggested: bool = False


def _build_intent(
    ctx: GridDecisionContext,
    layer: GridLayerState,
    side: str,
    price: float,
    last_price: float,
    quality: QualityBreakdown,
    penalty: EntryPenalty,
    validation: ValidationResult,
    spacing: ValidationResult,
    order_price: ValidationResult,
    threshold: float,
) -> GridIntent:
    """组装开仓意图（不含数量与报单价：数量归资金层，报单价归执行层）。"""
    effective_quality = quality.total - penalty.penalty
    return GridIntent(
        symbol=ctx.symbol,
        side=side,
        grid_index=layer.index,
        grid_price=_safe_float(layer.price, 0.0),
        layer=layer.index,
        quality=quality.total,
        confidence=quality.total,
        trigger_price=price,
        reason_codes=(
            ReasonCode.OPEN_INTENT,
            validation.reason_code,
            spacing.reason_code,
            order_price.reason_code,
            *penalty.reason_codes,
        ),
        diagnostics={
            "quality": {
                "total": quality.total,
                "volume": quality.volume,
                "momentum": quality.momentum,
                "spread": quality.spread,
                "market_state": quality.market_state,
                "fill_rate": quality.fill_rate,
                "unified_trend": quality.unified_trend,
            },
            "penalty": {
                "total": penalty.penalty,
                "components": dict(penalty.components),
            },
            "effective_quality": effective_quality,
            "threshold": threshold,
            "last_tick_price": last_price,
        },
    )


def _evaluate_layer(
    ctx: GridDecisionContext,
    layer: GridLayerState,
    cfg: GridDecisionConfig,
    buy_threshold: float,
    sell_threshold: float,
    price: float,
    last_price: float,
) -> _LayerOutcome:
    """单层判定：占位 → 冷却 → 重试 → 触发 → 惩罚 → 质量 → 校验 → 间距 → 偏离 → 意图。

    判定顺序与线上 `_process_tick` 逐条对应，任何顺序调整都会改变拒绝原因码。
    """
    side = str(layer.side or "").lower()

    # 已占位（pending / filled）
    if not layer.is_open_slot:
        return _LayerOutcome(
            rejection=GridRejection(layer.index, ReasonCode.LAYER_FILLED, {"filled": layer.filled})
        )

    # 回滚冷却
    if layer.rollback_cooldown_until_ms > ctx.now_ms:
        return _LayerOutcome(
            rejection=GridRejection(
                layer.index,
                ReasonCode.LAYER_ROLLBACK_COOLDOWN,
                {
                    "cooldown_until_ms": layer.rollback_cooldown_until_ms,
                    "now_ms": ctx.now_ms,
                },
            )
        )

    # 重试计数（超过 1 小时自动重置）
    retry_count, retry_reset = _effective_retry_count(ctx, layer, cfg)
    effective_layer = layer
    if retry_reset:
        # 线上在重置时已把字典里的计数 pop 掉，故后续校验看到的应为 0
        effective_layer = replace(layer, retry_count=0, retry_first_ms=0)
    if retry_count >= cfg.max_retries:
        return _LayerOutcome(
            rejection=GridRejection(
                layer.index,
                ReasonCode.LAYER_MAX_RETRIES,
                {"retry_count": retry_count, "max_retries": cfg.max_retries},
            ),
            reset_retry=retry_reset,
        )

    # 触发条件（价格自上而下穿买层 / 自下而上穿卖层）
    triggered = False
    if side == "buy" and last_price > layer.price >= price:
        triggered = True
    elif side == "sell":
        if ctx.long_only:
            if last_price < layer.price <= price:
                return _LayerOutcome(
                    rejection=GridRejection(
                        layer.index,
                        ReasonCode.LONG_ONLY_SELL_BLOCKED,
                        {"layer_price": layer.price, "price": price},
                    ),
                    reset_retry=retry_reset,
                )
            return _LayerOutcome(reset_retry=retry_reset)
        if last_price < layer.price <= price:
            triggered = True

    if not triggered:
        return _LayerOutcome(
            rejection=GridRejection(
                layer.index,
                ReasonCode.LAYER_NOT_TRIGGERED,
                {"layer_price": layer.price, "last_price": last_price, "price": price},
            ),
            reset_retry=retry_reset,
        )

    # 入场惩罚（熔断 = 硬性否决）
    penalty = entry_penalty(ctx, side, cfg)
    if penalty.hard_reject:
        return _LayerOutcome(
            rejection=GridRejection(
                layer.index,
                ReasonCode.SIDE_CIRCUIT_BROKEN,
                {"penalty": penalty.penalty, "reasons": list(penalty.reason_codes)},
            ),
            reset_retry=retry_reset,
        )

    # 质量分与门槛
    quality = signal_quality(ctx, side, cfg)
    effective_quality = quality.total - penalty.penalty
    threshold = buy_threshold if side == "buy" else sell_threshold
    if effective_quality < threshold:
        return _LayerOutcome(
            rejection=GridRejection(
                layer.index,
                ReasonCode.QUALITY_BELOW_THRESHOLD,
                {
                    "quality": quality.total,
                    "penalty": penalty.penalty,
                    "effective_quality": effective_quality,
                    "threshold": threshold,
                    "side": side,
                },
            ),
            reset_retry=retry_reset,
        )

    # 网格层校验
    validation = validate_layer(ctx, side, effective_layer, cfg)
    if not validation.is_valid:
        return _LayerOutcome(
            rejection=GridRejection(layer.index, validation.reason_code, validation.detail),
            reset_retry=retry_reset,
            increment_stale=validation.reason_code == ReasonCode.GRID_PRICE_TOO_FAR,
            reset_stale=validation.reset_stale_count,
            rebuild_suggested=validation.suggest_rebuild,
        )

    # P32 间距门禁（线上位于 _trigger_grid_order 头部，此处前移到执行前最后一道）
    spacing = validate_spacing(ctx, cfg)
    if not spacing.is_valid:
        return _LayerOutcome(
            rejection=GridRejection(layer.index, spacing.reason_code, spacing.detail),
            reset_retry=retry_reset,
        )

    # P28 报单价偏离门禁（线上 >10% 拒绝并触发重建）
    order_price = validate_order_price(ctx, layer.price, cfg)
    if not order_price.is_valid:
        return _LayerOutcome(
            rejection=GridRejection(layer.index, order_price.reason_code, order_price.detail),
            reset_retry=retry_reset,
            rebuild_suggested=True,
        )

    return _LayerOutcome(
        intent=_build_intent(
            ctx, layer, side, price, last_price, quality, penalty,
            validation, spacing, order_price, threshold,
        ),
        reset_retry=retry_reset,
    )


def evaluate(
    ctx: GridDecisionContext,
    cfg: Optional[GridDecisionConfig] = None,
) -> GridDecision:
    """一次 tick 的网格决策（每 tick 最多返回 1 个开仓意图）。

    门禁顺序严格对齐线上 `_process_tick`：
    Adapter 透传阻断 → 逐币暂停 → 极端波动暂停 → 首 tick → 无网格 →
    日内亏损 → 数据陈旧 → pending 上限 → 逐层判定。
    """
    cfg = cfg or GridDecisionConfig()
    price = _safe_float(ctx.tick.price, 0.0)
    last_price = _safe_float(ctx.last_tick_price, 0.0)

    if ctx.blocked_reason:
        return _blocked(ReasonCode.BLOCKED_BY_ADAPTER, {"adapter_reason": ctx.blocked_reason})
    if ctx.paused:
        return _blocked(ReasonCode.BLOCKED_PAUSED)
    if ctx.extreme_vol_until_ms > 0 and ctx.now_ms < ctx.extreme_vol_until_ms:
        return _blocked(
            ReasonCode.BLOCKED_EXTREME_VOL_PAUSE,
            {"until_ms": ctx.extreme_vol_until_ms, "now_ms": ctx.now_ms},
        )

    # 首个 tick：只记录基准价，不做任何判定
    if last_price <= 0:
        return GridDecision(
            state_patch=GridStatePatch(last_tick_price=price),
            diagnostics={"reason": ReasonCode.FIRST_TICK, "price": price},
        )

    if not ctx.layers:
        return GridDecision(
            diagnostics={"reason": ReasonCode.NO_GRIDS, "price": price},
        )

    if ctx.daily_loss_limit_hit:
        return _blocked(ReasonCode.BLOCKED_DAILY_LOSS_LIMIT)

    if ctx.market_data_stale:
        return _blocked(ReasonCode.BLOCKED_STALE_MARKET_DATA)

    max_pending = max(_MAX_PENDING_MIN, len(ctx.layers) // max(1, cfg.pending_divisor))
    if ctx.pending_count >= max_pending:
        return _blocked(
            ReasonCode.BLOCKED_PENDING_LIMIT,
            {"pending_count": ctx.pending_count, "max_pending": max_pending},
        )

    buy_threshold = effective_buy_threshold(ctx, cfg)
    sell_threshold = effective_sell_threshold(ctx, cfg)

    rejections: List[GridRejection] = []
    intents: List[GridIntent] = []
    mark_pending: List[Tuple[int, int]] = []
    mark_filled_pending: List[int] = []
    reset_retry: List[int] = []
    increment_stale = False
    reset_stale = False
    rebuild_suggested = False

    for layer in ctx.layers:
        outcome = _evaluate_layer(
            ctx, layer, cfg, buy_threshold, sell_threshold, price, last_price
        )
        if outcome.rejection is not None:
            rejections.append(outcome.rejection)
        if outcome.reset_retry:
            reset_retry.append(layer.index)
        increment_stale = increment_stale or outcome.increment_stale
        reset_stale = reset_stale or outcome.reset_stale
        rebuild_suggested = rebuild_suggested or outcome.rebuild_suggested
        if outcome.intent is not None:
            intents.append(outcome.intent)
            mark_pending.append((layer.index, ctx.now_ms))
            mark_filled_pending.append(layer.index)
            break  # 每 tick 只触发一个网格

    patch = GridStatePatch(
        last_tick_price=price,
        mark_pending=tuple(mark_pending),
        mark_filled_pending=tuple(mark_filled_pending),
        increment_stale_count=increment_stale and not reset_stale,
        reset_stale_count=reset_stale,
        reset_retry=tuple(reset_retry),
        rebuild_suggested=rebuild_suggested,
    )

    return GridDecision(
        intents=tuple(intents),
        rejections=tuple(rejections),
        state_patch=patch,
        diagnostics={
            "price": price,
            "last_tick_price": last_price,
            "buy_threshold": buy_threshold,
            "sell_threshold": sell_threshold,
            "pending_count": ctx.pending_count,
            "max_pending": max_pending,
            "layer_count": len(ctx.layers),
            "evaluated_layers": len(ctx.layers),
        },
    )
