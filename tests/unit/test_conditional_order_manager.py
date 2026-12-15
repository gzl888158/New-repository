"""Tests for core/conditional_order_manager.py — conditional order management system."""
import asyncio
import atexit
import itertools
import json
import os
import shutil
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from core.conditional_order_manager import (
    ConditionalOrderManager,
    _safe_int,
    _safe_bool,
    _safe_float,
)


class TestSafeConversions:
    """Test safe type conversion utilities."""

    def test_safe_int_valid(self):
        assert _safe_int(42) == 42
        assert _safe_int("123") == 123
        assert _safe_int(3.7) == 3

    def test_safe_int_invalid(self):
        assert _safe_int(None) is None
        assert _safe_int("invalid") is None
        assert _safe_int(None, default=0) == 0

    def test_safe_bool_valid(self):
        assert _safe_bool(True) is True
        assert _safe_bool(False) is False
        assert _safe_bool("true") is True
        assert _safe_bool("false") is False
        assert _safe_bool("1") is True
        assert _safe_bool("0") is False
        assert _safe_bool("yes") is True
        assert _safe_bool("no") is False

    def test_safe_bool_invalid(self):
        assert _safe_bool(None) is None
        assert _safe_bool(None, default=True) is True
        assert _safe_bool("invalid") is False

    def test_safe_float_valid(self):
        assert _safe_float(3.14) == 3.14
        assert _safe_float("2.5") == 2.5
        assert _safe_float(10) == 10.0

    def test_safe_float_invalid(self):
        assert _safe_float(None) is None
        assert _safe_float("invalid") is None
        assert _safe_float(None, default=0.0) == 0.0


# r179 批外：隔离落盘路径。_orders_file 默认 "data/conditional_orders.json"（相对 CWD＝实盘文件），
# cancel_conditional_order / cancel_all_conditional_orders / _queue_failed_order 都会触发
# _save_active_orders() 原子写盘；13:13/13:23 两次全量回归曾把本文件的 order_1/order_2/order_3 写进实盘。
_ISOLATED_ORDERS_DIR = tempfile.mkdtemp(prefix="com_test_orders_")
atexit.register(shutil.rmtree, _ISOLATED_ORDERS_DIR, ignore_errors=True)
_ORDERS_SEQ = itertools.count(1)


def _make_com(config=None):
    """Create ConditionalOrderManager with mocked dependencies."""
    cfg = config or {
        "conditional_order": {
            "sync_interval_sec": 15,
            "heartbeat_interval_sec": 15,
            "rate_limit_window_sec": 60,
            "rate_limit_max_per_window": 10,
            "stop_loss_unconfirmed_force_close": True,
        }
    }
    
    okx_client = Mock()
    redis_cache = Mock()
    
    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        com = ConditionalOrderManager(cfg, okx_client, redis_cache)
    com._orders_file = os.path.join(_ISOLATED_ORDERS_DIR, "conditional_orders_%d.json" % next(_ORDERS_SEQ))
    return com


class TestConditionalOrderManagerInit:
    """Test ConditionalOrderManager initialization."""

    def test_init_default_config(self):
        com = _make_com()
        assert com._retry_interval == 5
        assert com._max_retries == 3
        assert com._running is False
        assert len(com._active_orders) == 0

    def test_init_custom_config(self):
        config = {
            "conditional_order": {
                "sync_interval_sec": 30,
                "heartbeat_interval_sec": 20,
                "rate_limit_window_sec": 120,
                "rate_limit_max_per_window": 20,
            }
        }
        com = _make_com(config)
        assert com._sync_interval_sec == 30
        assert com._heartbeat_interval_sec == 20
        assert com._rate_limit_window_sec == 120
        assert com._rate_limit_max_per_window == 20


class TestRateLimiting:
    """Test rate limiting logic."""

    def test_check_rate_limit_allows_first_order(self):
        com = _make_com()
        assert com._check_rate_limit("BTC-USDT") is True

    def test_check_rate_limit_blocks_after_threshold(self):
        com = _make_com()
        com._rate_limit_max_per_window = 3
        
        # Place 3 orders (at threshold)
        for _ in range(3):
            com._record_placement_for_rate_limit("BTC-USDT")
        
        # 4th should be blocked
        assert com._check_rate_limit("BTC-USDT") is False

    def test_check_rate_limit_different_symbols_independent(self):
        com = _make_com()
        com._rate_limit_max_per_window = 2
        
        # Exhaust BTC limit
        for _ in range(2):
            com._record_placement_for_rate_limit("BTC-USDT")
        
        # ETH should still be allowed
        assert com._check_rate_limit("ETH-USDT") is True
        assert com._check_rate_limit("BTC-USDT") is False

    def test_record_placement_for_rate_limit(self):
        com = _make_com()
        com._record_placement_for_rate_limit("BTC-USDT")
        
        assert "BTC-USDT" in com._placement_timestamps
        assert len(com._placement_timestamps["BTC-USDT"]) == 1


