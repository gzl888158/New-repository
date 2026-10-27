"""Phase 1-④：4 个已废弃 decision 模块的 API 暴露已移除，dashboard 路由返回 410 Gone。"""
import pytest
from flask import Flask


@pytest.fixture
def app():
    from dashboard.coordinator_routes import register_routes as reg_coordinator
    from dashboard.decision_routes import register_routes as reg_decision
    from dashboard.rl_routes import register_routes as reg_rl
    from dashboard.rule_engine_routes import register_routes as reg_rule

    application = Flask(__name__)
    for register in (reg_coordinator, reg_decision, reg_rl, reg_rule):
        register(application)
    application.config["TESTING"] = True
    return application


@pytest.mark.parametrize("path", [
    "/api/coordinator/status",
    "/api/coordinator/queue",
    "/api/rl/status",
    "/api/rule_engine/stats",
    "/api/decision/audit",
    "/api/decision/stats",
    "/api/decision/threshold",
    "/api/decision/meta",
])
def test_deprecated_endpoints_return_410(app, path):
    resp = app.test_client().get(path)
    assert resp.status_code == 410
    payload = resp.get_json()
    assert payload["gone"] is True
    assert "deprecated" in payload["error"]


def test_decision_record_endpoints_still_registered(app):
    """/api/decisions 系列是真实查库接口，不随废弃引擎一起下线。"""
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/api/decisions" in rules
    assert "/api/decisions/metrics" in rules


def test_deprecated_modules_not_exported():
    import decision

    for name in ("DecisionCoordinator", "RuleBasedEngine",
                 "IntelligentDecisionEngine", "get_intelligent_decision_engine",
                 "reset_intelligent_decision_engine",
                 "TradingRLAgent", "get_rl_agent"):
        assert name not in decision.__all__
        assert not hasattr(decision, name)

    # 非废弃组件仍可用
    assert "MLDecisionEngine" in decision.__all__
    assert "EnsembleDecisionMaker" in decision.__all__


def test_deprecated_modules_still_importable_by_submodule():
    """子模块本身保留（诊断用途），只是不再经 decision/__init__.py 暴露。"""
    from decision.decision_coordinator import DecisionCoordinator
    from decision.intelligent_decision_engine import IntelligentDecisionEngine
    from decision.rl_agent import TradingRLAgent
    from decision.rule_based_engine import RuleBasedEngine

    assert all(cls is not None for cls in
               (DecisionCoordinator, IntelligentDecisionEngine, TradingRLAgent, RuleBasedEngine))
