"""决策模块包：生产级多源信号融合与风控校验组件。

本模块集成到 signal_processor.py 的信号处理流水线中，提供：
- MLDecisionEngine: 基于机器学习的预测与漂移检测
- EnsembleDecisionMaker: 多策略信号加权融合与多样性度量
- DecisionValidator: 硬风控限额、合约规格与凯利准则校验
- ConfidenceCalibrator: 历史准确度驱动的置信度校准

关于 DecisionCoordinator / RuleBasedEngine / IntelligentDecisionEngine / TradingRLAgent：
这四个类仍由 orchestration/scheduler/_config_builder.py 在启动时实例化并接入运行时
（decision_coordinator / rule_engine / intelligent_decision_engine / rl_agent），因此
不在此包顶层 re-export 中列出——本包的公开 API 面只覆盖当前决策管线的核心组件。
对应 dashboard 旧 HTTP 路由已返回 410 Gone（见 dashboard/{coordinator,rule_engine,rl,decision}_routes.py），
需要访问类实例请直接 `from decision.xxx import Yyy`。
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
