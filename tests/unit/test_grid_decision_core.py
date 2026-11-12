"""grid 决策核（P2-1 / M1）单测。

覆盖：
1. 买/卖门槛的方向偏置、放松量、上下限钳制；
2. 信号质量六项分解与缺数据兜底；
3. 入场惩罚（含连续止损熔断硬否决）；
4. 网格层校验（距离/冷却/重试/趋势兼容/重建建议）；
5. evaluate 门禁顺序、每 tick 最多一个意图、状态补丁；
6. 纯函数约束（AST 静态检查）与确定性。

说明：本文件只测纯函数，不启动策略、不连交易所、不写任何状态。
"""

import ast
from pathlib import Path

import pytest

from strategies.grid_strategy.decision_core import (
    effective_buy_threshold,
    effective_sell_threshold,
    entry_penalty,
    evaluate,
    signal_quality,
    validate_layer,
    validate_order_price,
    validate_spacing,
)
from strategies.grid_strategy.decision_types import (
    CapitalSnapshot,
    GridDecisionConfig,
    GridDecisionContext,
    GridLayerState,
    MinuteRebound,
    QualityInputs,
    ReasonCode,
    TickSnapshot,
    TrendBias,
    UnifiedTrendDetail,
)

NOW = 1_700_000_000_000
SYMBOL = "BTC-USDT-SWAP"


# ─────────────────────────── 构造工具 ───────────────────────────
def make_layer(
    index: int = 0,
    price: float = 100.0,
    side: str = "buy",
    filled: str = "",
    retry_count: int = 0,
    retry_first_ms: int = 0,
    cooldown_until_ms: int = 0,
) -> GridLayerState:
    return GridLayerState(
        index=index,
        price=price,
        side=side,
        filled=filled,
        retry_count=retry_count,
        retry_first_ms=retry_first_ms,
        rollback_cooldown_until_ms=cooldown_until_ms,
    )


def make_quality(**overrides) -> QualityInputs:
    base = dict(
        vol_24h=1000.0,
        recent_trade_volumes=(100.0, 100.0, 100.0, 100.0, 100.0),
        spread_pct=0.0005,
        market_state_known=True,
        extreme_vol_active=False,
    )
    base.update(overrides)
    return QualityInputs(**base)


def make_ctx(**overrides) -> GridDecisionContext:
    base = dict(
        now_ms=NOW,
        symbol=SYMBOL,
        tick=TickSnapshot(
            price=100.0,
            bid=99.95,
            ask=100.05,
            bid_volume=10.0,
            ask_volume=10.0,
            volume=100.0,
        ),
        last_tick_price=101.0,
        layers=(make_layer(),),
        atr_1h=1.0,
        # 默认给一个「足够宽」的真实网格间距（0.004 = taker_fee*8 是 P32 下限）
        actual_grid_spacing=0.01,
        trend_bias=None,
        unified_trend=None,
        quality=make_quality(),
        minute_rebound=None,
        pending_count=0,
        capital=CapitalSnapshot(),
        side_circuit_broken=(False, False),
        risk_hour_margin=0.0,
        long_only=False,
        stale_count=0,
        paused=False,
        extreme_vol_until_ms=0,
        daily_loss_limit_hit=False,
        market_data_stale=False,
        blocked_reason=None,
    )
    base.update(overrides)
    return GridDecisionContext(**base)


CFG = GridDecisionConfig()


# ─────────────────────────── 门槛 ───────────────────────────
def test_buy_threshold_default():
    assert effective_buy_threshold(make_ctx(), CFG) == pytest.approx(0.35)


def test_buy_threshold_counter_trend_adds_penalty():
    ctx = make_ctx(trend_bias=TrendBias(direction=-1, strength=0.02))
    assert effective_buy_threshold(ctx, CFG) == pytest.approx(0.38)


def test_buy_threshold_uptrend_relief():
    ctx = make_ctx(trend_bias=TrendBias(direction=1, strength=0.02))
    assert effective_buy_threshold(ctx, CFG) == pytest.approx(0.32)


