"""长线持仓闸门（趋势底仓保留）单元测试。

覆盖：
- LongHoldGuard.verdict：停用/空头/降档/浮亏/数据缺失一律放行
- 底仓下限：首次裁剪释放、后续压制（不被逐轮蚕食）、加仓重设、过期、prune
- 时间退出（整仓语义）二值压制、scope 开关、min_release 尘埃跳过
- 留痕限速、状态持久化、进程内共享实例、异常 fail-open 不放大动作
- 网格 _long_hold 桥接（hold_pnl_pct / verdict / check_time_exit / check_urgency_exit）
- 调度器 _profit_lock_guard 桥接（probe_sl_trailing / probe_volatility_pct / hold_verdict / prune_core_floors）
- 网格 §3 时间止盈被压制、AGI-Enh4 衰减退出被压制、§5 真实止损永不压制
"""
import asyncio
import inspect
import math
import time
from dataclasses import replace

import pytest

from services.long_hold_guard import (
    LongHoldConfig,
    LongHoldGuard,
    HoldVerdict,
    SCOPE_PROFIT_LOCK,
    SCOPE_TIME_EXIT,
    get_long_hold_guard,
    long_hold_block,
    release_verdict,
    reset_long_hold_guards,
)
from services.spot_trend_hold import HoldMode, TrendHoldThresholds

UP = {"direction": 1.0, "adx_strength": 0.8, "adx": 30.0}
DOWN = {"direction": -1.0, "adx_strength": 0.8, "adx": 30.0}


def _cfg(**long_hold):
    block = {"enabled": True, "core_ratio": 0.5, "confirm_cycles": 1}
    block.update(long_hold)
    return {"anti_harvest": {"enabled": True, "long_hold": block}}


def _guard(**long_hold) -> LongHoldGuard:
    return LongHoldGuard(_cfg(**long_hold))


def _hold_once(guard, symbol="SUI-USDT-SWAP", **kw):
    """先把模式机推到 PERSISTENT，再返回指定次数的判定。"""
    params = dict(trend_detail=UP, pnl_pct=0.004, requested_ratio=1.0,
                  scope=SCOPE_PROFIT_LOCK, position_side="long")
    params.update(kw)
    return guard.verdict(symbol, **params)


# ══════════════════════════════════════════════════════════════


