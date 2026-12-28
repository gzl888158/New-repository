import asyncio

import pytest

from kernel._r293_io_resilience import (
    maybe_log_proxy_restore,
    maybe_log_slow_patrol_io,
    patrol_fetch_with_retry,
    reset_io_resilience_state,
    startup_sync_timeout,
)
from execution.order_persistence import OrderStartupSynchronizer, TradingGate


def test_slow_patrol_log_threshold_and_rate_limit():
    reset_io_resilience_state()
    assert maybe_log_slow_patrol_io("fetch_open_orders", 0.0, 1.9, now=100) is False
    assert maybe_log_slow_patrol_io("fetch_open_orders", 0.0, 2.5, now=101) is True
    assert maybe_log_slow_patrol_io("fetch_open_orders", 0.0, 3.0, now=110) is False
    assert maybe_log_slow_patrol_io("fetch_open_orders", 0.0, 3.0, now=162) is True
    assert maybe_log_slow_patrol_io("order_store.get_open_orders", 2.1, 0.0, now=162) is True


def test_proxy_restore_log_rate_limit():
    reset_io_resilience_state()
    assert maybe_log_proxy_restore("http://127.0.0.1:7897", now=10) is True
    assert maybe_log_proxy_restore("http://127.0.0.1:7897", now=20) is False
    assert maybe_log_proxy_restore("http://127.0.0.1:7897", now=71) is True


def test_startup_sync_timeout_covers_retries_and_respects_override():
    assert startup_sync_timeout(10, 3, 2) == 42.0
    assert startup_sync_timeout(10, 3, 2, configured_total=50) == 50.0
    assert startup_sync_timeout(10, 3, 2, configured_total=5) == 10.0


class _FakePatrol:
    def __init__(self, effects):
        self.okx_client = object()
        self._patrol_api_timeout = 1.0
        self._effects = list(effects)
        self.calls = 0

    async def _run_patrol_io(self, operation, fn, *args, **kwargs):
        self.calls += 1
        effect = self._effects.pop(0)
        if isinstance(effect, BaseException):
            raise effect
        return effect


@pytest.mark.asyncio
async def test_patrol_fetch_retries_non_timeout_once_then_succeeds():
    svc = _FakePatrol([RuntimeError("connection reset"), []])
    out = await patrol_fetch_with_retry(svc, lambda _: [], object())
    assert out == [] and svc.calls == 2


@pytest.mark.asyncio
async def test_patrol_fetch_timeout_fails_closed_without_retry():
    svc = _FakePatrol([asyncio.TimeoutError()])
    with pytest.raises(asyncio.TimeoutError):
        await patrol_fetch_with_retry(svc, lambda _: [], object())
    assert svc.calls == 1


class _SyncStore:
    def integrity_check(self):
        return True, "ok"

    def backup(self):
        return "tmp/backup.db"

    def get_open_orders(self):
        return []


@pytest.mark.asyncio
async def test_startup_sync_retries_within_budget(monkeypatch):
    calls = {"n": 0}

    def flaky(_client):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("proxy reset")
        return []

    monkeypatch.setattr("execution.order_persistence.fetch_open_orders", flaky)
    gate = TradingGate()
    service = OrderStartupSynchronizer(
        _SyncStore(), gate, object(),
        config={"execution": {"exchange_api_timeout": 0.5},
                "api_retry_times": 2, "api_retry_delay": 0.05},
    )
    result = await service.run()
    assert result["ok"] is True
    assert calls["n"] == 2
    assert gate.is_open()
