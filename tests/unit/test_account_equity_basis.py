"""权益口径（方案B）回归测试：总权益 = USDT 权益 + 现货持仓 eqUsd，保证金占用仍只取 USDT。"""

import pytest

from core.okx_client import OKXClient


def _parse(raw):
    client = object.__new__(OKXClient)
    return client._parse_account_info(raw)


def test_spot_holdings_are_included_in_total_equity():
    raw = {
        "totalEq": "91.07",
        "details": [
            {"ccy": "USDT", "eq": "52.26", "availBal": "52.26", "availEq": "52.26",
             "frozenBal": "0", "upl": "0", "eqUsd": "52.26"},
            {"ccy": "HUMA", "eq": "2726.2", "eqUsd": "21.23"},
            {"ccy": "ETH", "eq": "0.0086", "eqUsd": "17.63"},
        ],
    }
    info = _parse(raw)

    assert info is not None
    assert info.total_equity == pytest.approx(91.12)
    assert info.available_balance == pytest.approx(52.26)
    assert info.used_margin == pytest.approx(0.0)
    assert info.margin_rate == pytest.approx(0.0)


def test_usdt_only_account_keeps_previous_semantics():
    raw = {
        "totalEq": "200.0",
        "details": [
            {"ccy": "USDT", "eq": "200.0", "availBal": "150.0", "availEq": "150.0",
             "frozenBal": "0", "upl": "0", "eqUsd": "200.0"},
        ],
    }
    info = _parse(raw)

    assert info.total_equity == pytest.approx(200.0)
    assert info.used_margin == pytest.approx(50.0)
    assert info.margin_rate == pytest.approx(0.25)


def test_margin_not_inflated_by_spot_equity():
    """现货市值不得被算成已用保证金（否则保证金率虚高触发误熔断）。"""
    raw = {
        "totalEq": "100.0",
        "details": [
            {"ccy": "USDT", "eq": "60.0", "availBal": "60.0", "availEq": "60.0",
             "frozenBal": "0", "upl": "0", "eqUsd": "60.0"},
            {"ccy": "BTC", "eq": "0.0005", "eqUsd": "40.0"},
        ],
    }
    info = _parse(raw)

    assert info.total_equity == pytest.approx(100.0)
    assert info.used_margin == pytest.approx(0.0)
    assert info.margin_rate == pytest.approx(0.0)


def test_missing_details_falls_back_to_total_eq():
    info = _parse({"totalEq": "88.5"})

    assert info is not None
    assert info.total_equity == pytest.approx(88.5)


def test_invalid_spot_equity_is_ignored():
    raw = {
        "totalEq": "10.0",
        "details": [
            {"ccy": "USDT", "eq": "10.0", "availBal": "10.0", "availEq": "10.0"},
            {"ccy": "BAD", "eq": "1", "eqUsd": "not-a-number"},
        ],
    }
    info = _parse(raw)

    assert info.total_equity == pytest.approx(10.0)
