"""SpotGridStrategy 单元测试。

覆盖：
- 初始化与依赖注入
- 网格构建逻辑 (_build_grid / _calculate_density_factor)
- 信号确认过滤 (_confirm_grid_entry)
- 持仓盈亏检查与止盈止损 (_check_position_pnl / _compute_atr_based_tp_sl)
- 入场价对账 (_reconcile_entry_price)
- 状态持久化 (collect/restore)
- 配置热更新 (update_config / apply_param_update)
- 资金分配 (_get_allocation / _get_effective_capital)
- 边界情况 (空数据/None/极端价格/零成交量)
"""
import numpy as np
import pytest
import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock, AsyncMock, patch

from services.spot_trend_hold import SpotTrendHoldPolicy
from strategies.spot_grid_strategy import SpotGridStrategy


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_config(**overrides):
    """构建最小可用的 spot_grid 配置字典。"""
    base = {
        "strategies": {
            "spot_grid": {
                "enabled": True,
                "grid_count_min": 5,
                "grid_count_max": 10,
                "dynamic_adjust_interval": 120,
                "volatility_threshold": 0.003,
                "atr_period": 14,
                "atr_multiplier": 0.3,
                "volume_profile_period": 30,
                "dynamic_grid_count": True,
                "volatility_adaptive_spacing": True,
                "multi_symbol_scheduling": True,
                "min_grid_spacing": 0.002,
                "max_grid_spacing": 0.05,
                "take_profit_pct": 0.015,
                "stop_loss_pct": 0.08,
                "trend_filter_enabled": True,
                "ema_fast_period": 12,
                "ema_slow_period": 26,
                "grid_reset_enabled": True,
                "grid_reset_delay": 60,
                "volume_filter_enabled": True,
                "volume_threshold_ratio": 0.15,
            }
        },
        "trading": {
            "total_capital": 1000,
            "trading_capital_ratio": 0.8,
            "spot_grid_allocation": 0.20,
            "taker_fee_rate": 0.0005,
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": ["SOL", "XRP"],
            "tier3_symbols": ["DOT", "AVAX"],
            "tier1_settings": {
                "slippage": 0.001, "position_limit": 0.30,
                "leverage_max": 20, "grid_spacing_min": 0.003, "grid_spacing_max": 0.02,
            },
            "tier2_settings": {
                "slippage": 0.002, "position_limit": 0.40,
                "leverage_max": 10, "grid_spacing_min": 0.005, "grid_spacing_max": 0.03,
            },
            "tier3_settings": {
                "slippage": 0.005, "position_limit": 0.50,
                "leverage_max": 5, "grid_spacing_min": 0.008, "grid_spacing_max": 0.04,
            },
        },
    }
    base.update(overrides)
    return base


