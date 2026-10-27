"""全局枚举唯一源回归：MarketRegime 单源化。

债务：MarketRegime 曾在 6 个模块各自定义，成员与取值不一致导致跨模块比较静默失败。
本测试锁定已收敛的两处（risk.dynamic_allocator / strategies.arbitrage_strategy）。
"""
from enum import Enum


def test_market_regime_single_source():
    from core.enums import MarketRegime
    from risk.dynamic_allocator import MarketRegime as AllocatorRegime
    from strategies.arbitrage_strategy import MarketRegime as ArbitrageRegime

    assert AllocatorRegime is MarketRegime
    assert ArbitrageRegime is MarketRegime


def test_market_regime_cross_module_identity():
    from core.enums import MarketRegime
    from strategies.arbitrage_strategy import MarketRegime as ArbitrageRegime

    assert ArbitrageRegime.UNKNOWN is MarketRegime.UNKNOWN
    assert ArbitrageRegime.HIGH_VOLATILITY == MarketRegime.HIGH_VOLATILITY


def test_market_regime_is_enum_and_str_compatible():
    from core.enums import MarketRegime

    assert issubclass(MarketRegime, Enum)
    # 历史代码按字符串字面量比较，必须保持成立
    assert MarketRegime.TRENDING_UP == "trending_up"
    assert MarketRegime.HIGH_VOLATILITY.value == "high_volatility"
    assert MarketRegime("ranging") is MarketRegime.RANGING
