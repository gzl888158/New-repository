"""
HealthScorer 单元测试
覆盖健康评分器的核心功能：组件评分、加权计算、历史追踪、状态导出
"""
import json
import os
import tempfile
from datetime import datetime
from unittest.mock import Mock, patch, MagicMock

import pytest

from monitoring.health_scorer import (
    HealthLevel,
    HealthComponent,
    ComponentScore,
    HealthScorer,
)


class TestHealthLevel:
    """HealthLevel 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert HealthLevel.EXCELLENT.value == "excellent"
        assert HealthLevel.GOOD.value == "good"
        assert HealthLevel.WARNING.value == "warning"
        assert HealthLevel.CRITICAL.value == "critical"


class TestHealthComponent:
    """HealthComponent 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert HealthComponent.CPU.value == "cpu"
        assert HealthComponent.MEMORY.value == "memory"
        assert HealthComponent.STRATEGIES.value == "strategies"
        assert HealthComponent.POSITIONS.value == "positions"


class TestComponentScore:
    """ComponentScore 类测试"""

    def test_create_basic(self):
        """基础创建"""
        score = ComponentScore(HealthComponent.CPU, 85.0, HealthLevel.GOOD)
        assert score.component == HealthComponent.CPU
        assert score.score == 85.0
        assert score.level == HealthLevel.GOOD
        assert score.details == {}
        assert isinstance(score.timestamp, datetime)

    def test_create_with_details(self):
        """带详情创建"""
        details = {"usage": 50, "cores": 8}
        score = ComponentScore(HealthComponent.CPU, 100.0, HealthLevel.EXCELLENT, details)
        assert score.details == details


class TestHealthScorerInit:
    """HealthScorer 初始化测试"""

    def test_default_init(self):
        """默认初始化"""
        config = {}
        scorer = HealthScorer(config)
        assert scorer.config == config
        assert len(scorer._component_weights) == 10
        assert scorer._last_score is None
        assert scorer._last_update is None

    def test_component_weights(self):
        """组件权重"""
        config = {}
        scorer = HealthScorer(config)
        assert scorer._component_weights[HealthComponent.STRATEGIES] == 0.25
        assert scorer._component_weights[HealthComponent.POSITIONS] == 0.15
        assert scorer._component_weights[HealthComponent.API] == 0.15


class TestHealthScorerCPUScore:
    """HealthScorer CPU 评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_cpu_excellent(self, scorer):
        """CPU 优秀（<40%）"""
        metrics = {"cpu": {"system": 30, "process": 10}}
        score = scorer._calculate_cpu_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT
        assert score.details["system_usage_pct"] == 30

    def test_cpu_good(self, scorer):
        """CPU 良好（40-60%）"""
        metrics = {"cpu": {"system": 50, "process": 20}}
        score = scorer._calculate_cpu_score(metrics)
        assert score.score == 85
        assert score.level == HealthLevel.GOOD

    def test_cpu_warning(self, scorer):
        """CPU 警告（60-80%）"""
        metrics = {"cpu": {"system": 70, "process": 30}}
        score = scorer._calculate_cpu_score(metrics)
        assert score.score == 65
        assert score.level == HealthLevel.WARNING

    def test_cpu_critical(self, scorer):
        """CPU 严重（>80%）"""
        metrics = {"cpu": {"system": 90, "process": 40}}
        score = scorer._calculate_cpu_score(metrics)
        assert score.score == 80
        assert score.level == HealthLevel.CRITICAL

    def test_cpu_zero_usage(self, scorer):
        """CPU 零使用率"""
        metrics = {"cpu": {"system": 0, "process": 0}}
        score = scorer._calculate_cpu_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT


class TestHealthScorerMemoryScore:
    """HealthScorer 内存评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_memory_excellent(self, scorer):
        """内存优秀（<50%）"""
        metrics = {"memory": {"system": 40, "available": 8.5}}
        score = scorer._calculate_memory_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT

    def test_memory_good(self, scorer):
        """内存良好（50-70%）"""
        metrics = {"memory": {"system": 60, "available": 6.0}}
        score = scorer._calculate_memory_score(metrics)
        assert score.score == 85
        assert score.level == HealthLevel.GOOD

    def test_memory_warning(self, scorer):
        """内存警告（70-85%）"""
        metrics = {"memory": {"system": 80, "available": 3.0}}
        score = scorer._calculate_memory_score(metrics)
        assert score.score == 60
        assert score.level == HealthLevel.WARNING

    def test_memory_critical(self, scorer):
        """内存严重（>85%）"""
        metrics = {"memory": {"system": 95, "available": 1.0}}
        score = scorer._calculate_memory_score(metrics)
        assert score.score == 60
        assert score.level == HealthLevel.CRITICAL