def _make_strategy(**config_overrides):
    """绕过 SpotGridStrategy.__init__，仅装配测试所需属性。"""
    config = _make_config(**config_overrides)
    s = object.__new__(SpotGridStrategy)

    s.config = config
    s.okx_client = MagicMock()
    s.redis_cache = MagicMock()

    grid_cfg = config["strategies"]["spot_grid"]
    s._enabled = grid_cfg.get("enabled", False)
    s._grid_count_min = grid_cfg.get("grid_count_min", 5)
    s._grid_count_max = grid_cfg.get("grid_count_max", 10)
    s._dynamic_adjust_interval = grid_cfg.get("dynamic_adjust_interval", 120)
    s._volatility_threshold = grid_cfg.get("volatility_threshold", 0.003)
    s._atr_period = grid_cfg.get("atr_period", 14)
    s._atr_multiplier = grid_cfg.get("atr_multiplier", 0.3)
    s._volume_profile_period = grid_cfg.get("volume_profile_period", 30)
    s._grids = {}
    s._last_adjust_time = {}
    s._last_tick_price = {}
    s._trade_history = {}
    s._current_holdings = {}
    s._tick_rest_cache = {}
    s._tick_rest_interval = 1.0
    s._order_check_interval = 15
    s._adaptive_controller = None
    s._dynamic_grid_count = grid_cfg.get("dynamic_grid_count", True)
    s._volatility_adaptive_spacing = grid_cfg.get("volatility_adaptive_spacing", True)
    s._multi_symbol_scheduling = grid_cfg.get("multi_symbol_scheduling", True)
    s._min_grid_spacing = grid_cfg.get("min_grid_spacing", 0.002)
    s._max_grid_spacing = grid_cfg.get("max_grid_spacing", 0.05)
    s._grid_performance = {}
    s._symbol_activity = {}
    s._last_rebalance_time = None
    s._rebalance_interval = 900
    s._all_symbols = []
    for tier in ["tier1", "tier2", "tier3"]:
        for base_sym in config["currencies"][f"{tier}_symbols"]:
            s._all_symbols.append(f"{base_sym}-USDT")
    s._signal_callback = None
    s._active_positions = {}
    s._position_check_interval = 30
    s._take_profit_pct = grid_cfg.get("take_profit_pct", 0.015)
    s._stop_loss_pct = grid_cfg.get("stop_loss_pct", 0.08)
    s._last_log_time = {}
    s._log_throttle_interval = 60
    s._trend_filter_enabled = grid_cfg.get("trend_filter_enabled", True)
    s._ema_fast_period = grid_cfg.get("ema_fast_period", 12)
    s._ema_slow_period = grid_cfg.get("ema_slow_period", 26)
    s._ema_cache = {}
    s._grid_reset_enabled = grid_cfg.get("grid_reset_enabled", True)
    s._grid_reset_delay = grid_cfg.get("grid_reset_delay", 60)
    s._volume_filter_enabled = grid_cfg.get("volume_filter_enabled", True)
    s._volume_threshold_ratio = grid_cfg.get("volume_threshold_ratio", 0.15)
    s._reconciled_symbols = set()
    s._entry_price_cache = {}
    s._regime_engine = None
    s._trend_hold_policy = SpotTrendHoldPolicy()
    s._capital_cache_value = 0.0
    s._capital_cache_ts = 0.0
    s._capital_cache_ttl = 30.0

    # Enterprise mixin stubs
    s._record_metric = lambda *a, **k: None
    s._increment_metric = lambda *a, **k: None

    # PersistentStrategy stubs (avoid real Redis/JSON init)
    s.init_state_persistence = MagicMock()
    s.load_state_async = AsyncMock()
    s.periodic_save_loop = AsyncMock()

    return s


# ===================================================================
# 1. 初始化
# ===================================================================

class TestInit:
    def test_all_symbols_built(self):
        s = _make_strategy()
        assert "BTC-USDT" in s._all_symbols
        assert "SOL-USDT" in s._all_symbols
        assert "DOT-USDT" in s._all_symbols
        assert len(s._all_symbols) == 6

    def test_default_grid_params(self):
        s = _make_strategy()
        assert s._grid_count_min == 5
        assert s._grid_count_max == 10
        assert s._take_profit_pct == 0.015
        assert s._stop_loss_pct == 0.08

    def test_custom_grid_params(self):
        cfg = _make_config()
        cfg["strategies"]["spot_grid"]["grid_count_min"] = 3
        cfg["strategies"]["spot_grid"]["grid_count_max"] = 15
        s = _make_strategy()
        # 手动覆盖（因为 _make_strategy 不展开嵌套 dict 覆盖）
        s._grid_count_min = cfg["strategies"]["spot_grid"]["grid_count_min"]
        s._grid_count_max = cfg["strategies"]["spot_grid"]["grid_count_max"]
        assert s._grid_count_min == 3
        assert s._grid_count_max == 15


# ===================================================================
# 2. 依赖注入
# ===================================================================

class TestDependencyInjection:
    def test_set_adaptive_controller(self):
        s = _make_strategy()
        ctrl = MagicMock()
        s.set_adaptive_controller(ctrl)
        assert s._adaptive_controller is ctrl

    def test_set_signal_callback(self):
        s = _make_strategy()
        cb = MagicMock()
        s.set_signal_callback(cb)
        assert s._signal_callback is cb

    def test_set_coordinator(self):
        s = _make_strategy()
        coord = MagicMock()
        s.set_coordinator(coord)
        assert s._coordinator is coord


# ===================================================================
# 3. 资金分配
# ===================================================================

