"""
AlertManager 单元测试
覆盖告警管理器的核心功能：多通道投递、速率限制、熔断器、重试逻辑、降级写文件
"""
import asyncio
import json
import os
import tempfile
import time
from unittest.mock import Mock, MagicMock, patch, AsyncMock

import pytest

from monitoring.alert_manager import AlertManager


class TestAlertManagerInit:
    """AlertManager 初始化测试"""

    def test_default_init(self):
        """默认初始化"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": ["webhook"],
            }
        }
        manager = AlertManager(config)
        assert manager._enabled is True
        assert manager._alert_level == "INFO"
        assert manager._providers == ["webhook"]
        assert len(manager._alert_history) == 0

    def test_init_with_rate_limits(self):
        """初始化（带速率限制配置）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "WARNING",
                "providers": ["webhook", "telegram"],
                "alert_rate_limits": {
                    "DEBUG": 120,
                    "INFO": 60,
                    "WARNING": 30,
                    "max_per_window": 5,
                },
                "alert_retry_max": 3,
                "alert_retry_delay_seconds": 2.0,
            }
        }
        manager = AlertManager(config)
        assert manager._rate_limit_windows["INFO"] == 60
        assert manager._rate_limit_max_per_window == 5
        assert manager._retry_max == 3
        assert manager._retry_delay == 2.0


class TestAlertManagerFiltering:
    """AlertManager 过滤测试"""

    def test_should_filter_below_level(self):
        """过滤低于级别的告警"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "WARNING", "providers": []}
        }
        manager = AlertManager(config)
        assert manager._should_filter("DEBUG") is True
        assert manager._should_filter("INFO") is True
        assert manager._should_filter("WARNING") is False
        assert manager._should_filter("ERROR") is False
        assert manager._should_filter("CRITICAL") is False

    def test_should_filter_unknown_severity(self):
        """过滤未知级别（默认按 CRITICAL 处理）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "WARNING", "providers": []}
        }
        manager = AlertManager(config)
        assert manager._should_filter("UNKNOWN") is False


class TestAlertManagerRateLimiting:
    """AlertManager 速率限制测试"""

    def test_rate_limit_allows_first(self):
        """速率限制允许首次"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        assert manager._is_rate_limited("TEST_ALERT", severity="INFO") is False

    def test_rate_limit_blocks_after_threshold(self):
        """速率限制超过阈值后阻塞"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "alert_rate_limits": {"max_per_window": 2}
            }
        }
        manager = AlertManager(config)
        assert manager._is_rate_limited("TEST_ALERT", severity="INFO") is False
        assert manager._is_rate_limited("TEST_ALERT", severity="INFO") is False
        assert manager._is_rate_limited("TEST_ALERT", severity="INFO") is True

    def test_rate_limit_emergency_never_limited(self):
        """EMERGENCY 告警永不限速"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "alert_rate_limits": {"max_per_window": 1}
            }
        }
        manager = AlertManager(config)
        for _ in range(10):
            assert manager._is_rate_limited("TEST_ALERT", severity="EMERGENCY") is False

    def test_rate_limit_different_keys_independent(self):
        """不同 key 独立限速"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "alert_rate_limits": {"max_per_window": 1}
            }
        }
        manager = AlertManager(config)
        assert manager._is_rate_limited("ALERT_1", severity="INFO") is False
        assert manager._is_rate_limited("ALERT_2", severity="INFO") is False
        assert manager._is_rate_limited("ALERT_1", severity="INFO") is True
        assert manager._is_rate_limited("ALERT_2", severity="INFO") is True


class TestAlertManagerCircuitBreaker:
    """AlertManager 熔断器测试"""

    def test_circuit_allows_initially(self):
        """熔断器初始允许"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        assert manager._circuit_allows("webhook") is True

    def test_circuit_opens_after_threshold(self):
        """熔断器达到阈值后打开"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "circuit_breaker_threshold": 3,
            }
        }
        manager = AlertManager(config)
        for _ in range(3):
            manager._circuit_record("webhook", False)
        assert manager._circuit_allows("webhook") is False

    def test_circuit_closes_on_success(self):
        """熔断器成功后关闭"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "circuit_breaker_threshold": 3,
            }
        }
        manager = AlertManager(config)
        for _ in range(3):
            manager._circuit_record("webhook", False)
        assert manager._circuit_allows("webhook") is False
        manager._circuit_record("webhook", True)
        assert manager._circuit_allows("webhook") is True

    def test_circuit_half_open_after_cooldown(self):
        """熔断器冷却后半开"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "circuit_breaker_threshold": 3,
                "circuit_breaker_cooldown": 1.0,
            }
        }
        manager = AlertManager(config)
        for _ in range(3):
            manager._circuit_record("webhook", False)
        assert manager._circuit_allows("webhook") is False
        time.sleep(1.1)
        assert manager._circuit_allows("webhook") is True


