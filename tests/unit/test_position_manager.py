"""Tests for core/position_manager.py — production-grade position management system."""
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from core.position_manager import (
    PositionManager,
    PositionSnapshot,
    PositionSide,
    PositionStatus,
    AccountRiskSnapshot,
    RiskEvent,
    RiskLevel,
)


def _make_pm(config=None):
    """Create PositionManager via __new__ to bypass __init__."""
    pm = PositionManager.__new__(PositionManager)
    pm.config = config or {}
    pm._okx_client = None
    pm._sqlite_storage = None
    pm._redis_cache = None
    pm._alert_manager = None
    pm._enabled = True
    pm._sync_interval = 3
    pm._sync_failure_threshold = 3
    pm._sync_fail_streak = 0
    pm._sync_degraded = False
    pm._risk_check_interval = 5
    pm._max_total_positions = 12
    pm._max_positions_per_symbol = 6
    pm._max_positions_per_strategy = 8
    pm._max_co_hold_strategies = 3
    pm._drawdown_trigger = 0.15
    pm._drawdown_reduce_pct = 0.3
    pm._drawdown_residual_floor_usd = 5.0
    pm._margin_ratio_warning = 0.5
    pm._margin_ratio_critical = 0.3
    pm._position_loss_limit = 0.1
    pm._peak_decay_drawdown_threshold = 0.50
    pm._peak_decay_after_hours = 24.0
    pm._flat_peak_reset_enabled = True
    pm._flat_peak_reset_confirm_cycles = 3
    pm._drawdown_flat_streak = 0
    pm._dynamic_adjust_enabled = True
    pm._rebalance_interval = 300
    pm._max_adjust_per_iter = 0.1
    pm._min_position_value = 5.0
    pm._persistence_enabled = False
    pm._save_interval = 60
    pm._max_snapshots = 100
    pm._exchange_api_timeout = 10.0
    pm._file_io_timeout = 5.0
    pm._account_risk_alert_at = 3
    pm._account_risk_fail_streak = 0
    pm._account_risk_fail_alerted = False
    pm._positions = {}
    pm._positions_by_strategy = {}
    pm._positions_by_symbol = {}
    pm._position_history = []
    pm._data_stale = False
    pm._account_risk = AccountRiskSnapshot()
    pm._peak_equity = 0.0
    pm._drawdown_high_since = 0.0
    pm._risk_events = []
    pm._max_risk_events = 200
    pm._risk_event_callbacks = []
    pm._position_change_callbacks = []
    pm._position_removal_callbacks = []
    pm._running = False
    pm._sync_task = None
    pm._risk_task = None
    pm._persist_task = None
    pm._last_rebalance_time = 0.0
    pm._last_save_time = 0.0
    pm._emergency_reduce = False
    pm._emergency_reason = ""
    pm._persist_dir = "data"
    pm._persist_file = "data/position_state.json"
    pm._sync_engine = None
    return pm


def _make_position(symbol="BTC-USDT", side=PositionSide.LONG, quantity=0.1,
                   avg_cost=50000.0, mark_price=51000.0, strategy="grid"):
    """Create a PositionSnapshot for testing."""
    key = f"{symbol}:{side.value}"
    unrealized = (mark_price - avg_cost) * quantity if side == PositionSide.LONG else (avg_cost - mark_price) * quantity
    return PositionSnapshot(
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_cost=avg_cost,
        mark_price=mark_price,
        unrealized_pnl=unrealized,
        realized_pnl=0.0,
        margin=quantity * avg_cost / 10,
        leverage=10,
        liquidation_price=avg_cost * 0.9 if side == PositionSide.LONG else avg_cost * 1.1,
        margin_ratio=0.8,
        # #162：敞口口径首选 notional_usd；夹具按「数量 × 标记价」补齐，
        # 使断言与本文件其余用例保持同一把尺。
        notional_usd=quantity * mark_price,
        strategy_name=strategy,
        entry_time=time.time() - 3600,
        status=PositionStatus.ACTIVE,
        health_score=1.0,
    )


class TestPositionSnapshot:
    """Test PositionSnapshot dataclass."""

    def test_snapshot_creation(self):
        snap = _make_position()
        assert snap.symbol == "BTC-USDT"
        assert snap.side == PositionSide.LONG
        assert snap.quantity == 0.1
        assert snap.status == PositionStatus.ACTIVE

    def test_unrealized_pnl_long(self):
        snap = _make_position(avg_cost=50000, mark_price=51000, quantity=0.1)
        assert snap.unrealized_pnl == pytest.approx(100.0)

    def test_unrealized_pnl_short(self):
        snap = _make_position(
            side=PositionSide.SHORT, avg_cost=50000, mark_price=49000, quantity=0.1
        )
        assert snap.unrealized_pnl == pytest.approx(100.0)