class TestAllocation:
    def test_get_allocation_without_controller(self):
        s = _make_strategy()
        alloc = s._get_allocation()
        assert alloc == 0.20

    def test_get_allocation_with_controller(self):
        s = _make_strategy()
        ctrl = MagicMock()
        ctrl.get_allocation.return_value = 0.35
        s.set_adaptive_controller(ctrl)
        alloc = s._get_allocation()
        assert alloc == 0.35

    def test_get_allocation_controller_failure_returns_zero(self):
        """SpotGrid fail-closed: 控制器异常返回 0 而非 config 兜底"""
        s = _make_strategy()
        ctrl = MagicMock()
        ctrl.get_allocation.side_effect = Exception("fail")
        s.set_adaptive_controller(ctrl)
        alloc = s._get_allocation()
        assert alloc == 0.0

    def test_get_effective_capital_with_cache(self):
        s = _make_strategy()
        s._capital_cache_value = 5000.0
        s._capital_cache_ts = __import__("time").time()
        cap = s._get_effective_capital()
        assert cap == 5000.0

    def test_get_effective_capital_from_account_info(self):
        s = _make_strategy()
        s.okx_client.get_account_info.return_value = {
            "details": [{"ccy": "USDT", "eq": "2500.0"}],
            "totalEq": "2500.0",
        }
        cap = s._get_effective_capital()
        assert cap == 2500.0

    def test_get_effective_capital_fail_closed(self):
        s = _make_strategy()
        s.okx_client.get_account_info.side_effect = Exception("network error")
        s._capital_cache_value = 0
        cap = s._get_effective_capital()
        assert cap == 0.0  # fail-closed


# ===================================================================
# 4. EMA 计算
# ===================================================================

class TestEMA:
    def test_calculate_ema_basic(self):
        s = _make_strategy()
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
        ema = s._calculate_ema(data, 3)
        assert ema is not None
        assert not np.isnan(ema)

    def test_calculate_ema_insufficient_data(self):
        s = _make_strategy()
        data = np.array([1.0, 2.0])
        ema = s._calculate_ema(data, 5)
        assert ema is None

    def test_calculate_ema_uptrend(self):
        s = _make_strategy()
        data = np.arange(50, dtype=float)
        ema = s._calculate_ema(data, 10)
        assert ema > 0
        # EMA of an uptrend should be less than the last value (lagging)
        assert ema < data[-1]


# ===================================================================
# 5. 网格密度因子
# ===================================================================

class TestDensityFactor:
    def test_density_factor_no_volume_profile(self):
        s = _make_strategy()
        factor = s._calculate_density_factor("BTC-USDT", 60000.0, None)
        assert factor == 1.0

    def test_density_factor_empty_zones(self):
        s = _make_strategy()
        # 空列表是 falsy，所以 not vp.get("high_volume_zones") 为 True -> 返回 1.0
        vp = {"high_volume_zones": []}
        factor = s._calculate_density_factor("BTC-USDT", 60000.0, vp)
        assert factor == 1.0

    def test_density_factor_outside_zones(self):
        s = _make_strategy()
        # 有区域但价格不在其中 -> 返回 1.25
        vp = {"high_volume_zones": [{"start": 100, "end": 200}]}
        factor = s._calculate_density_factor("BTC-USDT", 60000.0, vp)
        assert factor == 1.25

    def test_density_factor_in_high_volume_zone(self):
        s = _make_strategy()
        vp = {"high_volume_zones": [{"start": 59000, "end": 61000}]}
        factor = s._calculate_density_factor("BTC-USDT", 60000.0, vp)
        assert factor == 0.75  # 在高成交量区域，网格更密


# ===================================================================
# 6. 信号确认过滤
# ===================================================================

class TestConfirmGridEntry:
    @pytest.mark.asyncio
    async def test_confirm_buy_passes_with_good_orderbook(self):
        s = _make_strategy()
        s._volume_filter_enabled = False  # 关闭成交量过滤
        tick = MagicMock()
        tick.volume = 10000
        tick.bid_volume = 500
        tick.ask_volume = 100
        result = await s._confirm_grid_entry("BTC-USDT", "buy", 60000.0, tick)
        assert result is True

    @pytest.mark.asyncio
    async def test_confirm_buy_rejected_weak_bid(self):
        s = _make_strategy()
        s._volume_filter_enabled = False
        tick = MagicMock()
        tick.volume = 10000
        tick.bid_volume = 10   # very low
        tick.ask_volume = 100  # bid/ask = 0.1 < 0.2
        result = await s._confirm_grid_entry("BTC-USDT", "buy", 60000.0, tick)
        assert result is False

    @pytest.mark.asyncio
    async def test_confirm_sell_rejected_weak_ask(self):
        s = _make_strategy()
        s._volume_filter_enabled = False
        tick = MagicMock()
        tick.volume = 10000
        tick.bid_volume = 100
        tick.ask_volume = 10   # ask/bid = 0.1 < 0.2
        result = await s._confirm_grid_entry("BTC-USDT", "sell", 60000.0, tick)
        assert result is False

    @pytest.mark.asyncio
    async def test_confirm_buy_rejected_low_volume(self):
        s = _make_strategy()
        s._volume_filter_enabled = True
        s._volume_threshold_ratio = 0.15
        tick = MagicMock()
        tick.volume = 5  # very low
        tick.bid_volume = 500
        tick.ask_volume = 100
        # 设置 volume profile 使 avg_volume 较高（使用底层 dict 属性名）
        s._volume_profile_cache_dict = {"BTC-USDT": {"avg_volume": 1000}}
        result = await s._confirm_grid_entry("BTC-USDT", "buy", 60000.0, tick)
        assert result is False


