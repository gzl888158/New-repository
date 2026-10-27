"""TrendStrategy 指标缓存周期键大小写规范化回归测试。

生产实据（2026-10-15）：config confirmation_periods 为小写 "4h"/"1h"/"15m"，
缓存按原文写入，而 _detect_oscillation 用大写 "1H" 读取 -> 永远读到空字典，
ADX 恒显示 0.0、MA 缠绕条件永久失效；L590 的 market_state ATR 同样恒为 0。
修复：缓存键统一 period.upper() 规范。
"""
import asyncio

from strategies.trend_strategy import TrendStrategy


def _make_klines(n=120, base=100.0, step=0.5):
    """生成 120 根强趋势上涨 K 线（high/low 单调上移 -> +DM 持续 -> ADX 接近 100）。"""
    rows = []
    for i in range(n):
        close = base + i * step
        rows.append([
            1_700_000_000_000 + i * 3_600_000,
            str(close - step), str(close + 0.1), str(close - 0.1), str(close), "1000",
        ])
    return rows


class _FakeClient:
    def __init__(self, rows):
        self._rows = rows

    async def get_kline_async(self, symbol, period, limit=120):
        return list(self._rows[:limit])


def _make_strategy(rows):
    s = TrendStrategy.__new__(TrendStrategy)
    s._all_symbols = ["TEST-USDT-SWAP"]
    s._confirmation_periods = ["4h", "1h", "15m"]
    s._indicator_cache = {}
    s._dx_cache = {}
    s._adx_period = 14
    s._atr_period = 14
    s._rsi_period = 14
    s._market_state = {}
    s.okx_client = _FakeClient(rows)
    return s


def test_update_indicators_writes_canonical_uppercase_keys():
    s = _make_strategy(_make_klines())
    asyncio.run(s._update_indicators())
    keys = set(s._indicator_cache["TEST-USDT-SWAP"].keys())
    assert keys == {"4H", "1H", "15M"}


def test_oscillation_reads_real_adx_from_canonical_cache():
    """修复前：_detect_oscillation 取 "1H" 落空 -> 永远白送 ADX<20 一分。"""
    s = _make_strategy(_make_klines())
    asyncio.run(s._update_indicators())
    s._market_state = {"TEST-USDT-SWAP": {
        "price_position": 0.8, "volatility": "normal", "volume_ratio": 1.0,
    }}
    score, reasons = s._detect_oscillation("TEST-USDT-SWAP")
    assert score == 0
    assert not any(r.startswith("ADX=") for r in reasons)


def test_oscillation_adx_zero_only_when_cache_absent():
    """无 1H 缓存时 adx 兜底 0（旧缺陷行为隔离验证：必须是规范键缺失才会 0）。"""
    s = _make_strategy(_make_klines())
    s._indicator_cache["TEST-USDT-SWAP"] = {}
    s._market_state = {"TEST-USDT-SWAP": {
        "price_position": 0.8, "volatility": "normal", "volume_ratio": 1.0,
    }}
    score, reasons = s._detect_oscillation("TEST-USDT-SWAP")
    assert any("ADX=0.0<20" in r for r in reasons)
    assert score == 1
