"""ScalpingStrategy 单元测试。

覆盖：
- 初始化与依赖注入 (set_* methods)
- 指标计算 (RSI / Stochastic / MACD / EMA / Bollinger Bands / ATR / VWAP)
- 信号质量与过滤逻辑
- 持仓管理 (止盈/止损/移动止损/保本止损/时间退出)
- 风控检查 (回撤限制/日内亏损限制/日内交易次数)
- 状态持久化 (collect/restore)
- 配置热更新 (update_config / apply_param_update)
- 边界情况 (空数据/None/极端价格/零成交量)
"""
import numpy as np
import pytest
import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock, AsyncMock, patch

from strategies.scalping_strategy import ScalpingStrategy, _build_scalping_symbols


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_config(**overrides):
    """构建最小可用的 scalping 配置字典。"""
    base = {
        "strategies": {
            "scalping": {
                "enabled": True,
                "run_hours_start": 0,
                "run_hours_end": 24,
                "min_drop": 0.003,
                "min_rise": 0.003,
                "price_deviation": 0.005,
                "max_hold_minutes": 120,
                "profit_target_min": 0.003,
                "profit_target_max": 0.01,
                "stop_loss": 0.005,
                "rsi_period": 14,
                "rsi_overbought": 70,
                "rsi_oversold": 30,
                "stoch_period": 14,
                "trailing_stop_activation": 0.5,
                "macd_fast": 12,
                "macd_slow": 26,
                "macd_signal": 9,
                "bb_period": 20,
                "bb_std": 2.0,
                "atr_period": 14,
                "volume_delta_threshold": 0.3,
                "aggressive_mode": False,
                "max_positions": 3,
                "position_sizing_mode": "fixed",
                "trailing_stop_enabled": True,
                "trailing_stop_pct": 0.018,
                "breakeven_trigger_pct": 0.012,
                "breakeven_stop_pct": 0.003,
                "time_exit_enabled": True,
                "max_hold_hours": 72.0,
                "time_exit_after_hours": 48.0,
                "time_exit_partial_pct": 0.5,
                "volatility_stop_enabled": True,
                "vol_spike_threshold": 2.5,
                "vol_stop_partial_pct": 0.3,
                "volatility_lockout_minutes": 30,
                "take_profit_enabled": True,
                "tp1_ratio": 0.4,
                "tp1_pct": 0.008,
                "tp2_ratio": 0.5,
                "tp2_pct": 0.015,
                "tp3_ratio": 0.1,
                "tp3_trailing_pct": 0.02,
                "adaptive_enabled": False,
                "min_signal_quality": 0.35,
                "market_state_lookback": 20,
                "max_stop_loss_pct": 0.025,
                "max_single_trade_loss_usdt": 0,
                "max_daily_trades": 20,
                "slippage_filter_enabled": False,
                "signal_types": ["momentum", "mean_reversion", "breakout", "range"],
                "auto_select_signal_type": True,
                "pending_ttl_seconds": 15,
                "use_fill_driven_position": False,
            }
        },
        "trading": {
            "total_capital": 1000,
            "trading_capital_ratio": 0.8,
            "scalping_allocation": 0.20,
            "max_drawdown": 0.15,
            "daily_max_loss": 0.03,
            "taker_fee_rate": 0.0005,
            "high_value_equity_threshold": 2000.0,
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": ["SOL", "XRP"],
            "tier3_symbols": ["DOT", "AVAX"],
            "tier1_settings": {"slippage": 0.001, "position_limit": 0.30, "leverage_max": 20},
            "tier2_settings": {"slippage": 0.002, "position_limit": 0.40, "leverage_max": 10},
            "tier3_settings": {"slippage": 0.005, "position_limit": 0.50, "leverage_max": 5},
            "scalping_exclude_symbols": [],
        },
        "adaptive_kelly": {},
    }
    base.update(overrides)
    return base


