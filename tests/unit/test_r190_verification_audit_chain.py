"""r190：开单验证审计链聚合补全（六阶段＋缺失阶段显式提示）回归测试。

需求（用户）：聚合审计链决策、order_attempts、orders、fill_quality、trades 与 events 事件流；
缺失阶段显式提示（只读）。

覆盖：
1. 六阶段 stage_status（decision/attempts/orders/fills/trade/events）齐全与顺序、标签、计数；
2. missing 覆盖全部六阶段（含 events）；missing_text 输出「缺失阶段：<中文标签>（<原因>）」显式提示；
3. 原因区分：no_match（源可用但无记录）／source_missing（文件/库/目录不存在）／source_unreadable（损坏/查询失败）；
4. events-only trace 亦 found=True（events 纳入 found 与阶段状态）；
5. timeline 排序修复：orders.create_time 为 epoch 浮点时归一化并与 ISO 时间按真实时刻排序；
6. decision 补充匹配：orders.raw_json 中 signal_id/decision_id 亦作匹配 ID；
7. trades 多条全部聚合（stages.trades 列表＋timeline 多条，trade 仍取最新）；
8. 只读 GET 接口返回新字段；UI 静态门禁（body.missing_text＋六阶段中文标签＋原因映射）。
"""
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STAGES = ["decision", "attempts", "orders", "fills", "trade", "events"]
LABELS = {
    "decision": "审计链决策",
    "attempts": "order_attempts",
    "orders": "orders",
    "fills": "fill_quality",
    "trade": "trades",
    "events": "events 事件流",
}