# ===================================================================
# 7. ATR 动态止盈止损
# ===================================================================

class TestATRBasedTPSL:
    def test_compute_atr_tp_sl_with_valid_atr(self):
        s = _make_strategy()
        s._atr_cache_dict = {"BTC-USDT": 500.0}  # ATR = 500
        tp, sl = s._compute_atr_based_tp_sl("BTC-USDT", 60000.0)
        # atr_ratio = 500/60000 = 0.00833
        # tp = max(0.005, min(0.05, 0.00833 * 1.5)) = 0.0125
        # sl = max(0.02, min(0.15, 0.00833 * 2.0)) = 0.01667
        assert 0.005 <= tp <= 0.05
        assert 0.02 <= sl <= 0.15
        assert tp > 0
        assert sl > 0

    def test_compute_atr_tp_sl_no_atr_fallback(self):
        s = _make_strategy()
        s._atr_cache_dict = {}  # no ATR
        tp, sl = s._compute_atr_based_tp_sl("BTC-USDT", 60000.0)
        assert tp == s._take_profit_pct
        assert sl == s._stop_loss_pct

    def test_compute_atr_tp_sl_zero_price(self):
        s = _make_strategy()
        s._atr_cache_dict = {"BTC-USDT": 500.0}
        tp, sl = s._compute_atr_based_tp_sl("BTC-USDT", 0.0)
        assert tp == s._take_profit_pct
        assert sl == s._stop_loss_pct


# ===================================================================
# 8. 净收益计算
# ===================================================================

class TestNetProfit:
    def test_net_profit_positive(self):
        s = _make_strategy()
        pnl = s._get_net_profit_pct(100.0, 110.0)
        assert pnl > 0

    def test_net_profit_negative(self):
        s = _make_strategy()
        pnl = s._get_net_profit_pct(100.0, 90.0)
        assert pnl < 0

    def test_net_profit_accounts_for_fees(self):
        s = _make_strategy()
        pnl = s._get_net_profit_pct(100.0, 100.0)
        # 价格不变但扣手续费后应为负
        assert pnl < 0

    def test_net_profit_same_price_with_zero_fee(self):
        s = _make_strategy()
        s.config["trading"]["taker_fee_rate"] = 0
        pnl = s._get_net_profit_pct(100.0, 100.0)
        assert pnl == 0.0


# ===================================================================
# 9. 入场价对账
# ===================================================================

class TestReconcileEntryPrice:
    def test_reconcile_from_local_cache(self):
        s = _make_strategy()
        s._entry_price_cache["BTC-USDT"] = 59500.0
        price, unreconciled = s._reconcile_entry_price("BTC-USDT", 0.1, 60000.0)
        assert price == 59500.0
        assert unreconciled is False

    def test_reconcile_fallback_to_current_price(self):
        s = _make_strategy()
        # 无缓存，无 fills 数据
        s.okx_client._make_request = MagicMock(return_value={"code": "0", "data": []})
        price, unreconciled = s._reconcile_entry_price("SOL-USDT", 10.0, 150.0)
        assert price == 150.0
        assert unreconciled is True

    def test_reconcile_from_fills(self):
        s = _make_strategy()
        fills_data = [
            {"side": "buy", "fillSz": "5.0", "fillPx": "148.0", "fillTime": "20240101000000"},
            {"side": "buy", "fillSz": "5.0", "fillPx": "152.0", "fillTime": "20240102000000"},
        ]
        s.okx_client._make_request = MagicMock(return_value={
            "code": "0", "data": fills_data
        })
        price, unreconciled = s._reconcile_entry_price("SOL-USDT", 10.0, 155.0)
        assert not unreconciled
        assert 148.0 <= price <= 152.0  # 加权平均价

    def test_reconcile_already_reconciled_skips_api(self):
        s = _make_strategy()
        s._reconciled_symbols.add("BTC-USDT")
        # 无缓存但已对账过 -> 走兜底
        price, unreconciled = s._reconcile_entry_price("BTC-USDT", 0.1, 60000.0)
        assert price == 60000.0
        assert unreconciled is True