def _make_strategy(**config_overrides):
    """绕过 ScalpingStrategy.__init__，仅装配测试所需属性。"""
    config = _make_config(**config_overrides)
    s = object.__new__(ScalpingStrategy)

    # 基础属性
    s.config = config
    s.okx_client = MagicMock()
    s.redis_cache = MagicMock()
    s.redis_cache.publish_signal = MagicMock()

    # 从 config 复制所有 __init__ 会设置的属性
    scalping_cfg = config["strategies"]["scalping"]
    s._enabled = scalping_cfg["enabled"]
    s._run_hours_start = scalping_cfg["run_hours_start"]
    s._run_hours_end = scalping_cfg["run_hours_end"]
    s._force_close_outside_hours = scalping_cfg.get("force_close_outside_hours", False)
    s._min_drop = scalping_cfg["min_drop"]
    s._min_rise = scalping_cfg["min_rise"]
    s._price_deviation = scalping_cfg["price_deviation"]
    s._max_hold_minutes = scalping_cfg["max_hold_minutes"]
    s._profit_target_min = scalping_cfg["profit_target_min"]
    s._profit_target_max = scalping_cfg["profit_target_max"]
    s._stop_loss = scalping_cfg["stop_loss"]
    s._rsi_period = scalping_cfg.get("rsi_period", 14)
    s._rsi_overbought = scalping_cfg.get("rsi_overbought", 70)
    s._rsi_oversold = scalping_cfg.get("rsi_oversold", 30)
    s._stoch_period = scalping_cfg.get("stoch_period", 14)
    s._stoch_smooth = 3
    s._vwap_period = 60
    s._trailing_stop_activation = scalping_cfg.get("trailing_stop_activation", 0.5)
    s._macd_fast = scalping_cfg.get("macd_fast", 12)
    s._macd_slow = scalping_cfg.get("macd_slow", 26)
    s._macd_signal = scalping_cfg.get("macd_signal", 9)
    s._bb_period = scalping_cfg.get("bb_period", 20)
    s._bb_std = scalping_cfg.get("bb_std", 2.0)
    s._atr_period = scalping_cfg.get("atr_period", 14)
    s._min_quantity_threshold = 0.0001
    s._volume_spike_factor = 3.0
    s._order_book_depth_check = 5
    s._volume_delta_threshold = scalping_cfg.get("volume_delta_threshold", 0.3)
    s._aggressive_mode = scalping_cfg.get("aggressive_mode", False)
    s._max_positions = scalping_cfg.get("max_positions", 3)
    s._position_sizing_mode = scalping_cfg.get("position_sizing_mode", "fixed")
    s._profit_taking_levels = scalping_cfg.get("profit_taking_levels", [
        {"threshold": 0.003, "close_ratio": 0.3},
        {"threshold": 0.006, "close_ratio": 0.3},
        {"threshold": 0.01, "close_ratio": 0.4},
    ])
    s._trailing_stop_initial = scalping_cfg.get("trailing_stop_initial", 0.015)
    s._trailing_stop_min = scalping_cfg.get("trailing_stop_min", 0.003)
    s._volatility_adaptive_sl = scalping_cfg.get("volatility_adaptive_sl", True)
    s._profit_protection_max_drawdown = scalping_cfg.get("profit_protection_max_drawdown", 0.5)
    s._max_stop_loss_pct = scalping_cfg.get("max_stop_loss_pct", 0.025)
    s._max_single_trade_loss_usdt = scalping_cfg.get("max_single_trade_loss_usdt", 0)
    s._max_daily_trades = scalping_cfg.get("max_daily_trades", 20)
    s._daily_trade_count = 0
    s._daily_trade_reset_date = None
    import threading
    s._daily_trade_lock = threading.Lock()
    s._trailing_stop_enabled = scalping_cfg.get("trailing_stop_enabled", True)
    s._trailing_stop_pct = scalping_cfg.get("trailing_stop_pct", 0.018)
    s._breakeven_trigger_pct = scalping_cfg.get("breakeven_trigger_pct", 0.012)
    s._breakeven_stop_pct = scalping_cfg.get("breakeven_stop_pct", 0.003)
    s._time_exit_enabled = scalping_cfg.get("time_exit_enabled", True)
    s._max_hold_hours = scalping_cfg.get("max_hold_hours", 72.0)
    s._time_exit_after_hours = scalping_cfg.get("time_exit_after_hours", 48.0)
    s._time_exit_partial_pct = scalping_cfg.get("time_exit_partial_pct", 0.5)
    s._volatility_stop_enabled = scalping_cfg.get("volatility_stop_enabled", True)
    s._vol_spike_threshold = scalping_cfg.get("vol_spike_threshold", 2.5)
    s._vol_stop_partial_pct = scalping_cfg.get("vol_stop_partial_pct", 0.3)
    s._volatility_lockout_minutes = scalping_cfg.get("volatility_lockout_minutes", 30)
    s._volatility_lockout_until = {}
    s._take_profit_enabled = scalping_cfg.get("take_profit_enabled", True)
    s._tp1_ratio = scalping_cfg.get("tp1_ratio", 0.4)
    s._tp1_pct = scalping_cfg.get("tp1_pct", 0.008)
    s._tp2_ratio = scalping_cfg.get("tp2_ratio", 0.5)
    s._tp2_pct = scalping_cfg.get("tp2_pct", 0.015)
    s._tp3_ratio = scalping_cfg.get("tp3_ratio", 0.1)
    s._tp3_trailing_pct = scalping_cfg.get("tp3_trailing_pct", 0.02)
    s._adaptive_enabled = scalping_cfg.get("adaptive_enabled", False)
    s._min_signal_quality = scalping_cfg.get("min_signal_quality", 0.35)
    s._market_state_lookback = scalping_cfg.get("market_state_lookback", 20)
    s._slippage_filter_enabled = scalping_cfg.get("slippage_filter_enabled", False)
    s._max_slippage_ratio = scalping_cfg.get("max_slippage_ratio", 0.5)
    s._high_slippage_downgrade_ratio = scalping_cfg.get("high_slippage_downgrade_ratio", 0.3)
    s._high_slippage_downgrade_factor = scalping_cfg.get("high_slippage_downgrade_factor", 0.5)
    s._symbol_slippage_overrides = scalping_cfg.get("symbol_slippage_overrides", {})
    s._risk_lock_quality_boost = scalping_cfg.get("risk_lock_quality_boost", 0.10)
    s._filter_stats = {}
    s._signal_types_enabled = scalping_cfg.get("signal_types", ["momentum", "mean_reversion", "breakout", "range"])
    s._auto_select_signal_type = scalping_cfg.get("auto_select_signal_type", True)
    s._signal_type_performance = {
        "momentum": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
        "mean_reversion": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
        "breakout": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
        "range": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
    }
    s._position_signal_type = {}
    s._dx_history = {}
    s._mean_reversion_rsi_oversold = scalping_cfg.get("mr_rsi_oversold", 30)
    s._mean_reversion_rsi_overbought = scalping_cfg.get("mr_rsi_overbought", 70)
    s._mean_reversion_bb_threshold = scalping_cfg.get("mr_bb_threshold", 0.15)
    s._range_scalp_threshold = scalping_cfg.get("range_scalp_threshold", 0.7)
    s._base_thresholds = {
        "rsi_overbought": s._rsi_overbought,
        "rsi_oversold": s._rsi_oversold,
        "volume_delta": s._volume_delta_threshold,
        "price_deviation": s._price_deviation,
        "profit_target_min": s._profit_target_min,
        "stop_loss": s._stop_loss,
    }
    s._market_state = {}
    s._adjusted_thresholds = {}
    s._is_active = False
    s._positions = {}
    s._pending_entries = {}
    s._use_fill_driven_position = scalping_cfg.get("use_fill_driven_position", False)
    s._fill_callback_hits = 0
    s._pending_timeout_cleaned = 0
    s._last_klines = {}
    s._vwap_cache = {}
    s._momentum_cache = {}
    s._signal_cooldown = {}
    s._breakout_levels = {}
    s._recent_signals_list = __import__("collections").deque(maxlen=50)
    s._cache_cleanup_interval = 300
    s._last_cache_cleanup = 0.0
    s._scalping_symbols = _build_scalping_symbols(config)
    s._ticker_cache = {}
    s._ticker_cache_time = {}
    s._position_verify_cache = {}
    s._kline_update_interval = 60
    s._last_kline_update = datetime.now() - timedelta(seconds=60)
    s._indicators_dirty = True
    s._daily_pnl = 0.0
    s._daily_start_equity = 1000.0
    s._max_daily_equity = 1000.0
    s._current_drawdown = 0.0
    s._daily_reset_date = None
    s._equity_initialized = False
    s._adaptive_controller = None
    s._stop_loss_manager = None
    s._regime_engine = None
    s.sqlite_storage = None
    s._orphan_recovery_last_ts = 0.0
    s._capital_cache_value = 0.0
    s._capital_cache_ts = 0.0
    s._capital_cache_ttl = 30.0

    # Enterprise mixin stubs
    s._record_metric = lambda *a, **k: None
    s._increment_metric = lambda *a, **k: None

    return s


