"""Grid strategy package — main module.

Decomposed from the original monolithic strategies/grid_strategy.py.
"""
import asyncio
import math
import time
import numpy as np
from datetime import datetime
from typing import Dict, Any, Optional, List
from loguru import logger

from core.models import TickData
from core._r291_signal_gates import quality_gate_passes
from configs.settings import get_symbol_config
from strategies.state_persistence import PersistentStrategy
from risk.dynamic_allocator import AdaptiveKelly

from ._config_init import ConfigInitMixin
from ._grid_lifecycle import GridLifecycleMixin
from ._grid_order import GridOrderMixin
from ._trend_mode import TrendModeMixin
from ._stop_loss import StopLossMixin
from ._indicators import IndicatorsMixin
from ._performance import PerformanceMixin
from ._coin_health import CoinHealthMixin
from ._rebalance import RebalanceMixin
from ._decision_core_adapter import DecisionCoreAdapterMixin

def compute_grid_trend_direction(closes: List[float], atr: float = 0.0) -> tuple:
    """P32 网格趋势判定（纯计算，回测/实盘同构）。

    生产 GridStrategy._detect_grid_trend 与回测 BacktestEngine.run_grid_with_candles
    必须共用同一口径，杜绝"回测一套趋势过滤、实盘另一套"导致的参数验证失效
    （2026-10 回测 +153U vs 实盘 -14U 背离的根因之一）。

    输入：
        closes: 最近至少 20 根 1H K线收盘价（函数取末 25 根）
        atr:    ATR 绝对值（0 表示无 ATR 数据，退化为斜率百分比判定）
    返回：
        (direction, strength)：direction ∈ {"up","down","sideways"}，strength ∈ [0,1]
    规则（与生产历史实现逐行对齐）：
        - EMA20 最近 5 根斜率
        - 有 ATR：strength = |slope| / (atr/price * 5)，无 ATR：|slope| * 100
        - strength < 0.15 → sideways 且 strength 归零
    """
    try:
        if not closes:
            return "sideways", 0.0
        prices = [float(c) for c in closes[-25:] if math.isfinite(float(c))]
        if len(prices) < 20:
            return "sideways", 0.0

        ema_period = 20
        multiplier = 2 / (ema_period + 1)
        ema = prices[0]
        ema_values = [ema]
        for price in prices[1:]:
            ema = (price - ema) * multiplier + ema
            ema_values.append(ema)

        if len(ema_values) >= 5:
            slope = (ema_values[-1] - ema_values[-5]) / ema_values[-5] if ema_values[-5] else 0.0
        else:
            slope = 0.0
        if not math.isfinite(slope):
            return "sideways", 0.0

        atr_val = float(atr) if math.isfinite(float(atr)) else 0.0
        current_price = prices[-1]
        if atr_val > 0 and current_price > 0:
            atr_pct = atr_val / current_price
            normalized_strength = min(1.0, abs(slope) / (atr_pct * 5)) if atr_pct > 0 else 0.0
        else:
            normalized_strength = min(1.0, abs(slope) * 100)

        if normalized_strength < 0.15:
            return "sideways", 0.0
        return ("up" if slope > 0 else "down"), normalized_strength
    except Exception:
        return "sideways", 0.0


