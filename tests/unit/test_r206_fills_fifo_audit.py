"""r206只读FIFO诊断：实际fillPnl+fee分摊、FIFO开仓lot、orphan与本地偏差。"""
import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "r206_fifo_audit", ROOT / "scripts" / "ops" / "audit_fills_fifo.py")
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _fill(ord_id, side, size, px, fee, pnl, ts, inst="T-USDT-SWAP"):
    return {"ordId": ord_id, "instId": inst, "side": side, "fillSz": str(size),
            "fillPx": str(px), "fee": str(fee), "fillPnl": str(pnl), "ts": ts}


def test_r206_fifo_aggregates_entry_fee_and_partial_fills():
    fills = [
        _fill("entry", "buy", 1, 100, -0.1, 0, 1000),
        _fill("exit1", "sell", 1, 110, -0.05, 10, 2000),
        _fill("entry", "buy", 1, 102, -0.102, 0, 1100),
        _fill("exit2", "sell", 1, 90, -0.05, -10, 3000),
    ]
    out = mod.fifo_truth(fills)
    t = out["truth"]["entry"]
    assert t["contracts"] == 2 and t["closed"] == 2
    assert t["gross"] == 0
    assert t["entry_fee_signed"] == -0.202 and t["exit_fee_signed"] == -0.1
    assert t["net"] == pytest.approx(-0.302) and t["fee_cost"] == pytest.approx(0.302)
    assert t["fully_closed"] is True and t["open_rem"] == 0
    assert t["exit_orders"] == ["exit1", "exit2"] and t["exit_fills"] == 2
    assert out["orphan"] == [] and out["remaining"] == {}


def test_r206_fifo_closes_oldest_lot_first_and_keeps_open_lot_out_of_truth_totals():
    fills = [
        _fill("E1", "buy", 1, 100, -0.1, 0, 1000),
        _fill("E2", "buy", 1, 101, -0.2, 0, 2000),
        _fill("X", "sell", 1, 105, -0.05, 5, 3000),
    ]
    out = mod.fifo_truth(fills)
    assert out["truth"]["E1"]["net"] == pytest.approx(4.85)
    assert out["truth"]["E1"]["fully_closed"] is True
    assert out["truth"]["E2"]["closed"] == 0 and out["truth"]["E2"]["open_rem"] == 1
    assert out["truth"]["E2"]["fully_closed"] is False
    assert out["truth"]["E2"]["net"] == pytest.approx(-0.2)  # entry fee incurred, still open
    assert out["remaining"] == {"T-USDT-SWAP": 1}


def test_r206_fifo_starts_from_flat_and_treats_first_sell_as_short_not_orphan():
    out = mod.fifo_truth([_fill("unknown", "sell", 2, 100, -0.1, 3, 1000)])
    assert out["orphan"] == []
    assert out["truth"]["unknown"]["entry_side"] == "sell"
    assert out["truth"]["unknown"]["contracts"] == 2.0
    assert out["truth"]["unknown"]["fully_closed"] is False
    assert out["remaining"] == {"T-USDT-SWAP": -2.0}


def test_r206_compare_local_reports_mismatch_and_leaves_unlocal_unattributed():
    fills = [
        _fill("E1", "buy", 1, 100, -0.1, 0, 1000),
        _fill("X1", "sell", 1, 105, -0.05, 5, 2000),
        _fill("E2", "buy", 1, 100, -0.1, 0, 3000),
        _fill("X2", "sell", 1, 101, -0.05, 1, 4000),
    ]
    truth = mod.fifo_truth(fills)["truth"]
    rows = [{"trade_id": "E1", "pnl_usdt": 99.0, "strategy_name": "trend"}, {"trade_id": "other"}]
    cmp = mod.compare_local(truth, rows)
    assert cmp["closed"] == 2 and len(cmp["matched"]) == 1
    assert len(cmp["mismatches"]) == 1
    assert cmp["mismatches"][0][0]["net"] == pytest.approx(4.85)
    assert [t["entry_ord"] for t in cmp["unlocal"]] == ["E2"]
    assert [r["trade_id"] for r in cmp["local_not_in_window"]] == ["other"]
