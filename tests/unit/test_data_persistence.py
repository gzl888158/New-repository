"""Tests for data/ persistence layer — SQLite storage and Redis cache."""
import tempfile
import time
import threading
from datetime import datetime
from unittest.mock import Mock, patch, MagicMock

import pytest

from data.redis_cache import RedisCache
from core.models import TickData, BarData, Position, AccountInfo


class TestRedisCacheInit:
    """Test RedisCache initialization."""

    def test_init_redis_disabled(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        assert cache.is_available() is False
        assert cache._redis is None

    def test_init_redis_enabled_but_unavailable(self):
        config = {
            "redis": {
                "enabled": True,
                "host": "nonexistent",
                "port": 6379,
                "db": 0,
            }
        }
        cache = RedisCache(config)
        # Should fall back to memory cache
        assert cache._redis is None or not cache.is_available()


class TestRedisCacheMemoryFallback:
    """Test memory cache fallback behavior."""

    def test_set_get_tick_memory(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        tick = TickData(
            symbol="BTC-USDT",
            price=50000.0,
            volume=100.0,
            bid_price=49999.0,
            bid_volume=50.0,
            ask_price=50001.0,
            ask_volume=50.0,
            timestamp=datetime.now(),
        )
        cache.set_tick(tick)
        
        retrieved = cache.get_tick("BTC-USDT")
        assert retrieved is not None
        assert retrieved.symbol == "BTC-USDT"
        assert retrieved.price == 50000.0

    def test_tick_freshness(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        tick = TickData(
            symbol="BTC-USDT",
            price=50000.0,
            volume=100.0,
            bid_price=49999.0,
            bid_volume=50.0,
            ask_price=50001.0,
            ask_volume=50.0,
            timestamp=datetime.now(),
        )
        cache.set_tick(tick)
        
        assert cache.is_tick_fresh("BTC-USDT", max_age_seconds=60.0) is True
        assert cache.is_tick_fresh("ETH-USDT", max_age_seconds=60.0) is False

    def test_set_get_bar_memory(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        bar = BarData(
            symbol="BTC-USDT",
            interval="1H",
            open=50000.0,
            high=51000.0,
            low=49000.0,
            close=50500.0,
            volume=1000.0,
            timestamp=datetime.now(),
        )
        cache.set_bar(bar)
        
        retrieved = cache.get_bar("BTC-USDT", "1H")
        assert retrieved is not None
        assert retrieved.symbol == "BTC-USDT"
        assert retrieved.close == 50500.0

    def test_set_get_position_memory(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        position = Position(
            symbol="BTC-USDT",
            side="long",
            quantity=0.1,
            avg_cost=50000.0,
            mark_price=51000.0,
            unrealized_pnl=100.0,
            margin=5000.0,
            leverage=10,
            maintenance_margin_rate=0.01,
        )
        cache.set_position(position)
        
        retrieved = cache.get_position("BTC-USDT")
        assert retrieved is not None
        assert retrieved.symbol == "BTC-USDT"
        assert retrieved.quantity == 0.1

    def test_set_get_account_info_memory(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        account = AccountInfo(
            total_equity=10000.0,
            available_balance=5000.0,
            used_margin=5000.0,
            unrealized_pnl=100.0,
            margin_rate=0.5,
            timestamp=datetime.now(),
        )
        cache.set_account_info(account)
        
        retrieved = cache.get_account_info()
        assert retrieved is not None
        assert retrieved.total_equity == 10000.0


class TestRedisCacheRiskLimits:
    """Test risk limit and counter operations."""

    def test_set_get_risk_limit(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        cache.set_risk_limit("max_drawdown", 0.15)
        value = cache.get_risk_limit("max_drawdown")
        
        assert value == 0.15

    def test_incr_risk_counter(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        count1 = cache.incr_risk_counter("failed_orders")
        count2 = cache.incr_risk_counter("failed_orders")
        
        assert count1 == 1
        assert count2 == 2

    def test_reset_risk_counter(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        cache.incr_risk_counter("failed_orders")
        cache.incr_risk_counter("failed_orders")
        cache.reset_risk_counter("failed_orders")
        
        count = cache.get_risk_limit("failed_orders", default=0.0)
        assert count == 0.0


class TestRedisCacheStrategyState:
    """Test strategy state persistence."""

    def test_set_get_strategy_state(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        state = {
            "mode": "normal",
            "last_signal_time": time.time(),
            "consecutive_losses": 3,
        }
        cache.set_strategy_state("grid", state)
        
        retrieved = cache.get_strategy_state("grid")
        assert retrieved is not None
        assert retrieved["mode"] == "normal"
        assert retrieved["consecutive_losses"] == 3

    def test_get_nonexistent_strategy_state(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        retrieved = cache.get_strategy_state("nonexistent")
        assert retrieved is None


class TestRedisCacheSignalCallback:
    """Test signal callback mechanism."""

    def test_set_signal_callback(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        callback = Mock()
        cache.set_signal_callback(callback)
        
        assert cache._signal_callback == callback

    def test_invoke_signal_callback_no_callback(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        result = cache._invoke_signal_callback({"data": {"symbol": "BTC-USDT"}})
        assert result is False


class TestRedisCacheThreadSafety:
    """Test thread safety of memory cache."""

    def test_concurrent_set_get(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        errors = []
        
        def writer():
            try:
                for i in range(100):
                    tick = TickData(
                        symbol=f"BTC-{i}",
                        price=50000.0 + i,
                        volume=100.0,
                        bid_price=49999.0 + i,
                        bid_volume=50.0,
                        ask_price=50001.0 + i,
                        ask_volume=50.0,
                        timestamp=datetime.now(),
                    )
                    cache.set_tick(tick)
            except Exception as e:
                errors.append(e)
        
        def reader():
            try:
                for i in range(100):
                    cache.get_tick(f"BTC-{i}")
            except Exception as e:
                errors.append(e)
        
        threads = [threading.Thread(target=writer) for _ in range(3)]
        threads += [threading.Thread(target=reader) for _ in range(3)]
        
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        
        assert len(errors) == 0


class TestRedisCacheHealthCheck:
    """Test health check functionality."""

    def test_health_check_memory_mode(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        
        # In memory-only mode, health check should return True
        assert cache.health_check() is True


class TestRedisCacheMarkUnavailable:
    """Test Redis unavailability marking."""

    def test_mark_redis_unavailable_first_time(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        cache._redis_available = True  # Simulate it was available
        
        cache._mark_redis_unavailable("test_operation", Exception("test error"))
        
        assert cache._redis_available is False

    def test_mark_redis_unavailable_already_unavailable(self):
        config = {"redis": {"enabled": False}}
        cache = RedisCache(config)
        cache._redis_available = False
        
        # Should not raise, just log debug
        cache._mark_redis_unavailable("test_operation", Exception("test error"))
        
        assert cache._redis_available is False
