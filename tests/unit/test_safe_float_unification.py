"""Phase 1-②：safe_float / safe_finite 唯一源（utils.helpers）一致性回归。

约束：收敛后各模块导出的函数必须是同一个对象（或语义等价包装），
且 None / NaN / Inf / 非法值 → default 的边界行为不得改变。
"""
import math

import pytest


def test_all_modules_reexport_single_source():
    """10 个原重复实现点必须指向 utils.helpers 的同一函数对象。"""
    from utils.helpers import safe_float as base_float, safe_finite as base_finite
    from strategies.state_persistence import safe_float as sp_float
    from core.system_diagnostics import _safe_float as diag_float
    from eval._base import safe_float as eval_float, safe_finite as eval_finite
    from visualize._base import safe_float as viz_float, safe_finite as viz_finite
    from live._base import safe_float as live_float, safe_finite as live_finite
    from risk.strategy_correlation import _safe_float as corr_float
    from risk.allocation_agent import _finite as alloc_float
    from risk.profit_optimizer import _finite as profit_float
    from execution.order_persistence import _safe_float as order_float

    for fn in (sp_float, diag_float, eval_float, viz_float, live_float,
               corr_float, alloc_float, profit_float, order_float):
        assert fn is base_float
    for fn in (eval_finite, viz_finite, live_finite):
        assert fn is base_finite


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), float("-inf"),
                                 "not a number", [], {}])
def test_bad_values_fallback_to_default(bad):
    from utils.helpers import safe_float, safe_finite
    from live._base import safe_float as live_float
    from execution.order_persistence import _safe_float as order_float

    assert safe_float(bad) == 0.0
    assert safe_finite(bad) == 0.0
    assert safe_float(bad, 2.5) == 2.5
    assert live_float(bad, 2.5) == 2.5
    # order_persistence 侧固定 fail-closed 归零，与统一实现一致
    assert order_float(bad) == 0.0


def test_valid_values_preserved():
    from utils.helpers import safe_float, safe_finite
    from risk.strategy_correlation import _safe_float as corr_float
    from risk.allocation_agent import _finite as alloc_float
    from risk.profit_optimizer import _finite as profit_float

    for fn in (safe_float, corr_float, alloc_float, profit_float):
        assert fn(3.14) == 3.14
        assert fn("2.5") == 2.5
        assert fn(-10) == -10.0
    assert safe_finite(1.0) == 1.0


def test_risk_budget_engine_rejects_bool():
    """risk_budget_engine 保留 bool 拒绝语义（fail-closed，不把 True 当 1.0 放大预算）。"""
    from risk.risk_budget_engine import _safe_float as rsf

    assert rsf(True) == 0.0
    assert rsf(False) == 0.0
    assert rsf(True, 7.0) == 7.0
    assert rsf(1.5) == 1.5
    assert rsf(None) == 0.0
    assert rsf(float("nan"), 3.0) == 3.0
    assert math.isfinite(rsf(float("inf")))
