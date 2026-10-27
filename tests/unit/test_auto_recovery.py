"""
AutoRecovery 单元测试
覆盖自动恢复模块的核心功能：状态机、恢复策略、自愈机制、故障模式分析
"""
import asyncio
import time
from datetime import datetime
from unittest.mock import Mock, MagicMock, AsyncMock, patch

import pytest

from monitoring.auto_recovery import (
    RecoveryState,
    FailureType,
    RecoveryAction,
    RecoveryAttempt,
    RecoveryPolicy,
    AutoRecovery,
)


class TestRecoveryState:
    """RecoveryState 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert RecoveryState.IDLE.value == "idle"
        assert RecoveryState.DETECTING.value == "detecting"
        assert RecoveryState.RECOVERING.value == "recovering"
        assert RecoveryState.RECOVERED.value == "recovered"
        assert RecoveryState.FAILED.value == "failed"
        assert RecoveryState.MANUAL_INTERVENTION.value == "manual_intervention"


class TestFailureType:
    """FailureType 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert FailureType.NETWORK.value == "network"
        assert FailureType.API.value == "api"
        assert FailureType.REDIS.value == "redis"
        assert FailureType.DATABASE.value == "database"
        assert FailureType.STRATEGY.value == "strategy"
        assert FailureType.WEBSOCKET.value == "websocket"


class TestRecoveryAction:
    """RecoveryAction 枚举测试"""

    def test_enum_values(self):
        """枚举值"""
        assert RecoveryAction.RETRY.value == "retry"
        assert RecoveryAction.RECONNECT.value == "reconnect"
        assert RecoveryAction.RESET_STATE.value == "reset_state"
        assert RecoveryAction.FALLBACK.value == "fallback"
        assert RecoveryAction.RESTART_SERVICE.value == "restart_service"
        assert RecoveryAction.MANUAL.value == "manual"


class TestRecoveryAttempt:
    """RecoveryAttempt 类测试"""

    def test_create_attempt(self):
        """创建尝试记录"""
        attempt = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 1)
        assert attempt.failure_type == FailureType.NETWORK
        assert attempt.action == RecoveryAction.RETRY
        assert attempt.attempt == 1
        assert attempt.success is False
        assert attempt.error is None
        assert isinstance(attempt.start_time, datetime)

    def test_complete_success(self):
        """完成（成功）"""
        attempt = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 1)
        time.sleep(0.01)
        attempt.complete(True)
        assert attempt.success is True
        assert attempt.error is None
        assert attempt.duration_ms > 0
        assert isinstance(attempt.end_time, datetime)

    def test_complete_failure(self):
        """完成（失败）"""
        attempt = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 1)
        attempt.complete(False, "Connection timeout")
        assert attempt.success is False
        assert attempt.error == "Connection timeout"


class TestRecoveryPolicy:
    """RecoveryPolicy 类测试"""

    def test_create_policy(self):
        """创建策略"""
        policy = RecoveryPolicy(
            FailureType.NETWORK,
            max_attempts=5,
            base_delay_seconds=3,
            max_delay_seconds=30,
            actions=[RecoveryAction.RECONNECT, RecoveryAction.RETRY]
        )
        assert policy.failure_type == FailureType.NETWORK
        assert policy.max_attempts == 5
        assert policy.base_delay_seconds == 3
        assert policy.max_delay_seconds == 30
        assert len(policy.actions) == 2

    def test_get_delay_exponential(self):
        """获取延迟（指数增长）"""
        policy = RecoveryPolicy(FailureType.NETWORK, base_delay_seconds=2, max_delay_seconds=60)
        assert policy.get_delay(1) == 2
        assert policy.get_delay(2) == 4
        assert policy.get_delay(3) == 8
        assert policy.get_delay(4) == 16
        assert policy.get_delay(5) == 32

    def test_get_delay_capped(self):
        """获取延迟（上限）"""
        policy = RecoveryPolicy(FailureType.NETWORK, base_delay_seconds=10, max_delay_seconds=30)
        assert policy.get_delay(1) == 10
        assert policy.get_delay(2) == 20
        assert policy.get_delay(3) == 30
        assert policy.get_delay(4) == 30