class TestAccountRiskSnapshot:
    """Test AccountRiskSnapshot dataclass."""

    def test_default_values(self):
        risk = AccountRiskSnapshot()
        assert risk.total_equity == 0.0
        assert risk.risk_level == RiskLevel.NORMAL
        assert risk.position_count == 0

    def test_custom_values(self):
        risk = AccountRiskSnapshot(
            total_equity=10000,
            available_balance=5000,
            used_margin=5000,
            margin_ratio=0.5,
            risk_level=RiskLevel.ELEVATED,
        )
        assert risk.total_equity == 10000
        assert risk.risk_level == RiskLevel.ELEVATED


class TestRiskEvent:
    """Test RiskEvent dataclass."""

    def test_event_creation(self):
        event = RiskEvent(
            event_type="drawdown",
            severity=RiskLevel.HIGH,
            symbol="BTC-USDT",
            message="Drawdown exceeded threshold",
            value=0.20,
            threshold=0.15,
        )
        assert event.event_type == "drawdown"
        assert event.severity == RiskLevel.HIGH
        assert event.timestamp > 0


class TestPositionManagerInit:
    """Test PositionManager initialization."""

    def test_bare_instance_creation(self):
        pm = _make_pm()
        assert pm._enabled is True
        assert pm._max_total_positions == 12
        assert len(pm._positions) == 0

    def test_config_override(self):
        config = {
            "position_manager": {
                "max_total_positions": 20,
                "sync_interval_sec": 5,
            }
        }
        pm = PositionManager(config)
        assert pm._max_total_positions == 20
        assert pm._sync_interval == 5


class TestPositionManagerCallbacks:
    """Test callback registration and notification."""

    def test_on_risk_event_registration(self):
        pm = _make_pm()
        callback = Mock()
        pm.on_risk_event(callback)
        assert callback in pm._risk_event_callbacks

    def test_on_position_change_registration(self):
        pm = _make_pm()
        callback = Mock()
        pm.on_position_change(callback)
        assert callback in pm._position_change_callbacks

    def test_notify_risk_event(self):
        pm = _make_pm()
        callback = Mock()
        pm.on_risk_event(callback)
        
        event = RiskEvent(
            event_type="drawdown",
            severity=RiskLevel.HIGH,
            message="Test event",
        )
        pm._notify_risk_event(event)
        
        callback.assert_called_once_with(event)
        assert event in pm._risk_events

    def test_notify_risk_event_max_limit(self):
        pm = _make_pm()
        pm._max_risk_events = 5
        
        for i in range(10):
            event = RiskEvent(event_type=f"event_{i}", severity=RiskLevel.NORMAL)
            pm._notify_risk_event(event)
        
        assert len(pm._risk_events) == 5

    def test_notify_position_change(self):
        pm = _make_pm()
        callback = Mock()
        pm.on_position_change(callback)
        
        pm._notify_position_change()
        
        callback.assert_called_once()
        assert isinstance(callback.call_args[0][0], list)

    def test_callback_exception_handling(self):
        pm = _make_pm()
        bad_callback = Mock(side_effect=Exception("Callback error"))
        good_callback = Mock()
        
        pm.on_risk_event(bad_callback)
        pm.on_risk_event(good_callback)
        
        event = RiskEvent(event_type="test", severity=RiskLevel.NORMAL)
        pm._notify_risk_event(event)
        
        bad_callback.assert_called_once()
        good_callback.assert_called_once()


