"""#51：熔断冷却按故障范围分级——单标的短停（300s）、多标的全停（1800s）。

现状：`_tier_cooldown_seconds=1800` 单一全局值，仅 tier3 有冷却、不按故障范围分级。
修法：新增 `_tier_cooldown_single_symbol=300` + `_classify_tier_fault_scope(position_count)`
+ `_tier_cooldown_for(scope)`；tier3 触发时按持仓数判 single/multi，冷却按范围取。

改前必红：helper 不存在（AttributeError）。
"""
import pytest

from risk.global_risk import GlobalRiskControl


def _gr():
    gr = GlobalRiskControl.__new__(GlobalRiskControl)
    gr._tier_cooldown_seconds = 1800
    gr._tier_cooldown_single_symbol = 300
    return gr


def test_tier_cooldown_graded_by_scope():
    gr = _gr()
    assert gr._tier_cooldown_for("single") == 300
    assert gr._tier_cooldown_for("multi") == 1800


def test_tier_fault_scope_classification():
    gr = _gr()
    assert gr._classify_tier_fault_scope(1) == "single"
    assert gr._classify_tier_fault_scope(3) == "multi"
    assert gr._classify_tier_fault_scope(0) == "multi"  # 无持仓不缩短冷却（保守）
