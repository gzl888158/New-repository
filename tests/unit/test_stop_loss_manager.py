"""Tests for core/stop_loss_manager.py — unified stop loss management system."""
import sqlite3
import tempfile
import time
from datetime import datetime
from unittest.mock import MagicMock, Mock, patch

import pytest

from core.stop_loss_manager import StopLossManager, StopLossEvent


def _make_slm(config=None, db_path=None):
    """Create StopLossManager with mocked dependencies."""
    if db_path is None:
        db_path = tempfile.mktemp(suffix=".db")
    
    cfg = config or {
        "trading": {
            "max_stop_loss_pct": 0.05,
            "trailing_activation_threshold": 0.015,
            "trailing_min_distance": 0.005,
            "force_stop_loss_execution": True,
            "stop_loss_slippage_buffer": 0.001,
        },
        "sqlite": {"db_path": db_path},
    }
    
    okx_client = Mock()
    redis_cache = Mock()
    trade_journal = Mock()
    order_executor = Mock()
    
    slm = StopLossManager(cfg, okx_client, redis_cache, trade_journal, order_executor)
    return slm, db_path


class TestStopLossEvent:
    """Test StopLossEvent dataclass."""

    def test_event_creation(self):
        event = StopLossEvent(
            symbol="BTC-USDT",
            strategy_name="grid",
            trigger_type="hard_stop",
            entry_price=50000.0,
            trigger_price=47500.0,
            exit_price=47400.0,
            quantity=0.1,
            pnl=-260.0,
            pnl_percent=-0.052,
            exit_reason="Stop loss triggered",
            timestamp=datetime.now(),
        )
        assert event.symbol == "BTC-USDT"
        assert event.trigger_type == "hard_stop"
        assert event.pnl < 0


class TestStopLossManagerInit:
    """Test StopLossManager initialization."""

    def test_init_with_valid_config(self):
        slm, db_path = _make_slm()
        assert slm._max_stop_loss_pct == 0.05
        assert slm._trailing_activation_threshold == 0.015
        assert slm._force_execution_enabled is True
        assert len(slm._stop_loss_events) == 0

    def test_init_invalid_max_stop_loss_nan(self):
        config = {
            "trading": {"max_stop_loss_pct": float("nan")},
            "sqlite": {"db_path": tempfile.mktemp(suffix=".db")},
        }
        slm, _ = _make_slm(config)
        assert slm._max_stop_loss_pct == 0.05  # falls back to default

    def test_init_invalid_max_stop_loss_negative(self):
        config = {
            "trading": {"max_stop_loss_pct": -0.1},
            "sqlite": {"db_path": tempfile.mktemp(suffix=".db")},
        }
        slm, _ = _make_slm(config)
        assert slm._max_stop_loss_pct == 0.05  # falls back to default

    def test_init_invalid_max_stop_loss_too_large(self):
        config = {
            "trading": {"max_stop_loss_pct": 1.5},
            "sqlite": {"db_path": tempfile.mktemp(suffix=".db")},
        }
        slm, _ = _make_slm(config)
        assert slm._max_stop_loss_pct == 0.05  # falls back to default

    def test_init_invalid_max_stop_loss_string(self):
        config = {
            "trading": {"max_stop_loss_pct": "invalid"},
            "sqlite": {"db_path": tempfile.mktemp(suffix=".db")},
        }
        slm, _ = _make_slm(config)
        assert slm._max_stop_loss_pct == 0.05  # falls back to default


class TestStopLossManagerCallbacks:
    """Test callback registration."""

    def test_register_strategy_callback(self):
        slm, _ = _make_slm()
        callback = Mock()
        slm.register_strategy_callback("grid", callback)
        assert "grid" in slm._strategy_callbacks
        assert slm._strategy_callbacks["grid"] == callback

    def test_set_alert_callback(self):
        slm, _ = _make_slm()
        callback = Mock()
        slm.set_alert_callback(callback)
        assert slm._alert_callback == callback

    def test_set_alert_callback_flushes_buffer(self):
        slm, _ = _make_slm()
        slm._buffered_alerts = [
            {
                "alert_type": "Test",
                "message": "Test message",
                "severity": "HIGH",
                "symbol": "BTC-USDT",
                "metadata": {},
            },
        ]
        callback = Mock()
        slm.set_alert_callback(callback)
        
        callback.assert_called_once()
        assert len(slm._buffered_alerts) == 0


