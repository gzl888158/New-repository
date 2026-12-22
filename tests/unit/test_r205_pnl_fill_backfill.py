"""r205：已核验OKX fills -> 真实净PnL白名单回填工具回归（离线纯函数/临时DB）。"""
import importlib.util
import sqlite3
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ops" / "backfill_verified_pnl_from_fills.py"
_spec = importlib.util.spec_from_file_location("r205_backfill", SCRIPT)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _fill(ord_id, inst, side, size, px, fee, pnl, ts):
    return {"ordId": ord_id, "instId": inst, "side": side, "fillSz": str(size),
            "fillPx": str(px), "fee": str(fee), "fillPnl": str(pnl), "ts": ts}


def _synthetic():
    return [
        _fill("entry", "T-USDT-SWAP", "buy", 1, 100, -0.1, 0, 1797840000000),
        _fill("entry", "T-USDT-SWAP", "buy", 1, 102, -0.102, 0, 1797840001000),
        _fill("exit1", "T-USDT-SWAP", "sell", 1, 110, -0.055, 10, 1797840060000),
        _fill("exit2", "T-USDT-SWAP", "sell", 1, 90, -0.045, -10, 1797840120000),
    ]


SPEC = {"entry": {
    "label": "synthetic", "symbol": "T-USDT-SWAP", "contract_value": 1.0, "leverage": 10,
    "exit_orders": ["exit1", "exit2"], "entry_trace_id": "trace-entry-r205"}}


