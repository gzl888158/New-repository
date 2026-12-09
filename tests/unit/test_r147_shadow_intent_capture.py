"""r147 影子信号镜 Step 1：risk_gate 之前的信号→意图落账（含将被拒的单，零交易所委托）。

验收口径（用户 2026-12-10 指令 + `_growth_plan_14u.md` Stage 1 前置）：
- 在 risk_gate 之前记录信号→意图，**包括会被风控拒绝的信号**（暂停下也能产样本）；
- 纯观测：recorder 任何失败不得影响信号处理链路；
- 零交易所委托：本层不触达执行器/网络。

红证：本文件在未实现 `execution.shadow_intent` 与 processor 挂钩的 HEAD 上应全红。
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


# ── 小工具 ─────────────────────────────────────────────

def _load_recorder_cls():
    try:
        from execution.shadow_intent import ShadowIntentRecorder
    except ImportError:
        pytest.fail("红证：execution.shadow_intent.ShadowIntentRecorder 未实现")
    return ShadowIntentRecorder


def _rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _signal(**over):
    sig = {
        "trace_id": "trc_r147",
        "signal_id": "sid_r147",
        "symbol": "BTC-USDT-SWAP",
        "strategy_name": "ema_trend",
        "signal_type": "trend_open",
        "direction": "long",
        "price": 40000.0,
        "quantity": 0.01,
        "leverage": 10,
        "confidence": 0.7,
    }
    sig.update(over)
    return sig


class FakeRecorder:
    """记录调用顺序与内容；用于断言 processor 挂钩点与次数。"""

    def __init__(self, log=None):
        self.log = log if log is not None else []
        self.intents = []
        self.verdicts = []

    def record_intent(self, signal_dict, is_close_sig=False):
        self.log.append("intent")
        self.intents.append(dict(signal_dict))
        return "SI00000001"

    def record_verdict(self, intent_id, verdict, reason=""):
        self.log.append("verdict")
        self.verdicts.append((intent_id, verdict, reason))


class FakeRisk:
    def __init__(self, can_trade=False, log=None, reason="Max drawdown exceeded"):
        self._can_trade = can_trade
        self._reason = reason
        self.log = log if log is not None else []
        self.calls = 0

    def can_trade(self):
        self.calls += 1
        self.log.append("can_trade")
        return self._can_trade


def _sp(global_risk, adjudicator=None, recorder=None, executor=None):
    """object.__new__ 绕过重型 __init__，装配 _run_risk_check 所需最小属性。"""
    from services.signal_processor import SignalProcessor
    sp = object.__new__(SignalProcessor)
    sp._dead_letters = []
    sp._max_dead_letters = 100
    sp._event_bus = None
    sp._global_risk = global_risk
    sp._risk_adjudicator = adjudicator
    sp._risk_gate = None
    sp._strategy_risk = MagicMock()
    sp._risk_gate_timeout = 5.0
    sp._alert_manager = None
    sp._shadow_intents = recorder
    sp._shadow_intent_ctx = None
    sp._order_executor = executor if executor is not None else MagicMock()
    return sp


# ── Recorder 本体 ─────────────────────────────────────────

class TestRecorder:
    def test_off_by_default_writes_nothing(self, tmp_path):
        Rec = _load_recorder_cls()
        path = tmp_path / "intents.jsonl"
        rec = Rec(path=str(path), mode="off")
        assert rec.record_intent(_signal()) is None
        rec.record_verdict("SI1", "blocked", "x")
        assert not path.exists()

    def test_intent_row_fields(self, tmp_path):
        Rec = _load_recorder_cls()
        path = tmp_path / "intents.jsonl"
        rec = Rec(path=str(path), mode="shadow")
        intent_id = rec.record_intent(_signal(), is_close_sig=False)
        assert intent_id
        rows = _rows(path)
        assert len(rows) == 1
        row = rows[0]
        assert row["event"] == "intent"
        assert row["intent_id"] == intent_id
        assert row["phase"] == "pre_risk_gate"
        assert row["mode"] == "shadow"
        assert row["trace_id"] == "trc_r147"
        assert row["signal_id"] == "sid_r147"
        assert row["symbol"] == "BTC-USDT-SWAP"
        assert row["strategy"] == "ema_trend"
        assert row["direction"] == "long"
        assert row["price"] == 40000.0
        assert row["quantity"] == 0.01
        assert row["is_close"] is False

    def test_verdict_row_carries_reason(self, tmp_path):
        Rec = _load_recorder_cls()
        path = tmp_path / "intents.jsonl"
        rec = Rec(path=str(path), mode="shadow")
        intent_id = rec.record_intent(_signal())
        rec.record_verdict(intent_id, "blocked",
                           "trading_paused:global_risk:Max drawdown exceeded")
        rows = _rows(path)
        assert [r["event"] for r in rows] == ["intent", "verdict"]
        assert rows[1]["intent_id"] == intent_id
        assert rows[1]["verdict"] == "blocked"
        assert "trading_paused" in rows[1]["reason"]

    def test_fail_open_when_path_unwritable(self, tmp_path):
        Rec = _load_recorder_cls()
        rec = Rec(path=str(tmp_path), mode="shadow")  # 目录当文件：open 必失败
        assert rec.record_intent(_signal()) is None
        rec.record_verdict("SI1", "blocked", "x")  # 不得抛异常

    def test_mode_resolution_env_overrides_config(self, tmp_path, monkeypatch):
        from execution.shadow_intent import load_shadow_intent
        path = tmp_path / "intents.jsonl"
        cfg = {"execution": {"shadow_mirror": {"mode": "off", "intent_path": str(path)}}}
        monkeypatch.setenv("OKXQT_SHADOW_MIRROR", "shadow")
        assert load_shadow_intent(cfg).is_enabled() is True
        monkeypatch.setenv("OKXQT_SHADOW_MIRROR", "off")
        assert load_shadow_intent(cfg).is_enabled() is False
        monkeypatch.delenv("OKXQT_SHADOW_MIRROR", raising=False)
        assert load_shadow_intent(cfg).is_enabled() is False
        cfg2 = {"execution": {"shadow_mirror": {"mode": "shadow"}}}
        assert load_shadow_intent(cfg2).is_enabled() is True


# ── Processor 挂钩：before risk_gate + 含将被拒的单 ─────────────────────

class TestRiskCheckHook:
    @pytest.mark.asyncio
    async def test_intent_recorded_before_pause_check(self):
        log = []
        rec = FakeRecorder(log)
        risk = FakeRisk(can_trade=False, log=log)
        sp = _sp(risk, recorder=rec)
        passed = await sp._run_risk_check(_signal(), False)
        assert passed is False
        assert log[:2] == ["intent", "can_trade"], (
            f"intent 必须先于 risk_gate 判定落账；实际顺序={log}")
        assert len(rec.intents) == 1
        assert rec.intents[0]["trace_id"] == "trc_r147"

    @pytest.mark.asyncio
    async def test_blocked_verdict_carries_pause_reason_once(self):
        rec = FakeRecorder()
        risk = FakeRisk(can_trade=False)
        sp = _sp(risk, recorder=rec)
        await sp._run_risk_check(_signal(), False)
        assert len(rec.verdicts) == 1, f"verdict 必须恰好一条；实际={rec.verdicts}"
        intent_id, verdict, reason = rec.verdicts[0]
        assert verdict == "blocked"
        assert reason.startswith("trading_paused:global_risk:")

    @pytest.mark.asyncio
    async def test_passed_verdict_and_zero_executor_touch(self):
        rec = FakeRecorder()
        risk = FakeRisk(can_trade=True)
        adj = MagicMock()
        adj.adjudicate.return_value = SimpleNamespace(passed=True, reject_reason="")
        executor = MagicMock()
        sp = _sp(risk, adjudicator=adj, recorder=rec, executor=executor)
        passed = await sp._run_risk_check(_signal(), False)
        assert passed is True
        assert rec.verdicts == [("SI00000001", "passed", "")]
        assert executor.mock_calls == [], "影子意图层不得触达执行器（零委托）"

    @pytest.mark.asyncio
    async def test_close_signal_passes_while_paused(self):
        rec = FakeRecorder()
        risk = FakeRisk(can_trade=False)
        adj = MagicMock()
        adj.adjudicate.return_value = SimpleNamespace(passed=True, reject_reason="")
        sp = _sp(risk, adjudicator=adj, recorder=rec)
        passed = await sp._run_risk_check(_signal(signal_type="close_long"), True)
        assert passed is True
        assert rec.verdicts == [("SI00000001", "passed", "")]

    @pytest.mark.asyncio
    async def test_recorder_failure_does_not_break_risk_check(self):
        class BoomRecorder(FakeRecorder):
            def record_intent(self, signal_dict, is_close_sig=False):
                raise RuntimeError("disk full")

            def record_verdict(self, intent_id, verdict, reason=""):
                raise RuntimeError("disk full")

        risk = FakeRisk(can_trade=False)
        sp = _sp(risk, recorder=BoomRecorder())
        passed = await sp._run_risk_check(_signal(), False)
        assert passed is False  # 判定仍按风控原样执行
        assert risk.calls >= 1

    @pytest.mark.asyncio
    async def test_no_recorder_keeps_legacy_behavior(self):
        risk = FakeRisk(can_trade=False)
        sp = _sp(risk, recorder=None)
        passed = await sp._run_risk_check(_signal(), False)
        assert passed is False
        assert sp._dead_letters, "拒单仍须落死信（原有链路不变）"
