"""带单持仓纯指标：共识、冲突、HHI、杠杆、仓龄与 JSON 安全。"""
import json

import pytest

from analysis.copy_position_metrics import build_position_metrics

NOW = 2_000_000_000.0


def _position(symbol="BTC-USDT-SWAP", side="long", margin=100, leverage=10,
              open_time=None):
    return {
        "inst_id": symbol, "side": side, "margin_usdt": margin,
        "leverage": leverage, "open_time": (NOW - 3600) * 1000 if open_time is None else open_time,
    }


def _leader(code, positions, **extra):
    return {"unique_code": code, "positions": positions, **extra}


def test_direction_leverage_hhi_and_age_are_margin_weighted():
    result = build_position_metrics([
        _leader("A", [_position(margin=100, leverage=10),
                      _position("ETH-USDT-SWAP", "short", 100, 20, (NOW - 7200) * 1000)]),
        _leader("B", [_position(margin=300, leverage=20, open_time=(NOW - 10800) * 1000)]),
    ], NOW)

    btc = result["symbols"]["BTC-USDT-SWAP"]
    assert btc["direction"] == "long"
    assert btc["net_direction_score"] == 1.0
    assert btc["long_leader_count"] == 2
    assert btc["leader_consensus"] == 1.0
    assert btc["weighted_leverage"] == 17.5
    assert btc["age_median_hours"] == 2.0
    assert btc["age_max_hours"] == 3.0
    totals = result["totals"]
    assert totals["total_margin_usdt"] == 500.0
    assert totals["weighted_leverage"] == 18.0
    assert totals["symbol_concentration_hhi"] == pytest.approx(0.68)
    assert totals["leader_concentration_hhi"] == pytest.approx(0.52)
    assert result["symbols"]["ETH-USDT-SWAP"]["direction"] == "short"


def test_cross_leader_disagreement_is_neutral_but_keeps_fact_score():
    result = build_position_metrics([
        _leader("A", [_position("BTC-USDT-SWAP", "long", 100)]),
        _leader("B", [_position("BTC-USDT-SWAP", "short", 300)]),
    ], NOW)

    btc = result["symbols"]["BTC-USDT-SWAP"]
    assert btc["direction"] == "neutral"
    assert btc["net_direction_score"] == -0.5
    assert btc["long_leader_count"] == btc["short_leader_count"] == 1
    assert "leader_direction_disagreement" in btc["reason_codes"]


def test_same_leader_both_sides_and_balanced_margin_are_neutral():
    both = build_position_metrics([_leader("A", [
        _position(side="long", margin=100), _position(side="short", margin=50),
    ])], NOW)["symbols"]["BTC-USDT-SWAP"]
    assert both["direction"] == "neutral"
    assert "leader_both_sides" in both["reason_codes"]

    balanced = build_position_metrics([
        _leader("A", [_position(side="long", margin=100)]),
        _leader("B", [_position(side="short", margin=100)]),
    ], NOW)["symbols"]["BTC-USDT-SWAP"]
    assert balanced["net_direction_score"] == 0.0
    assert balanced["direction"] == "neutral"
    assert "balanced_margin" in balanced["reason_codes"]


def test_non_finite_and_invalid_time_degrade_without_nan_or_inf():
    invalid_number = build_position_metrics([_leader("A", [
        _position(margin=float("nan")),
    ])], NOW)
    btc = invalid_number["symbols"]["BTC-USDT-SWAP"]
    assert btc["direction"] == "neutral"
    assert "non_finite_value" in btc["reason_codes"]

    invalid_time = build_position_metrics([_leader("A", [
        _position(open_time="not-a-time"),
    ])], NOW)["symbols"]["BTC-USDT-SWAP"]
    assert invalid_time["direction"] == "neutral"
    assert invalid_time["age_median_hours"] is None
    assert "invalid_open_time" in invalid_time["reason_codes"]
    json.dumps(invalid_number, allow_nan=False)
    json.dumps(invalid_time, allow_nan=False)


def test_zero_and_missing_positions_have_explicit_reasons():
    empty = build_position_metrics([_leader("A", [])], NOW)
    assert empty["totals"]["position_count"] == 0
    assert empty["reason_codes"] == ["no_positions"]
    assert empty["totals"]["symbol_concentration_hhi"] == 0.0

    zero = build_position_metrics([_leader("A", [
        _position(margin=0, leverage=0),
    ])], NOW)["symbols"]["BTC-USDT-SWAP"]
    assert zero["direction"] == "neutral"
    assert "zero_margin" in zero["reason_codes"]


def test_performance_fields_never_change_position_metrics():
    first = build_position_metrics([_leader("A", [_position()], weekly_metrics={"total_return_pct": 900})], NOW)
    second = build_position_metrics([_leader("A", [_position()], history_metrics={"win_rate_pct": 0})], NOW)
    assert first == second
