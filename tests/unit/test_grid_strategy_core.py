"""网格策略核心逻辑单元测试。

覆盖：
- compute_grid_trend_direction（纯函数）
- _get_fresh_atr / _get_fresh_trend_bias（缓存 TTL 卫生层）
- _is_market_data_fresh（数据新鲜度门控）
- _check_daily_loss_limit（日亏损限制）
- _check_cost_viability（成本生存力门禁）
- _record_stoploss_streak（止损连续记录）
- _evaluate_symbol_expectancy（期望值评估）
- _calculate_rsi / _calculate_atr（指标计算）
"""
import time
import numpy as np
import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from datetime import datetime, date


# ── 辅助：绕过重型 __init__ ──
def _make_grid_strategy(**overrides):
    """用 object.__new__ 创建 GridStrategy 实例，仅设置必要属性。"""
    from strategies.grid_strategy import GridStrategy
    s = object.__new__(GridStrategy)
    s.config = {
        "strategies": {"grid": {
            "max_daily_loss_usdt": 50.0,
            "atr_cache_ttl_sec": 600,
            "trend_bias_cache_ttl_sec": 300,
        }},
        "trading": {"total_capital": 100.0},
        "currencies": {},
    }
    s._atr_cache = {}
    s._atr_cache_ts = {}
    s._atr_cache_ttl = 600.0
    s._trend_bias_cache = {}
    s._trend_bias_cache_ts = {}
    s._trend_bias_cache_ttl = 300.0
    s._market_data_freshness = {}
    s._daily_pnl = 0.0
    s._daily_pnl_date = date.today().isoformat()
    s._max_daily_loss_usdt = 50.0
    s._stoploss_streak = {}
    s._stoploss_guard_until = {}
    s._stoploss_guard_window = 300  # 5 分钟
    s._stoploss_guard_max_stops = 3
    s._stoploss_guard_lock_sec = 60
    s._symbol_exit_pnl = {}
    s._low_profit_window_hours = 24
    s._low_profit_min_trades = 3
    s._cost_viability_cache = {}
    s.sqlite_storage = MagicMock()
    s.sqlite_storage.execute_query = MagicMock(return_value=[])
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


# ══════════════════════════════════════════════════════════════
# 1. compute_grid_trend_direction（纯函数，零 mock）
# ══════════════════════════════════════════════════════════════
class TestComputeGridTrendDirection:
    def test_empty_closes_returns_sideways(self):
        from strategies.grid_strategy import compute_grid_trend_direction
        direction, strength = compute_grid_trend_direction([], 0.01)
        assert direction == "sideways"
        assert strength == 0.0

    def test_too_few_closes_returns_sideways(self):
        from strategies.grid_strategy import compute_grid_trend_direction
        direction, strength = compute_grid_trend_direction([100.0] * 5, 0.01)
        assert direction == "sideways"

    def test_strong_uptrend(self):
        from strategies.grid_strategy import compute_grid_trend_direction
        # 单调递增 30 个价格
        closes = [100.0 + i * 2 for i in range(30)]
        direction, strength = compute_grid_trend_direction(closes, 0.02)
        assert direction == "up"
        assert strength > 0.0

    def test_strong_downtrend(self):
        from strategies.grid_strategy import compute_grid_trend_direction
        closes = [200.0 - i * 2 for i in range(30)]
        direction, strength = compute_grid_trend_direction(closes, 0.02)
        assert direction == "down"
        assert strength > 0.0

    def test_sideways_prices(self):
        from strategies.grid_strategy import compute_grid_trend_direction
        # 震荡价格
        closes = [100.0 + (i % 2) * 0.1 for i in range(30)]
        direction, strength = compute_grid_trend_direction(closes, 0.02)
        assert direction == "sideways"

    def test_nan_in_closes_handled(self):
        from strategies.grid_strategy import compute_grid_trend_direction
        closes = [100.0] * 15 + [float("nan")] + [102.0] * 14
        direction, strength = compute_grid_trend_direction(closes, 0.02)
        # 不应崩溃
        assert direction in ("up", "down", "sideways")


