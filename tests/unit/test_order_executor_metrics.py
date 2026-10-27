"""order_executor 深化完善 —— export_metrics 修复验证。

覆盖两处关键缺陷：
1. export_metrics 此前调用不存在的 mc.record_metric()（MetricsCollector 仅有 record()），
   整个指标导出被宽 except 静默吞掉，形同死代码。
2. circuit_breaker_open 指标语义反转：健康态（无失败）报 1、熔断态报 0。
"""

import time
from unittest.mock import Mock

import pytest

from execution.order_executor import OrderExecutor


def _bare_executor() -> OrderExecutor:
    """绕过重量级 __init__，仅设置 export_metrics 读取的属性。"""
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._active_orders = {
        "ord1": {"strategy_name": "grid"},
        "ord2": {"strategy_name": "grid"},
        "ord3": {"strategy_name": "trend"},
    }
    ex._order_locked_amounts = {"ord1": {"amount": 12.5}, "ord2": {"amount": 7.5}}
    ex._symbol_fail_state = {"BTC-USDT-SWAP": 1}
    ex._circuit_breaker_enabled = True
    ex._cb_trip_time = 0.0
    ex._cb_cooldown_sec = 60.0
    ex._cancel_timestamps = [1.0, 2.0]
    ex._entry_price_cache = {"BTC-USDT-SWAP": {}}
    ex._manual_override_positions = set()
    ex._tp_sl_background_tasks = set()
    ex._partial_fill_tracker = {}
    ex._sent_clordids = {"k1", "k2"}
    return ex


def _patch_mc(monkeypatch) -> Mock:
    mc = Mock()
    monkeypatch.setattr(
        "monitoring.metrics_collector.get_metrics_collector", lambda: mc
    )
    return mc


def _recorded(mc: Mock, name: str):
    """返回指定指标名最后一次 record 的 value；未记录则返回 None。"""
    vals = [c.args[1] for c in mc.record.call_args_list if c.args and c.args[0] == name]
    return vals[-1] if vals else None


def test_export_metrics_uses_record_not_record_metric(monkeypatch):
    mc = _patch_mc(monkeypatch)
    _bare_executor().export_metrics()

    # 关键：不再调用不存在的 record_metric（此前会导致整段静默失败）
    assert not mc.record_metric.called
    # record 被真实调用（10 个基础指标 + 2 个策略分组指标）
    assert mc.record.call_count >= 10


def test_export_metrics_records_core_gauges(monkeypatch):
    mc = _patch_mc(monkeypatch)
    _bare_executor().export_metrics()

    assert _recorded(mc, "order_executor.active_orders") == 3
    assert _recorded(mc, "order_executor.locked_capital_usd") == 20.0
    assert _recorded(mc, "order_executor.symbol_fail_count") == 1
    assert _recorded(mc, "order_executor.cancel_rate_window") == 2
    assert _recorded(mc, "order_executor.entry_price_cache_size") == 1
    assert _recorded(mc, "order_executor.idempotency_keys_cached") == 2


def test_export_metrics_per_strategy_labels(monkeypatch):
    mc = _patch_mc(monkeypatch)
    _bare_executor().export_metrics()

    by_strat = {
        c.args[2]["strategy"]: c.args[1]
        for c in mc.record.call_args_list
        if c.args and c.args[0] == "order_executor.active_orders_by_strategy"
    }
    assert by_strat == {"grid": 2, "trend": 1}


def test_circuit_breaker_open_zero_when_healthy(monkeypatch):
    mc = _patch_mc(monkeypatch)
    ex = _bare_executor()
    ex._cb_trip_time = 0.0  # 从未触发
    ex.export_metrics()
    assert _recorded(mc, "order_executor.circuit_breaker_open") == 0


def test_circuit_breaker_open_one_when_tripped(monkeypatch):
    mc = _patch_mc(monkeypatch)
    ex = _bare_executor()
    ex._cb_trip_time = time.time()  # 刚触发，仍在冷却期
    ex._cb_cooldown_sec = 60.0
    ex.export_metrics()
    assert _recorded(mc, "order_executor.circuit_breaker_open") == 1


def test_circuit_breaker_open_zero_after_cooldown(monkeypatch):
    mc = _patch_mc(monkeypatch)
    ex = _bare_executor()
    ex._cb_trip_time = time.time() - 120.0  # 冷却期已过
    ex._cb_cooldown_sec = 60.0
    ex.export_metrics()
    assert _recorded(mc, "order_executor.circuit_breaker_open") == 0


def test_circuit_breaker_open_zero_when_disabled(monkeypatch):
    mc = _patch_mc(monkeypatch)
    ex = _bare_executor()
    ex._circuit_breaker_enabled = False
    ex._cb_trip_time = time.time()
    ex.export_metrics()
    assert _recorded(mc, "order_executor.circuit_breaker_open") == 0


def test_export_metrics_swallows_errors(monkeypatch):
    """缺失属性时不应抛出（宽 except 保护），但正常路径必须真实记录。"""
    mc = _patch_mc(monkeypatch)
    ex = OrderExecutor.__new__(OrderExecutor)  # 无任何属性
    ex.export_metrics()  # 不应抛异常
    # 出错时可能未记录任何指标，这里只验证不抛异常
