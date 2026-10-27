import pytest

from execution.order_executor import OrderExecutor, OrderStatus
from execution.order_persistence import OrderStore, PersistedOrderStatus


class _Queue:
    def __init__(self):
        self.updated = []

    async def update_order_status(self, order_id, status):
        self.updated.append((order_id, status))


class _Lifecycle:
    def __init__(self):
        self.updated = []

    async def update_status(self, order_id, status):
        self.updated.append((order_id, status))


@pytest.mark.asyncio
async def test_rejected_order_marks_queue_lifecycle_and_persistence_terminal(tmp_path):
    store = OrderStore(str(tmp_path / "orders.db"))
    order_data = {"trace_id": "trace-rejected", "symbol": "ARB-USDT-SWAP"}
    store.create_order(order_data)

    executor = object.__new__(OrderExecutor)
    executor._order_queue = _Queue()
    executor._order_store = store
    executor._lifecycle_manager = _Lifecycle()

    try:
        await executor._reject_order_async("order-1", order_data, status="failed")

        assert executor._order_queue.updated == [("order-1", "failed")]
        assert executor._lifecycle_manager.updated == [("order-1", OrderStatus.FAILED)]
        assert store.get("trace-rejected")["status"] == PersistedOrderStatus.REJECTED.value
    finally:
        store.close()
