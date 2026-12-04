"""延迟模型与被动队列模型。"""
from __future__ import annotations

import random

from qbot.config import LatencyCfg
from qbot.feed import Trade
from qbot.latency import LatencyModel
from qbot.queue import QueueModel


def _lat(**kw):
    base = dict(mode="static", scale=1.0, fixed_overhead_ms=150.0, floor_ms=1000.0,
                max_ms=40000.0, fallback_ms=(2080.0, 6580.0, 32420.0))
    base.update(kw)
    return LatencyCfg(**base)


def test_static_mode_respects_floor_and_max():
    model = LatencyModel(_lat(), rng=random.Random(1))
    for _ in range(200):
        value = model.sample_ms()
        assert 1000.0 <= value <= 40000.0


def test_measured_mode_uses_empirical_rtt():
    model = LatencyModel(_lat(mode="measured"), rtt_source=lambda: [10.0] * 10,
                         rng=random.Random(2))
    # 10*1 + 150 = 160 < floor 1000
    assert model.sample_ms() == 1000.0


def test_measured_falls_back_when_too_few_samples():
    model = LatencyModel(_lat(mode="measured"), rtt_source=lambda: [99999.0],
                         rng=random.Random(3))
    # 只有 1 个样本 → 用 fallback 分布（>=2080）
    assert model.sample_ms() >= 2080.0


def test_max_clamp():
    model = LatencyModel(_lat(mode="static", fallback_ms=(999999.0,), floor_ms=0.0),
                         rng=random.Random(4))
    assert model.sample_ms() == 40000.0


def _trade(side, px, sz, ts=1000):
    return Trade(trade_id=f"{side}-{px}-{sz}-{ts}", px=px, sz=sz, side=side, ts_ms=ts)


def test_queue_consumes_ahead_before_fill():
    qm = QueueModel()
    order = qm.place("o1", "BTC-USDT-SWAP", "buy", 100.0, 4.0,
                     top_size_base=10.0, depth_fraction=0.5, ts=1.0, strategy="maker")
    assert order.queue_ahead == 5.0
    fills = qm.on_trades(order, [_trade("sell", 100.0, 2.0)], ct_val=1.0)
    assert fills == []
    assert order.queue_ahead == 3.0
    fills = qm.on_trades(order, [_trade("sell", 100.0, 5.0)], ct_val=1.0)
    assert sum(f[0] for f in fills) == 2.0
    assert order.filled == 2.0


def test_queue_ignores_wrong_side_and_price():
    qm = QueueModel()
    order = qm.place("o2", "X", "buy", 100.0, 1.0, 0.0, 0.0, ts=1.0, strategy="m")
    assert qm.on_trades(order, [_trade("buy", 100.0, 10.0)], 1.0) == []
    assert qm.on_trades(order, [_trade("sell", 100.5, 10.0)], 1.0) == []


def test_queue_sell_side():
    qm = QueueModel()
    order = qm.place("o3", "X", "sell", 100.0, 1.0, 0.0, 0.0, ts=1.0, strategy="m")
    assert qm.on_trades(order, [_trade("sell", 101.0, 5.0)], 1.0) == []
    fills = qm.on_trades(order, [_trade("buy", 100.0, 5.0)], 1.0)
    assert sum(f[0] for f in fills) == 1.0 and order.done


def test_queue_ct_val_conversion():
    qm = QueueModel()
    order = qm.place("o4", "BTC-USDT-SWAP", "buy", 100.0, 0.05,
                     0.0, 0.0, ts=1.0, strategy="m")
    # 1 张 * ctVal 0.01 = 0.01 基础币
    fills = qm.on_trades(order, [_trade("sell", 100.0, 3.0)], 0.01)
    assert sum(f[0] for f in fills) == 0.03
