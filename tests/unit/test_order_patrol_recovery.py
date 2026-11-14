import asyncio
import ast
import concurrent.futures
import inspect
import threading
import time

import pytest

import execution.order_persistence as order_persistence
from execution.order_persistence import (
    OrderPatrolService,
    OrderStartupSynchronizer,
    OrderStore,
    TradingGate,
)


class _Store:
    def __init__(self, open_orders=None):
        self.open_orders = open_orders or []
        self.transitions = []

    def get_open_orders(self):
        return list(self.open_orders)

    def transition_status(self, trace_id, status, **kwargs):
        self.transitions.append((trace_id, status, kwargs))
        for order in self.open_orders:
            if order.get("trace_id") == trace_id:
                order["status"] = status.value
        return True


@pytest.mark.asyncio
async def test_patrol_reopens_gate_after_consecutive_clean_reconciliations(monkeypatch):
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    gate = TradingGate()
    gate.close("patrol_api_failed")
    service = OrderPatrolService(_Store(), gate, object())

    await service._patrol_once()
    assert gate.is_blocked()

    await service._patrol_once()
    assert gate.is_open()


@pytest.mark.asyncio
async def test_patrol_reopens_after_reconciliation_exception_only_after_clean_patrols(monkeypatch):
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    gate = TradingGate()
    gate.close("patrol_reconciliation_failed")
    service = OrderPatrolService(_Store(), gate, object())

    await service._patrol_once()
    assert gate.is_blocked()

    await service._patrol_once()
    assert gate.is_open()


@pytest.mark.asyncio
async def test_patrol_does_not_reopen_gate_closed_by_startup_sync(monkeypatch):
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    gate = TradingGate()
    gate.close("order_api_failed")
    service = OrderPatrolService(_Store(), gate, object())

    for _ in range(3):
        await service._patrol_once()

    assert gate.is_blocked()
    assert gate.get_state()["reason"] == "order_api_failed"


def _init_order(age_seconds: float) -> dict:
    return {
        "trace_id": "t-init",
        "exchange_order_id": None,
        "cl_ord_id": None,
        "status": "init",
        "symbol": "SUI-USDT-SWAP",
        "create_time": time.time() - age_seconds,
    }


@pytest.mark.asyncio
async def test_patrol_terminalizes_stale_init_residue_and_reopens_dirty_gate(monkeypatch):
    """启动同步把超期 INIT 残留判成 dirty 后，巡检必须能自愈并重新开闸。"""
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    store = _Store([_init_order(order_persistence.INIT_RESIDUE_GRACE_SECONDS + 100)])
    gate = TradingGate()
    gate.close("dirty_orders")
    service = OrderPatrolService(store, gate, object())

    await service._patrol_once()
    assert store.transitions and store.transitions[0][1] == order_persistence.PersistedOrderStatus.REJECTED
    assert store.open_orders[0]["status"] == "rejected"
    assert gate.is_blocked()

    await service._patrol_once()
    assert gate.is_open()


@pytest.mark.asyncio
async def test_patrol_keeps_gate_closed_while_init_order_is_in_flight(monkeypatch):
    """宽限期内的 INIT 单仍在途：不能算干净巡检，闸门不许提前打开。"""
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    store = _Store([_init_order(order_persistence.INIT_RESIDUE_GRACE_SECONDS - 240)])
    gate = TradingGate()
    gate.close("dirty_orders")
    service = OrderPatrolService(store, gate, object())

    for _ in range(5):
        await service._patrol_once()

    assert store.transitions == []
    assert gate.is_blocked()


@pytest.mark.asyncio
async def test_patrol_refuses_to_kill_init_order_the_exchange_still_has(monkeypatch):
    """发单响应丢失但交易所已受理：按 clOrdId 能对上就不许判死，保持关闸。"""
    monkeypatch.setattr(
        "execution.order_persistence.fetch_open_orders",
        lambda _: [{"ordId": "o9", "clOrdId": "cid-1", "state": "live"}],
    )
    order = _init_order(order_persistence.INIT_RESIDUE_GRACE_SECONDS + 100)
    order["cl_ord_id"] = "cid-1"
    store = _Store([order])
    gate = TradingGate()
    gate.close("dirty_orders")
    service = OrderPatrolService(store, gate, object())

    await service._patrol_once()

    assert store.transitions == []
    assert store.open_orders[0]["status"] == "init"
    assert gate.is_blocked()
    assert gate.get_state()["reason"] == "patrol_mismatch"