class TestPositionManagerQueries:
    """Test position query methods."""

    def test_get_position_exists(self):
        pm = _make_pm()
        pos = _make_position()
        pm._positions["BTC-USDT:long"] = pos
        
        result = pm.get_position("BTC-USDT", "long")
        assert result == pos

    def test_get_position_not_exists(self):
        pm = _make_pm()
        result = pm.get_position("BTC-USDT", "long")
        assert result is None

    def test_get_all_positions(self):
        pm = _make_pm()
        pos1 = _make_position("BTC-USDT")
        pos2 = _make_position("ETH-USDT")
        pm._positions["BTC-USDT:long"] = pos1
        pm._positions["ETH-USDT:long"] = pos2
        
        result = pm.get_all_positions()
        assert len(result) == 2
        assert pos1 in result
        assert pos2 in result

    def test_get_positions_by_symbol(self):
        pm = _make_pm()
        pos1 = _make_position("BTC-USDT", side=PositionSide.LONG)
        pos2 = _make_position("BTC-USDT", side=PositionSide.SHORT)
        pos3 = _make_position("ETH-USDT")
        pm._positions["BTC-USDT:long"] = pos1
        pm._positions["BTC-USDT:short"] = pos2
        pm._positions["ETH-USDT:long"] = pos3
        pm._positions_by_symbol = {
            "BTC-USDT": ["BTC-USDT:long", "BTC-USDT:short"],
            "ETH-USDT": ["ETH-USDT:long"],
        }
        
        result = pm.get_positions_by_symbol("BTC-USDT")
        assert len(result) == 2

    def test_get_positions_by_strategy(self):
        pm = _make_pm()
        pos1 = _make_position(strategy="grid")
        pos2 = _make_position(strategy="trend")
        pm._positions["BTC-USDT:long"] = pos1
        pm._positions["ETH-USDT:long"] = pos2
        pm._positions_by_strategy = {
            "grid": ["BTC-USDT:long"],
            "trend": ["ETH-USDT:long"],
        }
        
        result = pm.get_positions_by_strategy("grid")
        assert len(result) == 1
        assert result[0].strategy_name == "grid"

    def test_get_strategy_used_margin(self):
        pm = _make_pm()
        pos1 = _make_position(strategy="grid", quantity=0.1, avg_cost=50000)
        pos2 = _make_position(strategy="grid", quantity=0.2, avg_cost=51000)
        pm._positions["BTC-USDT:long"] = pos1
        pm._positions["ETH-USDT:long"] = pos2
        pm._positions_by_strategy = {
            "grid": ["BTC-USDT:long", "ETH-USDT:long"],
        }
        
        margin = pm.get_strategy_used_margin("grid")
        expected = pos1.margin + pos2.margin
        assert margin == pytest.approx(expected)

    def test_get_account_risk(self):
        pm = _make_pm()
        pm._account_risk.total_equity = 10000
        pm._account_risk.risk_level = RiskLevel.ELEVATED
        
        result = pm.get_account_risk()
        assert result.total_equity == 10000
        assert result.risk_level == RiskLevel.ELEVATED

    def test_is_data_stale(self):
        pm = _make_pm()
        pm._data_stale = True
        assert pm.is_data_stale() is True
        
        pm._data_stale = False
        assert pm.is_data_stale() is False

    def test_get_risk_events(self):
        pm = _make_pm()
        for i in range(10):
            event = RiskEvent(event_type=f"event_{i}", severity=RiskLevel.NORMAL)
            pm._risk_events.append(event)
        
        result = pm.get_risk_events(limit=5)
        assert len(result) == 5

    def test_get_total_exposure(self):
        pm = _make_pm()
        pos1 = _make_position(quantity=0.1, mark_price=50000)
        pos2 = _make_position(symbol="ETH-USDT", quantity=1.0, mark_price=3000)
        pm._positions["BTC-USDT:long"] = pos1
        pm._positions["ETH-USDT:long"] = pos2
        
        exposure = pm.get_total_exposure()
        expected = (0.1 * 50000) + (1.0 * 3000)
        assert exposure == pytest.approx(expected)

    def test_get_position_count(self):
        pm = _make_pm()
        pm._positions["BTC-USDT:long"] = _make_position()
        pm._positions["ETH-USDT:long"] = _make_position(symbol="ETH-USDT")
        
        assert pm.get_position_count() == 2


class TestPositionManagerSync:
    """Test synchronization state tracking."""

    def test_sync_degraded_initial(self):
        pm = _make_pm()
        assert pm.sync_degraded is False

    def test_sync_fail_streak_initial(self):
        pm = _make_pm()
        assert pm.sync_fail_streak == 0

    def test_record_sync_failure(self):
        pm = _make_pm()
        pm._record_sync_failure("Connection timeout")
        
        assert pm._sync_fail_streak == 1
        assert pm._sync_degraded is False

    def test_record_sync_failure_threshold(self):
        pm = _make_pm()
        pm._sync_failure_threshold = 3
        
        for i in range(3):
            pm._record_sync_failure(f"Error {i}")
        
        assert pm._sync_fail_streak == 3
        assert pm._sync_degraded is True

    def test_record_sync_success_resets_streak(self):
        pm = _make_pm()
        pm._record_sync_failure("Error")
        pm._record_sync_failure("Error")
        pm._record_sync_success()
        
        assert pm._sync_fail_streak == 0
        assert pm._sync_degraded is False


