"""r187 A：在途开仓意图登记（消除容量/并发门 TOCTOU，r183 17:54 实开 2 仓回放）。

覆盖：
1. kernel/open_intent_registry.py 原子「判定＋预留」/幂等/释放/TTL/作用域（通道自有额度 vs 全局非通道）；
2. kernel/independent_lane.capacity_gate 计入在途（通道与全局）、r186 口径不变；
3. SignalProcessor._reserve_open_intent / _route_signal（两信号并发只放行 1 单；平仓穿透；
   入队失败/异常释放；fail-closed；无 trace_id 保持旧行为；r183 时间线回放）；
4. OrderQueue 终态钩子（failed/cancelled/拒单状态释放；executed 保守不释放；平仓单不占额）；
5. OrderExecutor._enforce_concurrent_limit 计入其它在途意图（排除自身；在途占额不驱逐既有持仓）；
6. 源码门禁（_process_signal 行数不增、钩子/接线在位）。
"""
import asyncio
import inspect
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel.open_intent_registry import (
    DEFAULT_TTL_SEC,
    OpenIntentRegistry,
    get_open_intent_registry,
    is_open_order,
    notify_order_status,
    release_signal_intent,
    signal_intent_id,
)

ROOT = Path(__file__).resolve().parents[2]


def _cfg(limit=1, lane=False, lane_max=1):
    cfg = {
        "trading": {"max_concurrent_positions": limit},
        "strategies": {"grid": {"enabled": True}, "trend": {"enabled": True}},
    }
    if lane:
        cfg["strategies"]["high_leverage_scalp"] = {
            "enabled": True, "independent_lane": True, "leverage": 20,
            "max_concurrent_positions": lane_max,
        }
    return cfg


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ════════════════════════════════════════════════════════════════════════
# 1. 登记表本体
# ════════════════════════════════════════════════════════════════════════

