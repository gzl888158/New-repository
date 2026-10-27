"""#15 开单漏斗落库（OrderAttemptTracker）单元测试。"""
import sqlite3
from datetime import datetime

import pytest

from core.unified_layer import Event, EventType, LocalEventBus
from execution.order_attempt_tracker import (
    OrderAttemptTracker,
    build_rejected_payload,
    event_to_row,
    log_regime_switch,
)


@pytest.fixture()
def tracked(tmp_path):
    db = str(tmp_path / "trading.db")
    bus = LocalEventBus()
    tracker = OrderAttemptTracker(bus, db_path=db)
    return bus, tracker, db


def _publish(bus, et, data):
    bus.publish_sync(Event(et, data, timestamp=datetime(2026, 10, 11, 21, 0, 0)))


def _rows(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT event_type, symbol, layer, reason_code, is_close, price, filled_price "
            "FROM order_attempts ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


class TestEventToRow:
    def test_rejected_payload_mapping(self):
        row = event_to_row("order_rejected", {
            "trace_id": "t1", "symbol": "ARB-USDT-SWAP", "strategy": "grid",
            "signal_type": "grid_sell", "direction": "short",
            "layer": "stale_price_revalidate", "reason_code": "stale_price_drift",
            "reason": "price moved 1.3%", "is_close": False,
        }, "2026-10-11T21:00:00")
        assert row[0] == "2026-10-11T21:00:00"
        assert row[1] == "order_rejected"
        assert row[2] == "t1"
        assert row[8] == 0  # is_close
        assert row[9] == "stale_price_revalidate"
        assert row[10] == "stale_price_drift"

    def test_strategy_name_alias(self):
        row = event_to_row("order_placed", {"symbol": "X", "strategy_name": "grid"}, "ts")
        assert row[4] == "grid"

    def test_reduce_only_implies_is_close(self):
        row = event_to_row("order_filled", {"symbol": "X", "reduce_only": True}, "ts")
        assert row[8] == 1  # is_close 列

    def test_filled_price_alias_avg_price(self):
        row = event_to_row("order_filled", {"avg_price": 0.197, "price": 0.199}, "ts")
        assert row[14] == 0.197  # filled_price
        assert row[13] == 0.199  # price

    def test_garbage_numbers_become_none(self):
        row = event_to_row("x", {"price": "abc", "quantity": None}, "ts")
        assert row[13] is None
        assert row[15] is None

    def test_nan_becomes_none(self):
        row = event_to_row("x", {"price": float("nan")}, "ts")
        assert row[13] is None

    def test_empty_data_does_not_raise(self):
        row = event_to_row("x", {}, "ts")
        assert row[1] == "x" and row[3] == ""


class TestBuildRejectedPayload:
    def test_fields_from_order_data(self):
        p = build_rejected_payload(
            {"trace_id": "z", "symbol": "ARB", "strategy_name": "grid",
             "signal_type": "s", "direction": "short"},
            layer="volatility_24h", reason_code="volatility_block", reason="r")
        assert p["symbol"] == "ARB" and p["strategy"] == "grid"
        assert p["layer"] == "volatility_24h" and p["is_close"] is False


class TestTrackerEndToEnd:
    def test_four_event_types_persisted(self, tracked):
        bus, _, db = tracked
        _publish(bus, EventType.SIGNAL_REJECTED,
                 {"symbol": "DOGE", "strategy": "grid", "layer": "focused_allocation",
                  "reason_code": "symbol_not_focused", "reason": "x"})
        _publish(bus, EventType.ORDER_REJECTED,
                 {"symbol": "ARB", "strategy": "grid", "layer": "volatility_24h",
                  "reason_code": "volatility_block", "reason": "10.1%>10%"})
        _publish(bus, EventType.ORDER_PLACED,
                 {"symbol": "ARB", "strategy_name": "grid", "order_type": "post_only",
                  "price": 0.197, "quantity": 10, "side": "sell"})
        _publish(bus, EventType.ORDER_FILLED,
                 {"symbol": "ARB", "strategy_name": "grid", "filled_price": 0.1968,
                  "quantity": 10})
        rows = _rows(db)
        assert [r[0] for r in rows] == [
            "signal_rejected", "order_rejected", "order_placed", "order_filled"]
        assert rows[1][2] == "volatility_24h"
        assert rows[2][3] == ""  # placed 无 reason_code
        assert rows[2][5] == 0.197
        assert rows[3][6] == 0.1968

    def test_schema_idempotent(self, tmp_path):
        """重复初始化（重启场景）不应报错且表可正常写。"""
        db = str(tmp_path / "t.db")
        bus = LocalEventBus()
        OrderAttemptTracker(bus, db_path=db)
        bus2 = LocalEventBus()
        OrderAttemptTracker(bus2, db_path=db)
        _publish(bus2, EventType.ORDER_REJECTED, {"symbol": "X", "layer": "L"})

    def test_bad_db_path_swallows_error(self, tmp_path):
        """DB 不可写时 handler 静默降级，绝不上抛影响交易热路径。"""
        bus = LocalEventBus()
        # db_path 指向一个已存在的目录：connect/execute 必失败
        tracker = OrderAttemptTracker(bus, db_path=str(tmp_path))
        tracker.handle(Event(EventType.ORDER_REJECTED, {"symbol": "X"},
                             timestamp=datetime.now()))


class TestRegimeSwitchLogging:
    """#25: regime 切换落库 + 事件载荷 regime 字段提取。"""

    def test_event_to_row_extracts_regime_fields(self):
        row = event_to_row("order_placed", {
            "symbol": "BTC-USDT-SWAP", "regime_confidence": 0.82,
            "regime_phase": "accelerating",
        }, "ts")
        assert row[16] == 0.82   # regime_confidence
        assert row[17] == "accelerating"  # regime_phase

    def test_event_to_row_regime_defaults_none(self):
        row = event_to_row("order_placed", {"symbol": "X"}, "ts")
        assert row[16] is None   # regime_confidence 缺省 None
        assert row[17] == ""     # regime_phase 缺省空串

    def test_log_regime_switch_writes_row(self, tmp_path):
        db = str(tmp_path / "trading.db")
        bus = LocalEventBus()
        OrderAttemptTracker(bus, db_path=db)  # 初始化 schema
        log_regime_switch("ETH-USDT-SWAP", "trending", 0.75, "breakout", db_path=db)
        conn = sqlite3.connect(db)
        try:
            row = conn.execute(
                "SELECT event_type, symbol, reason_code, regime_confidence, regime_phase "
                "FROM order_attempts WHERE event_type='REGIME_SWITCH'"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row[0] == "REGIME_SWITCH"
        assert row[1] == "ETH-USDT-SWAP"
        assert row[2] == "trending"
        assert row[3] == 0.75
        assert row[4] == "breakout"

    def test_log_regime_switch_swallows_bad_path(self, tmp_path):
        """坏路径静默，不上抛。"""
        log_regime_switch("X", "trending", 0.5, db_path=str(tmp_path))  # tmp_path 是目录

    def test_migration_adds_regime_columns(self, tmp_path):
        """旧库（无 regime 列）初始化后自动迁移。"""
        db = str(tmp_path / "old.db")
        # 手动建旧表（无 regime_confidence/regime_phase）
        conn = sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE order_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL, event_type TEXT NOT NULL, trace_id TEXT,
                symbol TEXT, strategy TEXT, signal_type TEXT, direction TEXT,
                side TEXT, is_close INTEGER, layer TEXT, reason_code TEXT,
                reason TEXT, order_type TEXT, price REAL, filled_price REAL,
                quantity REAL, created_at TEXT
            );
        """)
        conn.commit()
        conn.close()
        # 初始化 tracker 应触发迁移
        bus = LocalEventBus()
        OrderAttemptTracker(bus, db_path=db)
        # 迁移后应能写入含 regime 字段的行
        log_regime_switch("BTC-USDT-SWAP", "ranging", 0.6, "continuing", db_path=db)
        conn = sqlite3.connect(db)
        try:
            row = conn.execute(
                "SELECT regime_confidence, regime_phase FROM order_attempts "
                "WHERE event_type='REGIME_SWITCH'"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row[0] == 0.6
        assert row[1] == "continuing"