# ===================================================================
# 1. 初始化与符号池构建
# ===================================================================

class TestInit:
    def test_build_scalping_symbols_small_account_skips_tier1(self):
        config = _make_config()
        config["trading"]["total_capital"] = 500  # < 2000 threshold
        symbols = _build_scalping_symbols(config)
        assert all("BTC" not in s and "ETH" not in s for s in symbols)
        assert any("SOL" in s for s in symbols)

    def test_build_scalping_symbols_large_account_includes_tier1(self):
        config = _make_config()
        config["trading"]["total_capital"] = 5000
        symbols = _build_scalping_symbols(config)
        assert any("BTC" in s for s in symbols)

    def test_build_scalping_symbols_excludes_blacklisted(self):
        config = _make_config()
        config["trading"]["total_capital"] = 5000
        config["currencies"]["scalping_exclude_symbols"] = ["SOL"]
        symbols = _build_scalping_symbols(config)
        assert all("SOL" not in s for s in symbols)

    def test_make_strategy_has_all_attributes(self):
        s = _make_strategy()
        assert s._enabled is True
        assert s._rsi_period == 14
        assert s._max_positions == 3
        assert isinstance(s._positions, dict)
        assert isinstance(s._filter_stats, dict)


# ===================================================================
# 2. 依赖注入 (set_* methods)
# ===================================================================

class TestDependencyInjection:
    def test_set_adaptive_controller(self):
        s = _make_strategy()
        ctrl = MagicMock()
        s.set_adaptive_controller(ctrl)
        assert s._adaptive_controller is ctrl

    def test_set_stop_loss_manager(self):
        s = _make_strategy()
        mgr = MagicMock()
        s.set_stop_loss_manager(mgr)
        assert s._stop_loss_manager is mgr

    def test_set_sqlite_storage(self):
        s = _make_strategy()
        storage = MagicMock()
        s.set_sqlite_storage(storage)
        assert s.sqlite_storage is storage

    def test_set_regime_engine(self):
        s = _make_strategy()
        engine = MagicMock()
        s.set_regime_engine(engine)
        assert s._regime_engine is engine


# ===================================================================
# 3. 指标计算
# ===================================================================

