# -*- coding: utf-8 -*-
"""#401 举证导出的取数谓词（只读，不碰实盘文件）。"""
import datetime as _dt
import json
import sqlite3

import scripts.export_evidence as ee

DAY = "2026-01-02"


def _write_log(tmp_path, lines):
    path = tmp_path / f"trading_{DAY}.log"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_funnel_counts_layers_and_passes(tmp_path):
    log = _write_log(tmp_path, [
        f"{DAY} 01:00:00.100 | INFO | engine | pid=1 | - | x:_log_funnel:1 - "
        "[FUNNEL] reject symbol=BTC-USDT strategy=spot_grid direction=long "
        "gate=capital_allocation reason=capital_focus_symbol_not_focused",
        f"{DAY} 01:00:01.100 | INFO | engine | pid=1 | - | x:_log_funnel:2 - "
        "[FUNNEL] pass symbol=SUI-USDT strategy=spot_grid direction=long",
        # 窗口外，不得计数
        f"{DAY} 09:00:00.100 | INFO | engine | pid=1 | - | x:_log_funnel:3 - "
        "[FUNNEL] reject symbol=ETH-USDT strategy=grid direction=short "
        "gate=risk_gate reason=risk_gate_blocked:L0_kill_switch",
    ])
    got = ee.funnel([log], "00:59:00", "02:00:00")
    assert got["reject_total"] == 1 and got["pass_total"] == 1
    assert got["by_gate_reason"] == {"capital_allocation/capital_focus_symbol_not_focused": 1}
    assert got["by_strategy"] == {"spot_grid": 1}
    assert got["events"] == [{"t": "01:00:01", "kind": "pass", "symbol": "SUI-USDT",
                             "strategy": "spot_grid", "direction": "long"}]


def test_gate_pairs_close_with_next_open_per_reason(tmp_path):
    lines = [
        f"{DAY} 03:00:00.000 | WARNING | execution.order_persistence:close:1 - trading gate CLOSED: patrol_api_failed",
        f"{DAY} 03:00:11.000 | INFO | execution.order_persistence:open:2 - trading gate OPENED",
        f"{DAY} 04:00:00.000 | WARNING | execution.order_persistence:close:3 - trading gate CLOSED: dirty_orders",
        f"{DAY} 04:08:56.000 | INFO | execution.order_persistence:open:4 - trading gate OPENED",
    ]
    path = _write_log(tmp_path, lines)
    got = ee.gate([path], "00:00:00", "23:59:59", DAY)
    assert got["close_count"] == 2
    assert got["closed_by_reason"] == {"patrol_api_failed": 1, "dirty_orders": 1}
    assert got["closed_seconds_by_reason"]["patrol_api_failed"] == 11.0
    assert got["closed_seconds_by_reason"]["dirty_orders"] == 536.0


def test_gate_left_closed_reports_unknown_seconds(tmp_path):
    path = _write_log(tmp_path, [
        f"{DAY} 05:00:00.000 | WARNING | x:close:1 - trading gate CLOSED: dirty_orders",
    ])
    got = ee.gate([path], "00:00:00", "23:59:59", DAY)
    assert got["close_count"] == 1 and got["closed_seconds_by_reason"]["dirty_orders"] is None


def test_stale_counts_only_within_window(tmp_path):
    path = _write_log(tmp_path, [
        f"{DAY} 06:00:00.000 | WARNING | x - Price stale for BTC-USDT",
        f"{DAY} 06:00:01.000 | WARNING | x - Ignoring stale ticker ETH-USDT",
        f"{DAY} 07:00:00.000 | WARNING | x - Price stale for ETH-USDT",
    ])
    assert ee.stale([path], "06:00:00", "06:30:00") == 2
    assert ee.stale([path], "07:30:00", "08:00:00") == 0


def test_orders_uses_epoch_column_not_text(tmp_path):
    db = tmp_path / "orders.db"
    con = sqlite3.connect(str(db))
    con.execute("create table orders (create_time REAL, symbol TEXT, side TEXT, status TEXT,"
                " strategy TEXT, quantity REAL, price REAL, reject_reason TEXT)")
    lo = _dt.datetime.strptime(f"{DAY} 08:00:00", "%Y-%m-%d %H:%M:%S").timestamp()
    con.executemany("insert into orders values (?,?,?,?,?,?,?,?)", [
        (lo, "ETH-USDT", "buy", "filled", "spot_grid", 0.01, 1701.58, None),
        (lo + 60, "SUI-USDT-SWAP", "buy", "rejected", "scalping", 2.0, 0.75, "failed"),
        # 窗口外（晚于 until），不得进入
        (lo + 7200, "XRP-USDT-SWAP", "sell", "rejected", "grid", 5.0, 0.9, "failed"),
    ])
    con.commit()
    con.close()
    got = ee.orders(str(db), DAY, "08:00:00", "08:30:00")
    assert got["available"] is True
    assert got["by_status"] == {"filled": 1, "rejected": 1}
    assert [r["t"] for r in got["rows"]] == ["08:00:00", "08:01:00"]
    assert got["rows"][0]["notional"] == 17.0158


def test_jsonl_rows_skips_unparsable_and_out_of_window(tmp_path):
    path = tmp_path / "control_audit.jsonl"
    ts = _dt.datetime.strptime(f"{DAY} 09:00:00", "%Y-%m-%d %H:%M:%S").timestamp()
    path.write_text(
        json.dumps({"ts": ts, "action": "kill_switch_toggle", "result": "applied:proof_verified"})
        + "\nnot-json\n"
        + json.dumps({"ts": ts + 7200, "action": "signal_deferred"}) + "\n",
        encoding="utf-8",
    )
    rows = ee.jsonl_rows(str(path), "08:59:00", "09:30:00")
    assert len(rows) == 1 and rows[0]["action"] == "kill_switch_toggle"
    assert rows[0]["t"] == "09:00:00"


def test_missing_db_and_logs_degrade_without_raising(tmp_path):
    got = ee.build(DAY, "00:00:00", "23:59:59", root=str(tmp_path))
    assert got["orders"]["available"] is False
    assert got["funnel"]["reject_total"] == 0
    assert got["trading_gate"]["close_count"] == 0
    assert got["meta"]["read_only"] is True


def test_load_proof_never_raises_under_test_session():
    """pytest 会话里 `status_file` 禁用默认路径 ⇒ 只能是结构化结论，不能抛。"""
    got = ee.load_proof()
    assert isinstance(got, dict) and "error" not in got
    assert set(("matches_head", "load_proof_complete", "gaps")) <= set(got)