class TestAlertManagerSendAlert:
    """AlertManager 发送告警测试"""

    @pytest.mark.asyncio
    async def test_send_alert_disabled(self):
        """发送告警（禁用）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": False, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        await manager.send_alert("TEST", "message", "INFO")
        assert len(manager._alert_history) == 0

    @pytest.mark.asyncio
    async def test_send_alert_filtered(self):
        """发送告警（被过滤）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "WARNING", "providers": []}
        }
        manager = AlertManager(config)
        await manager.send_alert("TEST", "message", "INFO")
        assert len(manager._alert_history) == 0

    @pytest.mark.asyncio
    async def test_send_alert_rate_limited(self):
        """发送告警（被限速）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "alert_rate_limits": {"max_per_window": 1}
            }
        }
        manager = AlertManager(config)
        await manager.send_alert("TEST", "message", "INFO")
        await manager.send_alert("TEST", "message", "INFO")
        assert len(manager._alert_history) == 1

    @pytest.mark.asyncio
    async def test_send_alert_success(self):
        """发送告警（成功）"""
        config = {
            "monitoring": {"alert_webhook": "https://test.com/webhook"},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["webhook"]}
        }
        manager = AlertManager(config)
        with patch.object(manager, "_send_webhook", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = True
            await manager.send_alert("TEST", "message", "INFO")
            assert len(manager._alert_history) == 1
            assert manager._alert_history[0]["alert_type"] == "TEST"

    @pytest.mark.asyncio
    async def test_send_alert_with_symbol(self):
        """发送告警（带 symbol）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        await manager.send_alert("TEST", "message", "INFO", symbol="BTC-USDT")
        assert len(manager._alert_history) == 1
        assert manager._alert_history[0]["symbol"] == "BTC-USDT"


class TestAlertManagerProviders:
    """AlertManager 通道测试"""

    @pytest.mark.asyncio
    async def test_send_webhook_success(self):
        """发送 webhook（成功）"""
        config = {
            "monitoring": {"alert_webhook": "https://test.com/webhook"},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["webhook"]}
        }
        manager = AlertManager(config)
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_post.return_value = mock_response
            result = await manager._send_webhook({"alert_type": "TEST", "message": "msg"})
            assert result is True

    @pytest.mark.asyncio
    async def test_send_webhook_failure(self):
        """发送 webhook（失败）"""
        config = {
            "monitoring": {"alert_webhook": "https://test.com/webhook"},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["webhook"]}
        }
        manager = AlertManager(config)
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 500
            mock_post.return_value = mock_response
            result = await manager._send_webhook({"alert_type": "TEST", "message": "msg"})
            assert result is False

    @pytest.mark.asyncio
    async def test_send_telegram_success(self):
        """发送 telegram（成功）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["telegram"]},
            "telegram": {"bot_token": "test_token", "chat_id": "test_chat"}
        }
        manager = AlertManager(config)
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_post.return_value = mock_response
            result = await manager._send_telegram({"alert_type": "TEST", "message": "msg", "severity": "INFO"})
            assert result is True

    @pytest.mark.asyncio
    async def test_send_telegram_uses_okx_proxy(self):
        """大陆网络直连 Telegram 不可达，必须复用 okx.proxy 出海。"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["telegram"]},
            "telegram": {"bot_token": "test_token", "chat_id": "test_chat"},
            "okx": {"proxy": "http://127.0.0.1:7897"},
        }
        manager = AlertManager(config)
        with patch("requests.post") as mock_post:
            mock_response = Mock()
            mock_response.status_code = 200
            mock_post.return_value = mock_response
            await manager._send_telegram({"alert_type": "TEST", "message": "msg", "severity": "INFO"})
            kwargs = mock_post.call_args.kwargs
            assert kwargs.get("proxies") == {"http": "http://127.0.0.1:7897",
                                             "https": "http://127.0.0.1:7897"}, kwargs

    @pytest.mark.asyncio
    async def test_send_email_not_configured(self):
        """发送 email（未配置）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["email"]}
        }
        manager = AlertManager(config)
        result = await manager._send_email({"alert_type": "TEST", "message": "msg"})
        assert result is False


class TestAlertManagerWebhookMinSeverity:
    """webhook_min_severity：外部推送通道按严重级别过滤（INFO/WARNING 洪流不外推）。"""

    @staticmethod
    def _config(min_sev):
        config = {
            "monitoring": {"alert_webhook": "https://test.com/webhook"},
            "notifications": {"enabled": True, "level": "INFO", "providers": ["webhook"]},
        }
        if min_sev is not None:
            config["notifications"]["webhook_min_severity"] = min_sev
        return config

    def test_below_threshold_is_skipped(self):
        manager = AlertManager(self._config("CRITICAL"))
        targets = manager._collect_dispatch_targets({"severity": "WARNING", "alert_type": "T"})
        assert targets == []

    def test_at_threshold_is_dispatched(self):
        manager = AlertManager(self._config("CRITICAL"))
        targets = manager._collect_dispatch_targets({"severity": "CRITICAL", "alert_type": "T"})
        try:
            assert [name for name, _ in targets] == ["webhook"]
        finally:
            for _, coro in targets:
                coro.close()

    def test_default_no_filter(self):
        manager = AlertManager(self._config(None))
        targets = manager._collect_dispatch_targets({"severity": "INFO", "alert_type": "T"})
        try:
            assert [name for name, _ in targets] == ["webhook"]
        finally:
            for _, coro in targets:
                coro.close()

    def test_missing_threshold_falls_back_to_critical(self):
        """未知级别按 CRITICAL 放行：宁可多推，不可漏推。"""
        manager = AlertManager(self._config("CRITICAL"))
        targets = manager._collect_dispatch_targets({"severity": "SOMETHING_NEW", "alert_type": "T"})
        try:
            assert [name for name, _ in targets] == ["webhook"]
        finally:
            for _, coro in targets:
                coro.close()


class TestAlertManagerFallback:
    """AlertManager 降级测试"""

    def test_fallback_to_file(self):
        """降级写文件"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {
                "enabled": True,
                "level": "INFO",
                "providers": [],
                "alert_fallback_dir": "data/test_alerts",
            }
        }
        manager = AlertManager(config)
        with tempfile.TemporaryDirectory() as tmpdir:
            manager._fallback_dir = tmpdir
            alert_data = {"alert_type": "TEST", "message": "msg", "timestamp": "2026-10-22T10:00:00"}
            manager._fallback_to_file(alert_data)
            from datetime import datetime
            date_str = datetime.now().strftime("%Y-%m-%d")
            path = os.path.join(tmpdir, f"alerts_{date_str}.jsonl")
            assert os.path.exists(path)
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
                assert "TEST" in content


