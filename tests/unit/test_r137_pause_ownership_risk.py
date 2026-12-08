"""r137（E2）暂停/恢复拆权红证测试。

判据（对照 r135 §2 E2 验收指标）：
1. 新 owner `engine:risk_drawdown`：max_drawdown/daily/hourly/weekly/consecutive/emergency
   六个子码封闭登记，pause_owner 归 risk_drawdown；operator/self-lock/bankruptcy 语义不变；
2. 风险类暂停的 resume/claim 仍是 hard-pause 收据（只能经签字重置或 operator 干预，本轮不改通道）；
3. 全部暂停处置（max_drawdown/hourly/consecutive 等缺口）补写 `_pause_time`，pause_journal
   对暂停/恢复/升级转换逐条记账（event/owner/subcode/理由/分母快照）；
4. 断路器 60s 自动恢复不得清掉风险类或自锁暂停（CB 自动恢复只属于自己的暂停）；
5. `_check_account_risk` 自锁分支重复 tick 不重复记账（幂等）。
"""
import json
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from risk.global_risk import GlobalRiskControl
from utils.pause_ownership import (
    CLAIM_SKIPPED_HARD_PAUSE,
    EQUITY_SELF_PAUSE_REASON,
    OWNER_ENGINE_EQUITY,
    OWNER_ENGINE_OTHER,
    OWNER_ENGINE_RISK,
    OWNER_OPERATOR,
    OWNER_UNKNOWN,
    PAUSE_OWNERS,
    RESUME_REJECTED_HARD_PAUSE,
    RISK_PAUSE_SUBCODES,
    classify_pause_claim,
    classify_resume,
    pause_owner,
    risk_pause_subcode,
)

JOURNAL_REL = os.path.join("data", "pause_journal.jsonl")