class TestBypassPaths:
    """所有不可信/不适用输入都必须放行——闸门只许收紧落袋，不许锁死退出。"""

    def test_missing_block_disables(self):
        guard = LongHoldGuard({"anti_harvest": {"enabled": True}})
        verdict = _hold_once(guard)
        assert verdict.suppress is False
        assert verdict.reason == "disabled"

    def test_kill_switch_anti_harvest_disabled(self):
        guard = LongHoldGuard({"anti_harvest": {"enabled": False, "long_hold": {"enabled": True}}})
        assert _hold_once(guard).suppress is False

    def test_partial_action_not_escalated_when_disabled(self):
        """停用路径必须保持部分落袋幅度，绝不把 35% 放大成整仓。"""
        guard = LongHoldGuard({"anti_harvest": {"enabled": False}})
        verdict = _hold_once(guard, requested_ratio=0.35)
        assert verdict.suppress is False
        assert verdict.allowed_ratio == pytest.approx(0.35)

    def test_short_side_is_never_protected(self):
        """空头与强上升趋势对立：此时强制落袋本身就是保护。"""
        guard = _guard()
        verdict = _hold_once(guard, position_side="sell")
        assert verdict.suppress is False
        assert verdict.reason == "short_side_released"

    def test_requires_confirm_cycles_before_holding(self):
        guard = LongHoldGuard({"anti_harvest": {"enabled": True, "long_hold": {
            "enabled": True, "core_ratio": 0.5, "confirm_cycles": 3}}})
        first = _hold_once(guard, symbol="ARB-USDT-SWAP")
        assert first.suppress is False and first.reason.startswith("harvest")
        assert first.mode is HoldMode.HARVEST

    def test_mode_downgrade_releases_and_drops_floor(self):
        guard = _guard()
        _hold_once(guard, symbol="XRP-USDT-SWAP", position_size=100.0)
        floor_before = guard.core_floor_of("XRP-USDT-SWAP")
        assert floor_before > 0
        released = _hold_once(guard, symbol="XRP-USDT-SWAP", position_size=floor_before,
                              trend_detail=DOWN)
        assert released.suppress is False
        assert released.allowed_ratio == pytest.approx(1.0)
        assert guard.core_floor_of("XRP-USDT-SWAP") == 0.0

    def test_not_in_profit_releases(self):
        guard = _guard(require_profit=0.002)
        verdict = _hold_once(guard, pnl_pct=0.001)
        assert verdict.suppress is False and verdict.reason == "not_in_profit"

    def test_loss_releases_even_in_strong_uptrend(self):
        guard = _guard()
        assert _hold_once(guard, pnl_pct=-0.05).reason == "not_in_profit"

    def test_non_finite_pnl_releases(self):
        guard = _guard()
        assert _hold_once(guard, pnl_pct=float("nan")).reason == "not_in_profit"
        assert _hold_once(guard, pnl_pct=None).reason == "not_in_profit"

    def test_missing_trend_detail_releases(self):
        guard = _guard()
        verdict = guard.verdict("ETH-USDT-SWAP", trend_detail=None, pnl_pct=0.004,
                                requested_ratio=1.0, scope=SCOPE_TIME_EXIT, position_side="long")
        assert verdict.suppress is False and verdict.reason == "trend_unavailable"

    def test_stale_regime_releases(self):
        guard = _guard()
        verdict = guard.verdict("ETH-USDT-SWAP", trend_detail=UP, regime={"data_stale": True},
                                pnl_pct=0.004, requested_ratio=1.0, position_side="long")
        assert verdict.suppress is False and verdict.reason == "data_stale"

    def test_unknown_scope_and_disabled_scopes(self):
        guard = _guard()
        assert _hold_once(guard, scope="stop_loss").reason == "unknown_scope"
        off = LongHoldGuard(_cfg(apply_to_profit_lock=False))
        assert _hold_once(off).reason == "scope_profit_lock_off"
        off_time = LongHoldGuard(_cfg(apply_to_time_exit=False))
        assert _hold_once(off_time, scope=SCOPE_TIME_EXIT).reason == "scope_time_exit_off"

    def test_hot_reload_of_config_block(self):
        """同一 config 字典被热更新后判定即时跟随（kill switch 不须重启）。"""
        config = _cfg()
        guard = LongHoldGuard(config)
        assert _hold_once(guard, symbol="SUI-USDT-SWAP").suppress is False  # 首轮仅确认
        assert _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0).clamped
        config["anti_harvest"]["long_hold"]["enabled"] = False
        assert _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=50.0).reason == "disabled"


class TestCoreFloor:
    """底仓下限：释放一次即守住，绝不逐轮减半蚕食。"""

    def test_first_release_clamped_second_suppressed(self):
        guard = _guard()
        first = _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        assert first.suppress is False and first.clamped
        assert first.allowed_ratio == pytest.approx(0.5)
        remaining = 100.0 * first.allowed_ratio
        second = _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=remaining)
        assert second.suppress is True and second.allowed_ratio == 0.0
        assert second.reason.startswith("persistent_hold_core")

    def test_partial_after_floor_reached_is_suppressed(self):
        guard = _guard()
        _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        third = _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=50.0, requested_ratio=0.35)
        assert third.suppress is True

    def test_addon_recomputes_floor(self):
        guard = _guard()
        _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        assert guard.core_floor_of("SUI-USDT-SWAP") == pytest.approx(50.0)
        grown = _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=200.0)
        assert guard.core_floor_of("SUI-USDT-SWAP") == pytest.approx(100.0)
        assert grown.suppress is False and grown.allowed_ratio == pytest.approx(0.5)

    def test_floor_expires(self):
        guard = _guard(core_floor_ttl_sec=120.0)
        _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        guard._core_floor_ts["SUI-USDT-SWAP:long"] = time.time() - 3600.0
        verdict = _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=50.0)
        assert verdict.suppress is False and verdict.allowed_ratio == pytest.approx(0.5)

    def test_prune_drops_gone_positions(self):
        guard = _guard()
        _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        _hold_once(guard, symbol="ARB-USDT-SWAP", position_size=10.0)
        guard.prune({"SUI-USDT-SWAP:long"})
        assert guard.core_floor_of("SUI-USDT-SWAP") > 0
        assert guard.core_floor_of("ARB-USDT-SWAP") == 0.0

    def test_full_core_suppresses_everything(self):
        guard = _guard(core_ratio=1.0)
        verdict = _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        assert verdict.suppress is True

    def test_min_release_skips_dust(self):
        """core_ratio=0.97 时可释放 3% < min_release 5% → 整笔跳过（尘埃不值得一次往返成本）。"""
        guard = _guard(core_ratio=0.97, min_release_ratio=0.05)
        verdict = _hold_once(guard, symbol="SUI-USDT-SWAP")
        assert verdict.suppress is True and verdict.allowed_ratio == 0.0

    def test_time_exit_is_binary(self):
        """网格层时间退出表达不了部分落袋：要么整仓退出，要么守住不动。"""
        guard = _guard()
        verdict = _hold_once(guard, symbol="ARB-USDT-SWAP", scope=SCOPE_TIME_EXIT)
        assert verdict.suppress is True and verdict.allowed_ratio == 0.0
        assert verdict.core_ratio == pytest.approx(0.5)


