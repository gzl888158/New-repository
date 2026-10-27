"""
MetricsCollector 单元测试
覆盖指标收集器的核心功能：单例模式、指标注册/记录/查询、回调系统、导出格式、文件持久化
"""
import asyncio
import json
import os
import tempfile
import threading
import time
from datetime import datetime
from unittest.mock import Mock, patch

import pytest

from monitoring.metrics_collector import (
    MetricValue,
    MetricSeries,
    MetricsCollector,
    get_metrics_collector,
)


class TestMetricValue:
    """MetricValue 数据类测试"""

    def test_create_basic(self):
        """基础创建"""
        mv = MetricValue(name="test_metric", value=42.5)
        assert mv.name == "test_metric"
        assert mv.value == 42.5
        assert isinstance(mv.timestamp, datetime)
        assert mv.labels == {}

    def test_create_with_labels(self):
        """带标签创建"""
        labels = {"strategy": "grid", "symbol": "BTC-USDT"}
        mv = MetricValue(name="pnl", value=100.0, labels=labels)
        assert mv.labels == labels

    def test_to_dict(self):
        """转换为字典"""
        mv = MetricValue(name="test", value=10.5, labels={"env": "prod"})
        d = mv.to_dict()
        assert d["name"] == "test"
        assert d["value"] == 10.5
        assert "timestamp" in d
        assert d["labels"] == {"env": "prod"}


class TestMetricSeries:
    """MetricSeries 指标序列测试"""

    def test_create_basic(self):
        """基础创建"""
        ms = MetricSeries(name="cpu_usage", description="CPU使用率", unit="%", metric_type="gauge")
        assert ms.name == "cpu_usage"
        assert ms.description == "CPU使用率"
        assert ms.unit == "%"
        assert ms.metric_type == "gauge"
        assert ms.values == []

    def test_add_value(self):
        """添加值"""
        ms = MetricSeries(name="test")
        ms.add_value(10.0)
        ms.add_value(20.0, labels={"env": "dev"})
        assert len(ms.values) == 2
        assert ms.values[0].value == 10.0
        assert ms.values[1].value == 20.0
        assert ms.values[1].labels == {"env": "dev"}

    def test_get_latest_empty(self):
        """获取最新值（空序列）"""
        ms = MetricSeries(name="test")
        assert ms.get_latest() is None

    def test_get_latest_with_values(self):
        """获取最新值"""
        ms = MetricSeries(name="test")
        ms.add_value(10.0)
        ms.add_value(20.0)
        latest = ms.get_latest()
        assert latest is not None
        assert latest.value == 20.0

    def test_get_values_limit(self):
        """获取最近N个值"""
        ms = MetricSeries(name="test")
        for i in range(10):
            ms.add_value(float(i))
        values = ms.get_values(limit=5)
        assert len(values) == 5
        assert values[0].value == 5.0
        assert values[-1].value == 9.0

    def test_get_statistics_empty(self):
        """统计信息（空序列）"""
        ms = MetricSeries(name="test")
        stats = ms.get_statistics()
        assert stats == {"min": 0, "max": 0, "avg": 0, "count": 0}

    def test_get_statistics_with_values(self):
        """统计信息"""
        ms = MetricSeries(name="test")
        for v in [10, 20, 30, 40, 50]:
            ms.add_value(float(v))
        stats = ms.get_statistics(window=100)
        assert stats["min"] == 10.0
        assert stats["max"] == 50.0
        assert stats["avg"] == 30.0
        assert stats["count"] == 5
        assert stats["latest"] == 50.0

    def test_get_statistics_window(self):
        """统计信息（窗口限制）"""
        ms = MetricSeries(name="test")
        for v in range(200):
            ms.add_value(float(v))
        stats = ms.get_statistics(window=50)
        assert stats["count"] == 50
        assert stats["min"] == 150.0
        assert stats["max"] == 199.0