class TestAutoRecoveryInit:
    """AutoRecovery 初始化测试"""

    def test_default_init(self):
        """默认初始化"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        assert recovery._state == RecoveryState.IDLE
        assert recovery._current_failure is None
        assert len(recovery._policies) == 8
        assert len(recovery._action_handlers) == 0

    def test_set_dependencies(self):
        """设置依赖"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        okx_client = Mock()
        redis_cache = Mock()
        recovery.set_dependencies(okx_client=okx_client, redis_cache=redis_cache)
        assert recovery._dependencies["okx_client"] is okx_client
        assert recovery._dependencies["redis_cache"] is redis_cache

    def test_register_action_handler(self):
        """注册动作处理器"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        handler = AsyncMock()
        recovery.register_action_handler("custom_action", handler)
        assert "custom_action" in recovery._action_handlers


class TestAutoRecoveryDetectAndRecover:
    """AutoRecovery 检测与恢复测试"""

    @pytest.mark.asyncio
    async def test_detect_and_recover_success(self):
        """检测与恢复（成功）"""
        config = {}
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        recovery = AutoRecovery(config, alert_manager)
        
        okx_client = Mock()
        okx_client.get_account_info = AsyncMock()
        recovery.set_dependencies(okx_client=okx_client)
        
        success = await recovery.detect_and_recover(FailureType.NETWORK, {"detail": "test"})
        assert success is True
        assert recovery._state == RecoveryState.IDLE
        assert recovery._last_recovery_time is not None

    @pytest.mark.asyncio
    async def test_detect_and_recover_already_recovering(self):
        """检测与恢复（已在恢复中）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        recovery._state = RecoveryState.RECOVERING
        recovery._current_failure = FailureType.NETWORK
        
        success = await recovery.detect_and_recover(FailureType.API)
        assert success is False

    @pytest.mark.asyncio
    async def test_detect_and_recover_no_policy(self):
        """检测与恢复（无策略）"""
        config = {}
        alert_manager = Mock()
        alert_manager.send_system_alert = AsyncMock()
        recovery = AutoRecovery(config, alert_manager)
        recovery._policies.clear()
        
        success = await recovery.detect_and_recover(FailureType.NETWORK)
        assert success is False
        assert recovery._state == RecoveryState.IDLE


class TestAutoRecoveryActions:
    """AutoRecovery 动作测试"""

    @pytest.mark.asyncio
    async def test_action_retry_success(self):
        """重试动作（成功）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        okx_client = Mock()
        okx_client.get_account_info = Mock(return_value={})
        recovery.set_dependencies(okx_client=okx_client)
        
        success = await recovery._action_retry(FailureType.NETWORK, {})
        assert success is True

    @pytest.mark.asyncio
    async def test_action_retry_failure(self):
        """重试动作（失败）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        okx_client = Mock()
        okx_client.get_account_info = Mock(side_effect=Exception("API error"))
        recovery.set_dependencies(okx_client=okx_client)
        
        success = await recovery._action_retry(FailureType.NETWORK, {})
        assert success is False

    @pytest.mark.asyncio
    async def test_action_reconnect_success(self):
        """重连动作（成功）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        okx_client = Mock()
        okx_client.reconnect = Mock()
        recovery.set_dependencies(okx_client=okx_client)
        
        success = await recovery._action_reconnect(FailureType.NETWORK, {})
        assert success is True

    @pytest.mark.asyncio
    async def test_action_fallback_success(self):
        """降级动作（成功）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        redis_cache = Mock()
        redis_cache._redis_available = True
        recovery.set_dependencies(redis_cache=redis_cache)
        
        success = await recovery._action_fallback(FailureType.REDIS, {})
        assert success is True
        assert redis_cache._redis_available is False

    @pytest.mark.asyncio
    async def test_action_restart_service(self):
        """重启服务动作"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        success = await recovery._action_restart_service(FailureType.DATABASE, {})
        assert success is False


class TestAutoRecoveryHistory:
    """AutoRecovery 历史测试"""

    def test_get_recovery_history_empty(self):
        """获取恢复历史（空）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        history = recovery.get_recovery_history()
        assert history == []

    def test_get_recovery_history_with_data(self):
        """获取恢复历史（有数据）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        attempt1 = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 1)
        attempt1.complete(True)
        recovery._record_recovery(attempt1)
        
        attempt2 = RecoveryAttempt(FailureType.API, RecoveryAction.RECONNECT, 1)
        attempt2.complete(False, "Error")
        recovery._record_recovery(attempt2)
        
        history = recovery.get_recovery_history()
        assert len(history) == 2

    def test_get_recovery_history_by_type(self):
        """获取恢复历史（按类型）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        attempt1 = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 1)
        attempt1.complete(True)
        recovery._record_recovery(attempt1)
        
        attempt2 = RecoveryAttempt(FailureType.API, RecoveryAction.RECONNECT, 1)
        attempt2.complete(True)
        recovery._record_recovery(attempt2)
        
        history = recovery.get_recovery_history(FailureType.NETWORK)
        assert len(history) == 1
        assert history[0]["action"] == "retry"

    def test_get_recovery_stats(self):
        """获取恢复统计"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        attempt1 = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 1)
        attempt1.complete(True)
        recovery._record_recovery(attempt1)
        
        attempt2 = RecoveryAttempt(FailureType.NETWORK, RecoveryAction.RETRY, 2)
        attempt2.complete(False)
        recovery._record_recovery(attempt2)
        
        stats = recovery.get_recovery_stats()
        assert "network" in stats
        assert stats["network"]["total_attempts"] == 2
        assert stats["network"]["successful_attempts"] == 1
        assert stats["network"]["success_rate"] == 50.0

    def test_get_state(self):
        """获取状态"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        state = recovery.get_state()
        assert state["state"] == "idle"
        assert state["current_failure"] is None
        assert "policies" in state


