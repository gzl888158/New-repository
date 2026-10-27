"""
交易流水线包，汇总编排器、信号处理链与各类信号过滤器。

生产集成：
    scheduler.py (lines 959-988) 初始化所有组件：
    - PipelineOrchestrator: 流水线编排器
    - SignalProcessingPipeline: 信号处理链（6个过滤器）
    - DecisionExecutor: 决策执行器
    - AnomalyDetector: 异常检测器（6个检测器）
    - RecoveryHandler: 故障恢复处理器

    scheduler.py (lines 3168-3174, 6201-6208) 管理生命周期。
"""
from .pipeline_orchestrator import PipelineOrchestrator, PipelineStage, PipelineStatus, PipelineContext
from .signal_processor_pipeline import (
    SignalProcessingPipeline,
    SignalValidator,
    SignalCooldownFilter,
    SignalQualityFilter,
    MarketRegimeFilter,
    RiskFilter,
    ConflictFilter,
)
from .decision_executor import DecisionExecutor
from .anomaly_detector import (
    AnomalyDetector,
    Anomaly,
    AnomalyType,
    AnomalySeverity,
    PriceSpikeDetector,
    VolumeSurgeDetector,
    OrderFailureRateDetector,
    LatencySpikeDetector,
    SignalFrequencyDetector,
    PNLDropDetector,
)
from .recovery_handler import (
    RecoveryHandler,
    RecoveryAction,
    RecoveryStatus,
    RecoveryTask,
)

__all__ = [
    "PipelineOrchestrator",
    "PipelineStage",
    "PipelineStatus",
    "PipelineContext",
    "SignalProcessingPipeline",
    "SignalValidator",
    "SignalCooldownFilter",
    "SignalQualityFilter",
    "MarketRegimeFilter",
    "RiskFilter",
    "ConflictFilter",
    "DecisionExecutor",
    "AnomalyDetector",
    "Anomaly",
    "AnomalyType",
    "AnomalySeverity",
    "PriceSpikeDetector",
    "VolumeSurgeDetector",
    "OrderFailureRateDetector",
    "LatencySpikeDetector",
    "SignalFrequencyDetector",
    "PNLDropDetector",
    "RecoveryHandler",
    "RecoveryAction",
    "RecoveryStatus",
    "RecoveryTask",
]