# ══════════════════════════════════════════════════════════════
# 2. _get_fresh_atr / _get_fresh_trend_bias（卫生层-3 缓存 TTL）
# ══════════════════════════════════════════════════════════════
class TestFreshCacheReaders:
    def test_atr_fresh_returns_value(self):
        s = _make_grid_strategy()
        s._atr_cache["ETH-USDT"] = 0.05
        s._atr_cache_ts["ETH-USDT"] = time.time()
        assert s._get_fresh_atr("ETH-USDT", 0) == 0.05

    def test_atr_stale_returns_default(self):
        s = _make_grid_strategy()
        s._atr_cache["ETH-USDT"] = 0.05
        s._atr_cache_ts["ETH-USDT"] = time.time() - 700  # > 600s TTL
        assert s._get_fresh_atr("ETH-USDT", 0) == 0

    def test_atr_missing_returns_default(self):
        s = _make_grid_strategy()
        assert s._get_fresh_atr("BTC-USDT", 0) == 0

    def test_trend_bias_fresh_returns_dict(self):
        s = _make_grid_strategy()
        bias = {"direction": 1, "strength": 0.02}
        s._trend_bias_cache["ETH-USDT"] = bias
        s._trend_bias_cache_ts["ETH-USDT"] = time.time()
        assert s._get_fresh_trend_bias("ETH-USDT") == bias

    def test_trend_bias_stale_returns_none(self):
        s = _make_grid_strategy()
        s._trend_bias_cache["ETH-USDT"] = {"direction": 1, "strength": 0.02}
        s._trend_bias_cache_ts["ETH-USDT"] = time.time() - 400  # > 300s TTL
        assert s._get_fresh_trend_bias("ETH-USDT") is None

    def test_trend_bias_missing_returns_none(self):
        s = _make_grid_strategy()
        assert s._get_fresh_trend_bias("BTC-USDT") is None


# ══════════════════════════════════════════════════════════════
# 3. _is_market_data_fresh
# ══════════════════════════════════════════════════════════════
class TestMarketDataFreshness:
    def test_fresh_data_returns_true(self):
        s = _make_grid_strategy()
        s._market_data_freshness["ETH-USDT"] = {
            "latest_bar_ts": time.time() * 1000,
            "bar_seconds": 60,
            "updated": time.time(),
        }
        assert s._is_market_data_fresh("ETH-USDT") is True

    def test_stale_data_returns_false(self):
        s = _make_grid_strategy()
        s._market_data_freshness["ETH-USDT"] = {
            "latest_bar_ts": (time.time() - 600) * 1000,
            "bar_seconds": 60,
            "updated": time.time() - 600,
        }
        assert s._is_market_data_fresh("ETH-USDT") is False

    def test_no_data_returns_true(self):
        """无新鲜度记录时默认放行（fail-open）"""
        s = _make_grid_strategy()
        assert s._is_market_data_fresh("UNKNOWN-USDT") is True


# ══════════════════════════════════════════════════════════════
# 4. _check_daily_loss_limit
# ══════════════════════════════════════════════════════════════
class TestDailyLossLimit:
    def test_within_limit_returns_true(self):
        """未超限 → True（允许开仓）"""
        s = _make_grid_strategy()
        s._daily_pnl = -10.0
        s._daily_pnl_date = datetime.now().date()
        s._max_daily_loss_usdt = 50.0
        assert s._check_daily_loss_limit() is True

    def test_exceeds_limit_returns_false(self):
        """超限 → False（停摆开仓）"""
        s = _make_grid_strategy()
        s._daily_pnl = -60.0
        s._daily_pnl_date = datetime.now().date()
        s._max_daily_loss_usdt = 50.0
        assert s._check_daily_loss_limit() is False

    def test_new_day_resets_pnl(self):
        s = _make_grid_strategy()
        s._daily_pnl = -60.0
        s._daily_pnl_date = date(2020, 1, 1)  # 旧日期
        s._max_daily_loss_usdt = 50.0
        # 新的一天应重置 → 允许开仓
        assert s._check_daily_loss_limit() is True


