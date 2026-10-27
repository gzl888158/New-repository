"""factor_metrics 标准化指标测试（P0-3）。"""
import math

import pytest

from analysis.multi_factor.factor_metrics import (
    half_life,
    ic,
    icir,
    monotonicity,
    quantile_returns,
    summarize,
    turnover,
)


class TestIC:
    def test_perfect_positive_rank_correlation(self):
        assert ic([1, 2, 3, 4, 5], [10, 20, 30, 40, 50]) == pytest.approx(1.0)

    def test_perfect_negative_rank_correlation(self):
        assert ic([1, 2, 3, 4, 5], [50, 40, 30, 20, 10]) == pytest.approx(-1.0)

    def test_constant_input_returns_zero(self):
        assert ic([1, 1, 1], [1, 2, 3]) == 0.0

    def test_icir_uses_mean_over_std(self):
        assert icir([0.1, 0.3]) == pytest.approx(2.0)
        assert icir([0.2]) == 0.0


class TestQuantileMetrics:
    def test_quantiles_are_monotonic_for_ordered_factor(self):
        returns = quantile_returns([1, 2, 3, 4, 5], [1, 2, 3, 4, 5], buckets=5)
        assert returns == pytest.approx([1, 2, 3, 4, 5])
        assert monotonicity([1, 2, 3, 4, 5], [1, 2, 3, 4, 5], buckets=5) == pytest.approx(1.0)

    def test_turnover_is_one_minus_overlap(self):
        assert turnover(["a", "b"], ["b", "c"]) == pytest.approx(0.5)
        assert turnover(["a", "b"], ["a", "b"]) == 0.0
        assert turnover([], []) == 0.0


class TestHalfLife:
    def test_short_series_returns_zero(self):
        assert half_life([0.1, 0.2]) == 0.0

    def test_negative_autocorrelation_returns_zero(self):
        assert half_life([1, 2, 1, 2, 1, 2]) == 0.0

    def test_positive_persistence_is_finite_and_positive(self):
        hl = half_life([1, 2, 4, 3, 6, 5, 8, 7, 10, 9])
        assert 0.0 < hl < 100.0
        assert hl == pytest.approx(-math.log(2) / math.log(0.8), rel=0.5)


class TestSummarize:
    def test_summary_is_json_safe(self):
        out = summarize(
            [1, 2, 3, 4, 5], [1, 2, 3, 4, 5],
            ic_series=[0.1, 0.2, 0.15, 0.3],
            prev_top=["a", "b"], cur_top=["b", "c"],
        )
        assert set(out) == {"ic", "quantile_returns", "monotonicity", "icir", "half_life", "turnover"}
        assert all(math.isfinite(v) for v in out["quantile_returns"])
        assert math.isfinite(out["ic"])
