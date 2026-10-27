from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from risk.adaptive_controller import AdaptiveController
from risk.profit_optimizer import ProfitOptimizer
from strategies.scalping_strategy import ScalpingStrategy


def test_scalping_hot_update_skips_unchanged_parameter():
    strategy = ScalpingStrategy.__new__(ScalpingStrategy)
    strategy.config = {"strategies": {"scalping": {"min_signal_quality": 0.2}}}
    strategy._min_signal_quality = 0.2

    assert strategy.apply_param_update({"min_signal_quality": 0.2}) == []
    assert strategy._min_signal_quality == 0.2


def test_adaptive_signal_quality_is_applied_once_until_target_changes():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {"strategies": {"scalping": {"min_signal_quality": 0.35}}}
    controller._locked_params = {}
    controller._initial_signal_quality = {"scalping": 0.35}
    controller._signal_quality_floor = {"scalping": 0.15}
    instance = SimpleNamespace(_min_signal_quality=0.35)
    instance.apply_param_update = Mock(
        side_effect=lambda params: setattr(
            instance, "_min_signal_quality", params["min_signal_quality"]
        )
    )
    controller._strategy_optimizer = SimpleNamespace(
        _strategy_instances={"scalping": instance}
    )
    controller._get_enabled_strategy_names = lambda: ["scalping"]
    controller._signal_rejection_snapshot_provider = lambda: {
        "rejections": {
            "by_strategy_reason": {"scalping": {"signal_quality_low": 3}}
        }
    }

    controller._apply_engine_signal_relaxation(0.15)
    controller._apply_engine_signal_relaxation(0.15)

    assert controller.config["strategies"]["scalping"]["min_signal_quality"] == pytest.approx(0.2)
    instance.apply_param_update.assert_called_once()
    assert instance.apply_param_update.call_args.args[0]["min_signal_quality"] == pytest.approx(0.2)


def test_locked_signal_quality_is_not_changed_by_adaptation():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {"strategies": {"scalping": {"min_signal_quality": 0.35}}}
    controller._locked_params = {"scalping": {"min_signal_quality"}}
    controller._initial_signal_quality = {"scalping": 0.35}
    controller._signal_quality_floor = {"scalping": 0.15}
    controller._strategy_optimizer = None
    controller._get_enabled_strategy_names = lambda: ["scalping"]

    controller._apply_engine_signal_relaxation(0.15)

    assert controller.config["strategies"]["scalping"]["min_signal_quality"] == 0.35


def _signal_relaxation_controller(by_reason, current_quality=0.35):
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {"strategies": {"scalping": {"min_signal_quality": current_quality}}}
    controller._capital_utilization = {}
    controller._locked_params = {}
    controller._initial_signal_quality = {"scalping": 0.35}
    controller._signal_quality_floor = {"scalping": 0.15}
    controller._signal_relaxation_min_samples = 3
    controller._signal_rejection_snapshot_provider = lambda: {
        "rejections": {"by_strategy_reason": {"scalping": by_reason}}
    }
    instance = SimpleNamespace(_min_signal_quality=current_quality)
    instance.apply_param_update = Mock(
        side_effect=lambda params: setattr(
            instance, "_min_signal_quality", params["min_signal_quality"]
        )
    )
    controller._strategy_optimizer = SimpleNamespace(
        _strategy_instances={"scalping": instance}
    )
    controller._get_enabled_strategy_names = lambda: ["scalping"]
    return controller, instance


def test_cost_and_liquidity_rejections_restore_baseline_instead_of_relaxing():
    controller, instance = _signal_relaxation_controller(
        {
            "slippage_cost_reversal": 8,
            "order_book_liquidity_insufficient": 5,
            "signal_quality_low": 1,
        },
        current_quality=0.20,
    )

    controller._apply_engine_signal_relaxation(0.15)

    assert controller.config["strategies"]["scalping"]["min_signal_quality"] == 0.35
    assert instance._min_signal_quality == 0.35
    assert (
        controller._capital_utilization["signal_threshold_adaptation"]["scalping"]["reason"]
        == "non_relaxable_rejections_dominant"
    )


def test_quality_rejections_may_enable_bounded_relaxation():
    controller, instance = _signal_relaxation_controller(
        {"signal_quality_low": 8, "callback": 1}
    )

    controller._apply_engine_signal_relaxation(0.15)

    assert controller.config["strategies"]["scalping"]["min_signal_quality"] == pytest.approx(0.20)
    assert instance._min_signal_quality == pytest.approx(0.20)
    assert (
        controller._capital_utilization["signal_threshold_adaptation"]["scalping"]["reason"]
        == "quality_rejections_dominant"
    )


def test_insufficient_rejection_evidence_does_not_relax_signal_threshold():
    controller, instance = _signal_relaxation_controller(
        {"signal_quality_low": 1}, current_quality=0.20
    )

    controller._apply_engine_signal_relaxation(0.15)

    assert controller.config["strategies"]["scalping"]["min_signal_quality"] == 0.35
    assert instance._min_signal_quality == 0.35
    assert (
        controller._capital_utilization["signal_threshold_adaptation"]["scalping"]["reason"]
        == "signal_rejection_samples_insufficient"
    )