# ══════════════════════════════════════════════════════════════
# 5. _check_cost_viability（防收割：已实现往返成本 + 净期望，只拦开仓）
#    旧实现读 self.sqlite_storage.execute_query（GridStrategy 从未注入该属性，
#    实盘 100% 走 except 分支放行），现接 core.roundtrip_cost 只读成本模型，
#    故本组测试改为打桩模型工厂，验证"间距付不起成本即否决"的新口径。
# ══════════════════════════════════════════════════════════════
class TestCostViability:
    @staticmethod
    def _patch_model(monkeypatch, verdict=None, boom=False):
        from strategies.grid_strategy import _performance as perf_mod

        class _Model:
            def entry_verdict(self, symbol, strategy_name, spacing, **kwargs):
                if boom:
                    raise RuntimeError("db unavailable")
                return verdict

        monkeypatch.setattr(perf_mod, "get_roundtrip_cost_model", lambda config: _Model())

    def test_no_trade_history_allows(self, monkeypatch):
        from core.roundtrip_cost import EntryVerdict
        self._patch_model(monkeypatch, EntryVerdict(allow=True, reason="no_data",
                                                   cost_bps=0.0, required_spacing_bps=0.0,
                                                   spacing=0.02, samples=0, expectancy_bps=0.0))
        s = _make_grid_strategy()
        assert s._check_cost_viability("ETH-USDT", 2000.0, 0.02) is True

    def test_high_cost_rejects(self, monkeypatch):
        from core.roundtrip_cost import EntryVerdict
        self._patch_model(monkeypatch, EntryVerdict(
            allow=False, reason="cost_exceeds_spacing", cost_bps=500.0,
            required_spacing_bps=1428.57, spacing=200.0, samples=40, expectancy_bps=0.0))
        s = _make_grid_strategy()
        # 实测成本 500bp、间距 200bp → 成本占比 > max_cost_share → 否决
        assert s._check_cost_viability("ETH-USDT", 2000.0, 0.02) is False

    def test_low_cost_allows(self, monkeypatch):
        from core.roundtrip_cost import EntryVerdict
        self._patch_model(monkeypatch, EntryVerdict(
            allow=True, reason="ok", cost_bps=1.0, required_spacing_bps=2.86,
            expectancy_bps=12.0, spacing=200.0, samples=40))
        s = _make_grid_strategy()
        assert s._check_cost_viability("ETH-USDT", 2000.0, 0.02) is True

    def test_negative_expectancy_rejects(self, monkeypatch):
        from core.roundtrip_cost import EntryVerdict
        self._patch_model(monkeypatch, EntryVerdict(
            allow=False, reason="negative_net_expectancy", cost_bps=14.0,
            required_spacing_bps=40.0, spacing=40.0, samples=80, expectancy_bps=-7.66))
        s = _make_grid_strategy()
        assert s._check_cost_viability("XRP-USDT-SWAP", 0.55, 0.004) is False

    def test_model_failure_fails_open(self, monkeypatch):
        self._patch_model(monkeypatch, boom=True)
        s = _make_grid_strategy()
        assert s._check_cost_viability("ETH-USDT", 2000.0, 0.02) is True

    def test_kill_switch_skips_model(self, monkeypatch):
        s = _make_grid_strategy()
        s.config["anti_harvest"] = {"enabled": False}
        # 未打桩：若开关生效则根本不会构造模型
        assert s._check_cost_viability("ETH-USDT", 2000.0, 0.02) is True


# ══════════════════════════════════════════════════════════════
# 6. _record_stoploss_streak
# ══════════════════════════════════════════════════════════════
class TestStoplossStreak:
    def test_streak_records_timestamp(self):
        s = _make_grid_strategy()
        s._record_stoploss_and_guard("ETH-USDT")
        assert len(s._stoploss_streak.get("ETH-USDT", [])) == 1

    def test_consecutive_streak_triggers_lock(self):
        s = _make_grid_strategy()
        for _ in range(3):
            s._record_stoploss_and_guard("ETH-USDT")
        # 连续 3 次止损（= max_stops）应触发锁定
        guard = s._stoploss_guard_until.get("ETH-USDT", 0)
        assert guard > time.time()


