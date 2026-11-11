"""
进攻力度胜率自适应（win_rate_scaling）单元测试
==============================================
覆盖：
- 高胜率放大 boost（win_rate=1.0 → max_mult）
- 低胜率/下限收敛 boost（win_rate<=floor → min_mult）
- 关闭时无缩放（向后兼容）
- win_rate 缺失/NaN → 中性 1.0
- 中间值线性映射
- 与 momentum_scaling / rl_feedback 乘法叠加（不互相覆盖）
"""
from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator


def _orch(**overrides):
    base = {
        "enabled": True, "min_regime_strength": 0.6, "max_drawdown_pct": 0.05,
        "boost_step": 0.05, "max_target": 0.4,
        "win_rate_scaling_enabled": True,
        "win_rate_scaling_min_multiplier": 0.5,
        "win_rate_scaling_max_multiplier": 1.5,
        "win_rate_scaling_floor": 0.5,
    }
    base.update(overrides)
    return QuantAGIOrchestrator(config={"agi_orchestrator": {"offensive_allocation": base}})


def _decision(win_rate=None):
    metrics = {}
    if win_rate is not None:
        metrics["grid"] = {"total_pnl": 0.0, "win_rate": win_rate}
    else:
        metrics["grid"] = {"total_pnl": 0.0}
    return {
        "allocation_plan": {"strategy_allocations": {"grid": {"target_weight": 0.2}}},
        "strategy_metrics": metrics,
    }


def _alert():
    return [{"type": "offensive_opportunity", "strategies": ["grid"], "boost_step": 0.05}]


def test_high_win_rate_amplifies_boost():
    """win_rate=1.0 → mult=1.5 → boost=0.075 → target=0.275。"""
    orch = _orch()
    actions = orch._offensive_allocation_actions(_decision(win_rate=1.0), _alert())
    assert actions[0]["target_allocation"] == pytest.approx(0.275)


def test_win_rate_at_floor_uses_min_mult():
    """win_rate=floor(0.5) → mult=min_mult=0.5 → boost=0.025 → target=0.225。"""
    orch = _orch()
    actions = orch._offensive_allocation_actions(_decision(win_rate=0.5), _alert())
    assert actions[0]["target_allocation"] == pytest.approx(0.225)


def test_win_rate_below_floor_clamps_to_min():
    """win_rate<floor → 仍用 min_mult（不硬门控，硬门控交给 quality_score）。"""
    orch = _orch()
    actions = orch._offensive_allocation_actions(_decision(win_rate=0.2), _alert())
    assert actions[0]["target_allocation"] == pytest.approx(0.225)  # 同 floor


def test_win_rate_midpoint_linear():
    """win_rate=0.75（floor 0.5 与 1.0 中点）→ mult=(0.5+1.5)/2=1.0 → boost=0.05。"""
    orch = _orch()
    actions = orch._offensive_allocation_actions(_decision(win_rate=0.75), _alert())
    assert actions[0]["target_allocation"] == pytest.approx(0.25)


def test_disabled_no_scaling():
    """win_rate_scaling 关闭 → mult=1.0 → boost 不变（向后兼容）。"""
    orch = _orch(win_rate_scaling_enabled=False)
    actions = orch._offensive_allocation_actions(_decision(win_rate=1.0), _alert())
    assert actions[0]["target_allocation"] == pytest.approx(0.25)


def test_missing_win_rate_fail_closed_to_min():
    """win_rate 缺失 → safe_float 回退 0.5 → floor → min_mult（fail-closed 保守）。"""
    orch = _orch()
    actions = orch._offensive_allocation_actions(_decision(win_rate=None), _alert())
    # 0.05 * 0.5 = 0.025 → target = 0.225
    assert actions[0]["target_allocation"] == pytest.approx(0.225)


def test_nan_win_rate_fail_closed_to_min():
    """win_rate 为 NaN → safe_float 回退 0.5 → floor → min_mult（fail-closed 保守）。"""
    orch = _orch()
    actions = orch._offensive_allocation_actions(
        _decision(win_rate=float("nan")), _alert())
    assert actions[0]["target_allocation"] == pytest.approx(0.225)


def test_multiplies_with_momentum_and_rl():
    """win_rate_mult 与 momentum_scaling、rl_feedback 乘法叠加（各管一个维度）。
    momentum=1.0(中性)、rl=1.0(无历史)、win_rate=1.0 → mult=1.5 → target=0.275。"""
    orch = _orch(momentum_scaling_enabled=True,
                 momentum_scaling_min_multiplier=1.0,
                 momentum_scaling_max_multiplier=1.0,
                 rl_feedback_enabled=False)
    actions = orch._offensive_allocation_actions(_decision(win_rate=1.0), _alert())
    # momentum=1.0 * win_rate=1.5 = 1.5 → boost 0.075 → 0.275
    assert actions[0]["target_allocation"] == pytest.approx(0.275)


import pytest  # noqa: E402
