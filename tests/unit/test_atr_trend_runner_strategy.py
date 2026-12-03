"""ATR Trend Runner 决策、仓位、保护与 shadow 边界测试（不触网）。"""

from datetime import datetime, timedelta
from unittest.mock import patch

import numpy as np
import pytest

from strategies.atr_trend_runner_strategy import (
    AtrTrendRunnerStrategy,
    base_risk_quantity,
    evaluate_setup,
    funding_allows,
    next_protection,
    time_exit_reason,
)


def _rows(n=60, direction="long", breakout=True, volume=200.0):
    rows = []
    for index in range(n):
        close = 50.0 + index if direction == "long" else 150.0 - index
        rows.append([index * 900000, close, close + 0.5, close - 0.5,
                     close, 100.0, "0", "0", "1"])
    if breakout:
        last_close = 120.0 if direction == "long" else 80.0
        rows[-1] = [(n - 1) * 900000, rows[-2][4], last_close + 0.2,
                    last_close - 0.2, last_close, volume, "0", "0", "1"]
    return rows


def _trend(direction=0.8, adx=30.0):
    return {"direction": direction, "adx": adx, "adx_strength": 0.5,
            "votes": {"ema": direction, "slope": direction, "structure": direction, "di": direction}}


def test_evaluate_long_and_short_breakout():
    with patch("strategies.atr_trend_runner_strategy.compute_trend_vote", return_value=_trend(0.8)):
        long_setup = evaluate_setup(_rows(direction="long"), _rows(direction="long", breakout=False))
    assert long_setup["accepted"] and long_setup["direction"] == "long"
    assert long_setup["stop_loss"] < long_setup["price"] < long_setup["take_profit"]
    assert abs(long_setup["take_profit"] - long_setup["price"]) == pytest.approx(
        3 * long_setup["risk_distance"])

    with patch("strategies.atr_trend_runner_strategy.compute_trend_vote", return_value=_trend(-0.8)):
        short_setup = evaluate_setup(_rows(direction="short"), _rows(direction="short", breakout=False))
    assert short_setup["accepted"] and short_setup["direction"] == "short"
    assert short_setup["take_profit"] < short_setup["price"] < short_setup["stop_loss"]


@pytest.mark.parametrize("trend,expected", [
    (_trend(0.8, adx=20.0), "adx_below_floor"),
    (_trend(0.2), "regime_direction_weak"),
    (_trend(-0.8), "regime_direction_mismatch"),
])
def test_regime_filters(trend, expected):
    with patch("strategies.atr_trend_runner_strategy.compute_trend_vote", return_value=trend):
        result = evaluate_setup(_rows(), _rows(breakout=False))
    assert result == {"accepted": False, "reason": expected}


def test_volume_unclosed_and_non_finite_are_rejected():
    with patch("strategies.atr_trend_runner_strategy.compute_trend_vote", return_value=_trend()):
        low_volume = evaluate_setup(_rows(volume=100.0), _rows(breakout=False))
        assert low_volume["reason"] == "volume_below_floor"

        unclosed = _rows()
        unclosed[-1][8] = "0"
        assert not evaluate_setup(unclosed, _rows(breakout=False))["accepted"]

        invalid = _rows()
        invalid[-1][4] = np.nan
        assert not evaluate_setup(invalid, _rows(breakout=False))["accepted"]


def test_funding_is_fail_closed_and_rejects_crowded_side():
    assert not funding_allows("long", None)
    assert not funding_allows("short", float("nan"))
    assert not funding_allows("long", 0.0008)
    assert not funding_allows("short", -0.0008)
    assert funding_allows("long", -0.0001)
    assert funding_allows("short", 0.0001)


