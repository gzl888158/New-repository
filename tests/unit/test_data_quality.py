"""data_quality 数据质量自检测试（P0-5）。"""
from datetime import datetime, timedelta, timezone

from data.data_quality import (
    check_freshness,
    check_kline_gaps,
    check_price_outliers,
    summarize,
)


def _series(start: datetime, minutes: int, count: int) -> list:
    return [start + timedelta(minutes=minutes * i) for i in range(count)]


class TestKlineGaps:
    def test_continuous_series_has_no_gap(self):
        ts = _series(datetime(2026, 1, 1, tzinfo=timezone.utc), 1, 60)
        out = check_kline_gaps(ts, timeframe_minutes=1)
        assert out["missing"] == 0
        assert out["gap_ratio"] == 0.0
        assert out["ok"] is True

    def test_missing_bars_are_counted(self):
        ts = _series(datetime(2026, 1, 1, tzinfo=timezone.utc), 1, 60)
        gapped = ts[:30] + ts[40:]  # 缺失 10 根
        out = check_kline_gaps(gapped, timeframe_minutes=1)
        assert out["missing"] == 10
        assert out["gap_ratio"] > 0.05
        assert out["ok"] is False

    def test_empty_input_fails_closed(self):
        out = check_kline_gaps([], timeframe_minutes=1)
        assert out == {"bars": 0, "missing": 0, "gap_ratio": 0.0, "ok": False}


class TestPriceOutliers:
    def test_spike_is_detected(self):
        closes = [100.0] * 98 + [100.0, 1000.0]
        out = check_price_outliers(closes, z_threshold=6.0)
        assert out["count"] >= 1
        assert out["ok"] is False

    def test_short_or_flat_series_passes(self):
        assert check_price_outliers([100.0, 100.1], z_threshold=6.0) == {"count": 0, "ok": True}
        assert check_price_outliers([100.0] * 20) == {"count": 0, "ok": True}


class TestFreshness:
    def test_fresh_data_passes(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        out = check_freshness(now - timedelta(minutes=5), max_age_minutes=30, now=now)
        assert out["ok"] is True
        assert out["age_minutes"] == 5.0

    def test_stale_data_fails(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        out = check_freshness(now - timedelta(hours=2), max_age_minutes=30, now=now)
        assert out["ok"] is False


class TestSummarize:
    def test_aggregate_ok_reflects_all_checks(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ts = _series(start, 1, 30)
        closes = [100.0 + i * 0.01 for i in range(30)]
        fresh = summarize(
            ts, closes,
            latest_ts=datetime.now(timezone.utc) - timedelta(minutes=1),
            timeframe_minutes=1, max_age_minutes=30,
        )
        assert fresh["ok"] is True
        stale = summarize(ts, closes, latest_ts=start - timedelta(hours=3), timeframe_minutes=1)
        assert stale["ok"] is False
