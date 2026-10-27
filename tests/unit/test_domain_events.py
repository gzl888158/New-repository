"""Domain events typed event system tests."""
import pytest
from datetime import datetime
from core.domain_events import (
    DomainEvent,
    EventType,
    SignalGeneratedEvent,
    OrderPlacedEvent,
    OrderFilledEvent,
    PositionClosedEvent,
    RiskEvent,
    ConfigChangedEvent,
    create_event,
    EVENT_TYPE_TO_CLASS,
)


class TestDomainEventBase:
    """Test DomainEvent base class."""

    def test_base_event_creation(self):
        event = DomainEvent(event_type=EventType.SIGNAL_GENERATED)
        assert event.event_type == EventType.SIGNAL_GENERATED
        assert isinstance(event.timestamp, datetime)
        assert event.metadata == {}

    def test_base_event_with_metadata(self):
        metadata = {"source": "test", "version": 1}
        event = DomainEvent(
            event_type=EventType.ORDER_PLACED,
            metadata=metadata,
        )
        assert event.metadata == metadata

    def test_base_event_to_dict(self):
        event = DomainEvent(
            event_type=EventType.RISK_EVENT,
            event_id="test-123",
        )
        result = event.to_dict()
        assert result["event_type"] == "risk_event"
        assert result["event_id"] == "test-123"
        assert "timestamp" in result


class TestTypedEvents:
    """Test typed event subclasses."""

    def test_signal_generated_event(self):
        event = SignalGeneratedEvent(
            strategy="grid",
            symbol="BTC-USDT-SWAP",
            signal_type="BUY",
            price=30000.0,
            quantity=0.1,
            confidence=0.85,
        )
        assert event.event_type == EventType.SIGNAL_GENERATED
        assert event.strategy == "grid"
        assert event.symbol == "BTC-USDT-SWAP"
        assert event.signal_type == "BUY"
        assert event.price == 30000.0
        assert event.quantity == 0.1
        assert event.confidence == 0.85

    def test_order_placed_event(self):
        event = OrderPlacedEvent(
            order_id="ORD-123",
            strategy="trend",
            symbol="ETH-USDT-SWAP",
            side="BUY",
            order_type="LIMIT",
            price=1500.0,
            quantity=1.0,
        )
        assert event.event_type == EventType.ORDER_PLACED
        assert event.order_id == "ORD-123"
        assert event.strategy == "trend"
        assert event.side == "BUY"

    def test_order_filled_event(self):
        event = OrderFilledEvent(
            order_id="ORD-456",
            strategy="scalping",
            symbol="SOL-USDT-SWAP",
            side="SELL",
            filled_price=100.5,
            filled_quantity=10.0,
            fee=0.05,
        )
        assert event.event_type == EventType.ORDER_FILLED
        assert event.filled_price == 100.5
        assert event.filled_quantity == 10.0
        assert event.fee == 0.05

    def test_position_closed_event(self):
        event = PositionClosedEvent(
            position_id="POS-789",
            strategy="arbitrage",
            symbol="BTC-USDT-SWAP",
            side="LONG",
            entry_price=29000.0,
            exit_price=30000.0,
            quantity=0.5,
            pnl=500.0,
        )
        assert event.event_type == EventType.POSITION_CLOSED
        assert event.entry_price == 29000.0
        assert event.exit_price == 30000.0
        assert event.pnl == 500.0

    def test_risk_event(self):
        event = RiskEvent(
            risk_type="DRAWDOWN",
            severity="HIGH",
            message="Drawdown exceeded threshold",
            details={"current": -0.15, "threshold": -0.10},
        )
        assert event.event_type == EventType.RISK_EVENT
        assert event.risk_type == "DRAWDOWN"
        assert event.severity == "HIGH"
        assert event.details["current"] == -0.15

    def test_config_changed_event(self):
        event = ConfigChangedEvent(
            config_key="strategies.grid.grid_spacing",
            old_value=0.01,
            new_value=0.015,
            source="optimizer",
        )
        assert event.event_type == EventType.CONFIG_CHANGED
        assert event.config_key == "strategies.grid.grid_spacing"
        assert event.old_value == 0.01
        assert event.new_value == 0.015


