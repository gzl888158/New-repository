# -*- coding: utf-8 -*-
"""r129 B1/1b 开单验证红证（红→绿）。

覆盖：DecisionContext.trace_id 入哈希（旧条目不受影响）、决策执行/结果观测性回写、
事件侧写回接线（fire-and-forget）、trace 时间线聚合、recent/summary 接口、只读证明。
"""
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime

import pytest

from core.unified_layer import Event, EventType, LocalEventBus


def _entry(decision_id="S1", trace_id="t1"):
    from decision.intelligent_decision_engine import DecisionAuditEntry, DecisionContext
    ctx = DecisionContext(symbol="X-USDT-SWAP", trace_id=trace_id)
    return DecisionAuditEntry(
        decision_id=decision_id,
        timestamp=datetime.now().isoformat(),
        decision_type="grid",
        symbol="X-USDT-SWAP",
        direction="short",
        context=asdict(ctx),
    )


def _engine():
    from decision.intelligent_decision_engine import IntelligentDecisionEngine
    return IntelligentDecisionEngine({})


# ─────────────────────── 审计链 trace_id ───────────────────────

class TestAuditChainTrace:
    def test_context_has_trace_id_default_empty(self):
        from decision.intelligent_decision_engine import DecisionContext
        assert DecisionContext(symbol="X").trace_id == ""

    def test_trace_id_changes_hash(self):
        e1 = _entry(trace_id="")
        e2 = _entry(trace_id="evt-abc-00001")
        assert e1.compute_hash() != e2.compute_hash()
        assert e2.context.get("trace_id") == "evt-abc-00001"

    def test_old_entry_without_trace_unaffected(self):
        """旧条目 dict 不带 trace_id 字段：加载/哈希不受新字段影响。"""
        e = _entry(trace_id="")
        d = e.to_dict()
        assert "trace_id" not in d.get("context", {}) or d["context"]["trace_id"] == ""
        h = e.compute_hash()
        e2 = _entry(trace_id="")
        e2.timestamp = e.timestamp
        assert e2.compute_hash() == h


# ─────────────────────── 观测性回写 ───────────────────────

class TestExecutionWriteback:
    def test_execution_updates_entry_without_runtime_state(self):
        eng = _engine()
        entry = _entry()
        eng.record_decision_audit(entry)

        eng.record_decision_execution("S1", 0.0, True, update_runtime_state=False)

        assert entry.executed is True
        assert entry.execution_latency_ms >= 0.0
        # 观测语义：不得污染异常检测/元决策运行时状态
        assert len(eng._decision_history) == 0
        assert eng._last_decision_time is None
        assert len(eng._recent_latencies) == 0

    def test_reject_marks_not_executed(self):
        eng = _engine()
        entry = _entry()
        eng.record_decision_audit(entry)
        eng.record_decision_execution("S1", 12.0, False, update_runtime_state=False)
        assert entry.executed is False
        assert entry.execution_latency_ms == pytest.approx(12.0)

    def test_outcome_updates_entry_without_runtime_state(self):
        eng = _engine()
        entry = _entry()
        eng.record_decision_audit(entry)

        eng.record_decision_outcome(2.5, True, "S1", update_runtime_state=False)

        assert entry.outcome == "win"
        assert entry.outcome_pnl == pytest.approx(2.5)
        assert entry.executed is True
        assert eng._consecutive_wins == 0
        assert eng._consecutive_losses == 0

    def test_legacy_defaults_unchanged(self):
        eng = _engine()
        eng.record_decision_execution("S9", 50.0, True)
        assert len(eng._decision_history) == 1
        assert eng._last_decision_time is not None
        eng.record_decision_outcome(-1.0, False)
        assert eng._consecutive_losses == 1

    def test_unknown_decision_is_noop(self):
        eng = _engine()
        eng.record_decision_execution("NOPE", 0.0, True, update_runtime_state=False)
        eng.record_decision_outcome(1.0, True, "NOPE", update_runtime_state=False)


# ─────────────────────── 事件侧写回接线 ───────────────────────

