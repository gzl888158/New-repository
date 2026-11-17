"""趋势判断 → 现货持久持仓：模式机、spot_grid 接线与止损不可抑制性。

覆盖：
- SpotTrendHoldPolicy：升档确认、迟滞带维持、降档即时、数据陈旧中性放行、持久化往返
- TrendHoldThresholds 配置校验（阈值非单调 → 回退默认）
- SpotGridStrategy._trend_hold_decision 的三个出口（无引擎/正常/异常）
- _check_position_pnl：PERSISTENT 压制 take_profit，但 stop_loss 一定照发
- _trigger_grid_order：BLOCKED 拦买单、PERSISTENT 只落袋底仓之外的部分
- 资金费率加码（carry credit）：只加码不减码、非 PERSISTENT 不解锁守仓、
  SpotCarryCache 默认零取数 / 经济闸不过退 0 / 成本读库不在事件循环上
"""
import inspect
import re
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.spot_carry_cache as carry_module
from services.spot_carry_cache import SpotCarryCache
from services.spot_trend_hold import (
    HoldMode,
    SpotTrendHoldPolicy,
    TrendHoldThresholds,
    carry_uplift,
    classify_score,
    compute_dynamic_core_ratio,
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

def _make_strategy(trend_detail=None, regime=None, core_ratio=0.5,
                   thresholds=None, carry=None):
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
        thresholds=thresholds or TrendHoldThresholds(core_ratio=core_ratio))
    # carry 取数层：默认用真实类并把开关关死（与生产接线同构：成本模型照样注入，靠 enabled 拦住取数）；
    # 传数值时换成桩，测试里不触网也能把「资金费率加码」这条口径钉死。
    if carry is None:
        s._spot_carry = SpotCarryCache(s.config, s.okx_client, enabled=False,
                                       cost_model=_cost_model(0.0014))
    else:
        s._spot_carry = MagicMock()
        s._spot_carry.carry_annualized = AsyncMock(return_value=carry)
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


# ── 资金费率加码（carry credit）：只多守仓、绝不少守 ────────────────

SWAP = "ETH-USDT-SWAP"
_CARRY_TH = dict(dynamic_core_ratio=True, carry_uplift_max=0.2, carry_ref_annualized=0.11)


def test_carry_uplift_needs_both_the_switch_and_positive_carry():
    """默认 carry_uplift_max=0：资金费率不参与底仓决策；负/非有限读数一律不加码。"""
    assert carry_uplift(0.9, TrendHoldThresholds()) == 0.0
    th = TrendHoldThresholds(carry_uplift_max=0.2)
    assert carry_uplift(0.0, th) == 0.0
    assert carry_uplift(-0.4, th) == 0.0      # 空头付费的市场：绝不因此少守
    assert carry_uplift(None, th) == 0.0
    assert carry_uplift(float("nan"), th) == 0.0


def test_carry_uplift_scales_linearly_and_caps_at_max():
    th = TrendHoldThresholds(**_CARRY_TH)
    assert carry_uplift(0.11, th) == pytest.approx(0.2)
    assert carry_uplift(0.055, th) == pytest.approx(0.1)
    assert carry_uplift(0.90, th) == pytest.approx(0.2)   # 越过参考年化只封顶


def test_carry_adds_on_top_of_trend_and_never_subtracts():
    th = TrendHoldThresholds(**_CARRY_TH)
    just_entered = 0.25                       # score == enter_score → 只有基础底仓
    assert compute_dynamic_core_ratio(just_entered, HoldMode.PERSISTENT, th) == pytest.approx(0.5)
    assert compute_dynamic_core_ratio(
        just_entered, HoldMode.PERSISTENT, th, 0.11) == pytest.approx(0.7)
    assert compute_dynamic_core_ratio(
        just_entered, HoldMode.PERSISTENT, th, -0.3) == pytest.approx(0.5)
    # 满趋势再叠 carry 也只能守满，不产生 >1 的非法比例
    assert compute_dynamic_core_ratio(1.0, HoldMode.PERSISTENT, th, 0.11) == 1.0


def test_carry_cannot_unlock_holding_outside_persistent():
    """资金费率不得单独解锁守仓：下跌/震荡里 carry 再好看也按原逻辑落袋。"""
    th = TrendHoldThresholds(dynamic_core_ratio=True, carry_uplift_max=0.5)
    for mode in (HoldMode.HARVEST, HoldMode.REDUCE, HoldMode.BLOCKED):
        assert compute_dynamic_core_ratio(0.9, mode, th, 0.9) == 0.0
    policy = SpotTrendHoldPolicy(th)
    harvest = policy.decide(SYMBOL, _trend(0.1, 0.5), {"data_stale": False}, carry_annualized=0.9)
    assert harvest.mode is HoldMode.HARVEST and harvest.core_ratio == 0.0
    assert harvest.allow_take_profit is True