class TestAlertManagerSpecialized:
    """AlertManager 专用告警测试"""

    @pytest.mark.asyncio
    async def test_send_trade_signal_alert(self):
        """发送交易信号告警"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        signal_data = {
            "direction": "long",
            "symbol": "BTC-USDT",
            "price": 50000.0,
            "quantity": 0.1,
            "leverage": 2,
            "strategy_name": "grid",
        }
        await manager.send_trade_signal_alert(signal_data)
        assert len(manager._alert_history) == 1
        assert manager._alert_history[0]["alert_type"] == "TRADE_SIGNAL"

    @pytest.mark.asyncio
    async def test_send_risk_alert(self):
        """发送风险告警"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        await manager.send_risk_alert("DRAWDOWN", "Drawdown exceeded", symbol="BTC-USDT")
        assert len(manager._alert_history) == 1
        assert manager._alert_history[0]["alert_type"] == "RISK_DRAWDOWN"

    @pytest.mark.asyncio
    async def test_send_system_alert(self):
        """发送系统告警"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        await manager.send_system_alert("HIGH_CPU", "CPU usage high")
        assert len(manager._alert_history) == 1
        assert manager._alert_history[0]["alert_type"] == "SYSTEM_HIGH_CPU"

    @pytest.mark.asyncio
    async def test_send_critical_alert(self):
        """发送严重告警"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        await manager.send_critical_alert("System failure", symbol="BTC-USDT")
        assert len(manager._alert_history) == 1
        assert manager._alert_history[0]["severity"] == "CRITICAL"

    @pytest.mark.asyncio
    async def test_send_daily_summary(self):
        """发送每日汇总"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        summary_data = {
            "total_trades": 10,
            "win_rate": 0.6,
            "total_pnl": 100.0,
            "max_win": 50.0,
            "max_loss": 20.0,
        }
        await manager.send_daily_summary(summary_data)
        assert len(manager._alert_history) == 1
        assert manager._alert_history[0]["alert_type"] == "DAILY_SUMMARY"


class TestAlertManagerHistory:
    """AlertManager 历史测试"""

    def test_get_alert_history_empty(self):
        """获取历史（空）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        history = manager.get_alert_history()
        assert history == []

    @pytest.mark.asyncio
    async def test_get_alert_history_with_limit(self):
        """获取历史（限制数量）"""
        config = {
            "monitoring": {"alert_webhook": ""},
            "notifications": {"enabled": True, "level": "INFO", "providers": []}
        }
        manager = AlertManager(config)
        for i in range(10):
            await manager.send_alert(f"TEST_{i}", f"message_{i}", "INFO")
        history = manager.get_alert_history(limit=5)
        assert len(history) == 5
        assert history[0]["alert_type"] == "TEST_9"
