"""决策模块包：生产级多源信号融合与风控校验组件。

本模块集成到 signal_processor.py 的信号处理流水线中，提供：
- MLDecisionEngine: 基于机器学习的预测与漂移检测
- EnsembleDecisionMaker: 多策略信号加权融合与多样性度量
- DecisionValidator: 硬风控限额、合约规格与凯利准则校验
- ConfidenceCalibrator: 历史准确度驱动的置信度校准
- IntelligentDecisionEngine: 多时间框架贝叶斯融合与成本收益分析

初始化入口: scheduler.py __init__() (lines 859-936)
注入点: SignalProcessor.set_decision_components() / set_ml_decision_engine() / set_intelligent_decision_engine()
调用点: signal_processor.py _process_signal() 流水线 (lines 1133-1158, 596-606)
"""
from .decision_coordinator import DecisionCoordinator
from .rule_based_engine import RuleBasedEngine
from .ensemble_decision_maker import EnsembleDecisionMaker
from .decision_validator import DecisionValidator
from .decision_quality_evaluator import DecisionQualityEvaluator
from .confidence_calibrator import ConfidenceCalibrator
from .ml_decision_engine import (
    MLDecisionEngine, FeaturePipeline, ModelEnsemble,
    OnlineTrainer, ModelRegistry, PredictionCalibrator,
    ModelHealthMonitor,
    MLFeature, FeatureVector, MLPrediction, ModelMetadata,
    TrainingSample, DriftReport,
    MLModelType, PredictionDirection, ModelStatus, DriftLevel,
)

from .rl_agent import (
    TradingRLAgent, get_rl_agent,
    RLAction, AgentMode,
    StateEncoding, Experience, AgentStats,
)

from .intelligent_decision_engine import (
    IntelligentDecisionEngine,
    get_intelligent_decision_engine,
    reset_intelligent_decision_engine,
    DecisionAction, DecisionUrgency, MetaDecisionVerdict, FusionMethod,
    TimeFrameSignal, MTFFusionResult, CostBenefitAnalysis,
    DecisionContext, DecisionAuditEntry,
)

__all__ = [
    "DecisionCoordinator",
    "RuleBasedEngine",
    "EnsembleDecisionMaker",
    "DecisionValidator",
    "DecisionQualityEvaluator",
    "ConfidenceCalibrator",
    "MLDecisionEngine",
    "FeaturePipeline",
    "ModelEnsemble",
    "OnlineTrainer",
    "ModelRegistry",
    "PredictionCalibrator",
    "ModelHealthMonitor",
    "MLFeature",
    "FeatureVector",
    "MLPrediction",
    "ModelMetadata",
    "TrainingSample",
    "DriftReport",
    "MLModelType",
    "PredictionDirection",
    "ModelStatus",
    "DriftLevel",
    "TradingRLAgent",
    "get_rl_agent",
    "RLAction",
    "AgentMode",
    "StateEncoding",
    "Experience",
    "AgentStats",
    "IntelligentDecisionEngine",
    "get_intelligent_decision_engine",
    "reset_intelligent_decision_engine",
    "DecisionAction",
    "DecisionUrgency",
    "MetaDecisionVerdict",
    "FusionMethod",
    "TimeFrameSignal",
    "MTFFusionResult",
    "CostBenefitAnalysis",
    "DecisionContext",
    "DecisionAuditEntry",
]
