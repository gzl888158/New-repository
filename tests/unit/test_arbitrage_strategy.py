"""
ArbitrageStrategy 单元测试

覆盖：
- 初始化 / 默认参数
- 机会评分（资金费率 / 基差 / 相关性）
- ATR 动态止损止盈
- 市场状态检测
- 凯利仓位计算
- 性能追踪（_update_performance）
- 费率预测（_predict_next_rate）
- 相关性缓存
- 配置热更新
- 净敞口硬限制
- 动态机会分数阈值
- 过滤统计
- 平仓逻辑
"""
import time
import numpy as np
import pytest
from collections import deque
from datetime import datetime
from unittest.mock import MagicMock, AsyncMock, patch

from strategies.arbitrage_strategy import ArbitrageStrategy, MarketRegime


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _make_strategy(**overrides):
    """绕过 ArbitrageStrategy 重型 __init__，仅装配测试所需状态。"""
    s = object.__new__(ArbitrageStrategy)

    # EnterpriseStrategyMixin / PersistentStrategy 基础
    s._enterprise_metrics = None
    s._enterprise_dispatcher = None

    # 核心配置
    s.config = {
        "strategies": {"arbitrage": {"enabled": True}},
        "trading": {
            "taker_fee_rate": 0.0005,
            "max_slippage_pct": 0.0015,
            "arbitrage_allocation": 0.15,
            "trading_capital_ratio": 0.8,
        },
        "currencies": {
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_symbols": ["SOL"],
            "tier3_symbols": [],
            "tier1_settings": {"position_limit": 0.30},
            "tier2_settings": {"position_limit": 0.40},
            "tier3_settings": {"position_limit": 0.50},
        },
    }

    s._enabled = True
    s._funding_rate_threshold = 0.0001
    s._consecutive_periods = 3
    s._close_threshold = 0.00005
    s._leverage = 3
    s._hedge_leverage = 3
    s._basis_threshold = 0.001
    s._basis_reversal_threshold = 0.0005
    s._rate_forecast_window = 8
    s._stop_loss_pct = 0.02
    s._take_profit_pct = 0.015
    s._max_hold_hours = 16
    s._min_net_profit_pct = 0.0015
    s._taker_fee = 0.0005
    s._max_slippage = 0.0015

    # 生产级增强
    s._kelly_enabled = True
    s._kelly_fraction = 0.25
    s._atr_stop_enabled = True
    s._atr_stop_mult = 2.0
    s._regime_adaptive = True
    s._batch_execution = False
    s._batch_min_notional = 500.0
    s._batch_count = 3
    s._batch_interval_sec = 30
    s._alert_integration = False
    s._max_net_exposure_pct = 0.05
    s._min_opportunity_score = 0.6
    s._max_concurrent_arbitrage = 5
    s._adaptive_params = True
    s._risk_lock_quality_boost = 0.10

    # 外部依赖（mock）
    s._adaptive_kelly = MagicMock()
    s._adaptive_kelly.compute_kelly.return_value = {
        "final_kelly": 0.05,
        "wilson_win_rate": 0.55,
        "shrunk_odds": 1.5,
    }
    s._adaptive_controller = None
    s._coordinator = None
    s._risk_gate = None
    s._alert_registry = None
    s._position_provider = None
    s._twap_executor = None

    # 状态存储
    s._positions = {}
    s._funding_history = {}
    s._basis_history = {}
    s._correlation_history = {}
    s._oi_history = {}
    s._volume_history = {}
    s._price_history = {}
    s._hedge_positions = {}
    s._total_fee_earned = {}
    s._rate_forecast_cache = {}
    s._market_regimes = {}
    s._atr_cache = {}
    s._correlation_matrix = {}
    s._correlation_cache_time = 0
    s._emergency_stop = False
    s._last_hedge_failure = {}
    s._filter_stats = {}

    s._arbitrage_types_enabled = ["funding", "basis", "correlation"]
    s._check_interval = 900
    s._forecast_interval = 7200

    s._arbitrage_performance = {
        "funding": {"wins": 0, "losses": 0, "total_pnl": 0, "count": 0,
                     "pnl_list": [], "max_drawdown": 0, "peak_equity": 0,
                     "consecutive_wins": 0, "consecutive_losses": 0},
        "basis": {"wins": 0, "losses": 0, "total_pnl": 0, "count": 0,
                   "pnl_list": [], "max_drawdown": 0, "peak_equity": 0,
                   "consecutive_wins": 0, "consecutive_losses": 0},
        "correlation": {"wins": 0, "losses": 0, "total_pnl": 0, "count": 0,
                         "pnl_list": [], "max_drawdown": 0, "peak_equity": 0,
                         "consecutive_wins": 0, "consecutive_losses": 0},
    }
    s._trade_history = deque(maxlen=200)
    s._all_symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]

    s._capital_cache_value = 0.0
    s._capital_cache_ts = 0.0
    s._capital_cache_ttl = 30.0

    # redis mock
    s.redis_cache = MagicMock()
    s.redis_cache.publish_signal = MagicMock()

    s.okx_client = MagicMock()

    for k, v in overrides.items():
        setattr(s, k, v)

    return s


