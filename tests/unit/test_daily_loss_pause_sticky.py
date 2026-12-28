"""P0-1：亏损限额熔断暂停不得 60s 自动复活（日/小时/周亏损需人工或周期重置）。"""
import asyncio
from datetime import datetime, timedelta

import pytest

from risk.global_risk import GlobalRiskControl


@pytest.fixture(autouse=True)
def _tmp_risk_journals(tmp_path, monkeypatch):
    """暂停台账落 tmp，不写实盘 data/pause_journal.jsonl。"""
    import risk.global_risk as _gr_mod
    monkeypatch.setattr(_gr_mod, "PAUSE_JOURNAL_PATH", str(tmp_path / "pause_journal.jsonl"))
    monkeypatch.setattr(_gr_mod, "RISK_CONTROL_JOURNAL_PATH", str(tmp_path / "risk_control_journal.jsonl"))


class _NoBreaker:
    async def check_all(self):
        return {"triggered": False, "severity": None, "name": None}


def _make_risk(pause_reason: str, paused_seconds: float = 120.0):
    gr = object.__new__(GlobalRiskControl)
    gr._circuit_breakers = _NoBreaker()
    gr._is_paused = True
    gr._pause_reason = pause_reason
    gr._pause_time = datetime.now() - timedelta(seconds=paused_seconds)
    gr._recovery_confirmed_count = 1
    gr._breaker_linker = None
    return gr


@pytest.mark.parametrize("reason", [
    "Daily max loss exceeded",
    "Hourly max loss exceeded",
    "Weekly max loss exceeded",
])
def test_loss_limit_pause_is_sticky(reason):
    gr = _make_risk(reason)
    for _ in range(4):
        asyncio.run(gr._check_circuit_breakers())
    assert gr._is_paused is True
    assert gr._pause_reason == reason


def test_minor_pause_still_auto_recovers():
    gr = _make_risk("Circuit breaker: volatility (minor)")
    for _ in range(2):
        asyncio.run(gr._check_circuit_breakers())
    assert gr._is_paused is False
    assert gr._pause_reason is None


def test_intervention_pause_still_sticky():
    gr = _make_risk("[干预·告警] liquidity alert")
    for _ in range(4):
        asyncio.run(gr._check_circuit_breakers())
    assert gr._is_paused is True


def test_loss_pause_released_when_period_rolls_over():
    gr = _make_risk("Daily max loss exceeded")
    gr._release_loss_pause("Daily max loss")
    assert gr._is_paused is False
    assert gr._pause_reason is None
    assert gr._pause_time is None


def test_release_does_not_touch_other_pause_reasons():
    gr = _make_risk("Hourly max loss exceeded")
    gr._release_loss_pause("Daily max loss")
    assert gr._is_paused is True
    assert gr._pause_reason == "Hourly max loss exceeded"

    gr = _make_risk("[干预·告警] liquidity alert")
    gr._release_loss_pause("Daily max loss")
    assert gr._is_paused is True


def test_new_day_rollover_releases_daily_pause():
    gr = _make_risk("Daily max loss exceeded")
    now = datetime.now()
    gr._daily_start_equity = 100.0
    gr._hourly_start_equity = 100.0
    gr._weekly_start_equity = 100.0
    gr._last_daily_reset_date = (now - timedelta(days=1)).date()
    gr._last_hourly_reset = now.replace(minute=0, second=0, microsecond=0)
    gr._last_weekly_reset_isoweek = now.isocalendar()[:2]
    gr._roll_period_baselines(100.0, now)
    assert gr._is_paused is False
    assert gr._pause_reason is None