class TestMetricsCollectorSingleton:
    """MetricsCollector 单例模式测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_singleton_pattern(self):
        """单例模式"""
        mc1 = MetricsCollector()
        mc2 = MetricsCollector()
        assert mc1 is mc2

    def test_singleton_thread_safe(self):
        """单例线程安全"""
        instances = []

        def create_instance():
            instances.append(MetricsCollector())

        threads = [threading.Thread(target=create_instance) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert all(inst is instances[0] for inst in instances)

    def test_get_metrics_collector(self):
        """工厂函数"""
        mc1 = get_metrics_collector()
        mc2 = get_metrics_collector()
        assert mc1 is mc2
        assert isinstance(mc1, MetricsCollector)


class TestMetricsCollectorInit:
    """MetricsCollector 初始化测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_default_init(self):
        """默认初始化"""
        mc = MetricsCollector()
        assert mc.max_series_length == 1000
        assert mc._running is False
        assert mc._collection_task is None
        assert len(mc._metrics) > 0

    def test_custom_max_series_length(self):
        """自定义序列长度"""
        mc = MetricsCollector(max_series_length=500)
        assert mc.max_series_length == 500

    def test_default_metrics_registered(self):
        """默认指标已注册"""
        mc = MetricsCollector()
        assert "trading_pnl_total" in mc._metrics
        assert "system_cpu_usage" in mc._metrics
        assert "strategy_pnl" in mc._metrics
        assert "position_count" in mc._metrics
        assert "risk_score" in mc._metrics


class TestMetricsCollectorRecord:
    """MetricsCollector 记录指标测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_record_new_metric(self):
        """记录新指标"""
        mc = MetricsCollector()
        mc.record("custom_metric", 42.5)
        assert "custom_metric" in mc._metrics
        value = mc.get_value("custom_metric")
        assert value == 42.5

    def test_record_existing_metric(self):
        """记录已存在指标"""
        mc = MetricsCollector()
        mc.record("trading_pnl_total", 100.0)
        mc.record("trading_pnl_total", 200.0)
        value = mc.get_value("trading_pnl_total")
        assert value == 200.0

    def test_record_with_labels(self):
        """带标签记录"""
        mc = MetricsCollector()
        labels = {"strategy": "grid", "symbol": "BTC-USDT"}
        mc.record("strategy_pnl", 50.0, labels=labels)
        metric = mc.get_metric("strategy_pnl")
        assert metric is not None
        latest = metric.get_latest()
        assert latest.labels == labels

    def test_record_max_series_length(self):
        """序列长度限制"""
        mc = MetricsCollector(max_series_length=10)
        for i in range(20):
            mc.record("test_metric", float(i))
        metric = mc.get_metric("test_metric")
        assert len(metric.values) == 10
        assert metric.values[0].value == 10.0

    def test_increment_new_metric(self):
        """增加计数器（新指标）"""
        mc = MetricsCollector()
        mc.register_metric("trade_count", "交易次数", "count", "counter")
        mc.increment("trade_count", 1)
        value = mc.get_value("trade_count")
        assert value == 1.0

    def test_increment_existing_metric(self):
        """增加计数器（已存在）"""
        mc = MetricsCollector()
        mc.register_metric("trade_count", "交易次数", "count", "counter")
        mc.increment("trade_count", 5)
        mc.increment("trade_count", 3)
        value = mc.get_value("trade_count")
        assert value == 8.0


class TestMetricsCollectorQuery:
    """MetricsCollector 查询指标测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_get_metric_exists(self):
        """获取指标（存在）"""
        mc = MetricsCollector()
        metric = mc.get_metric("trading_pnl_total")
        assert metric is not None
        assert metric.name == "trading_pnl_total"

    def test_get_metric_not_exists(self):
        """获取指标（不存在）"""
        mc = MetricsCollector()
        metric = mc.get_metric("nonexistent_metric")
        assert metric is None

    def test_get_value_exists(self):
        """获取值（存在）"""
        mc = MetricsCollector()
        mc.record("test_metric", 42.5)
        value = mc.get_value("test_metric")
        assert value == 42.5

    def test_get_value_not_exists(self):
        """获取值（不存在）"""
        mc = MetricsCollector()
        value = mc.get_value("nonexistent_metric")
        assert value is None

    def test_get_value_empty_series(self):
        """获取值（空序列）"""
        mc = MetricsCollector()
        mc.register_metric("empty_metric")
        value = mc.get_value("empty_metric")
        assert value is None

    def test_get_statistics(self):
        """获取统计信息"""
        mc = MetricsCollector()
        for v in [10, 20, 30]:
            mc.record("test_metric", float(v))
        stats = mc.get_statistics("test_metric", window=100)
        assert stats["min"] == 10.0
        assert stats["max"] == 30.0
        assert stats["avg"] == 20.0
        assert stats["count"] == 3

    def test_get_statistics_not_exists(self):
        """获取统计信息（不存在）"""
        mc = MetricsCollector()
        stats = mc.get_statistics("nonexistent_metric")
        assert stats == {}

    def test_get_all_metrics(self):
        """获取所有指标"""
        mc = MetricsCollector()
        mc.record("custom_metric", 100.0)
        all_metrics = mc.get_all_metrics()
        assert "custom_metric" in all_metrics
        assert "trading_pnl_total" in all_metrics
        assert "latest" in all_metrics["custom_metric"]
        assert "statistics" in all_metrics["custom_metric"]

    def test_get_business_metrics(self):
        """获取业务指标"""
        mc = MetricsCollector()
        mc.record("trading_pnl_total", 100.0)
        mc.record("system_cpu_usage", 50.0)
        business = mc.get_business_metrics()
        assert "trading_pnl_total" in business
        assert "system_cpu_usage" not in business

    def test_get_system_metrics(self):
        """获取系统指标"""
        mc = MetricsCollector()
        mc.record("trading_pnl_total", 100.0)
        mc.record("system_cpu_usage", 50.0)
        system = mc.get_system_metrics()
        assert "system_cpu_usage" in system
        assert "trading_pnl_total" not in system

    def test_get_strategy_metrics_all(self):
        """获取策略指标（全部）"""
        mc = MetricsCollector()
        mc.record("strategy_pnl", 50.0, labels={"strategy": "grid"})
        mc.record("strategy_trades", 10.0, labels={"strategy": "trend"})
        strategy = mc.get_strategy_metrics()
        assert "strategy_pnl" in strategy
        assert "strategy_trades" in strategy

    def test_get_strategy_metrics_filtered(self):
        """获取策略指标（过滤）"""
        mc = MetricsCollector()
        mc.record("strategy_pnl", 50.0, labels={"strategy": "grid"})
        mc.record("strategy_pnl", 30.0, labels={"strategy": "trend"})
        strategy = mc.get_strategy_metrics(strategy_name="grid")
        assert "strategy_pnl" in strategy
        assert len(strategy["strategy_pnl"]["values"]) == 1
        assert strategy["strategy_pnl"]["values"][0]["labels"]["strategy"] == "grid"