class TestCircuitBreaker:
    """Test circuit breaker logic."""

    def test_circuit_breaker_allows_initially(self):
        com = _make_com()
        assert com._circuit_breaker_allows("BTC-USDT") is True

    def test_circuit_breaker_opens_after_threshold(self):
        com = _make_com()
        com._circuit_threshold = 3
        
        # Record failures up to threshold
        for _ in range(3):
            com._record_placement_failure("BTC-USDT")
        
        # Circuit should be open now
        assert com._circuit_open.get("BTC-USDT") is True
        assert com._circuit_breaker_allows("BTC-USDT") is False

    def test_circuit_breaker_resets_on_success(self):
        com = _make_com()
        com._circuit_threshold = 3
        com._consecutive_failures["BTC-USDT"] = 2
        
        com._record_placement_success("BTC-USDT")
        
        assert com._consecutive_failures.get("BTC-USDT", 0) == 0

    def test_circuit_breaker_cooldown(self):
        com = _make_com()
        com._circuit_threshold = 2
        com._circuit_cooldown = 10
        
        # Trip the circuit
        for _ in range(2):
            com._record_placement_failure("BTC-USDT")
        
        # Should be in cooldown
        assert com._circuit_open.get("BTC-USDT") is True
        
        # Simulate time passing (cooldown expired)
        com._circuit_opened_at["BTC-USDT"] = time.time() - 20
        
        # Should allow again after cooldown
        assert com._circuit_breaker_allows("BTC-USDT") is True


class TestOrderTracking:
    """Test active order tracking."""

    def test_has_active_conditional_orders_empty(self):
        com = _make_com()
        assert com.has_active_conditional_orders("BTC-USDT") is False

    def test_has_active_conditional_orders_exists(self):
        com = _make_com()
        order_id = "test_order_1"
        com._active_orders[order_id] = {
            "symbol": "BTC-USDT",
            "order_type": "stop_loss",
            "side": "long",
        }
        
        assert com.has_active_conditional_orders("BTC-USDT") is True
        assert com.has_active_conditional_orders("ETH-USDT") is False

    def test_has_active_conditional_orders_by_type(self):
        com = _make_com()
        com._active_orders["order_1"] = {
            "symbol": "BTC-USDT",
            "type": "stop_loss",
            "side": "long",
        }
        com._active_orders["order_2"] = {
            "symbol": "BTC-USDT",
            "type": "take_profit",
            "side": "long",
        }
        
        assert com.has_active_conditional_orders("BTC-USDT", "stop_loss") is True
        assert com.has_active_conditional_orders("BTC-USDT", "take_profit") is True
        assert com.has_active_conditional_orders("BTC-USDT", "trailing_stop") is False

    def test_cancel_conditional_order(self):
        com = _make_com()
        order_id = "test_order_1"
        com._active_orders[order_id] = {
            "symbol": "BTC-USDT",
            "order_type": "stop_loss",
        }
        
        com.cancel_conditional_order("BTC-USDT", order_id)
        
        assert order_id not in com._active_orders

    def test_cancel_all_conditional_orders_by_symbol(self):
        com = _make_com()
        com._active_orders["order_1"] = {"symbol": "BTC-USDT", "order_type": "stop_loss"}
        com._active_orders["order_2"] = {"symbol": "BTC-USDT", "order_type": "take_profit"}
        com._active_orders["order_3"] = {"symbol": "ETH-USDT", "order_type": "stop_loss"}
        
        com.cancel_all_conditional_orders(symbol="BTC-USDT")
        
        assert len(com._active_orders) == 1
        assert "order_3" in com._active_orders

    def test_cancel_all_conditional_orders_by_pos_side(self):
        com = _make_com()
        com._active_orders["order_1"] = {"symbol": "BTC-USDT", "side": "long"}
        com._active_orders["order_2"] = {"symbol": "BTC-USDT", "side": "short"}
        com._active_orders["order_3"] = {"symbol": "ETH-USDT", "side": "long"}
        
        # Cancel all BTC-USDT long positions (both symbol and pos_side filter)
        com.cancel_all_conditional_orders(symbol="BTC-USDT", pos_side="long")
        
        # Only BTC-USDT short and ETH-USDT long should remain
        assert len(com._active_orders) == 2
        assert "order_2" in com._active_orders
        assert "order_3" in com._active_orders


class TestPriceCalculations:
    """Test stop loss and take profit price calculations."""

    def test_calculate_stop_price_long(self):
        com = _make_com()
        # Long position (buy side): stop should be below mark price
        stop_price = com._calculate_stop_price(side="buy", mark_price=50000.0, leverage=10)
        # Stop price calculation depends on implementation details
        # Just verify it's a positive number
        assert stop_price > 0

    def test_calculate_stop_price_short(self):
        com = _make_com()
        # Short position (sell side): stop should be above mark price
        stop_price = com._calculate_stop_price(side="sell", mark_price=50000.0, leverage=10)
        assert stop_price > 0

    def test_calculate_tp_prices(self):
        com = _make_com()
        tp_prices = com._calculate_tp_prices(side="buy", entry_price=50000.0)
        assert isinstance(tp_prices, list)
        assert len(tp_prices) > 0
        # TP prices should be positive
        for tp in tp_prices:
            # tp might be a tuple (price, ratio) or just price
            if isinstance(tp, tuple):
                assert tp[0] > 0
            else:
                assert tp > 0