def test_risk_quantity_uses_stop_margin_cap_and_available_balance():
    # 858×10%×2/100=1.716，保证金帽先于风险预算生效。
    assert base_risk_quantity(858, 100, 98) == pytest.approx(1.716)
    assert base_risk_quantity(858, 100, 98, available_margin=50) == pytest.approx(1.0)
    assert base_risk_quantity(858, 100, 98, available_margin=0) == 0.0
    assert base_risk_quantity(858, 100, 100) == 0.0


def test_long_protection_only_tightens_and_covers_cost_after_one_r():
    position = {"direction": "long", "entry_price": 100.0, "initial_risk": 4.0,
                "stop_loss": 96.0, "highest_price": 100.0, "lowest_price": 100.0}
    protected = next_protection(position, 105.0, 2.0, round_trip_cost_rate=0.0012)
    assert protected["stop_loss"] == pytest.approx(101.0)
    assert protected["stop_loss"] > 100.12  # 覆盖成本
    later = next_protection({**position, **protected}, 104.0, 2.0,
                            round_trip_cost_rate=0.0012)
    assert later["stop_loss"] == protected["stop_loss"]
    higher = next_protection({**position, **protected}, 106.0, 2.0,
                             round_trip_cost_rate=0.0012)
    assert higher["stop_loss"] == pytest.approx(102.0)


def test_short_protection_only_tightens():
    position = {"direction": "short", "entry_price": 100.0, "initial_risk": 4.0,
                "stop_loss": 104.0, "highest_price": 100.0, "lowest_price": 100.0}
    protected = next_protection(position, 95.0, 2.0, round_trip_cost_rate=0.0012)
    assert protected["stop_loss"] == pytest.approx(99.0)
    later = next_protection({**position, **protected}, 96.0, 2.0,
                            round_trip_cost_rate=0.0012)
    assert later["stop_loss"] == protected["stop_loss"]


def test_time_exit_stagnation_and_max_hold():
    now = datetime.now()
    position = {"direction": "long", "entry_price": 100.0, "initial_risk": 2.0,
                "entry_time": now - timedelta(hours=25)}
    assert time_exit_reason(position, 100.5, now) == "stagnation_time"
    assert time_exit_reason(position, 101.5, now) is None
    position["entry_time"] = now - timedelta(hours=97)
    assert time_exit_reason(position, 110.0, now) == "max_hold_time"


class _Redis:
    def __init__(self):
        self.published = []

    def publish_signal(self, payload):
        self.published.append(payload)
        return True


class _Okx:
    def __init__(self, available=50.0):
        self.available = available

    def get_account_info(self):
        return {"totalEq": "858", "details": [{"ccy": "USDT", "eq": "858", "availEq": str(self.available)}]}

    def get_instrument_info(self, symbol):
        return {"instType": "SWAP", "minSz": "1", "ctVal": "0.01"}

    @staticmethod
    def coin_to_contracts(symbol, quantity):
        return quantity / 0.01

    @staticmethod
    def contracts_to_coins(symbol, contracts):
        return contracts * 0.01

    @staticmethod
    def round_quantity_to_lot(symbol, contracts, round_up=False):
        return float(int(contracts))

    @staticmethod
    async def get_positions_async():
        return []


def _config(mode="shadow"):
    return {
        "currencies": {"tier1_symbols": ["BTC"], "tier1_settings": {"leverage_max": 5}},
        "leverage_tiers": {"absolute_max": 10},
        "trading": {"taker_fee_rate": 0.0005},
        "strategies": {"atr_trend_runner": {
            "enabled": True, "mode": mode, "leverage": 2, "risk_per_trade": 0.005,
            "margin_fraction": 0.10, "min_signal_quality": 0.65,
        }},
    }


def test_shadow_entry_exit_never_publishes_real_signal():
    redis = _Redis()
    strategy = AtrTrendRunnerStrategy(_config("shadow"), _Okx(), redis)
    strategy._publish_entry_signal("BTC-USDT-SWAP", "long", 100.0, 1.0, 96.0, 112.0, 0.8)
    assert redis.published == []
    position = strategy._position_state["BTC-USDT-SWAP"]
    assert position["initial_risk"] == 4.0 and position["mode"] == "shadow"
    strategy._publish_exit_signal("BTC-USDT-SWAP", "long", 105.0, 1.0, "test")
    assert redis.published == []
    assert strategy._position_state == {}
    assert strategy._shadow_events[-1]["pnl"] == 5.0