class TestMetricsCollectorCallbacks:
    """MetricsCollector 回调系统测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_register_callback_exact_match(self):
        """注册回调（精确匹配）"""
        mc = MetricsCollector()
        callback = Mock()
        mc.register_callback("test_metric", callback)
        mc.record("test_metric", 42.0)
        callback.assert_called_once_with("test_metric", 42.0, {})

    def test_register_callback_wildcard(self):
        """注册回调（通配符）"""
        mc = MetricsCollector()
        callback = Mock()
        mc.register_callback("*", callback)
        mc.record("any_metric", 100.0)
        callback.assert_called_once()

    def test_register_callback_prefix(self):
        """注册回调（前缀匹配）"""
        mc = MetricsCollector()
        callback = Mock()
        mc.register_callback("trading_", callback)
        mc.record("trading_pnl_total", 50.0)
        callback.assert_called_once()

    def test_callback_with_labels(self):
        """回调带标签"""
        mc = MetricsCollector()
        callback = Mock()
        mc.register_callback("test_metric", callback)
        labels = {"env": "prod"}
        mc.record("test_metric", 42.0, labels=labels)
        callback.assert_called_once_with("test_metric", 42.0, labels)

    def test_callback_exception_handling(self):
        """回调异常处理"""
        mc = MetricsCollector()

        def failing_callback(name, value, labels):
            raise ValueError("Callback error")

        mc.register_callback("test_metric", failing_callback)
        # 不应抛出异常
        mc.record("test_metric", 42.0)

    def test_multiple_callbacks(self):
        """多个回调"""
        mc = MetricsCollector()
        callback1 = Mock()
        callback2 = Mock()
        mc.register_callback("test_metric", callback1)
        mc.register_callback("test_metric", callback2)
        mc.record("test_metric", 42.0)
        callback1.assert_called_once()
        callback2.assert_called_once()


class TestMetricsCollectorExport:
    """MetricsCollector 导出功能测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_export_prometheus_empty(self):
        """导出 Prometheus 格式（空）"""
        mc = MetricsCollector()
        mc.clear()
        prometheus = mc.export_prometheus()
        assert isinstance(prometheus, str)

    def test_export_prometheus_with_values(self):
        """导出 Prometheus 格式"""
        mc = MetricsCollector()
        mc.record("test_metric", 42.5)
        prometheus = mc.export_prometheus()
        assert "test_metric" in prometheus
        assert "42.5" in prometheus

    def test_export_prometheus_with_labels(self):
        """导出 Prometheus 格式（带标签）"""
        mc = MetricsCollector()
        mc.record("test_metric", 42.5, labels={"env": "prod"})
        prometheus = mc.export_prometheus()
        assert 'env="prod"' in prometheus

    def test_export_json(self):
        """导出 JSON 格式"""
        mc = MetricsCollector()
        mc.record("test_metric", 42.5)
        json_str = mc.export_json()
        data = json.loads(json_str)
        assert "test_metric" in data
        assert "latest" in data["test_metric"]

    def test_save_to_file(self):
        """保存到文件"""
        mc = MetricsCollector()
        mc.record("test_metric", 42.5)
        mc.record("test_metric", 50.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "metrics.json")
            mc.save_to_file(filepath)

            assert os.path.exists(filepath)
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            assert "timestamp" in data
            assert "metrics" in data
            assert "test_metric" in data["metrics"]

    def test_save_to_file_creates_directory(self):
        """保存到文件（自动创建目录）"""
        mc = MetricsCollector()
        mc.record("test_metric", 42.5)

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "subdir", "metrics.json")
            mc.save_to_file(filepath)
            assert os.path.exists(filepath)

    def test_load_from_file_not_exists(self):
        """从文件加载（不存在）"""
        mc = MetricsCollector()
        result = mc.load_from_file("/nonexistent/path/metrics.json")
        assert result is False

    def test_load_from_file(self):
        """从文件加载"""
        mc1 = MetricsCollector()
        mc1.record("test_metric", 42.5)
        mc1.record("test_metric", 50.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "metrics.json")
            mc1.save_to_file(filepath)

            # 重置单例
            MetricsCollector._instance = None
            mc2 = MetricsCollector()
            result = mc2.load_from_file(filepath)

            assert result is True
            value = mc2.get_value("test_metric")
            assert value == 50.0

    def test_load_from_file_invalid_json(self):
        """从文件加载（无效 JSON）"""
        mc = MetricsCollector()

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = os.path.join(tmpdir, "metrics.json")
            with open(filepath, "w") as f:
                f.write("invalid json")

            result = mc.load_from_file(filepath)
            assert result is False


