"""r133 纸面镜像 MVP（shadow/mirror/off）红绿验证。"""
import json
import os

import pytest
from unittest.mock import MagicMock

from execution.order_executor import OrderExecutor
from execution.order_queue import OrderQueue
from execution.shadow_mirror import ShadowMirror, load_shadow_mirror
from core.local_client import LocalOKXClient


def _config():
    return {
        "execution": {
            "rate_limit": {"rest_requests_per_second": 10},
            "retry_attempts": 2,
            "slippage_tolerance": 0.01,
            "idempotency_enabled": False,
            "dead_letter_persistence": {"enabled": False},
        },
        "trading": {"total_capital": 100000.0, "taker_fee_rate": 0.0005, "max_concurrent_positions": 12},
        "adaptive_tp_sl": {"enabled": False},
    }


def _executor():
    config = _config()
    client = LocalOKXClient({"symbols": ["BTC-USDT-SWAP"], "seed": 1}, seed=1)
    ex = OrderExecutor(config, client, MagicMock(), MagicMock())
    ex.set_order_queue(OrderQueue(config))
    return ex, client


def _order(trace_id="trc_shadow"):
    return {
        "symbol": "BTC-USDT-SWAP",
        "direction": "long",
        "side": "buy",
        "price": 30000.0,
        "quantity": 0.01,
        "leverage": 10,
        "strategy_name": "grid",
        "signal_type": "grid_trade",
        "order_type": "market",
        "order_id": "ord_shadow_1",
        "trace_id": trace_id,
    }


async def _submit_and_execute(ex, order_data):
    ok = await ex.execute_order(order_data)
    assert ok is True
    dequeued = await ex._order_queue.get_next_order()
    assert dequeued is not None
    await ex._execute_order(dequeued)


class _RecordingStore:
    def __init__(self):
        self.calls = []

    def transition_status(self, trace_id, new_status, exchange_order_id=None,
                          filled_quantity=None, **extra):
        self.calls.append({
            "trace_id": trace_id,
            "status": getattr(new_status, "value", str(new_status)),
            "extra": extra,
        })
        return True


def _lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


@pytest.mark.asyncio
async def test_off_mode_is_inert(tmp_path):
    ex, client = _executor()
    path = str(tmp_path / "shadow.jsonl")
    ex._shadow_mirror = ShadowMirror(path=path, mode="off")

    await _submit_and_execute(ex, _order())

    assert len(client._orders) == 1, "off 模式必须照常下单"
    assert _lines(path) == [], "off 模式不得写影子账本"


@pytest.mark.asyncio
async def test_shadow_mode_records_without_exchange_order(tmp_path):
    ex, client = _executor()
    path = str(tmp_path / "shadow.jsonl")
    ex._shadow_mirror = ShadowMirror(path=path, mode="shadow")
    store = _RecordingStore()
    ex._order_store = store

    await _submit_and_execute(ex, _order("trc_shadow_1"))

    assert len(client._orders) == 0, "shadow 模式不得产生交易所委托"
    assert len(ex._active_orders) == 0
    rej = [c for c in store.calls if c["status"] == "rejected"]
    assert rej and rej[-1]["extra"].get("reject_reason") == "shadow_mode"

    rows = _lines(path)
    assert len(rows) == 1
    row = rows[0]
    assert row["mode"] == "shadow"
    assert row["trace_id"] == "trc_shadow_1"
    assert row["symbol"] == "BTC-USDT-SWAP"
    assert row["quantity"] == pytest.approx(0.01)
    assert row["price"] == pytest.approx(30000.0)
    assert row["reduce_only"] is False


@pytest.mark.asyncio
async def test_mirror_mode_records_and_still_places(tmp_path):
    ex, client = _executor()
    path = str(tmp_path / "shadow.jsonl")
    ex._shadow_mirror = ShadowMirror(path=path, mode="mirror")

    await _submit_and_execute(ex, _order("trc_mirror_1"))

    assert len(client._orders) == 1, "mirror 模式必须照常下单"
    rows = _lines(path)
    assert len(rows) == 1 and rows[0]["mode"] == "mirror"
    assert rows[0]["trace_id"] == "trc_mirror_1"


def test_load_shadow_mirror_config_and_env(monkeypatch):
    m = load_shadow_mirror({"execution": {"shadow_mirror": {"enabled": True, "path": "x.jsonl"}}})
    assert m.mode == "shadow" and m.is_enabled()
    m2 = load_shadow_mirror({"execution": {"shadow_mirror": {"mode": "mirror"}}})
    assert m2.mode == "mirror"
    m3 = load_shadow_mirror({})
    assert m3.mode == "off" and not m3.is_enabled()
    monkeypatch.setenv("OKXQT_SHADOW_MIRROR", "shadow")
    m4 = load_shadow_mirror({"execution": {"shadow_mirror": {"mode": "off"}}})
    assert m4.mode == "shadow"
