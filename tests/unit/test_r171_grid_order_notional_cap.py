"""r171 / 资金分配与利用率：网格单笔绝对名义上限。

背景（只读取证）：
- `grid_strategy/_grid_order.py` 的单笔上限 = 权益 × `risk.max_symbol_position_ratio` × 0.95。
- 21U 权益时 0.3×21×0.95≈6.0U，与 r160 签字的 5–6U 带一致；
- 充值后权益 50.3U，同一公式变成 ≈14.34U（16:03–16:32 日志实测
  `capped qty ... (nominal 21.38>14.34)`），单笔敞口在无配置变更的情况下放大 2.4 倍。

修法：新增绝对帽 `strategies.grid.max_order_notional_usdt`；未显式配置时回退
`adaptive_position_sizing.max_order_usdt`（当前 6.0），跨权益保持恒定。0/缺省
且无共享帽时保持旧行为。
"""
import inspect

import pytest

from strategies.grid_strategy._grid_order import (
    GridOrderMixin,
    cap_quantity_to_notional,
    resolve_grid_order_notional_cap,
)


def _cfg(explicit=None, shared=6.0):
    grid = {}
    if explicit is not None:
        grid["max_order_notional_usdt"] = explicit
    aps = {}
    if shared is not None:
        aps["max_order_usdt"] = shared
    return {"strategies": {"grid": grid}, "adaptive_position_sizing": aps}


def test_explicit_cap_wins_over_shared_cap():
    assert resolve_grid_order_notional_cap(_cfg(explicit=9.0, shared=6.0)) == 9.0


def test_shared_cap_is_default_when_explicit_absent():
    assert resolve_grid_order_notional_cap(_cfg(explicit=None, shared=6.0)) == 6.0


@pytest.mark.parametrize("explicit", [0, 0.0, -1, "", "bad", None])
def test_invalid_or_zero_explicit_falls_back_to_shared(explicit):
    assert resolve_grid_order_notional_cap(_cfg(explicit=explicit, shared=6.0)) == 6.0


def test_no_cap_configured_keeps_legacy_behavior():
    assert resolve_grid_order_notional_cap(_cfg(explicit=None, shared=None)) == 0.0


def test_within_cap_is_unchanged():
    qty, status = cap_quantity_to_notional(10.0, 0.58, 1.0, 6.0, 5.0)
    assert status == "within_cap"
    assert qty == 10.0


def test_no_cap_returns_original():
    qty, status = cap_quantity_to_notional(100.0, 0.58, 1.0, 0.0, 5.0)
    assert status == "no_cap"
    assert qty == 100.0


def test_over_cap_is_floored_and_never_exceeds_cap():
    # 24.7 × 0.5818 = 14.37U（50U 权益下日志同型）
    qty, status = cap_quantity_to_notional(24.7, 0.5818, 1.0, 6.0, 5.0)
    assert status == "capped"
    assert qty == 10.0
    assert qty * 0.5818 <= 6.0


def test_cap_rounding_never_crosses_boundary():
    qty, status = cap_quantity_to_notional(171.4, 0.0966, 0.1, 6.0, 5.0)
    assert status == "capped"
    assert qty * 0.0966 <= 6.0
    # 向下取整后仍满足最小名义
    assert qty * 0.0966 >= 5.0


def test_cap_below_min_lot_is_rejected():
    # 最小手数 100，6U / 0.58 只够 10 手 → 不足一手，必须跳过
    qty, status = cap_quantity_to_notional(24.7, 0.58, 100.0, 6.0, 5.0)
    assert status == "below_min"
    assert qty == 0.0


def test_cap_below_min_notional_is_rejected():
    # 9 手 × 0.58 = 5.22U < min_notional 6.0 → 跳过而不是放大越帽
    qty, status = cap_quantity_to_notional(24.7, 0.58, 1.0, 5.5, 6.0)
    assert status == "below_min"
    assert qty == 0.0


def test_trigger_grid_order_is_wired_to_the_cap():
    """静态复核：下单主路径必须调用解析器与裁剪函数，防止只加工具不接线。"""
    source = inspect.getsource(GridOrderMixin._trigger_grid_order)
    assert "resolve_grid_order_notional_cap" in source
    assert "cap_quantity_to_notional" in source
