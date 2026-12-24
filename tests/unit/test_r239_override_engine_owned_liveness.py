"""r239: engine-opened ARB long must not be captured by a stale manual ARB short override.

Natural trade evidence 2026-12-24: after entry, 579 guard skips in 20min; a stale
manual_override_positions entry ARB-USDT-SWAP:short (from Dec20) made liveness
re-protect symbol ARB when the engine's own long appeared. Symbol-level guard is
kept for genuine manual positions, but liveness may ignore an engine-owned row
whose side does not match any registered manual side.
"""
from __future__ import annotations

import asyncio
import threading

from kernel.manual_override_liveness import OverrideLiveness, filter_positions_for_manual_liveness
from kernel.manual_override_scope import protected_symbols, set_protected_symbols
from orchestration.scheduler._override_liveness import (
    liveness_loop,
    positions_for_liveness,
    tracker_for,
)
from orchestration.scheduler._risk_gate_sync import RiskGateSyncMixin

ARB = "ARB-USDT-SWAP"


def _row(side="long", pos="1.1", symbol=ARB):
    return {"instId": symbol, "posSide": side, "pos": pos}


def test_engine_owned_opposite_side_row_is_not_manual_presence():
    rows = [_row("long", "1.1")]
    out = filter_positions_for_manual_liveness(
        rows, registered_sides={ARB: {"short"}}, engine_symbols={ARB})
    assert out == []
    assert rows, "input must not be mutated"


def test_genuine_manual_side_still_present_even_when_engine_owns_symbol():
    rows = [_row("long", "1.1"), _row("short", "22.4")]
    out = filter_positions_for_manual_liveness(
        rows, registered_sides={ARB: {"short"}}, engine_symbols={ARB})
    assert out == [_row("short", "22.4")]


def test_same_side_registered_manual_stays_conservatively_present():
    rows = [_row("long", "1.1")]
    out = filter_positions_for_manual_liveness(
        rows, registered_sides={ARB: {"long"}}, engine_symbols={ARB})
    assert out == rows


def test_unknown_ownership_unknown_side_or_malformed_rows_are_kept_fail_closed():
    rows = [_row("long", "1.1")]
    assert filter_positions_for_manual_liveness(
        rows, registered_sides={ARB: {"short"}}, engine_symbols=None) is rows
    assert filter_positions_for_manual_liveness(
        rows, registered_sides={ARB: {"short"}}, engine_symbols={"OTHER"}) == rows
    unknown = [{"instId": ARB, "pos": "not-a-number"}]
    assert filter_positions_for_manual_liveness(
        unknown, registered_sides={ARB: {"short"}}, engine_symbols={ARB}) == unknown
    malformed = ["bad-row"]
    assert filter_positions_for_manual_liveness(
        malformed, registered_sides={ARB: {"short"}}, engine_symbols={ARB}) == malformed


class _Executor:
    def __init__(self, entries):
        self._manual_override_positions = entries
        self.symbols = {v["symbol"] for v in entries.values()}

    def get_manual_override_symbols(self):
        return set(self.symbols)


class _Client:
    def __init__(self, positions):
        self.positions = positions

    def get_positions_checked(self):
        return self.positions


class _Gate:
    def __init__(self, engine_symbols=None):
        self.engine_symbols = engine_symbols
        self.seen = []

    def set_manual_override_symbols(self, symbols):
        self.seen.append(set(symbols))

    def engine_book_symbols(self):
        return self.engine_symbols


class _Host(RiskGateSyncMixin):
    def __init__(self, *, entries, positions, engine_symbols):
        self.order_executor = _Executor(entries)
        self.okx_client = _Client(positions)
        self.risk_gate = _Gate(engine_symbols)
        self.global_risk = _Gate(engine_symbols)
        self.config = {"risk_monitor": {"manual_override_liveness": {
            "enabled": True, "min_absent_hits": 1, "interval_sec": 0.01}}}
        self._tasks = {}

    def _register_task(self, name, coro):
        task = asyncio.create_task(coro)
        self._tasks[name] = task
        return task


ENTRIES = {f"{ARB}:short": {"symbol": ARB, "side": "short", "qty": -22.4}}


def test_scheduler_filter_reads_registered_side_and_engine_book():
    host = _Host(entries=ENTRIES, positions=[_row()], engine_symbols={ARB})
    assert positions_for_liveness(host, [_row()]) == []
    host.global_risk.engine_symbols = None
    assert positions_for_liveness(host, [_row()]) == [_row()]


def test_liveness_loop_releases_engine_owned_stale_override_and_unprotects():
    set_protected_symbols({ARB})
    host = _Host(entries=ENTRIES, positions=[_row()], engine_symbols={ARB})
    host._sync_manual_override_to_risk_gate()
    assert protected_symbols() == {ARB}

    async def run():
        task = asyncio.ensure_future(liveness_loop(host, interval=0.01))
        await asyncio.sleep(0.12)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert tracker_for(host).released_symbols() == {ARB}
    assert protected_symbols() == set()


def test_missing_engine_book_keeps_conservative_symbol_protection():
    host = _Host(entries=ENTRIES, positions=[_row()], engine_symbols=None)
    tracker = OverrideLiveness(enabled=True, min_absent_hits=1)
    tracker.observe(positions=positions_for_liveness(host, [_row()]), symbols={ARB})
    assert tracker.released_symbols() == frozenset()