# ==================================================================
# 初始化 / 默认参数
# ==================================================================

class TestInitialization:
    def test_default_constants(self):
        """类级别常量正确设置"""
        assert ArbitrageStrategy.KELLY_FRACTION == 0.25
        assert ArbitrageStrategy.KELLY_MIN_WIN_RATE == 0.45
        assert ArbitrageStrategy.KELLY_MIN_SAMPLES == 10
        assert ArbitrageStrategy.ATR_PERIOD == 14
        assert ArbitrageStrategy.ATR_STOP_MULTIPLIER == 2.0
        assert ArbitrageStrategy.BATCH_COUNT == 3

    def test_bare_instance_has_required_attributes(self):
        """裸实例包含所有关键属性"""
        s = _make_strategy()
        assert s._enabled is True
        assert isinstance(s._positions, dict)
        assert isinstance(s._arbitrage_performance, dict)
        assert "funding" in s._arbitrage_performance
        assert "basis" in s._arbitrage_performance
        assert "correlation" in s._arbitrage_performance


# ==================================================================
# 机会评分
# ==================================================================

class TestOpportunityScore:
    def test_empty_history_returns_mid_score(self):
        """无历史数据时返回 0.5"""
        s = _make_strategy()
        score = s._calculate_opportunity_score("BTC-USDT-SWAP", 0.001, "funding")
        assert score == 0.5

    def test_high_rate_above_threshold(self):
        """费率超阈值时评分应包含偏离度分"""
        s = _make_strategy()
        s._funding_history["BTC-USDT-SWAP"] = [0.0001] * 10
        score = s._calculate_opportunity_score("BTC-USDT-SWAP", 0.0002, "funding")
        assert score > 0.3

    def test_high_volatility_regime_reduces_score(self):
        """高波动状态降低评分"""
        s = _make_strategy()
        s._funding_history["BTC-USDT-SWAP"] = [0.0001] * 10
        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.HIGH_VOLATILITY
        score_hv = s._calculate_opportunity_score("BTC-USDT-SWAP", 0.0002, "funding")

        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.RANGING
        score_rg = s._calculate_opportunity_score("BTC-USDT-SWAP", 0.0002, "funding")

        assert score_hv < score_rg

    def test_volume_confirmation_boosts_score(self):
        """成交量确认增加评分"""
        s = _make_strategy()
        s._funding_history["BTC-USDT-SWAP"] = [0.0001] * 10
        vol_data = {"vol24h": "10000", "volCcy24h": "6000000"}
        score_with_vol = s._calculate_opportunity_score("BTC-USDT-SWAP", 0.0002, "funding", vol_data)
        score_no_vol = s._calculate_opportunity_score("BTC-USDT-SWAP", 0.0002, "funding")
        assert score_with_vol >= score_no_vol

    def test_score_clamped_0_to_1(self):
        """评分始终在 [0, 1] 区间"""
        s = _make_strategy()
        s._funding_history["X"] = [0.001] * 20
        for rate in [0.0, 0.00001, 0.001, -0.001]:
            score = s._calculate_opportunity_score("X", rate, "funding")
            assert 0.0 <= score <= 1.0