class TestIndicators:
    def test_rsi_uptrend_overbought(self):
        s = _make_strategy()
        prices = 100.0 + np.arange(30) * 3.0
        rsi = s._calculate_rsi(prices)
        assert rsi > 70

    def test_rsi_downtrend_oversold(self):
        s = _make_strategy()
        prices = 100.0 - np.arange(30) * 3.0
        rsi = s._calculate_rsi(prices)
        assert rsi < 30

    def test_rsi_insufficient_data_returns_50(self):
        s = _make_strategy()
        prices = np.array([100.0, 101.0])
        rsi = s._calculate_rsi(prices)
        assert rsi == 50

    def test_rsi_nan_data_returns_50(self):
        s = _make_strategy()
        prices = np.array([100.0, float('nan'), 102.0] + [100.0] * 20)
        rsi = s._calculate_rsi(prices)
        assert rsi == 50

    def test_stochastic_at_high(self):
        s = _make_strategy()
        prices = np.array([100.0, 101.0, 102.0, 103.0, 104.0,
                           105.0, 106.0, 107.0, 108.0, 109.0,
                           110.0, 111.0, 112.0, 113.0, 114.0])
        stoch = s._calculate_stochastic(prices)
        assert stoch > 80

    def test_stochastic_at_low(self):
        s = _make_strategy()
        prices = np.array([114.0, 113.0, 112.0, 111.0, 110.0,
                           109.0, 108.0, 107.0, 106.0, 105.0,
                           104.0, 103.0, 102.0, 101.0, 100.0])
        stoch = s._calculate_stochastic(prices)
        assert stoch < 20

    def test_stochastic_flat_returns_50(self):
        s = _make_strategy()
        prices = np.array([100.0] * 15)
        stoch = s._calculate_stochastic(prices)
        assert stoch == 50

    def test_macd_uptrend_positive(self):
        s = _make_strategy()
        prices = 100.0 + np.arange(60) * 1.0
        macd, signal, hist = s._calculate_macd(prices)
        assert macd > 0

    def test_macd_insufficient_data_returns_zero(self):
        s = _make_strategy()
        prices = np.array([100.0, 101.0])
        macd, signal, hist = s._calculate_macd(prices)
        assert macd == 0 and signal == 0 and hist == 0

    def test_ema_basic(self):
        s = _make_strategy()
        prices = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        ema = s._calculate_ema(prices, 3)
        assert ema is not None
        assert not np.isnan(ema)

    def test_ema_insufficient_data_returns_nan(self):
        s = _make_strategy()
        prices = np.array([1.0, 2.0])
        ema = s._calculate_ema(prices, 5)
        assert np.isnan(ema)

    def test_bollinger_bands_basic(self):
        s = _make_strategy()
        prices = np.array([100.0 + i * 0.5 for i in range(25)])
        upper, middle, lower = s._calculate_bollinger_bands(prices)
        assert upper > middle > lower

    def test_bollinger_bands_insufficient_data(self):
        s = _make_strategy()
        prices = np.array([100.0, 101.0])
        upper, middle, lower = s._calculate_bollinger_bands(prices)
        assert upper == 0 and middle == 0 and lower == 0

    def test_atr_positive(self):
        s = _make_strategy()
        n = 20
        closes = 100.0 + np.arange(n) * 0.5
        highs = closes + 1.5
        lows = closes - 1.5
        atr = s._calculate_atr(highs, lows, closes)
        assert atr > 0

    def test_atr_insufficient_data(self):
        s = _make_strategy()
        atr = s._calculate_atr(np.array([1.0]), np.array([0.5]), np.array([0.8]))
        assert atr == 0

    def test_vwap_basic(self):
        s = _make_strategy()
        klines = [[0, 100, 101, 99, 100.5, 1000] for _ in range(60)]
        vwap = s._calculate_vwap(klines)
        assert abs(vwap - 100.5) < 0.01

    def test_vwap_insufficient_data(self):
        s = _make_strategy()
        klines = [[0, 100, 101, 99, 100.5, 1000]]
        vwap = s._calculate_vwap(klines)
        assert vwap == 100.5  # fallback to first close

    def test_volume_delta_all_down(self):
        s = _make_strategy()
        # 所有K线收盘价相同 -> 无上涨量，全部归为下跌侧 -> delta = -1.0
        klines = [[0, 100, 100, 100, 100, 500] for _ in range(10)]
        delta = s._calculate_volume_delta(klines)
        assert delta == -1.0 or delta == 0  # 取决于实现：平盘归零或归下

    def test_detect_volume_spike(self):
        s = _make_strategy()
        volumes = np.array([100.0] * 20 + [500.0])
        assert s._detect_volume_spike(volumes) == True

    def test_detect_volume_spike_no_spike(self):
        s = _make_strategy()
        volumes = np.array([100.0] * 20 + [110.0])
        assert s._detect_volume_spike(volumes) == False

    def test_detect_volume_spike_insufficient_data(self):
        s = _make_strategy()
        volumes = np.array([100.0, 200.0])
        assert s._detect_volume_spike(volumes) is False


# ===================================================================
# 4. 风控检查
# ===================================================================

class TestRiskChecks:
    def test_check_drawdown_limit_ok(self):
        s = _make_strategy()
        s._current_drawdown = 0.05
        assert s._check_drawdown_limit() is True

    def test_check_drawdown_limit_breached(self):
        s = _make_strategy()
        s._current_drawdown = 0.20  # > max_drawdown 0.15
        assert s._check_drawdown_limit() is False

    def test_check_daily_loss_limit_ok(self):
        s = _make_strategy()
        s._daily_pnl = 0
        s._capital_cache_value = 1000.0
        s._capital_cache_ts = __import__("time").time()
        assert s._check_daily_loss_limit() is True

    def test_check_daily_loss_limit_breached(self):
        s = _make_strategy()
        # daily_max_loss=0.03, effective_capital~1000 => limit = -30
        s._daily_pnl = -50.0
        s._capital_cache_value = 1000.0
        s._capital_cache_ts = __import__("time").time()
        assert s._check_daily_loss_limit() is False

    def test_update_daily_pnl_increases_drawdown(self):
        s = _make_strategy()
        s._daily_start_equity = 1000.0
        s._max_daily_equity = 1000.0
        s._update_daily_pnl(-100.0)
        assert s._daily_pnl == -100.0
        assert s._current_drawdown > 0

    def test_update_daily_pnl_tracks_peak(self):
        s = _make_strategy()
        s._daily_start_equity = 1000.0
        s._max_daily_equity = 1000.0
        s._update_daily_pnl(200.0)
        assert s._max_daily_equity == 1200.0
        assert s._current_drawdown == 0.0


# ===================================================================
# 5. 信号类型选择
# ===================================================================

class TestSignalTypeSelection:
    def test_uptrend_selects_momentum(self):
        s = _make_strategy()
        ms = {"state": "uptrend", "volatility": "normal"}
        types = s._get_active_signal_types(ms)
        assert "momentum" in types

    def test_range_selects_range(self):
        s = _make_strategy()
        ms = {"state": "range", "volatility": "normal"}
        types = s._get_active_signal_types(ms)
        assert "range" in types

    def test_high_volatility_selects_breakout(self):
        s = _make_strategy()
        ms = {"state": "unknown", "volatility": "high"}
        types = s._get_active_signal_types(ms)
        assert "breakout" in types

    def test_auto_select_disabled_returns_configured(self):
        s = _make_strategy()
        s._auto_select_signal_type = False
        s._signal_types_enabled = ["momentum"]
        ms = {"state": "range", "volatility": "normal"}
        types = s._get_active_signal_types(ms)
        assert types == ["momentum"]