def test_buy_threshold_relief_disabled_by_config():
    ctx = make_ctx(trend_bias=TrendBias(direction=1, strength=0.02))
    cfg = GridDecisionConfig(directional_bias_enabled=False)
    assert effective_buy_threshold(ctx, cfg) == pytest.approx(0.35)


def test_buy_threshold_respects_floor():
    ctx = make_ctx(capital=CapitalSnapshot(relaxation=0.10))
    assert effective_buy_threshold(ctx, CFG) == pytest.approx(0.30)


def test_buy_threshold_ignores_negative_relaxation():
    ctx = make_ctx(capital=CapitalSnapshot(relaxation=-0.5))
    assert effective_buy_threshold(ctx, CFG) == pytest.approx(0.35)


def test_sell_threshold_default_includes_short_premium():
    assert effective_sell_threshold(make_ctx(), CFG) == pytest.approx(0.45)


def test_sell_threshold_downtrend_reduces_premium():
    ctx = make_ctx(trend_bias=TrendBias(direction=-1, strength=0.02))
    assert effective_sell_threshold(ctx, CFG) == pytest.approx(0.40)


def test_sell_threshold_uptrend_adds_penalty():
    ctx = make_ctx(trend_bias=TrendBias(direction=1, strength=0.02))
    assert effective_sell_threshold(ctx, CFG) == pytest.approx(0.55)


def test_sell_threshold_capped():
    ctx = make_ctx(risk_hour_margin=0.6)
    assert effective_sell_threshold(ctx, CFG) == pytest.approx(0.85)


def test_sell_threshold_clamped_at_min():
    ctx = make_ctx(capital=CapitalSnapshot(relaxation=0.5))
    assert effective_sell_threshold(ctx, CFG) == pytest.approx(0.35)


# ─────────────────────────── 信号质量 ───────────────────────────
def test_quality_full_score_components():
    result = signal_quality(make_ctx(), "buy", CFG)
    assert result.volume == pytest.approx(0.25)
    assert result.momentum == pytest.approx(0.25)
    assert result.spread == pytest.approx(0.25)
    assert result.market_state == pytest.approx(0.15)
    assert result.fill_rate == pytest.approx(0.0)
    assert result.unified_trend == pytest.approx(0.0)
    assert result.total == pytest.approx(0.90)


def test_quality_volume_partial_ratio():
    ctx = make_ctx(quality=make_quality(vol_24h=150.0))
    result = signal_quality(ctx, "buy", CFG)
    assert result.volume == pytest.approx(0.1875)


def test_quality_no_trade_history_fallback():
    ctx = make_ctx(quality=make_quality(recent_trade_volumes=()))
    assert signal_quality(ctx, "buy", CFG).volume == pytest.approx(0.05)


def test_quality_insufficient_trade_history_fallback():
    ctx = make_ctx(quality=make_quality(recent_trade_volumes=(100.0, 100.0)))
    assert signal_quality(ctx, "buy", CFG).volume == pytest.approx(0.05)


def test_quality_missing_ticker_fallback():
    ctx = make_ctx(quality=make_quality(spread_pct=None))
    result = signal_quality(ctx, "buy", CFG)
    assert result.volume == pytest.approx(0.05)
    assert result.spread == pytest.approx(0.05)


@pytest.mark.parametrize(
    "spread,expected",
    [
        (0.0005, 0.25),
        (0.0015, 0.15),
        (0.003, 0.08),
        (0.01, 0.02),
    ],
)
def test_quality_spread_bands(spread, expected):
    ctx = make_ctx(quality=make_quality(spread_pct=spread))
    assert signal_quality(ctx, "buy", CFG).spread == pytest.approx(expected)


def test_quality_momentum_neutral():
    ctx = make_ctx(last_tick_price=100.0)
    assert signal_quality(ctx, "buy", CFG).momentum == pytest.approx(0.15)


