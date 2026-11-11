"""O5: grid 方向偏置（对称化）与买侧质量门自适应的单元测试。

既有机制只在强下跌（bias=-1）时调整：买侧 +0.03、做空溢价 0.10→0.05。
O5a 对称化：强上涨（bias=+1）时买侧 -relief、做空溢价 +penalty（抑制上行 drift
中的逆势空单，降低 post_only 被穿越秒撤的概率）。
O5b: 资本层放松量对称接入买侧（原仅卖侧），并加 buy_threshold_floor 下限保护。
"""

import time

from strategies.grid_strategy import GridStrategy


def _make_target(enabled=True, relaxation=0.0):
    """绕过重型 __init__，仅装配阈值计算所需状态。"""
    g = object.__new__(GridStrategy)
    g._min_signal_quality = 0.35
    g._high_risk_quality_margin = 0.0
    g._sell_signal_quality_cap = 0.85
    g._directional_bias_enabled = enabled
    g._directional_bias_strength = 0.015
    g._directional_bias_penalty = 0.10
    g._directional_bias_relief = 0.03
    g._buy_threshold_floor = 0.30
    g._trend_bias_cache = {}
    g._trend_bias_cache_ts = {}
    g._trend_bias_cache_ttl = 300
    if relaxation > 0:
        class _Ctrl:
            def get_signal_relaxation(self):
                return relaxation
        g._adaptive_controller = _Ctrl()
    else:
        g._adaptive_controller = None
    return g


def _set_bias(g, direction, strength, age_sec=0.0):
    g._trend_bias_cache["SUI-USDT-SWAP"] = {"direction": direction, "strength": strength}
    g._trend_bias_cache_ts["SUI-USDT-SWAP"] = time.time() - age_sec


def test_no_bias_baseline():
    """无 bias 缓存：买 0.35 / 卖 0.45（原行为）。"""
    g = _make_target()
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.35) < 1e-9
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.45) < 1e-9


def test_downtrend_existing_behavior_preserved():
    """强下跌：买 +0.03、做空溢价降 0.05（既有行为不变）。"""
    g = _make_target()
    _set_bias(g, -1, 0.02)
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.38) < 1e-9
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.40) < 1e-9


def test_uptrend_relaxes_buy():
    """O5a: 强上涨买侧 -0.03 → 0.32。"""
    g = _make_target()
    _set_bias(g, 1, 0.02)
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.32) < 1e-9


def test_uptrend_penalizes_sell():
    """O5a: 强上涨做空溢价 +0.10 → 0.55，抑制逆势空单。"""
    g = _make_target()
    _set_bias(g, 1, 0.02)
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.55) < 1e-9


def test_weak_trend_no_adjustment():
    """强度不足（<=0.015）不加减。"""
    g = _make_target()
    _set_bias(g, 1, 0.010)
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.35) < 1e-9
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.45) < 1e-9


def test_relaxation_applies_to_buy_side():
    """O5b: 资本层放松量 0.05 对称接入买侧（原仅卖侧）。"""
    g = _make_target(relaxation=0.05)
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.30) < 1e-9
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.40) < 1e-9


def test_buy_floor_clamp():
    """O5b: 买侧放宽下限 0.30 保护（大放松量 + 上涨 relief 不穿透）。"""
    g = _make_target(relaxation=0.20)
    _set_bias(g, 1, 0.02)
    # 0.35 - 0.03 - 0.20 = 0.12 → 钳到 0.30
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.30) < 1e-9


def test_sell_cap_clamp_with_uptrend_penalty():
    """O5a 加严后仍受 sell_signal_quality_cap=0.85 上限约束。"""
    g = _make_target()
    g._high_risk_quality_margin = 0.30  # 高风险时段叠加
    _set_bias(g, 1, 0.02)
    # 0.35 + (0.10+0.10) + 0.30 = 0.85 → 恰好封顶
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.85) < 1e-9


def test_disabled_flag_restores_asymmetric_legacy():
    """开关关闭：强上涨不加减（回到原非对称行为）。"""
    g = _make_target(enabled=False)
    _set_bias(g, 1, 0.02)
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.35) < 1e-9
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.45) < 1e-9


def test_stale_bias_no_adjustment():
    """bias 缓存过期（>300s）→ fail-closed 不加减。"""
    g = _make_target()
    _set_bias(g, 1, 0.02, age_sec=400)
    assert abs(g._effective_buy_threshold("SUI-USDT-SWAP") - 0.35) < 1e-9
    assert abs(g._effective_sell_threshold("SUI-USDT-SWAP") - 0.45) < 1e-9
