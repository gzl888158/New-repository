"""#23+#24 趋势信号增强过滤器单元测试。"""
from analysis.trend_filter import (
    MtfAlignment,
    check_mtf_alignment,
    adjust_signal_by_phase_and_mtf,
)


class TestCheckMtfAlignment:
    def test_all_bull(self):
        assert check_mtf_alignment(
            {"15m": "bull", "1h": "bull", "4h": "bull"}
        ) == MtfAlignment.ALIGNED_BULL

    def test_all_bear(self):
        assert check_mtf_alignment(
            {"15m": "bear", "1h": "bear", "4h": "bear"}
        ) == MtfAlignment.ALIGNED_BEAR

    def test_mixed_bull_bear(self):
        result = check_mtf_alignment(
            {"15m": "bull", "1h": "bear", "4h": "bull"}
        )
        assert result == MtfAlignment.MIXED

    def test_neutral_only(self):
        result = check_mtf_alignment(
            {"15m": "neutral", "1h": "neutral", "4h": "neutral"}
        )
        assert result == MtfAlignment.INSUFFICIENT

    def test_missing_periods(self):
        assert check_mtf_alignment({"15m": "bull"}) == MtfAlignment.INSUFFICIENT

    def test_none(self):
        assert check_mtf_alignment(None) == MtfAlignment.INSUFFICIENT

    def test_empty_dict(self):
        assert check_mtf_alignment({}) == MtfAlignment.INSUFFICIENT

    def test_alias_variants(self):
        """bullish/bearish/up/down 别名应被识别。"""
        assert check_mtf_alignment(
            {"15m": "bullish", "1h": "up", "4h": "bull"}
        ) == MtfAlignment.ALIGNED_BULL
        assert check_mtf_alignment(
            {"15m": "bearish", "1h": "down", "4h": "bear"}
        ) == MtfAlignment.ALIGNED_BEAR

    def test_bull_neutral_mixed(self):
        """bull+neutral（无 bear）→ 非 MIXED（无方向冲突）。"""
        result = check_mtf_alignment(
            {"15m": "bull", "1h": "neutral", "4h": "bull"}
        )
        # 有 bull 但无 bear，不全 bull → 不满足 ALIGNED 也不满足 MIXED
        assert result == MtfAlignment.INSUFFICIENT

    def test_two_periods_all_bull(self):
        """2 个周期方向一致也应判为 ALIGNED。"""
        assert check_mtf_alignment(
            {"5m": "bull", "15m": "bull"}
        ) == MtfAlignment.ALIGNED_BULL

    def test_nonstandard_timeframes(self):
        """时间周期无关：5m+15m+1h 也能正确判断。"""
        assert check_mtf_alignment(
            {"5m": "bull", "15m": "bull", "1h": "bull"}
        ) == MtfAlignment.ALIGNED_BULL
        assert check_mtf_alignment(
            {"5m": "bull", "15m": "bear", "1h": "bull"}
        ) == MtfAlignment.MIXED


class TestAdjustSignalByPhaseAndMtf:
    def test_exhausting_rejects_new_position(self):
        """衰竭期拒绝开新仓——核心防追涨杀跌。"""
        result = adjust_signal_by_phase_and_mtf(
            weight=0.8, reason="突破", trend_phase="exhausting",
            mtf_trend=None, is_new_position=True
        )
        assert result is None

    def test_exhausting_allows_add_position(self):
        """衰竭期加仓不拒绝，但降权到 0.3。"""
        result = adjust_signal_by_phase_and_mtf(
            weight=0.8, reason="延续", trend_phase="exhausting",
            mtf_trend=None, is_new_position=False
        )
        assert result is not None
        assert abs(result["weight"] - 0.8 * 0.3) < 1e-9

    def test_breakout_boost(self):
        result = adjust_signal_by_phase_and_mtf(
            weight=0.5, reason="启动", trend_phase="breakout",
            mtf_trend=None, is_new_position=True
        )
        assert result is not None
        assert abs(result["weight"] - 0.5 * 1.2) < 1e-9

    def test_mtf_mixed_halves_weight(self):
        result = adjust_signal_by_phase_and_mtf(
            weight=0.6, reason="趋势", trend_phase="continuing",
            mtf_trend={"15m": "bull", "1h": "bear", "4h": "bull"},
            is_new_position=True
        )
        assert result is not None
        assert abs(result["weight"] - 0.6 * 0.5) < 1e-9

    def test_mtf_aligned_boosts_weight(self):
        result = adjust_signal_by_phase_and_mtf(
            weight=0.5, reason="趋势", trend_phase="continuing",
            mtf_trend={"15m": "bull", "1h": "bull", "4h": "bull"},
            is_new_position=True
        )
        assert result is not None
        assert abs(result["weight"] - 0.5 * 1.15) < 1e-9

    def test_weight_capped_at_1(self):
        """breakout(1.2) × aligned(1.15) × weight=0.8 = 1.104 → 截断 1.0。"""
        result = adjust_signal_by_phase_and_mtf(
            weight=0.8, reason="突破", trend_phase="breakout",
            mtf_trend={"15m": "bull", "1h": "bull", "4h": "bull"},
            is_new_position=True
        )
        assert result is not None
        assert result["weight"] == 1.0

    def test_fail_open_no_metadata(self):
        """phase/mtf 均缺失时不调整。"""
        result = adjust_signal_by_phase_and_mtf(
            weight=0.7, reason="趋势", trend_phase=None,
            mtf_trend=None, is_new_position=True
        )
        assert result is not None
        assert result["weight"] == 0.7
        assert result["reason"] == "趋势"

    def test_reason_appended(self):
        """调整后 reason 应附带阶段/MTF 标注。"""
        result = adjust_signal_by_phase_and_mtf(
            weight=0.5, reason="趋势", trend_phase="breakout",
            mtf_trend={"15m": "bull", "1h": "bear", "4h": "bull"},
            is_new_position=True
        )
        assert result is not None
        assert "阶段=breakout" in result["reason"]
        assert "MTF冲突" in result["reason"]

    def test_exhausting_case_insensitive(self):
        """EXHAUSTING / Exhausting 均匹配。"""
        result = adjust_signal_by_phase_and_mtf(
            weight=0.5, reason="r", trend_phase="EXHAUSTING",
            mtf_trend=None, is_new_position=True
        )
        assert result is None
