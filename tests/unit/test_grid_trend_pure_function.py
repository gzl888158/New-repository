"""P32 网格趋势判定纯函数的单元测试 —— 回测/实盘同构锚点。

compute_grid_trend_direction 同时被生产 GridStrategy._detect_grid_trend 与
回测 BacktestEngine.run_grid_with_candles 调用，其行为必须稳定且对脏数据 fail-closed。
"""

import math

from strategies.grid_strategy import compute_grid_trend_direction


def test_flat_market_is_sideways():
    """横盘（价格不变）→ sideways / 0.0。"""
    closes = [100.0] * 25
    direction, strength = compute_grid_trend_direction(closes, atr=0.5)
    assert direction == "sideways"
    assert strength == 0.0


def test_uptrend_detected():
    """稳定单调上行 → up，强度落在 [0.15, 1]。"""
    closes = [100.0 + i * 0.5 for i in range(25)]
    direction, strength = compute_grid_trend_direction(closes, atr=1.0)
    assert direction == "up"
    assert 0.15 <= strength <= 1.0


def test_downtrend_detected():
    """稳定单调下行 → down。"""
    closes = [100.0 - i * 0.5 for i in range(25)]
    direction, strength = compute_grid_trend_direction(closes, atr=1.0)
    assert direction == "down"
    assert 0.15 <= strength <= 1.0


def test_insufficient_bars_sideways():
    """K 线不足 20 根 → sideways（数据不足不做方向倾斜）。"""
    direction, strength = compute_grid_trend_direction([100.0] * 10, atr=0.5)
    assert direction == "sideways"
    assert strength == 0.0


def test_empty_input_sideways():
    assert compute_grid_trend_direction([]) == ("sideways", 0.0)


def test_non_finite_inputs_fail_closed():
    """含 NaN/Inf 的脏数据被剔除；有效样本不足时降级 sideways，不抛异常。"""
    closes = [float("nan")] * 20 + [100.0] * 5
    direction, strength = compute_grid_trend_direction(closes, atr=0.5)
    assert direction == "sideways"
    assert math.isfinite(strength)


def test_high_atr_suppresses_trend_strength():
    """ATR 越大（波动常态）同样斜率的归一化强度越低 —— 大波动中的缓坡不算趋势。"""
    closes = [100.0 + i * 0.2 for i in range(25)]
    _, low_atr_strength = compute_grid_trend_direction(closes, atr=0.3)
    _, high_atr_strength = compute_grid_trend_direction(closes, atr=5.0)
    assert high_atr_strength < low_atr_strength


def test_deterministic_same_input_same_output():
    """同输入确定性输出（回测可复现的前提）。"""
    closes = [100.0 + i * 0.3 for i in range(25)]
    r1 = compute_grid_trend_direction(closes, atr=0.8)
    r2 = compute_grid_trend_direction(closes, atr=0.8)
    assert r1 == r2
