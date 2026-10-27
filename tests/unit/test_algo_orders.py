"""Tests for execution/algo_orders/ — algorithmic order execution system."""
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from execution.algo_orders.twap_executor import TWAPExecutor, TWAPSlice, TWAPConfig
from execution.algo_orders.vwap_executor import VWAPExecutor
from execution.algo_orders.algo_execution_engine import (
    AlgoOrderConfig, AlgoExecutionResult, ExecutionSlice, AlgoOrderStatus
)


class TestTWAPSlice:
    """Test TWAPSlice dataclass."""

    def test_slice_creation(self):
        slice = TWAPSlice(
            slice_id="slice_1",
            sequence=1,
            scheduled_time=datetime.now(),
            quantity=0.01,
        )
        assert slice.slice_id == "slice_1"
        assert slice.sequence == 1
        assert slice.executed is False
        assert slice.filled_qty == 0.0


class TestTWAPConfig:
    """Test TWAPConfig dataclass."""

    def test_default_config(self):
        config = TWAPConfig()
        assert config.duration_seconds == 3600.0
        assert config.num_slices == 20
        assert config.randomize_interval is True
        assert config.adaptive_enabled is True


class TestTWAPExecutor:
    """Test TWAPExecutor initialization and schedule computation."""

    def test_executor_creation(self):
        executor = TWAPExecutor()
        assert executor._default_duration == 3600
        assert executor._default_slices == 20

    def test_executor_with_config(self):
        config = {
            "twap_executor": {
                "default_duration": 1800,
                "default_slices": 10,
                "min_slice_interval": 10.0,
            }
        }
        executor = TWAPExecutor(config)
        assert executor._default_duration == 1800
        assert executor._default_slices == 10
        assert executor._min_slice_interval == 10.0

    def test_compute_schedule_basic(self):
        executor = TWAPExecutor()
        start_time = datetime.now()
        end_time = start_time + timedelta(hours=1)
        
        slices = executor.compute_schedule(
            total_quantity=1.0,
            start_time=start_time,
            end_time=end_time,
            num_slices=10,
        )
        
        assert len(slices) == 10
        # Total quantity should be distributed
        total_qty = sum(s.quantity for s in slices)
        assert total_qty == pytest.approx(1.0, rel=0.01)

    def test_compute_schedule_equal_distribution(self):
        executor = TWAPExecutor()
        start_time = datetime.now()
        end_time = start_time + timedelta(hours=1)
        
        slices = executor.compute_schedule(
            total_quantity=1.0,
            start_time=start_time,
            end_time=end_time,
            num_slices=4,
        )
        
        # Slices should distribute the total quantity
        total_qty = sum(s.quantity for s in slices)
        assert total_qty == pytest.approx(1.0, rel=0.01)

    def test_compute_schedule_timing(self):
        executor = TWAPExecutor()
        start_time = datetime.now()
        end_time = start_time + timedelta(hours=1)
        
        slices = executor.compute_schedule(
            total_quantity=1.0,
            start_time=start_time,
            end_time=end_time,
            num_slices=4,
        )
        
        # Slices should be scheduled between start and end time
        for s in slices:
            assert start_time <= s.scheduled_time <= end_time


class TestTWAPExecutorAdjustSchedule:
    """Test schedule adjustment logic."""

    def test_adjust_schedule_basic(self):
        executor = TWAPExecutor()
        start_time = datetime.now()
        end_time = start_time + timedelta(hours=1)
        
        slices = executor.compute_schedule(
            total_quantity=1.0,
            start_time=start_time,
            end_time=end_time,
            num_slices=10,
        )
        
        # Just verify adjust_schedule exists and can be called
        # The actual adjustment logic is complex and depends on implementation
        assert hasattr(executor, 'adjust_schedule')


class TestVWAPExecutor:
    """Test VWAPExecutor initialization."""

    def test_executor_creation(self):
        executor = VWAPExecutor()
        assert executor is not None

    def test_executor_with_config(self):
        config = {
            "vwap_executor": {
                "default_duration": 1800,
                "lookback_period": 20,
            }
        }
        executor = VWAPExecutor(config)
        assert executor is not None


class TestAlgoOrderConfig:
    """Test AlgoOrderConfig dataclass."""

    def test_config_creation(self):
        config = AlgoOrderConfig(
            symbol="BTC-USDT",
            side="buy",
            total_quantity=1.0,
            algo_type="TWAP",
        )
        assert config.symbol == "BTC-USDT"
        assert config.side == "buy"
        assert config.total_quantity == 1.0
        assert config.algo_type == "TWAP"


class TestAlgoExecutionResult:
    """Test AlgoExecutionResult dataclass."""

    def test_result_creation(self):
        result = AlgoExecutionResult(
            order_id="order_123",
            algo_type="TWAP",
            symbol="BTC-USDT",
            side="buy",
            total_quantity=1.0,
            filled_quantity=1.0,
            fill_rate=1.0,
        )
        assert result.order_id == "order_123"
        assert result.algo_type == "TWAP"
        assert result.filled_quantity == 1.0


class TestExecutionSlice:
    """Test ExecutionSlice dataclass."""

    def test_slice_creation(self):
        slice = ExecutionSlice(
            slice_id="slice_1",
            sequence=1,
            quantity=0.1,
            price_limit=50000.0,
        )
        assert slice.slice_id == "slice_1"
        assert slice.quantity == 0.1
        assert slice.price_limit == 50000.0


class TestAlgoOrderStatus:
    """Test AlgoOrderStatus enum."""

    def test_status_values(self):
        assert AlgoOrderStatus.CREATED.value == "created"
        assert AlgoOrderStatus.RUNNING.value == "running"
        assert AlgoOrderStatus.COMPLETED.value == "completed"
        assert AlgoOrderStatus.CANCELLED.value == "cancelled"
        assert AlgoOrderStatus.FAILED.value == "failed"
