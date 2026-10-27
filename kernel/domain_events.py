"""领域事件类型系统：强类型事件定义，替代原始 Dict[str, Any]。"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional
from enum import Enum


class EventType(Enum):
    """事件类型枚举"""
    SIGNAL_GENERATED = "signal_generated"
    ORDER_PLACED = "order_placed"
    ORDER_FILLED = "order_filled"
    ORDER_CANCELLED = "order_cancelled"
    STOP_LOSS_TRIGGERED = "stop_loss_triggered"
    TAKE_PROFIT_TRIGGERED = "take_profit_triggered"
    POSITION_CLOSED = "position_closed"
    RISK_EVENT = "risk_event"
    RISK_ALERT = "risk_alert"
    RISK_ADJUDICATED = "risk_adjudicated"
    DECISION_VALIDATED = "decision_validated"
    DECISION_APPROVED = "decision_approved"
    DECISION_REJECTED = "decision_rejected"
    DECISION_ENSEMBLE = "decision_ensemble"
    CONFIG_CHANGED = "config_changed"
    SYSTEM_HEALTH = "system_health"
    EXCEPTION_OCCURRED = "exception_occurred"
    SIGNAL_REJECTED = "signal_rejected"
    ORDER_REJECTED = "order_rejected"
    POSITION_OPENED = "position_opened"
    TRADE_RECORDED = "trade_recorded"
    PIPELINE_STARTED = "pipeline_started"
    PIPELINE_COMPLETED = "pipeline_completed"
    PIPELINE_FAILED = "pipeline_failed"
    PIPELINE_TIMEOUT = "pipeline_timeout"


@dataclass
class DomainEvent:
    """领域事件基类：所有强类型事件的父类。"""
    event_type: EventType
    timestamp: datetime = field(default_factory=datetime.now)
    event_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式（向后兼容）。"""
        result = {
            "event_type": self.event_type.value,
            "timestamp": self.timestamp.isoformat(),
            "event_id": self.event_id,
            "metadata": self.metadata,
        }
        for key, value in self.__dict__.items():
            if key not in ("event_type", "timestamp", "event_id", "metadata"):
                result[key] = value
        return result


@dataclass
class SignalGeneratedEvent(DomainEvent):
    """信号生成事件"""
    event_type: EventType = field(default=EventType.SIGNAL_GENERATED, init=False)
    strategy: str = ""
    symbol: str = ""
    signal_type: str = ""
    price: float = 0.0
    quantity: float = 0.0
    confidence: float = 0.0


@dataclass
class SignalRejectedEvent(DomainEvent):
    """信号拒绝事件"""
    event_type: EventType = field(default=EventType.SIGNAL_REJECTED, init=False)
    strategy: str = ""
    symbol: str = ""
    reason: str = ""
    gate: str = ""


@dataclass
class OrderPlacedEvent(DomainEvent):
    """订单下单事件"""
    event_type: EventType = field(default=EventType.ORDER_PLACED, init=False)
    order_id: str = ""
    strategy: str = ""
    symbol: str = ""
    side: str = ""
    order_type: str = ""
    price: float = 0.0
    quantity: float = 0.0


@dataclass
class OrderFilledEvent(DomainEvent):
    """订单成交事件"""
    event_type: EventType = field(default=EventType.ORDER_FILLED, init=False)
    order_id: str = ""
    strategy: str = ""
    symbol: str = ""
    side: str = ""
    filled_price: float = 0.0
    filled_quantity: float = 0.0
    fee: float = 0.0


@dataclass
class OrderCancelledEvent(DomainEvent):
    """订单取消事件"""
    event_type: EventType = field(default=EventType.ORDER_CANCELLED, init=False)
    order_id: str = ""
    strategy: str = ""
    symbol: str = ""
    reason: str = ""


@dataclass
class OrderRejectedEvent(DomainEvent):
    """订单拒绝事件"""
    event_type: EventType = field(default=EventType.ORDER_REJECTED, init=False)
    order_id: str = ""
    strategy: str = ""
    symbol: str = ""
    reason: str = ""
    gate: str = ""


