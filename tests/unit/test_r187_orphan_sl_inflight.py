"""r187 B：ORPHAN 路径与引擎 SL 的共享 per-(symbol,side) 锁/在途登记（r183 17:55 重复 SL 回放）。

覆盖：
1. kernel/sl_inflight_registry.py 互斥/等待/TTL/holder；
2. COM `place_stop_loss` 在途登记（慢响应窗口 has_inflight=True；结束即释放；stop_client_id 可指定）；
3. r183 时间线回放：引擎 SL 慢响应期间孤儿路径 `place_orphan_stop_loss` 等同锁 → 见到已登记引擎 SL → 不重复挂；
4. 孤儿单经 COM 提交并登记 `_active_orders` → ForeignAlgoScope 认领（不再 #205 不认领）；手动白名单不触碰；
5. 孤儿 mixin：本地在途/COM 在挂即跳过；COM 注入走 COM；未注入走直连仍以共享在途表防并发；提交前复检；
6. `_manage_orphan_risk` 复用判据（已有 COM/在途 SL 不重复处置）；AdaptiveController setter 与接线源码门禁。
"""
import asyncio
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from kernel.algo_order_scope import ForeignAlgoScope
from kernel.manual_override_scope import set_protected_symbols
from kernel.sl_inflight_registry import (
    DEFAULT_SL_TTL_SEC,
    SlInflightRegistry,
    get_sl_inflight_registry,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_protected_r187():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ════════════════════════════════════════════════════════════════════════
# 1. 共享在途登记表
# ════════════════════════════════════════════════════════════════════════

class TestSlInflightRegistry:
    def test_begin_exclusive_end_and_ttl(self):
        clock = _Clock()
        reg = SlInflightRegistry(clock=clock)
        tok = reg.begin("XRP-USDT-SWAP", "long", "conditional_order_manager")
        assert tok and reg.has_inflight("XRP-USDT-SWAP", "long") is True
        assert reg.has_inflight("XRP-USDT-SWAP") is True and reg.has_inflight("SUI-USDT-SWAP") is False
        assert reg.begin("XRP-USDT-SWAP", "long", "orphan_stop_loss") is None  # 互斥
        assert reg.begin("XRP-USDT-SWAP", "short", "orphan_stop_loss") is not None  # 方向独立
        h = reg.holder("XRP-USDT-SWAP", "long")
        assert h["owner"] == "conditional_order_manager" and h["token"] == tok
        assert reg.end(tok) is True and reg.end(tok) is False
        assert reg.has_inflight("XRP-USDT-SWAP", "long") is False
        clock.t += DEFAULT_SL_TTL_SEC + 1
        assert reg.has_inflight("XRP-USDT-SWAP", "short") is False  # TTL 兜底释放
        assert reg.snapshot()["stats"]["expired"] >= 1

    def test_abegin_waits_for_release_then_timeout(self):
        reg = SlInflightRegistry(clock=_Clock())
        held = reg.begin("SUI-USDT-SWAP", "short", "other")

        async def _scenario():
            other = reg.begin("ARB-USDT-SWAP", "long", "x")
            task = asyncio.create_task(reg.abegin("ARB-USDT-SWAP", "long", "y", wait_sec=1.0))
            await asyncio.sleep(0.12)
            assert not task.done()
            reg.end(other)
            got = await asyncio.wait_for(task, timeout=1.0)
            assert got
            reg.end(got)
            # 占用者不放 → 超时返回 None
            t0 = asyncio.get_event_loop().time()
            none_tok = await reg.abegin("SUI-USDT-SWAP", "short", "y", wait_sec=0.15)
            assert none_tok is None and asyncio.get_event_loop().time() - t0 >= 0.1

        asyncio.run(_scenario())
        reg.end(held)


# ════════════════════════════════════════════════════════════════════════
# 2-4. COM：在途登记 / r183 回放 / 孤儿单认领
# ════════════════════════════════════════════════════════════════════════

class _ComClient:
    """COM 所需的同步 okx_client 桩（ctVal=1、1 张=1 币；不触碰网络/磁盘）。"""

    def __init__(self, place_fn=None, positions=None):
        self.place_calls = []
        self.place_fn = place_fn
        self.positions = positions if positions is not None else [
            {"instId": "XRP-USDT-SWAP", "posSide": "long", "pos": "8"},
            {"instId": "SUI-USDT-SWAP", "posSide": "short", "pos": "8"},
        ]
        self.inflight_at_place = []

    def get_positions_checked(self):
        return list(self.positions)

    def get_instrument_info(self, symbol):
        return {"ctVal": "1", "minSz": "1"}

    def contracts_to_coins(self, symbol, q):
        return float(q)

    def validate_conditional_price(self, symbol, order_type, price, pos_side="", side=""):
        return price

    def place_order(self, **kwargs):
        self.place_calls.append(kwargs)
        self.inflight_at_place.append(
            get_sl_inflight_registry().has_inflight(kwargs.get("symbol"), kwargs.get("pos_side", "")))
        if self.place_fn is not None:
            return self.place_fn(**kwargs)
        return {"sCode": "0", "algoId": "ALGO%d" % len(self.place_calls)}


async def _noop_async(*a, **k):
    return None


def _make_com(client, config=None):
    import os
    import tempfile
    import uuid
    from core.conditional_order_manager import ConditionalOrderManager
    com = ConditionalOrderManager(config or {}, client, None)
    # 隔离真实 data/conditional_orders.json：不读遗留状态、不写盘（仅保留测试内 _active_orders）
    com._orders_file = os.path.join(tempfile.gettempdir(), "r187_test_cond_%s.json" % uuid.uuid4().hex[:10])
    com._active_orders = {}
    com._pending_orders = {}
    com._failed_orders = {}
    com._save_active_orders = lambda *a, **k: None
    com._validate_placement_async = _noop_async     # 不派生后台校验任务
    return com


class TestComSharedSlLock:
    def test_r183_replay_slow_engine_sl_blocks_orphan_duplicate(self):
        """r183 17:55 回放：引擎 SL 慢响应 4.4s 期间，孤儿路径必须等待同锁并见到已登记 SL，不重复提交。"""
        gate = threading.Event()
        entered = threading.Event()

        def place_fn(**kw):
            if str(kw.get("clOrdId", "")).startswith("ORPHAN"):
                return {"sCode": "0", "algoId": "ORPHAN-SL-1"}
            entered.set()
            gate.wait(timeout=5.0)
            return {"sCode": "0", "algoId": "ENG-SL-1"}

        client = _ComClient(place_fn=place_fn)
        com = _make_com(client)
        reg = get_sl_inflight_registry()

        async def _scenario():
            engine_task = asyncio.create_task(
                com.place_stop_loss("XRP-USDT-SWAP", "long", 8.0, 0.7187, 2, is_new_position=True))
            await asyncio.to_thread(entered.wait, 5.0)
            # 引擎 SL 已进入慢 REST（在途登记 True）但尚未写入 _active_orders = r183 现场
            assert reg.has_inflight("XRP-USDT-SWAP", "long") is True
            assert com._active_orders == {}
            orphan_task = asyncio.create_task(
                com.place_orphan_stop_loss("XRP-USDT-SWAP", "long", 8.0, 0.7292, 2,
                                           stop_client_id="ORPHANabc123", is_new_position=True))
            await asyncio.sleep(0.12)
            assert not orphan_task.done()      # 孤儿路径等 sl 锁，而不是并发直挂
            gate.set()
            eng_oid, orphan_oid = await asyncio.gather(engine_task, orphan_task)
            return eng_oid, orphan_oid

        eng_oid, orphan_oid = asyncio.run(_scenario())
        assert eng_oid == "ENG-SL-1"
        assert orphan_oid == "ENG-SL-1"                 # 复用已登记引擎 SL，不新挂
        assert len(client.place_calls) == 1             # 只 1 张 SL（无 ORPHAN 重复单）
        assert client.place_calls[0]["clOrdId"].startswith("stoploss")
        assert reg.has_inflight("XRP-USDT-SWAP", "long") is False

    def test_place_stop_loss_registers_inflight_and_honors_stop_client_id(self):
        client = _ComClient()
        com = _make_com(client)

        async def _scenario():
            oid = await com.place_stop_loss("XRP-USDT-SWAP", "long", 8.0, 0.7187, 2,
                                            is_new_position=True, stop_client_id="ORPHANcustom01")
            return oid

        oid = asyncio.run(_scenario())
        assert oid == "ALGO1"
        assert client.place_calls[0]["clOrdId"] == "ORPHANcustom01"
        assert client.inflight_at_place == [True]       # 提交瞬间处于共享在途登记内
        assert get_sl_inflight_registry().has_inflight("XRP-USDT-SWAP", "long") is False
        assert com.has_active_stop_loss("XRP-USDT-SWAP", "long") is True

    def test_orphan_stop_loss_via_com_is_claimed_by_foreign_scope(self):
        client = _ComClient()
        com = _make_com(client)

        async def _scenario():
            return await com.place_orphan_stop_loss("SUI-USDT-SWAP", "short", 8.0, 2.5, 2,
                                                    stop_client_id="ORPHANsui0001", is_new_position=True)

        oid = asyncio.run(_scenario())
        assert oid == "ALGO1"
        assert client.place_calls[0]["clOrdId"] == "ORPHANsui0001"
        assert com._active_orders[oid]["type"] == "stop_loss"
        assert com._active_orders[oid]["side"] == "short"
        # 登记前：ORPHAN 前缀不被 ForeignAlgoScope 认领（#205 现场）；登记后按 algoId 认领
        orphan_order = {"algoId": "ALGO1", "algoClOrdId": "ORPHANsui0001", "instId": "SUI-USDT-SWAP"}
        unregistered = ForeignAlgoScope({}, lambda: {})
        assert unregistered.own_only([dict(orphan_order)], quiet=True) == []
        registered = ForeignAlgoScope({}, lambda: com._active_orders)
        assert len(registered.own_only([dict(orphan_order)], quiet=True)) == 1
        assert registered.skipped == 0

    def test_place_orphan_stop_loss_skips_when_active_or_protected(self):
        client = _ComClient()
        com = _make_com(client)
        com._active_orders["ENG-X"] = {"symbol": "XRP-USDT-SWAP", "side": "long", "type": "stop_loss",
                                       "price": 0.70, "quantity": 8.0}

        async def _scenario():
            existing = await com.place_orphan_stop_loss("XRP-USDT-SWAP", "long", 8.0, 0.7292, 2,
                                                        stop_client_id="ORPHANdup", is_new_position=True)
            return existing

        assert asyncio.run(_scenario()) == "ENG-X"
        assert client.place_calls == []                  # 已有在挂 SL：不新挂
        # 手动白名单仓：不触碰
        client2 = _ComClient()
        com2 = _make_com(client2)
        set_protected_symbols({"ARB-USDT-SWAP"})
        assert asyncio.run(com2.place_orphan_stop_loss("ARB-USDT-SWAP", "long", 8.0, 2.0, 2,
                                                       stop_client_id="ORPHANprot", is_new_position=True)) is None
        assert client2.place_calls == []

    def test_has_active_stop_loss_covers_types_and_registry(self):
        com = _make_com(_ComClient())
        assert com.has_active_stop_loss("XRP-USDT-SWAP", "long") is False
        com._active_orders["A1"] = {"symbol": "XRP-USDT-SWAP", "side": "long", "type": "move_stop"}
        com._active_orders["A2"] = {"symbol": "XRP-USDT-SWAP", "side": "long", "type": "take_profit"}
        assert com.has_active_stop_loss("XRP-USDT-SWAP", "long") is True     # move_stop 算保护
        assert com.has_active_stop_loss("XRP-USDT-SWAP", "short") is False  # 方向敏感
        tok = get_sl_inflight_registry().begin("SUI-USDT-SWAP", "short", "conditional_order_manager")
        try:
            assert com.has_active_stop_loss("SUI-USDT-SWAP", "short") is True  # 在途登记亦算
        finally:
            get_sl_inflight_registry().end(tok)


# ════════════════════════════════════════════════════════════════════════
# 5. 孤儿 mixin：本地守卫 / COM 委托 / 直连兜底 / 提交前复检
# ════════════════════════════════════════════════════════════════════════

class _OrphanClient:
    def __init__(self, existing=None, history=None, place_fn=None):
        self.existing = existing if existing is not None else {"conditional": [], "trigger": []}
        self.history = history if history is not None else []
        self.place_fn = place_fn
        self.place_calls = []
        self.algo_queries = 0

    def get_algo_orders(self, symbol, ord_type="conditional"):
        self.algo_queries += 1
        return self.existing.get(ord_type)

    def get_algo_order_history(self, symbol=None, ord_type=None, state=None):
        return list(self.history)

    async def get_ticker_async(self, symbol):
        return {"last": "0.72"}

    def contracts_to_coins(self, symbol, q):
        return float(q)

    def place_order(self, **kwargs):
        self.place_calls.append(kwargs)
        if self.place_fn is not None:
            return self.place_fn(**kwargs)
        return {"sCode": "0", "algoId": "ORPHAN-OID-1"}


def _pos(symbol="XRP-USDT-SWAP", side="long", qty=8.0, leverage=2):
    return SimpleNamespace(symbol=symbol, side=side, quantity=qty, leverage=leverage,
                           avg_cost=0.70, mark_price=0.72)


def _make_ac(client, com=None):
    from risk.adaptive_controller import AdaptiveController
    ac = object.__new__(AdaptiveController)
    ac.config = {"execution": {"orphan_stop_loss_enabled": True, "orphan_stop_loss_pct": 0.03}}
    ac.okx_client = client
    ac._alerts = []
    ac._alert_cooldown = {}
    if com is not None:
        ac._conditional_order_manager = com
    return ac


class TestOrphanMixinGuard:
    def test_skips_when_registry_inflight(self):
        client = _OrphanClient()
        ac = _make_ac(client)
        tok = get_sl_inflight_registry().begin("XRP-USDT-SWAP", "long", "conditional_order_manager")
        try:
            asyncio.run(ac._place_orphan_stop_loss(_pos(), position_token="tok1"))
        finally:
            get_sl_inflight_registry().end(tok)
        assert client.place_calls == [] and client.algo_queries == 0  # 入口即跳过，连查询都省

    def test_skips_when_com_reports_active(self):
        client = _OrphanClient()
        com = SimpleNamespace(has_active_stop_loss=lambda s, sd: True,
                              place_orphan_stop_loss=_noop_async)
        calls = []

        async def _place(*a, **k):
            calls.append((a, k))
            return "SHOULD-NOT"

        com.place_orphan_stop_loss = _place
        ac = _make_ac(client, com=com)
        asyncio.run(ac._place_orphan_stop_loss(_pos(), position_token="tok2"))
        assert calls == [] and client.place_calls == [] and client.algo_queries == 0

    def test_delegates_to_com_when_available(self):
        client = _OrphanClient()
        rec = {}

        class _Com:
            def has_active_stop_loss(self, s, sd):
                return False

            async def place_orphan_stop_loss(self, symbol, side, quantity, trigger_price, leverage,
                                             stop_client_id=None, is_new_position=True):
                rec.update(symbol=symbol, side=side, quantity=quantity, trigger_price=trigger_price,
                           leverage=leverage, stop_client_id=stop_client_id, is_new_position=is_new_position)
                return "COM-OID-9"

        ac = _make_ac(client, com=_Com())
        pos = _pos()
        asyncio.run(ac._place_orphan_stop_loss(pos, position_token="tok3"))
        assert client.place_calls == []                 # 不再直连交易所
        assert rec["symbol"] == "XRP-USDT-SWAP" and rec["side"] == "long"
        assert rec["quantity"] == 8.0 and rec["leverage"] == 2 and rec["is_new_position"] is True
        assert rec["trigger_price"] == pytest.approx(0.72 * (1 - 0.03))
        assert rec["stop_client_id"] == ac._orphan_stop_client_id("XRP-USDT-SWAP", "long", "tok3")

    def test_fallback_direct_path_uses_shared_inflight_registry(self):
        reg = get_sl_inflight_registry()
        seen = {}

        def place_fn(**kw):
            seen["inflight"] = reg.has_inflight(kw["symbol"], kw["pos_side"])
            return {"sCode": "0", "algoId": "A1"}

        client = _OrphanClient(place_fn=place_fn)
        ac = _make_ac(client)  # 无 COM（旧装配/单测）
        asyncio.run(ac._place_orphan_stop_loss(_pos(), position_token="tok4"))
        assert len(client.place_calls) == 1
        kw = client.place_calls[0]
        assert kw["clOrdId"].startswith("ORPHAN") and kw["order_type"] == "conditional"
        assert kw["reduce_only"] is True and kw["pos_side"] == "long"
        assert seen["inflight"] is True                  # 提交瞬间在共享在途登记内
        assert reg.has_inflight("XRP-USDT-SWAP", "long") is False  # 结束即释放

    def test_submit_time_recheck_blocks_when_claimed_midway(self):
        reg = get_sl_inflight_registry()
        client = _OrphanClient()
        orig_history = client.get_algo_order_history
        tok_holder = {}

        def history(**kw):
            # 模拟查询后、提交前另一路径（COM/兜底）开始挂 SL
            tok_holder["tok"] = reg.begin("XRP-USDT-SWAP", "long", "conditional_order_manager")
            return orig_history(**kw)

        client.get_algo_order_history = history
        ac = _make_ac(client)
        try:
            asyncio.run(ac._place_orphan_stop_loss(_pos(), position_token="tok5"))
        finally:
            reg.end(tok_holder.get("tok"))
        assert client.place_calls == []                  # 提交前复检拦下，避免重复挂

    def test_protected_symbol_never_touched(self):
        client = _OrphanClient()
        ac = _make_ac(client)
        set_protected_symbols({"XRP-USDT-SWAP"})
        asyncio.run(ac._place_orphan_stop_loss(_pos(), position_token="tok6"))
        assert client.place_calls == []   # 提交前 is_protected_symbol 拦截：手动仓不挂单

    def test_manage_orphan_risk_skips_when_com_sl_or_inflight(self):
        from execution.order_executor._signal_handling import SignalHandlingMixin
        pos = _pos()
        fake = SimpleNamespace(
            config={"execution": {"orphan_stop_loss_enabled": True}},
            _conditional_manager=SimpleNamespace(has_active_stop_loss=lambda s, sd: True),
        )
        asyncio.run(SignalHandlingMixin._manage_orphan_risk(fake, "XRP-USDT-SWAP", pos))
        assert not hasattr(fake, "_orphan_entry_prices")  # 已有 COM 保护：直接返回不重复处置
        fake2 = SimpleNamespace(config={"execution": {"orphan_stop_loss_enabled": True}})
        tok = get_sl_inflight_registry().begin("XRP-USDT-SWAP", "long", "conditional_order_manager")
        try:
            asyncio.run(SignalHandlingMixin._manage_orphan_risk(fake2, "XRP-USDT-SWAP", pos))
        finally:
            get_sl_inflight_registry().end(tok)
        assert not hasattr(fake2, "_orphan_entry_prices")


# ════════════════════════════════════════════════════════════════════════
# 6. 接线与源码门禁
# ════════════════════════════════════════════════════════════════════════

class TestWiringSourceGates:
    def test_setter_and_config_builder_wiring(self):
        from risk.adaptive_controller import AdaptiveController
        ac = object.__new__(AdaptiveController)
        sentinel = object()
        ac.set_conditional_order_manager(sentinel)
        assert ac._conditional_order_manager is sentinel
        cb = (ROOT / "orchestration" / "scheduler" / "_config_builder.py").read_text(encoding="utf-8")
        assert "self.adaptive_controller.set_conditional_order_manager(self.conditional_order_manager)" in cb
        orphan_src = (ROOT / "risk" / "_adaptive_orphan_positions.py").read_text(encoding="utf-8")
        assert "get_sl_inflight_registry().has_inflight(symbol, side)" in orphan_src
        assert "com.place_orphan_stop_loss(" in orphan_src
        assert orphan_src.count("_orphan_sl_protected_locally(") >= 3
        com_src = (ROOT / "core" / "conditional_order_manager.py").read_text(encoding="utf-8")
        assert "await _sl_registry.abegin(symbol, side, \"conditional_order_manager\"" in com_src
        assert "def place_orphan_stop_loss(" in com_src and "def has_active_stop_loss(" in com_src
        assert "clordid = stop_client_id or self._gen_algo_cl_ord_id(" in com_src
        sh_src = (ROOT / "execution" / "order_executor" / "_signal_handling.py").read_text(encoding="utf-8")
        assert "has_active_stop_loss(symbol, getattr(position, \"side\", \"\"))" in sh_src
        conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
        assert "get_sl_inflight_registry().clear()" in conftest