class TestOpenIntentRegistry:
    def test_atomic_check_and_reserve_rejects_over_limit(self):
        reg = OpenIntentRegistry(clock=_Clock())
        ok, before, lim = reg.reserve_within_limit("t1", "grid", "XRP-USDT-SWAP", settled_count=0, limit=1, scope="global")
        assert (ok, before, lim) == (True, 0, 1) and reg.in_flight_count() == 1
        # 第二意图：settled 0 + inflight 1 >= 1 → 拒绝且不登记
        ok2, before2, _ = reg.reserve_within_limit("t2", "grid", "ARB-USDT-SWAP", settled_count=0, limit=1, scope="global")
        assert (ok2, before2) == (False, 1) and reg.in_flight_count() == 1
        # 已登记的同一意图幂等放行（不重复计数）
        ok3, _, _ = reg.reserve_within_limit("t1", "grid", "XRP-USDT-SWAP", settled_count=0, limit=1, scope="global")
        assert ok3 is True and reg.in_flight_count() == 1
        # settled 已满同样拒绝
        ok4, _, _ = reg.reserve_within_limit("t9", "grid", "XRP-USDT-SWAP", settled_count=1, limit=1, scope="global")
        assert ok4 is False
        assert reg.snapshot()["stats"]["rejected_limit"] == 2

    def test_limit_zero_means_unlimited_and_empty_id_rejected(self):
        reg = OpenIntentRegistry(clock=_Clock())
        assert reg.reserve_within_limit("", "grid", "X", limit=1)[0] is False
        for i in range(5):
            assert reg.reserve_within_limit(f"t{i}", "grid", "X", settled_count=3, limit=0)[0] is True
        assert reg.in_flight_count() == 5
        assert reg.in_flight_count("grid") == 5 and reg.in_flight_count("trend") == 0

    def test_release_and_ttl_expiry(self):
        clock = _Clock()
        reg = OpenIntentRegistry(clock=clock)
        reg.reserve_within_limit("a", "grid", "X", settled_count=0, limit=10)
        reg.reserve_within_limit("b", "grid", "Y", settled_count=0, limit=10)
        assert reg.release("a") is True and reg.release("a") is False
        assert reg.in_flight_count() == 1 and reg.is_active("b") is True
        clock.t += DEFAULT_TTL_SEC + 1.0
        assert reg.in_flight_count() == 0 and reg.is_active("b") is False
        assert reg.snapshot()["stats"]["expired"] == 1

    def test_mark_filled_extends_grace_then_expires(self):
        clock = _Clock()
        reg = OpenIntentRegistry(clock=clock)
        reg.reserve_within_limit("f1", "grid", "X", settled_count=0, limit=1, ttl_sec=30.0)
        clock.t += 5.0
        assert reg.mark_filled("f1", grace_sec=10.0) is True
        clock.t += 9.0  # 距预留 14s（> ttl30? 未到），距成交 9s < grace 10s
        assert reg.is_active("f1") is True and reg.snapshot()["active"]["f1"]["state"] == "filled"
        clock.t += 2.0
        assert reg.is_active("f1") is False
        assert reg.mark_filled("missing") is False

    def test_global_scope_excludes_independent_lane_strategy(self):
        cfg = _cfg(limit=2, lane=True, lane_max=1)
        reg = OpenIntentRegistry(clock=_Clock())
        assert reg.reserve_within_limit("lane1", "high_leverage_scalp", "SUI-USDT-SWAP",
                                        settled_count=0, limit=1, scope="strategy")[0] is True
        # 通道意图只计入通道口径，不占全局（非通道）在途额度
        assert reg.global_in_flight_count(cfg) == 0
        assert reg.in_flight_count("high_leverage_scalp") == 1
        assert reg.reserve_within_limit("g1", "grid", "XRP-USDT-SWAP",
                                        settled_count=0, limit=2, scope="global", config=cfg)[0] is True
        assert reg.global_in_flight_count(cfg) == 1
        # 全局口径的第二单（settled 0 + inflight 1 < 2）仍可放行
        assert reg.reserve_within_limit("g2", "trend", "ARB-USDT-SWAP",
                                        settled_count=0, limit=2, scope="global", config=cfg)[0] is True
        assert reg.global_in_flight_count(cfg) == 2
        assert reg.reserve_within_limit("g3", "grid", "SUI-USDT-SWAP",
                                        settled_count=0, limit=2, scope="global", config=cfg)[0] is False

    def test_order_helpers(self):
        open_order = {"trace_id": "tr1", "signal_type": "grid_trade", "reduce_only": False}
        close_order = {"trace_id": "tr1", "signal_type": "grid_close", "reduce_only": True}
        assert is_open_order(open_order) is True
        assert is_open_order(close_order) is False
        assert is_open_order({"signal_type": "high_leverage_scalp_entry"}) is True
        assert is_open_order({"signal_type": "trend_stop_loss"}) is False
        assert signal_intent_id({"signal_id": "s1"}) == "s1"
        assert signal_intent_id({"trace_id": "t1", "signal_id": "s1"}) == "t1"
        assert signal_intent_id(None) == ""
        reg = get_open_intent_registry()
        reg.reserve_within_limit("tr1", "grid", "X", limit=5)
        notify_order_status(open_order, "executed")       # 受理/提交：保守不释放
        assert reg.is_active("tr1") is True
        notify_order_status(close_order, "failed")        # 平仓单不占额，不误释放
        assert reg.is_active("tr1") is True
        notify_order_status(open_order, "rejected_by_cost")  # 拒单终态：释放
        assert reg.is_active("tr1") is False
        reg.reserve_within_limit("tr2", "grid", "X", limit=5)
        assert release_signal_intent({"trace_id": "tr2"}, "queue_rejected") is True
        assert reg.is_active("tr2") is False


# ════════════════════════════════════════════════════════════════════════
# 2. capacity_gate 计入在途（r186 口径保持）
# ════════════════════════════════════════════════════════════════════════

class TestCapacityGateInflight:
    def test_lane_and_global_include_inflight(self):
        from kernel.independent_lane import capacity_gate
        cfg = _cfg(limit=2, lane=True, lane_max=1)
        cfg["leverage_tiers"] = {"absolute_max": 20}
        reg = get_open_intent_registry()
        assert capacity_gate(cfg, "trend", 1, None) == (1, 2)   # 无在途：原口径
        reg.reserve_within_limit("o1", "grid", "XRP-USDT-SWAP", limit=5)
        assert capacity_gate(cfg, "trend", 1, None) == (2, 2)   # 非通道在途 +1
        assert capacity_gate(cfg, "high_leverage_scalp", 0, {"X": {"strategy_name": "grid"}}) == (0, 1)
        reg.reserve_within_limit("l1", "high_leverage_scalp", "SUI-USDT-SWAP", limit=5, scope="strategy")
        assert capacity_gate(cfg, "high_leverage_scalp", 0, None) == (1, 1)  # 通道自有在途 +1
        # 通道在途不影响全局非通道口径
        assert capacity_gate(cfg, "trend", 1, None) == (2, 2)