@dataclass
class PositionOpenedEvent(DomainEvent):
    """开仓事件"""
    event_type: EventType = field(default=EventType.POSITION_OPENED, init=False)
    position_id: str = ""
    strategy: str = ""
    symbol: str = ""
    side: str = ""
    entry_price: float = 0.0
    quantity: float = 0.0


@dataclass
class PositionClosedEvent(DomainEvent):
    """平仓事件"""
    event_type: EventType = field(default=EventType.POSITION_CLOSED, init=False)
    position_id: str = ""
    strategy: str = ""
    symbol: str = ""
    side: str = ""
    entry_price: float = 0.0
    exit_price: float = 0.0
    quantity: float = 0.0
    pnl: float = 0.0


@dataclass
class TradeRecordedEvent(DomainEvent):
    """交易记账事件"""
    event_type: EventType = field(default=EventType.TRADE_RECORDED, init=False)
    trade_id: str = ""
    strategy: str = ""
    symbol: str = ""
    side: str = ""
    entry_price: float = 0.0
    exit_price: float = 0.0
    quantity: float = 0.0
    pnl: float = 0.0
    fees: float = 0.0


@dataclass
class StopLossTriggeredEvent(DomainEvent):
    """止损触发事件"""
    event_type: EventType = field(default=EventType.STOP_LOSS_TRIGGERED, init=False)
    strategy: str = ""
    symbol: str = ""
    position_id: str = ""
    trigger_price: float = 0.0
    exit_price: float = 0.0


@dataclass
class TakeProfitTriggeredEvent(DomainEvent):
    """止盈触发事件"""
    event_type: EventType = field(default=EventType.TAKE_PROFIT_TRIGGERED, init=False)
    strategy: str = ""
    symbol: str = ""
    position_id: str = ""
    trigger_price: float = 0.0
    exit_price: float = 0.0


@dataclass
class RiskEvent(DomainEvent):
    """风控事件"""
    event_type: EventType = field(default=EventType.RISK_EVENT, init=False)
    risk_type: str = ""
    severity: str = ""
    message: str = ""
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RiskAlertEvent(DomainEvent):
    """风控告警事件"""
    event_type: EventType = field(default=EventType.RISK_ALERT, init=False)
    alert_type: str = ""
    level: str = ""
    message: str = ""
    threshold: float = 0.0
    current_value: float = 0.0


@dataclass
class RiskAdjudicatedEvent(DomainEvent):
    """风控裁决事件"""
    event_type: EventType = field(default=EventType.RISK_ADJUDICATED, init=False)
    adjudicator: str = ""
    decision: str = ""
    reason: str = ""
    trace_id: str = ""


@dataclass
class DecisionValidatedEvent(DomainEvent):
    """决策验证事件"""
    event_type: EventType = field(default=EventType.DECISION_VALIDATED, init=False)
    decision_id: str = ""
    strategy: str = ""
    validation_result: str = ""
    confidence: float = 0.0


@dataclass
class DecisionApprovedEvent(DomainEvent):
    """决策批准事件"""
    event_type: EventType = field(default=EventType.DECISION_APPROVED, init=False)
    decision_id: str = ""
    strategy: str = ""
    approver: str = ""


@dataclass
class DecisionRejectedEvent(DomainEvent):
    """决策拒绝事件"""
    event_type: EventType = field(default=EventType.DECISION_REJECTED, init=False)
    decision_id: str = ""
    strategy: str = ""
    reason: str = ""


@dataclass
class DecisionEnsembleEvent(DomainEvent):
    """决策集成事件"""
    event_type: EventType = field(default=EventType.DECISION_ENSEMBLE, init=False)
    decision_id: str = ""
    engines: list = field(default_factory=list)
    consensus: str = ""


@dataclass
class ConfigChangedEvent(DomainEvent):
    """配置变更事件"""
    event_type: EventType = field(default=EventType.CONFIG_CHANGED, init=False)
    config_key: str = ""
    old_value: Any = None
    new_value: Any = None
    source: str = ""


