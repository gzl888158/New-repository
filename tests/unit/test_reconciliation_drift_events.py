"""P1-6: 对账漂移事件化测试（孤儿持仓清理 → RISK_EVENT[reconciliation_drift]）。"""

import asyncio

from execution.order_executor._position_eviction import PositionEvictionMixin
from kernel.domain_events import EventType
from kernel.unified_layer import Event


class _FakeStorage:
    def __init__(self, records):
        self.records = records
        self.updates = []

    def get_trade_records_by_status(self, status, limit=100):
        return [r for r in self.records if r.get("status") == status][:limit]

    def update_trade_record(self, record_id, fields):
        self.updates.append((record_id, dict(fields)))


class _FakeBus:
    def __init__(self):
        self.events = []

    def publish_sync(self, event):
        self.events.append(event)


class _Harness(PositionEvictionMixin):
    def __init__(self, records, journal_positions=None):
        self._stop_pending = set()
        self._position_cleanup_callbacks = []
        self.sqlite_storage = _FakeStorage(records)
        self._stop_managers = {}
        self._position_strategy_map = {"BTC-USDT-SWAP": "trend"}
        self._position_entry_time = {"BTC-USDT-SWAP": 123.0}
        self._trade_journal = type("J", (), {"_open_positions": journal_positions or {}})()
        self._event_bus = _FakeBus()

    def _publish_event(self, event_type, data):
        if self._event_bus is not None:
            self._event_bus.publish_sync(Event(event_type, data))


def _run(harness, symbol="BTC-USDT-SWAP", strategy="trend"):
    asyncio.run(harness._cleanup_orphaned_position(symbol, strategy))


def test_orphan_cleanup_publishes_reconciliation_drift():
    records = [
        {"id": "r1", "symbol": "BTC-USDT-SWAP", "strategy_name": "trend", "status": "open"},
        {"id": "r2", "symbol": "BTC-USDT-SWAP", "strategy_name": "trend", "status": "open"},
        {"id": "r3", "symbol": "ETH-USDT-SWAP", "strategy_name": "trend", "status": "open"},
    ]
    h = _Harness(records, journal_positions={"BTC-USDT-SWAP": {"side": "long"}})
    _run(h)

    assert [u[0] for u in h.sqlite_storage.updates] == ["r1", "r2"]
    assert all(u[1]["exit_reason"] == "orphaned_cleanup" for u in h.sqlite_storage.updates)
    assert "BTC-USDT-SWAP" not in h._trade_journal._open_positions

    assert len(h._event_bus.events) == 1
    evt = h._event_bus.events[0]
    assert evt.event_type == EventType.RISK_EVENT
    assert evt.data["risk_type"] == "reconciliation_drift"
    assert evt.data["source"] == "position_orphan_cleanup"
    assert evt.data["symbol"] == "BTC-USDT-SWAP"
    assert evt.data["strategy"] == "trend"
    assert evt.data["cleaned_record_ids"] == ["r1", "r2"]
    assert evt.data["trade_journal_cleaned"] is True
    assert evt.data["exit_reason"] == "orphaned_cleanup"


def test_no_orphan_no_event():
    h = _Harness([
        {"id": "r9", "symbol": "ETH-USDT-SWAP", "strategy_name": "trend", "status": "open"},
    ])
    _run(h)

    assert h.sqlite_storage.updates == []
    assert h._event_bus.events == []


def test_journal_only_cleanup_still_emits_event():
    h = _Harness([], journal_positions={"BTC-USDT-SWAP": {"side": "long"}})
    _run(h)

    assert len(h._event_bus.events) == 1
    evt = h._event_bus.events[0]
    assert evt.event_type == EventType.RISK_EVENT
    assert evt.data["risk_type"] == "reconciliation_drift"
    assert evt.data["cleaned_record_ids"] == []
    assert evt.data["trade_journal_cleaned"] is True
