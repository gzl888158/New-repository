"""统一账本桥接单元测试：optimizer 调参收编进 AdaptiveTuningClosedLoop。"""
import asyncio

from analysis.strategy_optimizer import StrategyOptimizer
from risk.adaptive_controller import AdaptiveController


def _run(coro):
    return asyncio.run(coro)


def _make_optimizer(entry_value=0.5, controller=None):
    opt = object.__new__(StrategyOptimizer)
    opt.config = {
        "strategies": {"grid": {"min_signal_quality": entry_value}},
        "trading": {},
        "currencies": {},
    }
    opt._locked_params = {"grid": set()}
    opt._strategy_instances = {}
    opt._strategy_manager = None
    opt._mini_backtester = None
    opt._tuning_controller = controller
    return opt


def _make_controller():
    ac = object.__new__(AdaptiveController)
    ac.config = {"strategies": {"grid": {"min_signal_quality": 0.5}}}
    ac.sqlite_storage = None
    ac._tuning_ledger_path_cache = None
    return ac


def test_optimizer_change_registers_ledger_entry():
    """optimizer 参数变更登记到统一账本，source=optimizer。"""
    ac = _make_controller()
    opt = _make_optimizer(controller=ac)
    _run(opt._apply_strategy_changes("grid", {"min_signal_quality": 0.6}))
    assert len(ac._tuning_ledger) == 1
    entry = ac._tuning_ledger[-1]
    assert entry["source"] == "optimizer"
    assert entry["param"] == "min_signal_quality"
    assert entry["old"] == 0.5 and entry["new"] == 0.6
    assert entry["status"] == "observing"  # 进入统一观察窗（非审计型）
    assert opt.config["strategies"]["grid"]["min_signal_quality"] == 0.6


def test_cooldown_blocks_optimizer_changes():
    """控制器冷却期内：optimizer 调整被整体跳过，配置不变。"""
    from datetime import datetime, timedelta
    ac = _make_controller()
    ac._ensure_tuning_state()
    ac._tuning_cooldown["grid"] = datetime.now() + timedelta(hours=6)
    opt = _make_optimizer(controller=ac)
    _run(opt._apply_strategy_changes("grid", {"min_signal_quality": 0.6}))
    assert opt.config["strategies"]["grid"]["min_signal_quality"] == 0.5
    assert ac._tuning_ledger == []


def test_observing_experiment_blocks_optimizer():
    """已有观察中实验（其他来源）→ optimizer 不重复调整同一策略。"""
    ac = _make_controller()
    ac._record_tuning(
        "grid", "stop_loss_pct", 0.02, 0.018,
        {"win_rate": 0.5, "total_trades": 10}, "low_profit_factor",
    )
    opt = _make_optimizer(controller=ac)
    _run(opt._apply_strategy_changes("grid", {"min_signal_quality": 0.6}))
    assert opt.config["strategies"]["grid"]["min_signal_quality"] == 0.5
    assert len(ac._tuning_ledger) == 1  # 未新增


def test_param_frozen_after_repeated_rollbacks():
    """同一参数回滚 2 次后冻结，optimizer 不再触碰；其他参数不受影响。"""
    ac = _make_controller()
    for _ in range(2):
        ac._record_tuning(
            "grid", "stop_loss_pct", 0.02, 0.018,
            {"win_rate": 0.5, "total_trades": 10}, "low_profit_factor",
        )
        ac._tuning_ledger[-1]["status"] = "rolled_back"
    # 结束观察窗口，避免被 cooldown 拦截干扰断言
    opt = _make_optimizer(controller=ac)
    opt.config["strategies"]["grid"]["stop_loss_pct"] = 0.02
    _run(opt._apply_strategy_changes(
        "grid", {"stop_loss_pct": 0.015, "min_signal_quality": 0.6}
    ))
    cfg = opt.config["strategies"]["grid"]
    assert cfg["stop_loss_pct"] == 0.02  # 冻结：未被修改
    assert cfg["min_signal_quality"] == 0.6  # 其他参数正常生效


def test_audit_entries_do_not_freeze():
    """execution_quality 审计型条目不参与冻结计数。"""
    ac = _make_controller()
    for _ in range(3):
        ac.record_execution_quality_tuning(
            "grid", "entry_post_only", True, False,
            {"samples": 25}, "execution_quality:post_only_reject",
        )
    opt = _make_optimizer(controller=ac)
    assert opt._ledger_param_frozen("grid", "entry_post_only") is False


def test_no_controller_passthrough():
    """未注入控制器（独立使用）时行为与旧版一致：直接生效、无登记。"""
    opt = _make_optimizer(controller=None)
    _run(opt._apply_strategy_changes("grid", {"min_signal_quality": 0.6}))
    assert opt.config["strategies"]["grid"]["min_signal_quality"] == 0.6


def test_locked_param_still_respected():
    """locked_params 原语义不变：锁定参数即使通过账本门禁也不改。"""
    ac = _make_controller()
    opt = _make_optimizer(controller=ac)
    opt._locked_params = {"grid": {"min_signal_quality"}}
    _run(opt._apply_strategy_changes("grid", {"min_signal_quality": 0.6}))
    assert opt.config["strategies"]["grid"]["min_signal_quality"] == 0.5
    assert ac._tuning_ledger == []
