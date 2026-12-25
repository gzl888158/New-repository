# -*- coding: utf-8 -*-
"""r256: explicit external/manual fills (empty clOrdId) never enter bot ledger."""
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.fill_completeness import audit_recent_closing_fills

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs/ops/_r256_authoritative_fills_bills.json"
SYM = "CRML-USDT-SWAP"


class _Ledger:
    def __init__(self):
        self.rows = {}
        self.quarantines = {}

    def get(self, key):
        return self.rows.get(key)

    def get_rows_by_ord(self, symbol, ord_id):
        return []

    def enqueue_claim(self, key, **kwargs):
        raise AssertionError("external fill must not be enqueued")

    def quarantine(self, key, **kwargs):
        self.quarantines[key] = kwargs


def _runtime(snapshot=None):
    journal = SimpleNamespace(
        _open_positions={} if snapshot is None else {SYM: snapshot},
        _okx_client=SimpleNamespace(contracts_to_coins=lambda symbol, qty: float(qty)),
    )
    ledger = _Ledger()
    return SimpleNamespace(journal=journal, ledger=ledger, _fill_audit_since_ms=0,
                           resume=AsyncMock(side_effect=AssertionError("must not resume"))), ledger


def _raw_fills():
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))["fills"][SYM]


@pytest.mark.asyncio
async def test_crml_manual_closure_with_snapshot_does_not_partially_close_bot():
    raw = next(x for x in _raw_fills() if x["tradeId"] == "375908")
    assert raw["clOrdId"] == "" and raw["fillSz"] == "179"
    opened = datetime.fromtimestamp(1798161205.778)
    snap = SimpleNamespace(timestamp=opened, direction="long", record_id="external-sync",
                           quantity=192.0, strategy_name="sync", leverage=10, trace_id="")
    runtime, ledger = _runtime(snap)
    result = await audit_recent_closing_fills(runtime, fills=[raw])
    assert result["checked"] == 0 and result["applied"] == 0
    assert result["skipped"] == 1 and result["gaps"] == 0 and result["quarantined"] == 0
    assert ledger.rows == {} and ledger.quarantines == {}
    runtime.resume.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_fill_without_snapshot_is_not_an_uncovered_bot_gap():
    raw = next(x for x in _raw_fills() if x["tradeId"] == "375906")
    runtime, ledger = _runtime()
    result = await audit_recent_closing_fills(runtime, fills=[raw])
    assert result["checked"] == 0 and result["gaps"] == 0 and result["quarantined"] == 0
    assert result["skipped"] == 1 and ledger.rows == {} and ledger.quarantines == {}


@pytest.mark.asyncio
async def test_nonempty_algo_child_client_id_is_not_external():
    raw = next(x for x in _raw_fills() if x["tradeId"] == "375906").copy()
    raw["clOrdId"] = "O4216451531329482755"
    runtime, ledger = _runtime()
    result = await audit_recent_closing_fills(runtime, fills=[raw])
    assert result["checked"] == 1 and result["gaps"] == 1
    assert len(ledger.quarantines) == 1