class TestWritebackListener:
    def _setup(self):
        from decision.audit_writeback import DecisionAuditWriteback
        bus = LocalEventBus()
        eng = _engine()
        DecisionAuditWriteback(bus, eng)
        return bus, eng

    def test_order_placed_marks_executed(self):
        bus, eng = self._setup()
        entry = _entry("S1")
        eng.record_decision_audit(entry)
        bus.publish_sync(Event(EventType.ORDER_PLACED,
                               {"signal_id": "S1", "trace_id": "t1", "symbol": "X-USDT-SWAP"}))
        assert entry.executed is True

    def test_order_rejected_marks_failed(self):
        bus, eng = self._setup()
        entry = _entry("S2")
        eng.record_decision_audit(entry)
        bus.publish_sync(Event(EventType.ORDER_REJECTED,
                               {"signal_id": "S2", "trace_id": "t2", "layer": "stale_price_revalidate"}))
        assert entry.executed is False

    def test_signal_rejected_marks_failed(self):
        bus, eng = self._setup()
        entry = _entry("S3")
        eng.record_decision_audit(entry)
        bus.publish_sync(Event(EventType.SIGNAL_REJECTED,
                               {"signal_id": "S3", "trace_id": "t3", "layer": "regime_gate"}))
        assert entry.executed is False

    def test_trade_recorded_writes_outcome(self):
        bus, eng = self._setup()
        entry = _entry("S4")
        eng.record_decision_audit(entry)
        bus.publish_sync(Event(EventType.TRADE_RECORDED,
                               {"signal_id": "S4", "pnl_usdt": -1.5, "win": False}))
        assert entry.outcome == "loss"
        assert entry.outcome_pnl == pytest.approx(-1.5)

    def test_missing_signal_id_and_unknown_signal_silent(self):
        bus, _eng = self._setup()
        bus.publish_sync(Event(EventType.ORDER_PLACED, {"trace_id": "t9"}))
        bus.publish_sync(Event(EventType.TRADE_RECORDED, {"signal_id": "NOPE", "pnl_usdt": 1, "win": True}))

    def test_rejected_payload_carries_signal_id(self):
        from execution.order_attempt_tracker import build_rejected_payload
        payload = build_rejected_payload(
            {"signal_id": "S1", "symbol": "X", "strategy_name": "grid"},
            layer="l1", reason_code="r1", reason="why")
        assert payload["signal_id"] == "S1"


# ─────────────────────── trace 时间线聚合 ───────────────────────

def _make_fixture_env(tmp_path):
    """构造 events jsonl + trading.db(order_attempts/trades/fill_quality) + orders.db + 审计链。"""
    from execution.order_attempt_tracker import OrderAttemptTracker

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    lines = [
        {"seq": 1, "event_id": "e1", "event_type": "signal_rejected",
         "timestamp": "2026-12-04T01:00:00", "source": "signal_processor", "symbol": "X-USDT-SWAP",
         "data": {"trace_id": "t1", "symbol": "X-USDT-SWAP", "layer": "regime_gate",
                  "reason_code": "regime_block", "reason": "blocked"}},
        {"seq": 2, "event_id": "e2", "event_type": "order_placed",
         "timestamp": "2026-12-04T01:00:05", "source": "order_executor", "symbol": "X-USDT-SWAP",
         "data": {"trace_id": "t1", "symbol": "X-USDT-SWAP", "exchange_order_id": "ex1",
                  "price": "10", "quantity": "1"}},
        {"seq": 3, "event_id": "e3", "event_type": "unrelated",
         "timestamp": "2026-12-04T01:00:06", "source": "x", "symbol": "",
         "data": {"trace_id": "other"}},
    ]
    (events_dir / "events_2026-12-04.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

    trading_db = str(tmp_path / "trading.db")
    bus = LocalEventBus()
    OrderAttemptTracker(bus, db_path=trading_db)
    bus.publish_sync(Event(EventType.ORDER_PLACED, {
        "trace_id": "t1", "symbol": "X-USDT-SWAP", "strategy": "grid",
        "direction": "short", "side": "sell", "price": 10.0, "quantity": 1.0,
        "order_type": "limit"}))
    conn = sqlite3.connect(trading_db)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS trades (
            trace_id TEXT, signal_id TEXT, symbol TEXT, strategy_name TEXT, direction TEXT,
            pnl_usdt REAL, win INTEGER, exit_reason TEXT, exit_time TEXT)""")
        conn.execute("INSERT INTO trades VALUES ('t1','S1','X-USDT-SWAP','grid','short',-0.8,0,'stop_loss','2026-12-04T02:00:00')")
        conn.execute("""CREATE TABLE IF NOT EXISTS fill_quality (
            id INTEGER PRIMARY KEY, order_id TEXT, symbol TEXT, strategy_name TEXT, side TEXT,
            expected_price REAL, filled_price REAL, quantity REAL, order_type TEXT,
            raw_slippage REAL, abs_slippage REAL, direction_adjusted_slippage REAL,
            exceeds_tolerance INTEGER, timestamp TEXT)""")
        conn.execute("INSERT INTO fill_quality (order_id, symbol, expected_price, filled_price, quantity, timestamp) "
                     "VALUES ('ex1','X-USDT-SWAP',10.0,10.01,1.0,'2026-12-04T01:00:06')")
        conn.commit()
    finally:
        conn.close()

    orders_db = str(tmp_path / "orders.db")
    conn = sqlite3.connect(orders_db)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS orders (
            trace_id TEXT, exchange_order_id TEXT, cl_ord_id TEXT, algo_id TEXT, symbol TEXT,
            side TEXT, pos_side TEXT, order_type TEXT, price REAL, quantity REAL,
            filled_quantity REAL, status TEXT, strategy TEXT, create_time TEXT,
            update_time TEXT, raw_json TEXT, reject_reason TEXT)""")
        conn.execute("INSERT INTO orders (trace_id, exchange_order_id, symbol, side, order_type, price, quantity, filled_quantity, status, strategy, create_time) "
                     "VALUES ('t1','ex1','X-USDT-SWAP','sell','limit',10.0,1.0,1.0,'filled','grid','2026-12-04T01:00:05')")
        conn.commit()
    finally:
        conn.close()

    audit_json = tmp_path / "decision_audit_chain.json"
    audit_json.write_text(json.dumps({
        "last_hash": "abc",
        "entries": [{
            "decision_id": "S1", "timestamp": "2026-12-04T00:59:58",
            "decision_type": "grid", "symbol": "X-USDT-SWAP", "direction": "short",
            "context": {"trace_id": "t1", "symbol": "X-USDT-SWAP"},
            "executed": False, "outcome": "pending", "outcome_pnl": 0,
        }],
    }, ensure_ascii=False), encoding="utf-8")

    return dict(events_dir=str(events_dir), trading_db=trading_db,
                orders_db=orders_db, audit_json=str(audit_json))


