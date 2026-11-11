"""
PerformanceMonitor 单元测试
覆盖性能监控器的核心功能：系统指标收集、Redis 状态监控、API 延迟测量、阈值告警、交易指标追踪
"""
import asyncio
import time
from datetime import datetime
from unittest.mock import Mock, MagicMock, patch, AsyncMock

import pytest

from monitoring.performance_monitor import PerformanceMonitor


class TestPerformanceMonitorInit:
    """PerformanceMonitor 初始化测试"""

    def test_default_init(self):
        """默认初始化"""
        config = {
            "hardware": {"max_cpu_usage": 90},
            "monitoring": {
                "api_latency_warning_ms": 3000,
                "api_latency_critical_ms": 8000,
            }
        }
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        assert monitor.config == config
        assert monitor.alert_manager == alert_manager
        assert monitor._max_cpu_usage == 90
        assert monitor._max_memory_usage == 85
        assert monitor._api_latency_warning_ms == 3000
        assert monitor._api_latency_critical_ms == 8000
        assert monitor._redis_cache is None
        assert monitor._okx_client is None

    def test_init_custom_thresholds(self):
        """自定义阈值"""
        config = {
            "hardware": {"max_cpu_usage": 80},
            "monitoring": {
                "api_latency_warning_ms": 2000,
                "api_latency_critical_ms": 5000,
            }
        }
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        assert monitor._max_cpu_usage == 80
        assert monitor._api_latency_warning_ms == 2000
        assert monitor._api_latency_critical_ms == 5000

    def test_set_dependencies(self):
        """设置依赖"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        redis_cache = Mock()
        okx_client = Mock()
        monitor.set_dependencies(redis_cache=redis_cache, okx_client=okx_client)
        assert monitor._redis_cache is redis_cache
        assert monitor._okx_client is okx_client


class TestPerformanceMonitorRedisStatus:
    """PerformanceMonitor Redis 状态监控测试"""

    def test_collect_redis_status_not_configured(self):
        """Redis 未配置"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        status = monitor._collect_redis_status()
        assert status["available"] is False
        assert status["reason"] == "not_configured"

    def test_collect_redis_status_available(self):
        """Redis 可用"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        redis_cache = Mock()
        redis_cache._redis_available = True
        redis_cache.health_check.return_value = True
        monitor.set_dependencies(redis_cache=redis_cache)
        status = monitor._collect_redis_status()
        assert status["available"] is True
        assert status["configured"] is True
        assert status["degraded_to_memory"] is False

    def test_collect_redis_status_degraded(self):
        """Redis 降级到内存"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        redis_cache = Mock()
        redis_cache._redis_available = False
        redis_cache._memory_cache = {"key1": "value1", "key2": "value2"}
        redis_cache.health_check.return_value = False
        monitor.set_dependencies(redis_cache=redis_cache)
        status = monitor._collect_redis_status()
        assert status["available"] is False
        assert status["degraded_to_memory"] is True
        assert status["memory_cache_size"] == 2

    def test_collect_redis_status_error(self):
        """Redis 状态收集异常"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        redis_cache = Mock()
        redis_cache._redis_available = True
        redis_cache.health_check.side_effect = Exception("Connection error")
        monitor.set_dependencies(redis_cache=redis_cache)
        status = monitor._collect_redis_status()
        assert status["available"] is False


class TestPerformanceMonitorAPILatency:
    """PerformanceMonitor API 延迟测量测试"""

    @pytest.mark.asyncio
    async def test_measure_api_latency_no_client(self):
        """测量 API 延迟（无客户端）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        latency = await monitor._measure_api_latency()
        assert latency == -1

    @pytest.mark.asyncio
    async def test_measure_api_latency_success(self):
        """测量 API 延迟（成功）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        okx_client = Mock()
        okx_client.get_account_info = Mock(return_value={})
        monitor.set_dependencies(okx_client=okx_client)
        latency = await monitor._measure_api_latency()
        assert latency >= 0  # 成功路径返回非负值（Mock 瞬间返回时可能为 0.0）
        assert len(monitor._api_latency_history) == 1

    @pytest.mark.asyncio
    async def test_measure_api_latency_failure(self):
        """测量 API 延迟（失败）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        okx_client = Mock()
        okx_client.get_account_info = Mock(side_effect=Exception("API error"))
        monitor.set_dependencies(okx_client=okx_client)
        latency = await monitor._measure_api_latency()
        assert latency == -1


