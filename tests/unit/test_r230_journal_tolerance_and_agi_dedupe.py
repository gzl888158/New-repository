"""r230: live XRP float-dust close leak replay + AGI duplicate param target arbitration."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


SYM = "XRP-USDT-SWAP"


def _cfg(db_path):
    return {"sqlite": {"db_path": str(db_path)},
            "trading": {"total_capital": 100.0, "min_hold_minutes": 10,
                        "trend_allocation": 1.0, "max_concurrent_positions": 10}}


def _rec(rec_id, qty, price, fees):
    return {
        "id": rec_id, "symbol": SYM, "strategy_name": "trend", "side": "long",
        "order_type": "limit", "signal_type": "trend_entry", "quantity": qty,
        "price": price, "filled_price": price, "leverage": 2,
        "margin": qty * price / 2, "pnl": 0.0, "pnl_percent": 0.0, "fees": fees,
        "slippage_cost": 0.0, "funding_cost": 0.0, "spread_cost": 0.0,
        "status": "open", "exit_reason": "manual",
        "create_time": datetime.now() - timedelta(minutes=1), "trace_id": "trace-r230",
    }


def _row(storage, table, key_col, key):
    conn = storage.get_connection()
    try:
        r = conn.execute(text(f"SELECT * FROM {table} WHERE {key_col}=:k"), {"k": key}).mappings().first()
        return dict(r) if r else None
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_r230_live_xrp_float_dust_fully_closes_and_next_entry_has_no_leak(tmp_path):
    """First lifecycle 7.000000000000001 -3 -4 leaves 8.88e-16. Must fully close
    (delete snapshot) and next entry must start with closed_quantity=0.

    Values are OKX fills truth for order 4211406675225849857 / 4211407189011312641:
    entry 0.07 contracts @0.7734 fee0.0027069; exit @0.7735 fillPnl0.0007 fee0.00270725.
    """
    storage = SQLiteStorage(_cfg(tmp_path / "r230.db"))
    first = _rec("rec-first", 7.000000000000001, 0.7706, 0.0026971)
    assert storage.save_trade_record(first)
    journal = TradeJournal(_cfg(tmp_path / "r230.db"), storage, None)
    assert journal._open_positions[SYM].quantity == pytest.approx(7.000000000000001)
    # partial TP3 (truth: gross .0021, fee .00115695), then ghost/bill last 4.
    await journal._reduce_position(
        SYM, 0.7713, 3.0, 2, 0.00115695, "tp_tp1", "t1",
        pnl_override=0.00094305, gross_override=0.0021, authoritative_fill=True)
    snap = journal._open_positions[SYM]
    assert snap.quantity == pytest.approx(4.000000000000001, rel=0, abs=1e-12)
    # Last 4 coins (ghost-bill delta path shares _reduce_position; authoritative fill
    # here also updates the open record exactly like the first leg did).
    await journal._reduce_position(
        SYM, 0.7709, 4.0, 2, 0.0015418, "recovered_close", "t1",
        pnl_override=-0.0003418, gross_override=0.0012,
        allow_early_close=True, authoritative_fill=True)
    # Pre-r230 this took the partial branch and left the snapshot with 8.88e-16.
    # Fixed contract: closed means gone from _open_positions.
    assert SYM not in journal._open_positions, "float-dust close must delete snapshot"
    r = _row(storage, "trade_records", "id", "rec-first")
    assert r["status"] == "closed" and r["exit_reason"] == "recovered_close"
    assert r["quantity"] == pytest.approx(7.0)
    assert r["pnl"] == pytest.approx(0.00060125)
    assert r["fees"] == pytest.approx(0.00539585)

    # Next entry must be a fresh snapshot, not an _add_to_position onto a zombie.
    second = _rec("rec-second", 7.0, 0.7734, 0.0027069)
    assert storage.save_trade_record(second)
    await journal._open_position("rec-second", SYM, "trend", "long", 0.7734, 7.0, 2,
                                 0.0027069, "trend_entry", "t2")
    snap2 = journal._open_positions[SYM]
    assert snap2.closed_quantity == 0.0 and snap2.realized_pnl_usdt == 0.0
    assert snap2.total_fees == 0.0 and snap2.direction_gross_pnl_usdt == 0.0
    await journal._reduce_position(
        SYM, 0.7735, 7.0, 2, 0.00270725, "dynamic_tp2_sl_uplift_stop", "t2",
        pnl_override=-0.00200725, gross_override=0.0007, authoritative_fill=True)
    assert SYM not in journal._open_positions
    r2 = _row(storage, "trade_records", "id", "rec-second")
    tr2 = _row(storage, "trades", "trade_id", "rec-second")
    assert r2["status"] == "closed" and r2["exit_reason"] == "dynamic_tp2_sl_uplift_stop"
    assert r2["quantity"] == pytest.approx(7.0)
    assert r2["pnl"] == pytest.approx(-0.00200725)
    assert r2["fees"] == pytest.approx(0.0027069 + 0.00270725)
    assert r2["filled_price"] == pytest.approx(0.7735)
    assert tr2["quantity"] == pytest.approx(7.0), "must not inherit 14 from prior lifecycle"
    assert tr2["pnl_usdt"] == pytest.approx(-0.00200725)
    assert tr2["fees"] == pytest.approx(0.00270725), "trades.fees stays exit-only"
    assert tr2["direction_gross_pnl_usdt"] == pytest.approx(0.0007)
    assert tr2["exit_reason"] == "dynamic_tp2_sl_uplift_stop"


def test_r230_param_adjust_dedupe_keeps_most_conservative_per_target():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "action_reconciliation": {"enabled": True}}})
    actions = [
        {"type": "param_adjust", "strategy": "trend", "param": "leverage",
         "value": 2.0, "reason": "declining"},
        {"type": "param_adjust", "strategy": "trend", "param": "leverage",
         "value": 1.0, "reason": "sharpe"},
        {"type": "param_adjust", "strategy": "trend", "param": "leverage",
         "value": 1.0, "reason": "profit_factor"},
        {"type": "param_adjust", "strategy": "ema_trend", "param": "leverage",
         "value": 3.0, "reason": "other"},
        {"type": "param_adjust", "symbol": "XRP-USDT-SWAP", "param": "leverage",
         "value": 2.0, "reason": "symbol-high"},
        {"type": "param_adjust", "symbol": "XRP-USDT-SWAP", "param": "leverage",
         "value": 1.0, "reason": "symbol-low"},
        {"type": "alert_action", "alert_type": "x", "detail": "kept"},
    ]
    kept = orch._reconcile_actions(actions)
    params = [a for a in kept if a["type"] == "param_adjust"]
    assert [(p.get("strategy"), p.get("symbol"), p["value"]) for p in params] == [
        ("trend", None, 1.0), ("ema_trend", None, 3.0), (None, "XRP-USDT-SWAP", 1.0)]
    trend = next(p for p in params if p.get("strategy") == "trend")
    assert trend["reason"] == "sharpe", "ties keep the first (stable order)"
    assert sum(1 for a in kept if a["type"] == "alert_action") == 1
    dropped = orch._last_reconciliation["dropped"]
    assert len(dropped) == 3
    assert all(d["dropped_reason"] == "param_adjust_dedup" for d in dropped)


def test_r230_param_adjust_dedupe_order_independent():
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "action_reconciliation": {"enabled": True}}})
    actions = [
        {"type": "param_adjust", "strategy": "trend", "param": "leverage", "value": 1.0},
        {"type": "param_adjust", "strategy": "trend", "param": "leverage", "value": 2.0},
    ]
    kept = orch._reconcile_actions(actions)
    assert len(kept) == 1 and kept[0]["value"] == 1.0
