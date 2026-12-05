"""信号决策上下文纯契约测试。"""
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from decision.signal_decision_context import (
    SCHEMA_VERSION,
    build_direction_consensus,
    build_signal_decision_context,
    compute_net_ev,
    finalize_decision_context,
    validate_decision_context,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _item(direction=0.8, adx=30.0, observed_at=NOW, votes=None):
    return {
        "direction": direction,
        "adx": adx,
        "observed_at": observed_at,
        "votes": votes or {"long": 2, "short": 0},
    }


def _evidence(direction=0.8, second_direction=None):
    return {
        "1H": _item(direction=direction),
        "4H": _item(
            direction=direction if second_direction is None else second_direction,
            observed_at=NOW.timestamp(),
        ),
    }


def _signal(**updates):
    signal = {
        "trace_id": "trace-existing",
        "signal_id": "signal-existing",
        "symbol": "BTC-USDT-SWAP",
        "strategy": "grid",
        "direction": "long",
        "price": 100.0,
        "quantity": 1.0,
        "take_profit": 110.0,
        "stop_loss": 95.0,
    }
    signal.update(updates)
    return signal


def _context(direction_result=None, signal=None):
    return build_signal_decision_context(
        signal or _signal(),
        direction_result or build_direction_consensus(_evidence(), "long", now=NOW),
        regime="trend",
        raw_confidence=0.7,
        now=NOW,
    )


def test_consensus_same_direction_accepts_and_is_json_safe():
    result = build_direction_consensus(_evidence(), "long", now=NOW)

    assert result["direction"] == "long"
    assert result["accepted"] is True
    assert result["reasons"] == []
    assert result["evidence"]["4H"]["observed_at"] == "2026-01-01T00:00:00Z"
    json.dumps(result, allow_nan=False)


def test_consensus_timeframe_conflict_is_neutral():
    result = build_direction_consensus(_evidence(second_direction=-0.8), "long", now=NOW)

    assert result["direction"] == "neutral"
    assert result["accepted"] is False
    assert "timeframe_conflict" in result["reasons"]


def test_consensus_requested_direction_mismatch_rejects_without_reversing():
    result = build_direction_consensus(_evidence(), "short", now=NOW)

    assert result["direction"] == "long"
    assert result["accepted"] is False
    assert result["reasons"] == ["requested_direction_mismatch"]


@pytest.mark.parametrize(
    "mutate,expected_reason",
    [
        (lambda evidence: evidence.pop("4H"), "missing_timeframe:4H"),
        (
            lambda evidence: evidence["1H"].update(observed_at=NOW - timedelta(seconds=901)),
            "stale_evidence:1H",
        ),
        (lambda evidence: evidence["1H"].update(direction=float("nan")), "non_finite_evidence:1H"),
        (lambda evidence: evidence["1H"].update(adx=float("inf")), "non_finite_evidence:1H"),
        (lambda evidence: evidence["1H"].update(direction=0.0), "neutral_evidence:1H"),
    ],
)
def test_consensus_bad_evidence_is_neutral_with_reason(mutate, expected_reason):
    evidence = _evidence()
    mutate(evidence)

    result = build_direction_consensus(evidence, "long", now=NOW)

    assert result["direction"] == "neutral"
    assert result["accepted"] is False
    assert expected_reason in result["reasons"]
    json.dumps(result, allow_nan=False)


def test_compute_net_ev_uses_gross_profit_loss_and_all_costs():
    common = dict(
        price=100.0,
        quantity=2.0,
        probability=0.6,
        fees=1.0,
        slippage=0.5,
        funding=0.25,
        spread=0.25,
    )

    long_ev = compute_net_ev("long", take_profit=110.0, stop_loss=95.0, **common)
    short_ev = compute_net_ev("short", take_profit=90.0, stop_loss=105.0, **common)

    assert long_ev == pytest.approx(6.0)  # 0.6*20 - 0.4*10 - 2
    assert short_ev == pytest.approx(6.0)


@pytest.mark.parametrize(
    "updates",
    [
        {"probability": None},
        {"probability": -0.01},
        {"probability": 1.01},
        {"probability": float("nan")},
        {"price": float("nan")},
        {"quantity": 0},
        {"take_profit": 100},
        {"stop_loss": 100},
        {"fees": -0.1},
        {"slippage": float("inf")},
        {"funding": -1},
        {"spread": float("nan")},
        {"direction": "neutral"},
    ],
)
def test_compute_net_ev_invalid_inputs_return_none(updates):
    arguments = dict(
        direction="long",
        price=100.0,
        quantity=1.0,
        take_profit=110.0,
        stop_loss=95.0,
        probability=0.6,
        fees=0.1,
        slippage=0.1,
    )
    arguments.update(updates)

    assert compute_net_ev(**arguments) is None


def test_build_context_preserves_ids_and_defaults_to_shadow():
    context = _context()

    assert context["schema_version"] == SCHEMA_VERSION
    assert context["trace_id"] == "trace-existing"
    assert context["signal_id"] == "signal-existing"
    assert context["created_at"] == "2026-01-01T00:00:00Z"
    assert context["expires_at"] == "2026-01-01T00:02:00Z"
    assert context["requested_direction"] == "long"
    assert context["direction"] == "long"
    assert context["direction_accepted"] is True
    assert context["calibrated_probability"] is None
    assert context["calibration_status"] == "insufficient_samples"
    assert context["calibration_sample_count"] == 0
    assert context["calibration_version"] is None
    assert context["net_ev_usdt"] is None
    assert context["risk_flags"] == []
    assert context["rule_version"] == "rules.v1"
    json.dumps(context, allow_nan=False)


def test_build_context_never_generates_missing_ids():
    signal = _signal()
    del signal["trace_id"]
    del signal["signal_id"]

    context = _context(signal=signal)

    assert context["trace_id"] is None
    assert context["signal_id"] is None


def test_non_finite_confidence_and_votes_do_not_leak_into_json():
    evidence = _evidence()
    evidence["1H"]["votes"] = {"nan": float("nan"), "inf": float("inf")}
    consensus = build_direction_consensus(evidence, "long", now=NOW)

    context = build_signal_decision_context(
        _signal(), consensus, raw_confidence=float("inf"), now=NOW
    )

    assert context["raw_confidence"] is None
    assert context["risk_flags"] == ["invalid_raw_confidence"]
    assert "INVALID_RAW_CONFIDENCE" in validate_decision_context(context, now=NOW)
    assert context["timeframe_evidence"]["1H"]["votes"] == {"nan": None, "inf": None}
    json.dumps(context, allow_nan=False)


def test_finalize_uncalibrated_probability_stays_none_even_when_supplied():
    original = _context()
    snapshot = copy.deepcopy(original)

    finalized = finalize_decision_context(
        original,
        _signal(),
        calibration={
            "probability": 0.9,
            "status": "insufficient_samples",
            "sample_count": 3,
            "version": "cal.v1",
        },
        costs={"fees": 0.1, "slippage": 0.1},
    )

    assert finalized is not original
    assert finalized["calibrated_probability"] is None
    assert finalized["calibration_status"] == "insufficient_samples"
    assert finalized["calibration_sample_count"] == 3
    assert finalized["net_ev_usdt"] is None
    assert original == snapshot


@pytest.mark.parametrize("probability", [None, float("nan"), -0.1, 1.1])
def test_finalize_calibrated_status_with_bad_probability_fails_closed(probability):
    finalized = finalize_decision_context(
        _context(),
        _signal(),
        calibration={"probability": probability, "status": "calibrated"},
    )

    assert finalized["calibration_status"] == "calibrated"
    assert finalized["calibrated_probability"] is None
    assert finalized["net_ev_usdt"] is None


def test_finalize_uses_latest_signal_quantity_without_mutating_context():
    original = _context()
    latest_signal = _signal(quantity=2.0)

    finalized = finalize_decision_context(
        original,
        latest_signal,
        calibration={
            "probability": 0.6,
            "status": "calibrated",
            "sample_count": 200,
            "version": "cal.v2",
            "reliability": 0.8,
        },
        costs={"fees": 1.0, "slippage": 0.5, "funding": 0.25, "spread": 0.25},
    )

    assert finalized["calibrated_probability"] == 0.6
    assert finalized["calibration_sample_count"] == 200
    assert finalized["calibration_version"] == "cal.v2"
    assert finalized["calibration_reliability"] == 0.8
    assert finalized["net_ev_usdt"] == pytest.approx(6.0)
    assert finalized["gross_take_profit_usdt"] == pytest.approx(20.0)
    assert finalized["gross_stop_loss_usdt"] == pytest.approx(10.0)
    assert finalized["costs"] == {
        "fees": 1.0, "slippage": 0.5, "funding": 0.25, "spread": 0.25,
    }
    assert original["calibrated_probability"] is None
    assert original["net_ev_usdt"] is None
    json.dumps(finalized, allow_nan=False)


def test_finalize_missing_cost_is_degraded_instead_of_defaulting_to_zero():
    finalized = finalize_decision_context(
        _context(), _signal(),
        calibration={"probability": 0.6, "status": "calibrated", "raw_score": 0.6},
        costs={"fees": 0.1, "slippage": 0.1},
    )

    assert finalized["net_ev_usdt"] is None
    errors = validate_decision_context(finalized, now=NOW)
    assert "INVALID_COST:funding" in errors
    assert "INVALID_COST:spread" in errors


def test_shadow_allows_uncalibrated_but_enforce_requires_calibration_and_positive_ev():
    context = _context()

    assert validate_decision_context(context, now=NOW + timedelta(seconds=30)) == []
    enforced = validate_decision_context(
        context, now=NOW + timedelta(seconds=30), enforce=True
    )

    assert "CALIBRATION_REQUIRED" in enforced
    assert "CALIBRATED_PROBABILITY_REQUIRED" in enforced
    assert "NET_EV_REQUIRED" in enforced
    assert "DIRECTION_NOT_ACCEPTED" not in enforced

    finalized = finalize_decision_context(
        context,
        _signal(),
        calibration={"probability": 0.6, "status": "calibrated"},
        costs={"fees": 0.1, "slippage": 0.1, "funding": 0.0, "spread": 0.0},
    )
    assert validate_decision_context(
        finalized, now=NOW + timedelta(seconds=30), enforce=True
    ) == []


def test_shadow_allows_rejected_direction_but_enforce_blocks_it():
    consensus = build_direction_consensus(
        _evidence(direction=0.1), "long", now=NOW
    )
    context = _context(direction_result=consensus)

    assert context["direction"] == "neutral"
    assert validate_decision_context(context, now=NOW) == []
    assert "DIRECTION_NOT_ACCEPTED" in validate_decision_context(
        context, now=NOW, enforce=True
    )


def test_enforce_rejects_non_positive_net_ev():
    context = _context()
    context["calibration_status"] = "calibrated"
    context["calibrated_probability"] = 0.6
    context["net_ev_usdt"] = 0.0

    assert "NET_EV_NOT_POSITIVE" in validate_decision_context(
        context, now=NOW, enforce=True
    )


def test_open_validates_expiry_and_missing_structure_but_none_probability_is_valid():
    context = _context()
    assert "CONTEXT_EXPIRED" in validate_decision_context(
        context, now=NOW + timedelta(seconds=121)
    )

    del context["calibrated_probability"]
    assert "MISSING_CALIBRATED_PROBABILITY" in validate_decision_context(context, now=NOW)


def test_close_only_requires_existing_ids():
    close_context = {"trace_id": "trace-close", "signal_id": "signal-close"}

    assert validate_decision_context(close_context, is_close=True, now=NOW) == []
    assert validate_decision_context({}, is_close=True, now=NOW) == [
        "MISSING_TRACE_ID",
        "MISSING_SIGNAL_ID",
    ]
