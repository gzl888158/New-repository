"""#142：拒单落 reject_reason——orders.db 不再只存 order_data、拒因无法归因。

拒因其实已在 `_reject_order_async` 的 `status` 参数里（rejected_by_cost/agent/auditor/
duplicate_intent/delayed_by_agent），只是从未落库。修法：orders 表加 reject_reason 列，
`_persist_order_rejected` 写它，`_reject_order_async` 把 status 传下去。

改前必红：reject_reason 不在 _ORDER_COLUMNS ⇒ transition_status 的 extra_fields 跳过它 ⇒
落库无该列/该值。
"""
import pytest

from execution.order_persistence import OrderStore, PersistedOrderStatus


@pytest.fixture
def store(tmp_path):
    return OrderStore(str(tmp_path / "orders.db"))


def _make_order(store):
    tid = store.create_order({"symbol": "ETH-USDT-SWAP", "side": "short",
                              "strategy": "grid", "quantity": 0.009})
    return tid


def test_reject_reason_is_persisted(store):
    tid = _make_order(store)
    ok = store.transition_status(tid, PersistedOrderStatus.REJECTED,
                                 reject_reason="rejected_by_cost")
    assert ok is True
    row = store._conn.execute(
        "SELECT reject_reason FROM orders WHERE trace_id=:t", {"t": tid}).fetchone()
    assert row["reject_reason"] == "rejected_by_cost"


def test_reject_reason_column_exists(store):
    cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(orders)").fetchall()}
    assert "reject_reason" in cols