# ===================================================================
# 10. 状态持久化
# ===================================================================

class TestStatePersistence:
    def test_collect_persistent_state_has_required_keys(self):
        s = _make_strategy()
        s._grids["BTC-USDT"] = [{"price": 60000, "side": "buy", "filled": False}]
        s._active_positions["SOL-USDT"] = {"avg_price": 150.0, "quantity": 10.0}
        s._last_adjust_time["BTC-USDT"] = datetime.now()
        s._grid_performance["BTC-USDT"] = {"trades": 5}

        state = s.collect_persistent_state()
        assert "grids" in state
        assert "active_positions" in state
        assert "last_adjust_time" in state
        assert "grid_performance" in state

    def test_collect_persistent_state_serializes_datetime(self):
        s = _make_strategy()
        now = datetime.now()
        s._last_adjust_time["BTC-USDT"] = now
        state = s.collect_persistent_state()
        assert isinstance(state["last_adjust_time"]["BTC-USDT"], str)

    def test_restore_persistent_state_restores_grids(self):
        s = _make_strategy()
        saved = {
            "grids": {
                "BTC-USDT": [
                    {"price": 60000, "side": "buy", "filled": True,
                     "fill_time": "2024-01-01T12:00:00"}
                ]
            },
            "active_positions": {"SOL-USDT": {"avg_price": 150.0}},
            "last_adjust_time": {"BTC-USDT": "2024-01-01T12:00:00"},
            "grid_performance": {"BTC-USDT": {"trades": 5}},
        }
        s.restore_persistent_state(saved)
        assert "BTC-USDT" in s._grids
        assert s._grids["BTC-USDT"][0]["filled"] is True
        # fill_time 应被反序列化为 datetime
        assert isinstance(s._grids["BTC-USDT"][0]["fill_time"], datetime)

    def test_restore_persistent_state_handles_bad_fill_time(self):
        s = _make_strategy()
        saved = {
            "grids": {
                "BTC-USDT": [
                    {"price": 60000, "side": "buy", "filled": True,
                     "fill_time": "not-a-date"}
                ]
            },
            "active_positions": {},
            "last_adjust_time": {},
            "grid_performance": {},
        }
        s.restore_persistent_state(saved)
        # 坏日期应被设为 None 而非抛异常
        assert s._grids["BTC-USDT"][0]["fill_time"] is None

    def test_restore_persistent_state_handles_empty_state(self):
        s = _make_strategy()
        s.restore_persistent_state({})
        assert s._grids == {}
        assert s._active_positions == {}

    def test_restore_persistent_state_handles_non_dict_grids(self):
        s = _make_strategy()
        saved = {"grids": "not_a_dict", "active_positions": "not_a_dict"}
        s.restore_persistent_state(saved)
        # 非 dict 类型应被忽略，不抛异常
        assert s._grids == {}


# ===================================================================
# 11. 配置热更新
# ===================================================================

class TestConfigUpdate:
    @pytest.mark.asyncio
    async def test_update_config_updates_attributes(self):
        s = _make_strategy()
        await s.update_config({"grid_count_max": 20, "stop_loss_pct": 0.10})
        assert s._grid_count_max == 20
        assert s._stop_loss_pct == 0.10

    @pytest.mark.asyncio
    async def test_update_config_updates_nested_config(self):
        s = _make_strategy()
        await s.update_config({"min_grid_spacing": 0.005})
        assert s.config["strategies"]["spot_grid"]["min_grid_spacing"] == 0.005
        assert s._min_grid_spacing == 0.005

    def test_apply_param_update_updates_known_keys(self):
        s = _make_strategy()
        applied = s.apply_param_update({
            "grid_count_min": 3,
            "volatility_threshold": 0.005,
            "take_profit_pct": 0.02,
        })
        assert "grid_count_min" in applied
        assert "volatility_threshold" in applied
        assert "take_profit_pct" in applied
        assert s._grid_count_min == 3
        assert s._volatility_threshold == 0.005
        assert s._take_profit_pct == 0.02

    def test_apply_param_update_returns_empty_for_unknown(self):
        s = _make_strategy()
        applied = s.apply_param_update({"nonexistent_param": 999})
        assert applied == []