def test_strategy_scoped_rejections_only_relax_the_quality_bound_strategy():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {
        "strategies": {
            "scalping": {"min_signal_quality": 0.20},
            "trend": {"min_signal_quality": 0.35},
        }
    }
    controller._capital_utilization = {}
    controller._locked_params = {}
    controller._initial_signal_quality = {"scalping": 0.35, "trend": 0.35}
    controller._signal_quality_floor = {"scalping": 0.15, "trend": 0.30}
    controller._signal_relaxation_min_samples = 3
    controller._signal_rejection_snapshot_provider = lambda: {
        "rejections": {
            "by_strategy_reason": {
                "scalping": {"slippage_cost_reversal": 8},
                "trend": {"signal_quality_low": 8},
            }
        }
    }
    scalping = SimpleNamespace(_min_signal_quality=0.20)
    trend = SimpleNamespace(_min_signal_quality=0.35)
    scalping.apply_param_update = Mock(
        side_effect=lambda params: setattr(
            scalping, "_min_signal_quality", params["min_signal_quality"]
        )
    )
    trend.apply_param_update = Mock(
        side_effect=lambda params: setattr(
            trend, "_min_signal_quality", params["min_signal_quality"]
        )
    )
    controller._strategy_optimizer = SimpleNamespace(
        _strategy_instances={"scalping": scalping, "trend": trend}
    )
    controller._get_enabled_strategy_names = lambda: ["scalping", "trend"]

    controller._apply_engine_signal_relaxation(0.15)

    assert scalping._min_signal_quality == pytest.approx(0.35)
    assert trend._min_signal_quality == pytest.approx(0.30)
    assert controller._capital_utilization["signal_threshold_adaptation"]["scalping"][
        "reason"
    ] == "non_relaxable_rejections_dominant"
    assert controller._capital_utilization["signal_threshold_adaptation"]["trend"][
        "reason"
    ] == "quality_rejections_dominant"


def test_system_health_accepts_live_public_websocket_when_startup_rest_ticker_is_stale():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.sqlite_storage = SimpleNamespace(health_check=lambda: True)
    controller.okx_client = SimpleNamespace(
        get_ticker_async=AsyncMock(return_value=None),
        is_ws_public_connected=lambda: True,
    )
    controller.config = {"strategies": {"grid": {"enabled": True}}}
    controller._dynamic_allocations = {"grid": 1.0}
    controller._health_status = {"strategies": {}}
    controller._get_enabled_strategy_names = lambda: ["grid"]
    controller._alert = AsyncMock()

    asyncio.run(controller._check_system_health())

    assert controller._health_status["system"] == "healthy"
    controller._alert.assert_not_awaited()


def test_system_health_remains_degraded_without_rest_or_public_websocket():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.sqlite_storage = SimpleNamespace(health_check=lambda: True)
    controller.okx_client = SimpleNamespace(
        get_ticker_async=AsyncMock(return_value=None),
        is_ws_public_connected=lambda: False,
    )
    controller.config = {"strategies": {"grid": {"enabled": True}}}
    controller._dynamic_allocations = {"grid": 1.0}
    controller._health_status = {"strategies": {}}
    controller._get_enabled_strategy_names = lambda: ["grid"]
    controller._alert = AsyncMock()

    asyncio.run(controller._check_system_health())

    assert controller._health_status["system"] == "degraded"
    controller._alert.assert_awaited_once_with(
        "okx_api_down", "OKX API 无法访问", "critical"
    )


def test_allocation_shift_preserves_weights_when_no_auto_strategy_is_active():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {"risk_budget": {"reallocation": {"max_shift_ratio": 0.15}}}
    controller._dynamic_allocations = {
        "grid": 0.5,
        "trend": 0.3,
        "scalping": 0.2,
    }
    controller._allocation_history = []
    controller._is_strategy_enabled = lambda _: False

    controller._apply_allocation_shift({"grid": -0.15})

    assert controller._dynamic_allocations == {
        "grid": 0.5,
        "trend": 0.3,
        "scalping": 0.2,
    }
    assert controller._allocation_history == []


def test_dynamic_allocator_sync_preserves_weights_when_no_auto_strategy_is_active():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller._capital_utilization = {"total_equity": 100.0}
    controller._equity_monitor = None
    controller._dynamic_allocations = {
        "grid": 0.5,
        "trend": 0.3,
        "scalping": 0.2,
    }
    controller._base_allocations = dict(controller._dynamic_allocations)
    controller._is_strategy_enabled = lambda _: False
    controller._get_dynamic_allocator = Mock()

    asyncio.run(controller._sync_dynamic_allocator())

    assert controller._dynamic_allocations == {
        "grid": 0.5,
        "trend": 0.3,
        "scalping": 0.2,
    }
    controller._get_dynamic_allocator.assert_called_once()


def test_matching_equity_monitor_drawdown_overrides_stale_optimizer_peak():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller._equity_monitor = SimpleNamespace(
        get_equity_status=lambda: {
            "current_equity": 117.28,
            "max_drawdown_pct": 0.0,
        }
    )

    drawdown, source = controller._get_authoritative_drawdown(117.28, 0.252)

    assert drawdown == 0.0
    assert source == "equity_monitor"


def test_mismatched_equity_monitor_falls_back_to_optimizer_drawdown():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller._equity_monitor = SimpleNamespace(
        get_equity_status=lambda: {
            "current_equity": 90.0,
            "max_drawdown_pct": 0.0,
        }
    )

    drawdown, source = controller._get_authoritative_drawdown(117.28, 0.252)

    assert drawdown == pytest.approx(0.252)
    assert source == "profit_optimizer"


def test_profit_optimizer_reanchor_clears_only_stale_sizing_drawdown():
    optimizer = ProfitOptimizer({"trading": {"total_capital": 100.0}})
    optimizer._peak_equity = 150.0
    optimizer.update_equity(117.28)

    assert optimizer.get_current_drawdown() == pytest.approx(0.21813, rel=1e-4)
    assert optimizer.reanchor_equity_baseline(117.28) is True
    assert optimizer.get_current_drawdown() == 0.0
    assert optimizer.get_stats()["peak_equity"] == 117.28
