"""Agent 体系深化完善 —— 统一协议、健康聚合、共享记忆加固、状态迁移。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.agent_learning_memory import AgentLearningMemory
from core.agent_protocol import (
    AgentProtocol,
    LifecycleAgentProtocol,
    collect_agent_health,
)
from core.intelligent_agent import IntelligentTradingAgent
from core.top_level_agi import TopLevelAGICoordinator
from analysis.intelligent_analysis_agent import IntelligentAnalysisAgent
from decision.rl_agent import TradingRLAgent
from risk.allocation_agent import AllocationAgent


# ═══════════════════════════════════════════════════════════════
# AgentProtocol 一致性
# ═══════════════════════════════════════════════════════════════

def _build_all_agents(tmp_path):
    return {
        "intelligent_agent": IntelligentTradingAgent({"data_dir": str(tmp_path)}),
        "allocation_agent": AllocationAgent(
            config={}, trade_journal=Mock(), profit_optimizer=Mock(), account_manager=Mock()
        ),
        "rl_agent": TradingRLAgent({
            "rl_agent": {
                "name": "protocol_test",
                "enabled": True,
                "persist_dir": str(tmp_path),
            }
        }),
        "analysis_agent": IntelligentAnalysisAgent(config={}),
        "top_level_agi": TopLevelAGICoordinator(
            learning_memory=AgentLearningMemory(), config={"cooldown_seconds": 0.0}
        ),
    }


def test_all_agents_conform_to_protocol(tmp_path):
    for name, agent in _build_all_agents(tmp_path).items():
        assert isinstance(agent, AgentProtocol), f"{name} must satisfy AgentProtocol"


def test_get_agent_status_has_required_fields(tmp_path):
    for name, agent in _build_all_agents(tmp_path).items():
        status = agent.get_agent_status()
        assert status["agent_name"], f"{name} status missing agent_name"
        assert isinstance(status["healthy"], bool), f"{name} healthy must be bool"
        assert status["timestamp"], f"{name} status missing timestamp"
        # is_healthy() 必须与 status['healthy'] 语义一致（返回布尔）
        assert isinstance(agent.is_healthy(), bool)


def test_lifecycle_agent_satisfies_lifecycle_protocol(tmp_path):
    agents = _build_all_agents(tmp_path)
    # AllocationAgent 拥有 async start/stop 后台生命周期
    assert isinstance(agents["allocation_agent"], LifecycleAgentProtocol)
    # 仅有可观测接口、无后台生命周期的 Agent 满足基础协议但不满足生命周期协议
    assert isinstance(agents["intelligent_agent"], AgentProtocol)
    assert not isinstance(agents["intelligent_agent"], LifecycleAgentProtocol)


# ═══════════════════════════════════════════════════════════════
# collect_agent_health 聚合
# ═══════════════════════════════════════════════════════════════

def test_collect_agent_health_mixed_interfaces():
    class GoodAgent:
        def get_agent_status(self):
            return {"agent_name": "good", "healthy": True, "timestamp": "t"}

        def is_healthy(self):
            return True

    class BadAgent:
        def get_agent_status(self):
            raise RuntimeError("boom")

    class NoInterface:
        pass

    class LegacyHealth:
        def get_health_status(self):
            return {"is_healthy": False, "detail": "degraded"}

    report = collect_agent_health({
        "good": GoodAgent(),
        "bad": BadAgent(),
        "none": NoInterface(),
        "legacy": LegacyHealth(),
    })

    assert report["total"] == 4
    assert report["healthy"] == 1
    assert report["unhealthy"] == 3
    assert report["agents"]["good"]["healthy"] is True
    assert report["agents"]["bad"]["healthy"] is False
    assert "boom" in report["agents"]["bad"]["error"]
    assert report["agents"]["none"]["error"] == "no status interface"
    # legacy 通过 get_health_status 回退链，is_healthy=False 映射为 unhealthy
    assert report["agents"]["legacy"]["healthy"] is False


def test_collect_agent_health_empty():
    report = collect_agent_health({})
    assert report["total"] == 0
    assert report["healthy"] == 0
    assert report["unhealthy"] == 0
    assert report["agents"] == {}


# ═══════════════════════════════════════════════════════════════
# AgentLearningMemory 加固
# ═══════════════════════════════════════════════════════════════

def test_memory_records_schema_version():
    memory = AgentLearningMemory()
    memory.record("intelligent_agent", "signal_decision", context={"symbol": "BTC-USDT-SWAP"})
    entry = memory.recall({"symbol": "btc-usdt-swap"})[0]
    assert entry["schema_version"] == AgentLearningMemory.SCHEMA_VERSION
    assert memory.get_summary()["schema_version"] == AgentLearningMemory.SCHEMA_VERSION


def test_memory_regime_normalization_full_map():
    memory = AgentLearningMemory()
    for raw, normalized in AgentLearningMemory._REGIME_NORMALIZATION.items():
        clean = memory._clean_context({"regime": raw})
        assert clean["regime"] == normalized, f"{raw} should map to {normalized}"


def test_memory_regime_unknown_passthrough():
    memory = AgentLearningMemory()
    clean = memory._clean_context({"regime": "some_future_regime"})
    assert clean["regime"] == "some_future_regime"


def test_memory_extra_context_keys_extend_whitelist():
    base = AgentLearningMemory()
    assert base._clean_context({"custom_field": "x"}) == {}

    extended = AgentLearningMemory(extra_context_keys={"custom_field": None})
    clean = extended._clean_context({"custom_field": "X", "symbol": "ETH-USDT-SWAP"})
    assert clean["custom_field"] == "x"  # 归一化为小写
    assert clean["symbol"] == "eth-usdt-swap"


def test_memory_drops_non_whitelisted_keys():
    memory = AgentLearningMemory()
    clean = memory._clean_context({
        "symbol": "BTC-USDT-SWAP",
        "raw_signal": "secret payload",
        "internal_state": {"a": 1},
    })
    assert clean == {"symbol": "btc-usdt-swap"}


def test_memory_summary_reports_context_key_count():
    memory = AgentLearningMemory(extra_context_keys={"extra": None})
    summary = memory.get_summary()
    assert summary["context_keys_count"] == len(AgentLearningMemory._DEFAULT_CONTEXT_KEYS) + 1


# ═══════════════════════════════════════════════════════════════
# 状态 schema 迁移
# ═══════════════════════════════════════════════════════════════

def test_migrate_state_v0_adds_all_defaults(tmp_path):
    agent = IntelligentTradingAgent({"data_dir": str(tmp_path)})
    migrated = agent._migrate_state({"blacklist": {"BTC-USDT-SWAP": {}}}, 0)

    assert migrated["version"] == agent.STATE_VERSION
    # v0 -> v1 键
    assert migrated["strategy_pause"] == {}
    assert migrated["learned_params"] == {}
    assert migrated["learning_epoch"] == 0
    assert migrated["high_risk_hours"] == []
    assert migrated["medium_risk_hours"] == []
    # v1 -> v2 键
    assert migrated["whitelist"] == {}
    assert migrated["strategy_exit"] == {}
    assert migrated["strategy_recovery_count"] == {}
    assert migrated["reinstate_grace_until"] == {}
    # 已有数据保留
    assert migrated["blacklist"] == {"BTC-USDT-SWAP": {}}


def test_migrate_state_v1_only_adds_v2_keys(tmp_path):
    agent = IntelligentTradingAgent({"data_dir": str(tmp_path)})
    v1_state = {
        "version": 1,
        "blacklist": {},
        "strategy_pause": {"trend": {}},
        "learned_params": {"k": 1},
        "learning_epoch": 3,
        "high_risk_hours": [1],
        "medium_risk_hours": [2],
    }
    migrated = agent._migrate_state(v1_state, 1)

    assert migrated["version"] == agent.STATE_VERSION
    # v1 已有键不被覆盖
    assert migrated["strategy_pause"] == {"trend": {}}
    assert migrated["learned_params"] == {"k": 1}
    assert migrated["learning_epoch"] == 3
    # v2 新键补齐
    assert migrated["whitelist"] == {}
    assert migrated["strategy_exit"] == {}


def test_migrate_state_v2_is_noop(tmp_path):
    agent = IntelligentTradingAgent({"data_dir": str(tmp_path)})
    v2_state = {"version": 2, "whitelist": {"ETH": {}}, "strategy_exit": {}}
    migrated = agent._migrate_state(v2_state, 2)
    assert migrated["version"] == 2
    assert migrated["whitelist"] == {"ETH": {}}


def test_migrate_state_handles_non_dict(tmp_path):
    agent = IntelligentTradingAgent({"data_dir": str(tmp_path)})
    assert agent._migrate_state(None, 0) == {}
    assert agent._migrate_state("corrupt", 0) == {}


def test_migrate_state_invalid_version_defaults_to_zero(tmp_path):
    agent = IntelligentTradingAgent({"data_dir": str(tmp_path)})
    migrated = agent._migrate_state({"foo": "bar"}, "not-an-int")
    assert migrated["version"] == agent.STATE_VERSION
    assert migrated["whitelist"] == {}
    assert migrated["foo"] == "bar"