class _BoomEngine:
    def get_symbol_trend_detail(self, symbol):
        raise RuntimeError("boom")


class TestFailureHygiene:
    def test_verdict_error_keeps_requested_ratio(self):
        guard = _guard()
        guard.policy = object()  # 模式机不可用 → 异常出口必须保住原动作幅度（35% 不被放大成整仓）
        verdict = guard.verdict("SUI-USDT-SWAP", trend_detail=UP, pnl_pct=0.004,
                                requested_ratio=0.35, scope=SCOPE_PROFIT_LOCK, position_side="long")
        assert verdict.suppress is False
        assert verdict.reason == "verdict_error"
        assert verdict.allowed_ratio == pytest.approx(0.35)

    def test_released_quantity_and_clamped_flag(self):
        verdict = HoldVerdict(suppress=False, allowed_ratio=0.5, requested_ratio=1.0,
                              reason="x", symbol="S", scope=SCOPE_PROFIT_LOCK)
        assert verdict.clamped is True
        assert verdict.released_quantity(80) == pytest.approx(40.0)
        assert verdict.released_quantity("bad") == 0.0
        assert HoldVerdict(suppress=False, allowed_ratio="junk", requested_ratio=1.0,
                           reason="x").released_quantity(80) == 0.0
        assert HoldVerdict(suppress=False, allowed_ratio=float("nan"), requested_ratio=1.0,
                           reason="x").released_quantity(80) == 0.0
        assert HoldVerdict(suppress=False, allowed_ratio=5.0, requested_ratio=5.0,
                           reason="x").released_quantity(80) == pytest.approx(80.0)
        suppressed = HoldVerdict(suppress=True, allowed_ratio=0.0, requested_ratio=1.0, reason="y")
        assert suppressed.released_quantity(80) == 0.0
        assert suppressed.clamped is False

    def test_release_verdict_helper(self):
        assert release_verdict(0.4).allowed_ratio == pytest.approx(0.4)
        assert release_verdict(0).allowed_ratio == pytest.approx(1.0)
        assert release_verdict(None).reason == "bypass"

    def test_long_hold_block_reads_kill_switch(self):
        assert long_hold_block({"anti_harvest": {"enabled": False, "long_hold": {"enabled": True}}}) == {}
        assert long_hold_block({"anti_harvest": {"long_hold": "junk"}}) == {}
        assert long_hold_block(None) == {}

    def test_config_snapshot_defaults_are_clamped(self):
        cfg = LongHoldConfig.from_config({"core_ratio": 9, "min_release_ratio": -1,
                                          "veto_log_interval_sec": -5, "confirm_cycles": 0})
        assert cfg.thresholds.core_ratio == 1.0
        assert cfg.min_release_ratio == 0.0
        assert cfg.veto_log_interval_sec == 0.0
        assert cfg.thresholds.confirm_cycles == 1

    def test_malformed_thresholds_fall_back(self):
        cfg = LongHoldConfig.from_config({"enter_score": -1, "exit_score": 1})
        assert cfg.thresholds == TrendHoldThresholds()


