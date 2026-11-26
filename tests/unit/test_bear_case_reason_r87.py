# -*- coding: utf-8 -*-
"""台账#394（第 87 轮）：`bear_case_threshold` 把「执行链路不可用」洗成了「下行投影否决」。

实盘取证（11-26 10:50，`data/events/events_2026-11-26.jsonl`）：今日 **42 条
`layer=pnl_projection reason_code=bear_case_threshold` 事件，42 条的原文 reason 全是**

    bear_case_projection:execution_unavailable:trading_gate_closed:patrol_api_failed   (35)
    bear_case_projection:execution_unavailable:trading_gate_closed:dirty_orders        (7)

**真·下行投影否决 0 条**。因为 `_reject_bear_case_open_signal()` 把两条因果完全相反的
结论塞进同一个 `reason_code`：

  · `execution_unavailable:*`——AGI 就绪探针报告「发单通道关着」（本轮＝订单闸门被脏单关掉）；
  · `bear_case_horizon=... below_threshold=...`——投影真的算出悲观场景亏损超阈。

后果不是难看，是**归因被偷走**：漏斗只印 `reason_code`，于是看板上一片
「pnl_projection 否决」，我据此差点去查 AGI 投影阈值，而真正的原因在 10 分钟外的
`trading gate CLOSED: dirty_orders`。闸门 10:47:32 重开后这类事件立刻归零——因果闭合。

修法只有一条：**词表必须把两种因果分开**——执行链路不可用改走
`layer=execution_gate` 且 `reason_code` 带上真实尾串；投影否决那一支原样不动。
"""
import pytest

from services.signal_processor import SignalProcessor


def _bare_processor(block_reason):
    """绕开重构造：只装这条判据需要的属性，不碰真实事件总线。"""
    sp = SignalProcessor.__new__(SignalProcessor)
    sp._bear_case_open_gate = (lambda name: block_reason) if block_reason is not None else None
    sp._captured = []
    sp._push_dead_letter = lambda sd, reason, layer=None, reason_code=None: sp._captured.append(
        {"signal": sd, "reason": reason, "layer": layer, "reason_code": reason_code})
    return sp


SIG = {"symbol": "SUI-USDT-SWAP", "strategy_name": "scalping", "signal_type": "scalping_entry",
       "direction": "short"}


def test_01_execution_unavailable_is_no_longer_labelled_bear_case():
    sp = _bare_processor("execution_unavailable:trading_gate_closed:dirty_orders")
    assert sp._reject_bear_case_open_signal(dict(SIG), is_close_sig=False) is True
    got = sp._captured[0]
    assert got["reason_code"] != "bear_case_threshold", "关闸不能被判成下行投影否决"
    assert got["layer"] == "execution_gate"
    assert "trading_gate_closed:dirty_orders" in got["reason_code"], "漏斗行必须自带真实尾因"
    assert "execution_unavailable:trading_gate_closed:dirty_orders" in got["reason"]


def test_02_real_bear_case_keeps_its_own_code():
    sp = _bare_processor("bear_case_horizon=-1.4698 below_threshold=-1.4695")
    assert sp._reject_bear_case_open_signal(dict(SIG), is_close_sig=False) is True
    got = sp._captured[0]
    assert got["layer"] == "pnl_projection"
    assert got["reason_code"] == "bear_case_threshold"
    assert "bear_case_horizon" in got["reason"]


def test_03_gate_exception_stays_fail_closed_and_distinct():
    """探针自己炸了：仍然拒绝开仓（fail-closed），但词表要认得出这是缺陷、不是否决。"""
    sp = _bare_processor("unused")

    def boom(name):
        raise RuntimeError("readiness unavailable")
    sp._bear_case_open_gate = boom
    assert sp._reject_bear_case_open_signal(dict(SIG), is_close_sig=False) is True
    got = sp._captured[0]
    assert got["reason_code"] == "bear_case_gate_unavailable"
    assert got["layer"] == "pnl_projection"


def test_04_close_signals_and_missing_gate_never_blocked():
    sp = _bare_processor("execution_unavailable:trading_gate_closed:dirty_orders")
    assert sp._reject_bear_case_open_signal(dict(SIG), is_close_sig=True) is False
    assert sp._captured == []
    sp2 = _bare_processor(None)
    assert sp2._reject_bear_case_open_signal(dict(SIG), is_close_sig=False) is False


def test_05_classifier_maps_the_new_layer_too():
    """封闭词表纪律：新 layer 也要能从 `_classify_reject_reason` 走通，不留只此一份的特例。"""
    layer, _code = SignalProcessor._classify_reject_reason(
        "bear_case_projection:execution_unavailable:trading_gate_closed:dirty_orders")
    assert layer == "execution_gate"
