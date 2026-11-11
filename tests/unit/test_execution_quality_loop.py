"""执行质量反馈闭环单元测试：拒单率/成交率 → entry_post_only 自动切换与账本登记。"""
from datetime import datetime, timedelta

from execution.order_executor import OrderExecutor
from risk.adaptive_controller import AdaptiveController


class _FakeController:
    def __init__(self):
        self.calls = []

    def record_execution_quality_tuning(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def _make_executor(entry_post_only=True, controller=None):
    ex = object.__new__(OrderExecutor)
    ex.config = {"strategies": {"grid": {"entry_post_only": entry_post_only}}}
    ex.sqlite_storage = None
    ex._eq_ready = False
    ex._ensure_exec_quality_state()
    ex._eq_next_probe = None
    if controller is not None:
        ex.set_adaptive_controller(controller)
    return ex


def _seed(ex, attempts=0, rejects=0, fills=0, age_sec=0.0, kind_extra=0):
    ts = datetime.now() - timedelta(seconds=age_sec)
    for _ in range(attempts):
        ex._eq_events.append((ts, "attempt"))
    for _ in range(rejects):
        ex._eq_events.append((ts, "reject"))
    for _ in range(fills):
        ex._eq_events.append((ts, "fill"))
    for _ in range(kind_extra):
        ex._eq_events.append((ts, "requote"))


def test_disable_when_reject_rate_high():
    """拒单率 > 25% 且样本达标 → 关闭 post_only。"""
    ex = _make_executor(entry_post_only=True)
    _seed(ex, attempts=15, rejects=10)
    ex._evaluate_execution_quality_loop()
    assert ex.config["strategies"]["grid"]["entry_post_only"] is False
    assert ex._eq_mode == "off"
    assert ex._eq_failures == 1
    assert ex._eq_next_probe is not None


def test_disable_when_fill_rate_starved():
    """成交率 < 10%（挂单成交不了）→ 关闭 post_only。"""
    ex = _make_executor(entry_post_only=True)
    _seed(ex, attempts=20, rejects=1)
    ex._evaluate_execution_quality_loop()
    assert ex.config["strategies"]["grid"]["entry_post_only"] is False
    assert ex._eq_mode == "off"


def test_no_change_below_min_samples():
    """样本不足 20 → 不做决策，保持现状。"""
    ex = _make_executor(entry_post_only=True)
    _seed(ex, attempts=8, rejects=2)
    ex._evaluate_execution_quality_loop()
    assert ex.config["strategies"]["grid"]["entry_post_only"] is True
    assert ex._eq_mode == "on"


def test_healthy_metrics_keep_post_only():
    """拒单率与成交率都在阈值内 → 保持开启。"""
    ex = _make_executor(entry_post_only=True)
    _seed(ex, attempts=30, rejects=1, fills=12)
    ex._evaluate_execution_quality_loop()
    assert ex.config["strategies"]["grid"]["entry_post_only"] is True


def test_probe_start_then_confirm():
    """关闭态到期发起 probe，证据健康则确认开启。"""
    ex = _make_executor(entry_post_only=False)
    ex._eq_next_probe = datetime.now() - timedelta(seconds=1)
    ex._evaluate_execution_quality_loop()
    assert ex.config["strategies"]["grid"]["entry_post_only"] is True
    assert ex._eq_mode == "probe"

    _seed(ex, attempts=20, fills=6)
    ex._evaluate_execution_quality_loop()
    assert ex._eq_mode == "on"
    assert ex.config["strategies"]["grid"]["entry_post_only"] is True


def test_probe_failure_rolls_back_with_backoff():
    """probe 期拒单过多 → 回退关闭并进入指数退避。"""
    ex = _make_executor(entry_post_only=False)
    ex._eq_next_probe = datetime.now() - timedelta(seconds=1)
    ex._evaluate_execution_quality_loop()
    assert ex._eq_mode == "probe"

    _seed(ex, attempts=2, rejects=8)
    ex._evaluate_execution_quality_loop()
    assert ex._eq_mode == "off"
    assert ex.config["strategies"]["grid"]["entry_post_only"] is False
    assert ex._eq_failures == 1
    assert ex._eq_next_probe > datetime.now() + timedelta(hours=1)


def test_ledger_registration_on_disable():
    """切换登记到统一账本，reason 前缀映射 execution_quality。"""
    ctl = _FakeController()
    ex = _make_executor(entry_post_only=True, controller=ctl)
    _seed(ex, attempts=15, rejects=10)
    ex._evaluate_execution_quality_loop()
    assert ctl.calls, "expect ledger registration"
    args, _ = ctl.calls[-1]
    assert args[0] == "grid" and args[1] == "entry_post_only"
    assert args[2] is True and args[3] is False
    assert args[5].startswith("execution_quality:")


def test_non_grid_events_ignored():
    """仅 grid 入场参与闭环，其他策略的 post_only 不计入。"""
    ex = _make_executor(entry_post_only=True)
    ex._note_exec_quality_attempt("oid-1", "trend")
    ex._note_exec_quality_reject("trend", "51008")
    assert len(ex._eq_events) == 0


def test_quality_status_exposed():
    ex = _make_executor(entry_post_only=False)
    status = ex.get_execution_quality_loop_status()
    assert status["mode"] == "off"
    assert status["entry_post_only"] is False
    assert status["metrics"]["samples"] == 0


def test_adaptive_ledger_entry_is_audit_only():
    ac = object.__new__(AdaptiveController)
    ac.config = {"strategies": {"grid": {"entry_post_only": False}}}
    ac.sqlite_storage = None
    ac.record_execution_quality_tuning(
        "grid", "entry_post_only", True, False,
        {"samples": 25, "attempts": 15, "rejects": 10, "fills": 3,
         "reject_rate": 0.4, "fill_rate": 0.2},
        "execution_quality:post_only_reject",
    )
    entry = ac._tuning_ledger[-1]
    assert entry["source"] == "execution_quality"
    assert entry["status"] == "audit"
    assert entry["audit_only"] is True
    assert entry["metrics"]["reject_rate"] == 0.4
    # audit 条目不得阻塞其他调参
    assert ac._should_skip_tuning("grid") is False
