"""r212：OrderPatrolService空闲轮询退避纯决策测试（不启动线程/网络/DB）。"""
from execution.order_persistence import OrderPatrolService


def _svc(enabled=True, clean=1, had_open=False):
    svc = OrderPatrolService.__new__(OrderPatrolService)
    svc._interval = 4.0
    svc._idle_max_interval = 12.0
    svc._idle_backoff_enabled = enabled
    svc._successful_clean_patrols = clean
    svc._last_patrol_had_open_orders = had_open
    svc._last_patrol_clean = bool(clean > 0 and had_open is False)
    return svc


def test_r212_idle_clean_slow_uses_max_and_fast_uses_double():
    assert _svc()._next_patrol_sleep(1.0) == 12.0
    assert _svc()._next_patrol_sleep(5.0) == 12.0
    assert _svc()._next_patrol_sleep(0.99) == 8.0


def test_r212_open_orders_never_back_off():
    svc = _svc(had_open=True)
    assert svc._next_patrol_sleep(10.0) == 4.0


def test_r212_failed_or_unknown_patrol_never_backs_off():
    assert _svc(clean=0, had_open=False)._next_patrol_sleep(10.0) == 4.0
    assert _svc(had_open=None)._next_patrol_sleep(10.0) == 4.0


def test_r212_disabled_keeps_original_interval():
    assert _svc(enabled=False)._next_patrol_sleep(10.0) == 4.0


def test_r212_max_capped_by_base_when_base_already_larger():
    svc = _svc()
    svc._interval = 20.0
    svc._idle_max_interval = 20.0
    assert svc._next_patrol_sleep(10.0) == 20.0
    assert svc._next_patrol_sleep(0.1) == 20.0


def test_r212_repo_config_enables_bounded_idle_backoff():
    import yaml
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    cfg = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    ex = cfg["execution"]
    assert ex["patrol_idle_backoff_enabled"] is True
    assert ex["patrol_idle_max_interval"] == 12.0
    assert float(ex.get("patrol_interval", 4.0)) == 4.0


def test_r214_clean_streak_survives_gate_reopen_counter_reset():
    """r214：successful_clean_patrols在开闸后归零，不得因此让下一次空闲退避失效。"""
    svc = _svc(clean=0, had_open=False)
    svc._last_patrol_clean = True
    assert svc._next_patrol_sleep(2.0) == 12.0
