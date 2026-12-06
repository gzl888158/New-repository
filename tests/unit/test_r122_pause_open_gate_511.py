"""#511：全局风控暂停必须拦截主链开仓信号（adjudicator/gate 通过也不行）。

背景：`_run_risk_check` 的 adjudicator/gate 主路径此前不看 `global_risk.can_trade()`，
`can_trade()` 只存在于三条 legacy 降级分支（timeout/exception/未注入）。
12-05 22:37:40 全局风控已暂停，22:38:55 仍出现 "Signal allowed" 并在 22:39:24 成交。

本用例锁定：
1. 主链（adjudicator 放行）在 paused 时必须拒开仓，且拒单落死信（funnel/事件走同一出口）；
2. 平仓信号即使在 paused 也放行（释放风险优先）；
3. `_global_risk` 未注入保持原行为（纯 legacy 链）；
4. `can_trade()` 自身异常时 fail-open 到既有链，不新增"风控对象坏了就全部锁死"的故障面。
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from services.signal_processor import SignalProcessor


def _proc(global_risk, adjudicator=None):
    config = {
        "trading": {"max_concurrent_positions": 12},
        "signal_processing": {},
    }
    sp = SignalProcessor(
        config,
        global_risk=global_risk,
        strategy_risk=MagicMock(),
        order_executor=MagicMock(),
        alert_manager=None,
        trade_journal=None,
        adaptive_controller=MagicMock(),
        profit_optimizer=MagicMock(),
        account_manager=MagicMock(),
    )
    sp._risk_adjudicator = adjudicator
    return sp


def _open_signal():
    return {
        "symbol": "BTC-USDT-SWAP",
        "strategy_name": "trend",
        "signal_type": "open",
        "direction": "long",
        "price": 40000.0,
        "quantity": 0.01,
    }


def _close_signal():
    return {
        "symbol": "BTC-USDT-SWAP",
        "strategy_name": "trend",
        "signal_type": "close_long",
        "direction": "close",
        "price": 40000.0,
        "quantity": 0.01,
    }


class _RiskState:
    def __init__(self, can_trade=True, pause_reason="Max drawdown exceeded",
                 raises=False):
        self._can_trade = can_trade
        self._pause_reason = pause_reason
        self._raises = raises
        self.calls = 0

    def can_trade(self):
        self.calls += 1
        if self._raises:
            raise RuntimeError("risk state unavailable")
        return self._can_trade


def _passing_adjudicator():
    adj = MagicMock()
    adj.adjudicate.return_value = SimpleNamespace(passed=True, reject_reason="")
    return adj


def test_paused_open_signal_rejected_before_adjudicator():
    """主链放行 ≠ 允许开仓：paused 时必须在进入 adjudicator 之前拒绝。"""
    adj = _passing_adjudicator()
    risk = _RiskState(can_trade=False)
    sp = _proc(risk, adj)

    passed = asyncio.run(sp._run_risk_check(_open_signal(), is_close_sig=False))

    assert passed is False
    assert risk.calls == 1
    assert adj.adjudicate.call_count == 0, "暂停后不应再消耗裁决器（拒绝应在主链之前）"
    assert sp._dead_letters, "拒单必须落死信（funnel/事件同出口）"
    assert sp._dead_letters[-1]["reject_reason"].startswith("trading_paused")


def test_dead_letter_layer_is_risk_gate():
    """拒绝词归一到 risk_gate 层，看板/漏斗能按暂停归因。"""
    layer, reason_code = SignalProcessor._classify_reject_reason(
        "trading_paused:global_risk:Max drawdown exceeded")
    assert layer == "risk_gate"
    assert reason_code.startswith("trading_paused")


def test_paused_close_signal_still_passes():
    """平仓释放风险，暂停期间也必须放行。"""
    adj = _passing_adjudicator()
    risk = _RiskState(can_trade=False)
    sp = _proc(risk, adj)

    passed = asyncio.run(sp._run_risk_check(_close_signal(), is_close_sig=True))

    assert passed is True
    assert adj.adjudicate.call_count == 1


def test_running_state_open_signal_passes():
    adj = _passing_adjudicator()
    risk = _RiskState(can_trade=True)
    sp = _proc(risk, adj)

    passed = asyncio.run(sp._run_risk_check(_open_signal(), is_close_sig=False))

    assert passed is True
    assert risk.calls == 1
    assert not sp._dead_letters


def test_none_global_risk_keeps_legacy_behavior():
    """未注入 global_risk 时行为不变（fail-safe 到已有链）。"""
    adj = _passing_adjudicator()
    sp = _proc(None, adj)

    passed = asyncio.run(sp._run_risk_check(_open_signal(), is_close_sig=False))

    assert passed is True
    assert adj.adjudicate.call_count == 1


def test_can_trade_exception_fails_open_to_chain():
    """状态查询异常不新增硬锁：记 warning 并降级到既有链。"""
    adj = _passing_adjudicator()
    risk = _RiskState(raises=True)
    sp = _proc(risk, adj)

    passed = asyncio.run(sp._run_risk_check(_open_signal(), is_close_sig=False))

    assert passed is True
    assert adj.adjudicate.call_count == 1
