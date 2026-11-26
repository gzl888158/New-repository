"""#407 签字件：决策校验拒绝词带码（纯读侧词表，阈值零改动）。

实盘因果（2026-11-26，装载后第二大拒绝桶 40 条）：
  `[FUNNEL] reject … gate=decision_validation reason=decision_validation_invalid`
  只看得到桶名；真码（含 `NOTIONAL_TOO_SMALL` 等）只在同刻 WARNING
  （`services/signal_processor.py` 的 `[e.code for e in validation_errors]`）
  ⇒ 与 #394 同族的因果错位：看板说「决策无效」，实况「钱太小」。

修法口径：
  ① 拒绝词改为 `decision_validation:<code>[,<code>…]`（首见顺序去重、小写），
     漏斗 / DECISION_REJECTED 事件 / 死信三处同一字符串；
  ② 无码可编时回退 `decision_validation_invalid`，拒绝行为与判定阈值一字未动；
  ③ `_classify_reject_reason` 仍归 `decision_validation` 层，reason_code 用全量串。
"""
import inspect
from types import SimpleNamespace

import pytest

from services.signal_processor import SignalProcessor

BASE_SIGNAL = {
    "symbol": "SUI-USDT-SWAP",
    "strategy_name": "grid",
    "signal_type": "entry",
    "direction": "long",
    "quantity": 0.17,
    "price": 1.32,
}


class _RecordingBus:
    """内存事件总线假件：只记录事件，不落盘。"""

    def __init__(self):
        self.events = []

    def publish_sync(self, event):
        self.events.append(event)

    async def publish(self, event):
        self.events.append(event)


@pytest.fixture(autouse=True)
def _no_flow_stats(monkeypatch):
    """屏蔽全局漏斗计数，避免测试写生产单例（r93 同款）。"""
    calls = []

    def _record(stage, strategy="", layer="", reason=""):
        calls.append({"stage": stage, "strategy": strategy, "layer": layer, "reason": reason})

    import kernel.signal_flow_stats as flow_stats
    monkeypatch.setattr(flow_stats, "record_signal_flow_event", _record, raising=False)
    yield calls


def _err(code: str):
    return SimpleNamespace(code=code)


def _make_sp(bus):
    """绕过重型 __init__，仅装配拒绝出口所需属性（r89 同款）。"""
    sp = object.__new__(SignalProcessor)
    sp._dead_letters = []
    sp._max_dead_letters = 100
    sp._event_bus = bus
    return sp


# ── 拒绝词组装 ─────────────────────────────────────────

def test_reason_carries_single_code():
    assert (SignalProcessor._decision_validation_reason([_err("NOTIONAL_TOO_SMALL")])
            == "decision_validation:notional_too_small")


def test_reason_dedupes_and_preserves_first_seen_order():
    errors = [_err("INVALID_DIRECTION"), _err("NOTIONAL_TOO_SMALL"), _err("INVALID_DIRECTION")]
    assert (SignalProcessor._decision_validation_reason(errors)
            == "decision_validation:invalid_direction,notional_too_small")


def test_reason_falls_back_to_legacy_bucket_when_no_codes():
    assert SignalProcessor._decision_validation_reason([]) == "decision_validation_invalid"
    assert SignalProcessor._decision_validation_reason(None) == "decision_validation_invalid"
    assert (SignalProcessor._decision_validation_reason([SimpleNamespace(code=""), SimpleNamespace()])
            == "decision_validation_invalid")


def test_reason_builder_is_pure():
    errors = [_err("KELLY_OVERSIZE")]
    first = SignalProcessor._decision_validation_reason(errors)
    second = SignalProcessor._decision_validation_reason(errors)
    assert first == second == "decision_validation:kelly_oversize"
    assert len(errors) == 1


# ── 归一化层不变 ─────────────────────────────────────────

def test_classifier_maps_enriched_reason_to_same_layer():
    enriched = "decision_validation:notional_too_small"
    assert SignalProcessor._classify_reject_reason(enriched) == ("decision_validation", enriched)


def test_classifier_legacy_bucket_still_maps():
    """锚：旧桶名语义不变（改前改后都必须过）。"""
    assert (SignalProcessor._classify_reject_reason("decision_validation_invalid")
            == ("decision_validation", "decision_validation_invalid"))


# ── 拒绝出口端到端：事件 / 死信 / 漏斗同一字符串 ─────────────────────────

def test_reject_invalid_decision_enriches_all_three_sinks(_no_flow_stats):
    bus = _RecordingBus()
    sp = _make_sp(bus)
    errors = [_err("NOTIONAL_TOO_SMALL"), _err("NOTIONAL_TOO_SMALL")]
    signal = dict(BASE_SIGNAL)

    reason = sp._reject_invalid_decision(signal, "grid", "SUI-USDT-SWAP", errors)

    assert reason == "decision_validation:notional_too_small"
    # 1) 死信
    assert sp._dead_letters[-1]["reject_reason"] == reason
    # 2) 事件：DECISION_REJECTED 先发（决策层），SIGNAL_REJECTED 随后（信号层）
    from core.unified_layer import EventType
    decision_evt = bus.events[0]
    assert decision_evt.event_type == EventType.DECISION_REJECTED
    assert decision_evt.data["reason"] == reason
    signal_evt = bus.events[1]
    assert signal_evt.event_type == EventType.SIGNAL_REJECTED
    assert signal_evt.data["layer"] == "decision_validation"
    assert signal_evt.data["reason_code"] == reason
    # 3) 漏斗计数（`_push_dead_letter` 的统一写点）
    assert _no_flow_stats[-1] == {
        "stage": "signal_rejected",
        "strategy": "grid",
        "layer": "decision_validation",
        "reason": reason,
    }


def test_reject_invalid_decision_fallback_keeps_legacy_reason(_no_flow_stats):
    bus = _RecordingBus()
    sp = _make_sp(bus)
    signal = dict(BASE_SIGNAL)

    reason = sp._reject_invalid_decision(signal, "grid", "SUI-USDT-SWAP", [])

    assert reason == "decision_validation_invalid"
    assert sp._dead_letters[-1]["reject_reason"] == "decision_validation_invalid"
    assert _no_flow_stats[-1]["reason"] == "decision_validation_invalid"


# ── 接线锚：`_process_signal` 里不得再出现裸桶名 ─────────────────────────

def test_process_signal_wires_enriched_exit():
    src = inspect.getsource(SignalProcessor._process_signal)
    assert "_reject_invalid_decision(signal_dict, strategy_name, symbol, validation_errors)" in src
    assert 'decision_validation_invalid")' not in src, \
        "invalid 分支不得再直接以裸桶名写死信/事件（#407）"


def test_warning_line_unchanged_shape():
    """锚：警告行仍列出原始码表（不被小写化/去重影响）。"""
    src = inspect.getsource(SignalProcessor._reject_invalid_decision)
    assert "[e.code for e in validation_errors]" in src