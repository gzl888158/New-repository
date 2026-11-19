"""#105 改前必红：高危告警投递失败/无通道必须可检测（落 CRITICAL，进 error 日志）。

实盘实证：ops_agent 的 P0 告警漏记 40 分钟不可检测——投递失败只落 WARNING + 写
fallback 文件，「无 provider 配置」只警告一次后永久静默。error_*.log 巡检只看
ERROR/CRITICAL，故高危告警投递失败必须升到 CRITICAL 才能被巡检发现。
"""
import asyncio
from unittest.mock import AsyncMock

import loguru

from monitoring.alert_manager import AlertManager


def _capture_critical():
    captured = []
    sink = loguru.logger.add(
        lambda msg: captured.append(msg.record["message"]),
        level="CRITICAL",
    )
    return captured, sink


def _config(providers, webhook_url="http://127.0.0.1:1/webhook"):
    return {
        "monitoring": {"alert_webhook": webhook_url},
        "notifications": {
            "enabled": True,
            "level": "INFO",
            "providers": providers,
            "alert_retry_max": 0,
            "alert_retry_delay_seconds": 0.1,
        },
    }


def test_critical_alert_delivery_failure_logs_critical(monkeypatch):
    captured, sink = _capture_critical()
    try:
        manager = AlertManager(_config(["webhook"]))
        monkeypatch.setattr(manager, "_send_webhook", AsyncMock(return_value=False))

        async def run():
            await manager.send_alert("TEST_CRITICAL", "投递失败测试", severity="CRITICAL")

        asyncio.run(run())
        assert any("[alert-delivery]" in m and "投递失败" in m for m in captured), (
            f"CRITICAL 告警所有通道投递失败未落 CRITICAL 日志（captured={captured}）")
    finally:
        loguru.logger.remove(sink)


def test_critical_alert_no_provider_logs_critical():
    captured, sink = _capture_critical()
    try:
        manager = AlertManager(_config([]))

        async def run():
            await manager.send_alert("TEST_CRITICAL", "无通道测试", severity="CRITICAL")

        asyncio.run(run())
        assert any("[alert-delivery]" in m and "无投递通道" in m for m in captured), (
            f"CRITICAL 告警无 provider 时未落 CRITICAL 日志（captured={captured}）")
    finally:
        loguru.logger.remove(sink)


def test_info_alert_delivery_failure_not_critical(monkeypatch):
    """低危告警投递失败不升 CRITICAL，避免 error 日志被噪音淹没。"""
    captured, sink = _capture_critical()
    try:
        manager = AlertManager(_config(["webhook"]))
        monkeypatch.setattr(manager, "_send_webhook", AsyncMock(return_value=False))

        async def run():
            await manager.send_alert("TEST_INFO", "低危测试", severity="INFO")

        asyncio.run(run())
        assert not any("[alert-delivery]" in m for m in captured), (
            f"INFO 告警投递失败不应升 CRITICAL（captured={captured}）")
    finally:
        loguru.logger.remove(sink)
