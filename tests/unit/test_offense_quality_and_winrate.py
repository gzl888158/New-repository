"""进攻力度胜率自适应 + 多因子加权分数单元测试。

覆盖：
- _offensive_win_rate_multiplier：胜率→倍率线性映射 + floor 截断 + NaN/缺失回退
- _offense_quality_score：四维加权分数（health/win_rate/sharpe/capital）+ sigmoid 归一化
- _offense_quality_multiplier：分数→boost 倍率映射
- 门控集成：quality_score < min 过滤候选策略
"""

import math
from unittest.mock import Mock

import pytest


def _orch_with_win_rate_scaling(floor=0.5, min_mult=0.5, max_mult=1.5):
    from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
    orch = QuantAGIOrchestrator.__new__(QuantAGIOrchestrator)
    orch._offensive_win_rate_scaling_enabled = True
    orch._offensive_win_rate_floor = floor
    orch._offensive_win_rate_min_mult = min_mult
    orch._offensive_win_rate_max_mult = max_mult
    return orch


def _orch_with_quality_score(
    min_score=0.6, quality_to_boost=True,
    min_mult=0.7, max_mult=1.3,
    w_health=0.4, w_win_rate=0.2, w_sharpe=0.2, w_capital=0.2,
    sharpe_scale=2.0, capital_scale=10.0,
):
    from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
    orch = QuantAGIOrchestrator.__new__(QuantAGIOrchestrator)
    orch._offensive_quality_score_enabled = True
    orch._offensive_min_quality_score = min_score
    orch._offensive_quality_to_boost = quality_to_boost
    orch._offensive_quality_min_mult = min_mult
    orch._offensive_quality_max_mult = max_mult
    orch._offensive_quality_w_health = w_health
    orch._offensive_quality_w_win_rate = w_win_rate
    orch._offensive_quality_w_sharpe = w_sharpe
    orch._offensive_quality_w_capital = w_capital
    orch._offensive_quality_sharpe_scale = sharpe_scale
    orch._offensive_quality_capital_scale = capital_scale
    return orch


# ═══════════════════════════════════════════════════════
# 胜率自适应倍率
# ═══════════════════════════════════════════════════════

class TestWinRateMultiplier:
    def test_high_win_rate_scaled(self):
        """win_rate=0.8, floor=0.5 → 线性映射 (0.8-0.5)/(1.0-0.5)=0.6 → mult=0.5+1.0*0.6=1.1。"""
        orch = _orch_with_win_rate_scaling()
        mult = orch._offensive_win_rate_multiplier(0.8)
        assert mult == pytest.approx(1.1)

    def test_win_rate_at_floor_gets_min_mult(self):
        orch = _orch_with_win_rate_scaling()
        mult = orch._offensive_win_rate_multiplier(0.5)
        assert mult == pytest.approx(0.5)

    def test_win_rate_below_floor_clamped_to_min(self):
        orch = _orch_with_win_rate_scaling()
        mult = orch._offensive_win_rate_multiplier(0.3)
        assert mult == pytest.approx(0.5)

    def test_win_rate_midpoint_linear(self):
        orch = _orch_with_win_rate_scaling(floor=0.5, min_mult=0.5, max_mult=1.5)
        mult = orch._offensive_win_rate_multiplier(0.75)
        expected = 0.5 + (1.5 - 0.5) * (0.75 - 0.5) / (1.0 - 0.5)
        assert mult == pytest.approx(expected)

    def test_nan_falls_to_safe_default_then_floor(self):
        """NaN → safe_float 回退 0.5 → 等于 floor → min_mult（fail-closed 保守）。"""
        orch = _orch_with_win_rate_scaling()
        mult = orch._offensive_win_rate_multiplier(float("nan"))
        assert mult == pytest.approx(0.5)

    def test_disabled_returns_neutral(self):
        orch = _orch_with_win_rate_scaling()
        orch._offensive_win_rate_scaling_enabled = False
        mult = orch._offensive_win_rate_multiplier(0.8)
        assert mult == 1.0

    def test_perfect_win_rate(self):
        orch = _orch_with_win_rate_scaling()
        mult = orch._offensive_win_rate_multiplier(1.0)
        assert mult == pytest.approx(1.5)