class TestPositionManagerPositionHealth:
    """Test position health calculation."""

    def test_calculate_position_health_healthy(self):
        pm = _make_pm()
        pos = _make_position()
        pos.unrealized_pnl = 100
        pos.margin_ratio = 0.8
        
        health = pm._calculate_position_health(pos)
        assert 0.0 <= health <= 1.0

    def test_calculate_position_health_loss(self):
        pm = _make_pm()
        pos = _make_position()
        pos.unrealized_pnl = -500
        pos.margin_ratio = 0.4
        
        health = pm._calculate_position_health(pos)
        assert health < 1.0


class TestPositionManagerDrawdownReset:
    """Test flat drawdown peak reset logic."""

    def test_flat_peak_reset_disabled(self):
        pm = _make_pm()
        pm._flat_peak_reset_enabled = False
        pm._peak_equity = 10000
        
        pm._check_flat_drawdown_peak_reset(total_eq=0, drawdown=1.0)
        
        assert pm._peak_equity == 10000

    def test_flat_peak_reset_requires_confirmation_cycles(self):
        pm = _make_pm()
        pm._flat_peak_reset_enabled = True
        pm._flat_peak_reset_confirm_cycles = 3
        pm._peak_equity = 10000
        pm._drawdown_flat_streak = 0
        
        pm._check_flat_drawdown_peak_reset(total_eq=0, drawdown=0.99)
        
        assert pm._drawdown_flat_streak == 1
        assert pm._peak_equity == 10000

    def test_flat_peak_reset_after_confirmation(self):
        pm = _make_pm()
        pm._flat_peak_reset_enabled = True
        pm._flat_peak_reset_confirm_cycles = 3
        pm._peak_equity = 10000
        pm._drawdown_flat_streak = 2
        
        pm._check_flat_drawdown_peak_reset(total_eq=5000, drawdown=0.99)
        
        assert pm._peak_equity == 5000
        assert pm._drawdown_flat_streak == 0


class TestPositionManagerPositionsChanged:
    """Test position change detection."""

    def test_positions_changed_quantity(self):
        pm = _make_pm()
        old = _make_position(quantity=0.1)
        new = _make_position(quantity=0.2)
        
        assert pm._positions_changed(old, new) is True

    def test_positions_changed_price(self):
        pm = _make_pm()
        old = _make_position(mark_price=50000)
        new = _make_position(mark_price=51000)
        
        assert pm._positions_changed(old, new) is True

    def test_positions_not_changed(self):
        pm = _make_pm()
        old = _make_position()
        new = _make_position()
        
        assert pm._positions_changed(old, new) is False


class TestAccountRiskCheckErrorLogging:
    """#63：账户风险检查的异常日志必须自带异常类型名。

    实盘 2026-11-14 全天 41 条 'Account risk check error: ' 后面是空的——
    str(asyncio.TimeoutError()) == ''，只打 e 就等于什么都没打，超时无法归因。
    """

    def _pm_with_failing_client(self, exc):
        pm = _make_pm()
        client = MagicMock()
        client.get_account_info.side_effect = exc
        pm._okx_client = client
        return pm

    def _error_lines(self, pm):
        from loguru import logger
        messages = []
        handler_id = logger.add(messages.append, level="ERROR", format="{message}")
        try:
            asyncio.run(pm._check_account_risk())
        finally:
            logger.remove(handler_id)
        return [m for m in messages if "Account risk check error" in m]

    def test_timeout_names_the_exception_type(self):
        # 改前必红：这条日志只有前缀，消息体是空字符串
        lines = self._error_lines(self._pm_with_failing_client(asyncio.TimeoutError()))
        assert len(lines) == 1
        assert "TimeoutError" in lines[0]

    def test_exception_with_message_keeps_type_and_detail(self):
        lines = self._error_lines(
            self._pm_with_failing_client(ConnectionResetError("peer closed")))
        assert len(lines) == 1
        assert "ConnectionResetError" in lines[0]
        assert "peer closed" in lines[0]

    def test_risk_check_still_fails_closed_on_error(self):
        pm = self._pm_with_failing_client(asyncio.TimeoutError())
        before = pm._account_risk.total_equity
        self._error_lines(pm)
        # 日志修好不能顺带改变行为：异常只被记录，快照保持原样
        assert pm._account_risk.total_equity == before
        assert pm._risk_events == []
