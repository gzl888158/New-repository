"""Tests for backtest/backtest_engine.py — historical backtesting engine."""
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from backtest.backtest_engine import BacktestEngine, BacktestTrade, BacktestResult


class TestBacktestTrade:
    """Test BacktestTrade dataclass."""

    def test_trade_creation(self):
        trade = BacktestTrade(
            timestamp=datetime.now(),
            symbol="BTC-USDT",
            strategy="grid",
            direction="long",
            entry_price=50000.0,
            quantity=0.1,
        )
        assert trade.symbol == "BTC-USDT"
        assert trade.direction == "long"
        assert trade.status == "open"
        assert trade.pnl == 0

    def test_trade_with_exit(self):
        trade = BacktestTrade(
            timestamp=datetime.now(),
            symbol="BTC-USDT",
            strategy="grid",
            direction="long",
            entry_price=50000.0,
            quantity=0.1,
            exit_price=51000.0,
            pnl=100.0,
            pnl_percent=0.02,
            status="closed",
        )
        assert trade.exit_price == 51000.0
        assert trade.pnl == 100.0
        assert trade.status == "closed"


class TestBacktestResult:
    """Test BacktestResult dataclass and summary calculation."""

    def test_result_creation(self):
        result = BacktestResult(
            symbol="BTC-USDT",
            strategy="grid",
            start_time=datetime.now() - timedelta(days=30),
            end_time=datetime.now(),
            initial_capital=10000.0,
            final_equity=11000.0,
        )
        assert result.symbol == "BTC-USDT"
        assert result.initial_capital == 10000.0
        assert result.final_equity == 11000.0

    def test_summary_no_trades(self):
        result = BacktestResult(
            symbol="BTC-USDT",
            strategy="grid",
            start_time=datetime.now() - timedelta(days=30),
            end_time=datetime.now(),
            initial_capital=10000.0,
            final_equity=10000.0,
            trades=[],
        )
        summary = result.summary()
        assert "error" in summary
        assert "No closed trades" in summary["error"]

    def test_summary_with_trades(self):
        trades = [
            BacktestTrade(
                timestamp=datetime.now() - timedelta(days=10),
                symbol="BTC-USDT",
                strategy="grid",
                direction="long",
                entry_price=50000.0,
                quantity=0.1,
                exit_price=51000.0,
                pnl=100.0,
                pnl_percent=0.02,
                fee=5.0,
                hold_time_seconds=3600,
                status="closed",
            ),
            BacktestTrade(
                timestamp=datetime.now() - timedelta(days=5),
                symbol="BTC-USDT",
                strategy="grid",
                direction="long",
                entry_price=51000.0,
                quantity=0.1,
                exit_price=50500.0,
                pnl=-50.0,
                pnl_percent=-0.01,
                fee=5.0,
                hold_time_seconds=1800,
                status="closed",
            ),
        ]
        result = BacktestResult(
            symbol="BTC-USDT",
            strategy="grid",
            start_time=datetime.now() - timedelta(days=30),
            end_time=datetime.now(),
            initial_capital=10000.0,
            final_equity=10050.0,
            trades=trades,
        )
        summary = result.summary()
        
        # Check that summary contains expected keys
        assert "total_trades" in summary or "num_trades" in summary
        assert summary.get("total_pnl") == 50.0 or summary.get("net_pnl") == 50.0

    def test_summary_all_wins(self):
        trades = [
            BacktestTrade(
                timestamp=datetime.now(),
                symbol="BTC-USDT",
                strategy="grid",
                direction="long",
                entry_price=50000.0,
                quantity=0.1,
                exit_price=51000.0,
                pnl=100.0,
                status="closed",
            ),
            BacktestTrade(
                timestamp=datetime.now(),
                symbol="BTC-USDT",
                strategy="grid",
                direction="long",
                entry_price=51000.0,
                quantity=0.1,
                exit_price=52000.0,
                pnl=100.0,
                status="closed",
            ),
        ]
        result = BacktestResult(
            symbol="BTC-USDT",
            strategy="grid",
            start_time=datetime.now() - timedelta(days=30),
            end_time=datetime.now(),
            initial_capital=10000.0,
            final_equity=10200.0,
            trades=trades,
        )
        summary = result.summary()
        
        # All wins - profit_factor should be None (no losses)
        assert summary.get("profit_factor") is None

    def test_calc_equity_curve(self):
        trades = [
            BacktestTrade(
                timestamp=datetime.now(),
                symbol="BTC-USDT",
                strategy="grid",
                direction="long",
                entry_price=50000.0,
                quantity=0.1,
                pnl=100.0,
                status="closed",
            ),
            BacktestTrade(
                timestamp=datetime.now(),
                symbol="BTC-USDT",
                strategy="grid",
                direction="long",
                entry_price=51000.0,
                quantity=0.1,
                pnl=-50.0,
                status="closed",
            ),
        ]
        result = BacktestResult(
            symbol="BTC-USDT",
            strategy="grid",
            start_time=datetime.now() - timedelta(days=30),
            end_time=datetime.now(),
            initial_capital=10000.0,
            final_equity=10050.0,
            trades=trades,
        )
        equity_curve = result._calc_equity_curve()
        
        assert len(equity_curve) == 3  # initial + 2 trades
        assert equity_curve[0] == 10000.0
        assert equity_curve[1] == 10100.0
        assert equity_curve[2] == 10050.0