class TestStateAndSharing:
    def test_state_round_trip(self):
        guard = _guard()
        _hold_once(guard, symbol="SUI-USDT-SWAP", position_size=100.0)
        state = guard.collect_state()
        assert state["modes"]["SUI-USDT-SWAP"] == HoldMode.PERSISTENT.value
        assert state["core_floor"]["SUI-USDT-SWAP:long"] == pytest.approx(50.0)

        revived = _guard()
        revived.restore_state(state)
        assert revived.mode_of("SUI-USDT-SWAP") is HoldMode.PERSISTENT
        assert revived.core_floor_of("SUI-USDT-SWAP") == pytest.approx(50.0)
        verdict = _hold_once(revived, symbol="SUI-USDT-SWAP", position_size=50.0)
        assert verdict.suppress is True

    def test_restore_state_tolerates_junk(self):
        guard = _guard()
        guard.restore_state(None)
        guard.restore_state({"core_floor": {"S:long": "abc", "nokey": 5}})
        assert guard.core_floor_of("S") == 0.0

    def test_shared_instance_per_config_object(self):
        reset_long_hold_guards()
        config = _cfg()
        assert get_long_hold_guard(config) is get_long_hold_guard(config)
        other = _cfg()
        assert get_long_hold_guard(other) is not get_long_hold_guard(config)
        assert get_long_hold_guard(None) is get_long_hold_guard(None)
        reset_long_hold_guards()


class TestVetoLogging:
    def test_rate_limited(self):
        guard = _guard(veto_log_interval_sec=60.0)
        verdict = _hold_once(guard, symbol="SUI-USDT-SWAP", scope=SCOPE_TIME_EXIT)
        assert verdict.suppress is True
        assert guard.log_verdict(verdict, context="test") is True
        assert guard.log_verdict(verdict, context="test") is False
        guard.settings = replace(guard.settings, veto_log_interval_sec=0.0)
        assert guard.log_verdict(verdict, context="test") is True

    def test_plain_release_is_not_logged(self):
        guard = _guard()
        assert guard.log_verdict(release_verdict(1.0), context="x") is False


# ══════════════════════════════════════════════════════════════
# 网格策略层接线（strategies/grid_strategy/_long_hold.py）


class _StubStrategy:
    """只提供 _long_hold 桥接函数需要的三个属性。"""

    def __init__(self, config=None, guard=None, engine=None):
        self.config = config if config is not None else _cfg()
        self._regime_engine = engine
        if guard is not None:
            self._long_hold_guard = guard


class _StubEngine:
    def __init__(self, detail=None):
        self._detail = detail if detail is not None else UP

    def get_symbol_trend_detail(self, symbol):
        return self._detail

    def get_symbol_regime(self, symbol):
        return {"regime": "trending_up"}


class _BoomEngine:
    def get_symbol_trend_detail(self, symbol):
        raise RuntimeError("boom")