@dataclass
class SystemHealthEvent(DomainEvent):
    """系统健康事件"""
    event_type: EventType = field(default=EventType.SYSTEM_HEALTH, init=False)
    component: str = ""
    status: str = ""
    metrics: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExceptionOccurredEvent(DomainEvent):
    """异常发生事件"""
    event_type: EventType = field(default=EventType.EXCEPTION_OCCURRED, init=False)
    exception_type: str = ""
    message: str = ""
    stack_trace: str = ""
    context: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineStartedEvent(DomainEvent):
    """流水线开始事件"""
    event_type: EventType = field(default=EventType.PIPELINE_STARTED, init=False)
    pipeline_id: str = ""
    stage: str = ""
    context: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineCompletedEvent(DomainEvent):
    """流水线完成事件"""
    event_type: EventType = field(default=EventType.PIPELINE_COMPLETED, init=False)
    pipeline_id: str = ""
    stage: str = ""
    duration_ms: float = 0.0
    result: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineFailedEvent(DomainEvent):
    """流水线失败事件"""
    event_type: EventType = field(default=EventType.PIPELINE_FAILED, init=False)
    pipeline_id: str = ""
    stage: str = ""
    error: str = ""
    context: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineTimeoutEvent(DomainEvent):
    """流水线超时事件"""
    event_type: EventType = field(default=EventType.PIPELINE_TIMEOUT, init=False)
    pipeline_id: str = ""
    stage: str = ""
    timeout_ms: float = 0.0
    context: Dict[str, Any] = field(default_factory=dict)


EVENT_TYPE_TO_CLASS = {
    EventType.SIGNAL_GENERATED: SignalGeneratedEvent,
    EventType.SIGNAL_REJECTED: SignalRejectedEvent,
    EventType.ORDER_PLACED: OrderPlacedEvent,
    EventType.ORDER_FILLED: OrderFilledEvent,
    EventType.ORDER_CANCELLED: OrderCancelledEvent,
    EventType.ORDER_REJECTED: OrderRejectedEvent,
    EventType.POSITION_OPENED: PositionOpenedEvent,
    EventType.POSITION_CLOSED: PositionClosedEvent,
    EventType.TRADE_RECORDED: TradeRecordedEvent,
    EventType.STOP_LOSS_TRIGGERED: StopLossTriggeredEvent,
    EventType.TAKE_PROFIT_TRIGGERED: TakeProfitTriggeredEvent,
    EventType.RISK_EVENT: RiskEvent,
    EventType.RISK_ALERT: RiskAlertEvent,
    EventType.RISK_ADJUDICATED: RiskAdjudicatedEvent,
    EventType.DECISION_VALIDATED: DecisionValidatedEvent,
    EventType.DECISION_APPROVED: DecisionApprovedEvent,
    EventType.DECISION_REJECTED: DecisionRejectedEvent,
    EventType.DECISION_ENSEMBLE: DecisionEnsembleEvent,
    EventType.CONFIG_CHANGED: ConfigChangedEvent,
    EventType.SYSTEM_HEALTH: SystemHealthEvent,
    EventType.EXCEPTION_OCCURRED: ExceptionOccurredEvent,
    EventType.PIPELINE_STARTED: PipelineStartedEvent,
    EventType.PIPELINE_COMPLETED: PipelineCompletedEvent,
    EventType.PIPELINE_FAILED: PipelineFailedEvent,
    EventType.PIPELINE_TIMEOUT: PipelineTimeoutEvent,
}


def create_event(event_type: EventType, **kwargs) -> DomainEvent:
    """工厂函数：根据事件类型创建对应的强类型事件实例。"""
    event_class = EVENT_TYPE_TO_CLASS.get(event_type, DomainEvent)
    # Subclasses have event_type as init=False, so don't pass it
    if event_class == DomainEvent:
        return event_class(event_type=event_type, **kwargs)
    else:
        return event_class(**kwargs)
