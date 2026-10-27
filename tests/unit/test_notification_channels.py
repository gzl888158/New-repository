"""
NotificationChannels 单元测试
覆盖通知渠道管理器的核心功能：熔断器模式、多渠道实现、管理器操作
"""
import asyncio
import time
from unittest.mock import Mock, MagicMock, patch, AsyncMock

import pytest

from monitoring.notification_channels import (
    NotificationChannel,
    EmailChannel,
    DingTalkChannel,
    FeishuChannel,
    ConsoleChannel,
    NotificationManager,
)


class TestNotificationChannelCircuitBreaker:
    """NotificationChannel 熔断器测试"""

    def test_circuit_allows_send_closed(self):
        """熔断器关闭时允许发送"""
        channel = ConsoleChannel({"enabled": True})
        assert channel.circuit_allows_send() is True

    def test_circuit_allows_send_open_within_cooldown(self):
        """熔断器打开且在冷却期内不允许发送"""
        channel = ConsoleChannel({"enabled": True})
        channel._circuit_open = True
        channel._circuit_opened_at = time.monotonic()
        assert channel.circuit_allows_send() is False

    def test_circuit_allows_send_open_after_cooldown(self):
        """熔断器打开且超过冷却期允许发送（半开状态）"""
        channel = ConsoleChannel({"enabled": True})
        channel._circuit_open = True
        channel._circuit_opened_at = time.monotonic() - 70  # 超过 60 秒冷却期
        assert channel.circuit_allows_send() is True

    def test_record_success_resets_failures(self):
        """记录成功重置失败计数"""
        channel = ConsoleChannel({"enabled": True})
        channel._consecutive_failures = 3
        channel._circuit_open = True
        channel._record_success()
        assert channel._consecutive_failures == 0
        assert channel._circuit_open is False

    def test_record_failure_increments_count(self):
        """记录失败增加计数"""
        channel = ConsoleChannel({"enabled": True})
        channel._record_failure()
        assert channel._consecutive_failures == 1
        assert channel._circuit_open is False

    def test_record_failure_opens_circuit(self):
        """记录失败达到阈值打开熔断器"""
        channel = ConsoleChannel({"enabled": True})
        for _ in range(5):
            channel._record_failure()
        assert channel._consecutive_failures == 5
        assert channel._circuit_open is True

    def test_format_message(self):
        """格式化消息"""
        channel = ConsoleChannel({"enabled": True})
        formatted = channel.format_message("Test message", "Test subject", "WARNING")
        assert "[WARNING]" in formatted
        assert "Test subject" in formatted
        assert "Test message" in formatted


class TestEmailChannel:
    """EmailChannel 测试"""

    @pytest.mark.asyncio
    async def test_send_disabled(self):
        """发送（禁用）"""
        channel = EmailChannel({"enabled": False})
        result = await channel.send("message", "subject")
        assert result is True

    @pytest.mark.asyncio
    async def test_send_not_configured(self):
        """发送（未配置）"""
        channel = EmailChannel({"enabled": True})
        result = await channel.send("message", "subject")
        assert result is False

    @pytest.mark.asyncio
    async def test_send_success(self):
        """发送（成功）"""
        config = {
            "enabled": True,
            "smtp_server": "smtp.test.com",
            "smtp_port": 587,
            "username": "test@test.com",
            "password": "password",
            "recipients": ["recipient@test.com"],
        }
        channel = EmailChannel(config)
        
        with patch("smtplib.SMTP") as mock_smtp:
            mock_server = MagicMock()
            mock_smtp.return_value.__enter__.return_value = mock_server
            result = await channel.send("message", "subject", "INFO")
            assert result is True
            mock_server.starttls.assert_called_once()
            mock_server.login.assert_called_once()
            mock_server.sendmail.assert_called_once()

    @pytest.mark.asyncio
    async def test_send_failure(self):
        """发送（失败）"""
        config = {
            "enabled": True,
            "username": "test@test.com",
            "password": "password",
            "recipients": ["recipient@test.com"],
        }
        channel = EmailChannel(config)
        
        with patch("smtplib.SMTP", side_effect=Exception("SMTP error")):
            result = await channel.send("message", "subject")
            assert result is False


class TestDingTalkChannel:
    """DingTalkChannel 测试"""

    @pytest.mark.asyncio
    async def test_send_disabled(self):
        """发送（禁用）"""
        channel = DingTalkChannel({"enabled": False})
        result = await channel.send("message", "subject")
        assert result is True

    @pytest.mark.asyncio
    async def test_send_not_configured(self):
        """发送（未配置）"""
        channel = DingTalkChannel({"enabled": True})
        result = await channel.send("message", "subject")
        assert result is False

    @pytest.mark.asyncio
    async def test_send_success(self):
        """发送（成功）"""
        config = {
            "enabled": True,
            "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=test",
        }
        channel = DingTalkChannel(config)
        
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = {"errcode": 0, "errmsg": "ok"}
            mock_response.raise_for_status = Mock()
            mock_post.return_value = mock_response
            result = await channel.send("message", "subject", "INFO")
            assert result is True

    @pytest.mark.asyncio
    async def test_send_api_error(self):
        """发送（API 错误）"""
        config = {
            "enabled": True,
            "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=test",
        }
        channel = DingTalkChannel(config)
        
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = {"errcode": 1, "errmsg": "error"}
            mock_response.raise_for_status = Mock()
            mock_post.return_value = mock_response
            result = await channel.send("message", "subject")
            assert result is False

    @pytest.mark.asyncio
    async def test_send_critical_at_all(self):
        """发送（CRITICAL 级别 @所有人）"""
        config = {
            "enabled": True,
            "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=test",
        }
        channel = DingTalkChannel(config)
        
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = {"errcode": 0}
            mock_response.raise_for_status = Mock()
            mock_post.return_value = mock_response
            await channel.send("message", "subject", "CRITICAL")
            call_args = mock_post.call_args
            body = call_args[1]["json"]
            assert body["at"]["isAtAll"] is True