class TestCalculateStopLoss:
    """Test stop loss price calculation."""

    def test_calculate_hard_stop_long(self):
        slm, _ = _make_slm()
        result = slm.calculate_stop_loss(
            symbol="BTC-USDT",
            entry_price=50000.0,
            direction="long",
            atr=1000.0,
        )
        
        assert result is not None
        assert "hard_stop" in result
        assert result["hard_stop"] < 50000.0
        assert result["hard_stop"] >= 50000 * (1 - 0.05)

    def test_calculate_hard_stop_short(self):
        slm, _ = _make_slm()
        result = slm.calculate_stop_loss(
            symbol="BTC-USDT",
            entry_price=50000.0,
            direction="short",
            atr=1000.0,
        )
        
        assert result is not None
        assert "hard_stop" in result
        assert result["hard_stop"] > 50000.0
        assert result["hard_stop"] <= 50000 * (1 + 0.05)

    def test_calculate_atr_stop_long(self):
        slm, _ = _make_slm()
        result = slm.calculate_stop_loss(
            symbol="BTC-USDT",
            entry_price=50000.0,
            direction="long",
            atr=1000.0,
        )
        
        assert result is not None
        assert "atr_stop" in result
        # ATR stop should be calculated
        assert result["atr_stop"] > 0

    def test_calculate_invalid_entry_price(self):
        slm, _ = _make_slm()
        result = slm.calculate_stop_loss(
            symbol="BTC-USDT",
            entry_price=float("nan"),
            direction="long",
        )
        
        # Invalid entry price should return zeros
        assert result["hard_stop"] == 0.0
        assert result["final_stop"] == 0.0


class TestUpdateTrailingStop:
    """Test trailing stop update logic."""

    def test_update_trailing_stop_activation(self):
        slm, _ = _make_slm()
        slm._trailing_activation_threshold = 0.015
        
        # Position with 2% profit (above 1.5% activation)
        result = slm.update_trailing_stop(
            symbol="BTC-USDT",
            entry_price=50000.0,
            current_price=51000.0,  # 2% profit
            direction="long",
            current_stop=47500.0,
        )
        
        assert result is not None
        assert result > 47500.0  # stop should move up

    def test_update_trailing_stop_below_activation(self):
        slm, _ = _make_slm()
        slm._trailing_activation_threshold = 0.015
        
        # Position with 1% profit (below 1.5% activation)
        result = slm.update_trailing_stop(
            symbol="BTC-USDT",
            entry_price=50000.0,
            current_price=50500.0,  # 1% profit
            direction="long",
            current_stop=47500.0,
        )
        
        # Below activation, stop should not change
        assert result is None

    def test_update_trailing_stop_min_distance(self):
        slm, _ = _make_slm()
        slm._trailing_min_distance = 0.005
        
        result = slm.update_trailing_stop(
            symbol="BTC-USDT",
            entry_price=50000.0,
            current_price=51000.0,
            direction="long",
            current_stop=50900.0,  # already very close
        )
        
        # New stop should respect min distance
        if result:
            assert result <= 51000 * (1 - 0.005)


class TestPendingStopLosses:
    """Test pending stop loss management."""

    def test_get_pending_stop_losses_empty(self):
        slm, _ = _make_slm()
        result = slm.get_pending_stop_losses()
        assert result == []

    def test_pending_stop_loss_persistence(self):
        slm, db_path = _make_slm()
        
        # Add a pending stop loss
        position_key = "BTC-USDT:grid"
        slm._pending_stop_losses[position_key] = {
            "symbol": "BTC-USDT",
            "strategy_name": "grid",
            "stop_price": 47500.0,
            "direction": "long",
        }
        slm._persist_pending_stop_loss(position_key, slm._pending_stop_losses[position_key])
        
        # Create new instance and verify it loads
        slm2, _ = _make_slm(db_path=db_path)
        pending = slm2.get_pending_stop_losses()
        assert len(pending) == 1
        assert pending[0]["symbol"] == "BTC-USDT"