class TestPerformanceMonitorTradeMetrics:
    """PerformanceMonitor 交易指标测试"""

    def test_update_trade_result_winning(self):
        """更新交易结果（盈利）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("grid", "BTC-USDT", 100.0)
        assert monitor._trade_metrics["total_trades"] == 1
        assert monitor._trade_metrics["winning_trades"] == 1
        assert monitor._trade_metrics["total_winning_pnl"] == 100.0
        assert monitor._trade_metrics["max_win"] == 100.0
        assert monitor._trade_metrics["win_rate"] == 1.0

    def test_update_trade_result_losing(self):
        """更新交易结果（亏损）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("trend", "ETH-USDT", -50.0)
        assert monitor._trade_metrics["total_trades"] == 1
        assert monitor._trade_metrics["losing_trades"] == 1
        assert monitor._trade_metrics["total_losing_pnl"] == 50.0
        assert monitor._trade_metrics["max_loss"] == 50.0
        assert monitor._trade_metrics["win_rate"] == 0.0

    def test_update_trade_result_multiple(self):
        """更新多次交易结果"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("grid", "BTC-USDT", 100.0)
        monitor.update_trade_result("grid", "ETH-USDT", 50.0)
        monitor.update_trade_result("trend", "SOL-USDT", -30.0)
        assert monitor._trade_metrics["total_trades"] == 3
        assert monitor._trade_metrics["winning_trades"] == 2
        assert monitor._trade_metrics["losing_trades"] == 1
        assert monitor._trade_metrics["win_rate"] == 2 / 3
        assert monitor._trade_metrics["profit_factor"] == 150.0 / 30.0

    def test_update_trade_result_strategy_pnl(self):
        """更新策略 PnL"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("grid", "BTC-USDT", 100.0)
        monitor.update_trade_result("grid", "ETH-USDT", 50.0)
        assert monitor._trade_metrics["strategy_pnl"]["grid"]["total"] == 150.0
        assert monitor._trade_metrics["strategy_pnl"]["grid"]["count"] == 2

    def test_update_trade_result_daily_trades(self):
        """更新每日交易"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("grid", "BTC-USDT", 100.0)
        today = str(datetime.now().date())
        assert today in monitor._trade_metrics["daily_trades"]
        assert monitor._trade_metrics["daily_trades"][today]["total"] == 1
        assert monitor._trade_metrics["daily_trades"][today]["winning"] == 1
        assert monitor._trade_metrics["daily_trades"][today]["pnl"] == 100.0

    def test_update_trade_result_profit_factor_no_loss(self):
        """盈亏比（无亏损）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("grid", "BTC-USDT", 100.0)
        assert monitor._trade_metrics["profit_factor"] == 999.0


