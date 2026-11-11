"""自适应调参闭环：结果归因、自动回滚、观察窗与冷却期行为测试。"""
import asyncio
from datetime import datetime, timedelta

from risk.adaptive_controller import AdaptiveController


def _controller():
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {
        "strategies": {"grid": {"min_signal_quality": 0.45}}
    }
    controller._locked_params = {"grid": {"stop_loss_pct"}}
    controller._initial_signal_quality = {"grid": 0.45}
    controller._tuning_ledger = []
    controller._tuning_cooldown = {}
    controller._tuning_ledger_path_cache = None
    return controller


def _record(controller, old, new, baseline_win_rate, hours_ago=3.0, min_trades=8):
    controller._tuning_ledger.append(
        {
            "ts": (datetime.now() - timedelta(hours=hours_ago)).isoformat(),
            "strategy": "grid",
            "param": "min_signal_quality",
            "old": old,
            "new": new,
            "reason": "low_win_rate",
            "baseline_win_rate": baseline_win_rate,
            "baseline_trades": 20,
            "status": "observing",
            "min_trades": min_trades,
            "max_hours": 6.0,
            "cooldown_hours": 6.0,
        }
    )


def test_worsened_experiment_rolls_back_and_enters_cooldown():
    controller = _controller()
    controller.config["strategies"]["grid"]["min_signal_quality"] = 0.50
    _record(controller, old=0.45, new=0.50, baseline_win_rate=0.50)
    controller._count_trades_since = lambda strategy, since: 10

    controller._evaluate_pending_tunings({"grid": {"win_rate": 0.30}})

    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.45
    assert controller._tuning_ledger[0]["status"] == "rolled_back"
    assert "grid" in controller._tuning_cooldown
    assert controller._tuning_cooldown["grid"] > datetime.now()


def test_improved_experiment_is_confirmed_and_kept():
    controller = _controller()
    controller.config["strategies"]["grid"]["min_signal_quality"] = 0.50
    _record(controller, old=0.45, new=0.50, baseline_win_rate=0.45)
    controller._count_trades_since = lambda strategy, since: 10

    controller._evaluate_pending_tunings({"grid": {"win_rate": 0.60}})

    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.50
    assert controller._tuning_ledger[0]["status"] == "confirmed"
    assert "grid" not in controller._tuning_cooldown


def test_insufficient_samples_keep_experiment_observing():
    controller = _controller()
    _record(controller, old=0.45, new=0.50, baseline_win_rate=0.50, hours_ago=1.0)
    controller._count_trades_since = lambda strategy, since: 2

    controller._evaluate_pending_tunings({"grid": {"win_rate": 0.20}})

    assert controller._tuning_ledger[0]["status"] == "observing"
    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.45


def _relaxation_controller():
    controller = _controller()
    controller._strategy_optimizer = None
    controller._signal_quality_floor = {"grid": 0.10}
    controller._capital_utilization = {}
    controller._analyze_strategy_performance = lambda days: {
        "grid": {"win_rate": 0.60, "total_trades": 20}
    }
    return controller


def test_signal_relaxation_records_experiment_in_unified_ledger():
    controller = _relaxation_controller()

    changed = controller._apply_adaptive_signal_quality(
        "grid", 0.40, "idle_cash_severity"
    )

    assert changed is True
    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.40
    assert len(controller._tuning_ledger) == 1
    entry = controller._tuning_ledger[0]
    assert entry["source"] == "signal_relaxation"
    assert entry["status"] == "observing"
    assert entry["old"] == 0.45
    assert entry["new"] == 0.40


def test_signal_relaxation_blocked_while_experiment_pending():
    controller = _relaxation_controller()
    _record(controller, old=0.45, new=0.50, baseline_win_rate=0.50, hours_ago=0.5)

    changed = controller._apply_adaptive_signal_quality(
        "grid", 0.30, "capital_utilization_engine"
    )

    assert changed is False
    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.45
    assert len(controller._tuning_ledger) == 1


def test_restoring_threshold_closes_relaxation_experiment():
    controller = _relaxation_controller()
    controller.config["strategies"]["grid"]["min_signal_quality"] = 0.40
    controller._record_tuning(
        "grid", "min_signal_quality", 0.45, 0.40,
        {"win_rate": 0.60, "total_trades": 20}, "signal_relaxation:idle_cash_severity",
    )

    changed = controller._apply_adaptive_signal_quality(
        "grid", 0.45, "restore_initial_threshold"
    )

    assert changed is True
    assert controller._tuning_ledger[0]["status"] == "closed_restored"


def test_pending_experiment_blocks_new_adjustment_while_cooldown_skips_strategy():
    controller = _controller()
    controller._capital_utilization = {"utilization_rate": 1.0, "total_equity": 100.0}
    controller._min_utilization = 0.1
    controller._dynamic_allocations = {"grid": 1.0}
    controller._factor_log = []
    controller.profit_optimizer = None
    controller._sync_trade_history_to_optimizer = lambda: None
    controller._analyze_strategy_performance = lambda days: {
        "grid": {"total_trades": 20, "win_rate": 0.30, "profit_factor": 0.5, "total_pnl": 1.0}
    }
    _record(controller, old=0.45, new=0.50, baseline_win_rate=0.50, hours_ago=0.5)

    asyncio.run(controller._auto_tune_parameters())

    # 存在未结算实验时不得再叠加新实验
    assert len(controller._tuning_ledger) == 1
    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.45

    # 冷却期内同样跳过
    controller._tuning_ledger = []
    controller._tuning_cooldown["grid"] = datetime.now() + timedelta(hours=2)
    asyncio.run(controller._auto_tune_parameters())
    assert controller.config["strategies"]["grid"]["min_signal_quality"] == 0.45
