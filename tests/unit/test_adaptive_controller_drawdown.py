from datetime import datetime, timedelta

import pytest

from risk.adaptive_controller import AdaptiveController


class _TradeStorage:
    def __init__(self, trades):
        self.trades = trades

    def get_trade_records(self, strategy_name, limit):
        assert strategy_name == "grid"
        assert limit == 200
        return self.trades


def test_recent_drawdown_is_normalized_by_allocated_strategy_capital():
    now = datetime.now()
    trades = [
        {"status": "closed", "close_time": now - timedelta(hours=4), "pnl": 0.0},
        {"status": "closed", "close_time": now - timedelta(hours=3), "pnl": -0.39118},
        {"status": "closed", "close_time": now - timedelta(hours=2), "pnl": 0.1176},
        {"status": "closed", "close_time": now - timedelta(hours=1), "pnl": 0.0},
        {"status": "closed", "close_time": now, "pnl": -0.19077},
    ]
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {}
    controller._capital_utilization = {"total_equity": 149.91}
    controller._dynamic_allocations = {"grid": 0.15}
    controller._base_allocations = {"grid": 0.15}
    controller._get_enabled_strategy_names = lambda: ["grid"]
    controller.sqlite_storage = _TradeStorage(trades)

    result = controller._analyze_strategy_performance(days=3)["grid"]

    allocated_capital = 149.91 * 0.15
    expected_drawdown = 0.46435 / allocated_capital
    assert result["max_drawdown"] == pytest.approx(expected_drawdown)
    assert result["max_drawdown"] < 0.15


def test_strategy_manager_prunes_non_strategy_allocation_entries():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller._base_allocations = {
        "grid": 0.6,
        "trend": 0.4,
        "funding_rate_enhancer": 0.2,
        "volatility_breakout_filter": 0.2,
    }
    controller._dynamic_allocations = dict(controller._base_allocations)

    class StrategyManager:
        def get_all_descriptors(self):
            return {"grid": object(), "trend": object()}

        def get_enabled_strategy_names(self):
            return ["grid", "trend"]

    controller.set_strategy_manager(StrategyManager())

    assert controller._base_allocations == {"grid": 0.6, "trend": 0.4}
    assert controller._dynamic_allocations == {"grid": 0.6, "trend": 0.4}
