"""#62：巡检拉取挂单超时改走独立的 patrol_api_timeout（默认回落 exchange_api_timeout）。

只改 `order_persistence.py:1042` 那一处 fetch_open_orders（引发 patrol_api_failed 高频关闸的
调用点），其余网络调用（resolve_missing 等）与风控/执行器仍用 exchange_api_timeout=10s。
这是把「巡检」与「账户级风控强平」的超时预算解耦，避免一刀切放宽把风控失败判定也放慢 50%。

改前必红：实现前 `OrderStartupSynchronizer` 没有 `_patrol_api_timeout` 属性，
且 `_patrol_once` 的 fetch 超时用的是 `_exchange_api_timeout`。
"""
import asyncio

import pytest

import execution.order_persistence as op
from execution.order_persistence import OrderPatrolService


class _Store:
    def __init__(self):
        self.get_open_orders = lambda: []


def _make(config=None):
    return OrderPatrolService(_Store(), op.TradingGate(), object(), config=config)


def test_patrol_timeout_defaults_to_exchange_timeout():
    service = _make({"execution": {"exchange_api_timeout": 10.0}})
    assert service._patrol_api_timeout == 10.0


def test_patrol_timeout_overrides_but_exchange_unchanged():
    service = _make({"execution": {"exchange_api_timeout": 10.0, "patrol_api_timeout": 15.0}})
    assert service._patrol_api_timeout == 15.0
    assert service._exchange_api_timeout == 10.0


@pytest.mark.asyncio
async def test_patrol_fetch_uses_patrol_timeout(monkeypatch):
    service = _make({"execution": {"exchange_api_timeout": 10.0, "patrol_api_timeout": 15.0}})
    seen = {}

    async def fake_run_io(operation, fn, *args, **kwargs):
        seen[operation] = kwargs.get("timeout")
        return []

    monkeypatch.setattr(service, "_run_patrol_io", fake_run_io)
    monkeypatch.setattr(service, "apply_patrol_gate", _noop_gate)

    await service._patrol_once()

    assert seen["fetch_open_orders"] == 15.0
    assert seen["order_store.get_open_orders"] == service._db_io_timeout


async def _noop_gate(mismatches, in_flight):
    return None
