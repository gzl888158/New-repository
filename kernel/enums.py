"""全局枚举唯一源。

只收敛"成员与取值完全一致"的部分；分类学不同的体制枚举（market_regime_engine
的 BULLISH/BEARISH+资金费率、intelligent_agent 的五态、market_regime_detector
的 high_vol 取值、slippage_optimizer 的波动率档）保留原位，避免强行合并改变行为。
"""
from enum import Enum


class MarketRegime(str, Enum):
    """市场状态（轻量版）。继承 str 以兼容历史代码按字符串字面量比较的用法。"""
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    BREAKOUT = "breakout"
    BREAKDOWN = "breakdown"
    REVERSAL = "reversal"
    RANGING = "ranging"
    HIGH_VOLATILITY = "high_volatility"
    LOW_VOLATILITY = "low_volatility"
    UNKNOWN = "unknown"


__all__ = ["MarketRegime"]
