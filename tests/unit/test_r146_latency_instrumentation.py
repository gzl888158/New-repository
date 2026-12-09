"""r146 / L8：订单生命周期分段延迟埋点红绿验证。

验收口径（_r133_b2_execution_chain.md §2.3 L8）：
- 生命周期每个阶段开头打单调时钟点，输出 latency_breakdown；
- 成功/拒绝都要带分段数据，落 order_attempts（trace 关联）；
- 纯观测：不得改变下单/拒绝行为。
"""
import json
import sqlite3
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from core.local_client import LocalOKXClient
from core.unified_layer import Event, EventType, LocalEventBus
from execution.order_attempt_tracker import (
    OrderAttemptTracker,
    build_rejected_payload,
    event_to_row,
)
from execution.order_executor import OrderExecutor
from execution.order_queue import OrderQueue

STAGES = ("queue_wait", "prelude", "pretrade", "risk", "post_risk", "submit")


def _config():
    return {
        "execution": {
            "rate_limit": {"rest_requests_per_second": 10},
            "retry_attempts": 0,
            "slippage_tolerance": 0.01,
            "idempotency_enabled": False,
            "dead_letter_persistence": {"enabled": False},
        },
        "trading": {"total_capital": 100000.0, "taker_fee_rate": 0.0005,
                    "max_concurrent_positions": 12},
        "adaptive_tp_sl": {"enabled": False},
    }


def _executor():
    config = _config()
    client = LocalOKXClient({"symbols": ["BTC-USDT-SWAP"], "seed": 1}, seed=1)
    ex = OrderExecutor(config, client, MagicMock(), MagicMock())
    ex.set_order_queue(OrderQueue(config))
    return ex, client


def _order(trace_id="trc_r146", quantity=0.01):
    return {
        "symbol": "BTC-USDT-SWAP",
        "direction": "long",
        "side": "buy",
        "price": 30000.0,
        "quantity": quantity,
        "leverage": 10,
        "strategy_name": "grid",
        "signal_type": "grid_trade",
        "order_type": "market",
        "order_id": "ord_r146_1",
        "trace_id": trace_id,
    }


class _Capture:
    def __init__(self):
        self.events = []

    def __call__(self, event):
        self.events.append(event)


async def _submit_and_execute(ex, order_data):
    ok = await ex.execute_order(order_data)
    assert ok is True
    dequeued = await ex._order_queue.get_next_order()
    assert dequeued is not None
    await ex._execute_order(dequeued)
    return dequeued


def _assert_breakdown(breakdown, *, require_submit):
    assert isinstance(breakdown, dict) and breakdown, "latency_breakdown 必须为非空 dict"
    assert "total" in breakdown and breakdown["total"] >= 0
    present = [k for k in STAGES if k in breakdown]
    assert present == list(STAGES[:len(present)]), (
        f"分段必须从 queue_wait 起连续出现: {breakdown}")
    if require_submit:
        assert present == list(STAGES), f"成功报单必须覆盖全部分段: {breakdown}"
    else:
        assert "prelude" in present, f"拒绝单至少应有 queue_wait/prelude: {breakdown}"
    stage_sum = sum(v for k, v in breakdown.items() if k != "total")
    if require_submit:
        assert abs(stage_sum - breakdown["total"]) <= 1.0, (
            f"完整分段和应与 total 一致: {breakdown}")
    else:
        assert breakdown["total"] >= stage_sum - 0.001, (
            f"中途快照 total 应覆盖已闭合分段: {breakdown}")
    json.dumps(breakdown)  # 必须可 JSON 序列化（事件/日志/DB 共用）


@pytest.mark.asyncio
async def test_placed_order_carries_full_breakdown_to_event_and_order_data():
    ex, client = _executor()
    bus = LocalEventBus()
    cap = _Capture()
    bus.subscribe(EventType.ORDER_PLACED, cap)
    ex.set_event_bus(bus)

    order_data = _order("trc_r146_placed")
    executed = await _submit_and_execute(ex, order_data)

    assert len(client._orders) == 1
    _assert_breakdown(executed.get("latency_breakdown"), require_submit=True)
    placed = [e for e in cap.events if e.event_type == EventType.ORDER_PLACED]
    assert placed, "必须发布 ORDER_PLACED"
    _assert_breakdown(placed[-1].data.get("latency_breakdown"), require_submit=True)
    assert placed[-1].data["trace_id"] == "trc_r146_placed"