def test_persistent_decision_reports_the_carry_credit_it_applied():
    th = TrendHoldThresholds(**_CARRY_TH)
    policy = SpotTrendHoldPolicy(th)
    decision = None
    for _ in range(2):
        decision = policy.decide(SYMBOL, _trend(1.0, 0.25), {"data_stale": False},
                                 carry_annualized=0.055)
    assert decision.mode is HoldMode.PERSISTENT
    assert decision.core_ratio == pytest.approx(0.6)
    assert decision.sellable_ratio == pytest.approx(0.4)
    assert decision.evidence["carry_annualized"] == pytest.approx(0.055)
    assert decision.evidence["carry_uplift"] == pytest.approx(0.1)


def test_carry_is_inert_when_the_switch_is_closed():
    """开关合上时传 carry 也必须一个数都不变（与加码上线前的口径逐值相等）。"""
    policy = SpotTrendHoldPolicy(TrendHoldThresholds())
    plain = _persistent(policy, 1.0, 1.0)
    with_carry = policy.decide(SYMBOL, _trend(1.0, 1.0), {"data_stale": False},
                               carry_annualized=0.9)
    assert with_carry.core_ratio == plain.core_ratio == pytest.approx(0.5)
    assert with_carry.evidence.get("carry_uplift", 0.0) == 0.0


def test_carry_threshold_config_clamps_out_of_range_values():
    th = TrendHoldThresholds.from_config({"carry_uplift_max": 5.0, "carry_ref_annualized": 0.0})
    assert th.carry_uplift_max == 1.0
    assert th.carry_ref_annualized == pytest.approx(1e-6)   # 0 会除零/无穷加码
    assert TrendHoldThresholds.from_config({"carry_uplift_max": -1}).carry_uplift_max == 0.0
    assert TrendHoldThresholds.from_config({"carry_uplift_max": "x"}).carry_uplift_max == 0.0
    assert TrendHoldThresholds.from_config({}).carry_uplift_max == 0.0


def test_carry_credit_needs_both_switches_before_any_fetch():
    """取数资格只有一个口径：动态比例 + 加码上限同时开，缺一就不该为 carry 发请求。"""
    assert TrendHoldThresholds().carry_credit_enabled is False
    assert TrendHoldThresholds(dynamic_core_ratio=True).carry_credit_enabled is False
    assert TrendHoldThresholds(carry_uplift_max=0.2).carry_credit_enabled is False
    assert TrendHoldThresholds(dynamic_core_ratio=True,
                               carry_uplift_max=0.2).carry_credit_enabled is True
    # 配置写坏（阈值非单调）回退默认值时，取数资格也跟着关掉
    assert TrendHoldThresholds.from_config(
        {"enter_score": 0.1, "exit_score": 0.5, "dynamic_core_ratio": True,
         "carry_uplift_max": 0.2}).carry_credit_enabled is False


# ── SpotCarryCache：底仓能消费的只有一个数，取不到就是 0 ────────────

def _arb_config(enabled=True, **overrides):
    block = {"enabled": enabled}
    block.update(overrides)
    return {"strategies": {"spot_grid": {"funding_arb": block}},
            "sqlite": {"db_path": "data/trading.db"},
            "trading": {"taker_fee_rate": 0.0005}}


def _rate_client(current="0.0002", history=("0.0002", "0.0002", "0.0002"),
                 current_error=None, history_error=None):
    client = MagicMock()
    if current_error is not None:
        client.get_funding_rate_async = AsyncMock(side_effect=current_error)
    else:
        client.get_funding_rate_async = AsyncMock(return_value={"fundingRate": current})
    if history_error is not None:
        client.get_funding_rate_history_async = AsyncMock(side_effect=history_error)
    else:
        client.get_funding_rate_history_async = AsyncMock(
            return_value=[{"fundingRate": rate} for rate in history])
    return client


def _cost_model(value, thread_sink=None):
    """注入式短腿往返成本模型：本层不 import core，成本口径由调用方给。"""

    class _Model:
        def cost_rate(self, symbol):
            if thread_sink is not None:
                thread_sink.append(threading.current_thread().ident)
            return value

    return _Model()


