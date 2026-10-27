from types import ModuleType

from core.strategy_loader import StrategyDiscovery


def test_discovery_skips_strategy_base_without_an_inferred_name():
    module = ModuleType("strategies.base")
    strategy_base = type(
        "StrategyBase",
        (),
        {"__module__": module.__name__},
    )
    module.StrategyBase = strategy_base

    discovered = StrategyDiscovery._extract_from_module(
        module,
        module.__name__,
        "",
    )

    assert discovered == []