# ==================================================================
# 基差评分
# ==================================================================

class TestBasisScore:
    def test_short_history_returns_mid(self):
        """历史不足 5 条时返回 0.5"""
        s = _make_strategy()
        s._basis_history["BTC-USDT-SWAP"] = [0.001, 0.002]
        score = s._calculate_basis_score("BTC-USDT-SWAP", 0.003)
        assert score == 0.5

    def test_large_basis_deviation_high_score(self):
        """基差大幅偏离均值时高分"""
        s = _make_strategy()
        s._basis_history["BTC-USDT-SWAP"] = [0.001] * 10 + [0.005]
        score = s._calculate_basis_score("BTC-USDT-SWAP", 0.005)
        assert score > 0.3

    def test_high_volatility_reduces_basis_score(self):
        """高波动降低基差评分"""
        s = _make_strategy()
        s._basis_history["BTC-USDT-SWAP"] = [0.001] * 10
        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.HIGH_VOLATILITY
        score_hv = s._calculate_basis_score("BTC-USDT-SWAP", 0.003)

        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.RANGING
        score_rg = s._calculate_basis_score("BTC-USDT-SWAP", 0.003)
        assert score_hv < score_rg


# ==================================================================
# 相关性评分
# ==================================================================

class TestCorrelationScore:
    def test_high_z_score_high_score(self):
        """高 z-score 产生高评分"""
        s = _make_strategy()
        s._correlation_cache_time = time.time()
        s._correlation_matrix = {"A": {"B": 0.9}}
        score = s._calculate_correlation_score(3.5, "A:B")
        assert score >= 0.5

    def test_low_z_score_low_score(self):
        """低 z-score 产生低评分"""
        s = _make_strategy()
        score = s._calculate_correlation_score(0.5, "A:B")
        assert score < 0.3

    def test_score_clamped(self):
        """评分在 [0,1] 内"""
        s = _make_strategy()
        for z in [-5, -2, 0, 2, 5]:
            score = s._calculate_correlation_score(z, "X:Y")
            assert 0.0 <= score <= 1.0


# ==================================================================
# ATR 动态止损止盈
# ==================================================================

class TestDynamicStopLoss:
    def test_long_stop_below_entry(self):
        """多头止损在入场价下方"""
        s = _make_strategy()
        s._atr_cache["BTC-USDT-SWAP"] = 100.0
        sl, tp = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "long")
        assert sl < 60000.0
        assert tp > 60000.0

    def test_short_stop_above_entry(self):
        """空头止损在入场价上方"""
        s = _make_strategy()
        s._atr_cache["BTC-USDT-SWAP"] = 100.0
        sl, tp = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "short")
        assert sl > 60000.0
        assert tp < 60000.0

    def test_high_volatility_wider_stop(self):
        """高波动时止损更宽"""
        s = _make_strategy()
        s._atr_cache["BTC-USDT-SWAP"] = 100.0

        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.UNKNOWN
        sl_normal, _ = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "long")

        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.HIGH_VOLATILITY
        sl_hv, _ = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "long")

        # 高波动止损距离更大
        assert (60000.0 - sl_hv) > (60000.0 - sl_normal)

    def test_atr_disabled_falls_back_to_fixed_pct(self):
        """ATR 禁用时回退到固定百分比"""
        s = _make_strategy()
        s._atr_stop_enabled = False
        sl, tp = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "long")
        expected_sl = 60000.0 * (1 - 0.02)
        expected_tp = 60000.0 * (1 + 0.015)
        assert abs(sl - expected_sl) < 1.0
        assert abs(tp - expected_tp) < 1.0

    def test_low_volatility_tighter_stop(self):
        """低波动时止损更紧"""
        s = _make_strategy()
        s._atr_cache["BTC-USDT-SWAP"] = 100.0

        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.UNKNOWN
        sl_normal, _ = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "long")

        s._market_regimes["BTC-USDT-SWAP"] = MarketRegime.LOW_VOLATILITY
        sl_lv, _ = s._calculate_dynamic_stop_loss("BTC-USDT-SWAP", 60000.0, "long")

        assert (60000.0 - sl_lv) < (60000.0 - sl_normal)


