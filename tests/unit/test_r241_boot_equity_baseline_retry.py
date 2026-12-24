# -*- coding: utf-8 -*-
"""r241: transient boot baseline read failure should not permanently self-lock trading.

The operator-resume contract (#354) remains intact: these retries happen only
inside startup before the sticky equity self-lock has been engaged. Once
start() has failed all attempts and engaged the lock, baseline recovery still
never clears the pause automatically.
"""
import asyncio
import json
import os
from unittest.mock import MagicMock

import pytest

from risk.global_risk import GlobalRiskControl
from utils.pause_ownership import EQUITY_SELF_PAUSE_REASON, OPERATOR_CLAIM_PREFIX


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _cfg():
    return {
        "trading": {
            "max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.025,
            "weekly_max_loss": 0.06, "max_consecutive_losses": 5, "total_capital": 44,
        },
        "risk": {
            "margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
            "circuit_breakers": {
                "btc_movement_threshold": 0.08, "btc_movement_window": 300,
                "liquidation_volume_threshold": 100, "liquidation_window": 300,
                "api_timeout": 30, "network_timeout": 30,
            },
        },
        "sqlite": {"db_path": ":memory:"},
    }


def _risk():
    r = GlobalRiskControl(_cfg(), MagicMock(), MagicMock())
    # Keep retry tests instantaneous without patching process-wide asyncio.
    r._BOOT_EQUITY_RETRY_DELAYS = (0.0, 0.0)
    return r


async def _park_monitor():
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_start_retries_transient_false_initialize_before_self_lock(monkeypatch):
    r = _risk()
    calls = []

    async def fake_initialize():
        calls.append(1)
        r._equity_initialized = len(calls) >= 2
        return len(calls) >= 2

    monkeypatch.setattr(r, "_initialize_equity", fake_initialize)
    monkeypatch.setattr(r, "_monitor_loop", _park_monitor)
    await r.start()
    try:
        assert len(calls) == 2
        assert r._equity_initialized is True
        assert r._is_paused is False and r._pause_reason is None
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_start_retries_transient_exception_before_self_lock(monkeypatch):
    r = _risk()
    calls = []

    async def fake_initialize():
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("proxy handshake timed out")
        r._equity_initialized = True
        return True

    monkeypatch.setattr(r, "_initialize_equity", fake_initialize)
    monkeypatch.setattr(r, "_monitor_loop", _park_monitor)
    await r.start()
    try:
        assert len(calls) == 2
        assert r._equity_initialized is True
        assert r._is_paused is False and r._pause_reason is None
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_start_self_locks_once_after_all_retries_fail(tmp_path, monkeypatch):
    r = _risk()
    calls = []

    async def fake_initialize():
        calls.append(1)
        return False

    monkeypatch.setattr(r, "_initialize_equity", fake_initialize)
    monkeypatch.setattr(r, "_monitor_loop", _park_monitor)
    await r.start()
    try:
        assert len(calls) == r._BOOT_EQUITY_INIT_ATTEMPTS == 3
        assert r._equity_initialized is False
        assert r._is_paused is True
        assert r._pause_reason == EQUITY_SELF_PAUSE_REASON
        journal = (tmp_path / "data" / "pause_journal.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(journal) == 1
        event = json.loads(journal[0])
        assert event["event"] == "pause" and event["site"] == "start"
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_successful_boot_baseline_does_not_clear_existing_operator_pause(monkeypatch):
    r = _risk()
    operator_reason = f"{OPERATOR_CLAIM_PREFIX}dashboard_web] operator keep paused"
    r._is_paused = True
    r._pause_reason = operator_reason

    async def fake_initialize():
        r._equity_initialized = True
        return True

    monkeypatch.setattr(r, "_initialize_equity", fake_initialize)
    monkeypatch.setattr(r, "_monitor_loop", _park_monitor)
    await r.start()
    try:
        assert r._equity_initialized is True
        assert r._is_paused is True
        assert r._pause_reason == operator_reason
    finally:
        await r.stop()


@pytest.mark.asyncio
async def test_baseline_recovery_after_exhausted_boot_retry_stays_paused(monkeypatch):
    r = _risk()
    fail = True

    async def fake_initialize():
        if fail:
            return False
        r._equity_initialized = True
        return True

    monkeypatch.setattr(r, "_initialize_equity", fake_initialize)
    monkeypatch.setattr(r, "_monitor_loop", _park_monitor)
    await r.start()
    try:
        assert r._is_paused is True
        # A later successful read is evidence only; it must not release #354.
        fail = False
        assert await r._initialize_equity() is True
        assert r._is_paused is True
        assert r._pause_reason == EQUITY_SELF_PAUSE_REASON
    finally:
        await r.stop()
