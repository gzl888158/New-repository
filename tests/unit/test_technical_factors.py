"""P1-② 因子库扩展测试：技术因子产出 / 总数达 30 / 方向一致。"""
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from analysis.multi_factor.technical_factors import (
    TECHNICAL_FACTOR_META, compute_technical_factors,
)


def _price_data(stocks=("A", "B"), days=130):
    idx = pd.MultiIndex.from_tuples(
        [(s, datetime(2026, 1, 1) + timedelta(days=i))
         for s in stocks for i in range(days)],
        names=["stock", "date"],
    )
    rng = np.random.default_rng(42)
    n = len(idx)
    close = 100 * np.cumprod(1 + rng.normal(0.0005, 0.02, n))
    high = close * (1 + np.abs(rng.normal(0, 0.01, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.01, n)))
    vol = rng.integers(1000, 100000, n).astype(float)
    turnover = rng.uniform(0.5, 5.0, n)
    return pd.DataFrame({"open": close, "high": high, "low": low,
                         "close": close, "volume": vol, "turnover": turnover},
                        index=idx)


class TestTechnicalFactors:
    def test_outputs_all_meta_factors(self):
        df = compute_technical_factors(_price_data())
        assert set(df.columns) == set(TECHNICAL_FACTOR_META.keys())
        assert len(df.columns) == 21

    def test_factor_values_in_range(self):
        df = compute_technical_factors(_price_data())
        # 动量/反转/趋势类应为收益率（约 -1..1）
        for col in ("momentum_60d", "reversal_5d", "ma_ratio_5_20", "price_strength"):
            assert df[col].abs().max() < 5.0, col
        # 波动率 > 0
        assert (df["volatility_60d"] > 0).all()
        # high_low_position 在 0-1
        assert df["high_low_position"].between(0, 1).all()

    def test_short_data_returns_nan(self):
        df = compute_technical_factors(_price_data(days=10))
        # 长窗口因子在数据不足时为 NaN
        assert df["momentum_120d"].isna().all()
        assert df["volatility_120d"].isna().all()

    def test_empty_input(self):
        assert compute_technical_factors(pd.DataFrame()).empty
        assert compute_technical_factors(None).empty

    def test_meta_count_matches_columns(self):
        assert len(TECHNICAL_FACTOR_META) == 21
        # 方向均为 ±1
        assert all(d in (1, -1) for _, d in TECHNICAL_FACTOR_META.values())

    def test_factor_engine_total_reaches_30(self):
        from analysis.multi_factor.factor_engine import FactorEngine
        eng = FactorEngine()
        # 原 9 + 扩展 21 = 30
        assert len(eng.factor_meta) == 30
        # 扩展因子的方向与 meta 一致
        for name, (cat, direction) in TECHNICAL_FACTOR_META.items():
            assert eng.get_factor_direction(name) == direction
