"""#396 签字件：信号阶段最小名义额预检（执行器同一把尺，写 INIT 之前拒绝）。

实盘因果（2026-11-26，`_dependency_setup.py:199-236` × 定单规模 1.5–2.6）：
  `_get_min_notional = max(min(手续费≈3.0, totalEq*0.25≈7.35), 5.0)` 的 5.0 硬下限与
  实际单笔规模 1.5–2.6 互斥 ⇒ 4/5 的信号「烧订单槽→写 INIT→执行层 reject」。
  正确修法：信号阶段只读预检复用同一把尺（`executor._get_min_notional`），
  低于则在写 INIT 之前拒绝，漏斗记 `execution_gate/below_min_notional_at_signal`。

签字口径：
  ① 判据与执行器 `_validate_quantity_and_notional` 同式同源：`notional = quantity * price`，
     尺子＝`_get_min_notional`（含 5.0 硬下限）；仅开仓信号适用（平仓与执行器一致豁免）；
  ② 只收紧：尺子不可得＝fail-open 保持原行为（执行器仍兜底）；阈值一字未动；
  ③ 尺子必须走 `asyncio.to_thread`（同步 REST，不得阻塞事件循环）；
  ④ 策略帽码 `strategy_cap_below_min_notional`（#409）与此码互不吞并。
"""
import asyncio
import inspect
import threading

import pytest

from services.signal_processor import SignalProcessor
from services.signal_sizing_gate import apply_signal_sizing, enforce_strategy_cap

BASE_SIGNAL = {
    "symbol": "ETH-USDT",
    "strategy_name": "spot_grid",
    "signal_type": "spot_grid_trade",
    "direction": "buy",
    "price": 1701.74,
    "quantity": 0.0005,  # ≈0.85 USDT < 5.0 硬下限（实盘同参）
}


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, signal_dict, reason, layer=None, reason_code=None):
        self.calls.append({"reason": reason, "layer": layer, "reason_code": reason_code})


class _Exec:
    def __init__(self, ruler=5.0, fail=False):
        self._ruler = ruler
        self._fail = fail
        self.thread_ids = []
        self.calls = 0

    def _get_min_notional(self, symbol, price, strategy_name=""):
        self.calls += 1
        self.thread_ids.append(threading.get_ident())
        if self._fail:
            raise RuntimeError("ruler down")
        return self._ruler


def _run(coro):
    return asyncio.run(coro)


# ─────────────────────────── ① 开仓：低于下限在信号阶段拒绝 ───────────────────────────


def test_open_signal_below_min_notional_rejected_with_signal_code():
    rec = _Recorder()
    sd = dict(BASE_SIGNAL)
    assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=rec)) is False
    assert len(rec.calls) == 1
    assert rec.calls[0]["layer"] == "execution_gate"
    assert rec.calls[0]["reason_code"] == "below_min_notional_at_signal"
    assert "below_min_notional_at_signal" in rec.calls[0]["reason"]


def test_open_signal_at_threshold_passes():
    """5.0 恰等下限：执行器判 `notional < min` 为假，预检不得先行误杀。"""
    rec = _Recorder()
    sd = dict(BASE_SIGNAL, price=5.0, quantity=1.0)  # 恰 5.0
    assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=rec)) is True
    assert not rec.calls


def test_open_signal_above_threshold_passes_untouched():
    rec = _Recorder()
    sd = dict(BASE_SIGNAL, quantity=0.003)  # ≈5.1
    before = sd["quantity"]
    assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=rec)) is True
    assert sd["quantity"] == before
    assert not rec.calls


# ─────────────────────────── ② 平仓/尺子不可得：保持原行为 ───────────────────────────


def test_close_signal_exempt_and_ruler_not_queried():
    """执行器对平仓不设 min_notional；预检也不得查尺（省一次 to_thread）。"""
    rec = _Recorder()
    ex = _Exec()
    sd = dict(BASE_SIGNAL)
    assert _run(enforce_strategy_cap(sd, executor=ex, reject=rec, is_close_sig=True)) is True
    assert ex.calls == 0
    assert not rec.calls


def test_ruler_failure_fail_open_keeps_legacy_behavior():
    rec = _Recorder()
    sd = dict(BASE_SIGNAL)
    assert _run(enforce_strategy_cap(sd, executor=_Exec(fail=True), reject=rec)) is True
    assert not rec.calls