def test_leverage_cap_and_contract_quantity_round_down():
    strategy = AtrTrendRunnerStrategy(_config("live"), _Okx(available=50), _Redis())
    assert strategy._get_leverage("BTC-USDT-SWAP") == 2
    quantity, margin = strategy._risk_quantity("BTC-USDT-SWAP", 100.0, 98.0)
    assert quantity == 1.0 and margin == 50.0

    too_small = AtrTrendRunnerStrategy(_config("live"), _Okx(available=0.01), _Redis())
    assert too_small._risk_quantity("BTC-USDT-SWAP", 100.0, 98.0) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_shadow_virtual_position_is_not_cleared_by_exchange_sync():
    strategy = AtrTrendRunnerStrategy(_config("shadow"), _Okx(), _Redis())
    strategy._publish_entry_signal("BTC-USDT-SWAP", "short", 100.0, 1.0, 104.0, 88.0, 0.8)
    await strategy._sync_positions_with_exchange()
    assert strategy._position_state["BTC-USDT-SWAP"]["mode"] == "shadow"


def test_live_base_publish_still_records_protection_state():
    redis = _Redis()
    strategy = AtrTrendRunnerStrategy(_config("live"), _Okx(), redis)
    strategy._publish_entry_signal("BTC-USDT-SWAP", "long", 100.0, 1.0, 96.0, 112.0, 0.8)
    assert len(redis.published) == 1
    assert strategy._position_state["BTC-USDT-SWAP"]["initial_risk"] == 4.0


def test_replay_uses_next_open_and_conservative_gap_stop():
    from backtest.atr_trend_runner_replay import AtrTrendRunnerReplay

    config = _config("shadow")
    config["execution"] = {"taker_fee": 0.0005, "backtest_slippage_rate": 0.0005,
                           "funding_rate": 0.0001, "funding_interval_hours": 8}
    replay = AtrTrendRunnerReplay(config)
    setup = {"accepted": True, "direction": "long", "price": 100.0, "stop_loss": 96.0,
             "take_profit": 112.0, "confidence": 0.8, "symbol": "BTC-USDT-SWAP"}
    candle = {"timestamp": datetime.now(), "open": 102.0, "high": 103.0,
              "low": 101.0, "close": 102.0, "volume": 100.0}
    position = replay._open_position(setup, candle, 858.0)
    assert position["entry_price"] == pytest.approx(102.051)  # 下一根开盘 + 不利滑点
    gap = {"open": 95.0, "high": 101.0, "low": 94.0, "close": 96.0}
    assert replay._exit_order(position, gap) == (95.0, "stop_gap")


def test_replay_trade_net_reconciles_with_cash_change():
    from backtest.atr_trend_runner_replay import AtrTrendRunnerReplay

    config = _config("shadow")
    config["execution"] = {"taker_fee": 0.0005, "backtest_slippage_rate": 0.0,
                           "funding_rate": 0.0, "funding_interval_hours": 8}
    replay = AtrTrendRunnerReplay(config)
    now = datetime.now()
    setup = {"accepted": True, "direction": "long", "price": 100.0, "stop_loss": 96.0,
             "take_profit": 112.0, "confidence": 0.8, "symbol": "BTC-USDT-SWAP"}
    position = replay._open_position(setup, {"timestamp": now, "open": 100.0}, 858.0)
    trades = []
    cash_change = replay._close_position(
        position, {"timestamp": now + timedelta(hours=1)}, 110.0, "take_profit", trades)
    assert trades[0]["net_pnl"] == pytest.approx(cash_change - position["entry_fee"])

