import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from loguru import logger

from monitoring.alert_manager import AlertManager
import monitoring._r294_webhook_retry as webhook_retry


class _OrphanHost:
    def __init__(self, auto_close=True):
        from execution.order_executor._reconciliation import ReconciliationMixin

        self._base = ReconciliationMixin
        self.config = {"execution": {"orphan_position_auto_close": auto_close}}
        self.okx_client = SimpleNamespace(close_position=Mock(return_value={"success": True}))
        self.sqlite_storage = Mock()
        self._alert_manager = SimpleNamespace(send_alert=AsyncMock())
        self._manual_override_positions = {}
        self._manual_override_file = ""

    def __getattr__(self, name):
        return getattr(self._base, name).__get__(self, type(self))


@pytest.mark.asyncio
async def test_protected_manual_orphan_warns_not_critical_alert():
    from kernel.manual_override_scope import set_protected_symbols

    set_protected_symbols({"HOME-USDT-SWAP"})
    records = []
    sink = logger.add(lambda m: records.append(str(m)), level="WARNING")
    host = _OrphanHost(auto_close=True)
    pos = SimpleNamespace(symbol="HOME-USDT-SWAP", side="short", quantity=-1441.0)
    try:
        await host._handle_orphan_positions([pos])
    finally:
        logger.remove(sink)
        set_protected_symbols(set())
    assert host.okx_client.close_position.call_count == 0
    assert host._alert_manager.send_alert.call_count == 0
    assert host._manual_override_positions == {}
    evt = host.sqlite_storage.save_risk_event.call_args[0][0]
    assert evt["severity"] == "WARNING"
    assert evt["event_type"] == "orphan_position_manual_protected"
    assert any("[guard-disposition]" in m and "HOME-USDT-SWAP" in m for m in records)


@pytest.mark.asyncio
async def test_unprotected_orphan_still_critical_alert_and_autoclose():
    from kernel.manual_override_scope import set_protected_symbols

    set_protected_symbols(set())
    host = _OrphanHost(auto_close=True)
    pos = SimpleNamespace(symbol="SOL-USDT-SWAP", side="short", quantity=-5.0)
    await host._handle_orphan_positions([pos])
    host.okx_client.close_position.assert_called_once_with("SOL-USDT-SWAP", "short")
    assert host._alert_manager.send_alert.call_count == 1
    evt = host.sqlite_storage.save_risk_event.call_args[0][0]
    assert evt["severity"] == "CRITICAL"


@pytest.mark.asyncio
async def test_webhook_429_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(webhook_retry, "_RETRY_BASE_DELAY", 0.0)
    cfg = {
        "monitoring": {"alert_webhook": "https://test.com/webhook"},
        "notifications": {"enabled": True, "level": "INFO", "providers": ["webhook"]},
    }
    manager = AlertManager(cfg)
    r429 = Mock(status_code=429, headers={"Retry-After": "0"})
    r200 = Mock(status_code=200, headers={})
    with patch("requests.post", side_effect=[r429, r200]) as mock_post:
        ok = await manager._send_webhook({"alert_type": "TEST", "message": "msg"})
    assert ok is True
    assert mock_post.call_count == 2


@pytest.mark.asyncio
async def test_webhook_500_not_retried():
    cfg = {
        "monitoring": {"alert_webhook": "https://test.com/webhook"},
        "notifications": {"enabled": True, "level": "INFO", "providers": ["webhook"]},
    }
    manager = AlertManager(cfg)
    with patch("requests.post", return_value=Mock(status_code=500, headers={})) as mock_post:
        ok = await manager._send_webhook({"alert_type": "TEST", "message": "msg"})
    assert ok is False
    assert mock_post.call_count == 1
