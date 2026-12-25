# -*- coding: utf-8 -*-
"""r257: completeness-recovered closing fills must keep the real algo exit reason.

Live 2026-12-25: SUI/ETH/XRP closing legs were claimed by the 30s fill
completeness sweep seconds before the conditional-order manager persisted the
same fill with actualSide. Every recovered leg was labelled
`authoritative_fill_recovery`, losing whether it was a take-profit or
stop-loss. Matching the fill order id against recent effective algo orders
restores the algo path mapping; unknown lookups stay on the generic label.
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.fill_completeness import RECOVERY_EXIT_REASON, audit_recent_closing_fills

SYM = "SUI-USDT-SWAP"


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


def _fill(*, ord_id, trade_id, ts_ms, side="sell", contracts=6.0, price=0.5908,
          fee=0.0017724, gross=0.0048):
    return {
        "instId": SYM, "ordId": ord_id, "tradeId": trade_id,
        "billId": "bill-" + trade_id, "ts": str(ts_ms),
        "fillSz": str(contracts), "fillPx": str(price),
        "fee": str(-fee), "feeCcy": "USDT", "fillPnl": str(gross),
        "side": side, "posSide": "net", "clOrdId": "O123",
    }


def _runtime(history_getter=None, open_ts=None):
    now = open_ts or datetime.now()
    opened_ms = int(now.timestamp() * 1000)
    snapshot = SimpleNamespace(
        timestamp=now, direction="long", record_id="LONG-1",
        strategy_name="trend", leverage=2, trace_id="evt-1", entry_fee=0.001,
    )
    client = SimpleNamespace(contracts_to_coins=lambda symbol, qty: float(qty))
    if history_getter is not None:
        client.get_algo_order_history = history_getter
    journal = SimpleNamespace(_open_positions={SYM: snapshot}, _okx_client=client)
    ledger = _Ledger()
    runtime = SimpleNamespace(journal=journal, ledger=ledger, _fill_audit_since_ms=0,
                              resume=AsyncMock(return_value="records_synced"))
    return runtime, ledger, opened_ms


@pytest.mark.asyncio
async def test_recovered_stop_loss_leg_keeps_stop_loss_reason():
    runtime, ledger, opened_ms = _runtime(
        lambda **kw: [{"algoId": "A1", "ordId": "SL-ORD", "actualSide": "sl"}])
    fill = _fill(ord_id="SL-ORD", trade_id="T-SL", ts_ms=opened_ms + 1_000)
    result = await audit_recent_closing_fills(runtime, fills=[fill])
    assert result["applied"] == 1
    row = ledger.rows["okx_fill:SL-ORD:T-SL"]
    assert row["exit_reason"] == "stop_loss"
    assert row["payload"]["fill_data"]["exit_reason"] == "stop_loss"
    # Provenance label still records that the sweep recovered this leg.
    assert row["payload"]["fill_data"]["signal_type"] == RECOVERY_EXIT_REASON


@pytest.mark.asyncio
async def test_recovered_take_profit_matches_ord_id_list():
    runtime, ledger, opened_ms = _runtime(
        lambda **kw: [{"algoId": "A2", "ordIdList": ["TP-ORD"], "actualSide": "tp"}])
    fill = _fill(ord_id="TP-ORD", trade_id="T-TP", ts_ms=opened_ms + 1_000)
    result = await audit_recent_closing_fills(runtime, fills=[fill])
    assert result["applied"] == 1
    assert ledger.rows["okx_fill:TP-ORD:T-TP"]["exit_reason"] == "take_profit"


@pytest.mark.asyncio
async def test_unknown_or_missing_history_falls_back_to_generic_reason():
    runtime, ledger, opened_ms = _runtime(
        lambda **kw: [{"algoId": "A3", "ordId": "OTHER", "actualSide": "sl"}])
    fill = _fill(ord_id="UNKNOWN-ORD", trade_id="T-U", ts_ms=opened_ms + 1_000)
    result = await audit_recent_closing_fills(runtime, fills=[fill])
    assert result["applied"] == 1
    assert ledger.rows["okx_fill:UNKNOWN-ORD:T-U"]["exit_reason"] == RECOVERY_EXIT_REASON

    runtime2, ledger2, opened_ms2 = _runtime(history_getter=None)
    fill2 = _fill(ord_id="NO-CLIENT-ORD", trade_id="T-N", ts_ms=opened_ms2 + 1_000)
    await audit_recent_closing_fills(runtime2, fills=[fill2])
    assert ledger2.rows["okx_fill:NO-CLIENT-ORD:T-N"]["exit_reason"] == RECOVERY_EXIT_REASON


@pytest.mark.asyncio
async def test_history_lookup_error_is_fail_closed_and_does_not_block_apply():
    def boom(**kw):
        raise TimeoutError("proxy timeout")

    runtime, ledger, opened_ms = _runtime(boom)
    fill = _fill(ord_id="ERR-ORD", trade_id="T-E", ts_ms=opened_ms + 1_000)
    result = await audit_recent_closing_fills(runtime, fills=[fill])
    assert result["applied"] == 1
    assert ledger.rows["okx_fill:ERR-ORD:T-E"]["exit_reason"] == RECOVERY_EXIT_REASON