class TestBacktestEngine:
    """Test BacktestEngine initialization and indicator calculations."""

    def test_engine_creation(self):
        config = {"backtest": {"initial_capital": 10000.0}}
        engine = BacktestEngine(config)
        assert engine.config == config

    def test_calc_rsi_series(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        # Create price series with clear uptrend
        closes = [100.0 + i for i in range(20)]
        rsi_series = engine._calc_rsi_series(closes, period=14)
        
        assert len(rsi_series) == len(closes)
        # RSI should be high for uptrend (>50)
        assert rsi_series[-1] > 50

    def test_calc_ema(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        values = [10.0, 11.0, 12.0, 13.0, 14.0]
        ema = engine._calc_ema(values, period=3)
        
        assert len(ema) == len(values)
        # EMA should be close to recent values
        assert ema[-1] > 12.0

    def test_calc_momentum_series(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        closes = [100.0, 102.0, 104.0, 106.0, 108.0, 110.0]
        momentum = engine._calc_momentum_series(closes, periods=3)
        
        assert len(momentum) == len(closes)
        # Momentum should be positive for uptrend
        assert momentum[-1] > 0

    def test_calc_macd_histogram_series(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        closes = [100.0 + i for i in range(30)]
        macd_hist = engine._calc_macd_histogram_series(closes, fast=12, slow=26, signal=9)
        
        assert len(macd_hist) == len(closes)

    def test_calc_bb_position_series(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        closes = [100.0 + i * 0.5 for i in range(30)]
        bb_pos = engine._calc_bb_position_series(closes, period=20, num_std=2.0)
        
        assert len(bb_pos) == len(closes)
        # BB position should be between 0 and 1 for prices within bands
        for pos in bb_pos:
            if pos is not None:
                assert 0 <= pos <= 1.5  # Allow some overflow

    def test_calc_atr_ratio_series(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        candles = [
            {"open": 100.0, "high": 105.0, "low": 95.0, "close": 102.0, "volume": 1000.0}
            for _ in range(20)
        ]
        atr_ratio = engine._calc_atr_ratio_series(candles, period=14)
        
        assert len(atr_ratio) == len(candles)
        # ATR ratio should be positive
        for ratio in atr_ratio:
            if ratio is not None:
                assert ratio > 0


class TestBacktestEngineSignalQuality:
    """Test signal quality assessment methods."""

    def test_scalping_signal_quality(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        indicators = {
            "rsi": 30.0,  # Oversold
            "ema_fast": 100.0,
            "ema_slow": 95.0,
            "adx": 25.0,  # Strong trend
            "volume_delta": 100.0,
        }
        market_state = {"state": "uptrend", "volatility": "normal", "volume_ratio": 1.0}
        quality = engine._scalping_signal_quality(indicators, market_state, direction="long")
        
        assert 0 <= quality <= 1.0

    def test_scalping_market_state(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        volumes = [1000.0] * 10
        # Trending up market
        state = engine._scalping_market_state(
            ema_fast=105.0,
            ema_slow=100.0,
            adx=30.0,
            atr_ratio=0.02,
            volumes=volumes,
            i=9,
        )
        
        assert isinstance(state, dict)
        assert "state" in state


class TestBacktestEngineTradeManagement:
    """Test trade opening and closing logic."""

    def test_close_trade_profit(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        trade = BacktestTrade(
            timestamp=datetime.now() - timedelta(hours=1),
            symbol="BTC-USDT",
            strategy="grid",
            direction="long",
            entry_price=50000.0,
            quantity=0.1,
            leverage=10,
        )
        
        engine._close_trade(trade, exit_price=51000.0, exit_time=datetime.now(), reason="take_profit")
        
        assert trade.status == "closed"
        # Exit price may be adjusted for slippage
        assert trade.exit_price > 0
        assert trade.pnl > 0
        assert trade.exit_reason == "take_profit"

    def test_close_trade_loss(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        trade = BacktestTrade(
            timestamp=datetime.now() - timedelta(hours=1),
            symbol="BTC-USDT",
            strategy="grid",
            direction="long",
            entry_price=50000.0,
            quantity=0.1,
            leverage=10,
        )
        
        engine._close_trade(trade, exit_price=49000.0, exit_time=datetime.now(), reason="stop_loss")
        
        assert trade.status == "closed"
        # Exit price may be adjusted for slippage
        assert trade.exit_price > 0
        assert trade.pnl < 0
        assert trade.exit_reason == "stop_loss"

    def test_close_trade_short_profit(self):
        config = {"backtest": {}}
        engine = BacktestEngine(config)
        
        trade = BacktestTrade(
            timestamp=datetime.now() - timedelta(hours=1),
            symbol="BTC-USDT",
            strategy="grid",
            direction="short",
            entry_price=50000.0,
            quantity=0.1,
            leverage=10,
        )
        
        engine._close_trade(trade, exit_price=49000.0, exit_time=datetime.now(), reason="take_profit")
        
        assert trade.status == "closed"
        assert trade.pnl > 0  # Short profits when price goes down