def test_quality_momentum_adverse_for_buy():
    ctx = make_ctx(tick=TickSnapshot(price=101.0, bid=100.9, ask=101.1), last_tick_price=100.0)
    assert signal_quality(ctx, "buy", CFG).momentum == pytest.approx(0.05)


def test_quality_market_state_unknown():
    ctx = make_ctx(quality=make_quality(market_state_known=False))
    assert signal_quality(ctx, "buy", CFG).market_state == pytest.approx(0.08)


def test_quality_market_state_extreme_vol():
    ctx = make_ctx(quality=make_quality(extreme_vol_active=True))
    assert signal_quality(ctx, "buy", CFG).market_state == pytest.approx(0.0)


def test_quality_fill_rate_counts_pending_and_filled():
    ctx = make_ctx(
        layers=(
            make_layer(index=0, filled="pending"),
            make_layer(index=1, filled="filled"),
        )
    )
    assert signal_quality(ctx, "buy", CFG).fill_rate == pytest.approx(0.10)


def test_quality_unified_trend_aligned_and_opposing():
    aligned = make_ctx(unified_trend=UnifiedTrendDetail(direction=1.0, adx_strength=0.5))
    opposed = make_ctx(unified_trend=UnifiedTrendDetail(direction=-1.0, adx_strength=0.5))
    assert signal_quality(aligned, "buy", CFG).unified_trend == pytest.approx(0.05)
    assert signal_quality(opposed, "buy", CFG).unified_trend == pytest.approx(-0.05)


def test_quality_total_clamped_to_one():
    ctx = make_ctx(
        quality=make_quality(vol_24h=10000.0),
        layers=(
            make_layer(index=0, filled="filled"),
            make_layer(index=1, filled="pending"),
        ),
        unified_trend=UnifiedTrendDetail(direction=1.0, adx_strength=1.0),
    )
    assert signal_quality(ctx, "buy", CFG).total == pytest.approx(1.0)


# ─────────────────────────── 入场惩罚 ───────────────────────────
def test_penalty_buy_circuit_breaker_is_hard_reject():
    ctx = make_ctx(side_circuit_broken=(True, False))
    result = entry_penalty(ctx, "buy", CFG)
    assert result.hard_reject is True
    assert result.penalty == pytest.approx(-1.0)
    assert ReasonCode.SIDE_CIRCUIT_BROKEN in result.reason_codes


def test_penalty_sell_circuit_breaker_only_affects_sell():
    ctx = make_ctx(side_circuit_broken=(False, True))
    assert entry_penalty(ctx, "buy", CFG).hard_reject is False
    assert entry_penalty(ctx, "sell", CFG).hard_reject is True


def test_penalty_counter_trend_scales_with_strength():
    ctx = make_ctx(trend_bias=TrendBias(direction=-1, strength=0.1))
    result = entry_penalty(ctx, "buy", CFG)
    assert result.penalty == pytest.approx(0.115)
    assert ReasonCode.PENALTY_COUNTER_TREND in result.reason_codes


def test_penalty_counter_trend_capped():
    ctx = make_ctx(trend_bias=TrendBias(direction=-1, strength=0.5))
    assert entry_penalty(ctx, "buy", CFG).penalty == pytest.approx(0.15)


def test_penalty_counter_trend_ignored_below_threshold():
    ctx = make_ctx(trend_bias=TrendBias(direction=-1, strength=0.05))
    assert entry_penalty(ctx, "buy", CFG).penalty == pytest.approx(0.0)


def test_penalty_minute_rebound_blocks_sell_on_rise():
    ctx = make_ctx(minute_rebound=MinuteRebound(rise=0.006, drop=0.0))
    assert entry_penalty(ctx, "sell", CFG).penalty == pytest.approx(0.08)


def test_penalty_minute_rebound_blocks_buy_on_drop():
    ctx = make_ctx(minute_rebound=MinuteRebound(rise=0.0, drop=0.006))
    assert entry_penalty(ctx, "buy", CFG).penalty == pytest.approx(0.08)