# ══════════════════════════════════════════════════════════════
# 7. _evaluate_symbol_expectancy
# ══════════════════════════════════════════════════════════════
class TestSymbolExpectancy:
    def test_no_pnl_data_returns_none(self):
        s = _make_grid_strategy()
        result = s._evaluate_symbol_expectancy("ETH-USDT")
        assert result is None

    def test_insufficient_trades_returns_none(self):
        s = _make_grid_strategy()
        now = time.time()
        s._symbol_exit_pnl["ETH-USDT"] = [(now, 0.5), (now - 10, 0.3)]
        result = s._evaluate_symbol_expectancy("ETH-USDT")
        assert result is None  # < min_trades=3

    def test_sufficient_trades_returns_avg(self):
        s = _make_grid_strategy()
        now = time.time()
        s._symbol_exit_pnl["ETH-USDT"] = [
            (now, 0.5), (now - 10, 0.3), (now - 20, -0.1), (now - 30, 0.2),
        ]
        result = s._evaluate_symbol_expectancy("ETH-USDT")
        assert result is not None
        assert abs(result - 0.225) < 0.01  # avg = (0.5+0.3-0.1+0.2)/4

    def test_negative_pnl_data(self):
        s = _make_grid_strategy()
        now = time.time()
        s._symbol_exit_pnl["ETH-USDT"] = [
            (now, -1.0), (now - 10, -0.5), (now - 20, -0.3),
        ]
        result = s._evaluate_symbol_expectancy("ETH-USDT")
        assert result is not None
        assert result < 0


# ══════════════════════════════════════════════════════════════
# 外部落袋联动：利润锁定 partial 后立即把网格止损上移到保本位
# ══════════════════════════════════════════════════════════════
class TestUpliftStopLossToBreakeven:
    """外部落袋只兑现部分利润；剩余仓位止损需立即上移到保本防反噬。"""

    def _strategy(self, direction, sl_price, entry_price, ticker_last):
        s = _make_grid_strategy(
            _stop_loss_orders={
                "BTC-USDT-SWAP": {
                    "type": "stop_loss", "direction": direction,
                    "close_direction": "sell" if direction == "long" else "buy",
                    "price": sl_price, "quantity": 1.0, "status": "active",
                    "created_at": datetime.now(), "entry_price": entry_price,
                }
            },
            _trailing_state={},
            _breakeven_stop_pct=0.003,
            okx_client=MagicMock(),
        )
        s.okx_client.get_ticker_async = AsyncMock(return_value={"last": str(ticker_last), "markPx": ""})
        return s

    async def test_long_uplifts_to_breakeven(self):
        s = self._strategy("long", sl_price=97.5, entry_price=100.0, ticker_last=101.0)
        ok = await s.uplift_stop_loss_to_breakeven("BTC-USDT-SWAP", entry_price=100.0)
        assert ok is True
        assert s._stop_loss_orders["BTC-USDT-SWAP"]["price"] == pytest.approx(100.0 * 1.003)
        assert s._trailing_state["BTC-USDT-SWAP"]["trailing_activated"] is True

    async def test_short_uplifts_to_breakeven(self):
        s = self._strategy("short", sl_price=102.5, entry_price=100.0, ticker_last=99.0)
        ok = await s.uplift_stop_loss_to_breakeven("BTC-USDT-SWAP", entry_price=100.0)
        assert ok is True
        assert s._stop_loss_orders["BTC-USDT-SWAP"]["price"] == pytest.approx(100.0 * 0.997)
        assert s._trailing_state["BTC-USDT-SWAP"]["trailing_activated"] is True

    async def test_no_uplift_when_already_tighter(self):
        s = self._strategy("long", sl_price=100.5, entry_price=100.0, ticker_last=101.0)
        ok = await s.uplift_stop_loss_to_breakeven("BTC-USDT-SWAP", entry_price=100.0)
        assert ok is False
        assert s._stop_loss_orders["BTC-USDT-SWAP"]["price"] == pytest.approx(100.5)

    async def test_no_active_sl_returns_false(self):
        s = _make_grid_strategy(_stop_loss_orders={}, _trailing_state={}, _breakeven_stop_pct=0.003)
        ok = await s.uplift_stop_loss_to_breakeven("BTC-USDT-SWAP", entry_price=100.0)
        assert ok is False

    async def test_uplift_blocked_when_would_immediately_trigger(self):
        """新保本价已穿现价时 _update_stop_loss_order 拒绝，本地记录不变。"""
        s = self._strategy("long", sl_price=97.5, entry_price=100.0, ticker_last=99.0)
        ok = await s.uplift_stop_loss_to_breakeven("BTC-USDT-SWAP", entry_price=100.0)
        # 100.3 >= 99.0 会被 _update_stop_loss_order 拦截，但 trailing_activated 已标记
        assert s._stop_loss_orders["BTC-USDT-SWAP"]["price"] == pytest.approx(97.5)