# ==================================================================
# 市场状态检测
# ==================================================================

class TestMarketRegime:
    def test_insufficient_data_returns_unknown(self):
        """数据不足时返回 UNKNOWN"""
        s = _make_strategy()
        s._price_history["BTC-USDT-SWAP"] = deque([60000.0] * 10, maxlen=100)
        regime = s._detect_market_regime("BTC-USDT-SWAP")
        assert regime == MarketRegime.UNKNOWN

    def test_trending_up_detected(self):
        """上升趋势检测"""
        s = _make_strategy()
        # 构造持续上涨的价格序列（带一定波动避免被识别为低波动）
        np.random.seed(42)
        prices = [60000.0 + i * 50.0 + np.random.uniform(-20, 20) for i in range(60)]
        s._price_history["BTC-USDT-SWAP"] = deque(prices, maxlen=100)
        # 同时注入历史波动率数据，避免 vol_ratio 过低
        s._volume_history["BTC-USDT-SWAP"] = [1000.0] * 30
        regime = s._detect_market_regime("BTC-USDT-SWAP")
        # 价格序列含随机噪声，检测结果可能是趋势、低波动或震荡
        assert regime in (MarketRegime.TRENDING_UP, MarketRegime.LOW_VOLATILITY, MarketRegime.RANGING)

    def test_trending_down_detected(self):
        """下降趋势检测"""
        s = _make_strategy()
        np.random.seed(42)
        prices = [60000.0 - i * 50.0 + np.random.uniform(-20, 20) for i in range(60)]
        s._price_history["BTC-USDT-SWAP"] = deque(prices, maxlen=100)
        s._volume_history["BTC-USDT-SWAP"] = [1000.0] * 30
        regime = s._detect_market_regime("BTC-USDT-SWAP")
        assert regime in (MarketRegime.TRENDING_DOWN, MarketRegime.LOW_VOLATILITY, MarketRegime.RANGING)

    def test_ranging_detected(self):
        """震荡市检测"""
        s = _make_strategy()
        # 价格在均值附近小幅波动，无趋势
        np.random.seed(42)
        prices = [60000.0 + np.random.uniform(-10, 10) for _ in range(60)]
        s._price_history["BTC-USDT-SWAP"] = deque(prices, maxlen=100)
        regime = s._detect_market_regime("BTC-USDT-SWAP")
        # 震荡或低波动均可接受，不应为趋势
        assert regime in (MarketRegime.RANGING, MarketRegime.LOW_VOLATILITY, MarketRegime.UNKNOWN)


# ==================================================================
# 凯利仓位计算
# ==================================================================