class TestGridBridge:
    def test_pnl_pct_direction_and_guards(self):
        from strategies.grid_strategy._long_hold import hold_pnl_pct
        assert hold_pnl_pct("long", 100.0, 101.0) == pytest.approx(0.01)
        assert hold_pnl_pct("short", 100.0, 99.0) == pytest.approx(0.01)
        assert math.isnan(hold_pnl_pct("long", 0.0, 100.0))
        assert math.isnan(hold_pnl_pct("long", None, None))
        assert math.isnan(hold_pnl_pct("long", 100.0, None))

    def test_verdict_uses_regime_engine_detail(self):
        from strategies.grid_strategy._long_hold import verdict as grid_verdict
        guard = _guard(confirm_cycles=2)
        s = _StubStrategy(guard=guard, engine=_StubEngine())
        first = grid_verdict(s, "SUI-USDT-SWAP", direction="long", entry_price=100.0,
                             current_price=100.4)
        assert first.suppress is False and first.mode is HoldMode.HARVEST
        second = grid_verdict(s, "SUI-USDT-SWAP", direction="long", entry_price=100.0,
                              current_price=100.4)
        assert second.suppress is True and second.scope == SCOPE_TIME_EXIT

    def test_guard_shared_with_scheduler_bridge(self):
        """未显式注入时按 config 取同一实例：两条链路共享确认轮数与底仓下限。"""
        from strategies.grid_strategy._long_hold import verdict as grid_verdict
        reset_long_hold_guards()
        config = _cfg(confirm_cycles=2)
        strategy = _StubStrategy(config=config, engine=_StubEngine())
        assert not hasattr(strategy, "_long_hold_guard")
        grid_verdict(strategy, "SUI-USDT-SWAP", direction="long", entry_price=100.0,
                     current_price=100.4)
        shared = get_long_hold_guard(config)
        assert shared.mode_of("SUI-USDT-SWAP") is HoldMode.HARVEST  # 仅完成 1/2 轮确认
        grid_verdict(strategy, "SUI-USDT-SWAP", direction="long",
                     entry_price=100.0, current_price=100.4)
        assert shared.mode_of("SUI-USDT-SWAP") is HoldMode.PERSISTENT
        reset_long_hold_guards()

    def test_no_engine_fails_open(self):
        from strategies.grid_strategy._long_hold import verdict as grid_verdict
        s = _StubStrategy(guard=_guard(), engine=None)
        result = grid_verdict(s, "ETH-USDT-SWAP", direction="long", entry_price=100.0,
                              current_price=100.4)
        assert result.suppress is False and result.reason == "trend_unavailable"

    def test_short_direction_released(self):
        from strategies.grid_strategy._long_hold import verdict as grid_verdict
        s = _StubStrategy(guard=_guard(), engine=_StubEngine())
        result = grid_verdict(s, "ETH-USDT-SWAP", direction="short", entry_price=100.0,
                              current_price=99.6)
        assert result.suppress is False and result.reason == "short_side_released"

    def test_engine_failure_releases_original_action(self):
        from strategies.grid_strategy._long_hold import verdict as grid_verdict
        s = _StubStrategy(guard=_guard(), engine=_BoomEngine())
        result = grid_verdict(s, "ETH-USDT-SWAP", direction="long", entry_price=100.0,
                              current_price=100.4, requested_ratio=0.3)
        assert result.suppress is False and result.reason == "grid_bridge_error"
        assert result.allowed_ratio == pytest.approx(0.3)

    def test_guard_object_failure_releases_without_escalating(self):
        from strategies.grid_strategy._long_hold import verdict as grid_verdict

        class _Boom:
            def verdict(self, *a, **kw):
                raise RuntimeError("boom")

            def log_verdict(self, *a, **kw):
                return False

        s = _StubStrategy(guard=_Boom(), engine=_StubEngine())
        result = grid_verdict(s, "ETH-USDT-SWAP", direction="long", entry_price=100.0,
                              current_price=100.4, requested_ratio=0.3)
        assert result.suppress is False and result.reason == "grid_bridge_error"
        assert result.allowed_ratio == pytest.approx(0.3)



# ══════════════════════════════════════════════════════════════
# 网格 §3 时间止盈 / AGI-Enh4 衰减退出 / §5 真实止损


def _make_sl_strategy(*, entry_time_offset, entry_price, last_price, sl_price,
                      suppress, config=None):
    from strategies.grid_strategy import GridStrategy

    s = object.__new__(GridStrategy)
    s.config = config if config is not None else _cfg()
    class _Client:
        async def get_ticker_async(self, symbol):
            return {"last": str(last_price), "markPx": str(last_price)}

    s.okx_client = _Client()
    s._stop_loss_orders = {"X": {"status": "active", "direction": "long", "price": sl_price,
                                 "entry_price": entry_price, "quantity": 1.0,
                                 "close_direction": "sell"}}
    s._trailing_state = {}
    s._breakeven_trigger_pct = 0.01
    s._breakeven_stop_pct = 0.001
    s._trailing_stop_enabled = False
    s._trailing_stop_pct = 0.005
    s._time_exit_enabled = True
    s._position_entry_time = {"X": time.time() + entry_time_offset}
    s._max_hold_hours = 72.0
    s._time_exit_after_hours = 24.0
    s._time_exit_partial_pct = 0.0
    s._volatility_stop_enabled = False
    s._volatility_threshold = 0.04
    s._vol_spike_threshold = 2.0
    s._vol_stop_partial_pct = 0.5
    s._urgency_exit_hours = 2.0
    s._urgency_exit_min_pnl_pct = 0.0015
    s._triggered = []
    s._updates = []

    async def _trigger(symbol, order):
        s._triggered.append(order.get("exit_reason", "stop_loss"))

    async def _update(symbol, price):
        s._updates.append(price)

    class _StubGuard:
        """只保留 suppress 语义的闸门替身（网格两条分支只看这个字段）。"""

        def __init__(self, suppress):
            self._suppress = bool(suppress)

        def verdict(self, symbol, **kw):
            requested = kw.get("requested_ratio", 1.0)
            return HoldVerdict(suppress=self._suppress,
                               allowed_ratio=0.0 if self._suppress else requested,
                               requested_ratio=requested, reason="test", symbol=symbol,
                               scope=kw.get("scope", SCOPE_TIME_EXIT))

        def log_verdict(self, verdict, **kw):
            return False

    s._trigger_stop_loss = _trigger
    s._update_stop_loss_order = _update
    s._regime_engine = None
    s._long_hold_guard = _StubGuard(suppress)
    return s


