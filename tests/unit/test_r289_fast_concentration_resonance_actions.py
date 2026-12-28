"""r289 (P0-5): fast 周期 high_concentration / portfolio_risk_resonance 也生成降最高权重动作。"""
import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


def _orch(tmp_path):
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {
        "state_path": str(tmp_path / "state.json"),
        "timescale": {"enabled": True, "slow_cycle_interval": 10},
        "diversification": {"enabled": True, "reduce_target": 0.2},
        "portfolio_risk_resonance_guard": {
            "enabled": True, "resonance_threshold": 2, "reduce_target": 0.1,
        },
        "strategy_fee_ratio_guard": {"enabled": True, "reduce_target": 0.1},
        "action_reconciliation": {"enabled": True},
    }})
    orch._cycle_count = 1  # 非慢周期
    orch._deployable_strategy_names_provider = lambda: ["grid", "ema_trend"]
    return orch


def _decision(grid_w=0.223684, ema_w=0.776316):
    return {"allocation_plan": {"strategy_allocations": {
        "grid": {"target_weight": grid_w},
        "ema_trend": {"target_weight": ema_w},
    }}}


def _realloc(actions):
    return [a for a in actions if a.get("type") == "reallocate"]


def test_fast_cycle_high_concentration_reduces_top_weight(tmp_path):
    orch = _orch(tmp_path)
    alerts = [{"type": "high_concentration", "level": "warning",
               "message": "资金集中度过高 65%（HHI > 60%），单一策略风险敞口过大"}]
    actions = orch._act(_decision(), alerts)
    assert orch._last_timescale == "fast"
    realloc = _realloc(actions)
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "ema_trend"
    assert realloc[0]["action"] == "decrease"
    assert realloc[0]["target_allocation"] == pytest.approx(0.2)
    assert "diversification" in realloc[0]["reason"]


def test_fast_cycle_portfolio_resonance_critical_reduces_top_weight(tmp_path):
    orch = _orch(tmp_path)
    alerts = [{"type": "portfolio_risk_resonance", "level": "critical",
               "dimensions": ["profit_concentration", "weight_concentration"],
               "message": "组合级风险多维度共振（2 维）"}]
    actions = orch._act(_decision(), alerts)
    assert orch._last_timescale == "fast"
    realloc = _realloc(actions)
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "ema_trend"
    assert realloc[0]["action"] == "decrease"
    assert realloc[0]["target_allocation"] == pytest.approx(0.1)
    assert "portfolio_resonance" in realloc[0]["reason"]


def test_fast_cycle_live_7507_fee_and_resonance_keep_ema_decrease(tmp_path):
    """复现实盘 cycle 7507：fast 周期仅 grid fee decrease，ema 高权重无动作；
    r289 后应生成 ema decrease，且 r287 仲裁丢弃 grid fee decrease 而非 ema 共振减仓。"""
    orch = _orch(tmp_path)
    alerts = [
        {"type": "high_strategy_fee", "level": "warning", "strategy": "grid",
         "message": "策略 grid 手续费侵蚀过高（44% ≥ 30%）"},
        {"type": "high_concentration", "level": "warning",
         "message": "资金集中度过高 65%"},
        {"type": "portfolio_risk_resonance", "level": "critical",
         "dimensions": ["profit_concentration", "weight_concentration"],
         "message": "组合级风险多维度共振（2 维）"},
    ]
    actions = orch._act(_decision(), alerts)
    realloc = _realloc(actions)
    assert len(realloc) == 1
    assert realloc[0]["strategy"] == "ema_trend"
    assert realloc[0]["action"] == "decrease"
    assert realloc[0]["target_allocation"] == pytest.approx(0.1)
    assert realloc[0]["target_allocation"] <= 0.776316
    dropped = orch._last_reconciliation["dropped"]
    assert any(d.get("strategy") == "grid"
               and d.get("dropped_reason") == "renormalization_priority_exempted"
               for d in dropped)
    assert not any(a.get("action") == "decrease"
                   and a.get("target_allocation", 0) > _decision()["allocation_plan"][
                       "strategy_allocations"][a["strategy"]]["target_weight"] + 1e-6
                   for a in realloc)
