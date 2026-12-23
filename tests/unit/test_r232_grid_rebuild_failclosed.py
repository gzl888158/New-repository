"""r232: stale-grid rebuild must fail closed on uncertain position / unconfirmed cancels.

Live evidence 2026-12-23 20:23:24/36: while OKX private API returned 401/50110,
``_rebuild_stale_grid`` treated get_positions() failure (mapped to []) as flat,
ignored cancel_algo_order's failure, popped all 3 live XRP SL/TP entries from
the local cache and cleared the grid state.  The strict check and confirmed
cancel boundary below are deliberately tested with the real async method.
"""
from __future__ import annotations

import asyncio

import pytest

from strategies.grid_strategy import GridStrategy

SYMBOL = "XRP-USDT-SWAP"
PRICE = 0.767
PROTECTION_ATTRS = (
    "_grid_pending_at",
    "_grid_retry_count",
    "_grid_retry_first_ts",
    "_grid_rollback_cooldown",
    "_grid_stale_count",
    "_martingale_state",
    "_trend_mode",
)


class _Client:
    def __init__(self, positions):
        self.positions = positions
        self.calls = 0

    def get_positions_checked(self):
        self.calls += 1
        return self.positions


class _Com:
    def __init__(self, results):
        self._okx_client = self
        self._active_orders = {
            "sl1": {"symbol": SYMBOL, "type": "stop_loss", "is_algo": True},
            "tp1": {"symbol": SYMBOL, "type": "take_profit", "is_algo": True},
            "other": {"symbol": "ETH-USDT-SWAP", "type": "stop_loss", "is_algo": True},
        }
        self.results = list(results)
        self.calls = []
        self.saves = []

    def get_active_orders(self):
        return dict(self._active_orders)

    def cancel_algo_order(self, symbol, order_id):
        self.calls.append((symbol, order_id))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def cancel_order(self, symbol, order_id):
        return self.cancel_algo_order(symbol, order_id)

    def _save_active_orders(self, force=False):
        self.saves.append(force)
        return True


def _host(client, com=None):
    host = GridStrategy.__new__(GridStrategy)
    host.okx_client = client
    # The legacy helper is lossy (None == flat or unknown); r232 adds a strict
    # checked query after it.  Its first call is kept for the r97 off-loop probe.
    host._get_symbol_net_position = lambda _symbol: None
    host._conditional_order_manager = com
    host._stop_loss_orders = {SYMBOL: {"order_id": "sl-local"}}
    host._grids = {SYMBOL: {"levels": [1, 2, 3]}}
    for attr in PROTECTION_ATTRS:
        setattr(host, attr, {SYMBOL: "sentinel"})
    host._volume_profile_cache = {SYMBOL: {"min_price": 0.7, "max_price": 0.8}}
    host._grid_rebuild_cooldown = {}
    builds = []

    async def _build(symbol, current_price=None):
        builds.append((symbol, current_price))

    host._build_grid = _build
    return host, builds


def _assert_all_preserved(host, com):
    assert SYMBOL in host._grids
    assert SYMBOL in host._stop_loss_orders
    assert SYMBOL in host._volume_profile_cache
    for attr in PROTECTION_ATTRS:
        assert SYMBOL in getattr(host, attr), f"{attr} cleared before confirmed cancel"
    assert SYMBOL not in host._grid_rebuild_cooldown
    assert "sl1" in com._active_orders and "tp1" in com._active_orders


def test_unknown_positions_abort_before_any_protection_mutation():
    client = _Client(None)
    com = _Com([True, True])
    host, builds = _host(client, com)

    asyncio.run(host._rebuild_stale_grid(SYMBOL, current_price=PRICE))

    assert client.calls == 1
    assert com.calls == []
    assert builds == []
    _assert_all_preserved(host, com)


def test_still_open_position_aborts_before_any_protection_mutation():
    client = _Client([{"instId": SYMBOL, "pos": "0.04", "avgPx": "0.75"}])
    com = _Com([True, True])
    host, builds = _host(client, com)

    asyncio.run(host._rebuild_stale_grid(SYMBOL, current_price=PRICE))

    assert client.calls == 1
    assert com.calls == []
    assert builds == []
    _assert_all_preserved(host, com)


def test_zero_and_other_symbol_positions_confirm_flat():
    client = _Client([{"instId": SYMBOL, "pos": "0"}, {"instId": "ETH-USDT-SWAP", "pos": "2"}])
    com = _Com([True, True])
    host, builds = _host(client, com)

    asyncio.run(host._rebuild_stale_grid(SYMBOL, current_price=PRICE))

    assert builds == [(SYMBOL, PRICE)]
    assert com.calls == [(SYMBOL, "sl1"), (SYMBOL, "tp1")]
    assert "other" in com._active_orders


def test_malformed_position_for_symbol_is_treated_as_unknown():
    client = _Client([{"instId": SYMBOL, "pos": "not-a-number"}])
    com = _Com([True, True])
    host, builds = _host(client, com)

    asyncio.run(host._rebuild_stale_grid(SYMBOL, current_price=PRICE))

    assert com.calls == []
    assert builds == []
    _assert_all_preserved(host, com)


@pytest.mark.parametrize("results", [
    [False, True],
    [RuntimeError("cancel 401")],
    [True, False],
])
def test_unconfirmed_cancel_aborts_before_clearing_grid_state(results):
    client = _Client([])
    com = _Com(results)
    host, builds = _host(client, com)

    asyncio.run(host._rebuild_stale_grid(SYMBOL, current_price=PRICE))

    assert builds == []
    assert len(com.calls) >= 1
    # Confirmed first cancels may be removed by ConditionalOrderManager; every
    # unconfirmed / not-yet-attempted entry stays registered, and nothing in the
    # grid/strategy state is destroyed.
    for oid in ("sl1", "tp1"):
        if oid not in [call[1] for call in com.calls]:
            assert oid in com._active_orders
    assert SYMBOL in host._grids
    assert SYMBOL in host._stop_loss_orders
    assert SYMBOL in host._volume_profile_cache
    for attr in PROTECTION_ATTRS:
        assert SYMBOL in getattr(host, attr)
    assert SYMBOL not in host._grid_rebuild_cooldown


def test_all_cancellations_confirmed_then_clear_and_rebuild():
    client = _Client([])
    com = _Com([True, True])
    host, builds = _host(client, com)

    asyncio.run(host._rebuild_stale_grid(SYMBOL, current_price=PRICE))

    assert com.calls == [(SYMBOL, "sl1"), (SYMBOL, "tp1")]
    assert [oid for oid in com._active_orders if oid != "other"] == []
    assert "other" in com._active_orders  # different symbol is never touched
    assert com.saves == [True]
    assert SYMBOL not in host._grids
    assert SYMBOL not in host._stop_loss_orders
    assert SYMBOL not in host._volume_profile_cache
    for attr in PROTECTION_ATTRS:
        assert SYMBOL not in getattr(host, attr)
    assert builds == [(SYMBOL, PRICE)]
    assert SYMBOL in host._grid_rebuild_cooldown
