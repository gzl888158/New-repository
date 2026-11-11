"""AGI opening-readiness integration tests."""

import pytest

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
from services.signal_processor import SignalProcessor


def test_agi_diagnoses_hard_opening_execution_block():
    orchestrator = QuantAGIOrchestrator()
    orchestrator.set_opening_readiness_provider(
        lambda: {"hard_block_reason": "trading_gate_closed:patrol_api_failed"}
    )

    alerts = orchestrator._diagnose({
        "equity": 100.0,
        "equity_status": {},
        "contribution": {},
        "opening_readiness": {
            "hard_block_reason": "trading_gate_closed:patrol_api_failed"
        },
    })

    blocked = [item for item in alerts if item["type"] == "opening_execution_blocked"]
    assert blocked[0]["reason"] == "trading_gate_closed:patrol_api_failed"
    assert (
        orchestrator.get_bear_case_open_block_reason("grid")
        == "execution_unavailable:trading_gate_closed:patrol_api_failed"
    )


def test_execution_blocked_agi_gate_rejects_open_but_exempts_close():
    orchestrator = QuantAGIOrchestrator()
    orchestrator.set_opening_readiness_provider(
        lambda: {"hard_block_reason": "trading_gate_closed:patrol_api_failed"}
    )
    processor = SignalProcessor.__new__(SignalProcessor)
    processor._bear_case_open_gate = orchestrator.get_bear_case_open_block_reason
    processor._dead_letters = []
    processor._max_dead_letters = 10
    processor._event_bus = None

    signal = {
        "symbol": "ETH-USDT",
        "strategy_name": "grid",
        "direction": "buy",
        "signal_type": "open",
        "quantity": 1.0,
    }

    assert processor._reject_bear_case_open_signal(signal, is_close_sig=False) is True
    assert processor._dead_letters[-1]["reject_reason"].startswith(
        "bear_case_projection:execution_unavailable:trading_gate_closed:"
    )
    assert processor._reject_bear_case_open_signal(
        {"strategy_name": "grid", "direction": "close"}, is_close_sig=True
    ) is False


@pytest.mark.asyncio
async def test_agi_perception_records_opening_readiness_snapshot():
    orchestrator = QuantAGIOrchestrator()
    expected = {
        "available": True,
        "trading_gate": {
            "configured": True,
            "open": False,
            "reason": "patrol_api_failed",
        },
        "hard_block_reason": "trading_gate_closed:patrol_api_failed",
        "signal_rejections": {"total": 3, "top_by_layer": {}, "top_by_reason": {}},
    }
    orchestrator.set_opening_readiness_provider(lambda: expected)

    perception = await orchestrator._perceive()

    assert perception["opening_readiness"] == expected
    assert perception["opening_readiness"] is not expected