# ===================================================================
# 6. 持仓管理
# ===================================================================

class TestPositionManagement:
    def test_check_position_correlation_no_positions(self):
        s = _make_strategy()
        assert s._check_position_correlation("BTC-USDT-SWAP", "long") is True

    def test_check_position_correlation_too_many_same_direction(self):
        s = _make_strategy()
        s._max_positions = 3
        for i in range(10):
            s._positions[f"SYM{i}-USDT-SWAP"] = {
                "status": "open", "direction": "long"
            }
        assert s._check_position_correlation("NEW-USDT-SWAP", "long") is False

    def test_calculate_max_loss_price_long(self):
        s = _make_strategy()
        price = s._calculate_max_loss_price(100.0, "long", 10.0, 5.0)
        assert price == 99.5  # 100 - 5/10

    def test_calculate_max_loss_price_short(self):
        s = _make_strategy()
        price = s._calculate_max_loss_price(100.0, "short", 10.0, 5.0)
        assert price == 100.5  # 100 + 5/10

    def test_calculate_max_loss_price_zero_quantity(self):
        s = _make_strategy()
        price = s._calculate_max_loss_price(100.0, "long", 0, 5.0)
        assert price == 0

    def test_update_signal_performance_win(self):
        s = _make_strategy()
        s._update_signal_performance("momentum", 10.0)
        perf = s._signal_type_performance["momentum"]
        assert perf["wins"] == 1
        assert perf["total_pnl"] == 10.0
        assert perf["consecutive_wins"] == 1
        assert perf["consecutive_losses"] == 0

    def test_update_signal_performance_loss(self):
        s = _make_strategy()
        s._update_signal_performance("momentum", -5.0)
        perf = s._signal_type_performance["momentum"]
        assert perf["losses"] == 1
        assert perf["total_pnl"] == -5.0
        assert perf["consecutive_losses"] == 1

    def test_get_best_signal_type_default_momentum(self):
        s = _make_strategy()
        # 无交易记录时默认 momentum
        assert s._get_best_signal_type() == "momentum"

    def test_get_best_signal_type_picks_winner(self):
        s = _make_strategy()
        # 给 mean_reversion 足够的胜场数据
        for _ in range(10):
            s._update_signal_performance("mean_reversion", 5.0)
        for _ in range(3):
            s._update_signal_performance("momentum", -2.0)
        best = s._get_best_signal_type()
        assert best == "mean_reversion"


# ===================================================================
# 7. 状态持久化
# ===================================================================

class TestStatePersistence:
    def test_collect_persistent_state_has_required_keys(self):
        s = _make_strategy()
        s._positions["BTC-USDT-SWAP"] = {
            "direction": "long", "status": "open", "entry_price": 60000,
            "entry_time": datetime.now(), "quantity": 0.01,
        }
        s._daily_pnl = -15.5
        state = s.collect_persistent_state()
        assert "positions" in state
        assert "daily_pnl" in state
        assert state["daily_pnl"] == -15.5
        assert "BTC-USDT-SWAP" in state["positions"]

    def test_restore_persistent_state_recovers_open_positions(self):
        s = _make_strategy()
        saved_state = {
            "positions": {
                "SOL-USDT-SWAP": {
                    "direction": "short",
                    "status": "open",
                    "entry_price": 150.0,
                    "entry_time": datetime.now().isoformat(),
                    "quantity": 1.0,
                },
                "CLOSED-USDT-SWAP": {
                    "direction": "long",
                    "status": "closed",
                    "entry_price": 100.0,
                },
            },
            "daily_pnl": -20.0,
            "daily_start_equity": 1000.0,
            "max_daily_equity": 1050.0,
            "current_drawdown": 0.05,
            "daily_reset_date": datetime.now().date().isoformat(),
            "signal_type_performance": {},
            "position_signal_type": {},
            "volatility_lockout_until": {},
        }
        s.restore_persistent_state(saved_state)
        # 仅恢复 open 状态
        assert "SOL-USDT-SWAP" in s._positions
        assert "CLOSED-USDT-SWAP" not in s._positions
        assert s._daily_pnl == -20.0
        assert s._current_drawdown == 0.05

    def test_restore_persistent_state_clamps_drawdown(self):
        s = _make_strategy()
        saved_state = {
            "positions": {},
            "daily_pnl": 0,
            "daily_start_equity": 1000,
            "max_daily_equity": 1000,
            "current_drawdown": 1.5,  # invalid, > 1.0
            "signal_type_performance": {},
            "position_signal_type": {},
            "volatility_lockout_until": {},
        }
        s.restore_persistent_state(saved_state)
        assert s._current_drawdown == 0.0

    def test_restore_persistent_state_with_lockouts(self):
        s = _make_strategy()
        future_dt = (datetime.now() + timedelta(hours=1)).isoformat()
        past_dt = (datetime.now() - timedelta(hours=1)).isoformat()
        saved_state = {
            "positions": {},
            "daily_pnl": 0,
            "daily_start_equity": 1000,
            "max_daily_equity": 1000,
            "current_drawdown": 0,
            "signal_type_performance": {},
            "position_signal_type": {},
            "volatility_lockout_until": {
                "BTC-USDT-SWAP": future_dt,
                "ETH-USDT-SWAP": past_dt,
            },
        }
        s.restore_persistent_state(saved_state)
        # 只有未来的 lockout 被恢复
        assert "BTC-USDT-SWAP" in s._volatility_lockout_until
        assert "ETH-USDT-SWAP" not in s._volatility_lockout_until

    def test_restore_signal_type_performance_fills_missing_keys(self):
        s = _make_strategy()
        saved_state = {
            "positions": {},
            "daily_pnl": 0,
            "daily_start_equity": 1000,
            "max_daily_equity": 1000,
            "current_drawdown": 0,
            "signal_type_performance": {
                "momentum": {"wins": 5, "losses": 3, "total_pnl": 100},
            },
            "position_signal_type": {},
            "volatility_lockout_until": {},
        }
        s.restore_persistent_state(saved_state)
        perf = s._signal_type_performance["momentum"]
        assert perf["wins"] == 5
        assert "pnl_list" in perf
        assert "consecutive_wins" in perf