# ════════════════════════════════════════════════════════════════════════
# 3. SignalProcessor 原子判定+预留 / _route_signal
# ════════════════════════════════════════════════════════════════════════

class _FakeExecutor:
    def __init__(self, result=True):
        self.result = result
        self.calls = []

    async def handle_signal(self, signal_data):
        self.calls.append(dict(signal_data))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _make_processor(cfg, executor=None, open_count=0, trade_journal=None):
    from services.signal_processor import SignalProcessor
    fake = SimpleNamespace(
        config=cfg,
        _trade_journal=trade_journal or SimpleNamespace(_open_positions={}),
        _account_manager=SimpleNamespace(get_open_position_count=lambda: open_count),
        _order_executor=executor or _FakeExecutor(True),
        _recovery_handler=None,
        _dead=[],
        _get_signal_priority=lambda s: 2,
    )
    fake._push_dead_letter = lambda sig, reason, **kw: fake._dead.append((str(sig.get("trace_id") or ""), reason))
    fake._reserve_open_intent = types.MethodType(SignalProcessor._reserve_open_intent, fake)
    fake._route_signal = types.MethodType(SignalProcessor._route_signal, fake)
    return fake


def _sig(trace="tr1", strategy="grid", symbol="XRP-USDT-SWAP", **over):
    base = {"trace_id": trace, "signal_id": "sid-" + trace, "strategy_name": strategy, "symbol": symbol,
            "signal_type": "grid_trade", "direction": "long", "price": 1.0, "quantity": 2.0,
            "leverage": 2, "reduce_only": False}
    base.update(over)
    return base