class TestHealthScorerDiskScore:
    """HealthScorer 磁盘评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_disk_excellent(self, scorer):
        """磁盘优秀（<60%）"""
        metrics = {"disk": {"usage": 50, "free": 100.0}}
        score = scorer._calculate_disk_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT

    def test_disk_good(self, scorer):
        """磁盘良好（60-75%）"""
        metrics = {"disk": {"usage": 70, "free": 60.0}}
        score = scorer._calculate_disk_score(metrics)
        assert score.score == 85
        assert score.level == HealthLevel.GOOD

    def test_disk_warning(self, scorer):
        """磁盘警告（75-90%）"""
        metrics = {"disk": {"usage": 85, "free": 30.0}}
        score = scorer._calculate_disk_score(metrics)
        assert score.score == 60
        assert score.level == HealthLevel.WARNING

    def test_disk_critical(self, scorer):
        """磁盘严重（>90%）"""
        metrics = {"disk": {"usage": 95, "free": 10.0}}
        score = scorer._calculate_disk_score(metrics)
        assert score.score == 75
        assert score.level == HealthLevel.CRITICAL


class TestHealthScorerNetworkScore:
    """HealthScorer 网络评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_network_excellent(self, scorer):
        """网络优秀（有流量）"""
        metrics = {"network": {"bytes_sent": 1000, "bytes_recv": 2000}}
        score = scorer._calculate_network_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT

    def test_network_warning(self, scorer):
        """网络警告（无流量）"""
        metrics = {"network": {"bytes_sent": 0, "bytes_recv": 0}}
        score = scorer._calculate_network_score(metrics)
        assert score.score == 50
        assert score.level == HealthLevel.WARNING


class TestHealthScorerAPIScore:
    """HealthScorer API 评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_api_excellent(self, scorer):
        """API 优秀（<500ms）"""
        metrics = {"api_latency_ms": 100, "api_latency_avg_ms": 200}
        score = scorer._calculate_api_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT

    def test_api_good(self, scorer):
        """API 良好（500-1500ms）"""
        metrics = {"api_latency_ms": 800, "api_latency_avg_ms": 1000}
        score = scorer._calculate_api_score(metrics)
        assert score.score == 85
        assert score.level == HealthLevel.GOOD

    def test_api_warning(self, scorer):
        """API 警告（1500-3000ms）"""
        metrics = {"api_latency_ms": 2000, "api_latency_avg_ms": 2500}
        score = scorer._calculate_api_score(metrics)
        assert score.score == 60
        assert score.level == HealthLevel.WARNING

    def test_api_critical(self, scorer):
        """API 严重（>3000ms）"""
        metrics = {"api_latency_ms": 4000, "api_latency_avg_ms": 5000}
        score = scorer._calculate_api_score(metrics)
        assert score.score == 60.0
        assert score.level == HealthLevel.CRITICAL

    def test_api_negative_latency(self, scorer):
        """API 负延迟（错误）"""
        metrics = {"api_latency_ms": -100, "api_latency_avg_ms": 0}
        score = scorer._calculate_api_score(metrics)
        assert score.score == 0
        assert score.level == HealthLevel.CRITICAL


class TestHealthScorerRedisScore:
    """HealthScorer Redis 评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_redis_excellent(self, scorer):
        """Redis 优秀（可用）"""
        metrics = {"redis": {"available": True, "degraded_to_memory": False}}
        score = scorer._calculate_redis_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT

    def test_redis_warning(self, scorer):
        """Redis 警告（降级到内存）"""
        metrics = {"redis": {"available": False, "degraded_to_memory": True}}
        score = scorer._calculate_redis_score(metrics)
        assert score.score == 70
        assert score.level == HealthLevel.WARNING

    def test_redis_critical(self, scorer):
        """Redis 严重（不可用）"""
        metrics = {"redis": {"available": False, "degraded_to_memory": False}}
        score = scorer._calculate_redis_score(metrics)
        assert score.score == 30
        assert score.level == HealthLevel.CRITICAL


