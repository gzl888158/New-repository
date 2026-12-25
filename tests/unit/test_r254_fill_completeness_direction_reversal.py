# -*- coding: utf-8 -*-
"""r254: old opposite-side fill from prior lifecycle must not close a new snapshot.

Live XRP 2026-12-25: long closed at 06:56:22; short opened 06:56:52. The
completeness sweep saw the old long-entry BUY (06:54:22) in recent fills, and
because BUY closes SHORT it applied that 2.5-minute-old fill as the short's
close. It removed the short snapshot; the true BUY exits at 06:57:04 and
07:01:05 were then quarantined no_journal_snapshot.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.fill_completeness import audit_recent_closing_fills

SYM = "XRP-USDT-SWAP"


class _Ledger:
    def __init__(self):
        self.rows = {}

    def get(self, key):
        return self.rows.get(key)

    def get_rows_by_ord(self, symbol, ord_id):
        return []

    def enqueue_claim(self, key, **kwargs):
        row = {"status": "pending", "claim_key": key, **kwargs}
        self.rows[key] = row
        return True, row


def _fill(*, ord_id, trade_id, ts_ms, contracts, price, fee, gross):
    return {
        "instId": SYM, "ordId": ord_id, "tradeId": trade_id,
        "billId": "bill-" + trade_id, "ts": str(ts_ms),
        "fillSz": str(contracts), "fillPx": str(price),
        "fee": str(-fee), "feeCcy": "USDT", "fillPnl": str(gross),
        "side": "buy", "posSide": "net",
    }


@pytest.mark.asyncio
async def test_old_buy_entry_does_not_close_newly_opened_short_snapshot():
    now = datetime.now()
    opened_ms = int(now.timestamp() * 1000)
    snapshot = SimpleNamespace(
        timestamp=now, direction="short", record_id="SHORT-NEW",
        strategy_name="trend", leverage=2, trace_id="short-trace",
        entry_fee=0.00283605,
    )
    client = SimpleNamespace(contracts_to_coins=lambda symbol, qty: float(qty) * 100.0)
    journal = SimpleNamespace(_open_positions={SYM: snapshot}, _okx_client=client)
    ledger = _Ledger()
    runtime = SimpleNamespace(
        journal=journal, ledger=ledger, _fill_audit_since_ms=0,
        resume=AsyncMock(return_value="records_synced"),
    )
    old_entry = _fill(
        ord_id="OLD-LONG-ENTRY", trade_id="OLD-LONG-T", ts_ms=opened_ms - 150_000,
        contracts=0.07, price=0.8112, fee=0.00113568, gross=0.0,
    )
    real_exit = _fill(
        ord_id="REAL-SHORT-EXIT", trade_id="REAL-SHORT-T", ts_ms=opened_ms + 12_000,
        contracts=0.02, price=0.8104, fee=0.0008104, gross=-0.0002,
    )
    result = await audit_recent_closing_fills(runtime, fills=[old_entry, real_exit])

    assert result["applied"] == 1
    assert list(ledger.rows) == ["okx_fill:REAL-SHORT-EXIT:REAL-SHORT-T"]
    runtime.resume.assert_awaited_once_with("okx_fill:REAL-SHORT-EXIT:REAL-SHORT-T")


@pytest.mark.asyncio
async def test_closing_fill_just_before_journal_snapshot_within_grace_still_applies():
    """Journal writes a couple seconds after exchange fill; genuine fast exits must pass."""
    now = datetime.now()
    opened_ms = int(now.timestamp() * 1000)
    snapshot = SimpleNamespace(
        timestamp=now, direction="long", record_id="LONG-NEW",
        strategy_name="trend", leverage=2, trace_id="long-trace", entry_fee=0.001,
    )
    client = SimpleNamespace(contracts_to_coins=lambda symbol, qty: float(qty) * 100.0)
    journal = SimpleNamespace(_open_positions={SYM: snapshot}, _okx_client=client)
    ledger = _Ledger()
    runtime = SimpleNamespace(journal=journal, ledger=ledger, _fill_audit_since_ms=0,
                              resume=AsyncMock(return_value="records_synced"))
    # Snapshot timestamp is journal time; immediate exchange exit 2s earlier
    # is still for this position and within the explicit skew tolerance.
    fast_exit = _fill(
        ord_id="REAL-LONG-EXIT", trade_id="REAL-LONG-T", ts_ms=opened_ms - 2_000,
        contracts=0.07, price=0.8100, fee=0.001, gross=0.001,
    )
    fast_exit["side"] = "sell"
    result = await audit_recent_closing_fills(runtime, fills=[fast_exit])
    assert result["applied"] == 1
    assert "okx_fill:REAL-LONG-EXIT:REAL-LONG-T" in ledger.rows


@pytest.mark.asyncio
async def test_snapshot_without_timestamp_cannot_be_closed_by_sweep():
    snapshot = SimpleNamespace(direction="short", record_id="NO-TS",
                               timestamp=None, strategy_name="trend",
                               leverage=2, trace_id="")
    client = SimpleNamespace(contracts_to_coins=lambda symbol, qty: float(qty) * 100.0)
    journal = SimpleNamespace(_open_positions={SYM: snapshot}, _okx_client=client)
    ledger = _Ledger()
    runtime = SimpleNamespace(journal=journal, ledger=ledger, _fill_audit_since_ms=0,
                              resume=AsyncMock(return_value="records_synced"))
    closing = _fill(ord_id="BUY", trade_id="T", ts_ms=int(datetime.now().timestamp() * 1000),
                    contracts=0.05, price=0.8099, fee=0.0004, gross=0.002)
    result = await audit_recent_closing_fills(runtime, fills=[closing])
    assert result["applied"] == 0
    assert ledger.rows == {}