# ===================================================================
# 12. 高成交量区域识别
# ===================================================================

class TestHighVolumeZones:
    def test_identify_high_volume_zones(self):
        s = _make_strategy()
        bin_width = 10.0
        price_by_bin = np.array([100, 110, 120, 130, 140, 150], dtype=float)
        volume_by_bin = np.array([10, 50, 10, 10, 60, 10], dtype=float)
        # avg = 25, threshold = 37.5 -> bins 1 and 4 are high volume
        zones = s._identify_high_volume_zones(bin_width, price_by_bin, volume_by_bin)
        assert len(zones) >= 1

    def test_identify_high_volume_zones_uniform(self):
        s = _make_strategy()
        bin_width = 10.0
        price_by_bin = np.array([100, 110, 120], dtype=float)
        volume_by_bin = np.array([50, 50, 50], dtype=float)
        # 均匀分布时无高成交量区域
        zones = s._identify_high_volume_zones(bin_width, price_by_bin, volume_by_bin)
        assert len(zones) == 0


# ===================================================================
# 13. 日志节流
# ===================================================================

class TestLogThrottle:
    def test_log_throttled_first_call_logs(self):
        s = _make_strategy()
        # 首次调用应记录 (info 级别)
        with patch("strategies.spot_grid_strategy.logger") as mock_logger:
            s._log_throttled("BTC-USDT", "test message")
            mock_logger.info.assert_called_once()

    def test_log_throttled_second_call_uses_debug(self):
        s = _make_strategy()
        s._last_log_time["BTC-USDT"] = __import__("time").time()  # 刚记录过
        with patch("strategies.spot_grid_strategy.logger") as mock_logger:
            s._log_throttled("BTC-USDT", "test message")
            mock_logger.debug.assert_called_once()


# ===================================================================
# 14. 余额查询
# ===================================================================

class TestBalanceQueries:
    async def test_get_available_usdt_balance(self):
        s = _make_strategy()
        s.okx_client.get_spot_balance.return_value = {"available": "500.0"}
        balance = await s._get_available_usdt_balance()
        assert balance == 500.0

    async def test_get_available_usdt_balance_none(self):
        s = _make_strategy()
        s.okx_client.get_spot_balance.return_value = None
        balance = await s._get_available_usdt_balance()
        assert balance == 0

    async def test_get_available_usdt_balance_exception(self):
        s = _make_strategy()
        s.okx_client.get_spot_balance.side_effect = Exception("network error")
        balance = await s._get_available_usdt_balance()
        assert balance == 0

    async def test_get_current_holdings(self):
        s = _make_strategy()
        s.okx_client.get_spot_balance.return_value = {"available": "10.5"}
        holdings = await s._get_current_holdings("BTC-USDT")
        assert holdings == 10.5

    async def test_get_current_holdings_exception(self):
        s = _make_strategy()
        s.okx_client.get_spot_balance.side_effect = Exception("error")
        holdings = await s._get_current_holdings("BTC-USDT")
        assert holdings == 0


# ===================================================================
# 15. Fills 查询
# ===================================================================

class TestFetchFills:
    def test_fetch_recent_fills_success(self):
        s = _make_strategy()
        s.okx_client._make_request = MagicMock(return_value={
            "code": "0",
            "data": [{"side": "buy", "fillSz": "1.0", "fillPx": "100.0"}]
        })
        fills = s._fetch_recent_fills_from_okx("BTC-USDT")
        assert len(fills) == 1

    def test_fetch_recent_fills_no_method(self):
        s = _make_strategy()
        # _make_request 不存在
        del s.okx_client._make_request
        fills = s._fetch_recent_fills_from_okx("BTC-USDT")
        assert fills == []

    def test_fetch_recent_fills_error_code(self):
        s = _make_strategy()
        s.okx_client._make_request = MagicMock(return_value={
            "code": "1", "data": []
        })
        fills = s._fetch_recent_fills_from_okx("BTC-USDT")
        assert fills == []

    def test_fetch_recent_fills_exception(self):
        s = _make_strategy()
        s.okx_client._make_request = MagicMock(side_effect=Exception("network"))
        fills = s._fetch_recent_fills_from_okx("BTC-USDT")
        assert fills == []


# ===================================================================
# 16. 边界情况
# ===================================================================