class TestHealthScorerDatabaseScore:
    """HealthScorer 数据库评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        config = {"sqlite": {"db_path": ":memory:"}}
        return HealthScorer(config)

    def test_database_excellent(self, scorer):
        """数据库优秀（连接成功）"""
        score = scorer._calculate_database_score({})
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT
        assert score.details["status"] == "connected"

    def test_database_critical(self, scorer):
        """数据库严重（连接失败）"""
        scorer.config = {"sqlite": {"db_path": "/nonexistent/path/db.sqlite"}}
        score = scorer._calculate_database_score({})
        assert score.score == 30
        assert score.level == HealthLevel.CRITICAL
        assert score.details["status"] == "error"


class TestHealthScorerStrategyScore:
    """HealthScorer 策略评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_strategy_no_data(self, scorer):
        """策略无数据"""
        score = scorer._calculate_strategy_score()
        assert score.score == 70
        assert score.level == HealthLevel.WARNING
        assert score.details["status"] == "no_data"

    def test_strategy_excellent(self, scorer):
        """策略优秀（90%+健康）"""
        scorer._strategy_health_cache = {
            "grid": {"healthy": True},
            "trend": {"healthy": True},
            "scalping": {"healthy": True},
        }
        score = scorer._calculate_strategy_score()
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT
        assert score.details["health_ratio"] == 1.0

    def test_strategy_good(self, scorer):
        """策略良好（70-90%健康）"""
        scorer._strategy_health_cache = {
            "grid": {"healthy": True},
            "trend": {"healthy": True},
            "scalping": {"healthy": True},
            "arbitrage": {"healthy": False},
        }
        score = scorer._calculate_strategy_score()
        assert score.score == 80
        assert score.level == HealthLevel.GOOD

    def test_strategy_warning(self, scorer):
        """策略警告（50-70%健康）"""
        scorer._strategy_health_cache = {
            "grid": {"healthy": True},
            "trend": {"healthy": True},
            "scalping": {"healthy": False},
        }
        score = scorer._calculate_strategy_score()
        assert score.score == 55
        assert score.level == HealthLevel.WARNING

    def test_strategy_critical(self, scorer):
        """策略严重（<50%健康）"""
        scorer._strategy_health_cache = {
            "grid": {"healthy": False},
            "trend": {"healthy": False},
            "scalping": {"healthy": True},
        }
        score = scorer._calculate_strategy_score()
        assert score.level == HealthLevel.CRITICAL


class TestHealthScorerPositionScore:
    """HealthScorer 持仓评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_position_no_positions(self, scorer):
        """无持仓"""
        score = scorer._calculate_position_score()
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT
        assert score.details["status"] == "no_positions"

    def test_position_excellent(self, scorer):
        """持仓优秀（无风险）"""
        scorer._position_health_cache = {
            "BTC-USDT": {"risky": False},
            "ETH-USDT": {"risky": False},
        }
        score = scorer._calculate_position_score()
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT

    def test_position_good(self, scorer):
        """持仓良好（<20%风险）"""
        scorer._position_health_cache = {
            "BTC-USDT": {"risky": False},
            "ETH-USDT": {"risky": False},
            "SOL-USDT": {"risky": False},
            "DOGE-USDT": {"risky": False},
            "SHIB-USDT": {"risky": True},
        }
        score = scorer._calculate_position_score()
        assert score.score == 80
        assert score.level == HealthLevel.GOOD

    def test_position_warning(self, scorer):
        """持仓警告（20-50%风险）"""
        scorer._position_health_cache = {
            "BTC-USDT": {"risky": False},
            "ETH-USDT": {"risky": False},
            "SOL-USDT": {"risky": True},
        }
        score = scorer._calculate_position_score()
        assert score.score == 55
        assert score.level == HealthLevel.WARNING

    def test_position_critical(self, scorer):
        """持仓严重（>50%风险）"""
        scorer._position_health_cache = {
            "BTC-USDT": {"risky": True},
            "ETH-USDT": {"risky": True},
            "SOL-USDT": {"risky": False},
        }
        score = scorer._calculate_position_score()
        assert score.level == HealthLevel.CRITICAL


class TestHealthScorerSystemScore:
    """HealthScorer 系统评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_system_warning(self, scorer):
        """系统警告（<5分钟）"""
        metrics = {"uptime": 100}
        score = scorer._calculate_system_score(metrics)
        assert score.score == 70
        assert score.level == HealthLevel.WARNING

    def test_system_good(self, scorer):
        """系统良好（5分钟-1小时）"""
        metrics = {"uptime": 1800}
        score = scorer._calculate_system_score(metrics)
        assert score.score == 90
        assert score.level == HealthLevel.GOOD

    def test_system_excellent(self, scorer):
        """系统优秀（>1小时）"""
        metrics = {"uptime": 7200}
        score = scorer._calculate_system_score(metrics)
        assert score.score == 100
        assert score.level == HealthLevel.EXCELLENT