def _env(tmp_path, *, orders_create_time="2026-12-04T01:00:05", trades_n=1,
         raw_signal_id=None, audit_trace="t1", audit_decision_id="S1"):
    events_dir = tmp_path / "events"
    events_dir.mkdir(exist_ok=True)
    lines = [
        {"seq": 1, "event_id": "e1", "event_type": "signal_rejected",
         "timestamp": "2026-12-04T01:00:00", "source": "signal_processor", "symbol": "X-USDT-SWAP",
         "data": {"trace_id": "t1", "symbol": "X-USDT-SWAP", "layer": "regime_gate",
                  "reason_code": "regime_block", "reason": "blocked"}},
        {"seq": 2, "event_id": "e2", "event_type": "order_placed",
         "timestamp": "2026-12-04T01:00:06", "source": "order_executor", "symbol": "X-USDT-SWAP",
         "data": {"trace_id": "t1", "symbol": "X-USDT-SWAP", "exchange_order_id": "ex1",
                  "price": "10", "quantity": "1"}},
        {"seq": 3, "event_id": "e3", "event_type": "order_placed",
         "timestamp": "2026-12-04T03:00:00", "source": "order_executor", "symbol": "X-USDT-SWAP",
         "data": {"trace_id": "evt-only", "symbol": "X-USDT-SWAP", "exchange_order_id": "ex9",
                  "price": "11", "quantity": "2"}},
    ]
    (events_dir / "events_2026-12-04.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

    trading_db = str(tmp_path / "trading.db")
    conn = sqlite3.connect(trading_db)
    try:
        conn.execute("""CREATE TABLE order_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, event_type TEXT, trace_id TEXT,
            symbol TEXT, strategy TEXT, signal_type TEXT, direction TEXT, side TEXT,
            is_close INTEGER, layer TEXT, reason_code TEXT, reason TEXT, order_type TEXT,
            price REAL, filled_price REAL, quantity REAL, created_at TEXT, signal_id TEXT)""")
        conn.execute(
            "INSERT INTO order_attempts (ts, event_type, trace_id, symbol, strategy, direction, "
            "side, layer, reason_code, order_type, price, quantity) VALUES "
            "('2026-12-04T01:00:04','order_placed','t1','X-USDT-SWAP','grid','short','sell','executor',"
            "'','limit',10.0,1.0)")
        conn.execute("""CREATE TABLE trades (
            trade_id TEXT, trace_id TEXT, signal_id TEXT, symbol TEXT, strategy_name TEXT,
            direction TEXT, pnl_usdt REAL, win INTEGER, exit_reason TEXT, exit_time TEXT)""")
        conn.execute("INSERT INTO trades VALUES ('tr1','t1','S1','X-USDT-SWAP','grid','short',-0.8,0,"
                     "'stop_loss','2026-12-04T02:00:00')")
        if trades_n > 1:
            conn.execute("INSERT INTO trades VALUES ('tr2','t1','','X-USDT-SWAP','grid','short',1.2,1,"
                         "'take_profit','2026-12-04T05:00:00')")
        conn.execute("""CREATE TABLE fill_quality (
            id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, symbol TEXT, strategy_name TEXT,
            side TEXT, expected_price REAL, filled_price REAL, quantity REAL, order_type TEXT,
            raw_slippage REAL, abs_slippage REAL, direction_adjusted_slippage REAL,
            exceeds_tolerance INTEGER, timestamp TEXT)""")
        conn.execute("INSERT INTO fill_quality (order_id, symbol, expected_price, filled_price, "
                     "quantity, timestamp) VALUES ('ex1','X-USDT-SWAP',10.0,10.01,1.0,'2026-12-04T01:00:06.5')")
        conn.commit()
    finally:
        conn.close()

    orders_db = str(tmp_path / "orders.db")
    conn = sqlite3.connect(orders_db)
    try:
        conn.execute("""CREATE TABLE orders (
            trace_id TEXT, exchange_order_id TEXT, cl_ord_id TEXT, algo_id TEXT, symbol TEXT,
            side TEXT, pos_side TEXT, order_type TEXT, price REAL, quantity REAL,
            filled_quantity REAL, status TEXT, strategy TEXT, create_time TEXT,
            update_time TEXT, raw_json TEXT, reject_reason TEXT)""")
        raw = json.dumps({"signal_id": raw_signal_id} if raw_signal_id else {}, ensure_ascii=False)
        conn.execute(
            "INSERT INTO orders (trace_id, exchange_order_id, symbol, side, order_type, price, "
            "quantity, filled_quantity, status, strategy, create_time, raw_json) VALUES "
            "('t1','ex1','X-USDT-SWAP','sell','limit',10.0,1.0,1.0,'filled','grid',?,?)",
            (orders_create_time, raw))
        conn.commit()
    finally:
        conn.close()

    audit_json = tmp_path / "decision_audit_chain.json"
    audit_json.write_text(json.dumps({
        "last_hash": "abc",
        "entries": [{
            "decision_id": audit_decision_id, "timestamp": "2026-12-04T00:59:58",
            "decision_type": "grid_trade", "symbol": "X-USDT-SWAP", "direction": "short",
            "context": {"trace_id": audit_trace, "symbol": "X-USDT-SWAP"},
        }],
    }, ensure_ascii=False), encoding="utf-8")
    return dict(events_dir=str(events_dir), trading_db=trading_db,
                orders_db=orders_db, audit_json=str(audit_json))


class TestSixStageAggregation:
    def test_all_six_stages_present(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        tl = build_trace_timeline("t1", **_env(tmp_path))
        assert tl["found"] is True
        assert tl["missing"] == {}
        assert tl["missing_text"] == ""
        ss = tl["stage_status"]
        assert [s["stage"] for s in ss] == STAGES
        assert all(s["present"] is True and s["reason"] == "ok" for s in ss)
        assert {s["stage"]: s["label"] for s in ss} == LABELS
        counts = {s["stage"]: s["count"] for s in ss}
        assert counts["decision"] == 1 and counts["attempts"] >= 1 and counts["orders"] == 1
        assert counts["fills"] == 1 and counts["trade"] == 1 and counts["events"] == 2
        # stages 扩展字段同步
        assert tl["stages"]["events"] and len(tl["stages"]["events"]) == 2
        assert len(tl["stages"]["trades"]) == 1

    def test_missing_all_six_explicit_with_labels(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        tl = build_trace_timeline("no-such-trace", **_env(tmp_path))
        assert tl["found"] is False
        assert set(tl["missing"]) == set(STAGES)
        assert all(v == "no_match" for v in tl["missing"].values())
        for s in tl["stage_status"]:
            assert s["present"] is False and s["reason"] == "no_match" and s["count"] == 0
        txt = tl["missing_text"]
        assert txt.startswith("缺失阶段：")
        for lab in ("审计链决策", "order_attempts", "orders", "fill_quality", "trades", "events 事件流"):
            assert f"{lab}（无匹配记录）" in txt
        # 顺序按六阶段
        order = [txt.index(f"{LABELS[k]}（") for k in STAGES]
        assert order == sorted(order)

    def test_sources_missing_reason_source_missing(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        tl = build_trace_timeline(
            "t1",
            events_dir=str(tmp_path / "no_events"),
            trading_db=str(tmp_path / "no_trading.db"),
            orders_db=str(tmp_path / "no_orders.db"),
            audit_json=str(tmp_path / "no_audit.json"),
        )
        assert tl["found"] is False
        for k in STAGES:
            assert tl["missing"][k] == "source_missing", (k, tl["missing"])
            assert "数据源不存在" in tl["missing_text"]
            assert f"{LABELS[k]}（数据源不存在）" in tl["missing_text"]
        assert tl["events_count"] == 0

    def test_unreadable_audit_json_is_explicit(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        env = _env(tmp_path)
        bad = tmp_path / "bad_audit.json"
        bad.write_text("{not json", encoding="utf-8")
        env["audit_json"] = str(bad)
        tl = build_trace_timeline("t1", **env)
        assert tl["found"] is True
        assert tl["missing"] == {"decision": "source_unreadable"}
        assert "审计链决策（数据源不可读/查询失败）" in tl["missing_text"]
        s = {x["stage"]: x for x in tl["stage_status"]}["decision"]
        assert s["present"] is False and s["reason"] == "source_unreadable"

    def test_corrupt_trading_db_marks_three_stages_unreadable(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        env = _env(tmp_path)
        bad_db = tmp_path / "bad_trading.db"
        bad_db.write_bytes(b"this is not a sqlite database at all" * 100)
        env["trading_db"] = str(bad_db)
        tl = build_trace_timeline("t1", **env)
        for k in ("attempts", "fills", "trade"):
            assert tl["missing"].get(k) == "source_unreadable", (k, tl["missing"])
        for k in ("decision", "orders", "events"):
            assert k not in tl["missing"], (k, tl["missing"])
        assert tl["found"] is True

    def test_events_only_trace_counts_as_found(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        tl = build_trace_timeline("evt-only", **_env(tmp_path))
        assert tl["events_count"] == 1
        assert tl["found"] is True
        assert "events" not in tl["missing"]
        assert tl["missing"] == {k: "no_match" for k in ("decision", "attempts", "orders", "fills", "trade")}
        ev = {x["stage"]: x for x in tl["stage_status"]}["events"]
        assert ev["present"] is True and ev["count"] == 1
        assert any(t["stage"] == "event" and "order_placed" in t["summary"] for t in tl["timeline"])


class TestTimelineOrderingAndMatching:
    def test_epoch_order_timestamp_normalized_and_sorted(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        from dashboard.verification_trace_support import to_epoch
        epoch = datetime(2026, 12, 4, 1, 0, 5).timestamp()
        env = _env(tmp_path, orders_create_time=str(epoch))
        tl = build_trace_timeline("t1", **env)
        order_items = [t for t in tl["timeline"] if t["stage"] == "order"]
        assert len(order_items) == 1
        assert order_items[0]["ts"].startswith("2026-12-04T01:00:05"), order_items[0]["ts"]
        stages = [t["stage"] for t in tl["timeline"]]
        # decision(00:59:58) → attempt(01:00:04) → order(01:00:05) → event/fill(01:00:06) → trade(02:00:00)
        assert stages.index("decision") < stages.index("attempt") < stages.index("order")
        assert stages.index("order") < stages.index("fill") < stages.index("trade")
        epochs = [to_epoch(t["ts"]) for t in tl["timeline"]]
        assert epochs == sorted(epochs), list(zip(stages, epochs))

    def test_decision_matched_via_order_raw_json_signal_id(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        env = _env(tmp_path, raw_signal_id="SIG-RAW", audit_trace="other-trace",
                   audit_decision_id="SIG-RAW")
        tl = build_trace_timeline("t1", **env)
        assert tl["stages"]["decision"] is not None
        assert tl["stages"]["decision"]["decision_id"] == "SIG-RAW"
        assert "decision" not in tl["missing"]

    def test_multiple_trades_all_aggregated(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        env = _env(tmp_path, trades_n=2)
        tl = build_trace_timeline("t1", **env)
        assert len(tl["stages"]["trades"]) == 2
        assert tl["stages"]["trade"]["trade_id"] == "tr2"  # 最新 exit_time
        trade_items = [t for t in tl["timeline"] if t["stage"] == "trade"]
        assert len(trade_items) == 2
        assert {t["summary"] for t in trade_items} and any("pnl" in t["summary"] for t in trade_items)
        ts = {x["stage"]: x for x in tl["stage_status"]}["trade"]
        assert ts["count"] == 2 and ts["present"] is True

    def test_timeline_item_fields_are_readable(self, tmp_path):
        from dashboard.verification_routes import build_trace_timeline
        tl = build_trace_timeline("t1", **_env(tmp_path))
        for item in tl["timeline"]:
            assert set(("ts", "stage", "summary")) <= set(item)
            assert item["stage"] in ("decision", "event", "attempt", "order", "fill", "trade")
            assert isinstance(item["ts"], str)


class TestSupportHelpersAndApi:
    def test_to_epoch_and_missing_text_helpers(self):
        from dashboard.verification_trace_support import (
            STAGE_ORDER, STAGE_LABELS, build_missing_text, to_epoch, normalize_ts,
        )
        assert list(STAGE_ORDER) == STAGES
        assert STAGE_LABELS == LABELS
        assert to_epoch("2026-12-04T01:00:05") < to_epoch("2026-12-04T01:00:06")
        assert to_epoch("1797504887.875844") > 1e9
        assert to_epoch(None) is None
        assert normalize_ts("1797504887.875844").startswith("2026-12-")
        assert normalize_ts("2026-12-04T01:00:05") == "2026-12-04T01:00:05"
        assert build_missing_text({}) == ""
        txt = build_missing_text({"events": "source_missing", "decision": "no_match"})
        assert txt == "缺失阶段：审计链决策（无匹配记录）、events 事件流（数据源不存在）"

    def test_api_trace_returns_stage_status_and_missing_text(self, tmp_path, monkeypatch):
        from flask import Flask
        import dashboard.verification_routes as mod
        env = _env(tmp_path)
        for attr, key in (("_default_events_dir", "events_dir"),
                          ("_default_trading_db", "trading_db"),
                          ("_default_orders_db", "orders_db"),
                          ("_default_audit_json", "audit_json")):
            monkeypatch.setattr(mod, attr, lambda v=env[key]: v)
        app = Flask(__name__)
        mod.register_routes(app)
        c = app.test_client()
        r = c.get("/api/verification/trace/t1")
        assert r.status_code == 200
        body = r.get_json()
        assert [s["stage"] for s in body["stage_status"]] == STAGES
        assert body["missing"] == {} and body["missing_text"] == ""
        r2 = c.get("/api/verification/trace/zzz-none")
        b2 = r2.get_json()
        assert r2.status_code == 200 and b2["found"] is False
        assert len(b2["stage_status"]) == 6 and "缺失阶段：" in b2["missing_text"]

    def test_ui_uses_missing_text_and_six_stage_labels(self):
        html = (ROOT / "static/dashboard_v2.html").read_text(encoding="utf-8")
        assert "body.missing_text" in html
        for lab in ("审计链决策", "order_attempts", "orders", "fill_quality", "trades", "events 事件流"):
            assert lab in html, lab
        assert "无匹配记录" in html and "数据源不存在" in html and "数据源不可读" in html
        assert "聚合审计链决策、order_attempts、orders、fill_quality、trades 与 events 事件流；缺失阶段显式提示。只读。" in html
