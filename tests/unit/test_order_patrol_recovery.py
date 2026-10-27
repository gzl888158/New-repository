import asyncio
import concurrent.futures
import threading
import time

import pytest

import execution.order_persistence as order_persistence
from execution.order_persistence import OrderPatrolService, OrderStore, TradingGate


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