@pytest.mark.asyncio
async def test_patrol_repairs_exchange_status_before_reopening(monkeypatch):
    monkeypatch.setattr(
        "execution.order_persistence.fetch_open_orders",
        lambda _: [{"ordId": "o1", "state": "filled", "accFillSz": "2"}],
    )
    store = _Store([{
        "trace_id": "t1",
        "exchange_order_id": "o1",
        "status": "pending",
        "symbol": "BTC-USDT-SWAP",
    }])
    gate = TradingGate()
    gate.close("patrol_mismatch")
    service = OrderPatrolService(store, gate, object())

    await service._patrol_once()

    assert store.open_orders[0]["status"] == "filled"
    assert len(store.transitions) == 1
    assert gate.is_blocked()

    await service._patrol_once()
    assert gate.is_open()


@pytest.mark.asyncio
async def test_patrol_does_not_reopen_when_local_transition_is_refused(monkeypatch):
    monkeypatch.setattr(
        "execution.order_persistence.fetch_open_orders",
        lambda _: [{"ordId": "o1", "state": "filled", "accFillSz": "2"}],
    )
    store = _Store([{
        "trace_id": "t1",
        "exchange_order_id": "o1",
        "status": "pending",
        "symbol": "BTC-USDT-SWAP",
    }])
    store.transition_status = lambda *_args, **_kwargs: False
    gate = TradingGate()
    gate.close("patrol_mismatch")
    service = OrderPatrolService(store, gate, object())

    await service._patrol_once()
    await service._patrol_once()

    assert gate.is_blocked()
    assert gate.get_state()["reason"] == "patrol_mismatch"


@pytest.mark.asyncio
async def test_patrol_keeps_gate_closed_for_unresolved_orders(monkeypatch):
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    store = _Store([{
        "trace_id": "t1",
        "exchange_order_id": "o1",
        "status": "pending",
        "symbol": "BTC-USDT-SWAP",
    }])
    gate = TradingGate()
    gate.close("patrol_mismatch")
    service = OrderPatrolService(store, gate, object())

    await service._patrol_once()
    await service._patrol_once()

    assert gate.is_blocked()
    assert gate.get_state()["reason"] == "patrol_mismatch"


@pytest.mark.asyncio
async def test_patrol_io_isolated_from_saturated_default_executor(monkeypatch):
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    loop = asyncio.get_running_loop()
    previous_executor = loop._default_executor or concurrent.futures.ThreadPoolExecutor(
        max_workers=1
    )
    loop.set_default_executor(previous_executor)
    blocked_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    started = threading.Event()
    release = threading.Event()
    blocked_executor.submit(lambda: (started.set(), release.wait()))
    assert started.wait(timeout=1)
    loop.set_default_executor(blocked_executor)

    gate = TradingGate()
    gate.close("patrol_api_failed")
    service = OrderPatrolService(_Store(), gate, object())
    service._exchange_api_timeout = 0.2
    service._db_io_timeout = 0.2

    try:
        await service._patrol_once()
        await service._patrol_once()
        assert gate.is_open()
    finally:
        release.set()
        loop.set_default_executor(previous_executor)
        blocked_executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_patrol_database_io_isolated_from_blocked_network_workers():
    release = threading.Event()
    started = [threading.Event(), threading.Event()]
    network_futures = [
        order_persistence._ORDER_PATROL_NETWORK_EXECUTOR.submit(
            lambda event=event: (event.set(), release.wait())
        )
        for event in started
    ]
    assert all(event.wait(timeout=1) for event in started)

    service = OrderPatrolService(_Store(), TradingGate(), object())
    try:
        result = await service._run_patrol_io(
            "order_store.get_open_orders",
            lambda: [],
            executor=order_persistence._ORDER_PATROL_DB_EXECUTOR,
            timeout=0.2,
        )
        assert result == []
    finally:
        release.set()
        for future in network_futures:
            future.result(timeout=1)