def test_penalty_minute_rebound_opposite_direction_not_penalized():
    ctx = make_ctx(minute_rebound=MinuteRebound(rise=0.006, drop=0.0))
    assert entry_penalty(ctx, "buy", CFG).penalty == pytest.approx(0.0)


def test_penalty_minute_rebound_disabled_by_zero_threshold():
    ctx = make_ctx(minute_rebound=MinuteRebound(rise=0.01, drop=0.01))
    assert entry_penalty(ctx, "sell", GridDecisionConfig(minute_rebound_threshold=0.0)).penalty == pytest.approx(0.0)


def test_penalty_low_volume():
    ctx = make_ctx(tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05,
                                     bid_volume=10.0, ask_volume=10.0, volume=5.0))
    assert entry_penalty(ctx, "buy", CFG).penalty == pytest.approx(0.05)


def test_penalty_thin_bid_book_for_sell():
    ctx = make_ctx(tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05,
                                     bid_volume=10.0, ask_volume=1.0, volume=100.0))
    result = entry_penalty(ctx, "sell", CFG)
    assert result.penalty == pytest.approx(0.05)
    assert ReasonCode.PENALTY_THIN_BOOK in result.reason_codes


def test_penalty_thin_ask_book_for_buy():
    ctx = make_ctx(tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05,
                                     bid_volume=1.0, ask_volume=10.0, volume=100.0))
    assert entry_penalty(ctx, "buy", CFG).penalty == pytest.approx(0.05)


# ─────────────────────────── 层级校验 ───────────────────────────
def test_validate_too_far_without_rebuild():
    ctx = make_ctx(last_tick_price=110.0, atr_1h=0.5)
    result = validate_layer(ctx, "buy", make_layer(price=104.0), CFG)
    assert result.is_valid is False
    assert result.reason_code == ReasonCode.GRID_PRICE_TOO_FAR
    assert result.suggest_rebuild is False


def test_validate_extreme_deviation_suggests_rebuild():
    ctx = make_ctx(last_tick_price=130.0, atr_1h=0.5)
    result = validate_layer(ctx, "buy", make_layer(price=111.0), CFG)
    assert result.reason_code == ReasonCode.GRID_PRICE_EXTREME_DEVIATION
    assert result.suggest_rebuild is True


def test_validate_stale_count_triggers_rebuild():
    ctx = make_ctx(last_tick_price=110.0, atr_1h=0.5, stale_count=5)
    result = validate_layer(ctx, "buy", make_layer(price=104.0), CFG)
    assert result.reason_code == ReasonCode.GRID_PRICE_TOO_FAR
    assert result.suggest_rebuild is True


def test_validate_skips_distance_check_without_atr():
    ctx = make_ctx(atr_1h=0.0)
    result = validate_layer(ctx, "buy", make_layer(price=104.0), CFG)
    assert result.is_valid is True


def test_validate_rollback_cooldown_blocks():
    ctx = make_ctx()
    result = validate_layer(ctx, "buy", make_layer(cooldown_until_ms=NOW + 1), CFG)
    assert result.reason_code == ReasonCode.LAYER_ROLLBACK_COOLDOWN


def test_validate_max_retries_blocks():
    ctx = make_ctx()
    result = validate_layer(ctx, "buy", make_layer(retry_count=6), CFG)
    assert result.reason_code == ReasonCode.LAYER_MAX_RETRIES


def test_validate_trend_incompatible_sell_in_uptrend():
    ctx = make_ctx(trend_bias=TrendBias(direction=1, strength=0.02))
    result = validate_layer(ctx, "sell", make_layer(side="sell"), CFG)
    assert result.reason_code == ReasonCode.TREND_INCOMPATIBLE


def test_validate_valid_resets_stale_count():
    ctx = make_ctx()
    result = validate_layer(ctx, "buy", make_layer(), CFG)
    assert result.is_valid is True
    assert result.reset_stale_count is True