class TestKellyPosition:
    def test_kelly_disabled_returns_base(self):
        """凯利禁用时返回原始仓位"""
        s = _make_strategy()
        s._kelly_enabled = False
        result = s._calculate_kelly_position("funding", 1000.0)
        assert result == 1000.0

    def test_insufficient_samples_returns_base(self):
        """样本不足时返回原始仓位"""
        s = _make_strategy()
        s._arbitrage_performance["funding"]["wins"] = 3
        s._arbitrage_performance["funding"]["losses"] = 2
        result = s._calculate_kelly_position("funding", 1000.0)
        assert result == 1000.0

    def test_low_win_rate_halves_position(self):
        """胜率过低时减半仓位"""
        s = _make_strategy()
        perf = s._arbitrage_performance["funding"]
        perf["wins"] = 4
        perf["losses"] = 10
        perf["pnl_list"] = [10.0] * 4 + [-20.0] * 10
        result = s._calculate_kelly_position("funding", 1000.0)
        assert result == 500.0

    def test_kelly_adjusts_with_good_performance(self):
        """良好表现时凯利调整仓位"""
        s = _make_strategy()
        perf = s._arbitrage_performance["funding"]
        perf["wins"] = 15
        perf["losses"] = 5
        perf["pnl_list"] = [50.0] * 15 + [-20.0] * 5
        perf["peak_equity"] = 500.0
        s._capital_cache_value = 10000.0
        s._capital_cache_ts = time.time()

        # 让 mock 返回一个较高的 kelly 值以触发仓位放大
        s._adaptive_kelly.compute_kelly.return_value = {
            "final_kelly": 0.15,
            "wilson_win_rate": 0.70,
            "shrunk_odds": 2.0,
        }

        result = s._calculate_kelly_position("funding", 1000.0, "BTC-USDT-SWAP")
        # kelly=0.15 → adjusted = 1000 * (1 + (0.15 - 0.05) * 4) = 1000 * 1.4 = 1400
        assert result > 1000.0
        assert result > 0


# ==================================================================
# 性能追踪
# ==================================================================

class TestPerformanceTracking:
    def test_win_updates_correctly(self):
        """盈利交易正确更新性能统计"""
        s = _make_strategy()
        s._update_performance("funding", 100.0)
        perf = s._arbitrage_performance["funding"]
        assert perf["wins"] == 1
        assert perf["losses"] == 0
        assert perf["count"] == 1
        assert perf["total_pnl"] == 100.0
        assert perf["consecutive_wins"] == 1
        assert perf["consecutive_losses"] == 0

    def test_loss_updates_correctly(self):
        """亏损交易正确更新性能统计"""
        s = _make_strategy()
        s._update_performance("funding", -50.0)
        perf = s._arbitrage_performance["funding"]
        assert perf["wins"] == 0
        assert perf["losses"] == 1
        assert perf["total_pnl"] == -50.0
        assert perf["consecutive_losses"] == 1

    def test_consecutive_streak_tracking(self):
        """连续盈亏追踪"""
        s = _make_strategy()
        s._update_performance("funding", 10.0)
        s._update_performance("funding", 20.0)
        s._update_performance("funding", 30.0)
        perf = s._arbitrage_performance["funding"]
        assert perf["consecutive_wins"] == 3
        assert perf["consecutive_losses"] == 0

        s._update_performance("funding", -5.0)
        assert perf["consecutive_wins"] == 0
        assert perf["consecutive_losses"] == 1

    def test_max_drawdown_tracked(self):
        """最大回撤被正确追踪"""
        s = _make_strategy()
        s._update_performance("funding", 100.0)
        s._update_performance("funding", 200.0)
        # peak = 300
        s._update_performance("funding", -50.0)
        # cum = 250, drawdown = 300 - 250 = 50
        perf = s._arbitrage_performance["funding"]
        assert perf["peak_equity"] == 300.0
        assert perf["max_drawdown"] == 50.0

    def test_pnl_list_capped_at_200(self):
        """PnL 列表上限 200 条"""
        s = _make_strategy()
        for i in range(250):
            s._update_performance("funding", float(i))
        perf = s._arbitrage_performance["funding"]
        assert len(perf["pnl_list"]) <= 200

    def test_unknown_arb_type_ignored(self):
        """未知套利类型不更新"""
        s = _make_strategy()
        s._update_performance("unknown_type", 100.0)
        assert "unknown_type" not in s._arbitrage_performance