class TestFeishuChannel:
    """FeishuChannel 测试"""

    @pytest.mark.asyncio
    async def test_send_disabled(self):
        """发送（禁用）"""
        channel = FeishuChannel({"enabled": False})
        result = await channel.send("message", "subject")
        assert result is True

    @pytest.mark.asyncio
    async def test_send_not_configured(self):
        """发送（未配置）"""
        channel = FeishuChannel({"enabled": True})
        result = await channel.send("message", "subject")
        assert result is False

    @pytest.mark.asyncio
    async def test_send_success(self):
        """发送（成功）"""
        config = {
            "enabled": True,
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
        }
        channel = FeishuChannel(config)
        
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = {"code": 0, "msg": "success"}
            mock_response.raise_for_status = Mock()
            mock_post.return_value = mock_response
            result = await channel.send("message", "subject", "INFO")
            assert result is True

    @pytest.mark.asyncio
    async def test_send_api_error(self):
        """发送（API 错误）"""
        config = {
            "enabled": True,
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
        }
        channel = FeishuChannel(config)
        
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.json.return_value = {"code": 1, "msg": "error"}
            mock_response.raise_for_status = Mock()
            mock_post.return_value = mock_response
            result = await channel.send("message", "subject")
            assert result is False


class TestConsoleChannel:
    """ConsoleChannel 测试"""

    @pytest.mark.asyncio
    async def test_send_disabled(self):
        """发送（禁用）"""
        channel = ConsoleChannel({"enabled": False})
        result = await channel.send("message", "subject")
        assert result is True

    @pytest.mark.asyncio
    async def test_send_success(self):
        """发送（成功）"""
        channel = ConsoleChannel({"enabled": True})
        with patch("builtins.print") as mock_print:
            result = await channel.send("message", "subject", "WARNING")
            assert result is True
            mock_print.assert_called_once()
            printed_text = mock_print.call_args[0][0]
            assert "WARNING" in printed_text
            assert "subject" in printed_text
            assert "message" in printed_text


class TestNotificationManager:
    """NotificationManager 测试"""

    def test_init_default_console(self):
        """初始化（默认控制台）"""
        manager = NotificationManager({})
        channels = manager.list_channels()
        assert "console" in channels

    def test_init_with_channels(self):
        """初始化（指定渠道）"""
        config = {
            "channels": {
                "console": {"enabled": True},
                "email": {
                    "enabled": True,
                    "username": "test@test.com",
                    "password": "password",
                    "recipients": ["recipient@test.com"],
                },
            }
        }
        manager = NotificationManager(config)
        channels = manager.list_channels()
        assert "console" in channels
        assert "email" in channels

    def test_get_channel_exists(self):
        """获取渠道（存在）"""
        manager = NotificationManager({})
        channel = manager.get_channel("console")
        assert channel is not None
        assert isinstance(channel, ConsoleChannel)

    def test_get_channel_not_exists(self):
        """获取渠道（不存在）"""
        manager = NotificationManager({})
        channel = manager.get_channel("nonexistent")
        assert channel is None

    @pytest.mark.asyncio
    async def test_send_to_channel_success(self):
        """发送到渠道（成功）"""
        manager = NotificationManager({})
        with patch.object(ConsoleChannel, "send", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = True
            result = await manager.send_to_channel("console", "message", "subject")
            assert result is True

    @pytest.mark.asyncio
    async def test_send_to_channel_not_found(self):
        """发送到渠道（不存在）"""
        manager = NotificationManager({})
        result = await manager.send_to_channel("nonexistent", "message", "subject")
        assert result is False

    @pytest.mark.asyncio
    async def test_send_to_channel_circuit_open(self):
        """发送到渠道（熔断器打开）"""
        manager = NotificationManager({})
        channel = manager.get_channel("console")
        channel._circuit_open = True
        channel._circuit_opened_at = time.monotonic()
        result = await manager.send_to_channel("console", "message", "subject")
        assert result is False

    @pytest.mark.asyncio
    async def test_broadcast_all_channels(self):
        """广播到所有渠道"""
        config = {
            "channels": {
                "console": {"enabled": True},
            }
        }
        manager = NotificationManager(config)
        with patch.object(ConsoleChannel, "send", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = True
            results = await manager.broadcast("message", "subject")
            assert "console" in results
            assert results["console"] is True

    @pytest.mark.asyncio
    async def test_broadcast_specific_channels(self):
        """广播到指定渠道"""
        config = {
            "channels": {
                "console": {"enabled": True},
            }
        }
        manager = NotificationManager(config)
        with patch.object(ConsoleChannel, "send", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = True
            results = await manager.broadcast("message", "subject", channels=["console"])
            assert "console" in results

    @pytest.mark.asyncio
    async def test_send_alert(self):
        """发送告警"""
        manager = NotificationManager({})
        with patch.object(ConsoleChannel, "send", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = True
            alert_data = {
                "severity": "WARNING",
                "message": "Test alert",
                "details": {"key": "value"},
            }
            results = await manager.send_alert(alert_data)
            assert "console" in results

    def test_update_channel_config(self):
        """更新渠道配置"""
        manager = NotificationManager({})
        new_config = {"enabled": False}
        manager.update_channel_config("console", new_config)
        channel = manager.get_channel("console")
        assert channel.enabled is False