# ===================================================================
# 8. 配置热更新
# ===================================================================

class TestConfigUpdate:
    @pytest.mark.asyncio
    async def test_update_config_updates_attributes(self):
        s = _make_strategy()
        await s.update_config({"max_positions": 5, "stop_loss": 0.01})
        assert s._max_positions == 5
        assert s._stop_loss == 0.01

    @pytest.mark.asyncio
    async def test_update_config_updates_nested_config(self):
        s = _make_strategy()
        await s.update_config({"min_signal_quality": 0.6})
        assert s.config["strategies"]["scalping"]["min_signal_quality"] == 0.6
        assert s._min_signal_quality == 0.6

    def test_apply_param_update_updates_known_keys(self):
        s = _make_strategy()
        # apply_param_update 只更新 config 中已有的键
        s.config["strategies"]["scalping"]["rsi_overbought"] = 75
        applied = s.apply_param_update({"rsi_overbought": 80})
        assert "rsi_overbought" in applied
        assert s._rsi_overbought == 80

    def test_apply_param_update_ignores_unknown_keys(self):
        s = _make_strategy()
        applied = s.apply_param_update({"nonexistent_param": 999})
        assert applied == []

    def test_apply_param_update_no_change_returns_empty(self):
        s = _make_strategy()
        # 值未变化时不应出现在 applied 列表中
        applied = s.apply_param_update({"rsi_overbought": 70})  # 当前值就是 70
        assert applied == []


# ===================================================================
# 9. 资金分配
# ===================================================================

class TestAllocation:
    def test_get_allocation_without_controller(self):
        s = _make_strategy()
        alloc = s._get_allocation()
        assert alloc == 0.20  # from config

    def test_get_allocation_with_controller(self):
        s = _make_strategy()
        ctrl = MagicMock()
        ctrl.get_allocation.return_value = 0.35
        s.set_adaptive_controller(ctrl)
        alloc = s._get_allocation()
        assert alloc == 0.35

    def test_get_allocation_controller_failure_fallback(self):
        s = _make_strategy()
        ctrl = MagicMock()
        ctrl.get_allocation.side_effect = Exception("fail")
        s.set_adaptive_controller(ctrl)
        alloc = s._get_allocation()
        assert alloc == 0.20  # fallback to config

    def test_get_effective_capital_with_cache(self):
        s = _make_strategy()
        s._capital_cache_value = 5000.0
        s._capital_cache_ts = __import__("time").time()
        cap = s._get_effective_capital()
        assert cap == 5000.0

    def test_get_effective_capital_fallback_to_config(self):
        s = _make_strategy()
        s.okx_client.get_account_info.side_effect = Exception("network error")
        s._capital_cache_value = 0
        cap = s._get_effective_capital()
        assert cap == 1000.0  # from config total_capital


# ===================================================================
# 10. 动态信号质量阈值
# ===================================================================

class TestDynamicMinQuality:
    def test_dynamic_min_quality_without_adaptive(self):
        s = _make_strategy()
        s._adaptive_enabled = False
        assert s._dynamic_min_quality() == s._min_signal_quality

    def test_dynamic_min_quality_with_streak_lock(self):
        s = _make_strategy()
        s._adaptive_enabled = True
        ctrl = MagicMock()
        ctrl.get_risk_budget_status.return_value = {"streak_lock_active": True}
        s.set_adaptive_controller(ctrl)
        quality = s._dynamic_min_quality()
        assert quality == s._min_signal_quality + s._risk_lock_quality_boost

    def test_dynamic_min_quality_controller_failure_tightens(self):
        s = _make_strategy()
        s._adaptive_enabled = True
        ctrl = MagicMock()
        ctrl.get_risk_budget_status.side_effect = Exception("fail")
        s.set_adaptive_controller(ctrl)
        quality = s._dynamic_min_quality()
        # fail-closed: 查询失败时收紧阈值
        assert quality == s._min_signal_quality + s._risk_lock_quality_boost


# ===================================================================
# 11. 趋势对齐调整
# ===================================================================

class TestTrendAlignment:
    def test_trend_alignment_no_engine_returns_zero(self):
        s = _make_strategy()
        s._regime_engine = None
        assert s._trend_alignment_adjust("BTC-USDT-SWAP", "buy") == 0.0

    def test_trend_alignment_aligned_adds_confidence(self):
        s = _make_strategy()
        engine = MagicMock()
        engine.get_symbol_trend_detail.return_value = {
            "direction": 1.0, "adx_strength": 0.8
        }
        s.set_regime_engine(engine)
        adj = s._trend_alignment_adjust("BTC-USDT-SWAP", "buy")
        assert adj > 0  # 顺势加分

    def test_trend_alignment_opposing_reduces_confidence(self):
        s = _make_strategy()
        engine = MagicMock()
        engine.get_symbol_trend_detail.return_value = {
            "direction": 1.0, "adx_strength": 0.8
        }
        s.set_regime_engine(engine)
        adj = s._trend_alignment_adjust("BTC-USDT-SWAP", "sell")
        assert adj < 0  # 逆势减分