@pytest.mark.asyncio
async def test_rejected_order_carries_partial_breakdown():
    ex, client = _executor()
    bus = LocalEventBus()
    cap = _Capture()
    bus.subscribe(EventType.ORDER_REJECTED, cap)
    ex.set_event_bus(bus)

    # 数量取整后为 0 张 → pretrade 阶段 lot_size 拒绝，不产生交易所委托
    executed = await _submit_and_execute(ex, _order("trc_r146_rej", quantity=0.000001))

    assert len(client._orders) == 0
    _assert_breakdown(executed.get("latency_breakdown"), require_submit=False)
    rejected = [e for e in cap.events if e.event_type == EventType.ORDER_REJECTED]
    assert rejected, "必须发布 ORDER_REJECTED"
    _assert_breakdown(rejected[-1].data.get("latency_breakdown"), require_submit=False)
    assert rejected[-1].data["reason_code"] == "below_min_lot"


def test_event_to_row_persists_compact_latency_json():
    breakdown = {"queue_wait": 0.1, "prelude": 0.2, "total": 0.3}
    row = event_to_row("order_placed", {
        "symbol": "BTC-USDT-SWAP", "latency_breakdown": breakdown,
    }, "ts")
    assert len(row) == 20, "行元组应追加 latency_breakdown 列（末位）"
    stored = row[19]
    assert isinstance(stored, str)
    assert json.loads(stored) == breakdown

    # 无埋点事件保持 NULL，兼容历史事件
    assert event_to_row("order_placed", {"symbol": "X"}, "ts")[19] is None
    # 已序列化字符串直接透传，脏对象不抛错
    assert event_to_row("x", {"latency_breakdown": "{'raw':1}"}, "ts")[19] == "{'raw':1}"
    assert event_to_row("x", {"latency_breakdown": object()}, "ts")[19] is None


def test_build_rejected_payload_carries_breakdown():
    payload = build_rejected_payload(
        {"trace_id": "t", "symbol": "BTC-USDT-SWAP", "strategy_name": "grid",
         "latency_breakdown": {"queue_wait": 0.0, "prelude": 1.0, "total": 1.0}},
        layer="lot_size", reason_code="below_min_lot", reason="x")
    assert payload["latency_breakdown"]["total"] == 1.0


def _fetch_latency(db, event_type):
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT latency_breakdown FROM order_attempts WHERE event_type=? ORDER BY id DESC LIMIT 1",
            (event_type,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_tracker_persists_latency_column_and_migrates_old_schema(tmp_path):
    # 1) 新库：ORDER_PLACED 带 latency_breakdown 落库
    db = str(tmp_path / "new.db")
    bus = LocalEventBus()
    OrderAttemptTracker(bus, db_path=db)
    breakdown = {"queue_wait": 0.2, "prelude": 0.3, "total": 0.5}
    bus.publish_sync(Event(EventType.ORDER_PLACED, {
        "symbol": "BTC-USDT-SWAP", "strategy_name": "grid",
        "latency_breakdown": breakdown,
    }, timestamp=datetime(2026, 12, 9, 23, 0, 0)))
    stored = _fetch_latency(db, "order_placed")
    assert stored is not None and json.loads(stored) == breakdown

    # 2) 旧库（无 latency_breakdown 列）：初始化后幂等迁移，且可写
    old_db = str(tmp_path / "old.db")
    conn = sqlite3.connect(old_db)
    conn.executescript("""
        CREATE TABLE order_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, event_type TEXT NOT NULL, trace_id TEXT,
            symbol TEXT, strategy TEXT, signal_type TEXT, direction TEXT,
            side TEXT, is_close INTEGER, layer TEXT, reason_code TEXT,
            reason TEXT, order_type TEXT, price REAL, filled_price REAL,
            quantity REAL, regime_confidence REAL, regime_phase TEXT,
            created_at TEXT
        );
    """)
    conn.commit()
    conn.close()
    bus2 = LocalEventBus()
    OrderAttemptTracker(bus2, db_path=old_db)
    bus2.publish_sync(Event(EventType.ORDER_REJECTED, {
        "symbol": "BTC-USDT-SWAP", "layer": "lot_size",
        "latency_breakdown": {"queue_wait": 0.0, "prelude": 0.1, "total": 0.1},
    }, timestamp=datetime(2026, 12, 9, 23, 0, 1)))
    assert json.loads(_fetch_latency(old_db, "order_rejected"))["total"] == 0.1