class TestEventFactory:
    """Test create_event factory function."""

    def test_create_signal_event(self):
        event = create_event(
            EventType.SIGNAL_GENERATED,
            strategy="grid",
            symbol="BTC-USDT-SWAP",
            signal_type="BUY",
        )
        assert isinstance(event, SignalGeneratedEvent)
        assert event.strategy == "grid"

    def test_create_order_event(self):
        event = create_event(
            EventType.ORDER_PLACED,
            order_id="ORD-999",
            strategy="trend",
        )
        assert isinstance(event, OrderPlacedEvent)
        assert event.order_id == "ORD-999"

    def test_create_risk_event(self):
        event = create_event(
            EventType.RISK_EVENT,
            risk_type="LIQUIDITY",
            severity="MEDIUM",
        )
        assert isinstance(event, RiskEvent)
        assert event.risk_type == "LIQUIDITY"

    def test_create_unknown_event_falls_back_to_base(self):
        # If a new EventType is added but no class is defined, fall back to base
        event = create_event(EventType.SYSTEM_HEALTH)
        assert isinstance(event, DomainEvent)


class TestEventTypeMapping:
    """Test EVENT_TYPE_TO_CLASS mapping completeness."""

    def test_all_event_types_have_classes(self):
        # Every EventType should have a corresponding class
        for event_type in EventType:
            assert event_type in EVENT_TYPE_TO_CLASS, (
                f"EventType.{event_type.name} missing from EVENT_TYPE_TO_CLASS"
            )

    def test_mapping_returns_correct_class(self):
        assert EVENT_TYPE_TO_CLASS[EventType.SIGNAL_GENERATED] == SignalGeneratedEvent
        assert EVENT_TYPE_TO_CLASS[EventType.ORDER_PLACED] == OrderPlacedEvent
        assert EVENT_TYPE_TO_CLASS[EventType.POSITION_CLOSED] == PositionClosedEvent


class TestEventSerialization:
    """Test event to_dict serialization."""

    def test_signal_event_to_dict(self):
        event = SignalGeneratedEvent(
            strategy="grid",
            symbol="BTC-USDT-SWAP",
            signal_type="BUY",
            price=30000.0,
            quantity=0.1,
        )
        result = event.to_dict()
        assert result["event_type"] == "signal_generated"
        assert result["strategy"] == "grid"
        assert result["symbol"] == "BTC-USDT-SWAP"
        assert result["price"] == 30000.0

    def test_risk_event_to_dict(self):
        event = RiskEvent(
            risk_type="MARGIN",
            severity="CRITICAL",
            message="Margin call",
            details={"level": 0.05},
        )
        result = event.to_dict()
        assert result["risk_type"] == "MARGIN"
        assert result["severity"] == "CRITICAL"
        assert result["details"]["level"] == 0.05


class TestEventTypeUnification:
    """Phase 1-③：EventType 只保留 core.domain_events 一份，unified_layer 复用同一对象。"""

    def test_single_source_identity(self):
        from core import domain_events, unified_layer

        assert unified_layer.EventType is domain_events.EventType
        assert EventType is domain_events.EventType  # 本文件顶部导入的也是同一对象

    def test_members_unchanged(self):
        from core.unified_layer import EventType as UL

        assert len(UL) == 25
        assert UL.PIPELINE_TIMEOUT.value == "pipeline_timeout"
        assert UL.ORDER_REJECTED.value == "order_rejected"

    def test_cross_module_subscribe_publish(self):
        """用 domain_events 的成员发布、用 unified_layer 的成员订阅，必须命中同一 key。"""
        from core.domain_events import EventType as DE
        from core.unified_layer import Event, EventType as UL, LocalEventBus

        bus = LocalEventBus()
        received = []
        bus.subscribe(UL.ORDER_PLACED, received.append)
        bus.publish_sync(Event(DE.ORDER_PLACED, {"symbol": "BTC-USDT-SWAP"}))
        assert len(received) == 1
        assert received[0].event_type is DE.ORDER_PLACED