class TestStopLossStatistics:
    """Test stop loss statistics calculation."""

    def test_get_statistics_empty(self):
        slm, _ = _make_slm()
        stats = slm.get_stop_loss_statistics()
        
        assert "total_count" in stats
        assert stats["total_count"] == 0

    def test_get_statistics_with_events(self):
        slm, _ = _make_slm()
        
        # Add some stop loss events to database
        for i in range(5):
            slm.record_stop_loss_audit(
                symbol="BTC-USDT",
                strategy_name="grid",
                trigger_type="hard_stop",
                entry_price=50000.0,
                trigger_price=47500.0,
                exit_price=47400.0,
                quantity=0.1,
                pnl=-100.0 * (i + 1),
                pnl_percent=-0.02 * (i + 1),
                exit_reason="Stop loss",
            )
        
        stats = slm.get_stop_loss_statistics()
        assert stats["total_count"] == 5

    def test_get_statistics_by_strategy(self):
        slm, _ = _make_slm()
        
        # Add events for different strategies
        slm.record_stop_loss_audit(
            symbol="BTC-USDT",
            strategy_name="grid",
            trigger_type="hard_stop",
            entry_price=50000.0,
            trigger_price=47500.0,
            exit_price=47400.0,
            quantity=0.1,
            pnl=-100.0,
            pnl_percent=-0.02,
            exit_reason="Stop loss",
        )
        slm.record_stop_loss_audit(
            symbol="ETH-USDT",
            strategy_name="trend",
            trigger_type="hard_stop",
            entry_price=3000.0,
            trigger_price=2850.0,
            exit_price=2840.0,
            quantity=1.0,
            pnl=-100.0,
            pnl_percent=-0.02,
            exit_reason="Stop loss",
        )
        slm.record_stop_loss_audit(
            symbol="SOL-USDT",
            strategy_name="grid",
            trigger_type="trailing_stop",
            entry_price=100.0,
            trigger_price=95.0,
            exit_price=94.5,
            quantity=10.0,
            pnl=-50.0,
            pnl_percent=-0.05,
            exit_reason="Trailing stop",
        )
        
        stats = slm.get_stop_loss_statistics(strategy_name="grid")
        assert stats["total_count"] >= 2  # At least 2 grid strategy stops


class TestStopLossAudit:
    """Test stop loss audit logging."""

    def test_save_audit_event(self):
        slm, db_path = _make_slm()
        
        event = StopLossEvent(
            symbol="BTC-USDT",
            strategy_name="grid",
            trigger_type="hard_stop",
            entry_price=50000.0,
            trigger_price=47500.0,
            exit_price=47400.0,
            quantity=0.1,
            pnl=-100.0,
            pnl_percent=-0.02,
            exit_reason="Stop loss triggered",
            timestamp=datetime.now(),
        )
        
        slm._save_stop_loss_audit(event)
        
        # Verify it's in the database
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT * FROM stop_loss_audit").fetchall()
        conn.close()
        
        assert len(rows) == 1
        assert rows[0][1] == "BTC-USDT"  # symbol

    def test_record_audit_with_latency(self):
        slm, db_path = _make_slm()
        
        slm.record_stop_loss_audit(
            symbol="ETH-USDT",
            strategy_name="trend",
            trigger_type="trailing_stop",
            entry_price=3000.0,
            trigger_price=2850.0,
            exit_price=2840.0,
            quantity=1.0,
            pnl=-160.0,
            pnl_percent=-0.053,
            exit_reason="Trailing stop",
            execution_latency_ms=150.0,
            slippage_pct=0.003,
        )
        
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT * FROM stop_loss_audit").fetchall()
        conn.close()
        
        assert len(rows) == 1
        assert rows[0][12] == 150.0  # execution_latency_ms
        assert rows[0][13] == 0.003  # slippage_pct


class TestEmitAlert:
    """Test alert emission with buffering."""

    def test_emit_alert_without_callback(self):
        slm, _ = _make_slm()
        slm._alert_callback = None
        
        slm._emit_alert("TEST_ALERT", "Test message", severity="HIGH")
        
        assert len(slm._buffered_alerts) == 1
        assert slm._buffered_alerts[0]["alert_type"] == "TEST_ALERT"

    def test_emit_alert_with_callback(self):
        slm, _ = _make_slm()
        callback = Mock()
        slm._alert_callback = callback
        
        slm._emit_alert("TEST_ALERT", "Test message", severity="HIGH")
        
        callback.assert_called_once()
        assert len(slm._buffered_alerts) == 0
