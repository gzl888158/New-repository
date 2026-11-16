"""#82 orders 表 cl_ord_id 落盘。

clOrdId 在 INIT 落盘之后才生成（Stage 1b），生成后不回填则 orders 行永远没有客户端
订单号：巡检 heal_init_residue 的「按 clOrdId 对齐交易所回执」这道闸（见
scripts/init_residue_guard.py 规则 B 的书面前提）在实盘上从未成立过，丢回执的在途真单
会被无条件写成 REJECTED，账本与交易所背离。
"""
import asyncio
import threading
import time
from unittest.mock import AsyncMock

from execution.order_executor import OrderExecutor
from execution.order_persistence import OrderStore
from execution.order_selfheal import OrderSelfHealMixin

_CLID = "okxqtgridETHUSDT1716000000000entr"


def _store(tmp_path) -> OrderStore:
    return OrderStore(str(tmp_path / "orders.db"))


def _host(store) -> OrderExecutor:
    ex = object.__new__(OrderExecutor)
    ex._order_store = store
    ex._idempotency_enabled = True
    ex._idempotency_prefix = "okxqt"
    ex._sent_clordids = {}
    ex._sent_clordids_lock = threading.Lock()
    ex._clordid_cache_ttl = 600.0
    ex._clordid_cache_max = 1000
    ex._stats_lock = threading.Lock()
    ex._execution_stats = {"duplicate_prevented": 0, "idempotency_hits": 0}
    ex._reject_order_async = AsyncMock()

    class _Guard:
        def is_duplicate(self, intent_key):
            return False

        def mark(self, intent_key):
            pass

    ex._order_intent_guard = _Guard()
    return ex


def _resolve(host, order_data):
    return asyncio.run(host._resolve_clordid(
        order_data, "grid", "ETH-USDT-SWAP", "buy", "entry", 1.0, "q-order-1"))


def test_resolve_clordid_backfills_the_init_row(tmp_path):
    """生成 clOrdId 后立即写库，且此时行仍是 INIT（尚未拿到交易所回执）。"""
    store = _store(tmp_path)
    try:
        trace_id = store.create_order({"symbol": "ETH-USDT-SWAP", "quantity": 1.0})
        order_data = {"trace_id": trace_id, "symbol": "ETH-USDT-SWAP"}
        should_return, clordid = _resolve(_host(store), order_data)
        assert should_return is False and clordid

        row = store.get_by_client_id(clordid)
        assert row is not None, "clOrdId 生成后未回填 orders.cl_ord_id"
        assert row["trace_id"] == trace_id
        assert row["status"] == "init"
        assert order_data["clOrdId"] == clordid
    finally:
        store.close()


def test_strategy_supplied_client_id_survives_resolve(tmp_path):
    """策略自带 clOrdId 时 INIT 已落盘，不得被重新生成的号覆盖。"""
    store = _store(tmp_path)
    try:
        trace_id = store.create_order({"symbol": "ETH-USDT-SWAP", "quantity": 1.0,
                                       "cl_ord_id": _CLID})
        order_data = {"trace_id": trace_id, "clOrdId": _CLID}
        should_return, clordid = _resolve(_host(store), order_data)
        assert (should_return, clordid) == (False, _CLID)
        assert store.get_by_client_id(_CLID)["trace_id"] == trace_id
    finally:
        store.close()


def test_client_id_write_error_keeps_order_flow(tmp_path):
    """落盘失败只降级记账，不能把一笔正常下单拦在提交前。"""
    class _BrokenStore:
        def set_cl_ord_id(self, trace_id, cl_ord_id):
            raise RuntimeError("database is locked")

    order_data = {"trace_id": "t-1", "symbol": "ETH-USDT-SWAP"}
    should_return, clordid = _resolve(_host(_BrokenStore()), order_data)
    assert should_return is False and clordid.startswith("okxqt")


def test_set_cl_ord_id_on_missing_trace_returns_false(tmp_path):
    store = _store(tmp_path)
    try:
        assert store.set_cl_ord_id("no-such-trace", _CLID) is False
    finally:
        store.close()


class _HealHost(OrderSelfHealMixin):
    def __init__(self, store):
        self.store = store
        self._db_io_timeout = 5.0

    async def _run_patrol_io(self, name, fn, *args, **kwargs):
        return fn(*args, **kwargs)


def _aged_init_row(store, cl_ord_id=None):
    trace_id = store.create_order({
        "symbol": "ETH-USDT-SWAP", "quantity": 1.0,
        "create_time": time.time() - 700,
    })
    if cl_ord_id:
        store.set_cl_ord_id(trace_id, cl_ord_id)
    return trace_id, store.get_open_orders()[0]


def test_residue_with_client_id_is_not_force_rejected(tmp_path):
    """交易所仍挂着同号订单 = 丢回执，不是残留：记不一致并保持关闸，绝不写终态。"""
    store = _store(tmp_path)
    try:
        _, lo = _aged_init_row(store, _CLID)
        mismatches = []
        handled = asyncio.run(_HealHost(store).heal_init_residue(
            lo, [{"ordId": "991227", "clOrdId": _CLID, "state": "live"}], mismatches))
        assert handled is True
        assert mismatches[0]["exchange_status"] == "live_but_local_init"
        assert store.get_open_orders()[0]["status"] == "init"
    finally:
        store.close()


def test_residue_without_client_id_is_force_rejected(tmp_path):
    """缺 cl_ord_id 时巡检只能盲判：这正是 #82 要把字段写上的原因。"""
    store = _store(tmp_path)
    try:
        _, lo = _aged_init_row(store)
        mismatches = []
        handled = asyncio.run(_HealHost(store).heal_init_residue(
            lo, [{"ordId": "991227", "clOrdId": _CLID, "state": "live"}], mismatches))
        assert (handled, mismatches) == (True, [])
        assert lo["cl_ord_id"] in (None, "")
        assert store.get_by_client_id(_CLID) is None
        row = store._conn.execute(
            "SELECT status FROM orders WHERE trace_id = :t", {"t": lo["trace_id"]}).fetchone()
        assert row["status"] == "rejected"
    finally:
        store.close()