class TestSignalProcessorGate:
    def test_r183_replay_two_signals_only_one_admitted(self):
        """r183 17:54 回放：两个开仓信号（间隔 2s）有效上限 1 → 仅 1 单进入执行器。"""
        cfg = _cfg(limit=1)
        ex = _FakeExecutor(True)
        proc = _make_processor(cfg, executor=ex, open_count=0)
        reg = get_open_intent_registry()
        r1 = asyncio.run(proc._route_signal(_sig("tr1"), position_count=0))
        r2 = asyncio.run(proc._route_signal(_sig("tr2", symbol="ARB-USDT-SWAP"), position_count=0))
        assert r1 is True and r2 is False
        assert [c["trace_id"] for c in ex.calls] == ["tr1"]
        assert reg.is_active("tr1") is True and reg.is_active("tr2") is False
        assert proc._dead and proc._dead[-1] == ("tr2", "position_capacity_full:1/1")

    def test_lane_uses_own_quota(self):
        cfg = _cfg(limit=2, lane=True, lane_max=1)
        cfg["leverage_tiers"] = {"absolute_max": 20}
        ex = _FakeExecutor(True)
        proc = _make_processor(cfg, executor=ex)
        s1 = _sig("l1", strategy="high_leverage_scalp", symbol="SUI-USDT-SWAP", signal_type="high_leverage_scalp_entry")
        s2 = _sig("l2", strategy="high_leverage_scalp", symbol="ARB-USDT-SWAP", signal_type="high_leverage_scalp_entry")
        # 先放行一个既有策略开仓（占用全局非通道在途 1，但不应挡住通道）
        assert asyncio.run(proc._route_signal(_sig("g1", strategy="grid", symbol="XRP-USDT-SWAP"), position_count=0)) is True
        assert asyncio.run(proc._route_signal(s1, position_count=0)) is True
        assert asyncio.run(proc._route_signal(s2, position_count=0)) is False
        assert [c["trace_id"] for c in ex.calls] == ["g1", "l1"]
        assert proc._dead[-1][1] == "position_capacity_full:1/1"
        # 通道在途不占全局：第二个既有策略开仓仍可按全局口径放行（limit=2，settled 0 + global inflight 1 < 2）
        assert asyncio.run(proc._route_signal(_sig("g2", strategy="trend", symbol="ARB-USDT-SWAP"), position_count=0)) is True

    def test_close_signal_passthrough_not_reserved(self):
        cfg = _cfg(limit=1)
        ex = _FakeExecutor(True)
        proc = _make_processor(cfg, executor=ex)
        reg = get_open_intent_registry()
        for close_sig in (
            _sig("c1", signal_type="grid_close", reduce_only=True),
            _sig("c2", signal_type="grid_trade", direction="close"),
            _sig("c3", signal_type="trend_stop_loss"),
            _sig("c4", signal_type="x", close_position=True),
        ):
            assert asyncio.run(proc._route_signal(close_sig, position_count=0)) is True
        assert len(ex.calls) == 4 and reg.in_flight_count() == 0

    def test_queue_reject_and_exception_release_intent(self):
        cfg = _cfg(limit=1)
        reg = get_open_intent_registry()
        ex_false = _FakeExecutor(False)
        proc = _make_processor(cfg, executor=ex_false)
        assert asyncio.run(proc._route_signal(_sig("q1"), position_count=0)) is False
        assert reg.is_active("q1") is False
        ex_err = _FakeExecutor(RuntimeError("boom"))
        proc2 = _make_processor(cfg, executor=ex_err)
        assert asyncio.run(proc2._route_signal(_sig("q2"), position_count=0)) is False
        assert reg.is_active("q2") is False
        # 释放后可正常放行下一单
        ex_ok = _FakeExecutor(True)
        proc3 = _make_processor(cfg, executor=ex_ok)
        assert asyncio.run(proc3._route_signal(_sig("q3"), position_count=0)) is True
        assert reg.is_active("q3") is True

    def test_settled_count_blocks_and_missing_trace_keeps_legacy(self):
        cfg = _cfg(limit=1)
        reg = get_open_intent_registry()
        proc = _make_processor(cfg, executor=_FakeExecutor(True))
        # settled 已 1 → 拒绝
        assert asyncio.run(proc._route_signal(_sig("s1"), position_count=1)) is False
        assert proc._dead[-1][1] == "position_capacity_full:1/1"
        # 无 trace_id/signal_id → 不预留、保持旧行为（放行）
        legacy = {"strategy_name": "grid", "symbol": "XRP-USDT-SWAP", "signal_type": "grid_trade", "direction": "long"}
        assert asyncio.run(proc._route_signal(legacy, position_count=1)) is True
        assert reg.in_flight_count() == 0

    def test_position_count_none_falls_back_to_account_manager(self):
        cfg = _cfg(limit=1)
        proc = _make_processor(cfg, executor=_FakeExecutor(True), open_count=1)
        assert asyncio.run(proc._route_signal(_sig("n1"), position_count=None)) is False
        assert proc._dead[-1][1].startswith("position_capacity_full:1/1")

    def test_fail_closed_when_registry_unavailable(self, monkeypatch):
        import services.signal_processor as sp
        cfg = _cfg(limit=2)

        def _boom():
            raise RuntimeError("registry down")

        monkeypatch.setattr(sp, "get_open_intent_registry", _boom)
        proc = _make_processor(cfg, executor=_FakeExecutor(True))
        assert asyncio.run(proc._route_signal(_sig("f1"), position_count=0)) is False
        assert proc._dead[-1] == ("f1", "open_intent_reserve_error")


# ════════════════════════════════════════════════════════════════════════
# 4. OrderQueue 终态钩子
# ════════════════════════════════════════════════════════════════════════