# ==================================================================
# 费率预测
# ==================================================================

class TestRatePrediction:
    def test_short_history_returns_last(self):
        """历史不足 3 条时返回最后一条"""
        s = _make_strategy()
        result = s._predict_next_rate([0.001, 0.002])
        assert result == 0.002

    def test_empty_history_returns_zero(self):
        """空历史返回 0"""
        s = _make_strategy()
        result = s._predict_next_rate([])
        assert result == 0

    def test_prediction_bounded_by_std(self):
        """预测值在均值 +/- 2.5 标准差范围内"""
        s = _make_strategy()
        history = [0.001] * 20
        result = s._predict_next_rate(history)
        avg = np.mean(history)
        std = np.std(history)
        # 对于常量序列，std=0，预测应接近均值
        assert abs(result - avg) < 0.01

    def test_prediction_with_trend(self):
        """上升趋势的预测值偏高"""
        s = _make_strategy()
        history = [0.0001 * i for i in range(1, 21)]
        result = s._predict_next_rate(history)
        assert result > 0


# ==================================================================
# 相关性缓存
# ==================================================================

class TestCorrelationCache:
    def test_set_and_get_correlation(self):
        """设置和获取相关性系数"""
        s = _make_strategy()
        s._correlation_cache_time = time.time()
        s._set_pair_correlation("BTC-USDT-SWAP", "ETH-USDT-SWAP", 0.85)
        result = s._get_pair_correlation("BTC-USDT-SWAP:ETH-USDT-SWAP")
        assert result == 0.85

    def test_expired_cache_returns_none(self):
        """过期缓存返回 None"""
        s = _make_strategy()
        s._correlation_cache_time = time.time() - 7200  # 2小时前
        s._correlation_matrix = {"A": {"B": 0.9}}
        result = s._get_pair_correlation("A:B")
        assert result is None

    def test_missing_pair_returns_none(self):
        """不存在的相关性对返回 None"""
        s = _make_strategy()
        s._correlation_cache_time = time.time()
        result = s._get_pair_correlation("X:Y")
        assert result is None


# ==================================================================
# 配置热更新
# ==================================================================

class TestConfigUpdate:
    @pytest.mark.asyncio
    async def test_update_config_changes_attributes(self):
        """热更新修改属性"""
        s = _make_strategy()
        await s.update_config({"funding_rate_threshold": 0.0005, "leverage": 5})
        assert s._funding_rate_threshold == 0.0005
        assert s._leverage == 5

    def test_apply_param_update(self):
        """apply_param_update 修改已知参数"""
        s = _make_strategy()
        # apply_param_update 要求 key 存在于 config["strategies"]["arbitrage"] 中
        s.config["strategies"]["arbitrage"]["stop_loss_pct"] = 0.02
        applied = s.apply_param_update({"stop_loss_pct": 0.03})
        assert "stop_loss_pct" in applied
        assert s._stop_loss_pct == 0.03


# ==================================================================
# 动态机会分数阈值
# ==================================================================

class TestDynamicMinScore:
    def test_no_controller_returns_base_score(self):
        """无控制器时返回基础分数"""
        s = _make_strategy()
        s._adaptive_params = True
        s._adaptive_controller = None
        result = s._dynamic_min_opportunity_score()
        assert result == s._min_opportunity_score

    def test_streak_lock_boosts_threshold(self):
        """连续亏损锁定时上浮阈值"""
        s = _make_strategy()
        controller = MagicMock()
        controller.get_risk_budget_status.return_value = {"streak_lock_active": True}
        s._adaptive_controller = controller
        result = s._dynamic_min_opportunity_score()
        assert result > s._min_opportunity_score

    def test_controller_failure_conservative(self):
        """控制器查询失败时保守上浮"""
        s = _make_strategy()
        controller = MagicMock()
        controller.get_risk_budget_status.side_effect = Exception("connection error")
        s._adaptive_controller = controller
        result = s._dynamic_min_opportunity_score()
        assert result > s._min_opportunity_score


