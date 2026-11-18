"""#143 A：规则风控门注入真实 margin_after——risk_min_margin 从「恒真被 skip」变「正确的保证金地板」。

根因：`_run_rule_gate` 只 setdefault confidence/leverage/direction/quantity，`margin_after` 从未注入 ⇒
规则 `margin_after<50` 因 None→0 恒真、被 fail-open 守卫跳过（385 次/日）。命中率试算：账户
available≈118、单笔 margin 3–7 ⇒ 注入后 margin_after≈111>50、命中率≈0%、不会大面积拒单。

改前必红：构造最小 SignalProcessor（`__new__`），mock rule_engine 捕获 enriched，断言注入的
margin_after == 账户可用保证金 − 本单预计占用(quantity×price/leverage)。
"""
import pytest

from services.signal_processor import SignalProcessor


class _Engine:
    def __init__(self):
        self.enriched = None

    def evaluate(self, data):
        self.enriched = dict(data)
        return []

    def get_rule(self, rule_id):
        return None


class _Account:
    def get_account_summary(self):
        return {"total_capital": 120.0, "total_margin_used": 5.0}


def _make():
    sp = SignalProcessor.__new__(SignalProcessor)
    sp._rule_engine = _Engine()
    sp._account_manager = _Account()
    sp._risk_gate = None
    return sp


def test_rule_gate_injects_margin_after():
    sp = _make()
    sp._run_rule_gate({"symbol": "ETH-USDT-SWAP", "quantity": 0.1, "price": 1800.0}, 0.5)
    assert sp._rule_engine.enriched["margin_after"] == pytest.approx(
        120.0 - 5.0 - (0.1 * 1800.0 / 5.0), rel=1e-6)


def test_rule_gate_missing_account_manager_keeps_margin_after_absent():
    sp = _make()
    sp._account_manager = None
    sp._run_rule_gate({"symbol": "X", "quantity": 0.1, "price": 1800.0}, 0.5)
    assert "margin_after" not in sp._rule_engine.enriched
