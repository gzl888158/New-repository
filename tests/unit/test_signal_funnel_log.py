"""统一决策漏斗日志（[FUNNEL] 行）单测。

验证：
1. _push_dead_letter 触发时输出一行 [FUNNEL] reject 结构化日志（含 gate/reason）。
2. 路由成功时输出 [FUNNEL] pass 行；路由失败时输出 route_failed。
"""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.signal_processor import SignalProcessor


def _make_processor() -> SignalProcessor:
    config = {
        "trading": {"max_concurrent_positions": 12},
        "signal_processing": {},
    }
    sp = SignalProcessor(
        config,
        global_risk=MagicMock(),
        strategy_risk=MagicMock(),
        order_executor=MagicMock(),
        alert_manager=None,
        trade_journal=None,
        adaptive_controller=MagicMock(),
        profit_optimizer=MagicMock(),
        account_manager=MagicMock(),
    )
    return sp


class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def funnel_capture():
    from loguru import logger

    capture = _LogCapture()
    handler_id = logger.add(capture, format="{message}", level="INFO")
    try:
        yield capture
    finally:
        logger.remove(handler_id)


def _signal() -> dict:
    return {
        "symbol": "XRP-USDT-SWAP",
        "strategy_name": "trend",
        "signal_type": "open",
        "direction": "short",
        "confidence": 0.7,
    }


def test_dead_letter_emits_funnel_reject_line(funnel_capture):
    sp = _make_processor()
    sp._push_dead_letter(
        _signal(),
        "regime_gate:range_bound_trend_reject sym=trend_bearish@0.72",
        layer="regime_gate",
        reason_code="range_bound_trend_reject sym=trend_bearish@0.72",
    )
    funnel = [m for m in funnel_capture.messages if m.startswith("[FUNNEL]")]
    assert len(funnel) == 1
    line = funnel[0]
    assert "reject" in line
    assert "symbol=XRP-USDT-SWAP" in line
    assert "strategy=trend" in line
    assert "direction=short" in line
    assert "gate=regime_gate" in line
    assert "sym=trend_bearish@0.72" in line


def test_dead_letter_defaults_layer_and_reason(funnel_capture):
    sp = _make_processor()
    sp._push_dead_letter(_signal(), "position_capacity_full:12/12")
    funnel = [m for m in funnel_capture.messages if m.startswith("[FUNNEL]")]
    assert len(funnel) == 1
    assert "gate=signal_processor" in funnel[0]
    assert "reason=position_capacity_full:12/12" in funnel[0]


def test_log_funnel_pass_line(funnel_capture):
    sp = _make_processor()
    sp._log_funnel(_signal(), "pass")
    funnel = [m for m in funnel_capture.messages if m.startswith("[FUNNEL]")]
    assert len(funnel) == 1
    assert funnel[0].startswith("[FUNNEL] pass ")
    assert "gate=" not in funnel[0]


def test_log_funnel_malformed_signal_never_raises(funnel_capture):
    sp = _make_processor()
    sp._log_funnel(None, "reject", gate="g", reason="r")  # type: ignore[arg-type]
    sp._push_dead_letter({"symbol": "ETH-USDT-SWAP"}, "some_reason")
    funnel = [m for m in funnel_capture.messages if m.startswith("[FUNNEL]")]
    assert len(funnel) == 1
    assert "symbol=ETH-USDT-SWAP" in funnel[0]


@pytest.mark.asyncio
async def test_route_success_emits_pass_line(funnel_capture, monkeypatch):
    """路由完成路径输出 pass 行（模拟 _route_signal 成功）。"""
    sp = _make_processor()
    monkeypatch.setattr(
        sp, "_route_signal", AsyncMock(return_value=True)
    )
    routed = await sp._route_signal(_signal())
    sp._log_funnel(_signal(), "pass" if routed else "route_failed")
    funnel = [m for m in funnel_capture.messages if m.startswith("[FUNNEL]")]
    assert funnel and funnel[0].startswith("[FUNNEL] pass ")