def test_order_store_reports_when_open_order_query_waits_on_its_lock(tmp_path):
    store = OrderStore(str(tmp_path / "orders.db"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        store._lock.acquire()
        future = executor.submit(store.get_open_orders)
        try:
            deadline = time.monotonic() + 1
            diagnostics = store.get_open_orders_diagnostics()
            while not diagnostics and time.monotonic() < deadline:
                time.sleep(0.001)
                diagnostics = store.get_open_orders_diagnostics()
            assert diagnostics
            assert diagnostics[0]["stage"] == "waiting_for_store_lock"
            time.sleep(0.02)
        finally:
            store._lock.release()
        assert future.result(timeout=1) == []
        diagnostics = store.get_open_orders_diagnostics()
        assert diagnostics[0]["stage"] == "completed"
        assert diagnostics[0]["lock_wait_seconds"] >= 0.01
        assert diagnostics[0]["sqlite_query_seconds"] >= 0
    store.close()


class _SyncStore(_Store):
    """启动同步需要的 store 接口（完整性校验 + 备份 + 快照补录）。"""

    def integrity_check(self):
        return True, "ok"

    def backup(self):
        return "data/backups/test.db"

    def _upsert(self, order):
        self.open_orders.append(order)

    def set_exchange_order_id(self, trace_id, exchange_order_id):
        self.open_orders.append({"set_exchange_order_id": (trace_id, exchange_order_id)})


@pytest.mark.asyncio
async def test_startup_sync_terminalizes_stale_init_residue_and_opens_gate(monkeypatch):
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    store = _SyncStore([_init_order(order_persistence.INIT_RESIDUE_GRACE_SECONDS + 100)])
    gate = TradingGate()
    service = OrderStartupSynchronizer(store, gate, object())

    result = await service.run()

    assert result["ok"] is True and result["dirty"] == []
    assert store.open_orders[0]["status"] == "rejected"
    assert gate.is_open()


@pytest.mark.asyncio
async def test_startup_sync_keeps_young_init_order_dirty_and_gate_closed(monkeypatch):
    """在途单不可判死：启动同步仍关闸，但巡检会在宽限期后接手（见上面的自愈用例）。"""
    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", lambda _: [])
    store = _SyncStore([_init_order(order_persistence.INIT_RESIDUE_GRACE_SECONDS - 240)])
    gate = TradingGate()
    service = OrderStartupSynchronizer(store, gate, object())

    result = await service.run()

    assert result["ok"] is False
    assert [d["reason"] for d in result["dirty"]] == ["unresolved_open_order"]
    assert store.transitions == []
    assert gate.get_state()["reason"] == "dirty_orders"


def _find_if_containing(stmts, needle):
    """在语句列表里递归找出 test 中含 needle 的 If 节点。"""
    for st in stmts:
        if isinstance(st, ast.If) and needle in ast.dump(st.test):
            return st
        for field in ("body", "orelse"):
            found = _find_if_containing(getattr(st, field, []) or [], needle)
            if found is not None:
                return found
    return None


def test_scheduler_starts_patrol_even_when_startup_sync_fails():
    """脏订单关闸时必须有巡检接手，否则闸门永久关闭（实盘 2026-11-14 12:15 复现）。

    注册语句必须是 order_startup_synchronizer 块的直接子语句，不能挂在
    sync ok 的 else 分支里——ok=False 正是唯一需要自愈的情形。
    """
    import orchestration.scheduler._scheduler as scheduler_mod

    tree = ast.parse(inspect.getsource(scheduler_mod))
    start = next(n for n in ast.walk(tree)
                 if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == "start")
    outer = _find_if_containing(start.body, "order_startup_synchronizer")
    assert outer is not None, "scheduler.start 未包含启动同步块"

    patrol = _find_if_containing(outer.body, "order_patrol")
    assert patrol is not None, "巡检注册被移出启动同步块之外"
    assert patrol in outer.body, "巡检只在同步成功分支注册：dirty_orders 关闸后无人自愈"
    assert _find_if_containing(outer.orelse, "order_patrol") is None