@pytest.mark.asyncio
async def test_inactive_carry_cache_touches_no_data_source():
    """两层开关任一层关着 → 一次费率 REST、一次成本读库都不发生（默认实盘口径）。"""
    client = _rate_client()
    cost = MagicMock()
    cost.cost_rate = MagicMock(side_effect=AssertionError("取数层关着就不该读往返成本模型"))
    for cfg, enabled in ((_arb_config(enabled=False), True), (_arb_config(), False)):
        cache = SpotCarryCache(cfg, client, enabled=enabled, cost_model=cost)
        assert cache.active is False
        assert await cache.carry_annualized(SWAP) == 0.0
    client.get_funding_rate_async.assert_not_called()
    client.get_funding_rate_history_async.assert_not_called()
    cost.cost_rate.assert_not_called()


@pytest.mark.asyncio
async def test_missing_cost_model_gives_no_credit():
    """没有成本模型就证明不了「扣完短腿还赚钱」，那连费率都不该问——宁可少守，不凭空多守。"""
    client = _rate_client()
    cache = SpotCarryCache(_arb_config(), client, enabled=True)
    assert cache.active is False
    assert await cache.carry_annualized(SWAP) == 0.0
    client.get_funding_rate_async.assert_not_called()
    client.get_funding_rate_history_async.assert_not_called()


@pytest.mark.asyncio
async def test_gate_passing_carry_is_reported_annualized():
    cache = SpotCarryCache(_arb_config(), _rate_client(), enabled=True,
                           cost_model=_cost_model(0.0014))
    assert cache.active is True
    # 0.0002/8h × 3 期 × 365 = 21.9% 年化，且六道经济闸全过
    assert await cache.carry_annualized(SWAP) == pytest.approx(0.219)


@pytest.mark.asyncio
async def test_negative_funding_gives_no_credit():
    client = _rate_client(current="-0.0005", history=("-0.0005",) * 3)
    cache = SpotCarryCache(_arb_config(), client, enabled=True, cost_model=_cost_model(0.0014))
    assert await cache.carry_annualized(SWAP) == 0.0


@pytest.mark.asyncio
async def test_positive_but_untradeable_carry_still_gives_no_credit():
    """闸门只认 `should_hedge`，不认「年化是正的」：正年化但过不了经济闸的读数一律 0。

    这三个形态的 `annualized_yield` 都是正的（0.055 / 0.256 / 0.131 年化），只看符号会把
    迟滞带、符号不稳、扣不动成本三种「不该动手」误加成守仓资格。
    """
    hysteresis = SpotCarryCache(_arb_config(),
                                _rate_client(current="0.00005", history=("0.00005",) * 3),
                                enabled=True, cost_model=_cost_model(0.0014))
    assert await hysteresis.carry_annualized(SWAP) == 0.0

    sign_unstable = SpotCarryCache(
        _arb_config(),
        _rate_client(current="0.0004", history=("0.0004", "0.0004", "-0.0001", "-0.0001", "-0.0001")),
        enabled=True, cost_model=_cost_model(0.0014))
    assert await sign_unstable.carry_annualized(SWAP) == 0.0

    below_cost = SpotCarryCache(_arb_config(), _rate_client(current="0.00012",
                                                            history=("0.00012",) * 3),
                                enabled=True, cost_model=_cost_model(0.01))   # 短腿成本吃掉 7 天 carry
    assert await below_cost.carry_annualized(SWAP) == 0.0


@pytest.mark.asyncio
async def test_unusable_cost_gives_no_credit():
    """成本读不到/为负就不许凭毛费率多守仓——与「无法证明赚钱即不做」同向。"""
    for bad in (float("nan"), -0.001):
        cache = SpotCarryCache(_arb_config(), _rate_client(), enabled=True,
                               cost_model=_cost_model(bad))
        assert await cache.carry_annualized(SWAP) == 0.0


@pytest.mark.asyncio
async def test_rate_outage_degrades_to_zero_without_raising():
    class _Boom:
        def cost_rate(self, symbol):
            raise AssertionError("费率全挂时不该继续读成本模型")

    client = _rate_client(current_error=RuntimeError("rest down"),
                          history_error=RuntimeError("rest down"))
    cache = SpotCarryCache(_arb_config(), client, enabled=True, cost_model=_Boom())
    assert await cache.carry_annualized(SWAP) == 0.0


@pytest.mark.asyncio
async def test_history_outage_falls_back_to_the_current_rate():
    client = _rate_client(current="0.0004", history_error=RuntimeError("history down"))
    cache = SpotCarryCache(_arb_config(), client, enabled=True, cost_model=_cost_model(0.0014))
    assert await cache.carry_annualized(SWAP) == pytest.approx(0.0004 * 3 * 365)


