from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from risk.allocation_agent import AllocationAgent


def _agent(method="dynamic", rebalance_enabled=False):
    return AllocationAgent(
        config={"allocation_agent": {
            "method": method,
            "rebalance_enabled": rebalance_enabled,
        }},
        trade_journal=Mock(),
        profit_optimizer=Mock(),
        account_manager=Mock(),
    )


@pytest.mark.parametrize("legacy_flag", [False, True])
@pytest.mark.asyncio
async def test_rebalance_loop_is_disabled(legacy_flag):
    agent = _agent(rebalance_enabled=legacy_flag)
    await agent.start()

    try:
        assert agent._rebalance_enabled is False
        assert len(agent._tasks) == 1  # performance observation only
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_rebalance_is_noop_in_observer_mode():
    agent = _agent()
    agent._strategy_weights = {"grid": 0.7, "trend": 0.3}
    before = dict(agent._strategy_weights)

    await agent._rebalance()

    assert agent._strategy_weights == before


@pytest.mark.asyncio
async def test_apply_allocation_changes_is_noop_in_observer_mode():
    agent = _agent()
    agent._strategy_weights = {"grid": 0.7, "trend": 0.3}

    changes = await agent._apply_allocation_changes({"grid": 0.2, "trend": 0.8})

    assert changes == {}
    assert agent._strategy_weights == {"grid": 0.7, "trend": 0.3}


@pytest.mark.asyncio
async def test_manual_rebalance_is_noop_in_observer_mode():
    agent = _agent()
    agent._strategy_weights = {"grid": 0.7, "trend": 0.3}
    before = dict(agent._strategy_weights)

    await agent.manual_rebalance()

    assert agent._strategy_weights == before


def test_get_current_allocation_uses_live_weights():
    agent = _agent()
    agent._strategy_weights = {"grid": 0.9, "trend": 0.1}
    live_ac = Mock()
    live_ac.get_allocations.return_value = {"grid": 0.3, "trend": 0.7}
    agent.set_adaptive_controller(live_ac)

    alloc = agent.get_current_allocation()

    assert alloc == {"grid": 0.3, "trend": 0.7}


def test_get_optimized_weights_fail_closed_without_optimizer():
    agent = _agent()
    assert agent.get_optimized_weights() == {}


def test_get_optimized_weights_returns_normalized():
    agent = _agent()
    agent.set_portfolio_optimizer(SimpleNamespace(
        optimize=lambda: SimpleNamespace(optimal_weights={"grid": 0.3, "trend": 0.7})
    ))
    weights = agent.get_optimized_weights()
    assert weights["grid"] == pytest.approx(0.3)
    assert weights["trend"] == pytest.approx(0.7)


def test_get_strategy_metrics_total_capital_from_account_manager():
    agent = _agent()
    agent.account_manager.get_total_equity.return_value = 10000.0
    agent.trade_journal.get_trades_by_strategy.return_value = []

    metrics = agent._get_strategy_metrics("grid")

    assert metrics["trade_count"] == 0
    assert metrics["win_rate"] == 0.5


def test_get_allocation_report_structure():
    agent = _agent()
    agent.trade_journal.get_trades_by_strategy.return_value = []
    report = agent.get_allocation_report()

    assert "current_weights" in report
    assert "strategy_metrics" in report
    assert "allocation_method" in report