class TestMetricsCollectorCollection:
    """MetricsCollector 定时收集测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    @pytest.mark.asyncio
    async def test_start_collection(self):
        """开始定时收集"""
        mc = MetricsCollector()
        mc.start_collection(interval_seconds=60)
        assert mc._running is True
        assert mc._collection_task is not None
        mc.stop_collection()
        try:
            await mc._collection_task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_start_collection_already_running(self):
        """开始定时收集（已运行）"""
        mc = MetricsCollector()
        mc.start_collection(interval_seconds=60)
        task1 = mc._collection_task
        mc.start_collection(interval_seconds=60)
        task2 = mc._collection_task
        assert task1 is task2
        mc.stop_collection()
        try:
            await mc._collection_task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_stop_collection(self):
        """停止定时收集"""
        mc = MetricsCollector()
        mc.start_collection(interval_seconds=60)
        mc.stop_collection()
        assert mc._running is False
        try:
            await mc._collection_task
        except asyncio.CancelledError:
            pass

    @pytest.mark.asyncio
    async def test_collect_system_metrics(self):
        """收集系统指标"""
        mc = MetricsCollector()

        with patch("psutil.cpu_percent", return_value=50.0):
            with patch("psutil.virtual_memory") as mock_mem:
                mock_mem.return_value.used = 1024 * 1024 * 1024
                await mc._collect_system_metrics()

        cpu = mc.get_value("system_cpu_usage")
        assert cpu == 50.0
        memory = mc.get_value("system_memory_usage")
        assert memory == 1024.0

    @pytest.mark.asyncio
    async def test_collect_system_metrics_no_psutil(self):
        """收集系统指标（无 psutil）"""
        mc = MetricsCollector()

        with patch.dict("sys.modules", {"psutil": None}):
            await mc._collect_system_metrics()

        # 不应抛出异常


class TestMetricsCollectorClear:
    """MetricsCollector 清空功能测试"""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """每个测试前重置单例"""
        MetricsCollector._instance = None
        yield
        MetricsCollector._instance = None

    def test_clear(self):
        """清空所有指标"""
        mc = MetricsCollector()
        mc.record("custom_metric", 42.5)
        assert "custom_metric" in mc._metrics

        mc.clear()
        assert "custom_metric" not in mc._metrics
        assert "trading_pnl_total" in mc._metrics
