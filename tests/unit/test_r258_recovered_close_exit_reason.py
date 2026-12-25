# -*- coding: utf-8 -*-
"""r258: ghost-bill recovered closes must keep the real algo exit reason.

Live 2026-12-25 audit: 45/117 trades in 14 days carried the generic
`recovered_close` label although their OKX closing bills still had the closing
ordId. Matching those ordIds against effective algo orders reuses the r257
mapping (tp -> take_profit, sl -> stop_loss) and keeps the generic label
whenever the lookup is unknown, mixed or fails.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from kernel.exit_reason_attribution import resolve_bill_exit_reason
from execution.order_executor import OrderExecutor
import execution.order_executor._ghost_bill_accumulation as ghost_mod

SYM = "SUI-USDT-SWAP"


def _candidate(ord_id, pnl=0.5, fee=-0.01, sz=5.0, px=0.6):
    raw = {"ordId": ord_id} if ord_id else {}
    return (SYM, "long", datetime.now(), pnl, fee, px, sz, raw)


def _client(history=None, fail=False):
    class _C:
        def __init__(self):
            self.history_calls = 0

        def get_algo_order_history(self, symbol=None, state=None):
            self.history_calls += 1
            if fail:
                raise TimeoutError("proxy timeout")
            return list(history or [])
    return _C()


# ── pure resolver ──────────────────────────────────────────────────────────

def test_bill_stop_loss_resolved_from_raw_ord_id():
    cands = [_candidate("SL-ORD")]
    client = _client([{"ordId": "SL-ORD", "actualSide": "sl"}])
    assert resolve_bill_exit_reason(client, SYM, cands, [0], "recovered_close") == "stop_loss"


def test_bill_take_profit_resolved_from_ord_id_list():
    cands = [_candidate("TP-ORD")]
    client = _client([{"ordIdList": ["TP-ORD"], "actualSide": "tp"}])
    assert resolve_bill_exit_reason(client, SYM, cands, [0], "recovered_close") == "take_profit"


def test_bill_mixed_tp_sl_keeps_fallback():
    cands = [_candidate("TP-ORD"), _candidate("SL-ORD")]
    client = _client([
        {"ordId": "TP-ORD", "actualSide": "tp"},
        {"ordId": "SL-ORD", "actualSide": "sl"},
    ])
    assert resolve_bill_exit_reason(client, SYM, cands, [0, 1], "recovered_close") == "recovered_close"


def test_bill_without_ord_id_or_lookup_failure_keeps_fallback():
    assert resolve_bill_exit_reason(_client([]), SYM, [_candidate("")], [0], "recovered_close") == "recovered_close"
    assert resolve_bill_exit_reason(
        _client(fail=True), SYM, [_candidate("SL-ORD")], [0], "recovered_close") == "recovered_close"
    assert resolve_bill_exit_reason(
        _client([{"ordId": "OTHER", "actualSide": "sl"}]), SYM,
        [_candidate("SL-ORD")], [0], "recovered_close") == "recovered_close"


def test_bill_lookup_cached_per_symbol():
    client = _client([{"ordId": "SL-ORD", "actualSide": "sl"}])
    cache = {}
    cands = [_candidate("SL-ORD")]
    assert resolve_bill_exit_reason(client, SYM, cands, [0], "recovered_close", cache) == "stop_loss"
    assert resolve_bill_exit_reason(client, SYM, cands, [0], "recovered_close", cache) == "stop_loss"
    assert client.history_calls == 1


# ── ghost backfill integration ─────────────────────────────────────────────

class _BillClient:
    def __init__(self, bills, history=None):
        self._bills = bills
        self._history = history or []
        self.history_calls = 0

    def get_all_bills_paginated(self, **kwargs):
        return list(self._bills)

    def coin_to_contracts(self, symbol, qty):
        return 1.0

    def get_algo_order_history(self, symbol=None, state=None):
        self.history_calls += 1
        return list(self._history)


class _GhostStorage:
    def __init__(self, records):
        self.records = [dict(r) for r in records]
        self.updates = []

    def update_trade_record(self, rec_id, update):
        self.updates.append((rec_id, dict(update)))
        return True


def _open_record():
    return {
        "id": "REC-258", "symbol": SYM, "side": "long", "strategy_name": "trend",
        "quantity": 5.0, "price": 0.58, "filled_price": 0.58, "leverage": 2,
        "margin": 1.45, "pnl": 0.0, "fees": 0.0, "status": "open",
        "create_time": datetime.now() - timedelta(hours=1), "trace_id": "evt-1",
    }


def _bill(ord_id, pnl=0.5, fee=-0.01, sz=5.0, px=0.6, side="sell", pos_side="long"):
    return {
        "instId": SYM, "side": side, "posSide": pos_side, "subType": "5",
        "pnl": str(pnl), "fee": str(fee), "sz": str(sz), "px": str(px),
        "ts": str(int((datetime.now() - timedelta(minutes=5)).timestamp() * 1000)),
        "ordId": ord_id,
    }


def _ghost_executor(bills, history):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex.okx_client = _BillClient(bills, history)
    ex.sqlite_storage = _GhostStorage([_open_record()])
    ex._consumed_ghost_bill_keys = set()
    return ex


@pytest.mark.asyncio
async def test_ghost_backfill_writes_resolved_stop_loss_reason():
    ex = _ghost_executor([_bill("SL-ORD")], [{"ordId": "SL-ORD", "actualSide": "sl"}])
    await ex._close_ghosts_with_bill_backfill({f"{SYM}:long": [ex.sqlite_storage.records[0]]})
    assert ex.sqlite_storage.updates, "ghost record should be closed"
    assert ex.sqlite_storage.updates[-1][1]["exit_reason"] == "stop_loss"


@pytest.mark.asyncio
async def test_ghost_backfill_mixed_reasons_keeps_recovered_close():
    bills = [_bill("TP-ORD", sz=3.0, px=0.61), _bill("SL-ORD", sz=3.0, px=0.59)]
    history = [
        {"ordId": "TP-ORD", "actualSide": "tp"},
        {"ordId": "SL-ORD", "actualSide": "sl"},
    ]
    ex = _ghost_executor(bills, history)
    await ex._close_ghosts_with_bill_backfill({f"{SYM}:long": [ex.sqlite_storage.records[0]]})
    assert ex.sqlite_storage.updates[-1][1]["exit_reason"] == "recovered_close"


@pytest.mark.asyncio
async def test_ghost_ledger_path_receives_resolved_reason(monkeypatch):
    captured = {}

    async def fake_apply(**kwargs):
        captured.update(kwargs)
        return {"status": "applied", "delta_pnl": 0.5, "delta_fee": 0.01, "delta_qty": 5.0}

    monkeypatch.setattr(ghost_mod, "apply_ghost_bills_with_ledger", fake_apply)
    ex = _ghost_executor([_bill("TP-ORD")], [{"ordId": "TP-ORD", "actualSide": "tp"}])
    ex._fill_ledger = object()
    await ex._close_ghosts_with_bill_backfill({f"{SYM}:long": [ex.sqlite_storage.records[0]]})
    assert captured.get("exit_reason") == "take_profit"