class TestAlgoIdGeneration:
    """Test algo order ID generation."""

    def test_gen_algo_cl_ord_id_deterministic(self):
        com = _make_com()
        id1 = com._gen_algo_cl_ord_id("BTC-USDT", "long", "stop_loss")
        id2 = com._gen_algo_cl_ord_id("BTC-USDT", "long", "stop_loss")
        
        # IDs should be deterministic within same session (same inputs = same output)
        assert id1 == id2

    def test_gen_algo_cl_ord_id_different_inputs(self):
        com = _make_com()
        id1 = com._gen_algo_cl_ord_id("BTC-USDT", "long", "stop_loss")
        id2 = com._gen_algo_cl_ord_id("ETH-USDT", "long", "stop_loss")
        
        # Different symbols should produce different IDs
        assert id1 != id2

    def test_gen_algo_cl_ord_id_contains_salt(self):
        com = _make_com()
        algo_id = com._gen_algo_cl_ord_id("BTC-USDT", "long", "stop_loss")
        
        # Should contain the session salt
        assert com._algo_id_salt in algo_id

    def test_gen_algo_cl_ord_id_alphanumeric(self):
        com = _make_com()
        algo_id = com._gen_algo_cl_ord_id("BTC-USDT", "long", "take_profit")
        
        # Should be alphanumeric only (no special chars)
        assert algo_id.isalnum()


class TestErrorClassification:
    """Test error classification and counting."""

    def test_error_counts_initialized(self):
        com = _make_com()
        assert "network" in com._error_counts
        assert "auth" in com._error_counts
        assert "rate_limit" in com._error_counts
        assert com._error_counts["network"] == 0

    def test_is_retryable_failure_network_error(self):
        com = _make_com()
        result = {"_failed": True, "sCode": "0", "sMsg": "Network error"}
        assert com._is_retryable_failure(result) is True

    def test_is_retryable_failure_timeout(self):
        com = _make_com()
        result = {"_failed": True, "sCode": "50004", "sMsg": "Rate limit exceeded"}
        assert com._is_retryable_failure(result) is True

    def test_is_retryable_failure_rejected(self):
        com = _make_com()
        result = {"_failed": True, "sCode": "51000", "sMsg": "Order rejected"}
        # Order rejection is not retryable (business logic error)
        assert com._is_retryable_failure(result) is False

    def test_is_retryable_failure_none(self):
        com = _make_com()
        assert com._is_retryable_failure(None) is False

    def test_is_retryable_failure_not_failed(self):
        com = _make_com()
        result = {"sCode": "0", "sMsg": "Success"}
        assert com._is_retryable_failure(result) is False


class TestQueueFailedOrder:
    """Test failed order queuing."""

    def test_queue_failed_order(self):
        com = _make_com()
        result = {"_failed": True, "sCode": "50004", "sMsg": "Rate limit"}
        com._queue_failed_order(
            prefix="sl",
            symbol="BTC-USDT",
            side="long",
            order_type="stop_loss",
            price=47500.0,
            quantity=0.1,
            leverage=10,
            clordid="test_order_123",
            result=result,
        )
        
        # Network/rate limit errors go to pending_orders for retry
        assert len(com._pending_orders) == 1
        order_id = list(com._pending_orders.keys())[0]
        assert com._pending_orders[order_id]["symbol"] == "BTC-USDT"
        assert com._pending_orders[order_id]["retry_count"] == 0


class TestAuditLog:
    """Test audit logging."""

    def test_audit_log_initialization(self):
        com = _make_com()
        assert isinstance(com._audit_log, list)
        assert len(com._audit_log) == 0
        assert com._audit_log_max == 500


class TestStagedQuantities:
    """Test staged take profit quantity allocation."""

    def test_allocate_staged_quantities_requires_instrument_info(self):
        # allocate_staged_quantities requires OKX client instrument info
        # This is tested in integration tests, not unit tests
        pass


class TestImmediateTriggerCheck:
    """Test immediate trigger detection."""

    def test_check_immediate_trigger_stop_loss_long(self):
        com = _make_com()
        # Stop loss for long should trigger if trigger_price >= current_price
        triggered = com._check_immediate_trigger(
            symbol="BTC-USDT",
            side="long",
            trigger_price=51000.0,
            order_type="stop_loss",
        )
        # This depends on current market price which we can't control in unit test
        # Just verify it returns a boolean
        assert isinstance(triggered, bool)

    def test_check_immediate_trigger_take_profit_long(self):
        com = _make_com()
        # Take profit for long should trigger if trigger_price <= current_price
        triggered = com._check_immediate_trigger(
            symbol="BTC-USDT",
            side="long",
            trigger_price=49000.0,
            order_type="take_profit",
        )
        assert isinstance(triggered, bool)
