"""Unit tests for cross-strategy correlation check in PreTradeRiskChecker (Task #283)

Tests verify that:
1. CorrelationRiskControl.can_open_position() blocks trades that would create excessive correlated exposure
2. PreTradeRiskChecker integrates correlation check into L1 pre-trade validation
3. Correlation check only applies to open signals, not close signals
"""
import pytest
from unittest.mock import Mock, MagicMock
from core.risk_gate import PreTradeRiskChecker, RiskLayer, RiskAction


class TestCorrelationRiskPreTrade:
    """Test correlation risk check in pre-trade validation"""

    def test_correlation_check_allows_low_correlation_trade(self):
        """Low correlation should allow trade"""
        checker = PreTradeRiskChecker()
        
        # Mock correlation risk control that allows the trade
        mock_corr = Mock()
        mock_corr.can_open_position.return_value = (True, "")
        checker.set_correlation_risk_control(mock_corr)
        
        # Update account state
        checker.update_account(
            equity=1000.0,
            available_margin=500.0,
            daily_pnl=0.0,
            daily_start_equity=1000.0
        )
        
        signal = {
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "quantity": 0.01,
            "price": 50000.0,
            "leverage": 5,
            "strategy_name": "trend",
        }
        
        result = checker.check(signal)
        assert result.passed is True
        assert result.layer == RiskLayer.L1_PRE_TRADE
        
        # Verify correlation check was called
        mock_corr.can_open_position.assert_called_once()

    def test_correlation_check_blocks_high_correlation_trade(self):
        """High correlation concentration should block trade"""
        checker = PreTradeRiskChecker()
        
        # Mock correlation risk control that rejects the trade
        mock_corr = Mock()
        mock_corr.can_open_position.return_value = (
            False,
            "相关性集中度超限: 新开仓后 65.00% > 50.00%"
        )
        checker.set_correlation_risk_control(mock_corr)
        
        checker.update_account(
            equity=1000.0,
            available_margin=500.0,
            daily_pnl=0.0,
            daily_start_equity=1000.0
        )
        
        signal = {
            "symbol": "ETH-USDT-SWAP",
            "side": "long",
            "quantity": 0.1,
            "price": 3000.0,
            "leverage": 5,
            "strategy_name": "grid",
        }
        
        result = checker.check(signal)
        assert result.passed is False
        assert result.action == RiskAction.REJECT
        assert "相关性集中度超限" in result.reason
        
        # Verify correlation check was called with correct parameters
        mock_corr.can_open_position.assert_called_once_with("ETH-USDT-SWAP", "long", 60.0)

    def test_correlation_check_skipped_for_close_signals(self):
        """Close signals should skip correlation check"""
        checker = PreTradeRiskChecker()
        
        mock_corr = Mock()
        checker.set_correlation_risk_control(mock_corr)
        
        checker.update_account(
            equity=1000.0,
            available_margin=500.0,
            daily_pnl=0.0,
            daily_start_equity=1000.0
        )
        
        # Close signal with reduce_only flag
        signal = {
            "symbol": "BTC-USDT-SWAP",
            "side": "sell",
            "quantity": 0.01,
            "price": 50000.0,
            "leverage": 5,
            "reduce_only": True,
        }
        
        result = checker.check(signal)
        # Should pass other checks (equity, margin, etc.)
        # Correlation check should be skipped
        assert result.passed is True
        
        # Verify correlation check was NOT called
        mock_corr.can_open_position.assert_not_called()

    def test_correlation_check_handles_missing_control_gracefully(self):
        """Missing correlation control should not block trades"""
        checker = PreTradeRiskChecker()
        # Don't set correlation_risk_control
        
        checker.update_account(
            equity=1000.0,
            available_margin=500.0,
            daily_pnl=0.0,
            daily_start_equity=1000.0
        )
        
        signal = {
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "quantity": 0.01,
            "price": 50000.0,
            "leverage": 5,
            "strategy_name": "trend",
        }
        
        # Should not raise exception
        result = checker.check(signal)
        assert result.passed is True

    def test_correlation_check_normalizes_direction(self):
        """Direction normalization should work for various input formats"""
        checker = PreTradeRiskChecker()
        
        mock_corr = Mock()
        mock_corr.can_open_position.return_value = (True, "")
        checker.set_correlation_risk_control(mock_corr)
        
        checker.update_account(
            equity=1000.0,
            available_margin=500.0,
            daily_pnl=0.0,
            daily_start_equity=1000.0
        )
        
        # Test with "buy" direction (should normalize to "long")
        signal = {
            "symbol": "BTC-USDT-SWAP",
            "direction": "buy",  # Using 'direction' instead of 'side'
            "quantity": 0.01,
            "price": 50000.0,
            "leverage": 5,
            "strategy_name": "scalping",
        }
        
        result = checker.check(signal)
        assert result.passed is True
        
        # Verify direction was normalized to "long"
        call_args = mock_corr.can_open_position.call_args
        assert call_args[0][1] == "long"  # Second positional arg is the side


class TestRiskGateFailClosedDefaults:
    """#P0：配置缺失时不得回退到比 config 更宽松的兜底值（此前 2000/20/0.04）。"""

    def test_empty_config_uses_conservative_defaults(self):
        checker = PreTradeRiskChecker({})
        assert checker._max_single_order_usd == 100.0
        assert checker._max_total_leverage == 5.0
        assert checker._daily_max_loss == 0.03
        assert checker._max_symbol_position_ratio == 0.25


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