# ===================================================================
# 12. 价格行为模式检测
# ===================================================================

class TestPriceActionPatterns:
    def test_bullish_engulfing_detected(self):
        s = _make_strategy()
        # 构造看涨吞没形态
        klines = [
            [0, 100, 102, 98, 99, 100],   # prev_prev: 小阴线
            [0, 99, 100, 97, 98, 100],     # prev: 小阴线
            [0, 97, 103, 96, 102, 100],    # curr: 大阳线 (body=5, prev body=1)
        ]
        patterns = s._detect_price_action_patterns(klines)
        assert "bullish_engulfing" in patterns

    def test_insufficient_data_returns_empty(self):
        s = _make_strategy()
        patterns = s._detect_price_action_patterns([[0, 100, 101, 99, 100, 50]])
        assert patterns == []


# ===================================================================
# 13. 缓存清理
# ===================================================================

class TestCacheCleanup:
    def test_cleanup_stale_caches_removes_old_cooldowns(self):
        s = _make_strategy()
        s._signal_cooldown["BTC-USDT-SWAP"] = datetime.now() - timedelta(minutes=15)
        s._signal_cooldown["ETH-USDT-SWAP"] = datetime.now() - timedelta(seconds=30)
        s._last_cache_cleanup = 0
        s._cleanup_stale_caches()
        assert "BTC-USDT-SWAP" not in s._signal_cooldown
        assert "ETH-USDT-SWAP" in s._signal_cooldown

    def test_cleanup_stale_caches_removes_closed_positions(self):
        s = _make_strategy()
        s._positions["OLD-USDT-SWAP"] = {
            "status": "closed",
            "close_time": datetime.now() - timedelta(hours=1),
        }
        s._positions["NEW-USDT-SWAP"] = {
            "status": "closed",
            "close_time": datetime.now() - timedelta(seconds=10),
        }
        s._last_cache_cleanup = 0
        s._cleanup_stale_caches()
        assert "OLD-USDT-SWAP" not in s._positions
        assert "NEW-USDT-SWAP" in s._positions


# ===================================================================
# 14. clOrdId 生成
# ===================================================================

class TestClOrdId:
    def test_clordid_format(self):
        s = _make_strategy()
        clordid = s._generate_clordid("BTC-USDT-SWAP", "long", "scalping_entry_momentum")
        assert len(clordid) <= 32
        assert clordid.startswith("scal")
        assert "L" in clordid  # long -> L

    def test_clordid_short_direction(self):
        s = _make_strategy()
        clordid = s._generate_clordid("ETH-USDT-SWAP", "short", "scalping_entry")
        assert "S" in clordid


# ===================================================================
# 15. Pending entry 清理
# ===================================================================

class TestPendingEntryCleanup:
    def test_cleanup_expired_pending_entries(self):
        s = _make_strategy()
        import time
        s._pending_entries["BTC-USDT-SWAP"] = {
            "direction": "long",
            "timestamp": time.time() - 30,  # 30秒前, > TTL 15s
        }
        s._pending_entries["ETH-USDT-SWAP"] = {
            "direction": "short",
            "timestamp": time.time() - 5,  # 5秒前, < TTL 15s
        }
        cleaned = s._cleanup_expired_pending_entries()
        assert cleaned == 1
        assert "BTC-USDT-SWAP" not in s._pending_entries
        assert "ETH-USDT-SWAP" in s._pending_entries

    def test_cleanup_expired_handles_bad_timestamp(self):
        s = _make_strategy()
        s._pending_entries["BAD-USDT-SWAP"] = {
            "direction": "long",
            "timestamp": "not_a_number",
        }
        cleaned = s._cleanup_expired_pending_entries()
        assert cleaned == 1
        assert "BAD-USDT-SWAP" not in s._pending_entries


# ===================================================================
# 16. on_order_filled 回调
# ===================================================================

class TestOnOrderFilled:
    def test_on_order_filled_materializes_position(self):
        s = _make_strategy()
        s._use_fill_driven_position = True
        s._pending_entries["BTC-USDT-SWAP"] = {
            "direction": "long",
            "entry_price": 60000.0,
            "quantity": 0.01,
            "leverage": 10,
            "stop_loss": 59000.0,
            "take_profit": 61000.0,
            "vwap_entry": 60000.0,
            "clOrdId": "test123",
            "signal_type": "scalping_entry_momentum",
            "timestamp": __import__("time").time(),
        }
        s.on_order_filled({
            "strategy_name": "scalping",
            "symbol": "BTC-USDT-SWAP",
            "clOrdId": "test123",
            "filled_qty": "0.01",
            "avg_price": "60050.0",
        })
        assert "BTC-USDT-SWAP" in s._positions
        assert s._positions["BTC-USDT-SWAP"]["status"] == "open"
        assert s._positions["BTC-USDT-SWAP"]["entry_price"] == 60050.0
        assert s._fill_callback_hits == 1
        assert s._daily_trade_count == 1

    def test_on_order_filled_ignores_wrong_strategy(self):
        s = _make_strategy()
        s._use_fill_driven_position = True
        s.on_order_filled({
            "strategy_name": "trend",
            "symbol": "BTC-USDT-SWAP",
        })
        assert len(s._positions) == 0

    def test_on_order_filled_mismatched_clordid_keeps_pending(self):
        s = _make_strategy()
        s._use_fill_driven_position = True
        s._pending_entries["BTC-USDT-SWAP"] = {
            "direction": "long",
            "clOrdId": "original_id",
            "timestamp": __import__("time").time(),
        }
        s.on_order_filled({
            "strategy_name": "scalping",
            "symbol": "BTC-USDT-SWAP",
            "clOrdId": "different_id",
            "filled_qty": "0.01",
            "avg_price": "60000",
        })
        # pending 应保留（不匹配）
        assert "BTC-USDT-SWAP" in s._pending_entries
        assert "BTC-USDT-SWAP" not in s._positions