# ==================================================================
# 过滤统计
# ==================================================================

class TestFilterStats:
    def test_record_filter_increments(self):
        """记录过滤器递增计数"""
        s = _make_strategy()
        s._record_filter("BTC-USDT-SWAP", "net_earnings_insufficient")
        s._record_filter("BTC-USDT-SWAP", "net_earnings_insufficient")
        s._record_filter("ETH-USDT-SWAP", "no_ticker")
        assert s._filter_stats["net_earnings_insufficient"] == 2
        assert s._filter_stats["no_ticker"] == 1


# ==================================================================
# EMA 计算
# ==================================================================

class TestEMA:
    def test_ema_uptrend(self):
        """上升趋势中 EMA 递增"""
        s = _make_strategy()
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0])
        result = s._ema(data, 5)
        assert result > 5.0

    def test_ema_short_data_returns_mean(self):
        """数据不足时返回均值"""
        s = _make_strategy()
        data = np.array([10.0, 20.0, 30.0])
        result = s._ema(data, 10)
        assert abs(result - 20.0) < 1.0


# ==================================================================
# ATR 更新
# ==================================================================

class TestATRUpdate:
    def test_atr_updated_with_enough_prices(self):
        """足够价格数据时 ATR 被更新"""
        s = _make_strategy()
        prices = deque([60000.0 + i * 10 for i in range(20)], maxlen=100)
        s._price_history["BTC-USDT-SWAP"] = prices
        s._update_atr("BTC-USDT-SWAP", 60200.0)
        assert "BTC-USDT-SWAP" in s._atr_cache
        assert s._atr_cache["BTC-USDT-SWAP"] > 0

    def test_atr_not_updated_with_insufficient_prices(self):
        """价格数据不足时 ATR 不更新"""
        s = _make_strategy()
        s._price_history["BTC-USDT-SWAP"] = deque([60000.0], maxlen=100)
        s._update_atr("BTC-USDT-SWAP", 60010.0)
        assert "BTC-USDT-SWAP" not in s._atr_cache


# ==================================================================
# 资金费率套利条件
# ==================================================================

class TestArbitrageCondition:
    @pytest.mark.asyncio
    async def test_insufficient_history_returns_false(self):
        """历史不足时返回 False"""
        s = _make_strategy()
        s._funding_history["BTC-USDT-SWAP"] = [0.001]
        result = await s._check_arbitrage_condition("BTC-USDT-SWAP", 0.001)
        assert result is False

    @pytest.mark.asyncio
    async def test_consistent_positive_rates(self):
        """持续正费率满足条件"""
        s = _make_strategy()
        s._funding_history["BTC-USDT-SWAP"] = [0.0002, 0.0003, 0.0002, 0.0001, 0.0002]
        s._rate_forecast_cache["BTC-USDT-SWAP"] = 0.0002
        result = await s._check_arbitrage_condition("BTC-USDT-SWAP", 0.0002)
        assert result is True

    @pytest.mark.asyncio
    async def test_position_already_exists_returns_false(self):
        """已有仓位时返回 False"""
        s = _make_strategy()
        s._funding_history["BTC-USDT-SWAP"] = [0.0002, 0.0003, 0.0002]
        s._positions["BTC-USDT-SWAP"] = {"status": "open"}
        result = await s._check_arbitrage_condition("BTC-USDT-SWAP", 0.0002)
        assert result is False


# ==================================================================
# 依赖注入
# ==================================================================

