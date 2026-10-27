"""#20 趋势阶段识别器单测：4 阶段 + 边界 + fail-open。"""
import pytest
from analysis.trend_phase import (
    TrendPhase,
    detect_adx_turning,
    detect_rsi_divergence,
    classify_trend_phase,
    phase_to_weight_adjustment,
    phase_to_summary,
)


class TestAdxTurning:
    def test_turning_down(self):
        assert detect_adx_turning(35.0, 38.0) is True

    def test_not_turning(self):
        assert detect_adx_turning(38.0, 35.0) is False

    def test_flat(self):
        assert detect_adx_turning(35.0, 35.5) is False

    def test_none_values(self):
        assert detect_adx_turning(None, 30.0) is False
        assert detect_adx_turning(30.0, None) is False

    def test_nan_values(self):
        assert detect_adx_turning(float("nan"), 30.0) is False


class TestRsiDivergence:
    def test_top_divergence_long(self):
        # 价格新高 120>100，RSI 未新高 65<70 → 顶背离
        assert detect_rsi_divergence(120, 100, 65, 70, "long") is True

    def test_no_divergence_long(self):
        # 价格新高 RSI 也新高 → 无背离
        assert detect_rsi_divergence(120, 100, 75, 70, "long") is False

    def test_bottom_divergence_short(self):
        # 价格新低 80<100，RSI 未新低 35>30 → 底背离
        assert detect_rsi_divergence(80, 100, 35, 30, "short") is True

    def test_no_divergence_short(self):
        assert detect_rsi_divergence(80, 100, 25, 30, "short") is False

    def test_invalid_direction(self):
        assert detect_rsi_divergence(120, 100, 65, 70, "sideways") is False

    def test_none_prices(self):
        assert detect_rsi_divergence(None, 100, 65, 70, "long") is False


class TestClassifyTrendPhase:
    # 衰竭期（最高优先级）
    def test_exhausting(self):
        # ADX 38→35（拐头），价格新高但 RSI 背离
        result = classify_trend_phase(
            adx_now=35, adx_prev=38, plus_di=30, minus_di=20,
            rsi_now=65, rsi_prev=70, price_now=120, price_prev=100,
            direction="long",
        )
        assert result == TrendPhase.EXHAUSTING

    # 启动期
    def test_breakout(self):
        # ADX 上升 20→25，<30，DI 差值 <5
        result = classify_trend_phase(
            adx_now=25, adx_prev=20, plus_di=22, minus_di=18,
            rsi_now=55, rsi_prev=50, price_now=105, price_prev=100,
            direction="long",
        )
        assert result == TrendPhase.BREAKOUT

    # 加速期
    def test_accelerating(self):
        # ADX>30，DI 差值>=5
        result = classify_trend_phase(
            adx_now=35, adx_prev=33, plus_di=35, minus_di=25,
            rsi_now=60, rsi_prev=58, price_now=110, price_prev=105,
            direction="long",
        )
        assert result == TrendPhase.ACCELERATING

    # 持续期
    def test_continuing(self):
        # ADX 稳定（变化<1），>=25
        result = classify_trend_phase(
            adx_now=28, adx_prev=28, plus_di=30, minus_di=20,
            rsi_now=55, rsi_prev=55, price_now=100, price_prev=100,
            direction="long",
        )
        assert result == TrendPhase.CONTINUING

    # 未知（ADX<=0）
    def test_unknown_zero_adx(self):
        result = classify_trend_phase(
            adx_now=0, adx_prev=25, plus_di=30, minus_di=20,
            rsi_now=55, rsi_prev=50, price_now=100, price_prev=100,
            direction="long",
        )
        assert result == TrendPhase.UNKNOWN

    # 未知（ADX 上升但低于 20）
    def test_unknown_low_adx(self):
        result = classify_trend_phase(
            adx_now=18, adx_prev=15, plus_di=22, minus_di=18,
            rsi_now=55, rsi_prev=50, price_now=102, price_prev=100,
            direction="long",
        )
        assert result == TrendPhase.UNKNOWN

    # 衰竭优先于启动
    def test_exhausting_over_breakout(self):
        # ADX 25→22（拐头），RSI 背离 → 应判衰竭而非启动
        result = classify_trend_phase(
            adx_now=22, adx_prev=25, plus_di=20, minus_di=17,
            rsi_now=60, rsi_prev=65, price_now=120, price_prev=100,
            direction="long",
        )
        assert result == TrendPhase.EXHAUSTING

    # 空头衰竭
    def test_exhausting_short(self):
        # ADX 拐头，价格新低但 RSI 底背离
        result = classify_trend_phase(
            adx_now=35, adx_prev=38, plus_di=20, minus_di=30,
            rsi_now=35, rsi_prev=30, price_now=80, price_prev=100,
            direction="short",
        )
        assert result == TrendPhase.EXHAUSTING

    # 空头启动
    def test_breakout_short(self):
        result = classify_trend_phase(
            adx_now=25, adx_prev=20, plus_di=18, minus_di=22,
            rsi_now=45, rsi_prev=50, price_now=95, price_prev=100,
            direction="short",
        )
        assert result == TrendPhase.BREAKOUT


class TestWeightAdjustment:
    def test_breakout_boost(self):
        assert phase_to_weight_adjustment(TrendPhase.BREAKOUT) == 1.2

    def test_exhausting_reduce(self):
        assert phase_to_weight_adjustment(TrendPhase.EXHAUSTING) == 0.3

    def test_continuing_neutral(self):
        assert phase_to_weight_adjustment(TrendPhase.CONTINUING) == 1.0

    def test_unknown_neutral(self):
        assert phase_to_weight_adjustment(TrendPhase.UNKNOWN) == 1.0


class TestSummary:
    def test_exhausting_summary(self):
        s = phase_to_summary(TrendPhase.EXHAUSTING)
        assert s["phase"] == "exhausting"
        assert s["weight_adjustment"] == 0.3
        assert "衰竭" in s["description"]

    def test_unknown_summary(self):
        s = phase_to_summary(TrendPhase.UNKNOWN)
        assert s["phase"] == "unknown"
        assert s["weight_adjustment"] == 1.0