class TestOrderQueueHooks:
    @staticmethod
    def _order(trace="oq1", **over):
        o = {"trace_id": trace, "signal_id": "s-" + trace, "strategy_name": "grid", "symbol": "XRP-USDT-SWAP",
             "signal_type": "grid_trade", "direction": "long", "reduce_only": False, "price": 1.0, "quantity": 2.0}
        o.update(over)
        return o

    def test_update_failed_releases_open_intent(self):
        from execution.order_queue import OrderQueue
        reg = get_open_intent_registry()
        q = OrderQueue({"trading": {"max_queue_size": 10}})
        reg.reserve_within_limit("oq1", "grid", "XRP-USDT-SWAP", limit=5)
        oid = asyncio.run(q.add_order(self._order("oq1")))
        asyncio.run(q.update_order_status(oid, "failed"))     # 终态：释放
        assert reg.is_active("oq1") is False

    def test_executed_is_conservative_and_reject_hook_releases_by_order_data(self):
        """OrderQueue 的 executed=已受理/已提交（可能挂单未成交）→ 保守不释放；
        之后执行器拒单路径 `_reject_order_async` 按 order_data 兜底释放（队列缓存已 pop 也能释放）。"""
        from execution.order_queue import OrderQueue
        reg = get_open_intent_registry()
        q = OrderQueue({"trading": {"max_queue_size": 10}})
        reg.reserve_within_limit("oq6", "grid", "XRP-USDT-SWAP", limit=5)
        oid = asyncio.run(q.add_order(self._order("oq6")))
        asyncio.run(q.update_order_status(oid, "executed"))
        assert reg.is_active("oq6") is True and oid not in q._order_cache
        # 模拟 _reject_order_async 的兜底通知（order_data 带 trace_id/signal_type/reduce_only）
        notify_order_status(self._order("oq6"), "failed")
        assert reg.is_active("oq6") is False

    def test_update_rejected_status_releases_and_close_order_ignored(self):
        from execution.order_queue import OrderQueue
        reg = get_open_intent_registry()
        q = OrderQueue({"trading": {"max_queue_size": 10}})
        reg.reserve_within_limit("oq2", "grid", "XRP-USDT-SWAP", limit=5)
        oid = asyncio.run(q.add_order(self._order("oq2")))
        asyncio.run(q.update_order_status(oid, "rejected_by_risk_gate"))
        assert reg.is_active("oq2") is False
        reg.reserve_within_limit("oq3", "grid", "XRP-USDT-SWAP", limit=5)
        close_oid = asyncio.run(q.add_order(self._order("oq3", signal_type="grid_close", reduce_only=True)))
        asyncio.run(q.update_order_status(close_oid, "failed"))
        assert reg.is_active("oq3") is True  # 平仓单终态不误释放同名开仓意图
        reg.release("oq3")

    def test_cancel_order_releases_and_dead_letter_path(self):
        from execution.order_queue import OrderQueue
        reg = get_open_intent_registry()
        q = OrderQueue({"trading": {"max_queue_size": 10, "retry_attempts": 0, "dead_letter_max": 5}})
        q._dl_persistence_enabled = False
        reg.reserve_within_limit("oq4", "grid", "XRP-USDT-SWAP", limit=5)
        oid = asyncio.run(q.add_order(self._order("oq4")))
        assert asyncio.run(q.cancel_order(oid)) is True
        assert reg.is_active("oq4") is False
        # retry_attempts=0 → failed 直接进死信（缓存 pop）仍须释放
        reg.reserve_within_limit("oq5", "grid", "XRP-USDT-SWAP", limit=5)
        oid2 = asyncio.run(q.add_order(self._order("oq5")))
        asyncio.run(q.update_order_status(oid2, "failed"))
        assert reg.is_active("oq5") is False
        assert oid2 not in q._order_cache


# ════════════════════════════════════════════════════════════════════════
# 5. OrderExecutor._enforce_concurrent_limit 计入在途
# ════════════════════════════════════════════════════════════════════════

