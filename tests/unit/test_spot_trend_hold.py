"""趋势判断 → 现货持久持仓：模式机、spot_grid 接线与止损不可抑制性。

覆盖：
- SpotTrendHoldPolicy：升档确认、迟滞带维持、降档即时、数据陈旧中性放行、持久化往返
- TrendHoldThresholds 配置校验（阈值非单调 → 回退默认）
- SpotGridStrategy._trend_hold_decision 的三个出口（无引擎/正常/异常）
- _check_position_pnl：PERSISTENT 压制 take_profit，但 stop_loss 一定照发
- _trigger_grid_order：BLOCKED 拦买单、PERSISTENT 只落袋底仓之外的部分
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.spot_trend_hold import (
    HoldMode,
    SpotTrendHoldPolicy,
    TrendHoldThresholds,
    classify_score,
    compute_trend_score,
    neutral_decision,
)
from strategies.spot_grid_strategy import SpotGridStrategy

SYMBOL = "ETH-USDT"


def _trend(direction: float, strength: float, adx: float = 30.0) -> dict:
    return {"direction": direction, "adx_strength": strength, "adx": adx}


# ── 纯判定：得分与分类 ────────────────────────────────────────────

def test_trend_score_multiplies_direction_by_adx_strength():
    assert compute_trend_score(_trend(0.8, 0.5)) == pytest.approx(0.4)
    assert compute_trend_score(_trend(-0.8, 0.5)) == pytest.approx(-0.4)
    # ADX 强度为零（震荡）→ 方向读数不构成趋势
    assert compute_trend_score(_trend(1.0, 0.0)) == 0.0
    assert compute_trend_score(None) is None
    assert compute_trend_score({"direction": 0.5}) is None
    assert compute_trend_score({"direction": "x", "adx_strength": 0.5}) is None
    assert compute_trend_score({"direction": float("inf"), "adx_strength": 0.5}) is None


def test_classify_score_boundaries():
    th = TrendHoldThresholds()
    assert classify_score(compute_trend_score(_trend(0.9, th.enter_score / 0.9)), th) is HoldMode.PERSISTENT
    assert classify_score(th.block_score - 0.01, th) is HoldMode.BLOCKED
    assert classify_score(th.reduce_score - 0.01, th) is HoldMode.REDUCE
    assert classify_score(0.0, th) is HoldMode.HARVEST
    assert classify_score(None, th) is HoldMode.HARVEST


def test_thresholds_from_config_falls_back_when_not_monotonic():
    bad = TrendHoldThresholds.from_config({"enter_score": -1.0, "exit_score": 2.0})
    assert (bad.enter_score, bad.exit_score, bad.core_ratio) == (0.25, 0.10, 0.5)
    tuned = TrendHoldThresholds.from_config({"enter_score": 0.5, "exit_score": 0.2,
                                            "reduce_score": -0.05, "block_score": -0.4,
                                            "core_ratio": 3.0, "confirm_cycles": 4})
    assert tuned.enter_score == 0.5 and tuned.confirm_cycles == 4
    assert tuned.core_ratio == 1.0          # 越界钳制而非静默放大底仓
    assert TrendHoldThresholds.from_config(None).enter_score == 0.25


# ── 模式机：升档确认 / 迟滞 / 即时降档 ─────────────────────────────

def test_persistent_hold_requires_consecutive_confirmation():
    policy = SpotTrendHoldPolicy()
    strong = _trend(0.9, 0.8)
    first = policy.decide(SYMBOL, strong, {"data_stale": False})
    assert (first.mode, first.allow_take_profit) == (HoldMode.HARVEST, True)
    second = policy.decide(SYMBOL, strong, {"data_stale": False})
    assert second.mode is HoldMode.PERSISTENT
    assert second.allow_take_profit is False
    assert second.allow_new_entry is True
    assert second.core_ratio == pytest.approx(0.5)
    assert second.sellable_ratio == pytest.approx(0.5)


def test_hysteresis_band_keeps_holding_and_exit_score_starts_release():
    policy = SpotTrendHoldPolicy()
    for _ in range(2):
        policy.decide(SYMBOL, _trend(0.9, 0.8), {"data_stale": False})
    # 迟滞带内（exit_score 0.10 ≤ score < enter 0.25）维持守仓，不因阈值抖动翻转
    held = policy.decide(SYMBOL, _trend(0.5, 0.35), {"data_stale": False})
    assert held.mode is HoldMode.PERSISTENT
    # 跌破 exit_score 后仍要 confirm_cycles 轮确认才释放底仓
    weakening = policy.decide(SYMBOL, _trend(0.5, 0.15), {"data_stale": False})
    assert weakening.mode is HoldMode.PERSISTENT
    released = policy.decide(SYMBOL, _trend(0.5, 0.15), {"data_stale": False})
    assert released.mode is HoldMode.HARVEST
    assert released.allow_take_profit is True


@pytest.mark.parametrize("target_trend", [_trend(-0.9, 0.8), _trend(-0.6, 0.4)])
def test_adverse_trend_downgrades_immediately(target_trend):
    policy = SpotTrendHoldPolicy()
    for _ in range(2):
        policy.decide(SYMBOL, _trend(0.9, 0.8), {"data_stale": False})
    decision = policy.decide(SYMBOL, target_trend, {"data_stale": False})
    assert decision.mode in (HoldMode.BLOCKED, HoldMode.REDUCE)
    assert decision.allow_take_profit is True          # 趋势走坏必须能立刻落袋
    assert decision.core_ratio == 0.0
    if decision.mode is HoldMode.BLOCKED:
        assert decision.allow_new_entry is False


def test_stale_or_missing_data_is_neutral_and_does_not_mutate_mode():
    policy = SpotTrendHoldPolicy()
    for _ in range(2):
        policy.decide(SYMBOL, _trend(0.9, 0.8), {"data_stale": False})
    assert policy.mode_of(SYMBOL) is HoldMode.PERSISTENT
    stale = policy.decide(SYMBOL, _trend(0.9, 0.8), {"data_stale": True})
    assert (stale.mode, stale.stale, stale.reason) == (HoldMode.HARVEST, True, "data_stale")
    assert stale.allow_take_profit is True and stale.allow_new_entry is True
    assert policy.mode_of(SYMBOL) is HoldMode.PERSISTENT   # 陈旧轮次不改动已确认模式
    missing = policy.decide(SYMBOL, None, {"data_stale": False})
    assert missing.stale is True and missing.reason == "trend_unavailable"


def test_disabled_policy_always_harvests():
    policy = SpotTrendHoldPolicy(enabled=False)
    decision = policy.decide(SYMBOL, _trend(0.9, 0.9), {"data_stale": False})
    assert decision.mode is HoldMode.HARVEST and decision.reason == "disabled"


def test_policy_state_roundtrip():
    policy = SpotTrendHoldPolicy()
    for _ in range(2):
        policy.decide(SYMBOL, _trend(0.9, 0.8), {"data_stale": False})
    policy.decide("BTC-USDT", _trend(-0.9, 0.8), {"data_stale": False})
    state = policy.collect_state()
    assert state["modes"][SYMBOL] == "persistent_hold"
    assert state["modes"]["BTC-USDT"] == "blocked"

    restored = SpotTrendHoldPolicy()
    restored.restore_state(state)
    assert restored.mode_of(SYMBOL) is HoldMode.PERSISTENT
    assert restored.mode_of("BTC-USDT") is HoldMode.BLOCKED
    restored.restore_state(None)                       # 不炸
    restored.restore_state({"modes": {"X": "nonsense"}})
    assert restored.mode_of("X") is HoldMode.HARVEST   # 非法值丢弃


def test_neutral_decision_grants_full_permissions():
    decision = neutral_decision("whatever")
    assert decision.mode is HoldMode.HARVEST
    assert decision.allow_take_profit and decision.allow_new_entry
    assert decision.core_ratio == 0.0 and decision.stale is False


# ── spot_grid 接线 ───────────────────────────────────────────────

def _make_strategy(trend_detail=None, regime=None, core_ratio=0.5):
    s = object.__new__(SpotGridStrategy)
    s.config = {"strategies": {"spot_grid": {}},
                "trading": {"total_capital": 1000, "trading_capital_ratio": 0.8,
                            "spot_grid_allocation": 0.2, "taker_fee_rate": 0.0005},
                "currencies": {"tier1_symbols": ["ETH"], "tier2_symbols": [], "tier3_symbols": [],
                               "tier1_settings": {"position_limit": 0.3}}}
    s.okx_client = MagicMock()
    s.okx_client.get_instrument_info_async = AsyncMock(return_value={"lotSz": "0.001"})
    s.okx_client.get_ticker_async = AsyncMock(return_value={"last": 100.0})
    s._last_log_time = {}
    s._log_throttle_interval = 60
    s._signal_callback = None
    s._active_positions = {}
    s._take_profit_pct = 0.015
    s._stop_loss_pct = 0.08
    s._atr_cache_dict = {}
    s._adaptive_controller = None
    s._last_adjust_time = {}
    s._grids = {}
    s._grid_performance = {}
    s._entry_price_cache = {}
    s._reconciled_symbols = set()
    s._capital_cache_value = 1000.0
    s._capital_cache_ts = 1e18        # 永不过期：绕开 get_account_info 的真实权益查询
    s._capital_cache_ttl = 1e18
    s._trend_hold_policy = SpotTrendHoldPolicy(
        thresholds=TrendHoldThresholds(core_ratio=core_ratio))
    engine = MagicMock()
    engine.get_symbol_trend_detail = MagicMock(return_value=trend_detail)
    engine.get_symbol_regime = MagicMock(return_value=regime if regime is not None else {"data_stale": False})
    s._regime_engine = engine
    s._get_current_holdings = AsyncMock(return_value=10.0)
    return s


def test_regime_engine_injection_and_decision_paths():
    s = _make_strategy()
    s.set_regime_engine(None)
    assert s._trend_hold_decision(SYMBOL).reason == "no_regime_engine"
    assert s._trend_hold_decision(SYMBOL).allow_take_profit is True

    s.set_regime_engine(_make_strategy(trend_detail=_trend(0.9, 0.8))._regime_engine)
    assert s._trend_hold_decision(SYMBOL).mode is HoldMode.HARVEST          # 首轮只计票
    decision = s._trend_hold_decision(SYMBOL)                               # 次轮确认升档
    assert decision.mode is HoldMode.PERSISTENT
    assert decision.allow_take_profit is False
    assert decision.evidence["adx"] == 30.0

    # 明细缺失（引擎还没算过该币种）→ 中性放行，绝不因缺数据锁仓
    s.set_regime_engine(MagicMock(get_symbol_trend_detail=MagicMock(return_value=None),
                                  get_symbol_regime=MagicMock(return_value={"data_stale": False})))
    assert s._trend_hold_decision(SYMBOL).reason == "trend_unavailable"

    broken = MagicMock()
    broken.get_symbol_trend_detail = MagicMock(side_effect=RuntimeError("engine down"))
    s.set_regime_engine(broken)
    assert s._trend_hold_decision(SYMBOL).reason == "decision_error"


@pytest.mark.asyncio
async def test_persistent_mode_suppresses_take_profit_but_never_stop_loss():
    s = _make_strategy()
    s._close_position = AsyncMock()
    s._trend_hold_decision = MagicMock(return_value=_persist_decision())

    # 盈利超过 TP：PERSISTENT 下不落整仓
    s._active_positions[SYMBOL] = {"avg_price": 100.0, "quantity": 10.0, "start_time": None}
    s.okx_client.get_ticker_async = AsyncMock(return_value={"last": 105.0})
    await s._check_position_pnl(SYMBOL)
    s._close_position.assert_not_called()

    # 同一模式下的亏损：止损必须照常执行
    s._active_positions[SYMBOL] = {"avg_price": 100.0, "quantity": 10.0, "start_time": None}
    s.okx_client.get_ticker_async = AsyncMock(return_value={"last": 90.0})
    await s._check_position_pnl(SYMBOL)
    s._close_position.assert_awaited_once()
    assert s._close_position.await_args.args[3] == "stop_loss"


@pytest.mark.asyncio
async def test_harvest_mode_still_takes_profit():
    s = _make_strategy()
    s._close_position = AsyncMock()
    s._active_positions[SYMBOL] = {"avg_price": 100.0, "quantity": 10.0, "start_time": None}
    s.okx_client.get_ticker_async = AsyncMock(return_value={"last": 105.0})
    await s._check_position_pnl(SYMBOL)         # 无引擎注入 → 中性放行
    s._close_position.assert_awaited_once_with(SYMBOL, 105.0, 10.0, "take_profit")


def _persist_decision():
    policy = SpotTrendHoldPolicy()
    for _ in range(2):
        decision = policy.decide(SYMBOL, _trend(0.9, 0.8), {"data_stale": False})
    assert decision.mode is HoldMode.PERSISTENT
    return decision


@pytest.mark.asyncio
async def test_grid_sell_harvests_only_above_the_core_floor():
    s = _make_strategy()
    s._trend_hold_decision = MagicMock(return_value=_persist_decision())
    signals = []

    async def _cb(signal):
        signals.append(signal)

    s._signal_callback = _cb
    # base_position/price = 160/10 = 16 份，超过底仓之外可落袋的 10*0.5 = 5 份
    await s._trigger_grid_order(SYMBOL, "sell", 10.0, 1)
    sells = [sig for sig in signals if sig.direction == "sell"]
    assert [sig.quantity for sig in sells] == [pytest.approx(5.0)]


@pytest.mark.asyncio
async def test_grid_sell_is_unchanged_in_harvest_mode():
    s = _make_strategy()
    s._get_current_holdings = AsyncMock(return_value=40.0)
    signals = []

    async def _cb(signal):
        signals.append(signal)

    s._signal_callback = _cb
    await s._trigger_grid_order(SYMBOL, "sell", 10.0, 1)
    sells = [sig for sig in signals if sig.direction == "sell"]
    assert [sig.quantity for sig in sells] == [pytest.approx(16.0)]


@pytest.mark.asyncio
async def test_blocked_mode_refuses_new_grid_buys():
    s = _make_strategy()
    policy = SpotTrendHoldPolicy()
    policy.decide(SYMBOL, _trend(-0.9, 0.8), {"data_stale": False})
    assert policy.mode_of(SYMBOL) is HoldMode.BLOCKED
    s._trend_hold_decision = MagicMock(return_value=policy.decide(SYMBOL, _trend(-0.9, 0.8), {"data_stale": False}))
    signals = []

    async def _cb(signal):
        signals.append(signal)

    s._signal_callback = _cb
    await s._trigger_grid_order(SYMBOL, "buy", 10.0, 1)
    assert signals == []
    s.okx_client.get_ticker_async.assert_not_called()   # 拦在资金/敞口计算之前


@pytest.mark.asyncio
async def test_trend_hold_modes_survive_state_roundtrip():
    s = _make_strategy(trend_detail=_trend(0.9, 0.8))
    for _ in range(2):
        s._trend_hold_decision(SYMBOL)
    assert s._trend_hold_policy.mode_of(SYMBOL) is HoldMode.PERSISTENT

    state = s.collect_persistent_state()
    assert state["trend_hold"]["modes"][SYMBOL] == "persistent_hold"

    fresh = _make_strategy()
    fresh.restore_persistent_state(state)
    assert fresh._trend_hold_policy.mode_of(SYMBOL) is HoldMode.PERSISTENT


# ── 动态底仓比例（默认关闭，开启后按趋势强度加码）─────────────────

def _persistent(policy: SpotTrendHoldPolicy, direction: float, strength: float = 1.0):
    """升档要连续 confirm_cycles 轮确认，测试里直接跑到确认完成再取判定。"""
    decision = None
    for _ in range(max(2, policy.thresholds.confirm_cycles)):
        decision = policy.decide(SYMBOL, _trend(direction, strength), {"data_stale": False})
    return decision


def test_dynamic_core_ratio_off_keeps_flat_floor():
    """默认口径不变：开关合上时守仓就是配置里的固定底仓，不受趋势强弱影响。"""
    policy = SpotTrendHoldPolicy(TrendHoldThresholds())
    decision = _persistent(policy, 1.0, 1.0)
    assert decision.mode is HoldMode.PERSISTENT
    assert decision.core_ratio == pytest.approx(TrendHoldThresholds().core_ratio)
    assert decision.sellable_ratio == pytest.approx(0.5)


def test_dynamic_core_ratio_scales_with_trend_strength():
    """加码方向是渐进的：刚达标只守基础底仓，score→1 才守满（开关打开不等于立刻冻结落袋）。"""
    policy = SpotTrendHoldPolicy(TrendHoldThresholds(dynamic_core_ratio=True))
    first = policy.decide(SYMBOL, _trend(1.0, 0.25), {"data_stale": False})
    assert first.mode is HoldMode.HARVEST          # 升档要连续确认，第一轮不许提前守仓
    just_entered = policy.decide(SYMBOL, _trend(1.0, 0.25), {"data_stale": False})
    assert just_entered.mode is HoldMode.PERSISTENT
    assert just_entered.core_ratio == pytest.approx(0.5)   # score == enter_score → 基础底仓
    peak = _persistent(policy, 1.0, 1.0)
    assert peak.core_ratio == pytest.approx(1.0)
    assert peak.sellable_ratio == pytest.approx(0.0)


def test_dynamic_core_ratio_in_hysteresis_band_keeps_base_floor():
    """迟滞带里资格还在、加码没有：钳回基础底仓，不因「刚掉下来」反而多守。"""
    thresholds = TrendHoldThresholds(enter_score=0.25, exit_score=0.10, dynamic_core_ratio=True)
    policy = SpotTrendHoldPolicy(thresholds)
    assert _persistent(policy, 1.0, 1.0).core_ratio == pytest.approx(1.0)
    mid = policy.decide(SYMBOL, _trend(1.0, 0.625), {"data_stale": False})
    assert mid.core_ratio == pytest.approx(0.75)   # (0.625-0.25)/0.75 → 半程加码
    weak = policy.decide(SYMBOL, _trend(1.0, 0.175), {"data_stale": False})
    assert weak.mode is HoldMode.PERSISTENT        # score ≥ exit_score → 仍守仓
    assert weak.core_ratio == pytest.approx(0.5)


def test_dynamic_core_ratio_never_suppresses_take_profit_outside_persistent():
    """非 PERSISTENT 一定守 0 底仓：动态比例只在强趋势里加码，不扩大压制止盈的范围。"""
    policy = SpotTrendHoldPolicy(TrendHoldThresholds(dynamic_core_ratio=True))
    harvest = policy.decide(SYMBOL, _trend(0.1, 0.5), {"data_stale": False})
    assert harvest.mode is HoldMode.HARVEST and harvest.core_ratio == 0.0
    assert harvest.allow_take_profit is True
    stale = policy.decide(SYMBOL, _trend(1.0, 1.0), {"data_stale": True})
    assert stale.core_ratio == 0.0 and stale.allow_take_profit is True