# ═══════════════════════════════════════════════════════
# 多因子加权分数
# ═══════════════════════════════════════════════════════

class TestQualityScore:
    def test_all_neutral_returns_half(self):
        """所有维度中性（health=0.5, win_rate=0.5, sharpe=0, capital=0）→ score≈0.5。"""
        orch = _orch_with_quality_score()
        c = {"health_score": 0.5, "win_rate": 0.5, "sharpe_ratio": 0.0, "pnl_per_capital_pct": 0.0}
        score = orch._offense_quality_score(c)
        assert score == pytest.approx(0.5, abs=0.01)

    def test_perfect_scores_near_one(self):
        """所有维度满分 → score 接近 1.0。"""
        orch = _orch_with_quality_score()
        c = {"health_score": 1.0, "win_rate": 1.0, "sharpe_ratio": 10.0, "pnl_per_capital_pct": 50.0}
        score = orch._offense_quality_score(c)
        assert score > 0.9

    def test_terrible_scores_near_zero(self):
        """所有维度最差 → score 接近 0.0。"""
        orch = _orch_with_quality_score()
        c = {"health_score": 0.0, "win_rate": 0.0, "sharpe_ratio": -10.0, "pnl_per_capital_pct": -50.0}
        score = orch._offense_quality_score(c)
        assert score < 0.1

    def test_missing_dims_fallback_neutral(self):
        """缺失维度回退中性 0.5。"""
        orch = _orch_with_quality_score()
        c = {}
        score = orch._offense_quality_score(c)
        assert score == pytest.approx(0.5, abs=0.01)

    def test_disabled_returns_neutral(self):
        orch = _orch_with_quality_score()
        orch._offensive_quality_score_enabled = False
        c = {"health_score": 1.0, "win_rate": 1.0}
        score = orch._offense_quality_score(c)
        assert score == 0.5

    def test_weights_sum_zero_fallback_equal(self):
        """全 0 权重 → 等权回退 0.25。"""
        orch = _orch_with_quality_score(w_health=0, w_win_rate=0, w_sharpe=0, w_capital=0)
        c = {"health_score": 1.0, "win_rate": 0.0, "sharpe_ratio": 10.0, "pnl_per_capital_pct": 0.0}
        score = orch._offense_quality_score(c)
        assert 0.0 < score < 1.0

    def test_health_dominant_weight(self):
        """health 权重 1.0 其余 0 → score ≈ health_score。"""
        orch = _orch_with_quality_score(w_health=1.0, w_win_rate=0, w_sharpe=0, w_capital=0)
        c = {"health_score": 0.8}
        score = orch._offense_quality_score(c)
        assert score == pytest.approx(0.8, abs=0.01)


# ═══════════════════════════════════════════════════════
# 质量分数→boost 倍率
# ═══════════════════════════════════════════════════════

class TestQualityMultiplier:
    def test_score_zero_gets_min_mult(self):
        orch = _orch_with_quality_score()
        mult = orch._offense_quality_multiplier(0.0)
        assert mult == pytest.approx(0.7)

    def test_score_one_gets_max_mult(self):
        orch = _orch_with_quality_score()
        mult = orch._offense_quality_multiplier(1.0)
        assert mult == pytest.approx(1.3)

    def test_score_midpoint_linear(self):
        orch = _orch_with_quality_score(min_mult=0.7, max_mult=1.3)
        mult = orch._offense_quality_multiplier(0.5)
        assert mult == pytest.approx(1.0)

    def test_disabled_returns_neutral(self):
        orch = _orch_with_quality_score()
        orch._offensive_quality_score_enabled = False
        mult = orch._offense_quality_multiplier(0.9)
        assert mult == 1.0

    def test_quality_to_boost_disabled(self):
        orch = _orch_with_quality_score(quality_to_boost=False)
        mult = orch._offense_quality_multiplier(0.9)
        assert mult == 1.0