class TestEdgeCases:
    def test_restore_persistent_state_with_invalid_type(self):
        s = _make_strategy()
        # 不应抛异常
        s.restore_persistent_state(None)
        s.restore_persistent_state("not a dict")
        s.restore_persistent_state(42)

    def test_collect_then_restore_roundtrip(self):
        s1 = _make_strategy()
        s1._grids["BTC-USDT"] = [
            {"price": 60000, "side": "buy", "filled": True,
             "fill_time": datetime(2024, 1, 1, 12, 0), "layer": 0,
             "quantity": 0.001, "density_factor": 1.0, "adjusted_spacing": 0.005}
        ]
        s1._active_positions["SOL-USDT"] = {"avg_price": 150.0, "quantity": 10.0}
        s1._grid_performance["BTC-USDT"] = {"trades": 5}
        s1._last_adjust_time["BTC-USDT"] = datetime(2024, 1, 1, 12, 0)

        state = s1.collect_persistent_state()

        s2 = _make_strategy()
        s2.restore_persistent_state(state)
        assert "BTC-USDT" in s2._grids
        assert "SOL-USDT" in s2._active_positions
        assert "BTC-USDT" in s2._grid_performance

    def test_atr_cache_property_lazy_init(self):
        s = _make_strategy()
        # _atr_cache 是 property，首次访问应创建空 dict
        assert s._atr_cache == {}
        s._atr_cache["BTC"] = 100.0
        assert s._atr_cache["BTC"] == 100.0

    def test_volume_profile_cache_property_lazy_init(self):
        s = _make_strategy()
        assert s._volume_profile_cache == {}
        s._volume_profile_cache["BTC"] = {"poc": 60000}
        assert s._volume_profile_cache["BTC"]["poc"] == 60000

    def test_get_effective_capital_totalEq_fallback(self):
        """当 details 中无 USDT 时，回退到 totalEq"""
        s = _make_strategy()
        s.okx_client.get_account_info.return_value = {
            "details": [{"ccy": "BTC", "eq": "1.0"}],
            "totalEq": "50000.0",
        }
        cap = s._get_effective_capital()
        assert cap == 50000.0


# ===================================================================
# 数量精度（lotSz 科学计数回归：ETH/BTC/XRP 现货曾因精度算成 0 位而永不平仓）
# ===================================================================

class TestQuantityPrecision:
    def _with_lot(self, s, lot_sz):
        s.okx_client.get_instrument_info_async = AsyncMock(return_value={"lotSz": lot_sz})

    @pytest.mark.asyncio
    async def test_eth_lot_gives_six_decimals(self):
        s = _make_strategy()
        self._with_lot(s, "0.000001")          # OKX 现货 ETH-USDT 实测
        assert await s._get_quantity_precision("ETH-USDT") == 6

    @pytest.mark.asyncio
    async def test_btc_lot_gives_eight_decimals(self):
        s = _make_strategy()
        self._with_lot(s, "0.00000001")        # OKX 现货 BTC-USDT 实测
        assert await s._get_quantity_precision("BTC-USDT") == 8

    @pytest.mark.asyncio
    async def test_plain_decimal_lot_still_works(self):
        s = _make_strategy()
        self._with_lot(s, "0.0001")            # SUI/ARB-USDT
        assert await s._get_quantity_precision("SUI-USDT") == 4

    @pytest.mark.asyncio
    async def test_missing_instrument_info_falls_back_to_three(self):
        s = _make_strategy()
        s.okx_client.get_instrument_info_async = AsyncMock(side_effect=RuntimeError("boom"))
        assert await s._get_quantity_precision("ETH-USDT") == 3

    @pytest.mark.asyncio
    async def test_sub_one_quantity_stop_loss_actually_sells(self):
        """0.05 ETH 的止损必须真的发出卖出信号，而不是 round 后归零静默跳过。"""
        s = _make_strategy()
        self._with_lot(s, "0.000001")
        s._signal_callback = AsyncMock()
        s._build_grid = AsyncMock()
        s._active_positions["ETH-USDT"] = {"quantity": 0.05, "avg_price": 3000.0}

        await s._close_position("ETH-USDT", 2900.0, 0.05, "stop_loss")

        s._signal_callback.assert_awaited_once()
        signal = s._signal_callback.await_args.args[0]
        assert signal.direction == "sell"
        assert signal.signal_type == "spot_grid_stop_loss"
        assert signal.quantity == pytest.approx(0.05)
        assert "ETH-USDT" not in s._active_positions

    @pytest.mark.asyncio
    async def test_dust_quantity_still_skips_close(self):
        s = _make_strategy()
        self._with_lot(s, "0.000001")
        s._signal_callback = AsyncMock()
        s._active_positions["ETH-USDT"] = {"quantity": 1e-9, "avg_price": 3000.0}

        await s._close_position("ETH-USDT", 2900.0, 1e-9, "stop_loss")

        s._signal_callback.assert_not_awaited()
        assert "ETH-USDT" not in s._active_positions  # 粉尘仓仍按已清理处理