class TestExecutorConcurrentLimitInflight:
    @staticmethod
    def _fake_self(cfg, dynamic_max=1, strategy_map=None):
        from execution.order_executor import OrderExecutor
        rejected = []

        async def _reject(order_id, order_data, status=None):
            rejected.append((order_id, status))

        async def _no_evict(*a, **k):
            raise AssertionError("in-flight reservation must not trigger eviction")

        stats = {"eviction_attempts": 0, "eviction_failed": 0, "eviction_success": 0, "priority_override_count": 0}
        return SimpleNamespace(
            config=cfg,
            _position_strategy_map=strategy_map or {},
            _count_active_positions=OrderExecutor._count_active_positions,
            _reject_order_async=_reject,
            _get_dynamic_max_positions=lambda cur=None: dynamic_max,
            _try_evict_low_quality_position=_no_evict,
            _try_force_evict=_no_evict,
            _stats_lock=threading.Lock(),
            _execution_stats=stats,
            rejected=rejected,
        )

    def test_other_inflight_blocks_without_eviction(self):
        from execution.order_executor import OrderExecutor
        cfg = _cfg(limit=1)
        reg = get_open_intent_registry()
        reg.reserve_within_limit("other-intent", "grid", "XRP-USDT-SWAP", limit=5)
        fake = self._fake_self(cfg, dynamic_max=1)
        order = {"strategy_name": "trend", "trace_id": "own-intent", "confidence": 0.6}
        blocked = asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake, order, [{"instId": "SUI-USDT-SWAP", "pos": "0"}], "ARB-USDT-SWAP", "trend", "trend_entry", "o1"))
        assert blocked is True and len(fake.rejected) == 1  # 拒单且未调用驱逐

    def test_own_intent_excluded_so_it_can_execute(self):
        from execution.order_executor import OrderExecutor
        cfg = _cfg(limit=1)
        reg = get_open_intent_registry()
        reg.reserve_within_limit("own-intent", "grid", "XRP-USDT-SWAP", limit=5)
        fake = self._fake_self(cfg, dynamic_max=1)
        order = {"strategy_name": "grid", "trace_id": "own-intent"}
        blocked = asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake, order, [{"instId": "SUI-USDT-SWAP", "pos": "0"}], "XRP-USDT-SWAP", "grid", "grid_trade", "o2"))
        assert blocked is False and fake.rejected == []

    def test_lane_own_vs_other_inflight(self):
        from execution.order_executor import OrderExecutor
        cfg = _cfg(limit=2, lane=True, lane_max=1)
        cfg["leverage_tiers"] = {"absolute_max": 20}
        reg = get_open_intent_registry()
        fake = self._fake_self(cfg, dynamic_max=1, strategy_map={})
        lane_order = {"strategy_name": "high_leverage_scalp", "trace_id": "lane-own"}
        reg.reserve_within_limit("lane-own", "high_leverage_scalp", "SUI-USDT-SWAP", limit=5, scope="strategy")
        # 自身意图排除 → 0+0 < 1 放行
        assert asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake, lane_order, [], "SUI-USDT-SWAP", "high_leverage_scalp", "high_leverage_scalp_entry", "o3")) is False
        # 另一条通道在途 → 拒绝
        reg.reserve_within_limit("lane-other", "high_leverage_scalp", "ARB-USDT-SWAP", limit=5, scope="strategy")
        order2 = {"strategy_name": "high_leverage_scalp", "trace_id": "lane-second"}
        assert asyncio.run(OrderExecutor._enforce_concurrent_limit(
            fake, order2, [], "ARB-USDT-SWAP", "high_leverage_scalp", "high_leverage_scalp_entry", "o4")) is True
        assert len(fake.rejected) == 1


# ════════════════════════════════════════════════════════════════════════
# 6. 源码门禁
# ════════════════════════════════════════════════════════════════════════

class TestSourceGates:
    def test_hooks_wired_and_process_signal_not_grown(self):
        sp_src = (ROOT / "services" / "signal_processor.py").read_text(encoding="utf-8")
        assert "routed = await self._route_signal(adjusted_signal, position_count=position_count)" in sp_src
        assert "+ get_open_intent_registry().global_in_flight_count(self.config)" in sp_src
        assert "def _reserve_open_intent(" in sp_src
        assert "release_signal_intent(signal_data, \"queue_rejected\")" in sp_src
        assert "release_signal_intent(signal_data, \"route_error\")" in sp_src
        dep_src = (ROOT / "execution" / "order_executor" / "_dependency_setup.py").read_text(encoding="utf-8")
        assert "notify_order_status(order_data, status or \"rejected\")" in dep_src
        # _process_signal 不得再增长（复杂度冻结 [C]；r186 收口 459 行）
        from services.signal_processor import SignalProcessor
        assert len(inspect.getsource(SignalProcessor._process_signal).splitlines()) <= 459
        q_src = (ROOT / "execution" / "order_queue.py").read_text(encoding="utf-8")
        assert q_src.count("notify_order_status(") >= 3
        ex_src = (ROOT / "execution" / "order_executor" / "_executor.py").read_text(encoding="utf-8")
        assert "global_in_flight_count(getattr(self, \"config\", None))" in ex_src
        lane_src = (ROOT / "kernel" / "independent_lane.py").read_text(encoding="utf-8")
        assert "registry.global_in_flight_count(config)" in lane_src
        assert "registry.in_flight_count(strategy_name)" in lane_src
        conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
        assert "def _reset_r187_inflight_registries" in conftest