class TestStopLossHook:
    def test_time_exit_suppressed(self):
        s = _make_sl_strategy(entry_time_offset=-80 * 3600, entry_price=100.0,
                              last_price=100.4, sl_price=99.0, suppress=True)
        asyncio.run(s._check_stop_loss_orders("X"))
        assert s._triggered == []

    def test_time_exit_fires_when_not_suppressed(self):
        s = _make_sl_strategy(entry_time_offset=-80 * 3600, entry_price=100.0,
                              last_price=100.4, sl_price=99.0, suppress=False)
        asyncio.run(s._check_stop_loss_orders("X"))
        assert s._triggered == ["stop_loss"]

    def test_urgency_exit_suppressed(self):
        """持仓 3h、浮盈 0.05%（< 0.15% 衰减线）：趋势守仓则不动。"""
        s = _make_sl_strategy(entry_time_offset=-3 * 3600, entry_price=100.0,
                              last_price=100.05, sl_price=99.0, suppress=True)
        asyncio.run(s._check_stop_loss_orders("X"))
        assert s._triggered == []

    def test_urgency_exit_fires_when_gate_allows(self):
        s = _make_sl_strategy(entry_time_offset=-3 * 3600, entry_price=100.0,
                              last_price=100.05, sl_price=99.0, suppress=False)
        asyncio.run(s._check_stop_loss_orders("X"))
        assert s._triggered == ["urgency_exit"]

    def test_real_stop_loss_never_suppressed(self):
        """§5 真实止损不经过闸门：压制判定为 True 也必须开火。"""
        s = _make_sl_strategy(entry_time_offset=-1 * 3600, entry_price=100.0,
                              last_price=98.0, sl_price=99.0, suppress=True)
        asyncio.run(s._check_stop_loss_orders("X"))
        assert s._triggered == ["stop_loss"]

    def test_time_exit_suppressed_still_checks_stop(self):
        """守仓不是免死：压制时间退出后，同一轮里跌破止损仍立即执行。"""
        s = _make_sl_strategy(entry_time_offset=-80 * 3600, entry_price=100.0,
                              last_price=98.0, sl_price=99.0, suppress=True)
        asyncio.run(s._check_stop_loss_orders("X"))
        assert s._triggered == ["stop_loss"]


# ══════════════════════════════════════════════════════════════
# 调度器利润锁旁路（orchestration/scheduler/_profit_lock_guard.py）


class _SlExecutor:
    def __init__(self, active=True, price=101.0, boom=False):
        self._active = active
        self._price = price
        self._boom = boom

    def is_stop_loss_trailing_active(self, symbol):
        if self._boom:
            raise RuntimeError("boom")
        return self._active

    def get_sl_trailing_stop_price(self, symbol):
        if self._boom:
            raise RuntimeError("boom")
        return self._price


class _AtrExecutor:
    def __init__(self, atr=0.6, boom=False):
        self._atr = atr
        self._boom = boom

    async def get_cached_atr(self, symbol):
        if self._boom:
            raise RuntimeError("boom")
        return self._atr


