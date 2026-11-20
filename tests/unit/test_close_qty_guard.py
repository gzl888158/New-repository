"""P0-2：平仓数量按交易所实际剩余裁剪 + 止损成交后残仓清尾。"""
import asyncio

import pytest

from execution.order_executor import OrderExecutor
import execution.order_executor._close_qty_guard as guard


def _make_executor(positions, rate=0.01, sweep_enabled=True):
    ex = object.__new__(OrderExecutor)
    ex.config = {"execution": {"residual_sweep_enabled": sweep_enabled}}
    ex._idempotency_enabled = True
    ex._get_positions_checked = lambda: positions
    ex._contracts_to_coins_checked = lambda symbol, contracts: float(contracts) * rate
    ex._submit_order = _Recorder()
    return ex


class _Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, *args):
        self.calls.append(args)
        return {"sCode": "0", "ordId": "sweep-1"}


def test_cap_to_exchange_remaining():
    ex = _make_executor([{"instId": "XRP-USDT-SWAP", "pos": "-64", "posSide": "short"}])
    capped = asyncio.run(ex._cap_close_qty_to_exchange("XRP-USDT-SWAP", "short", 1.4694))
    assert capped == pytest.approx(0.64)


def test_cap_keeps_smaller_requested_qty():
    ex = _make_executor([{"instId": "XRP-USDT-SWAP", "pos": "-64", "posSide": "short"}])
    capped = asyncio.run(ex._cap_close_qty_to_exchange("XRP-USDT-SWAP", "short", 0.5))
    assert capped == pytest.approx(0.5)


def test_cap_fail_open_on_query_none():
    ex = _make_executor(None)
    capped = asyncio.run(ex._cap_close_qty_to_exchange("ARB-USDT-SWAP", "short", 1.01))
    assert capped == pytest.approx(1.01)


def test_cap_zero_when_no_position():
    ex = _make_executor([])
    assert asyncio.run(ex._cap_close_qty_to_exchange("SUI-USDT-SWAP", "short", 0.29)) == 0.0


def test_cap_zero_when_symbol_absent():
    ex = _make_executor([{"instId": "XRP-USDT-SWAP", "pos": "10", "posSide": "long"}])
    assert asyncio.run(ex._cap_close_qty_to_exchange("SUI-USDT-SWAP", "short", 0.29)) == 0.0


def test_cap_ignores_opposite_side_in_hedge_mode():
    ex = _make_executor([
        {"instId": "BTC-USDT-SWAP", "pos": "30", "posSide": "long"},
        {"instId": "BTC-USDT-SWAP", "pos": "-64", "posSide": "short"},
    ])
    capped = asyncio.run(ex._cap_close_qty_to_exchange("BTC-USDT-SWAP", "short", 1.0))
    assert capped == pytest.approx(0.64)


def test_cap_zero_when_target_side_flat_in_hedge_mode():
    ex = _make_executor([
        {"instId": "BTC-USDT-SWAP", "pos": "30", "posSide": "long"},
        {"instId": "BTC-USDT-SWAP", "pos": "0", "posSide": "short"},
    ])
    assert asyncio.run(ex._cap_close_qty_to_exchange("BTC-USDT-SWAP", "short", 1.0)) == 0.0


def test_residual_sweep_ignores_opposite_side_in_hedge_mode():
    ex = _make_executor([
        {"instId": "BTC-USDT-SWAP", "pos": "30", "posSide": "long"},
        {"instId": "BTC-USDT-SWAP", "pos": "0", "posSide": "short"},
    ])
    asyncio.run(ex._sweep_residual_position("BTC-USDT-SWAP", "short"))
    assert ex._submit_order.calls == []


def test_residual_sweep_places_reduce_only_market(monkeypatch):
    monkeypatch.setattr(guard, "SWEEP_SETTLE_SEC", 0.0)
    ex = _make_executor([{"instId": "ARB-USDT-SWAP", "pos": "-56.7", "posSide": "short", "lever": "3"}])
    asyncio.run(ex._sweep_residual_position("ARB-USDT-SWAP", "short"))
    assert len(ex._submit_order.calls) == 1
    args = ex._submit_order.calls[0]
    # (symbol, side, order_type, quantity, price, leverage, pos_side, is_close_signal, clordid)
    assert args[0] == "ARB-USDT-SWAP"
    assert args[1] == "buy"
    assert args[2] == "market"
    assert args[3] == pytest.approx(0.567)
    assert args[7] is True


def test_residual_sweep_skips_when_flat():
    ex = _make_executor([{"instId": "ARB-USDT-SWAP", "pos": "0", "posSide": "short"}])
    asyncio.run(ex._sweep_residual_position("ARB-USDT-SWAP", "short"))
    assert ex._submit_order.calls == []
