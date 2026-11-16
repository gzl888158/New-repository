"""#63 第二半：账户权益连续读取失败必须自己冒泡成告警。

2026-11-16 全天 41 次 `get_account_info` 超时只留在日志里（且 `str(TimeoutError())` 是空串，
连归因都要靠 `type(e).__name__`），靠人工翻日志才发现。权益读不到 = 回撤/保证金判定失明，
账户快照停在旧值上、风险等级看起来「正常」。这里补上「连续 N 次告警一次 + 恢复报一次」。
"""
import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from core.position_manager import AccountRiskSnapshot, PositionManager


def _pm(alert_after=3, timeout=0.05):
    pm = PositionManager({"position_manager": {
        "persistence": {"enabled": False},
        "account_risk_fail_alert_after": alert_after,
        "risk_check_interval_sec": 9999,
    }, "execution": {"exchange_api_timeout": timeout}})
    pm._alert_manager = Mock()
    pm._alert_manager.send_alert = AsyncMock(return_value=True)
    return pm


def _timing_out_client():
    client = Mock()

    def _slow():
        time.sleep(0.5)  # 远超 0.05s 超时窗口

    client.get_account_info = _slow
    return client


async def _flush():
    await asyncio.sleep(0.02)  # 让 _fire_alert 里的 create_task 真正跑起来


def _blind_events(pm):
    return [e for e in pm._risk_events if e.event_type == "account_risk_blind"]


@pytest.mark.asyncio
async def test_few_failures_do_not_alert():
    pm = _pm()
    pm._okx_client = _timing_out_client()
    await pm._check_account_risk()
    await pm._check_account_risk()
    await _flush()

    assert pm._account_risk_fail_streak == 2
    assert _blind_events(pm) == []
    pm._alert_manager.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_consecutive_timeouts_alert_exactly_once():
    pm = _pm()
    pm._okx_client = _timing_out_client()
    for _ in range(6):
        await pm._check_account_risk()
    await _flush()

    events = _blind_events(pm)
    assert len(events) == 1
    assert events[0].value == 3  # 第 3 次即告警，后续不重复刷屏
    assert "TimeoutError" in events[0].message
    assert pm._alert_manager.send_alert.await_count == 1
    kwargs = pm._alert_manager.send_alert.await_args.kwargs
    assert kwargs["severity"] == "CRITICAL"
    assert kwargs["metadata"]["last_error"] == "TimeoutError"


@pytest.mark.asyncio
async def test_silent_none_response_counts_as_failure():
    """get_account_info 返回 None（失败与空仓同形）过去完全静默。"""
    pm = _pm(alert_after=2)
    pm._okx_client = Mock()
    pm._okx_client.get_account_info = Mock(return_value=None)
    await pm._check_account_risk()
    await pm._check_account_risk()
    await _flush()

    assert [e.event_type for e in _blind_events(pm)] == ["account_risk_blind"]
    assert "empty_response" in _blind_events(pm)[0].message


@pytest.mark.asyncio
async def test_success_resets_streak_and_reports_recovery_once():
    pm = _pm(alert_after=2)
    pm._okx_client = _timing_out_client()
    await pm._check_account_risk()
    await pm._check_account_risk()
    await _flush()
    assert pm._alert_manager.send_alert.await_count == 1

    good = {"data": [{"totalEq": "100", "adjEq": "100", "availBal": "90",
                      "upl": "0", "detail": [{"ccy": "USDT", "eq": "100",
                                              "availBal": "90", "mgnEq": "10", "upl": "0"}]}]}
    pm._okx_client = Mock()
    pm._okx_client.get_account_info = Mock(return_value=good)
    await pm._check_account_risk()
    await _flush()

    assert pm._account_risk_fail_streak == 0
    assert pm._account_risk_fail_alerted is False
    types = [c.kwargs["alert_type"] for c in pm._alert_manager.send_alert.await_args_list]
    assert types == ["account_risk_blind", "account_risk_blind_recovered"]

    # 再次连续失败要能重新告警（不是「一次性」告警）
    pm._okx_client = _timing_out_client()
    await pm._check_account_risk()
    await pm._check_account_risk()
    await _flush()
    assert len(_blind_events(pm)) == 2


@pytest.mark.asyncio
async def test_alert_dispatch_never_breaks_risk_loop():
    """告警通道自身异常不得让风险检查循环挂掉（快照仍要更新）。"""
    pm = _pm(alert_after=1)
    pm._alert_manager = Mock()
    pm._alert_manager.send_alert = Mock(side_effect=RuntimeError("channel down"))
    pm._okx_client = Mock()
    pm._okx_client.get_account_info = Mock(return_value=None)
    await pm._check_account_risk()

    assert len(_blind_events(pm)) == 1


@pytest.mark.asyncio
async def test_sync_positions_timeout_carries_type_and_alerts_once():
    """#63 同类：持仓同步超时的空消息 + 只写日志的 CRITICAL（闸门已关，人却不知道）。"""
    pm = _pm(alert_after=3)
    client = Mock()
    client.get_positions_checked = lambda: time.sleep(0.5)
    pm._okx_client = client
    for _ in range(pm._sync_failure_threshold + 2):
        assert await pm._sync_positions() is False
    await _flush()

    assert pm._sync_degraded is True
    alerts = [c for c in pm._alert_manager.send_alert.await_args_list
              if c.kwargs["alert_type"] == "position_sync_degraded"]
    assert len(alerts) == 1  # 只在跨阈值那一次告警
    assert "TimeoutError" in alerts[0].kwargs["message"]  # 不再是空消息