# ─────────────────────────── evaluate 门禁 ───────────────────────────
def test_evaluate_blocked_by_adapter_reason():
    decision = evaluate(make_ctx(blocked_reason="risk_gate_pause"), CFG)
    assert decision.blocked_reason == ReasonCode.BLOCKED_BY_ADAPTER
    assert decision.diagnostics["adapter_reason"] == "risk_gate_pause"


def test_evaluate_blocked_when_paused():
    assert evaluate(make_ctx(paused=True), CFG).blocked_reason == ReasonCode.BLOCKED_PAUSED


def test_evaluate_blocked_during_extreme_vol_pause():
    ctx = make_ctx(extreme_vol_until_ms=NOW + 1000)
    assert evaluate(ctx, CFG).blocked_reason == ReasonCode.BLOCKED_EXTREME_VOL_PAUSE


def test_evaluate_resumes_after_extreme_vol_pause_expires():
    ctx = make_ctx(extreme_vol_until_ms=NOW - 1)
    decision = evaluate(ctx, CFG)
    assert decision.blocked_reason is None
    assert len(decision.intents) == 1


def test_evaluate_first_tick_only_records_price():
    decision = evaluate(make_ctx(last_tick_price=0.0), CFG)
    assert decision.state_patch.last_tick_price == pytest.approx(100.0)
    assert decision.intents == ()
    assert decision.diagnostics["reason"] == ReasonCode.FIRST_TICK


def test_evaluate_no_grids_returns_noop():
    decision = evaluate(make_ctx(layers=()), CFG)
    assert decision.diagnostics["reason"] == ReasonCode.NO_GRIDS
    assert decision.state_patch.last_tick_price is None


def test_evaluate_blocked_by_daily_loss_limit():
    assert evaluate(make_ctx(daily_loss_limit_hit=True), CFG).blocked_reason == ReasonCode.BLOCKED_DAILY_LOSS_LIMIT


def test_evaluate_blocked_by_stale_market_data():
    assert evaluate(make_ctx(market_data_stale=True), CFG).blocked_reason == ReasonCode.BLOCKED_STALE_MARKET_DATA


def test_evaluate_pending_limit_derived_from_layer_count():
    layers = (
        make_layer(index=0),
        make_layer(index=1, price=99.0),
        make_layer(index=2, price=98.0),
    )
    decision = evaluate(make_ctx(layers=layers, pending_count=1), CFG)
    assert decision.blocked_reason == ReasonCode.BLOCKED_PENDING_LIMIT
    assert decision.diagnostics["max_pending"] == 1


def test_evaluate_emits_single_buy_intent_with_patch():
    decision = evaluate(make_ctx(), CFG)
    assert decision.blocked_reason is None
    assert len(decision.intents) == 1
    intent = decision.intents[0]
    assert intent.side == "buy"
    assert intent.grid_index == 0
    assert intent.quality == pytest.approx(0.90)
    assert decision.state_patch.mark_filled_pending == (0,)
    assert decision.state_patch.mark_pending == ((0, NOW),)
    assert decision.state_patch.last_tick_price == pytest.approx(100.0)