RISK_CASES = [
    ("Max drawdown exceeded", "max_drawdown"),
    ("Daily max loss exceeded", "daily_loss"),
    ("Hourly max loss exceeded", "hourly_loss"),
    ("Weekly max loss exceeded", "weekly_loss"),
    ("Consecutive losses (5) exceeded", "consecutive_losses"),
    ("Emergency drawdown protection (95.40%)", "emergency_drawdown"),
]


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """`./data/*` 全落 tmp：journal/risk_status 绝不碰实盘目录。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _cfg():
    return {
        "trading": {"max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.025,
                    "weekly_max_loss": 0.06, "max_consecutive_losses": 5, "total_capital": 44},
        "risk": {"margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
                 "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
                 "circuit_breakers": {"btc_movement_threshold": 0.08, "btc_movement_window": 300,
                                      "liquidation_volume_threshold": 100, "liquidation_window": 300,
                                      "api_timeout": 30, "network_timeout": 30}},
        "sqlite": {"db_path": ":memory:"},
    }


def _gr():
    gr = GlobalRiskControl(_cfg(), MagicMock(), MagicMock())
    gr._equity_initialized = True
    gr._current_equity = 90.0
    gr._engine_equity = 88.0
    gr._peak_equity = 100.0
    gr._effective_peak = 100.0
    gr._engine_peak_equity = 95.0
    gr._initial_equity = 100.0
    gr._daily_start_equity = 100.0
    gr._hourly_start_equity = 100.0
    gr._weekly_start_equity = 100.0
    gr._force_liquidation = AsyncMock()
    gr._reduce_all_positions = AsyncMock()
    return gr


def _journal_entries():
    path = JournalPath()
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def JournalPath():
    return os.path.join(os.getcwd(), JOURNAL_REL)


# ---------------------------------------------------------------------------
# 词表：risk_drawdown 细分 owner
# ---------------------------------------------------------------------------
def test_risk_subcodes_are_closed_and_classified():
    for reason, subcode in RISK_CASES:
        assert risk_pause_subcode(reason) == subcode, reason
        assert pause_owner(reason, True) == OWNER_ENGINE_RISK, reason
    assert set(RISK_PAUSE_SUBCODES.values()) == {
        "max_drawdown", "daily_loss", "hourly_loss", "weekly_loss",
        "consecutive_losses", "emergency_drawdown"}
    # 非风险类不被吞
    assert risk_pause_subcode("Circuit breaker: btc (minor)") is None
    assert risk_pause_subcode(EQUITY_SELF_PAUSE_REASON) is None
    assert risk_pause_subcode(None) is None
    assert risk_pause_subcode("Account equity 0.0 <= 0 (bankruptcy protection)") is None


def test_owner_vocabulary_extends_to_five_and_keeps_legacy_semantics():
    assert len(set(PAUSE_OWNERS)) == 5, PAUSE_OWNERS
    assert pause_owner(EQUITY_SELF_PAUSE_REASON, True) == OWNER_ENGINE_EQUITY
    assert pause_owner("[干预·dashboard_web] 保持暂停", True) == OWNER_OPERATOR
    assert pause_owner("Account equity 0.0 <= 0 (bankruptcy protection)", True) == OWNER_ENGINE_OTHER
    assert pause_owner(None, True) == OWNER_UNKNOWN
    assert pause_owner("Max drawdown exceeded", False) == OWNER_UNKNOWN


def test_risk_pauses_keep_hard_pause_resume_semantics():
    """本轮只拆所有权词表，不开新解除通道：风险类 resume 仍拒绝、claim 仍不可接管。"""
    for reason, _ in RISK_CASES:
        assert classify_resume(reason, True, True) == RESUME_REJECTED_HARD_PAUSE
        assert classify_resume(reason, True, False) == RESUME_REJECTED_HARD_PAUSE
        assert classify_pause_claim(reason, True) == CLAIM_SKIPPED_HARD_PAUSE


# ---------------------------------------------------------------------------
# 处置记账：每个 handler 必须写 pause_time＋journal
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_max_drawdown_pause_writes_time_and_journal():
    gr = _gr()
    await gr._handle_max_drawdown()
    assert gr._is_paused is True
    assert gr._pause_time is not None, "max_drawdown 处置必须落暂停时刻（审计 pause_time_missing=0）"
    entries = [e for e in _journal_entries() if e.get("event") == "pause"]
    assert len(entries) == 1
    e = entries[0]
    assert e["subcode"] == "max_drawdown"
    assert e["owner"] == OWNER_ENGINE_RISK
    assert e["reason"] == "Max drawdown exceeded"
    assert e["equity"]["effective_peak"] == 100.0
    assert e["equity"]["engine_peak"] == 95.0


@pytest.mark.asyncio
@pytest.mark.parametrize("handler,reason,subcode", [
    ("_handle_daily_loss", "Daily max loss exceeded", "daily_loss"),
    ("_handle_hourly_loss", "Hourly max loss exceeded", "hourly_loss"),
    ("_handle_weekly_loss", "Weekly max loss exceeded", "weekly_loss"),
    ("_handle_consecutive_losses", "Consecutive losses (0) exceeded", "consecutive_losses"),
])
async def test_loss_handlers_write_time_and_journal(handler, reason, subcode):
    gr = _gr()
    if subcode == "consecutive_losses":
        gr._consecutive_losses = 0
    await getattr(gr, handler)()
    assert gr._is_paused is True
    assert gr._pause_time is not None, f"{handler} 缺暂停时刻"
    entries = [e for e in _journal_entries() if e.get("event") == "pause"]
    assert len(entries) == 1
    assert entries[0]["subcode"] == subcode
    assert entries[0]["reason"] == reason


@pytest.mark.asyncio
async def test_account_risk_self_lock_journal_is_idempotent():
    gr = _gr()
    gr._equity_initialized = False
    await gr._check_account_risk()
    await gr._check_account_risk()  # 第二个 tick 不得重复记账
    assert gr._is_paused is True
    assert gr._pause_reason == EQUITY_SELF_PAUSE_REASON
    assert gr._pause_time is not None
    entries = [e for e in _journal_entries() if e.get("event") == "pause"]
    assert len(entries) == 1, entries
    assert entries[0]["owner"] == OWNER_ENGINE_EQUITY


@pytest.mark.asyncio
async def test_bankruptcy_branch_journaled():
    gr = _gr()

    class _ZeroAM:
        def get_total_equity(self):
            return 0.0

        def get_total_unrealized_pnl(self):
            return 0.0

        def is_equity_verified(self):
            return True

    gr._account_manager = _ZeroAM()
    await gr._check_account_risk()
    assert gr._is_paused is True
    assert "bankruptcy" in gr._pause_reason
    assert gr._pause_time is not None
    entries = [e for e in _journal_entries() if e.get("event") == "pause"]
    assert entries and entries[-1]["owner"] == OWNER_ENGINE_OTHER


def test_pause_trading_and_reset_journaled():
    gr = _gr()
    gr.pause_trading("BlackSwan: market collapse")
    assert gr._pause_time is not None
    gr.reset()
    assert gr._is_paused is False
    events = [(e["event"], e["reason"]) for e in _journal_entries()]
    assert ("pause", "BlackSwan: market collapse") in events
    assert any(ev == "resume" and reason == "BlackSwan: market collapse"
               for ev, reason in events), events


def test_release_loss_pause_journaled():
    gr = _gr()
    gr._is_paused = True
    gr._pause_reason = "Daily max loss exceeded"
    gr._pause_time = datetime.now()
    gr._release_loss_pause("Daily max loss")
    assert gr._is_paused is False
    entries = _journal_entries()
    assert entries and entries[-1]["event"] == "resume"
    assert entries[-1]["reason"] == "Daily max loss exceeded"


# ---------------------------------------------------------------------------
# 断路器自动恢复：不得清风险类/自锁暂停
# ---------------------------------------------------------------------------
def _stub_cb(gr, triggered=False):
    async def _check_all():
        return {"triggered": triggered, "severity": "minor", "name": "btc"}

    gr._circuit_breakers = MagicMock()
    gr._circuit_breakers.check_all = _check_all
    gr._breaker_linker = None


@pytest.mark.asyncio
async def test_cb_recovery_must_not_clear_risk_or_self_lock_pauses():
    for reason in ("Max drawdown exceeded", "Consecutive losses (5) exceeded",
                   EQUITY_SELF_PAUSE_REASON):
        gr = _gr()
        gr._is_paused = True
        gr._pause_reason = reason
        gr._pause_time = datetime.now() - timedelta(seconds=120)
        gr._recovery_confirmed_count = 0
        _stub_cb(gr)
        for _ in range(4):
            await gr._check_circuit_breakers()
        assert gr._is_paused is True, f"{reason!r} 被断路器自动恢复了（风险类必须硬暂停）"
        assert not [e for e in _journal_entries() if e.get("event") == "resume"], reason


@pytest.mark.asyncio
async def test_cb_recovery_still_clears_own_breaker_pause():
    gr = _gr()
    gr._is_paused = True
    gr._pause_reason = "Circuit breaker: btc (minor)"
    gr._pause_time = datetime.now() - timedelta(seconds=120)
    gr._recovery_confirmed_count = 0
    _stub_cb(gr)
    await gr._check_circuit_breakers()
    await gr._check_circuit_breakers()  # 2 confirmations → clear
    assert gr._is_paused is False
    assert any(e.get("event") == "resume" for e in _journal_entries())