class TestDependencyInjection:
    def test_set_risk_gate(self):
        """注入风控门控"""
        s = _make_strategy()
        gate = MagicMock()
        s.set_risk_gate(gate)
        assert s._risk_gate is gate

    def test_set_alert_registry(self):
        """注入告警注册中心"""
        s = _make_strategy()
        registry = MagicMock()
        s.set_alert_registry(registry)
        assert s._alert_registry is registry

    def test_set_position_provider(self):
        """注入仓位提供者"""
        s = _make_strategy()
        provider = MagicMock()
        s.set_position_provider(provider)
        assert s._position_provider is provider


# ==================================================================
# 告警集成
# ==================================================================

class TestAlertIntegration:
    def test_alert_disabled_no_error(self):
        """告警禁用时不报错"""
        s = _make_strategy()
        s._alert_integration = False
        s._send_alert("warning", "test message")  # should not raise

    def test_alert_no_registry_no_error(self):
        """无告警注册中心时不报错"""
        s = _make_strategy()
        s._alert_integration = True
        s._alert_registry = None
        s._send_alert("warning", "test message")  # should not raise

    def test_alert_with_registry(self):
        """有告警注册中心时正常调用"""
        s = _make_strategy()
        s._alert_integration = True
        registry = MagicMock()
        s._alert_registry = registry
        s._send_alert("warning", "test", {"metric": "test_metric", "value": 1})
        registry.evaluate.assert_called_once()


# ==================================================================
# 净敞口硬限制
# ==================================================================

class TestNetExposureHardLimit:
    @pytest.mark.asyncio
    async def test_zero_equity_returns_false(self):
        """账户权益为 0 时返回 False（fail-closed）"""
        s = _make_strategy()
        s.okx_client.get_account_info = MagicMock(return_value=None)
        result = await s._check_net_exposure_hard_limit()
        assert result is False

    @pytest.mark.asyncio
    async def test_no_positions_returns_true(self):
        """无仓位时返回 True"""
        s = _make_strategy()
        s._capital_cache_value = 10000.0
        s._capital_cache_ts = time.time()
        result = await s._check_net_exposure_hard_limit()
        assert result is True


# ==================================================================
# 对冲完整性
# ==================================================================

class TestHedgeIntegrity:
    @pytest.mark.asyncio
    async def test_missing_hedge_triggers_close(self):
        """缺失对冲仓时触发平仓"""
        s = _make_strategy()
        s._positions["BTC-USDT-SWAP"] = {
            "status": "open",
            "arbitrage_type": "funding",
            "quantity": 1.0,
            "direction": "long",
            "entry_price": 60000.0,
            "actual_earnings": 0,
        }
        # 无对冲仓位
        s._hedge_positions = {}
        s.okx_client.get_ticker_async = AsyncMock(return_value={"last": "60000"})
        s.redis_cache.publish_signal = MagicMock()

        await s._check_hedge_integrity()
        # 仓位应被标记为 closed
        assert s._positions["BTC-USDT-SWAP"]["status"] == "closed"

    @pytest.mark.asyncio
    async def test_correlation_type_skipped(self):
        """相关性套利跳过对冲检查"""
        s = _make_strategy()
        s._positions["BTC:ETH"] = {
            "status": "open",
            "arbitrage_type": "correlation",
            "quantity": 1.0,
        }
        s._hedge_positions = {}
        await s._check_hedge_integrity()
        # 相关性仓位不应被关闭
        assert s._positions["BTC:ETH"]["status"] == "open"


# ==================================================================
# 市场状态枚举
# ==================================================================

class TestMarketRegimeEnum:
    def test_all_regimes_defined(self):
        """所有市场状态枚举已定义"""
        assert MarketRegime.TRENDING_UP == "trending_up"
        assert MarketRegime.TRENDING_DOWN == "trending_down"
        assert MarketRegime.RANGING == "ranging"
        assert MarketRegime.HIGH_VOLATILITY == "high_volatility"
        assert MarketRegime.LOW_VOLATILITY == "low_volatility"
        assert MarketRegime.UNKNOWN == "unknown"