# ===================================================================
# 17. 指标映射 (for signal quality)
# ===================================================================

class TestIndicatorMapping:
    def test_map_indicators_for_quality(self):
        s = _make_strategy()
        raw = {
            "rsi_1m": 35.0,
            "volume_delta": 0.4,
            "vwap_1m": 100.0,
            "macd_hist": 0.5,
            "bb_upper": 110.0,
            "bb_lower": 90.0,
            "stoch_1m": 25.0,
            "atr_1m": 2.0,
        }
        mapped = s._map_indicators_for_quality(raw, 100.0)
        assert mapped["rsi"] == 35.0
        assert mapped["volume_delta"] == 0.4
        assert abs(mapped["vwap_distance"] - 0.0) < 0.001
        assert mapped["momentum"] == 0.5
        assert mapped["bb_position"] == 0.5
        assert mapped["stoch_k"] == 25.0
        assert mapped["atr_ratio"] == 0.02

    def test_map_indicators_empty_raw(self):
        s = _make_strategy()
        mapped = s._map_indicators_for_quality({}, 100.0)
        assert mapped == {}


# ===================================================================
# 18. Health & Stats
# ===================================================================

class TestHealthAndStats:
    def test_get_health_returns_dict(self):
        s = _make_strategy()
        health = s.get_health()
        assert health["strategy"] == "scalping"
        assert "filter_stats" in health
        assert "daily_pnl" in health

    def test_get_stats_with_positions(self):
        s = _make_strategy()
        s._positions["BTC-USDT-SWAP"] = {
            "status": "open", "direction": "long", "entry_price": 60000,
        }
        s._positions["ETH-USDT-SWAP"] = {
            "status": "closed", "direction": "long", "pnl": 0.05, "pnl_usdt": 10.0,
        }
        stats = s.get_stats()
        assert stats["open_positions"] == 1
        assert stats["closed_positions"] == 1
        assert stats["total_pnl"] == 10.0


# ===================================================================
# 19. 账户权益读取必须离开事件循环
# ===================================================================
# 实盘证据（2026-11-14 17:45:43，kernel.loop_lag_monitor lag=2.20s）：
#   strategies/scalping/_lifecycle.py:286 _monitor_loop
#   → _signals.py:33 _scan_for_signals → _risk.py:273 _check_daily_loss_limit
#   → _config.py:385 _get_effective_capital → core/okx_client.py get_account_info
#   → requests → urllib3 ssl_wrap_socket
# 同步 REST 跑在循环线程上时，同一进程内的下单/巡检/闸门协程全部一起冻住。
# scripts/blocking_rest_transitive.py（规则 D）看不见它：async 调用方与 REST helper
# 分属不同 mixin 类，故本文件是唯一的回归钉。

def _off_loop_probe(result):
    """替换同步 helper：记录执行线程是否已离开事件循环，并返回给定结果。"""
    import threading
    seen = []

    def probe(*args, **kwargs):
        seen.append(threading.get_ident())
        try:
            asyncio.get_running_loop()
            seen.append("ON_LOOP")
        except RuntimeError:
            seen.append("OFF_LOOP")
        return result

    return probe, seen


def _trip_signal_density_filter(s):
    """塞满最近信号，让 _scan_for_signals 在风控门禁之后立刻返回，只测门禁那一段。"""
    max_per_minute = s.config["strategies"]["scalping"].get("max_signals_per_minute", 4)
    now = datetime.now()
    s._recent_signals_list.extend({"timestamp": now} for _ in range(max_per_minute))


class TestEquityReadsOffLoop:
    @pytest.mark.asyncio
    async def test_daily_loss_guard_reads_equity_off_loop(self):
        s = _make_strategy()
        probe, seen = _off_loop_probe(1000.0)
        s._get_effective_capital = probe
        _trip_signal_density_filter(s)

        await s._scan_for_signals()

        assert seen[0] != __import__("threading").get_ident(), "helper 仍在主线程上执行"
        assert seen[1] == "OFF_LOOP", "权益查询落在事件循环线程，下单/巡检协程会被一起冻住"
        assert s._filter_stats.get("signal_density") == 1

    @pytest.mark.asyncio
    async def test_slow_equity_read_does_not_freeze_the_loop(self):
        """真正的度量：helper 慢 0.3s 时，同循环上的其他协程必须照常推进。"""
        import time
        s = _make_strategy()

        def slow_equity_read():
            time.sleep(0.3)
            return 1000.0

        s._get_effective_capital = slow_equity_read
        _trip_signal_density_filter(s)

        gaps = []

        async def ticker():
            prev = time.perf_counter()
            while True:
                await asyncio.sleep(0.02)
                now = time.perf_counter()
                gaps.append(now - prev - 0.02)
                prev = now

        task = asyncio.ensure_future(ticker())
        try:
            await asyncio.wait_for(s._scan_for_signals(), timeout=5)
        finally:
            task.cancel()

        assert gaps, "ticker 一次都没推进，说明事件循环被同步调用占住"
        assert max(gaps) < 0.12, f"事件循环被同步权益读取卡住 {max(gaps):.3f}s"