def _schema(con):
    con.execute("""CREATE TABLE trades (trade_id TEXT PRIMARY KEY, entry_price REAL, exit_price REAL,
        quantity REAL, entry_time TEXT, exit_time TEXT, pnl_usdt REAL, fees REAL, pnl REAL, win INTEGER,
        direction_gross_pnl_usdt REAL, direction_realized INTEGER, slippage_cost REAL,
        funding_cost REAL, spread_cost REAL, trace_id TEXT)""")
    con.execute("""CREATE TABLE trade_records (id TEXT PRIMARY KEY, quantity REAL, pnl REAL, fees REAL,
        pnl_percent REAL, margin REAL, leverage INTEGER, create_time TEXT, close_time TEXT,
        filled_price REAL, exit_reason TEXT,
        slippage_cost REAL, funding_cost REAL, spread_cost REAL, trace_id TEXT)""")
    for key, wrong in (("entry", 9.0), ("other", -1.0)):
        con.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, 1.0, 1.0, 9.0, "old", "old", wrong, 0.1, 0.1, 0, 0.1, 0, 0.1, 0.1, 0.1, "old-trace"))
        con.execute("INSERT INTO trade_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, 9.0, wrong, 0.1, 1.0, 1.0, 1, "old", "old", 0.1, 0.1, 0.1, "old-trace", 1.0, "old"))
    con.commit()


def test_r205_roundtrip_uses_all_entry_and_exit_fills():
    truth = mod.summarize_roundtrip(mod.index_fills(_synthetic()), "entry", SPEC["entry"])
    assert truth["quantity"] == pytest.approx(2.0)
    assert truth["entry_price"] == pytest.approx(101.0)
    assert truth["exit_price"] == pytest.approx(100.0)
    assert truth["gross_pnl"] == pytest.approx(0.0)
    assert truth["entry_fee"] == pytest.approx(-0.202)
    assert truth["exit_fee"] == pytest.approx(-0.1)
    assert truth["fee_cost"] == pytest.approx(0.302)
    assert truth["net_pnl"] == pytest.approx(-0.302)
    assert truth["entry_fee_cost"] == pytest.approx(0.202)
    assert truth["exit_fee_cost"] == pytest.approx(0.1)
    assert truth["incremental_pnl"] == pytest.approx(-0.1)
    assert truth["win"] == 0
    assert truth["pnl_ratio"] == pytest.approx(-0.1 / 202.0)
    assert truth["pnl_percent"] == pytest.approx(-0.1 / 20.2 * 100.0)
    assert truth["entry_time"] == "2026-12-21T16:00:00.000000"
    assert truth["exit_time"] == "2026-12-21T16:02:00.000000"
    assert truth["entry_fills"] == 2 and truth["exit_fills"] == 2
    assert truth["entry_trace_id"] == "trace-entry-r205"


def test_r205_roundtrip_fails_closed_on_missing_or_unbalanced_fills():
    fills = mod.index_fills(_synthetic())
    with pytest.raises(ValueError, match="size mismatch"):
        mod.summarize_roundtrip(fills, "entry", {**SPEC["entry"], "exit_orders": ["exit1"]})
    with pytest.raises(ValueError, match="missing exit fills"):
        mod.summarize_roundtrip(fills, "entry", {**SPEC["entry"], "exit_orders": ["exit1", "nope"]})
    with pytest.raises(ValueError, match="symbol mismatch"):
        mod.summarize_roundtrip(fills, "entry", {**SPEC["entry"], "symbol": "OTHER-USDT-SWAP"})


def test_r205_verified_mapping_is_explicit_ten_unique_entries():
    mapping = mod.VERIFIED_ROUNDTRIPS
    assert len(mapping) == 14
    assert len(set(mapping)) == 14
    exits = [o for spec in mapping.values() for o in spec["exit_orders"]]
    assert not (set(mapping) & set(exits))
    assert len(exits) == len(set(exits))
    assert sum(spec["leverage"] == 20 for spec in mapping.values()) == 6
    assert sum(spec["leverage"] == 2 for spec in mapping.values()) == 8
    assert set(mod.ENTRY_TRACES) == set(mapping)
    assert len(set(mod.ENTRY_TRACES.values())) == 14


def test_r205_audit_is_read_only_and_apply_updates_only_whitelist(tmp_path):
    db = tmp_path / "trading.db"
    con = sqlite3.connect(db)
    _schema(con)
    con.close()
    truth = mod.compute_truth(_synthetic(), SPEC)

    audit = mod.reconcile_database(db, truth)
    assert audit["applied"] is False and audit["backup"] is None
    con = sqlite3.connect(db)
    assert con.execute("SELECT pnl_usdt FROM trades WHERE trade_id='entry'").fetchone()[0] == 9.0
    con.close()

    backup = tmp_path / "backup" / "before.db"
    result = mod.reconcile_database(db, truth, apply=True, backup_to=backup)
    assert result["applied"] is True and backup.exists()
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    t = dict(con.execute("SELECT * FROM trades WHERE trade_id='entry'").fetchone())
    r = dict(con.execute("SELECT * FROM trade_records WHERE id='entry'").fetchone())
    assert t["pnl_usdt"] == pytest.approx(-0.1)
    assert t["fees"] == pytest.approx(0.1)
    assert t["win"] == 0 and t["pnl"] == pytest.approx(-0.1 / 202.0)
    assert t["direction_gross_pnl_usdt"] == pytest.approx(0.0)
    assert t["slippage_cost"] == t["funding_cost"] == t["spread_cost"] == 0.0
    assert t["quantity"] == pytest.approx(2.0) and t["entry_price"] == pytest.approx(101.0)
    assert r["pnl"] == pytest.approx(-0.1) and r["fees"] == pytest.approx(0.302)
    assert r["filled_price"] == pytest.approx(100.0)
    assert r["pnl_percent"] == pytest.approx(-0.1 / 20.2 * 100.0)
    assert r["quantity"] == pytest.approx(2.0) and r["margin"] == pytest.approx(20.2)
    assert r["slippage_cost"] == r["funding_cost"] == r["spread_cost"] == 0.0
    assert t["trace_id"] == r["trace_id"] == "trace-entry-r205"
    # 非白名单行绝不触碰
    assert con.execute("SELECT pnl_usdt FROM trades WHERE trade_id='other'").fetchone()[0] == -1.0
    assert con.execute("SELECT pnl FROM trade_records WHERE id='other'").fetchone()[0] == -1.0
    con.close()
    old = sqlite3.connect(backup)
    assert old.execute("SELECT pnl_usdt FROM trades WHERE trade_id='entry'").fetchone()[0] == 9.0
    old.close()
    with pytest.raises(FileExistsError):
        mod.reconcile_database(db, truth, apply=True, backup_to=backup)