class TestPerformanceMonitorQueries:
    """PerformanceMonitor 查询方法测试"""

    def test_get_metrics_empty(self):
        """获取指标（空）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        metrics = monitor.get_metrics()
        assert metrics == {}

    def test_get_uptime_zero(self):
        """获取运行时间（零）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        uptime = monitor.get_uptime()
        assert uptime == "00:00:00"

    def test_get_uptime_with_value(self):
        """获取运行时间（有值）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics["uptime"] = 3661
        uptime = monitor.get_uptime()
        assert uptime == "01:01:01"

    def test_get_trade_summary_empty(self):
        """获取交易摘要（空）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        summary = monitor.get_trade_summary()
        assert summary["total_trades"] == 0
        assert summary["win_rate"] == 0.0
        assert summary["total_pnl"] == 0.0

    def test_get_trade_summary_with_trades(self):
        """获取交易摘要（有交易）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor.update_trade_result("grid", "BTC-USDT", 100.0)
        monitor.update_trade_result("trend", "ETH-USDT", -50.0)
        summary = monitor.get_trade_summary()
        assert summary["total_trades"] == 2
        assert summary["winning_trades"] == 1
        assert summary["losing_trades"] == 1
        assert summary["win_rate"] == 0.5
        assert summary["total_pnl"] == 50.0
        assert summary["max_win"] == 100.0
        assert summary["max_loss"] == 50.0


class TestPerformanceMonitorAsync:
    """PerformanceMonitor 异步方法测试"""

    @pytest.mark.asyncio
    async def test_start_stop(self):
        """启动和停止"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        await monitor.start()
        assert monitor._monitor_task is not None
        await monitor.stop()
        assert monitor._monitor_task is None

    @pytest.mark.asyncio
    async def test_collect_metrics(self):
        """收集指标"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        await monitor._collect_metrics()
        metrics = monitor.get_metrics()
        assert "cpu" in metrics
        assert "memory" in metrics
        assert "disk" in metrics
        assert "network" in metrics
        assert "uptime" in metrics
        assert "redis" in metrics

    @pytest.mark.asyncio
    async def test_check_thresholds_cpu(self):
        """阈值检查（CPU）"""
        config = {"hardware": {"max_cpu_usage": 10}}
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics = {
            "cpu": {"system": 95},
            "memory": {"system": 50},
            "api_latency_ms": -1,
            "api_latency_avg_ms": 0,
            "redis": {},
        }
        await monitor._check_thresholds()
        alert_manager.send_system_alert.assert_called()
        call_args = alert_manager.send_system_alert.call_args[0]
        assert call_args[0] == "HIGH_CPU"

    @pytest.mark.asyncio
    async def test_check_thresholds_memory(self):
        """阈值检查（内存）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics = {
            "cpu": {"system": 50},
            "memory": {"system": 90},
            "api_latency_ms": -1,
            "api_latency_avg_ms": 0,
            "redis": {},
        }
        await monitor._check_thresholds()
        alert_manager.send_system_alert.assert_called()
        call_args = alert_manager.send_system_alert.call_args[0]
        assert call_args[0] == "HIGH_MEMORY"

    @pytest.mark.asyncio
    async def test_check_thresholds_api_latency_warning(self):
        """阈值检查（API 延迟警告）"""
        config = {
            "hardware": {"max_cpu_usage": 90},
            "monitoring": {
                "api_latency_warning_ms": 3000,
                "api_latency_critical_ms": 8000,
            }
        }
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics = {
            "cpu": {"system": 50},
            "memory": {"system": 50},
            "api_latency_ms": 4000,
            "api_latency_avg_ms": 4000,
            "redis": {},
        }
        await monitor._check_thresholds()
        alert_manager.send_system_alert.assert_called()
        call_args = alert_manager.send_system_alert.call_args[0]
        assert call_args[0] == "API_LATENCY_WARNING"

    @pytest.mark.asyncio
    async def test_check_thresholds_api_latency_critical(self):
        """阈值检查（API 延迟严重）"""
        config = {
            "hardware": {"max_cpu_usage": 90},
            "monitoring": {
                "api_latency_warning_ms": 3000,
                "api_latency_critical_ms": 8000,
            }
        }
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics = {
            "cpu": {"system": 50},
            "memory": {"system": 50},
            "api_latency_ms": 10000,
            "api_latency_avg_ms": 10000,
            "redis": {},
        }
        await monitor._check_thresholds()
        alert_manager.send_system_alert.assert_called()
        call_args = alert_manager.send_system_alert.call_args[0]
        assert call_args[0] == "API_LATENCY_CRITICAL"

    @pytest.mark.asyncio
    async def test_check_thresholds_redis_degraded(self):
        """阈值检查（Redis 降级）"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics = {
            "cpu": {"system": 50},
            "memory": {"system": 50},
            "api_latency_ms": -1,
            "api_latency_avg_ms": 0,
            "redis": {"degraded_to_memory": True, "configured": True, "memory_cache_size": 10},
        }
        await monitor._check_thresholds()
        alert_manager.send_system_alert.assert_called()
        call_args = alert_manager.send_system_alert.call_args[0]
        assert call_args[0] == "REDIS_DEGRADED"


class TestPerformanceMonitorExport:
    """PerformanceMonitor 导出功能测试"""

    def test_export_monitor_status(self):
        """导出监控状态"""
        config = {"hardware": {"max_cpu_usage": 90}}
        alert_manager = Mock()
        monitor = PerformanceMonitor(config, alert_manager)
        monitor._metrics = {
            "timestamp": "2026-10-22T10:00:00",
            "cpu": {"system": 50},
            "memory": {"system": 60},
            "redis": {"available": True},
            "api_latency_ms": 200,
            "api_latency_avg_ms": 250,
            "uptime": 3600,
        }
        with patch("monitoring.performance_monitor.atomic_write_json") as mock_write:
            monitor._export_monitor_status()
            mock_write.assert_called_once()
            filepath, data = mock_write.call_args[0]
            assert "timestamp" in data
            assert "cpu" in data
            assert "memory" in data
            assert "redis" in data