class TestAutoRecoverySelfHealing:
    """AutoRecovery 自愈机制测试"""

    @pytest.mark.asyncio
    async def test_check_and_fix_position_consistency_no_deps(self):
        """检查仓位一致性（无依赖）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        result = await recovery.check_and_fix_position_consistency()
        assert result["checked"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_monitor_websocket_health_no_managers(self):
        """监控 WebSocket 健康（无管理器）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        result = await recovery.monitor_websocket_health()
        assert "error" in result

    @pytest.mark.asyncio
    async def test_monitor_websocket_health_healthy(self):
        """监控 WebSocket 健康（健康）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        ws_mgr = Mock()
        ws_mgr.is_connected = Mock(return_value=True)
        recovery.set_dependencies(websocket_managers=[ws_mgr])
        
        result = await recovery.monitor_websocket_health()
        assert result["ws_instances"] == 1
        assert result["healthy"] == 1
        assert result["reconnected"] == 0

    @pytest.mark.asyncio
    async def test_periodic_health_check(self):
        """周期性健康检查"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        result = await recovery.periodic_health_check()
        assert "timestamp" in result
        assert "overall_health" in result
        assert "checks" in result
        assert 0 <= result["overall_health"] <= 1.0


class TestAutoRecoveryPatterns:
    """AutoRecovery 故障模式测试"""

    def test_get_failure_patterns_empty(self):
        """获取故障模式（空）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        patterns = recovery.get_failure_patterns()
        assert patterns == {}

    def test_get_recovery_recommendations_empty(self):
        """获取恢复建议（空）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        recommendations = recovery.get_recovery_recommendations()
        assert len(recommendations) == 1
        assert "系统恢复状态良好" in recommendations[0]


class TestAutoRecoveryCircuitBreaker:
    """AutoRecovery 熔断器自愈测试"""

    @pytest.mark.asyncio
    async def test_apply_circuit_breaker_healing_no_cb(self):
        """应用熔断器自愈（无熔断器）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        result = await recovery.apply_circuit_breaker_healing("api")
        assert result["component"] == "api"
        assert result["level"] == 0

    @pytest.mark.asyncio
    async def test_apply_circuit_breaker_healing_closed(self):
        """应用熔断器自愈（关闭状态）"""
        config = {}
        alert_manager = Mock()
        recovery = AutoRecovery(config, alert_manager)
        
        cb = Mock()
        cb.get_state = Mock(return_value={"state": "closed"})
        recovery.set_dependencies(circuit_breaker=cb)
        
        result = await recovery.apply_circuit_breaker_healing("api")
        assert result["level"] == 1
        assert "circuit_closed_normal" in result["actions"]
