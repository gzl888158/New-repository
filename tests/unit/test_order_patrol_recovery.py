import pytest

from execution.order_persistence import OrderPatrolService, TradingGate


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
