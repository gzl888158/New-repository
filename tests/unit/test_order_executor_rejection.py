import pytest

from execution.order_executor import OrderExecutor, OrderStatus
from execution.order_persistence import OrderStore, PersistedOrderStatus
from kernel.order_state_machine import OrderStateMachine


class _Queue:
    def __init__(self):
        self.updated = []

    async def update_order_status(self, order_id, status):
        self.updated.append((order_id, status))

    async def increment_order_attempts(self, order_id):
        self.updated.append((order_id, "attempts"))


class _Lifecycle:
    """按真实状态机裁决迁移：非法迁移不落下状态，只记到 rejected 里。

    实盘 2026-11-14 的 `Illegal order state transition rejected: ORD00000050
    validation -> filled` 就是这条路径产生的——伪 filled 迁移被拒后订单永远停在
    validation（非终态），既不进 _orders 的终态清理，也虚增 active_orders。
    """

    def __init__(self):
        self.updated = []
        self.rejected = []
        self._status = OrderStatus.QUEUED.value
        self._sm = OrderStateMachine()

    async def create_order(self, order_data):
        self.updated.append(("created", order_data.get("trace_id")))
        self._status = OrderStatus.QUEUED.value

    async def update_status(self, order_id, status, *args, **kwargs):
        self.updated.append((order_id, status))
        target = status.value if isinstance(status, OrderStatus) else str(status)
        if not self._sm.can_reach(self._status, target):
            self.rejected.append((order_id, self._status, target))
            return
        self._status = target

    @property
    def final_status(self):
        return self._status


class _Bucket:
    async def acquire(self):
        return True


def _prelude_host(store, cap_qty=None, blocked=False, breaker_open=True):
    """只装配 `_prelude` 真正用到的协作者，其余走 OrderExecutor 真实混入方法。"""
    executor = object.__new__(OrderExecutor)
    executor._token_bucket = _Bucket()
    executor._order_queue = _Queue()
    executor._lifecycle_manager = _Lifecycle()
    executor._order_store = store
    executor._trading_gate = None

    async def _breaker():
        return breaker_open

    async def _cap(symbol, pos_side, qty):
        return cap_qty

    executor._circuit_breaker_is_open = _breaker
    executor._cap_close_qty_to_exchange = _cap
    executor._is_symbol_blocked = lambda symbol, strategy_name="": blocked
    return executor


def _order_data(**kwargs):
    data = {
        "trace_id": "evt-test-0001",
        "order_id": "order-1",
        "symbol": "ETH-USDT-SWAP",
        "direction": "short",
        "price": 3000.0,
        "quantity": 0.05,
        "leverage": 3,
        "strategy_name": "donchian",
        "signal_type": "donchian_breakout_exit",
        "reduce_only": True,
        "pos_side": "long",
    }
    data.update(kwargs)
    return data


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


@pytest.mark.asyncio
async def test_prelude_close_qty_zero_terminalizes_persisted_order(tmp_path, monkeypatch):
    """平仓被裁到 0 时若只改内存状态，orders.db 会永久停在 INIT → dirty_orders 关闸（实盘 2026-11-14 12:07）。"""
    monkeypatch.chdir(tmp_path)  # close_reject_events.jsonl 相对 data/ 落 tmp，不写实盘 data/
    store = OrderStore(str(tmp_path / "orders.db"))
    executor = _prelude_host(store, cap_qty=0.0)
    try:
        assert await executor._prelude(_order_data()) is None
        assert store.get("evt-test-0001")["status"] == PersistedOrderStatus.REJECTED.value
        assert executor._order_queue.updated == [("order-1", "cancelled")]
        # 从未提交交易所的平仓不是成交：终态必须是 cancelled，且迁移必须被状态机接受
        lifecycle = executor._lifecycle_manager
        assert lifecycle.rejected == [], f"非法状态迁移被拒会留下非终态幽灵: {lifecycle.rejected}"
        assert lifecycle.final_status == OrderStatus.CANCELLED.value
    finally:
        store.close()


@pytest.mark.asyncio
async def test_prelude_symbol_backoff_terminalizes_persisted_order(tmp_path):
    store = OrderStore(str(tmp_path / "orders.db"))
    executor = _prelude_host(store, blocked=True)
    try:
        order_data = _order_data(signal_type="entry_long", reduce_only=False, pos_side="", direction="long")
        assert await executor._prelude(order_data) is None
        assert store.get("evt-test-0001")["status"] == PersistedOrderStatus.REJECTED.value
        assert executor._order_queue.updated == [("order-1", "failed")]
        assert executor._lifecycle_manager.rejected == []
        assert executor._lifecycle_manager.final_status == OrderStatus.FAILED.value
    finally:
        store.close()


@pytest.mark.asyncio
async def test_prelude_keeps_order_open_when_it_passes(tmp_path):
    """反向锚点：正常放行不得被误标终态，否则丢单。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    executor = _prelude_host(store, cap_qty=0.05)
    try:
        fields = await executor._prelude(_order_data())
        assert fields is not None and fields["quantity"] == 0.05
        await executor.drain_persist_chains()  # r152/L3：INIT 先入队、异步落盘
        assert store.get("evt-test-0001")["status"] == PersistedOrderStatus.INIT.value
    finally:
        store.close()