class TestProfitLockBridge:
    def test_clamps_then_suppresses_full_close(self):
        from orchestration.scheduler._profit_lock_guard import hold_verdict as bridge_hold
        reset_long_hold_guards()
        engine, config = _StubEngine(), _cfg()
        first = bridge_hold(engine, config, "SUI-USDT-SWAP", "long", 0.004, 1.0, 100.0)
        assert first.suppress is False and first.allowed_ratio == pytest.approx(0.5)
        second = bridge_hold(engine, config, "SUI-USDT-SWAP", "long", 0.004, 1.0, 50.0)
        assert second.suppress is True
        reset_long_hold_guards()

    def test_missing_engine_releases(self):
        from orchestration.scheduler._profit_lock_guard import hold_verdict as bridge_hold
        reset_long_hold_guards()
        verdict = bridge_hold(None, _cfg(), "ETH-USDT-SWAP", "long", 0.004, 1.0, 10.0)
        assert verdict.suppress is False and verdict.allowed_ratio == pytest.approx(1.0)
        reset_long_hold_guards()

    def test_engine_failure_releases_original_action(self):
        from orchestration.scheduler._profit_lock_guard import hold_verdict as bridge_hold
        reset_long_hold_guards()
        verdict = bridge_hold(_BoomEngine(), _cfg(), "ETH-USDT-SWAP", "long", 0.004, 0.35, 10.0)
        assert verdict.suppress is False
        assert verdict.reason == "bridge_error"
        assert verdict.allowed_ratio == pytest.approx(0.35)
        reset_long_hold_guards()

    def test_probe_sl_trailing_states(self):
        from orchestration.scheduler._profit_lock_guard import probe_sl_trailing
        assert probe_sl_trailing(None, "X") == (False, 0.0)
        assert probe_sl_trailing(_SlExecutor(), "X") == (True, 101.0)
        assert probe_sl_trailing(_SlExecutor(active=False), "X") == (False, 0.0)
        assert probe_sl_trailing(_SlExecutor(boom=True), "X") == (False, 0.0)
        assert probe_sl_trailing(object(), "X") == (False, 0.0)

    def test_probe_volatility_pct_scales_and_fails_open(self):
        from orchestration.scheduler._profit_lock_guard import probe_volatility_pct
        assert asyncio.run(probe_volatility_pct(None, "X", 100.0)) == 0.0
        assert asyncio.run(probe_volatility_pct(_AtrExecutor(0.6), "X", 100.0)) == pytest.approx(0.006)
        assert asyncio.run(probe_volatility_pct(_AtrExecutor(0.0), "X", 100.0)) == 0.0
        assert asyncio.run(probe_volatility_pct(_AtrExecutor(0.6), "X", 0.0)) == 0.0
        assert asyncio.run(probe_volatility_pct(_AtrExecutor(boom=True), "X", 100.0)) == 0.0
        assert asyncio.run(probe_volatility_pct(object(), "X", 100.0)) == 0.0

    def test_prune_core_floors_is_exception_safe(self):
        from orchestration.scheduler._profit_lock_guard import hold_verdict as bridge_hold
        from orchestration.scheduler._profit_lock_guard import prune_core_floors
        reset_long_hold_guards()
        config = _cfg()
        bridge_hold(_StubEngine(), config, "SUI-USDT-SWAP", "long", 0.004, 1.0, 100.0)
        bridge_hold(_StubEngine(), config, "ARB-USDT-SWAP", "long", 0.004, 1.0, 20.0)
        prune_core_floors(config, {"SUI-USDT-SWAP:long"})
        guard = get_long_hold_guard(config)
        assert guard.core_floor_of("SUI-USDT-SWAP") > 0
        assert guard.core_floor_of("ARB-USDT-SWAP") == 0.0
        prune_core_floors(None, set())  # 不抛异常
        reset_long_hold_guards()

    def test_risk_monitor_uses_the_bridge(self):
        import orchestration.scheduler._risk_monitor as risk_monitor
        assert callable(risk_monitor.hold_verdict)
        assert callable(risk_monitor.probe_sl_trailing)
        assert callable(risk_monitor.probe_volatility_pct)
        assert callable(risk_monitor.prune_core_floors)
        assert not hasattr(risk_monitor.RiskMonitorMixin, "_long_hold_verdict")
        src = inspect.getsource(risk_monitor.RiskMonitorMixin._check_trailing_take_profit)
        for name in ("hold_verdict(", "probe_sl_trailing(", "probe_volatility_pct(", "prune_core_floors("):
            assert name in src, f"{name} must be routed through the bypass module"
        assert "get_cached_atr" not in src