class TestVerificationTimeline:
    def test_timeline_merges_all_sources(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        env = _make_fixture_env(tmp_path)
        tl = build_trace_timeline("t1", **env)

        assert tl["found"] is True
        assert tl["trace_id"] == "t1"
        stages = tl["stages"]
        assert stages["decision"] is not None
        assert stages["decision"]["decision_id"] == "S1"
        assert len(stages["attempts"]) >= 1
        assert len(stages["orders"]) == 1
        assert stages["orders"][0]["exchange_order_id"] == "ex1"
        assert len(stages["fills"]) == 1
        assert stages["trade"] is not None
        assert stages["trade"]["exit_reason"] == "stop_loss"
        ts_list = [item["ts"] for item in tl["timeline"]]
        assert ts_list == sorted(ts_list)
        assert not tl["missing"] or "events" not in tl["missing"]

    def test_timeline_missing_stages_explicit(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        env = _make_fixture_env(tmp_path)
        tl = build_trace_timeline("no-such-trace", **env)
        assert tl["found"] is False
        assert "decision" in tl["missing"]
        assert "orders" in tl["missing"]
        assert "trade" in tl["missing"]

    def test_recent_verifications(self, tmp_path):
        from dashboard.verification_routes import build_recent_verifications
        env = _make_fixture_env(tmp_path)
        rows = build_recent_verifications(trading_db=env["trading_db"], limit=10)
        assert len(rows) >= 1
        row = [r for r in rows if r["trace_id"] == "t1"][0]
        assert row["symbol"] == "X-USDT-SWAP"
        assert row["placed"] is True
        assert "last_ts" in row

    def test_summary_counts_and_rejections(self, tmp_path):
        from dashboard.verification_routes import build_verification_summary
        env = _make_fixture_env(tmp_path)
        agg = build_verification_summary(date="2026-12-04", trading_db=env["trading_db"],
                                         orders_db=env["orders_db"])
        assert agg["date"] == "2026-12-04"
        assert agg["attempts"].get("order_placed", 0) >= 1
        assert isinstance(agg["top_reject_layers"], list)
        assert isinstance(agg["slippage_bps"], dict)
        assert "p50" in agg["slippage_bps"]

    def test_verification_routes_get_only(self):
        from flask import Flask
        from dashboard.verification_routes import register_routes
        app = Flask(__name__)
        register_routes(app)
        rules = [r for r in app.url_map.iter_rules() if r.endpoint.startswith("verification")]
        paths = {str(r.rule) for r in rules}
        assert "/api/verification/trace/<trace_id>" in paths
        assert "/api/verification/recent" in paths
        assert "/api/verification/summary" in paths
        for r in rules:
            assert r.methods <= {"GET", "HEAD", "OPTIONS"}

    def test_verification_route_end_to_end(self, tmp_path, monkeypatch):
        from flask import Flask
        import dashboard.verification_routes as mod
        env = _make_fixture_env(tmp_path)
        for attr, key in (("_default_events_dir", "events_dir"),
                          ("_default_trading_db", "trading_db"),
                          ("_default_orders_db", "orders_db"),
                          ("_default_audit_json", "audit_json")):
            monkeypatch.setattr(mod, attr, lambda v=env[key]: v)
        app = Flask(__name__)
        mod.register_routes(app)
        client = app.test_client()
        r = client.get("/api/verification/trace/t1")
        assert r.status_code == 200
        assert r.get_json()["found"] is True
        r2 = client.get("/api/verification/recent?limit=5")
        assert r2.status_code == 200
        assert "items" in r2.get_json()
        r3 = client.get("/api/verification/summary?date=2026-12-04")
        assert r3.status_code == 200
        assert "attempts" in r3.get_json()
