"""r132 B1 验收口径（拍板选项 A）：rank/decile 正式验收，hit_rate 降为信息项。

30 天回放实测（docs/ops/trend_scan_backtest_*，2026-12-07）：
hit_rate=52.76%、strong=50.26%、decile_spread=+2.1603%、flips=1.10 —— 旧口径
（hit>=55% 参与退出码）判 FAIL，实为口径错配：扫描器的用途是排序选币（Top
decile 跑赢 Bottom decile），不是逐样本方向预言。2026-12-08 拍板选项 A：
退出码只看 decile_spread_ok && flips_ok；hit_rate 保留展示、不再决定 PASS/FAIL。
"""
import sys
import os

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from scripts.validate_trend_scan import acceptance_verdict  # noqa: E402


def test_live_30d_numbers_now_pass():
    """12-07 实盘回放的那组数：新口径必须 PASS（这是本次拍板的直接对象）。"""
    v = acceptance_verdict(hit_rate=0.5276, strong_hit=0.5026,
                           decile_spread=0.021603, avg_daily_flips=1.10)
    assert v["acceptance_ok"] is True
    # 信息项如实反映：旧门槛不达标，但不再影响验收
    assert v["hit_rate_all_ok"] is False
    assert v["hit_rate_ok"] is False


def test_high_hit_rate_cannot_rescue_bad_ranking():
    """命中率再高，排序区分度 <= 0 也必须 FAIL——正式验收是 rank/decile。"""
    v = acceptance_verdict(hit_rate=0.72, strong_hit=0.70,
                           decile_spread=0.0, avg_daily_flips=1.0)
    assert v["acceptance_ok"] is False


@pytest.mark.parametrize("flips", [6.01, 7.0, 12.5])
def test_flip_churn_fails_even_with_spread(flips):
    v = acceptance_verdict(hit_rate=0.60, strong_hit=0.60,
                           decile_spread=0.01, avg_daily_flips=flips)
    assert v["acceptance_ok"] is False


def test_exact_boundaries_pass():
    """边界口径：flips 恰为 6.0 通过（<=6）；spread 恰为 0 不通过（>0）。"""
    assert acceptance_verdict(0.5, 0.4, 0.0, 6.0)["acceptance_ok"] is False
    assert acceptance_verdict(0.5, 0.4, 1e-9, 6.0)["acceptance_ok"] is True