class TestHealthScorerOverallScore:
    """HealthScorer 综合评分测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({"sqlite": {"db_path": ":memory:"}})

    def test_overall_score_empty_metrics(self, scorer):
        """综合评分（空指标）"""
        result = scorer.calculate_overall_score()
        assert "overall_score" in result
        assert "overall_level" in result
        assert "timestamp" in result
        assert "components" in result
        assert 0 <= result["overall_score"] <= 100

    def test_overall_score_excellent(self, scorer):
        """综合评分优秀"""
        metrics = {
            "cpu": {"system": 20, "process": 5},
            "memory": {"system": 30, "available": 12.0},
            "disk": {"usage": 40, "free": 200.0},
            "network": {"bytes_sent": 1000, "bytes_recv": 2000},
            "api_latency_ms": 100,
            "api_latency_avg_ms": 150,
            "redis": {"available": True, "degraded_to_memory": False},
            "uptime": 7200,
        }
        scorer._strategy_health_cache = {"grid": {"healthy": True}}
        scorer._position_health_cache = {"BTC-USDT": {"risky": False}}

        result = scorer.calculate_overall_score(metrics)
        assert result["overall_score"] >= 90
        assert result["overall_level"] == "excellent"

    def test_overall_score_critical(self, scorer):
        """综合评分严重"""
        metrics = {
            "cpu": {"system": 95, "process": 50},
            "memory": {"system": 98, "available": 0.5},
            "disk": {"usage": 98, "free": 5.0},
            "network": {"bytes_sent": 0, "bytes_recv": 0},
            "api_latency_ms": 10000,
            "api_latency_avg_ms": 8000,
            "redis": {"available": False, "degraded_to_memory": False},
            "uptime": 10,
        }
        scorer._strategy_health_cache = {"grid": {"healthy": False}, "trend": {"healthy": False}}
        scorer._position_health_cache = {"BTC-USDT": {"risky": True}}

        result = scorer.calculate_overall_score(metrics)
        assert result["overall_score"] < 60
        assert result["overall_level"] == "critical"

    def test_overall_score_updates_history(self, scorer):
        """综合评分更新历史"""
        scorer.calculate_overall_score()
        scorer.calculate_overall_score()
        history = scorer.get_score_history()
        assert len(history) == 2

    def test_overall_score_updates_last(self, scorer):
        """综合评分更新最后评分"""
        result = scorer.calculate_overall_score()
        last = scorer.get_last_score()
        assert last is not None
        assert last["overall_score"] == result["overall_score"]


class TestHealthScorerCacheUpdates:
    """HealthScorer 缓存更新测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({})

    def test_update_strategy_health(self, scorer):
        """更新策略健康状态"""
        scorer.update_strategy_health("grid", True, {"win_rate": 0.65})
        assert "grid" in scorer._strategy_health_cache
        assert scorer._strategy_health_cache["grid"]["healthy"] is True
        assert scorer._strategy_health_cache["grid"]["details"]["win_rate"] == 0.65

    def test_update_position_health(self, scorer):
        """更新持仓健康状态"""
        scorer.update_position_health("BTC-USDT", False, {"pnl": 100})
        assert "BTC-USDT" in scorer._position_health_cache
        assert scorer._position_health_cache["BTC-USDT"]["risky"] is False
        assert scorer._position_health_cache["BTC-USDT"]["details"]["pnl"] == 100


class TestHealthScorerHistory:
    """HealthScorer 历史记录测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({"sqlite": {"db_path": ":memory:"}})

    def test_get_score_history_empty(self, scorer):
        """获取历史（空）"""
        history = scorer.get_score_history()
        assert history == []

    def test_get_score_history_with_limit(self, scorer):
        """获取历史（限制数量）"""
        for _ in range(10):
            scorer.calculate_overall_score()
        history = scorer.get_score_history(limit=5)
        assert len(history) == 5

    def test_get_score_history_max_length(self, scorer):
        """获取历史（最大长度）"""
        for _ in range(150):
            scorer.calculate_overall_score()
        history = scorer.get_score_history(limit=100)
        assert len(history) == 100


class TestHealthScorerExport:
    """HealthScorer 导出功能测试"""

    @pytest.fixture
    def scorer(self):
        """创建评分器"""
        return HealthScorer({"sqlite": {"db_path": ":memory:"}})

    def test_export_status(self, scorer):
        """导出状态"""
        scorer.calculate_overall_score()
        scorer.update_strategy_health("grid", True)
        scorer.update_position_health("BTC-USDT", False)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("monitoring.health_scorer.atomic_write_json") as mock_write:
                scorer.export_status()
                mock_write.assert_called_once()
                filepath, data = mock_write.call_args[0]
                assert "last_score" in data
                assert "strategy_health" in data
                assert "position_health" in data
