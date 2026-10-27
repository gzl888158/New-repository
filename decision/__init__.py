"""决策模块包：生产级多源信号融合与风控校验组件。

本模块集成到 signal_processor.py 的信号处理流水线中，提供：
- MLDecisionEngine: 基于机器学习的预测与漂移检测
- EnsembleDecisionMaker: 多策略信号加权融合与多样性度量
- DecisionValidator: 硬风控限额、合约规格与凯利准则校验
- ConfidenceCalibrator: 历史准确度驱动的置信度校准

已废弃（deprecated）且不再从本包导出：DecisionCoordinator / RuleBasedEngine /
IntelligentDecisionEngine / TradingRLAgent。生产链路不再使用它们，对应 dashboard
路由已返回 410 Gone；如需诊断请直接导入其子模块，但这不受兼容性保证。
"""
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
    RLAction, AgentMode,
    StateEncoding, Experience, AgentStats,
)

from .intelligent_decision_engine import (
    DecisionAction, DecisionUrgency, MetaDecisionVerdict, FusionMethod,
    TimeFrameSignal, MTFFusionResult, CostBenefitAnalysis,
    DecisionContext, DecisionAuditEntry,
)

__all__ = [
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
    "RLAction",
    "AgentMode",
    "StateEncoding",
    "Experience",
    "AgentStats",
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
