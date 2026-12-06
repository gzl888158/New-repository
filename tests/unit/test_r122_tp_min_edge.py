"""r122: 阶梯止盈最小净边际校验——TP 距离 < N×taker 往返费则不发单（红证先行）。

背景：MFE p50 仅 0.37%，taker 往返 ~0.1% 再加滑点 p90 0.17%/侧；距离过近的
TP 档被费用/滑点吃掉，落袋为负期望。方案：每档 TP 距离 < min_tp_cost_mult ×
2 × taker_fee 时跳过挂单（默认保守 3×，配置 adaptive_tp_sl.min_tp_cost_mult）。
"""
import pytest

from core.conditional_order_manager import ConditionalOrderManager


def _mgr(taker=0.0005, mult=3.0):
    m = object.__new__(ConditionalOrderManager)
    m.config = {
        "execution": {"taker_fee": taker},
        "adaptive_tp_sl": {"min_tp_cost_mult": mult},
    }
    return m


def test_min_edge_is_round_trip_times_multiplier():
    assert _mgr()._min_tp_stage_edge_pct() == pytest.approx(0.003)


def test_stage_below_min_edge_rejected():
    m = _mgr()
    assert m._tp_stage_edge_ok(100.0, 100.2) is False   # 0.2% < 0.3%
    assert m._tp_stage_edge_ok(100.0, 100.4) is True    # 0.4% ≥ 0.3%


def test_disabled_when_multiplier_zero():
    m = _mgr(mult=0.0)
    assert m._tp_stage_edge_ok(100.0, 100.01) is True


def test_short_side_distance_uses_absolute_value():
    m = _mgr()
    assert m._tp_stage_edge_ok(100.0, 99.8) is False
    assert m._tp_stage_edge_ok(100.0, 99.5) is True