class GridStrategy(
    PersistentStrategy,
    ConfigInitMixin,
    GridLifecycleMixin,
    GridOrderMixin,
    TrendModeMixin,
    StopLossMixin,
    IndicatorsMixin,
    PerformanceMixin,
    CoinHealthMixin,
    RebalanceMixin,
    DecisionCoreAdapterMixin,
):

    def __init__(self, config: Dict[str, Any], okx_client, redis_cache):
        # P0-4: 初始化 PersistentStrategy 基类（设置 _state_persistence 等属性）
        super().__init__()
        self.config = config
        self.okx_client = okx_client
        self.redis_cache = redis_cache

        # 安全获取策略配置
        grid_cfg = config.get("strategies", {}).get("grid", {})

        self._enabled = grid_cfg.get("enabled", False)
        self._grid_count_min = grid_cfg.get("grid_count_min", 10)
        self._grid_count_max = grid_cfg.get("grid_count_max", 30)
        self._martingale_layers = grid_cfg.get("martingale_layers", 4)
        self._martingale_coefficient = grid_cfg.get("martingale_coefficient", 1.5)
        self._dynamic_adjust_interval = grid_cfg.get("dynamic_adjust_interval", 60)
        self._volatility_threshold = grid_cfg.get("volatility_threshold", 0.04)  # R61: 0.02→0.04 山寨币日常波动>2%
        self._vol_adjust_cooldown = grid_cfg.get("vol_adjust_cooldown", 120)  # R77: 300→120s
        self._last_vol_adjust_ts: Dict[str, float] = {}  # P23: 每个币种上次波动调整时间戳
        self._atr_period = grid_cfg.get("atr_period", 14)
        self._atr_multiplier = grid_cfg.get("atr_multiplier", 0.5)
        self._volume_profile_period = grid_cfg.get("volume_profile_period", 60)

        self._grids: Dict[str, List[Dict[str, float]]] = {}
        self._martingale_state: Dict[str, int] = {}
        self._last_adjust_time: Dict[str, datetime] = {}
        self._last_tick_price: Dict[str, float] = {}
        self._trade_history: Dict[str, List[Dict[str, Any]]] = {}
        self._position_side: Dict[str, Optional[str]] = {}
        self._trend_mode: Dict[str, bool] = {}
        self._trend_mode_last_switch: Dict[str, float] = {}
        self._trend_mode_cooldown = grid_cfg.get("trend_mode_cooldown", 120.0)  # R6: 300s→120s，减少趋势模式切换冷却期的资金闲置
        self._atr_cache: Dict[str, float] = {}
        self._atr_cache_ts: Dict[str, float] = {}  # 卫生层-3: ATR 写入时间戳
        self._volume_profile_cache: Dict[str, Dict[str, float]] = {}
        self._trend_bias_cache: Dict[str, Dict[str, Any]] = {}
        self._trend_bias_cache_ts: Dict[str, float] = {}  # 卫生层-3: trend_bias 写入时间戳
        # 卫生层-3: 缓存 TTL（秒）—— 超过此年龄的 ATR/trend_bias 视为过期
        self._atr_cache_ttl = float(grid_cfg.get("atr_cache_ttl_sec", 600))
        self._trend_bias_cache_ttl = float(grid_cfg.get("trend_bias_cache_ttl_sec", 300))
        # P0-1: 市场数据新鲜度 {symbol: {"latest_bar_ts": ms, "bar_seconds": int, "updated": float}}
        # 网络长时间降级时 K线客户端会返回陈旧缓存，EMA/ATR 冻结导致逆势开单（2026-10-11 ARB 双止损根因）
        self._market_data_freshness: Dict[str, Dict[str, float]] = {}
        self._stale_data_warned_at: Dict[str, float] = {}
        self._dx_history: Dict[str, List[float]] = {}
        # P33: 退出后冷却追踪 {symbol: exit_timestamp}
        self._last_exit_time: Dict[str, float] = {}
        self._post_exit_cooldown = grid_cfg.get("post_exit_cooldown", 30)  # R36: 120s→30s，grid高频策略快速再入场
        # 参数层：post_exit_cooldown 运行时校验
        try:
            self._post_exit_cooldown = float(self._post_exit_cooldown)
        except (TypeError, ValueError):
            self._post_exit_cooldown = 30.0
        if not math.isfinite(self._post_exit_cooldown) or self._post_exit_cooldown < 0:
            self._post_exit_cooldown = 30.0

        # StoplossGuard（对标 Freqtrade）：时间窗口内同 symbol 连续止损达 N 次 → 锁定更久。
        # post_exit_cooldown 只有"时间"维度（单次 30s），缺"次数"维度 —— 2026-10-11 ARB
        # 1 小时内连续 2 笔止损（-1.15U），第二次止损后仍按固定 30s 冷却快速重开。
        self._stoploss_streak: Dict[str, List[float]] = {}   # {symbol: [窗口内亏损退出时间戳]}
        self._stoploss_guard_until: Dict[str, float] = {}    # {symbol: 锁定截止时间戳}
        _slg_window = grid_cfg.get("stoploss_guard_window", 3600)
        _slg_max_stops = grid_cfg.get("stoploss_guard_max_stops", 2)
        _slg_lock_sec = grid_cfg.get("stoploss_guard_lock_sec", 1800)
        try:
            self._stoploss_guard_window = max(float(_slg_window), 60.0)
        except (TypeError, ValueError):
            self._stoploss_guard_window = 3600.0
        try:
            self._stoploss_guard_max_stops = max(int(_slg_max_stops), 1)
        except (TypeError, ValueError):
            self._stoploss_guard_max_stops = 2
        try:
            self._stoploss_guard_lock_sec = max(float(_slg_lock_sec), 60.0)
        except (TypeError, ValueError):
            self._stoploss_guard_lock_sec = 1800.0

        # LowProfitPairs（对标 Freqtrade）：逐币滚动期望值熔断。
        # 实测 grid 全量 1155 笔均值 -0.0124 USDT/笔、胜率 35%、盈亏比 0.95，属结构性
        # 负期望；单个 symbol 在窗口内样本足够且平均每笔失血超过阈值 → 暂停该币种开新仓，
        # 锁定期满后用最新窗口重评（转正自动解锁），避免把"参数失效的币"无限交易下去。
        self._symbol_exit_pnl: Dict[str, List[tuple]] = {}  # {symbol: [(exit_ts, pnl_usdt), ...]}
        self._low_profit_locked_until: Dict[str, float] = {}
        self._low_profit_history_loaded = False
        _lp_cfg = grid_cfg
        self._low_profit_enabled = bool(_lp_cfg.get("low_profit_enabled", True))
        try:
            self._low_profit_min_trades = max(int(_lp_cfg.get("low_profit_min_trades", 20)), 5)
        except (TypeError, ValueError):
            self._low_profit_min_trades = 20
        try:
            self._low_profit_window_hours = max(float(_lp_cfg.get("low_profit_window_hours", 168)), 1.0)
        except (TypeError, ValueError):
            self._low_profit_window_hours = 168.0
        # 平均每笔期望（USDT）低于该值才锁定；-0.003 给噪声留容差，结构性失血(实测-0.0124)必触发
        try:
            self._low_profit_exp_threshold = float(_lp_cfg.get("low_profit_exp_threshold", -0.003))
        except (TypeError, ValueError):
            self._low_profit_exp_threshold = -0.003
        try:
            self._low_profit_relock_sec = max(float(_lp_cfg.get("low_profit_relock_sec", 3600)), 60.0)
        except (TypeError, ValueError):
            self._low_profit_relock_sec = 3600.0

        self._grid_pending_at: Dict[str, Dict[int, float]] = {}  # {symbol: {grid_index: pending_timestamp}}

        # ghost_close 专项 Phase 4: 成交回执驱动仓位写入开关（false=回退到旧的乐观 pending 标记）
        self._long_only = grid_cfg.get("long_only", False)
        self._use_fill_driven_position = grid_cfg.get("use_fill_driven_position", False)
        # ghost_close 专项 Phase 4: 观测指标
        self._fill_callback_hits = 0
        self._pending_timeout_cleaned = 0
        self._ghost_close_count = 0

        # P0: 网格回滚追踪 - 防止同一层反复触发
        self._grid_retry_count: Dict[str, Dict[int, int]] = {}  # {symbol: {grid_index: retry_count}}
        self._grid_retry_first_ts: Dict[str, Dict[int, float]] = {}  # R15: {symbol: {grid_index: first_retry_timestamp}}
        self._grid_rollback_cooldown: Dict[str, Dict[int, float]] = {}  # {symbol: {grid_index: cooldown_until_timestamp}}
        self._grid_stale_count: Dict[str, int] = {}  # P10: {symbol: 连续"too far"拒绝次数}

        # R1: 跨策略持仓冲突检查（GridStrategy 不继承 TrendStrategyBase，需自行支持注入）
        self._position_manager = None

        # REST API降级缓存：避免频繁调用REST接口
        self._tick_rest_cache: Dict[str, tuple] = {}  # {symbol: (timestamp, TickData)}
        self._tick_rest_interval = 1.0  # REST tick缓存1秒

        self._pending_orders: Dict[str, List[Dict[str, Any]]] = {}
        self._stop_loss_orders: Dict[str, Dict[str, Any]] = {}
        self._conditional_order_manager = None  # P0-fix: 由 strategy_manager 注入，用于重建前撤销交易所 SL/TP
        self._order_check_interval = 15  # R76: 60→15s

        # P34: 单方向连续止损熔断 — 同 symbol+side 在观察窗口内连续止损达阈值后，冷却该方向开仓
        # 目标：阻断「同方向分层加仓→趋势反向→多层同时止损」的密集爆损（如 XRP 三连止损 -6.2）
        self._stop_loss_history: Dict[str, List[float]] = {}  # {symbol:buy|sell: [止损unix时间戳]}
        self._sl_circuit_breaker_enabled = grid_cfg.get("sl_circuit_breaker_enabled", True)
        self._sl_circuit_breaker_window = grid_cfg.get("sl_circuit_breaker_window", 7200)      # 观察窗口2h
        self._sl_circuit_breaker_threshold = grid_cfg.get("sl_circuit_breaker_threshold", 3)   # R44: 2→3次
        self._sl_circuit_breaker_cooldown = grid_cfg.get("sl_circuit_breaker_cooldown", 1200)  # R44: 3600→1200s（60min→20min）

        # 信号去重和节流机制
        self._last_signal_time: Dict[str, float] = {}  # {symbol: last_signal_timestamp}
        self._signal_fingerprints: Dict[str, float] = {}  # {fingerprint: timestamp}

        # grid skip 日志防抖: 同一 symbol+side 30 秒内不重复打印
        self._last_grid_skip_log: Dict[str, float] = {}  # {symbol_side: timestamp}
        # R37: 移除滑动窗口频率限制（与min_signal_interval重叠，3s间隔已足够限频）
        # 保留 fingerprint 去重（同层同方向精确去重）和 min_signal_interval（跨层全局间隔）
        self._min_signal_interval = config["strategies"]["grid"].get("min_signal_interval", 3.0)  # R37: 15s→3s
        self._signal_cooldown = config["strategies"]["grid"].get("signal_cooldown", 2.0)  # R37: 5s→2s
        # P0-4: 信号质量阈值接入config（buy方向）；sell方向保持 +0.25 风险溢价
        self._min_signal_quality = config["strategies"]["grid"].get("min_signal_quality", 0.35)  # R83: 0.50→0.35
        # P2: sell 门槛上限，防止高风时段 + 做空溢价叠加形成过高的绝对门槛
        self._sell_signal_quality_cap = config["strategies"]["grid"].get("sell_signal_quality_cap", 0.85)  # R85: 0.75→0.85
        # O5: 方向偏置（对称化既有 bias 机制，原仅 bias=-1 方向生效）+ 买侧质量门自适应
        self._directional_bias_enabled = config["strategies"]["grid"].get("directional_bias_enabled", True)
        self._directional_bias_strength = config["strategies"]["grid"].get("directional_bias_strength", 0.015)  # 与既有 0.015 对齐
        self._directional_bias_penalty = config["strategies"]["grid"].get("directional_bias_penalty", 0.10)  # 强上涨时做空溢价上调
        self._directional_bias_relief = config["strategies"]["grid"].get("directional_bias_relief", 0.03)  # 强上涨时买侧放宽
        self._buy_threshold_floor = config["strategies"]["grid"].get("buy_threshold_floor", 0.30)  # 买侧放宽下限保护
        # P33: 趋势确认门禁模式 — strict（ADX<20 拒绝，旧行为）/ regime_aware（震荡市 ADX<20 放行）
        self._trend_confirmation_mode = config["strategies"]["grid"].get("trend_confirmation_mode", "regime_aware")

        # P2-1 / M3: 决策核开关（默认 False = 原路径；True = 构造 ctx → 调核 → 执行意图）
        self._init_grid_wiring(grid_cfg)

        # P0-3: 极端波动暂停截止时间 {symbol: unix_timestamp}，到期前禁止开新网格
        self._extreme_vol_until: Dict[str, float] = {}

        # P32: 时段风险控制标志
        self._high_risk_quality_margin = 0.0  # 高风险时段：提高信号质量门槛（优质信号仍可开仓）
        self._medium_risk_reduce = False      # 中风险时段：仓位减半
        self._last_risk_hour_log: Dict[str, float] = {}  # 防抖日志

        self._adaptive_controller = None  # 动态分配控制器（由scheduler注入）
        self._stop_loss_manager = None    # 统一止损管理器（由scheduler注入）
        self._regime_engine = None        # MarketRegimeEngine（由StrategyFactory注入，供统一 ADX/DI 趋势明细复用）

        # 企业级：Grid 自适应利用率引擎
        self._grid_adaptive_engine = None
        try:
            from core.grid_adaptive_utilization import get_grid_adaptive_engine
            self._grid_adaptive_engine = get_grid_adaptive_engine(config)
        except Exception as e:
            logger.debug(f"GridAdaptiveUtilizationEngine init skipped: {e}")

        self._dynamic_grid_count = config["strategies"]["grid"].get("dynamic_grid_count", True)
        self._volatility_adaptive_spacing = config["strategies"]["grid"].get("volatility_adaptive_spacing", True)
        self._multi_symbol_scheduling = config["strategies"]["grid"].get("multi_symbol_scheduling", True)
        self._min_grid_spacing = config["strategies"]["grid"].get("min_grid_spacing", 0.002)
        self._max_grid_spacing = config["strategies"]["grid"].get("max_grid_spacing", 0.08)  # R87: 0.05→0.08

        # ── 参数层：min/max grid_spacing 运行时类型/范围/合法性校验 ──
        # Pydantic 已做 min <= max 校验，此处兜底 dict.get 返回的 None/非数字/NaN/Inf
        _default = (0.002, 0.08)  # R87: 0.05→0.08
        try:
            self._min_grid_spacing = float(self._min_grid_spacing)
            self._max_grid_spacing = float(self._max_grid_spacing)
        except (TypeError, ValueError):
            self._min_grid_spacing, self._max_grid_spacing = _default
        if not (math.isfinite(self._min_grid_spacing) and math.isfinite(self._max_grid_spacing)):
            self._min_grid_spacing, self._max_grid_spacing = _default
        if self._min_grid_spacing <= 0:
            self._min_grid_spacing = _default[0]
        if self._max_grid_spacing <= 0:
            self._max_grid_spacing = _default[1]
        if self._min_grid_spacing > self._max_grid_spacing:
            self._min_grid_spacing, self._max_grid_spacing = _default
        # 每symbol实际网格间距（ATR动态计算），用于手续费检查和利润保障
        self._actual_grid_spacing: Dict[str, float] = {}
        # 硬性最大止损：无论波动多大，止损不超过此比例（避免ATR自适应时止损过远）
        self._max_stop_loss_pct = config["strategies"]["grid"].get("max_stop_loss_pct", 0.04)

        # 移动止损追踪 {symbol: {"highest_price": float, "lowest_price": float, "entry_price": float}}
        self._trailing_state: Dict[str, Dict[str, float]] = {}
        self._trailing_stop_enabled = config["strategies"]["grid"].get("trailing_stop_enabled", True)
        self._trailing_stop_pct = config["strategies"]["grid"].get("trailing_stop_pct", 0.018)
        self._breakeven_trigger_pct = config["strategies"]["grid"].get("breakeven_trigger_pct", 0.012)
        self._breakeven_stop_pct = config["strategies"]["grid"].get("breakeven_stop_pct", 0.003)
        # r143（B3-P3）：grid 族关闭保本、仅移动（触发线只负责武装 trailing，不抬 SL 到成本）
        self._breakeven_enabled = config["strategies"]["grid"].get("breakeven_enabled", True)

        # 时间止盈 {symbol: entry_timestamp}
        self._position_entry_time: Dict[str, float] = {}
        self._time_exit_enabled = config["strategies"]["grid"].get("time_exit_enabled", True)
        self._max_hold_hours = config["strategies"]["grid"].get("max_hold_hours", 72.0)
        self._time_exit_after_hours = config["strategies"]["grid"].get("time_exit_after_hours", 48.0)
        self._time_exit_partial_pct = config["strategies"]["grid"].get("time_exit_partial_pct", 0.5)
        # AGI-Enh4: 时间衰减退出参数 — 持仓过久且利润微薄时主动平仓（避免 ghost_close 兜底归因为 "unknown"）
        self._urgency_exit_hours = float(config["strategies"]["grid"].get("urgency_exit_hours", 2.0))
        self._urgency_exit_min_pnl_pct = float(config["strategies"]["grid"].get("urgency_exit_min_pnl_pct", 0.0015))

        # 波动率止盈 {symbol: last_volatility_check_timestamp}
        self._volatility_stop_enabled = config["strategies"]["grid"].get("volatility_stop_enabled", True)
        self._vol_spike_threshold = config["strategies"]["grid"].get("vol_spike_threshold", 3.5)  # R62: 2.5→3.5
        self._vol_stop_partial_pct = config["strategies"]["grid"].get("vol_stop_partial_pct", 0.3)
        self._volatility_lockout_minutes = config["strategies"]["grid"].get("volatility_lockout_minutes", 15)  # R62: 30→15

        # P13: 网格重建冷却 {symbol: last_rebuild_timestamp}
        self._grid_rebuild_cooldown: Dict[str, float] = {}
        self._grid_rebuild_cooldown_seconds = config["strategies"]["grid"].get("grid_rebuild_cooldown_seconds", 120)  # R78: 300→120
        # 重建频率限制：{symbol: [timestamps]} — 防止 rebuild→timeout→rollback→rebuild 无限循环
        self._grid_rebuild_history: Dict[str, list] = {}
        self._grid_rebuild_max_per_window = 3
        self._grid_rebuild_window_seconds = 600
        # P13-futility: 连续空网格重建计数器 + 扩展冷却
        # 当连续 3 次重建后网格仍为 0 filled，进入 30 分钟冷却期，打断无效重建循环
        self._futile_rebuild_count: Dict[str, int] = {}
        self._futile_cooldown_until: Dict[str, float] = {}
        self._futile_rebuild_threshold = 3       # 连续空重建次数阈值
        self._futile_cooldown_seconds = 1800     # 触发后冷却 30 分钟
        # P13-hourly: 每小时重建上限（二级安全网）
        self._grid_rebuild_hourly_max = 6
        self._grid_rebuild_hourly_window = 3600

        # 多级止盈配置
        self._tp1_ratio = config["strategies"]["grid"].get("tp1_ratio", 0.4)
        self._tp1_pct = config["strategies"]["grid"].get("tp1_pct", 0.008)
        self._tp2_ratio = config["strategies"]["grid"].get("tp2_ratio", 0.5)
        self._tp2_pct = config["strategies"]["grid"].get("tp2_pct", 0.015)
        self._tp3_ratio = config["strategies"]["grid"].get("tp3_ratio", 0.1)
        self._tp3_trailing_pct = config["strategies"]["grid"].get("tp3_trailing_pct", 0.02)
        self._take_profit_enabled = config["strategies"]["grid"].get("take_profit_enabled", True)

        # P36: 分钟级反转过滤器 — EMA20-EMA50/ADX(15m) 均为滞后指标，捕捉不到分钟级反弹。
        # grid 做空在长期下跌趋势中被短期反弹反复止损（XRP/SOL short 累计约 -3.9）。
        self._minute_rebound_window = config["strategies"]["grid"].get("minute_rebound_window", 15)  # 观察窗口（分钟）
        self._minute_rebound_threshold = config["strategies"]["grid"].get("minute_rebound_threshold", 0.005)  # 反转幅度阈值（默认0.5%）
        self._minute_rebound_cache: Dict[str, Dict[str, Any]] = {}  # {symbol: {ts, rise, drop}}
        self._minute_rebound_cache_ttl = 30.0  # 1m K线结果缓存30秒，避免每tick重复请求

        self._grid_performance: Dict[str, Dict[str, Any]] = {}
        self._adaptive_kelly = AdaptiveKelly(config.get("adaptive_kelly", {}))

        # P1: 日内亏损熔断 —— 当日累计亏损超过阈值则停摆开仓
        self._max_daily_loss_usdt = float(config["strategies"]["grid"].get("max_daily_loss_usdt", 0.0) or 0.0)
        self._daily_pnl = 0.0
        self._daily_pnl_date = None
        self._symbol_activity: Dict[str, Dict[str, Any]] = {}
        self._last_rebalance_time: Optional[datetime] = None
        self._rebalance_interval = 600  # R107: 3600→600 10分钟重新平衡

        # ===================== 生产级各币种网格状态管理 =====================
        # 逐币健康状态: {symbol: {status, last_check, error_count, warnings, grid_integrity_score}}
        self._coin_health: Dict[str, Dict[str, Any]] = {}
        # 逐币生命周期事件日志: {symbol: [{timestamp, event_type, details}]}
        self._coin_lifecycle: Dict[str, List[Dict[str, Any]]] = {}
        # 逐币暂停标记: {symbol: bool} - 暂停后该币种不触发新网格、不调整止损
        self._coin_paused: Dict[str, bool] = {}
        # 逐币上次状态快照: {symbol: snapshot_dict} - 用于diff变更检测
        self._coin_last_state_snapshot: Dict[str, Dict[str, Any]] = {}
        # 健康检查配置
        self._coin_health_check_interval = config["strategies"]["grid"].get("coin_health_check_interval", 120)
        self._coin_max_lifecycle_events = config["strategies"]["grid"].get("coin_max_lifecycle_events", 100)
        self._coin_health_max_errors = config["strategies"]["grid"].get("coin_health_max_errors", 5)
        self._coin_health_degraded_score = config["strategies"]["grid"].get("coin_health_degraded_score", 0.6)
        self._coin_auto_pause_on_error = config["strategies"]["grid"].get("coin_auto_pause_on_error", True)

        self._all_symbols = []
        for tier in ["tier1", "tier2", "tier3"]:
            for base in config["currencies"][f"{tier}_symbols"]:
                # 网格策略使用合约格式
                self._all_symbols.append(f"{base}-USDT-SWAP")

        # P0-4: 启用状态持久化（redis_cache 当前同步接口，StatePersistence 内部会自动降级到 JSON 文件）
        self.init_state_persistence("grid", redis_cache)

        self._capital_cache_value = 0.0
        self._capital_cache_ts = 0.0
        self._capital_cache_ttl = 30.0


    async def start(self):
        if not self._enabled:
            logger.info("Grid strategy is disabled")
            return

        logger.info("Starting Grid Strategy")
        # P0-4: 启动时尝试恢复持久化状态（失败不阻塞启动）
        try:
            await self.load_state_async()
        except Exception as e:
            logger.warning(f"Grid state load failed, starting fresh: {e}")

        await self._initialize_grids()

        asyncio.create_task(self._monitor_ticks())
        asyncio.create_task(self._dynamic_adjust_loop())
        asyncio.create_task(self._trend_monitor_loop())
        asyncio.create_task(self._update_indicators_loop())
        asyncio.create_task(self._order_check_loop())
        asyncio.create_task(self._multi_symbol_rebalance_loop())
        # P0-4: 启动周期性状态保存协程
        asyncio.create_task(self.periodic_save_loop())
        # 生产级：启动逐币健康检查协程
        asyncio.create_task(self._coin_health_check_loop())

    # P0-4: 状态持久化 - 收集/恢复

    @staticmethod
    def _safe_avg_spacing(grids: list, current_price: float, fallback: float = 0.01) -> float:
        """安全计算网格平均间距（%），除零/NaN/Inf 防护，返回非负有限值。

        风险：grid 价格可能含 NaN/Inf、current_price 可能为 0 或非有限、
        len(grids) 可能为 1 导致除零，任一情况都返回 fallback 避免污染下游。
        """
        if current_price <= 0 or not math.isfinite(current_price):
            return fallback
        n = len(grids)
        if n < 2:
            return fallback
        try:
            p0 = float(grids[0].get("price", 0))
            pn = float(grids[-1].get("price", 0))
        except (TypeError, ValueError):
            return fallback
        if not (math.isfinite(p0) and math.isfinite(pn)):
            return fallback
        raw = abs(pn - p0) / current_price / (n - 1)
        if not math.isfinite(raw) or raw < 0:
            return fallback
        return raw


    async def _build_grid(self, symbol: str, current_price: float = None, target_spacing_pct: float = None):
        # P14: 优先使用传入的current_price，避免缓存过期导致重建到错误价格
        if current_price is not None:
            price = current_price
        else:
            ticker = await self.okx_client.get_ticker_async(symbol)
            if not ticker:
                return
            price = float(ticker["last"])
        tier_settings = get_symbol_config(symbol, self.config)

        # 方案B: 若传入target_spacing_pct，直接使用（低波动适配）
        # P0-B：此分支曾漏赋值 `atr`，导致 506/627 行引用抛 UnboundLocalError，
        # 低波动自适应每触发一次就崩一次；现在让 ATR 继续参与 dynamic_grid_count 路径。
        atr = self._get_fresh_atr(symbol, 0)
        if target_spacing_pct is not None and target_spacing_pct > 0:
            base_spacing = target_spacing_pct
            logger.info(
                f"P13-adapt: Grid {symbol} using target_spacing {target_spacing_pct:.2%} "
                f"(low-volatility adaptation)"
            )
        else:
            if atr > 0 and price > 0:
                atr_spacing = atr * self._atr_multiplier / price
                if self._volatility_adaptive_spacing:
                    base_spacing = max(self._min_grid_spacing, min(self._max_grid_spacing, atr_spacing))
                else:
                    base_spacing = max(tier_settings["grid_spacing_min"], min(tier_settings["grid_spacing_max"], atr_spacing))
            else:
                base_spacing = (tier_settings["grid_spacing_min"] + tier_settings["grid_spacing_max"]) // 2

        # ── 共用路径：base_spacing NaN/Inf/负 防护（两条路径都要过，原仅在 else 内） ──
        if not math.isfinite(base_spacing) or base_spacing <= 0:
            base_spacing = max(self._min_grid_spacing, tier_settings.get("grid_spacing_min", 0.005))

        # P32: 强制最小网格间距，防止ATR过小导致间距为0
        # min_profitable_spacing = taker_fee * 2 * 4 = 0.004 (0.4%)
        # 最小间距至少为 min_profitable * 2 = 0.008 (0.8%)，确保每格有充足利润空间
        taker_fee = float(self.config.get("trading", {}).get("taker_fee_rate", 0.0005) or 0.0005)
        min_profitable = taker_fee * 2 * 4
        min_grid_spacing = max(
            tier_settings.get("grid_spacing_min", 0.005),
            min_profitable * 2  # 0.8%
        )
        if base_spacing < min_grid_spacing:
            logger.debug(
                f"P16: Grid {symbol} base_spacing {base_spacing:.4%} below minimum {min_grid_spacing:.4%}, "
                f"enforcing minimum"
            )
            base_spacing = min_grid_spacing

        # 保存实际网格间距，供手续费检查使用
        self._actual_grid_spacing[symbol] = base_spacing

        if self._dynamic_grid_count and atr > 0 and price > 0:
            volatility_ratio = atr / price
            if volatility_ratio > 0.02:
                grid_count = self._grid_count_min
            elif volatility_ratio > 0.01:
                grid_count = (self._grid_count_min + self._grid_count_max) // 2
            else:
                grid_count = self._grid_count_max
        else:
            grid_count = (self._grid_count_min + self._grid_count_max) // 2

        grid_count = max(3, min(grid_count, 50))
        half_grids = grid_count // 2

        # P32: 方向感知网格 - 根据EMA趋势非对称分配buy/sell层
        trend_direction, trend_strength = await self._detect_grid_trend(symbol)
        if trend_direction == "up" and trend_strength >= 0.15:
            # 上升趋势：buy层更多，sell层更少 (60/40)
            # 趋势越强，buy层越多；上限0.6防止极端非对称
            buy_ratio = min(0.6, 0.5 + trend_strength * 0.2)
            split_point = int(grid_count * buy_ratio)
            logger.info(
                f"P32: Grid {symbol} asymmetric UP - buy_ratio={buy_ratio:.0%} "
                f"split={split_point}/{grid_count} strength={trend_strength:.2f}"
            )
        elif trend_direction == "down" and trend_strength >= 0.15:
            # 下降趋势：sell层更多，buy层更少 (40/60)
            # 趋势越强，sell层越多；上限0.6防止极端非对称
            sell_ratio = min(0.6, 0.5 + trend_strength * 0.2)
            split_point = int(grid_count * (1 - sell_ratio))  # buy层更少
            logger.info(
                f"P32: Grid {symbol} asymmetric DOWN - sell_ratio={sell_ratio:.0%} "
                f"split={split_point}/{grid_count} strength={trend_strength:.2f}"
            )
        else:
            # 震荡/弱趋势：保持对称网格
            split_point = half_grids
            logger.debug(f"P32: Grid {symbol} symmetric (trend={trend_direction} strength={trend_strength:.2f})")

        # P0-1: long_only模式 - 所有层均为buy，禁止做空
        if self._long_only:
            split_point = grid_count
            logger.info(f"P0-1: Grid {symbol} long_only mode - all {grid_count} layers set to buy")

        # 边界保护：long_only模式允许split_point=grid_count，否则至少留1层sell
        if self._long_only:
            split_point = max(1, min(split_point, grid_count))
        else:
            split_point = max(1, min(split_point, grid_count - 1))

        vp = self._volume_profile_cache.get(symbol)
        use_vp_bounds = False
        if vp and vp.get("min_price") is not None and vp.get("max_price") is not None:
            vp_min = float(vp["min_price"])
            vp_max = float(vp["max_price"])
            if vp_min > 0 and vp_max > vp_min:
                # P15: 验证VP范围与当前价格是否兼容
                # 如果VP中心偏离当前价格超过20%，VP缓存已过期，忽略VP使用价格边界
                vp_center = (vp_min + vp_max) / 2
                vp_deviation = abs(vp_center - price) / price if price > 0 else 0
                if vp_deviation > 0.20:
                    logger.info(
                        f"P15: VP cache stale for {symbol} "
                        f"(VP center={vp_center:.4f}, current={price:.4f}, deviation={vp_deviation:.1%}), "
                        f"using price-based bounds"
                    )
                    # 清除过期VP缓存
                    del self._volume_profile_cache[symbol]
                else:
                    use_vp_bounds = True
                    upper_bound = vp_max * 1.01
                    lower_bound = vp_min * 0.99

        if not use_vp_bounds:
            upper_bound = price * (1 + base_spacing * half_grids)
            lower_bound = price * (1 - base_spacing * half_grids)

        lower_bound = max(lower_bound, price * 0.5)
        upper_bound = min(upper_bound, price * 1.5)

        if lower_bound >= upper_bound:
            lower_bound = price * (1 - base_spacing * half_grids)
            upper_bound = price * (1 + base_spacing * half_grids)

        prices = np.linspace(lower_bound, upper_bound, grid_count)

        self._grids[symbol] = []
        for i, price in enumerate(prices):
            side = "buy" if i < split_point else "sell"  # P32: 方向感知非对称分配

            density_factor = self._calculate_density_factor(symbol, price, vp)
            adjusted_spacing = base_spacing * density_factor

            self._grids[symbol].append({
                "price": await asyncio.to_thread(self.okx_client.round_price_to_tick, symbol, price),
                "side": side,
                "filled": False,
                "layer": abs(i - split_point),  # P32: 使用split_point而非half_grids
                "quantity": 0,
                "density_factor": density_factor,
                "adjusted_spacing": adjusted_spacing
            })

        self._martingale_state[symbol] = 0
        self._last_adjust_time[symbol] = datetime.now()
        self._trend_mode[symbol] = False

        logger.info(f"Grid built for {symbol}: {grid_count} levels, range [{lower_bound:.4f}, {upper_bound:.4f}], ATR spacing: {base_spacing:.4f}")

        # 根据当前价格与网格中点关系设置初始持仓方向
        mid_price = (lower_bound + upper_bound) / 2
        # P0-1: long_only 模式下初始持仓方向强制为 buy（只做多，禁止做空）
        self._position_side[symbol] = "buy" if (self._long_only or price < mid_price) else "sell"

        # 生产级：记录生命周期事件
        self._log_coin_lifecycle_event(symbol, "grid_built", {
            "grid_count": grid_count,
            "lower_bound": round(lower_bound, 4),
            "upper_bound": round(upper_bound, 4),
            "base_spacing": round(base_spacing, 6),
            "current_price": round(price, 4),
            "atr": round(atr, 6) if atr > 0 else None,
            "position_side": self._position_side[symbol],
        })


    def _check_rebuild_rate_limit(self, symbol: str) -> bool:
        """检查 symbol 是否超过重建频率上限。

        三级限流：
        1. 无效重建冷却：连续 3 次空网格重建后，强制冷却 30 分钟
        2. 短窗口限流：10 分钟内最多 3 次（防 rebuild→timeout→rebuild 循环）
        3. 小时上限：每小时最多 6 次（低波动持续期的二级安全网）
        """
        now = time.time()

        # Level 1: 无效重建扩展冷却
        futile_until = getattr(self, '_futile_cooldown_until', {}).get(symbol, 0)
        if now < futile_until:
            remaining = int(futile_until - now)
            logger.warning(
                f"Grid rebuild suppressed for {symbol}: futile cooldown active "
                f"({remaining}s remaining, {getattr(self, '_futile_rebuild_count', {}).get(symbol, 0)} consecutive empty rebuilds)"
            )
            return False

        history = self._grid_rebuild_history.get(symbol, [])

        # Level 2: 短窗口限流（10 min / 3 次）
        cutoff_short = now - self._grid_rebuild_window_seconds
        recent_short = [t for t in history if t > cutoff_short]
        if len(recent_short) >= self._grid_rebuild_max_per_window:
            logger.warning(
                f"Grid rebuild rate limit hit for {symbol}: "
                f"{len(recent_short)} rebuilds in {self._grid_rebuild_window_seconds}s window, "
                f"suppressing further rebuilds (check grid params or market conditions)"
            )
            self._grid_rebuild_history[symbol] = recent_short
            return False

        # Level 3: 小时上限（3600s / 6 次）— 在短窗口通过后再检查更长周期
        hourly_max = getattr(self, '_grid_rebuild_hourly_max', 6)
        hourly_window = getattr(self, '_grid_rebuild_hourly_window', 3600)
        cutoff_hourly = now - hourly_window
        recent_hourly = [t for t in recent_short if t > cutoff_hourly]  # 从短窗口结果过滤，保留清理效果
        self._grid_rebuild_history[symbol] = recent_hourly
        if len(recent_hourly) >= hourly_max:
            logger.warning(
                f"Grid rebuild hourly cap hit for {symbol}: "
                f"{len(recent_hourly)} rebuilds in {self._grid_rebuild_hourly_window}s, "
                f"suppressing until window clears"
            )
            return False

        return True


    def _record_rebuild(self, symbol: str, futile: bool = False):
        """记录一次重建时间戳。futile=True 表示重建后网格仍为 0 filled。"""
        self._grid_rebuild_history.setdefault(symbol, []).append(time.time())
        if futile:
            if not hasattr(self, '_futile_rebuild_count'):
                return
            count = self._futile_rebuild_count.get(symbol, 0) + 1
            self._futile_rebuild_count[symbol] = count
            threshold = getattr(self, '_futile_rebuild_threshold', 3)
            cooldown_sec = getattr(self, '_futile_cooldown_seconds', 1800)
            if count >= threshold:
                self._futile_cooldown_until[symbol] = time.time() + cooldown_sec
                logger.warning(
                    f"P13-futility: {symbol} hit {count} consecutive empty rebuilds, "
                    f"entering {cooldown_sec}s cooldown"
                )
        else:
            if hasattr(self, '_futile_rebuild_count'):
                self._futile_rebuild_count[symbol] = 0


    async def _confirm_symbol_flat_for_rebuild(self, symbol: str) -> bool:
        """r232: 只有交易所明确返回该 symbol 无仓位才允许破坏性重建。

        旧 `_get_symbol_net_position` 把查询失败/403/401 吞成 None，与真实空仓不可区分。
        这里使用保留“失败=None、真空仓=[]”语义的 get_positions_checked；未知或畸形
        响应一律中止，保护仓位与本地网格状态原样留给下一轮对账。
        """
        try:
            positions = await asyncio.to_thread(self.okx_client.get_positions_checked)
        except Exception as e:
            logger.warning(f"P0-r232: Abort stale-grid rebuild for {symbol}: position truth query failed: {type(e).__name__}: {e}")
            return False
        if positions is None:
            logger.warning(f"P0-r232: Abort stale-grid rebuild for {symbol}: positions_checked=None (unknown != flat)")
            return False
        for pos in positions:
            if pos.get("instId") != symbol:
                continue
            try:
                qty = abs(float(pos.get("pos", 0) or 0))
            except (TypeError, ValueError):
                logger.warning(f"P0-r232: Abort stale-grid rebuild for {symbol}: malformed position row {pos!r}")
                return False
            if qty > 0:
                logger.info(f"P0-r232: Skip stale-grid rebuild for {symbol}: exchange still reports position qty={qty}")
                return False
        return True

    async def _cancel_symbol_protection_for_rebuild(self, symbol: str) -> bool:
        """r232: 重建前仅撤销本 symbol 的 SL/TP；未获交易所确认立即中止。

        仅当 cancel_* 明确返回成功才从管理器缓存摘除并持久化。失败/异常时保留登记、
        _stop_loss_orders、_grids 等全部本地状态，下一轮同步可按交易所真值恢复。
        """
        com = getattr(self, "_conditional_order_manager", None)
        if com is None:
            return True
        orders_to_cancel = [
            (oid, oinfo) for oid, oinfo in com.get_active_orders().items()
            if oinfo.get("symbol") == symbol and oinfo.get("type") in ("stop_loss", "take_profit", "move_stop")
        ]
        if not orders_to_cancel:
            return True
        confirmed = {"stop_loss": 0, "take_profit": 0, "move_stop": 0}
        for oid, oinfo in orders_to_cancel:
            kind = oinfo.get("type")
            try:
                client = com._okx_client
                if oinfo.get("is_algo"):
                    ok = await asyncio.to_thread(client.cancel_algo_order, symbol, oid)
                else:
                    ok = await asyncio.to_thread(client.cancel_order, symbol, oid)
            except Exception as e:
                logger.warning(f"P0-r232: Protection cancel exception for {symbol} {kind} {oid}: {type(e).__name__}: {e}")
                ok = False
            if not ok:
                if any(confirmed.values()):
                    com._save_active_orders(force=True)
                logger.warning(f"P0-r232: Abort stale-grid rebuild for {symbol}: {kind} {oid} cancel unconfirmed; "
                               f"local grid/protection state preserved for next sync")
                return False
            com._active_orders.pop(oid, None)
            if kind in confirmed:
                confirmed[kind] += 1
        com._save_active_orders(force=True)
        logger.info(f"P0-r232: Confirmed cancelled {len(orders_to_cancel)} protection orders for {symbol} "
                    f"before rebuild: {confirmed}")
        return True

    async def _rebuild_stale_grid(self, symbol: str, current_price: float = None):
        """P10: 重建失效网格 - 当网格价格持续偏离当前价格超过阈值时触发
        
        清理旧网格状态并基于当前价格重新构建网格。
        P14: 接受current_price参数，避免使用过期缓存ticker导致重建到错误价格。
        """
        try:
            if await asyncio.to_thread(self._get_symbol_net_position, symbol):  # #415 内含 time.sleep(0.1) 重试，整段曾冻结循环
                return  # 管辖权(复盘): 有持仓不得重建——清态丢弃已成交层与在途单(ETH重建十余次、orphan之源), 仓位交网格自身SL/TP
            # r232: 旧 helper 把 API 失败吞成 None（与真空仓同形）；重建前必须再做严格确认，
            # 否则 401/50110 期间会误判无仓，撤保护单并清掉本地网格状态。
            if not await self._confirm_symbol_flat_for_rebuild(symbol):
                return
            logger.info(f"P10: Rebuilding stale grid for {symbol}")

            # P0-r232: 只有每笔撤单均获交易所确认才允许清态重建；未确认的登记与网格
            # 状态必须留给同步/重试，不能把“撤单失败”当成“已不存在”。
            if not await self._cancel_symbol_protection_for_rebuild(symbol):
                return

            # 同步清理本地 _stop_loss_orders 记录
            if symbol in self._stop_loss_orders:
                del self._stop_loss_orders[symbol]

            # 清理旧网格状态
            if symbol in self._grids:
                del self._grids[symbol]
            if symbol in self._grid_pending_at:
                del self._grid_pending_at[symbol]
            if symbol in self._grid_retry_count:
                del self._grid_retry_count[symbol]
            if symbol in self._grid_retry_first_ts:
                del self._grid_retry_first_ts[symbol]
            if symbol in self._grid_rollback_cooldown:
                del self._grid_rollback_cooldown[symbol]
            if symbol in self._grid_stale_count:
                del self._grid_stale_count[symbol]
            if symbol in self._martingale_state:
                del self._martingale_state[symbol]
            if symbol in self._trend_mode:
                del self._trend_mode[symbol]

            # P15: 清除过期Volume Profile缓存，防止VP缓存覆盖current_price
            # VP缓存可能包含旧价格范围，导致网格重建到错误价格
            if symbol in self._volume_profile_cache:
                old_vp = self._volume_profile_cache[symbol]
                logger.info(
                    f"P15: Clearing stale VP cache for {symbol} "
                    f"(VP range [{old_vp.get('min_price', '?')}, {old_vp.get('max_price', '?')}], "
                    f"current_price={current_price})"
                )
                del self._volume_profile_cache[symbol]

            # 重建网格 - P14: 传入当前价格避免缓存过期
            self._grid_rebuild_cooldown[symbol] = time.time()  # P13: 记录重建时间
            await self._build_grid(symbol, current_price=current_price)
            logger.info(f"P13: Grid rebuilt for {symbol}")
        except Exception as e:
            logger.error(f"P10: Failed to rebuild stale grid for {symbol}: {e}")


    def _calculate_density_factor(self, symbol: str, price: float, vp: Optional[Dict]) -> float:
        if not vp or not vp.get("high_volume_zones"):
            return 1.0

        for zone in vp["high_volume_zones"]:
            if zone["start"] <= price <= zone["end"]:
                return 0.75

        return 1.25


    def _mark_market_data(self, symbol: str, klines: list, bar_seconds: int) -> None:
        """P0-1: 记录最新K线时间戳，供开仓前陈旧数据 fail-closed 门控使用。

        OKX K线元素 [ts_ms(str), o, h, l, c, ...]；取最大 ts（最新一根 bar 的开盘时间）。
        """
        try:
            latest_ts = 0
            for k in klines:
                try:
                    ts = int(k[0])
                except (TypeError, ValueError, IndexError):
                    continue
                if ts > latest_ts:
                    latest_ts = ts
            if latest_ts > 0:
                self._market_data_freshness[symbol] = {
                    "latest_bar_ts": float(latest_ts),
                    "bar_seconds": float(bar_seconds),
                    "updated": time.time(),
                }
        except Exception:
            pass


    def _is_market_data_fresh(self, symbol: str) -> bool:
        """P0-1: 校验该 symbol 的 K线是否新鲜。

        判据：最新一根 bar 的开盘时间距现在不超过 2 个 bar 周期 + 5 分钟缓冲
        （容忍当前未收盘 bar + 一根已收盘 bar 的 API 延迟）。
        无记录时 fail-open（启动宽限，避免初始化阶段永久停摆）。
        """
        info = self._market_data_freshness.get(symbol)
        if not info:
            return True
        latest_bar_ts = info.get("latest_bar_ts", 0.0) / 1000.0
        bar_seconds = info.get("bar_seconds", 3600.0)
        if latest_bar_ts <= 0:
            return True
        max_age = bar_seconds * 2 + 300
        return (time.time() - latest_bar_ts) <= max_age


    async def _detect_grid_trend(self, symbol: str) -> tuple:
        """P32: 检测EMA趋势方向，用于非对称网格分配
        
        基于1H K线的EMA(20)斜率判断短期趋势方向。
        返回 (direction, strength)：
        - direction: "up" / "down" / "sideways"
        - strength: 0.0-1.0 趋势强度
        
        趋势强度 = EMA斜率 / ATR，归一化到0-1
        """
        if not self._validate_symbol(symbol):
            return "sideways", 0.0

        try:
            klines = await self.okx_client.get_kline_async(symbol, "1H", limit=30)
            if not klines or len(klines) < 20:
                return "sideways", 0.0
            # P0-1: 记录K线新鲜度；陈旧数据直接判 sideways 不做趋势倾斜
            self._mark_market_data(symbol, klines, 3600)
            if not self._is_market_data_fresh(symbol):
                _info = self._market_data_freshness.get(symbol, {})
                _age_min = (time.time() - _info.get("latest_bar_ts", 0.0) / 1000.0) / 60.0
                logger.warning( f"P0-1: Grid trend {symbol} 1H K线陈旧（最新 bar {_age_min:.0f} 分钟前），" f"趋势判定降级 sideways，禁止方向倾斜" )
                return "sideways", 0.0

            closes = [float(k[4]) for k in klines[-25:]]  # 最近25根K线收盘价

            # P32: 趋势纯计算已抽为模块级 compute_grid_trend_direction，
            # 回测引擎共用同一口径（回测/实盘同构），此处仅负责取数与新鲜度门控
            atr = self._get_fresh_atr(symbol, 0)
            direction, normalized_strength = compute_grid_trend_direction(closes, atr)

            logger.debug(
                f"P32: Grid trend {symbol}: direction={direction} "
                f"strength={normalized_strength:.2f} atr={atr:.6f}"
            )
            self._record_metric(
                "grid_trend_direction",
                1.0 if direction == "up" else -1.0 if direction == "down" else 0.0,
                {"symbol": symbol},
            )
            self._record_metric("grid_trend_strength", normalized_strength, {"symbol": symbol, "direction": direction})
            return direction, normalized_strength

        except Exception as e:
            self._handle_exception(
                e,
                context={"symbol": symbol},
                module="GridStrategy",
                function="_detect_grid_trend",
                severity="low",
                category="business",
            )
            return "sideways", 0.0


    async def _monitor_ticks(self):
        # 频率控制：WS可用时0.1s，REST降级时1s
        self._last_active_time = time.time()  # 策略活跃时间戳，用于心跳检测
        heartbeat_interval = 30  # 每30秒更新一次活跃信号
        _adaptive_eval_interval = 300  # 每300s评估一次grid自适应利用率（补上evaluate调度）
        _last_adaptive_eval = 0.0

        while True:
            ws_used = False

            async def _tick_one(sym):
                # R6: 趋势模式下不再完全停摆，改为顺势网格（_process_tick 内部做方向过滤）
                return await self._process_tick(sym)

            results = await asyncio.gather(
                *[_tick_one(sym) for sym in self._all_symbols],
                return_exceptions=True,
            )
            ws_used = any(r is True for r in results)

            # 定期更新活跃时间戳，避免心跳超时误报
            now = time.time()
            if now - self._last_active_time >= heartbeat_interval:
                self._last_active_time = now
                # 更新全局心跳：使用特殊key "_heartbeat" 让调度器感知策略存活
                self._last_signal_time["_heartbeat"] = now

            # 周期评估 grid 自适应利用率（修复：此前 evaluate 从未被调用，multiplier 恒为 1.0）
            if self._grid_adaptive_engine and now - _last_adaptive_eval >= _adaptive_eval_interval:
                _last_adaptive_eval = now
                try:
                    self._grid_adaptive_engine.evaluate()
                except Exception as e:
                    logger.debug(f"Grid adaptive evaluate error: {e}")

            # WS数据正常则高频轮询，REST降级则低频
            await asyncio.sleep(0.1 if ws_used else 1.0)


    def _effective_buy_threshold(self, symbol: str) -> float:
        """O5: 买侧质量门槛 = 基础阈值 + 高风险叠加 + 方向偏置 + 资本层放松量。

        方向偏置（EMA20/EMA50 1H，strength 超 directional_bias_strength 生效）：
        强下跌 +0.03 逆势加严（R4 既有）；强上涨 -directional_bias_relief 顺势放宽（O5a）。
        O5b: 放松量对称接入买侧（原仅卖侧）；buy_threshold_floor 下限保护。
        bias 过期/缺失 → 不加减（fail-closed，保持原行为）。
        """
        threshold = self._min_signal_quality + self._high_risk_quality_margin
        bias = self._get_fresh_trend_bias(symbol)
        if bias and bias.get("direction") == -1 and bias.get("strength", 0) > 0.015:
            threshold += 0.03  # R4: 逆势惩罚（既有）
        if (self._directional_bias_enabled and bias
                and bias.get("direction") == 1
                and bias.get("strength", 0) > self._directional_bias_strength):
            threshold -= self._directional_bias_relief
        threshold -= self._get_signal_relaxation()
        return max(self._buy_threshold_floor, threshold)

    def _effective_sell_threshold(self, symbol: str) -> float:
        """O5: 卖侧质量门槛 = 基础阈值 + 做空溢价（方向自适应）+ 高风险叠加 - 放松量。

        做空溢价：默认 0.10；强下跌 0.05（R4 既有）；强上涨 +directional_bias_penalty
        （O5a：抑制上行 drift 中的逆势空单，降低 post_only 被穿越秒撤的概率）。
        放松量接入与 [min_signal_quality, sell_signal_quality_cap] 钳制均为既有行为。
        """
        short_premium = 0.10
        bias = self._get_fresh_trend_bias(symbol)
        if bias and bias.get("direction") == -1 and bias.get("strength", 0) > 0.015:
            short_premium = 0.05
        if (self._directional_bias_enabled and bias
                and bias.get("direction") == 1
                and bias.get("strength", 0) > self._directional_bias_strength):
            short_premium += self._directional_bias_penalty
        threshold = self._min_signal_quality + short_premium + self._high_risk_quality_margin
        threshold -= self._get_signal_relaxation()
        return max(self._min_signal_quality, min(threshold, self._sell_signal_quality_cap))


    async def _process_tick(self, symbol: str) -> bool:
        """处理tick数据，返回True表示使用了WS数据，False表示REST降级。

        P2-1 / M3：开关 `strategies.grid.decision_core_enabled` 决定判定路径。
        - False（默认）：原路径 `_process_tick_legacy`（逐字保留，可一键回滚）；
        - True：`_process_tick_via_decision_core`（构造 ctx → 调函数核 → 执行意图）。
        两条路径共用同一个执行层 `_trigger_grid_order`，差异只在判定代码位置。
        """
        if self._decision_core_enabled:
            return await self._process_tick_via_decision_core(symbol)
        return await self._process_tick_legacy(symbol)


    async def _process_tick_legacy(self, symbol: str) -> bool:
        """原路径（P2-1 之前的生产实现），保持逐字不变以便随时回滚。"""
        # 生产级：逐币暂停检查
        if self._coin_paused.get(symbol, False):
            return False

        # P0-3: 极端波动暂停期检查（到期前禁止触发新网格订单）
        until = self._extreme_vol_until.get(symbol)
        if until:
            if time.time() < until:
                return False
            # 暂停期已过，清理并恢复
            del self._extreme_vol_until[symbol]
            logger.info(f"Extreme volatility pause expired for {symbol}, resuming grid trading")

        self._refresh_risk_hour_flags()

        # P1-26: 网格按价差触发，价格时效必须收紧。get_tick 默认 max_age 120s——
        # 2 分钟前的陈旧价在高波动时会触发错误的网格层（挂错价位）。
        # 网格触发价时效收紧到 15s；无新鲜数据时走 REST 降级。
        tick = self.redis_cache.get_tick(symbol, max_age_seconds=15.0)

        from_ws = True

        # REST API降级：当redis_cache无tick数据时，使用OKX REST API
        if not tick:
            tick = await self._get_tick_rest(symbol)
            from_ws = False
            if not tick:
                return False

        price = tick.price
        last_price = self._last_tick_price.get(symbol, 0)

        if last_price == 0:
            self._last_tick_price[symbol] = price
            return

        grids = self._grids.get(symbol, [])
        if not grids:
            return

        # P1: 日内亏损熔断 —— 当日亏损超过阈值则停摆，不再开新网格
        if not self._check_daily_loss_limit():
            return

        # P0-1: 市场数据陈旧 fail-closed —— K线缓存过期（API 长时间超时/代理断连降级）
        # 时 EMA/ATR 冻结，会在趋势行情中逆势开单（2026-10-11 ARB 用 6 小时前 EMA 连空被拉爆双止损）。
        # 数据恢复新鲜前，该 symbol 只管理存量持仓，不开新网格。告警 5 分钟限频。
        if not self._is_market_data_fresh(symbol):
            self._warn_stale_market_data(symbol)
            return False

        # P0: 最大同时pending层数限制 —— 防止快速行情下多个网格同时触发
        pending_count = len(self._grid_pending_at.get(symbol, {}))
        # R14: 从 //6 放宽到 //3，释放主策略闲置资金（原限制导致 70-85% 网格层闲置）
        max_pending_grids = max(1, len(grids) // 3)
        if pending_count >= max_pending_grids:
            return  # 等待pending确认/回滚后再触发新层

        abs(price - last_price) / last_price if last_price > 0 else 0

        for i, grid in enumerate(grids):
            if grid["filled"]:
                continue

            # P0: 回滚冷却检查 —— 被回滚的网格在冷却期内禁止再次触发
            cooldown_until = self._grid_rollback_cooldown.get(symbol, {}).get(i)
            if cooldown_until and time.time() < cooldown_until:
                continue

            # R15: 最大重试次数 3→6，超过1小时自动重置计数
            retry_count = self._grid_retry_count.get(symbol, {}).get(i, 0)
            first_ts = self._grid_retry_first_ts.get(symbol, {}).get(i, 0)
            if first_ts > 0 and time.time() - first_ts > 3600:
                self._grid_retry_count.get(symbol, {}).pop(i, None)
                self._grid_retry_first_ts.get(symbol, {}).pop(i, None)
                retry_count = 0
            max_retries = 6
            if retry_count >= max_retries:
                continue

            grid_price = grid["price"]
            side = grid["side"]

            # P32: 高风险时段不再完全禁止开仓，而是提高信号质量门槛（下方阈值叠加 margin）
            if side == "buy" and last_price > grid_price >= price:
                _entry_penalty = await self._confirm_grid_entry(symbol, "buy", price, tick)
                if _entry_penalty >= 0:
                    # 信号质量评分检查
                    try:
                        quality = await self._calculate_grid_signal_quality(symbol, "buy", price, grid)
                        # R7: 扣分制 — 入场确认的过滤器惩罚从质量分中扣除
                        effective_quality = quality - _entry_penalty
                        # P0-4/P32/R4/O5: 买侧阈值统一收敛到 _effective_buy_threshold
                        # （基础+高风险叠加+方向偏置对称化+资本层放松量+下限保护）
                        _buy_threshold = self._effective_buy_threshold(symbol)
                        if not quality_gate_passes(effective_quality, _buy_threshold):
                            logger.debug(f"Grid {symbol} buy signal rejected: quality={quality:.2f} penalty={_entry_penalty:.2f} effective={effective_quality:.2f} < {_buy_threshold:.2f}")
                            continue
                        # 信号验证
                        is_valid, reason = self._validate_grid_signal(symbol, "buy", price, grid)
                        if not is_valid:
                            logger.debug(f"Grid {symbol} buy signal invalid: {reason}")
                            continue
                    except Exception as e:
                        logger.debug(f"Grid {symbol} quality/validation check error: {e}, rejecting")
                        continue
                    # AGI-Enh2: 将质量评分传递到下单层，作为信号置信度写入 trades 表
                    self._last_publish_ok[symbol] = False
                    await self._trigger_grid_order(symbol, "buy", grid_price, grid["layer"], grid_index=i, quality_score=quality)
                    self._mark_pending_if_published(symbol, i)
                    break  # P0: 每tick只触发一个网格，避免同时触发多层
            elif (not self._long_only) and side == "sell" and last_price < grid_price <= price:
                # P0-1: long_only 模式下禁止 sell 信号（历史 sell 层也不会触发空单）
                _entry_penalty = await self._confirm_grid_entry(symbol, "sell", price, tick)
                if _entry_penalty >= 0:
                    # 信号质量评分检查
                    try:
                        quality = await self._calculate_grid_signal_quality(symbol, "sell", price, grid)
                        # R7: 扣分制 — 入场确认的过滤器惩罚从质量分中扣除
                        effective_quality = quality - _entry_penalty
                        # R4/P2/P32/O5: 卖侧阈值统一收敛到 _effective_sell_threshold
                        # （做空溢价方向自适应+高风险叠加+资本层放松量+上下限保护）
                        _sell_threshold = self._effective_sell_threshold(symbol)
                        if not quality_gate_passes(effective_quality, _sell_threshold):
                            logger.debug(f"Grid {symbol} sell signal rejected: quality={quality:.2f} penalty={_entry_penalty:.2f} effective={effective_quality:.2f} < {_sell_threshold:.2f}")
                            continue
                        # 信号验证
                        is_valid, reason = self._validate_grid_signal(symbol, "sell", price, grid)
                        if not is_valid:
                            logger.debug(f"Grid {symbol} sell signal invalid: {reason}")
                            continue
                    except Exception as e:
                        logger.debug(f"Grid {symbol} quality/validation check error: {e}, rejecting")
                        continue
                    # AGI-Enh2: 将质量评分传递到下单层，作为信号置信度写入 trades 表
                    self._last_publish_ok[symbol] = False
                    await self._trigger_grid_order(symbol, "sell", grid_price, grid["layer"], grid_index=i, quality_score=quality)
                    self._mark_pending_if_published(symbol, i)
                    break  # P0: 每tick只触发一个网格，避免同时触发多层

        self._last_tick_price[symbol] = price
        return from_ws


    async def _get_tick_rest(self, symbol: str) -> Optional[TickData]:
        """REST API降级：从OKX REST接口获取ticker数据，构造TickData"""
        now = time.time()
        cache_entry = self._tick_rest_cache.get(symbol)
        if cache_entry and (now - cache_entry[0]) < self._tick_rest_interval:
            return cache_entry[1]

        try:
            # P3修复：使用异步版本避免阻塞事件循环
            ticker = await self.okx_client.get_ticker_async(symbol)
            if not ticker:
                return None

            tick = TickData(
                symbol=symbol,
                price=float(ticker.get("last", 0)),
                volume=float(ticker.get("vol24h", 0)),
                bid_price=float(ticker.get("bidPx", 0)),
                bid_volume=float(ticker.get("bidSz", 0)),
                ask_price=float(ticker.get("askPx", 0)),
                ask_volume=float(ticker.get("askSz", 0)),
                timestamp=datetime.now()
            )

            if tick.price <= 0:
                return None

            self._tick_rest_cache[symbol] = (now, tick)
            return tick
        except Exception as e:
            logger.debug(f"REST tick fallback failed for {symbol}: {e}")
            return None


    async def _dynamic_adjust_loop(self):
        while True:
            for symbol in self._all_symbols:
                if self._trend_mode.get(symbol, False):
                    continue
                await self._check_volatility_adjust(symbol)
            await asyncio.sleep(self._dynamic_adjust_interval)


    def _get_effective_martingale_layers(self, symbol: str) -> int:
        """P0-3 修复：高 ATR（单边行情）应减少加仓层数而非增加。

        原逻辑反向：ATR 高 → +2 层，正是马丁格尔在单边行情爆仓的经典路径。
        修正：ATR 高 → 1 层（不加仓）；ATR 中 → 基础层；ATR 低（震荡）→ 允许多层。
        """
        atr = self._get_fresh_atr(symbol, 0)
        if atr <= 0:
            return self._martingale_layers
        last_price = self._last_tick_price.get(symbol, 0)
        if last_price <= 0:
            return self._martingale_layers
        atr_ratio = atr / last_price
        # P0-3 反转：atr_ratio > 0.03 (单边/高波动) → 1 层停加仓
        # atr_ratio > 0.02 (中波动) → 基础层 -1（至少1层）
        # 其他 (低波动/震荡) → 基础层（grid 主场）
        if atr_ratio > 0.03:
            return 1  # 单边行情禁止加仓
        elif atr_ratio > 0.02:
            return max(1, self._martingale_layers - 1)
        return self._martingale_layers