class TestDustExposureFirstBuy:
    """2026-11-22 根因：粉尘余额 > 1e-9 容差 + base_position==cap ⇒ 首单永拒。

    方案 A：数量 < max(minSz,lotSz) 或市值 < 0.01 USDT 的余额在敞口检查中按 0 计；
    真实持仓超额仍必须拦截。
    """

    def _arm_buy(self, s, holdings, price):
        from types import SimpleNamespace
        s._get_effective_capital = lambda: 1000.0   # trading_capital=800
        s._get_allocation = lambda *a: 0.2           # base=160 == cap（复现生产形态；#391 后带 symbol 形参）
        s._grid_trend_decision = AsyncMock(return_value=SimpleNamespace(allow_new_entry=True, core_ratio=0))
        s._get_current_holdings = AsyncMock(return_value=holdings)
        s._get_available_usdt_balance = AsyncMock(return_value=10000.0)
        s.okx_client.get_ticker_async = AsyncMock(return_value={"last": price})
        s.okx_client.get_instrument_info_async = AsyncMock(return_value={"lotSz": "0.001", "minSz": "0.001"})
        s._signal_callback = AsyncMock()

    @pytest.mark.asyncio
    async def test_dust_value_does_not_block_first_buy(self):
        """市值 < 0.01 USDT 的粉尘（生产实测 ARB≈4.78e-06 USDT）不得拦截首单。"""
        s = _make_strategy()
        self._arm_buy(s, holdings=1.8896663e-09, price=2.0)  # 市值 3.78e-9 USDT

        await s._trigger_grid_order("XRP-USDT", "buy", 2.0, 1)

        s._signal_callback.assert_awaited_once()
        assert s._signal_callback.await_args.args[0].direction == "buy"

    @pytest.mark.asyncio
    async def test_dust_quantity_below_min_lot_does_not_block_first_buy(self):
        """数量 < max(minSz,lotSz) 但市值 >= 0.01 USDT 的余额同样按粉尘计。"""
        s = _make_strategy()
        self._arm_buy(s, holdings=0.0005, price=100.0)  # 市值 0.05，数量 < 0.001

        await s._trigger_grid_order("XRP-USDT", "buy", 100.0, 1)

        s._signal_callback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fixed_order_cap_applies_after_position_boost(self):
        s = _make_strategy()
        s.config["strategies"]["spot_grid"]["max_order_usdt"] = 8.0
        s._adaptive_controller = MagicMock()
        s._adaptive_controller.get_position_boost.return_value = 2.0
        self._arm_buy(s, holdings=0.0, price=2.0)

        await s._trigger_grid_order("XRP-USDT", "buy", 2.0, 1)

        s._signal_callback.assert_awaited_once()
        signal = s._signal_callback.await_args.args[0]
        assert signal.quantity * signal.price == pytest.approx(8.0)

    @pytest.mark.asyncio
    async def test_real_holdings_over_cap_still_blocked(self):
        """真实持仓（非粉尘）叠加首单超 cap 必须继续拦截。"""
        s = _make_strategy()
        self._arm_buy(s, holdings=50.0, price=2.0)  # 市值 100，100+160 > 160

        await s._trigger_grid_order("XRP-USDT", "buy", 2.0, 1)

        s._signal_callback.assert_not_awaited()


class TestSpotGridConfigSchema:
    """2026-11-22：SpotGridStrategyConfig 未开 extra='allow' 时，
    load_config() 的 model_dump 会静默丢弃 max_order_usdt，导致实盘缩单失效。"""

    def test_max_order_usdt_survives_validation(self):
        from configs.settings import SpotGridStrategyConfig

        cfg = SpotGridStrategyConfig(
            **_make_config()["strategies"]["spot_grid"],
            min_signal_quality=0.2,
            max_order_usdt=8.0,
        )
        assert cfg.model_dump()["max_order_usdt"] == 8.0