def test_invalid_price_or_qty_keeps_legacy_behavior():
    rec = _Recorder()
    for bad in ({"price": 0.0}, {"quantity": 0.0}):
        sd = dict(BASE_SIGNAL, **bad)
        assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=rec)) is True
    assert not rec.calls


# ─────────────────────────── ③ 与 #409 策略帽码互不吞并 ───────────────────────────


def test_cap_below_min_still_uses_cap_code():
    rec = _Recorder()
    sd = dict(BASE_SIGNAL, max_notional_usdt=0.82)
    assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=rec)) is False
    assert rec.calls[0]["reason_code"] == "strategy_cap_below_min_notional"


def test_cap_ok_but_post_clamp_qty_below_min_uses_signal_code():
    """帽 6.0 ≥ 5.0 但数量本身不够：必须落 #396 码（帽码只按帽值判，不看数量）。"""
    rec = _Recorder()
    sd = dict(BASE_SIGNAL, max_notional_usdt=6.0)
    assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=rec)) is False
    assert rec.calls[0]["reason_code"] == "below_min_notional_at_signal"
    assert sd["quantity"] == pytest.approx(0.0005)  # 未发生钳制


# ─────────────────────────── ④ 尺子不得跑在事件循环线程上 ───────────────────────────


def test_ruler_runs_off_event_loop_thread():
    rec = _Recorder()
    ex = _Exec()
    sd = dict(BASE_SIGNAL)
    _run(enforce_strategy_cap(sd, executor=ex, reject=rec))
    assert ex.thread_ids, "预检必须查尺"
    assert ex.thread_ids[0] != threading.main_thread().ident, (
        "同步 REST 尺子必须走 asyncio.to_thread（#400 同族：不得阻塞事件循环）"
    )


# ─────────────────────────── ⑤ apply_signal_sizing 透传 is_close_sig ───────────────────────────


def test_apply_signal_sizing_passes_close_flag_through():
    rec = _Recorder()
    ex = _Exec()
    sd = dict(BASE_SIGNAL)
    assert _run(apply_signal_sizing(sd, is_close_sig=True, provider=None,
                                    executor=ex, reject=rec)) is True
    assert ex.calls == 0 and not rec.calls
    sd2 = dict(BASE_SIGNAL)
    assert _run(apply_signal_sizing(sd2, is_close_sig=False, provider=None,
                                    executor=_Exec(), reject=rec)) is False
    assert rec.calls and rec.calls[-1]["reason_code"] == "below_min_notional_at_signal"


# ────────────────────── ⑥ 同一把尺：源码镜像门禁（防两处公式漂移） ──────────────────────


def test_executor_uses_same_formula_and_ruler():
    """执行器声明的最小名义额判据必须仍是 `quantity * price` vs `_get_min_notional`。

    #396 的预检是它的镜像；任一侧改式/换尺都会让「不可能误杀」失效，故钉死。
    """
    from execution.order_executor import OrderExecutor
    src = inspect.getsource(OrderExecutor._validate_quantity_and_notional)
    assert "notional = quantity * price" in src
    assert "self._get_min_notional, symbol, price, strategy_name" in src


# ─────────────────────────── ⑦ 漏斗码落点（走 SignalProcessor 真路径） ───────────────────────────


@pytest.fixture(autouse=True)
def _no_flow_stats(monkeypatch):
    # 观测设施旁路：单测不得在实盘 data/ 落任何文件
    monkeypatch.setattr("kernel.signal_flow_stats.record_signal_flow_event",
                        lambda *a, **k: None)


class _SP(SignalProcessor):
    def __init__(self):  # 绕开重量级 ctor，只装拒单路径所需状态
        self._dead_letters = []
        self._max_dead_letters = 100
        self._event_bus = None
        self.funnel = []

    def _log_funnel(self, signal_dict, result, gate="", reason=""):
        self.funnel.append((result, gate, reason))


def test_dead_letter_carries_layer_and_funnel_code():
    sp = _SP()
    sd = dict(BASE_SIGNAL, trace_id="trace-r396-001")
    assert _run(enforce_strategy_cap(sd, executor=_Exec(), reject=sp._push_dead_letter)) is False
    assert sp._dead_letters, "必须进死信队列"
    assert "below_min_notional_at_signal" in sp._dead_letters[-1]["reject_reason"]
    assert ("reject", "execution_gate", "below_min_notional_at_signal") in sp.funnel