"""P0-1 成本同源测试：CostModel 双键解析 / 默认值 / 回测引擎接线同源。"""
from backtest.backtest_engine import BacktestEngine
from execution.cost_model import (CostModel, DEFAULT_MAKER_FEE, DEFAULT_SLIPPAGE_PCT,
                                  DEFAULT_TAKER_FEE)


class TestCostModelParsing:
    def test_defaults_when_empty_config(self):
        c = CostModel.from_config(None)
        assert c.taker_fee == DEFAULT_TAKER_FEE and c.maker_fee == DEFAULT_MAKER_FEE
        assert c.funding_interval_hours == 8 and c.slippage_pct == DEFAULT_SLIPPAGE_PCT

    def test_execution_keys_take_priority(self):
        cfg = {"execution": {"taker_fee": 0.001}, "trading": {"taker_fee_rate": 0.009}}
        assert CostModel.from_config(cfg).taker_fee == 0.001  # execution.* 优先

    def test_trading_keys_fallback(self):
        cfg = {"trading": {"taker_fee_rate": 0.0007, "maker_fee_rate": 0.0001,
                           "max_slippage_pct": 0.002}}
        c = CostModel.from_config(cfg)
        assert c.taker_fee == 0.0007 and c.maker_fee == 0.0001 and c.slippage_pct == 0.002

    def test_invalid_value_falls_back(self):
        cfg = {"execution": {"taker_fee": "bad"}}
        assert CostModel.from_config(cfg).taker_fee == DEFAULT_TAKER_FEE

    def test_round_trip_and_funding_cost(self):
        c = CostModel(taker_fee=0.0005, funding_rate=0.0001)
        assert c.round_trip_fee == 0.001
        assert c.funding_cost(10000, hold_hours=25) == 10000 * 0.0001 * 3  # 25h = 3 期
        assert c.funding_cost(10000, hold_hours=7) == 0.0  # 不足一期


class TestBacktestEngineSameSource:
    def test_engine_uses_cost_model(self):
        cfg = {"execution": {"taker_fee": 0.0006, "maker_fee": 0.0003,
                             "funding_rate": 0.0002, "backtest_slippage_rate": 0.001}}
        eng = BacktestEngine(cfg)
        c = CostModel.from_config(cfg)
        assert eng.taker_fee == c.taker_fee and eng.maker_fee == c.maker_fee
        assert eng.funding_rate == c.funding_rate and eng.slippage_rate == c.slippage_pct

    def test_engine_defaults_match_model(self):
        eng = BacktestEngine({})
        c = CostModel.from_config({})
        assert (eng.taker_fee, eng.maker_fee, eng.funding_rate, eng.slippage_rate) == \
               (c.taker_fee, c.maker_fee, c.funding_rate, c.slippage_pct)