@pytest.mark.asyncio
async def test_cost_model_reads_run_off_the_event_loop():
    """成本模型要读 data/trading.db：在事件循环线程上读就是 #56/#64/#65 那类停摆。"""
    threads = []
    cache = SpotCarryCache(_arb_config(), _rate_client(), enabled=True,
                           cost_model=_cost_model(0.0014, thread_sink=threads))
    assert await cache.carry_annualized(SWAP) > 0.0
    assert threads and threads[0] != threading.current_thread().ident


@pytest.mark.asyncio
async def test_carry_is_cached_per_symbol_within_ttl():
    client = _rate_client()
    cache = SpotCarryCache(_arb_config(), client, enabled=True, cost_model=_cost_model(0.0014),
                           ttl_seconds=3600.0)
    for _ in range(3):
        assert await cache.carry_annualized(SWAP) == pytest.approx(0.219)
    client.get_funding_rate_history_async.assert_awaited_once()

    class _TwoSymbolClient:
        async def get_funding_rate_async(self, symbol):
            return {"fundingRate": "0.0002" if symbol.startswith("ETH") else "-0.0005"}

        async def get_funding_rate_history_async(self, symbol, limit=30):
            rate = "0.0002" if symbol.startswith("ETH") else "-0.0005"
            return [{"fundingRate": rate}]

    per_symbol = SpotCarryCache(_arb_config(), _TwoSymbolClient(), enabled=True,
                                cost_model=_cost_model(0.0014))
    assert await per_symbol.carry_annualized("ETH-USDT-SWAP") > 0.0
    assert await per_symbol.carry_annualized("SOL-USDT-SWAP") == 0.0


# ── spot_grid 接线：卖侧才消费 carry，买侧一次都不问 ────────────────

def test_grid_wires_the_cost_model_into_the_carry_cache():
    """生产接线必须注入短腿成本模型：漏掉它，两个开关打开后 carry 仍恒 0（静默失效）。"""
    assert "cost_model=get_roundtrip_cost_model(" in inspect.getsource(SpotGridStrategy.__init__)


def test_carry_cache_does_not_import_core():
    """services 里 import core 会和既有的 core→services 边构成包级双向环（架构门禁：0 环）。

    成本口径只能由调用方注入，这条是接线形状的约束，不是风格偏好——门禁能抓到，
    但抓到的时机是别人提交之后，所以在这里先钉住。
    """
    src = inspect.getsource(carry_module)
    assert not re.search(r"^\s*(from|import)\s+core[\s.]", src, re.MULTILINE)


def test_decision_forwards_carry_to_the_policy():
    s = _make_strategy()
    s._trend_hold_policy = MagicMock()
    s._trend_hold_policy.decide = MagicMock(return_value=neutral_decision("stub"))
    s._trend_hold_decision(SWAP, carry_annualized=0.33)
    assert s._trend_hold_policy.decide.call_args.args[3] == 0.33


@pytest.mark.asyncio
async def test_payable_carry_lets_the_grid_hold_more_of_the_base_position():
    th = TrendHoldThresholds(**_CARRY_TH)
    s = _make_strategy(trend_detail=_trend(1.0, 0.25), thresholds=th, carry=0.11)
    for _ in range(2):                       # 升档要连续确认，先把模式机推到 PERSISTENT
        s._trend_hold_decision(SYMBOL)
    assert s._trend_hold_policy.mode_of(SYMBOL) is HoldMode.PERSISTENT
    signals = []

    async def _cb(signal):
        signals.append(signal)

    s._signal_callback = _cb
    await s._trigger_grid_order(SYMBOL, "sell", 10.0, 1)
    sells = [sig for sig in signals if sig.direction == "sell"]
    # 名义 16 份 → 守仓 50% 时落袋 5 份，carry 把守仓抬到 70% 后只剩 3 份
    assert [sig.quantity for sig in sells] == [pytest.approx(3.0)]
    s._spot_carry.carry_annualized.assert_awaited_once_with(SYMBOL)


@pytest.mark.asyncio
async def test_grid_buy_never_reads_carry():
    s = _make_strategy(trend_detail=_trend(-0.9, 0.8), carry=0.5)
    signals = []

    async def _cb(signal):
        signals.append(signal)

    s._signal_callback = _cb
    await s._trigger_grid_order(SYMBOL, "buy", 10.0, 1)
    assert signals == []
    s._spot_carry.carry_annualized.assert_not_awaited()
