"""纸面 broker：费用、FIFO、杠杆/敞口/最小量校验、爆仓与全平。"""
from __future__ import annotations

import pytest

from qbot.broker import OrderRejected, PaperBroker
from qbot.feed import Instrument


def _inst(symbol="BTC-USDT-SWAP"):
    return Instrument(symbol=symbol, ct_val=0.01, lot_sz=0.01, min_sz=0.01,
                      tick_sz=0.1, lever=100.0)


def _broker(equity=1000.0):
    return PaperBroker(initial_equity=equity, taker_fee=0.0005, maker_fee=0.0002,
                       min_notional_usdt=5.0, maintenance_margin_rate=0.005,
                       instruments={"BTC-USDT-SWAP": _inst()})


def _mids(px=50000.0):
    return {"BTC-USDT-SWAP": px}


def _check(br, side, qty, px, mids=None, cap_pct=0.35, lev=3.0, free=0.2):
    br.check_order("BTC-USDT-SWAP", side, qty, px, mids or _mids(px),
                   lev, cap_pct, free)


def test_buy_applies_taker_fee_and_equity():
    br = _broker()
    _check(br, "buy", 0.004, 50000.0)
    fill = br.fill("BTC-USDT-SWAP", "buy", 0.004, 50000.0, kind="taker",
                   strategy="t", tag="x", latency_ms=1.0, ts=1.0, mids=_mids(50000.0))
    assert fill.fee == pytest.approx(0.004 * 50000.0 * 0.0005)
    assert br.cash == pytest.approx(1000.0 - 200.0 - 0.1)
    assert br.equity(_mids(50000.0)) == pytest.approx(999.9)
    assert br.position("BTC-USDT-SWAP") == pytest.approx(0.004)


def test_lot_step_and_min_sz_rejected():
    br = _broker()
    with pytest.raises(OrderRejected, match="lot_step"):
        _check(br, "buy", 0.00405, 50000.0)
    # 细步长合约上才能构造「步长合法但低于最小张数」：lot=0.001, min=0.01
    fine = Instrument(symbol="BTC-USDT-SWAP", ct_val=0.01, lot_sz=0.001,
                      min_sz=0.01, tick_sz=0.1, lever=100.0)
    br2 = PaperBroker(initial_equity=1000.0, taker_fee=0.0005, maker_fee=0.0002,
                      min_notional_usdt=5.0, maintenance_margin_rate=0.005,
                      instruments={"BTC-USDT-SWAP": fine})
    with pytest.raises(OrderRejected, match="below_min_sz"):
        br2.check_order("BTC-USDT-SWAP", "buy", 0.00005, 50000.0, _mids(50000.0),
                        3.0, 0.35, 0.2)


def test_min_notional_rejected():
    br = _broker()
    with pytest.raises(OrderRejected, match="below_min_notional"):
        _check(br, "buy", 0.0001, 40000.0)  # 4 USDT < 5


def test_symbol_cap_rejected():
    br = _broker()
    with pytest.raises(OrderRejected, match="symbol_cap"):
        _check(br, "buy", 0.008, 50000.0)  # 400 > 350


def test_margin_floor_rejected():
    br = _broker()
    # 现货敞口上限放宽到 10× 权益，让保证金规则先触发：
    # 2500 名义 / 3 = 833.3 > 1000*(1-0.2)=800
    with pytest.raises(OrderRejected, match="margin"):
        _check(br, "buy", 0.05, 50000.0, cap_pct=10.0)


def test_fifo_round_trip_net_of_fees():
    br = _broker()
    br.fill("BTC-USDT-SWAP", "buy", 0.004, 50000.0, kind="taker", strategy="s",
            tag="entry", latency_ms=1.0, ts=10.0, mids=_mids(50000.0))
    br.fill("BTC-USDT-SWAP", "sell", 0.004, 51000.0, kind="taker", strategy="s",
            tag="exit", latency_ms=1.0, ts=20.0, mids=_mids(51000.0))
    assert len(br.round_trips) == 1
    trip = br.round_trips[0]
    assert trip.direction == 1
    assert trip.gross == pytest.approx(0.004 * 1000.0)
    assert trip.fees == pytest.approx(0.004 * (50000.0 + 51000.0) * 0.0005)
    assert trip.net == pytest.approx(trip.gross - trip.fees)
    assert br.position("BTC-USDT-SWAP") == pytest.approx(0.0)
    assert br.equity(_mids(51000.0)) == pytest.approx(1000.0 + trip.net)


def test_short_round_trip():
    br = _broker()
    br.fill("BTC-USDT-SWAP", "sell", 0.004, 50000.0, kind="taker", strategy="s",
            tag="entry", latency_ms=1.0, ts=1.0, mids=_mids(50000.0))
    br.fill("BTC-USDT-SWAP", "buy", 0.004, 49000.0, kind="taker", strategy="s",
            tag="exit", latency_ms=1.0, ts=2.0, mids=_mids(49000.0))
    trip = br.round_trips[0]
    assert trip.direction == -1
    assert trip.gross == pytest.approx(0.004 * 1000.0)
    assert trip.net > 0


def test_close_all_flattens_and_charges_taker():
    br = _broker()
    br.fill("BTC-USDT-SWAP", "buy", 0.004, 50000.0, kind="taker", strategy="s",
            tag="entry", latency_ms=1.0, ts=1.0, mids=_mids(50000.0))
    fills = br.close_all({"BTC-USDT-SWAP": (49900.0, 49900.5)}, _mids(49900.0),
                         ts=5.0, reason="qbot_halt")
    assert len(fills) == 1 and fills[0].side == "sell"
    assert abs(br.position("BTC-USDT-SWAP")) < 1e-12
    assert fills[0].kind == "taker"


def test_maintenance_breach_detects_insolvency():
    br = _broker()
    br.fill("BTC-USDT-SWAP", "buy", 0.004, 50000.0, kind="taker", strategy="s",
            tag="entry", latency_ms=1.0, ts=1.0, mids=_mids(50000.0))
    br.cash = -200.0  # 人为穿仓：权益归零，低于维持保证金
    assert br.maintenance_breached(_mids(50000.0)) is True
