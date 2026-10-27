"""
IntelligentTradingAgent mixin 共享辅助（从 core/intelligent_agent.py 逐字复制）。
主文件保留自有辅助函数副本以保持存量行为不变；模块级枚举/数据类为单一事实源
（主文件 re-export 保持 core.intelligent_agent.X 接口不变），mixin 从这里导入，避免循环依赖。
"""
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional

# 负期望退出/黑名单/学习统计仅基于近 N 小时的成交，避免历史回撤期亏损
# 永久拖累判定（与 alert_evaluator._QUALITY_WINDOW_HOURS 口径一致）。
_LEARNING_WINDOW_HOURS = 24

# P30 最小利润防线：各策略最低止盈目标比例与手续费覆盖倍数。
_MIN_PROFIT_TARGET_PCT = {
    "scalping": 0.003,
    "grid": 0.02,
    "trend": 0.02,
    "arbitrage": 0.02,
}
_MIN_PROFIT_FEE_MULTIPLIER = {
    "scalping": 2.0,
    "grid": 3.0,
    "trend": 4.0,
    "arbitrage": 5.0,
}


# ── 类型安全工具层（企业级：NaN/Inf/非法输入统一防护，JSON 序列化安全） ──
def _safe_float(value: Any, default: float = 0.0) -> float:
    """None / NaN / Inf / 非法字符串 → default。"""
    if value is None:
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return v


def _safe_finite(value: Any, default: float = 0.0) -> float:
    """确保有限，NaN/Inf → default。"""
    return _safe_float(value, default)


def _safe_int(value: Any, default: int = 0) -> int:
    """None / 非法值 → default；float 可降级截断，bool 保留原值。"""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _normalize_weights(weights: Dict[str, float]) -> Dict[str, float]:
    """权重归一化 + NaN/Inf 清洗，确保总和=1、无 NaN，JSON 安全。"""
    cleaned: Dict[str, float] = {}
    for k, v in (weights or {}).items():
        # 过滤空字符串和无效键
        if not k or not isinstance(k, str) or not k.strip():
            continue
        cleaned[k] = max(0.0, _safe_finite(v, 0.0))
    total = sum(cleaned.values())
    if total <= 0:
        n = len(cleaned)
        return {k: (1.0 / n if n > 0 else 0.0) for k in cleaned}
    return {k: v / total for k, v in cleaned.items()}


# ── 模块级枚举/数据类（自 core/intelligent_agent.py 逐字迁移，单一事实源） ──
class MarketRegime(Enum):
    """市场状态分类"""
    STRONG_TREND_UP = "strong_trend_up"       # 强上升趋势
    WEAK_TREND_UP = "weak_trend_up"           # 弱上升趋势
    SIDEWAYS = "sideways"                      # 震荡
    WEAK_TREND_DOWN = "weak_trend_down"       # 弱下降趋势
    STRONG_TREND_DOWN = "strong_trend_down"   # 强下降趋势
    HIGH_VOLATILITY = "high_volatility"        # 高波动
    LOW_VOLATILITY = "low_volatility"          # 低波动
    UNKNOWN = "unknown"


class DecisionLevel(Enum):
    """决策层级"""
    STRATEGY = "strategy"      # 策略级
    SYMBOL = "symbol"          # 币种级
    PORTFOLIO = "portfolio"    # 组合级
    GLOBAL = "global"          # 全局级


class AlertSeverity(Enum):
    """报警严重程度"""
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"
    EMERGENCY = "emergency"


class AgentHealth(Enum):
    """智能体健康状态"""
    HEALTHY = "healthy"
    DEGRADED = "degraded"       # 性能下降但可用
    STALE_DATA = "stale_data"   # 市场数据过期
    OVER_REJECTING = "over_rejecting"  # 拒绝率过高
    RECOVERING = "recovering"   # 自动恢复中


@dataclass
class DecisionStats:
    """决策统计"""
    total_audits: int = 0
    approved: int = 0
    rejected: int = 0
    reduced: int = 0
    delayed: int = 0
    rejection_reasons: Dict[str, int] = field(default_factory=dict)
    last_audit_time: Optional[datetime] = None
    last_approve_time: Optional[datetime] = None
    consecutive_rejections: int = 0
    rejection_rate_1h: float = 0.0
    _recent_actions: deque = field(default_factory=lambda: deque(maxlen=200))


@dataclass
class AgentDecision:
    """智能体决策结果"""
    decision_id: str
    timestamp: datetime
    level: DecisionLevel
    action: str  # approve, reject, reduce, delay, escalate
    reason: str
    confidence: float  # 0-1
    source: str  # 决策来源模块
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class MarketSnapshot:
    """市场快照"""
    symbol: str
    price: float
    volume_24h: float
    change_24h: float
    volatility_24h: float
    regime: MarketRegime
    trend_strength: float  # 0-1, 1=最强趋势
    liquidity_score: float  # 0-1, 1=最流动性
    timestamp: datetime
