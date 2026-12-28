"""#26+#27 趋势阶段和MTF方向供给器单元测试。"""
import pytest

import analysis.trend_context_provider as _tcp
from analysis.trend_context_provider import (
    compute_trend_phase,
    compute_mtf_trend,
    build_metadata,
    get_last_phase,
    _prev_cache,
)


@pytest.fixture(autouse=True)
def clear_cache(tmp_path, monkeypatch):
    """每个测试前清空模块级缓存并隔离落盘路径，避免串扰/写实盘 data/。"""
    monkeypatch.setattr(_tcp, "_CACHE_FILE", str(tmp_path / "trend_phase_cache.json"))
    _prev_cache.clear()
    yield
    _prev_cache.clear()


class _MockResult:
    """模拟 IndicatorResult（只需 .value 属性）。"""
    def __init__(self, value):
        self.value = value


class _MockIndicatorSet:
    """模拟 IndicatorSet。"""
    def __init__(self, mtf_indicators=None):
        self.mtf_indicators = mtf_indicators or {}


class TestComputeTrendPhase:
    def test_first_call_returns_phase(self):
        """首次调用（无历史）也应返回阶段，prev=current。"""
        phase = compute_trend_phase("BTC-USDT-SWAP", {
            "adx": 28, "plus_di": 25, "minus_di": 10,
            "rsi": 55, "close": 100.0,
        }, price=100.0)
        assert phase is not None
        assert phase in ("breakout", "accelerating", "continuing", "exhausting", "unknown")

    def test_cache_stores_prev_values(self):
        """第一次调用后缓存应存入 prev 值。"""
        compute_trend_phase("ETH-USDT-SWAP", {
            "adx": 30, "plus_di": 20, "minus_di": 15,
            "rsi": 50, "close": 50.0,
        }, price=50.0)
        assert "ETH-USDT-SWAP" in _prev_cache
        assert _prev_cache["ETH-USDT-SWAP"]["adx_prev"] == 30
        assert _prev_cache["ETH-USDT-SWAP"]["last_phase"] is not None

    def test_second_call_uses_prev(self):
        """ADX 拐头下行：首次 ADX=35，二次 ADX=30 → 应检测到拐头。"""
        compute_trend_phase("DOGE-USDT-SWAP", {
            "adx": 35, "plus_di": 25, "minus_di": 10,
            "rsi": 70, "close": 100.0,
        }, price=100.0)

        phase = compute_trend_phase("DOGE-USDT-SWAP", {
            "adx": 30, "plus_di": 25, "minus_di": 10,
            "rsi": 60, "close": 98.0,
        }, price=98.0)
        # ADX 拐头+RSI 下行 → 可能 exhausting 或 continuing
        assert phase is not None

    def test_get_last_phase(self):
        """get_last_phase 返回缓存中最近的阶段。"""
        compute_trend_phase("XRP-USDT-SWAP", {
            "adx": 25, "plus_di": 18, "minus_di": 12,
            "rsi": 50, "close": 1.0,
        }, price=1.0)
        phase = get_last_phase("XRP-USDT-SWAP")
        assert phase != ""  # 应有值

    def test_get_last_phase_unknown_symbol(self):
        """未缓存的 symbol 返回空串。"""
        assert get_last_phase("UNKNOWN-SYMBOL") == ""

    def test_missing_indicators_fail_open(self):
        """指标缺失不应报错。"""
        phase = compute_trend_phase("TEST", {}, price=0)
        assert phase is not None  # 默认值应产出某个阶段


class TestComputeMtfTrend:
    def test_extracts_rsi_based_direction(self):
        mtf_set = _MockIndicatorSet({
            "5m": {"rsi_5m": _MockResult(62)},
            "15m": {"rsi_15m": _MockResult(38)},
            "1h": {"rsi_1h": _MockResult(50)},
        })
        result = compute_mtf_trend(mtf_set)
        assert result is not None
        assert result["5m"] == "bull"
        assert result["15m"] == "bear"
        assert result["1h"] == "neutral"

    def test_bollinger_fallback(self):
        """RSI 在 45-55 之间时用 Bollinger 位置辅助。"""
        mtf_set = _MockIndicatorSet({
            "15m": {
                "rsi_15m": _MockResult(50),
                "boll_pos_15m": _MockResult(0.8),
            },
            "1h": {
                "rsi_1h": _MockResult(50),
                "boll_pos_1h": _MockResult(0.2),
            },
        })
        result = compute_mtf_trend(mtf_set)
        assert result["15m"] == "bull"
        assert result["1h"] == "bear"

    def test_none_indicator_set(self):
        assert compute_mtf_trend(None) is None

    def test_no_mtf_indicators(self):
        mtf_set = _MockIndicatorSet({})
        assert compute_mtf_trend(mtf_set) is None

    def test_empty_timeframe_skipped(self):
        mtf_set = _MockIndicatorSet({
            "5m": {},
            "15m": {"rsi_15m": _MockResult(60)},
        })
        result = compute_mtf_trend(mtf_set)
        assert result is not None
        assert "15m" in result
        assert "5m" not in result  # 空字典的周期被跳过


class TestBuildMetadata:
    def test_returns_both_fields(self):
        mtf_set = _MockIndicatorSet({
            "5m": {"rsi_5m": _MockResult(60)},
            "15m": {"rsi_15m": _MockResult(58)},
        })
        indicators_dict = {
            "adx": 28, "plus_di": 22, "minus_di": 10,
            "rsi": 55, "close": 100.0,
        }
        metadata = build_metadata("BTC-USDT-SWAP", mtf_set, indicators_dict, 100.0)
        assert "trend_phase" in metadata
        assert "mtf_trend" in metadata
        assert metadata["mtf_trend"]["5m"] == "bull"

    def test_fail_open_on_empty(self):
        """无指标时应 fail-open 返回空 dict（不报错）。"""
        metadata = build_metadata("X", _MockIndicatorSet(), {}, 0)
        # trend_phase 可能仍返回 unknown（用默认值计算），mtf_trend 缺失
        assert isinstance(metadata, dict)

    def test_fail_open_on_exception(self):
        """传入非法对象不应报错。"""
        metadata = build_metadata("X", None, None, 0)
        assert isinstance(metadata, dict)