def test_evaluate_long_only_blocks_sell_layers():
    ctx = make_ctx(
        tick=TickSnapshot(price=101.0, bid=100.9, ask=101.1, bid_volume=10.0, ask_volume=10.0, volume=100.0),
        last_tick_price=99.0,
        layers=(make_layer(side="sell", price=100.0),),
        long_only=True,
    )
    decision = evaluate(ctx, CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.LONG_ONLY_SELL_BLOCKED


def test_evaluate_emits_at_most_one_intent_per_tick():
    layers = (
        make_layer(index=0, price=100.0),
        make_layer(index=1, price=99.5),
    )
    decision = evaluate(make_ctx(layers=layers), CFG)
    assert len(decision.intents) == 1
    assert decision.intents[0].grid_index == 0


def test_evaluate_skips_filled_layer():
    decision = evaluate(make_ctx(layers=(make_layer(filled="pending"),)), CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.LAYER_FILLED


def test_evaluate_skips_layer_in_rollback_cooldown():
    decision = evaluate(make_ctx(layers=(make_layer(cooldown_until_ms=NOW + 1),)), CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.LAYER_ROLLBACK_COOLDOWN


def test_evaluate_resets_retry_after_one_hour():
    layer = make_layer(retry_count=6, retry_first_ms=NOW - CFG.retry_reset_ms - 1)
    decision = evaluate(make_ctx(layers=(layer,)), CFG)
    assert len(decision.intents) == 1
    assert decision.state_patch.reset_retry == (0,)


def test_evaluate_blocks_layer_at_max_retries():
    layer = make_layer(retry_count=6, retry_first_ms=NOW - 1000)
    decision = evaluate(make_ctx(layers=(layer,)), CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.LAYER_MAX_RETRIES


def test_evaluate_rejects_when_quality_below_threshold():
    quality = make_quality(
        vol_24h=10.0,
        spread_pct=0.01,
        market_state_known=False,
    )
    # 默认 buy 触发（last 101 > grid 100 >= price 100）+ 统一趋势逆势 -0.10
    # 质量分 = 0.05 + 0.25 + 0.02 + 0.08 + 0.00 - 0.10 = 0.30 < 0.35
    ctx = make_ctx(
        quality=quality,
        unified_trend=UnifiedTrendDetail(direction=-1.0, adx_strength=1.0),
    )
    decision = evaluate(ctx, CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.QUALITY_BELOW_THRESHOLD


def test_evaluate_rejects_on_side_circuit_breaker():
    ctx = make_ctx(side_circuit_broken=(True, False))
    decision = evaluate(ctx, CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.SIDE_CIRCUIT_BROKEN


def test_evaluate_validation_failure_requests_rebuild():
    ctx = make_ctx(
        tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05,
                          bid_volume=10.0, ask_volume=10.0, volume=100.0),
        last_tick_price=130.0,
        atr_1h=0.5,
        layers=(make_layer(price=111.0),),
    )
    decision = evaluate(ctx, CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.GRID_PRICE_EXTREME_DEVIATION
    assert decision.state_patch.rebuild_suggested is True


def test_evaluate_records_not_triggered_layers():
    decision = evaluate(make_ctx(last_tick_price=99.0), CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.LAYER_NOT_TRIGGERED


def test_evaluate_is_deterministic():
    ctx = make_ctx()
    first = evaluate(ctx, CFG)
    second = evaluate(ctx, CFG)
    assert first == second


def test_evaluate_tolerates_nan_inputs():
    ctx = make_ctx(
        tick=TickSnapshot(price=float("nan"), bid=float("nan"), ask=float("nan"),
                          bid_volume=float("inf"), ask_volume=-1.0,
                          volume=float("nan")),
        quality=make_quality(recent_trade_volumes=(float("nan"),) * 5,
                             vol_24h=float("inf"), spread_pct=float("inf")),
    )
    decision = evaluate(ctx, CFG)
    assert isinstance(decision.intents, tuple)
    assert isinstance(decision.rejections, tuple)


# ─────────────────────────── 执行侧纯计算门禁（M3 上移） ───────────────────────────
def test_spacing_gate_accepts_spacing_above_fee_multiple():
    ctx = make_ctx(actual_grid_spacing=0.005)
    result = validate_spacing(ctx, CFG)
    assert result.is_valid is True
    assert result.reason_code == ReasonCode.SPACING_OK
    assert result.detail["min_profitable_spacing"] == pytest.approx(0.004)


def test_spacing_gate_rejects_tight_spacing():
    ctx = make_ctx(actual_grid_spacing=0.003)
    result = validate_spacing(ctx, CFG)
    assert result.is_valid is False
    assert result.reason_code == ReasonCode.GRID_SPACING_TOO_TIGHT


def test_spacing_gate_rejects_unknown_spacing():
    ctx = make_ctx(actual_grid_spacing=0.0)
    assert validate_spacing(ctx, CFG).reason_code == ReasonCode.GRID_SPACING_TOO_TIGHT


def test_spacing_gate_uses_configured_fee():
    ctx = make_ctx(actual_grid_spacing=0.001)
    cfg = GridDecisionConfig(taker_fee_rate=0.0001, spacing_fee_multiple=8.0)
    assert validate_spacing(ctx, cfg).is_valid is True


def test_order_price_gate_accepts_small_deviation():
    ctx = make_ctx(tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05))
    result = validate_order_price(ctx, 105.0, CFG)
    assert result.is_valid is True
    assert result.reason_code == ReasonCode.ORDER_PRICE_VALID


def test_order_price_gate_rejects_deviation_over_ten_percent():
    ctx = make_ctx(tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05))
    result = validate_order_price(ctx, 111.0, CFG)
    assert result.is_valid is False
    assert result.reason_code == ReasonCode.ORDER_PRICE_DEVIATION
    assert result.detail["distance"] == pytest.approx(0.11)


def test_order_price_gate_skips_when_price_missing():
    ctx = make_ctx(tick=TickSnapshot(price=0.0, bid=0.0, ask=0.0))
    result = validate_order_price(ctx, 100.0, CFG)
    assert result.is_valid is True
    assert result.detail["skipped"] == "invalid_price"


def test_evaluate_blocks_when_spacing_too_tight():
    decision = evaluate(make_ctx(actual_grid_spacing=0.002), CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.GRID_SPACING_TOO_TIGHT


def test_evaluate_blocks_order_price_deviation_and_requests_rebuild():
    ctx = make_ctx(
        tick=TickSnapshot(price=100.0, bid=99.95, ask=100.05,
                          bid_volume=10.0, ask_volume=10.0, volume=100.0),
        last_tick_price=130.0,
        atr_1h=5.0,                      # 放宽 ATR 距离校验，隔离出 P28 门禁
        layers=(make_layer(price=111.0),),
    )
    decision = evaluate(ctx, CFG)
    assert decision.intents == ()
    assert decision.rejections[0].reason_code == ReasonCode.ORDER_PRICE_DEVIATION
    assert decision.state_patch.rebuild_suggested is True


def test_evaluate_intent_carries_execution_gate_codes():
    decision = evaluate(make_ctx(), CFG)
    assert decision.intents[0].reason_codes[:4] == (
        ReasonCode.OPEN_INTENT,
        ReasonCode.GRID_PRICE_VALID,
        ReasonCode.SPACING_OK,
        ReasonCode.ORDER_PRICE_VALID,
    )


# ─────────────────────────── 纯函数约束 ───────────────────────────
FORBIDDEN_MODULES = (
    "loguru",
    "okx_client",
    "redis_cache",
    "core",
    "risk",
    "execution",
    "services",
    "asyncio",
    "time",
    "datetime",
)
FORBIDDEN_ATTRS = {"now", "utcnow", "time", "monotonic", "sleep", "wait_for"}


@pytest.mark.parametrize(
    "module_path",
    [
        Path("strategies/grid_strategy/decision_types.py"),
        Path("strategies/grid_strategy/decision_core.py"),
    ],
)
def test_decision_modules_are_pure(module_path):
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(FORBIDDEN_MODULES), f"禁止 import {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith(FORBIDDEN_MODULES), f"禁止 from {module} import"
        elif isinstance(node, ast.Await):
            pytest.fail("决策核不允许出现 await")
        elif isinstance(node, ast.Attribute):
            assert node.attr not in FORBIDDEN_ATTRS, f"禁止读取时间/异步接口 self.{node.attr}"
        elif isinstance(node, ast.Name):
            # decision_types 中 dataclass 的 property 允许使用 self；
            # decision_core 中的函数必须是模块级纯函数，禁止 self。
            if module_path.name == "decision_core.py":
                assert node.id != "self", "决策核不允许出现 self"
