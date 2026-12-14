"""ScalpingStrategy mixin — 配置加载/依赖注入/热更新/资金分配。

由 strategies/scalping_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import math
import threading
import time
import numpy as np
from collections import deque
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_risk_reward_ratio, calculate_trailing_stop, calculate_scaled_take_profit, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, adjust_signal_thresholds, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from risk.dynamic_allocator import AdaptiveKelly

def _build_scalping_symbols(config: Dict[str, Any]) -> List[str]:
    """构建剥头皮交易池（tier 过滤 + 剔除清单）。

    - 小账户(<2000 USDT)跳过 tier1：BTC/ETH 最小下单保证金约 154 USDT，远超单仓额度，
      剥头皮这类频繁小单策略聚焦 tier2/tier3 低价币（阈值与 signal_processor 一致）；
    - scalping_exclude_symbols：盘口深度贴近阈值的薄币（如 ARB ~164U bid5）会结构性
      触发流动性/强度门槛拦截，从剥头皮池剔除（不影响 grid/trend）。
    """
    total_capital = float(config.get("trading", {}).get("total_capital", 0) or 0)
    btc_min_equity = float(config.get("trading", {}).get("high_value_equity_threshold", 2000.0) or 2000.0)
    skip_high_value = 0 < total_capital < btc_min_equity
    excl = {
        str(s).strip().upper().replace("-USDT-SWAP", "")
        for s in (config.get("currencies", {}).get("scalping_exclude_symbols") or [])
    }
    symbols: List[str] = []
    for tier in ("tier1", "tier2", "tier3"):
        if skip_high_value and tier == "tier1":
            continue
        for base in config["currencies"][f"{tier}_symbols"]:
            if base.upper() in excl:
                continue
            # 剥头皮策略使用合约格式
            symbols.append(f"{base}-USDT-SWAP")
    return symbols


class ScalpingConfigMixin:
    """配置加载/依赖注入/热更新/资金分配。"""

    def __init__(self, config: Dict[str, Any], okx_client, redis_cache):
        super().__init__()
        self.config = config
        self.okx_client = okx_client
        self.redis_cache = redis_cache

        self._enabled = config["strategies"]["scalping"]["enabled"]
        self._run_hours_start = config["strategies"]["scalping"]["run_hours_start"]
        self._run_hours_end = config["strategies"]["scalping"]["run_hours_end"]
        # 非运行时段是否强制全平（默认 False：停止开新仓但保留现有仓位至自然退出）
        self._force_close_outside_hours = config["strategies"]["scalping"].get("force_close_outside_hours", False)
        self._min_drop = config["strategies"]["scalping"]["min_drop"]
        self._min_rise = config["strategies"]["scalping"]["min_rise"]
        self._price_deviation = config["strategies"]["scalping"]["price_deviation"]
        self._max_hold_minutes = config["strategies"]["scalping"]["max_hold_minutes"]
        self._profit_target_min = config["strategies"]["scalping"]["profit_target_min"]
        self._profit_target_max = config["strategies"]["scalping"]["profit_target_max"]
        self._stop_loss = config["strategies"]["scalping"]["stop_loss"]

        self._rsi_period = config["strategies"]["scalping"].get("rsi_period", 14)
        self._rsi_overbought = config["strategies"]["scalping"].get("rsi_overbought", 70)
        self._rsi_oversold = config["strategies"]["scalping"].get("rsi_oversold", 30)
        self._stoch_period = config["strategies"]["scalping"].get("stoch_period", 14)
        self._stoch_smooth = 3
        self._vwap_period = 60
        self._trailing_stop_activation = config["strategies"]["scalping"].get("trailing_stop_activation", 0.5)

        self._macd_fast = config["strategies"]["scalping"].get("macd_fast", 12)
        self._macd_slow = config["strategies"]["scalping"].get("macd_slow", 26)
        self._macd_signal = config["strategies"]["scalping"].get("macd_signal", 9)
        self._bb_period = config["strategies"]["scalping"].get("bb_period", 20)
        self._bb_std = config["strategies"]["scalping"].get("bb_std", 2.0)
        self._atr_period = config["strategies"]["scalping"].get("atr_period", 14)

        self._min_quantity_threshold = 0.0001
        self._volume_spike_factor = 3.0
        self._order_book_depth_check = 5
        self._volume_delta_threshold = config["strategies"]["scalping"].get("volume_delta_threshold", 0.3)

        self._aggressive_mode = config["strategies"]["scalping"].get("aggressive_mode", False)
        self._max_positions = config["strategies"]["scalping"].get("max_positions", 3)
        self._position_sizing_mode = config["strategies"]["scalping"].get("position_sizing_mode", "fixed")

        self._profit_taking_levels = config["strategies"]["scalping"].get("profit_taking_levels", [
            {"threshold": 0.003, "close_ratio": 0.3},
            {"threshold": 0.006, "close_ratio": 0.3},
            {"threshold": 0.01, "close_ratio": 0.4}
        ])
        self._trailing_stop_initial = config["strategies"]["scalping"].get("trailing_stop_initial", 0.015)
        self._trailing_stop_min = config["strategies"]["scalping"].get("trailing_stop_min", 0.003)
        self._volatility_adaptive_sl = config["strategies"]["scalping"].get("volatility_adaptive_sl", True)
        self._profit_protection_max_drawdown = config["strategies"]["scalping"].get("profit_protection_max_drawdown", 0.5)

        # P0: 硬性最大止损比例 - 防止ATR扩大时止损反向变宽导致巨亏（如AVAX单笔-12.7USDT）
        self._max_stop_loss_pct = config["strategies"]["scalping"].get("max_stop_loss_pct", 0.025)
        # P0: 单笔最大亏损USDT硬限制 - 基于总资金动态计算，保护账户安全
        self._max_single_trade_loss_usdt = config["strategies"]["scalping"].get("max_single_trade_loss_usdt", 0)
        # P32: 日内最大交易次数限制，防止过度交易
        self._max_daily_trades = config["strategies"]["scalping"].get("max_daily_trades", 20)
        self._daily_trade_count = 0
        self._daily_trade_reset_date = None
        self._daily_trade_lock = threading.Lock()  # P3: 保护日内交易计数跨回调并发访问

        # === 生产级 v2.0 参数 ===
        # 移动止损
        self._trailing_stop_enabled = config["strategies"]["scalping"].get("trailing_stop_enabled", True)
        self._trailing_stop_pct = config["strategies"]["scalping"].get("trailing_stop_pct", 0.018)
        # 保本止损
        self._breakeven_trigger_pct = config["strategies"]["scalping"].get("breakeven_trigger_pct", 0.012)
        self._breakeven_stop_pct = config["strategies"]["scalping"].get("breakeven_stop_pct", 0.003)
        # 时间止盈
        self._time_exit_enabled = config["strategies"]["scalping"].get("time_exit_enabled", True)
        self._max_hold_hours = config["strategies"]["scalping"].get("max_hold_hours", 72.0)
        self._time_exit_after_hours = config["strategies"]["scalping"].get("time_exit_after_hours", 48.0)
        self._time_exit_partial_pct = config["strategies"]["scalping"].get("time_exit_partial_pct", 0.5)
        # 波动率止盈
        self._volatility_stop_enabled = config["strategies"]["scalping"].get("volatility_stop_enabled", True)
        self._vol_spike_threshold = config["strategies"]["scalping"].get("vol_spike_threshold", 2.5)
        self._vol_stop_partial_pct = config["strategies"]["scalping"].get("vol_stop_partial_pct", 0.3)
        self._volatility_lockout_minutes = config["strategies"]["scalping"].get("volatility_lockout_minutes", 30)
        # 多级止盈
        self._take_profit_enabled = config["strategies"]["scalping"].get("take_profit_enabled", True)
        self._tp1_ratio = config["strategies"]["scalping"].get("tp1_ratio", 0.4)
        self._tp1_pct = config["strategies"]["scalping"].get("tp1_pct", 0.008)
        self._tp2_ratio = config["strategies"]["scalping"].get("tp2_ratio", 0.5)
        self._tp2_pct = config["strategies"]["scalping"].get("tp2_pct", 0.015)
        self._tp3_ratio = config["strategies"]["scalping"].get("tp3_ratio", 0.1)
        self._tp3_trailing_pct = config["strategies"]["scalping"].get("tp3_trailing_pct", 0.02)
        # 波动率尖峰后锁仓
        self._volatility_lockout_until: Dict[str, datetime] = {}

        self._adaptive_enabled = config["strategies"]["scalping"].get("adaptive_enabled", True)
        self._min_signal_quality = config["strategies"]["scalping"].get("min_signal_quality", 0.35)  # R84: 0.50→0.35
        self._market_state_lookback = config["strategies"]["scalping"].get("market_state_lookback", 20)

        # 措施5: 高滑点币降权/禁用 — 滑点成本翻转治理（DOGE 实测滑点 0.32% vs tp1 0.5%）
        self._slippage_filter_enabled = config["strategies"]["scalping"].get("slippage_filter_enabled", False)
        self._max_slippage_ratio = config["strategies"]["scalping"].get("max_slippage_ratio", 0.5)
        self._high_slippage_downgrade_ratio = config["strategies"]["scalping"].get("high_slippage_downgrade_ratio", 0.3)
        self._high_slippage_downgrade_factor = config["strategies"]["scalping"].get("high_slippage_downgrade_factor", 0.5)
        self._symbol_slippage_overrides = config["strategies"]["scalping"].get("symbol_slippage_overrides", {})

        # 企业级增强：风险预算感知动态阈值（连续亏损/熔断时上浮信号质量阈值收紧开仓）
        self._risk_lock_quality_boost = config["strategies"]["scalping"].get("risk_lock_quality_boost", 0.10)
        # 企业级增强：过滤理由本地计数（get_health 暴露 + MetricsPipeline 埋点）
        self._filter_stats: Dict[str, int] = {}

        self._signal_types_enabled = config["strategies"]["scalping"].get("signal_types", ["momentum", "mean_reversion", "breakout", "range"])
        self._auto_select_signal_type = config["strategies"]["scalping"].get("auto_select_signal_type", True)
        self._signal_type_performance: Dict[str, Dict[str, Any]] = {
            "momentum": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
            "mean_reversion": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
            "breakout": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0},
            "range": {"wins": 0, "losses": 0, "total_pnl": 0, "total_profit": 0, "total_loss": 0, "count": 0, "pnl_list": [], "consecutive_wins": 0, "consecutive_losses": 0, "peak_equity": 0, "max_drawdown": 0}
        }
        self._adaptive_kelly = AdaptiveKelly(config.get("adaptive_kelly", {}))
        self._position_signal_type: Dict[str, str] = {}
        # ADX 趋势确认：每 symbol 的 DX 历史缓存，用于 Wilder 平滑（修复原 adx=dx 单根K线噪声）
        self._dx_history: Dict[str, List[float]] = {}

        self._mean_reversion_rsi_oversold = config["strategies"]["scalping"].get("mr_rsi_oversold", 30)
        self._mean_reversion_rsi_overbought = config["strategies"]["scalping"].get("mr_rsi_overbought", 70)
        self._mean_reversion_bb_threshold = config["strategies"]["scalping"].get("mr_bb_threshold", 0.15)
        self._range_scalp_threshold = config["strategies"]["scalping"].get("range_scalp_threshold", 0.7)

        self._base_thresholds = {
            "rsi_overbought": self._rsi_overbought,
            "rsi_oversold": self._rsi_oversold,
            "volume_delta": self._volume_delta_threshold,
            "price_deviation": self._price_deviation,
            "profit_target_min": self._profit_target_min,
            "stop_loss": self._stop_loss
        }

        self._market_state: Dict[str, Dict[str, Any]] = {}
        self._adjusted_thresholds: Dict[str, Dict[str, float]] = {}

        self._is_active = False
        self._positions: Dict[str, Dict[str, Any]] = {}
        # ghost_close 专项 Phase 2: 待确认开仓意图（成交回执驱动仓位写入）
        self._pending_entries: Dict[str, Dict[str, Any]] = {}
        self._use_fill_driven_position = config["strategies"]["scalping"].get("use_fill_driven_position", False)
        # ghost_close 专项 Phase 4: 观测指标
        self._fill_callback_hits = 0
        self._pending_timeout_cleaned = 0
        self._last_klines: Dict[str, Dict[str, List[Dict[str, float]]]] = {}
        self._vwap_cache: Dict[str, float] = {}
        self._momentum_cache: Dict[str, Dict[str, float]] = {}

        self._signal_cooldown: Dict[str, datetime] = {}
        self._breakout_levels: Dict[str, Dict[str, float]] = {}

        # P2: 全局信号频率控制 - 记录最近信号时间戳
        self._recent_signals_list: deque = deque(maxlen=50)

        # 缓存清理周期（秒）
        self._cache_cleanup_interval = 300  # 每5分钟清理一次过期缓存
        self._last_cache_cleanup = 0.0

        self._scalping_symbols = _build_scalping_symbols(config)

        self._ticker_cache: Dict[str, Dict[str, float]] = {}
        self._ticker_cache_time: Dict[str, datetime] = {}
        self._position_verify_cache: Dict[str, tuple] = {}  # {symbol:direction: (timestamp, result)}
        self._kline_update_interval = 60
        self._last_kline_update = datetime.now() - timedelta(seconds=60)
        self._indicators_dirty = True  # 标记指标是否需要重新计算（K线更新后置True）

        self._daily_pnl = 0.0
        self._daily_start_equity = 0.0
        self._max_daily_equity = 0.0
        self._current_drawdown = 0.0
        self._daily_reset_date = None
        self._equity_initialized = False

        self._adaptive_controller = None  # 动态分配控制器（由scheduler注入）
        self._stop_loss_manager = None    # 统一止损管理器（由scheduler注入）
        self._conditional_order_manager = None  # 条件单管理器（r178.1：本地止损档位上报告）
        self._regime_engine = None        # MarketRegimeEngine（由StrategyFactory注入，供统一 ADX/DI 趋势明细复用）
        self.sqlite_storage = None        # 数据库存储（由scheduler注入，用于孤儿持仓恢复与对账）
        self._orphan_recovery_last_ts = 0.0  # 孤儿持仓恢复节流时间戳

        self._capital_cache_value = 0.0
        self._capital_cache_ts = 0.0
        self._capital_cache_ttl = 30.0

    def set_adaptive_controller(self, controller):
        """注入AdaptiveController实例，用于获取动态资金分配"""
        self._adaptive_controller = controller

    def set_stop_loss_manager(self, manager):
        """注入StopLossManager实例，用于统一止损管理"""
        self._stop_loss_manager = manager

    def set_conditional_order_manager(self, manager):
        """注入ConditionalOrderManager实例（r178.1：本地止损档位→交易所兜底 SL 上报）"""
        self._conditional_order_manager = manager

    def set_sqlite_storage(self, storage):
        """注入SQLiteStorage实例，用于孤儿持仓恢复与对账"""
        self.sqlite_storage = storage

    def set_coordinator(self, coordinator):
        """注入StrategyCoordinator实例"""
        self._coordinator = coordinator

    def set_regime_engine(self, engine):
        """注入MarketRegimeEngine，供内部评分复用统一 ADX/DI 趋势明细（消除口径漂移）。"""
        self._regime_engine = engine

    def _get_unified_trend_detail(self, symbol: str) -> Optional[Dict[str, Any]]:
        """读取 MarketRegimeEngine 的统一 ADX/DI 趋势明细（get_symbol_trend_detail）。

        与框架层 TrendConfirmationFilter 同源，供 scalping 内部评分复用，避免与策略内部
        自算 ADX 口径漂移。引擎未注入/币种未被监控/数据不足时返回 None（调用方回退）。
        """
        engine = getattr(self, "_regime_engine", None)
        if engine is None:
            return None
        try:
            return engine.get_symbol_trend_detail(symbol)
        except Exception:
            return None

    def _trend_alignment_adjust(self, symbol: str, side: str) -> float:
        """返回趋势对齐的 confidence 修正值（±0.10 * adx_strength）。

        读取 MarketRegimeEngine 的统一 ADX/DI 趋势明细（get_symbol_trend_detail），与框架层
        TrendConfirmationFilter 同源：顺势（side 与 direction 同向）加分，逆势减分，
        方向不明（direction==0）或无明细时返回 0.0 不干预。引擎未注入/币种未被监控/数据不足
        时返回 0.0（回退为不调整）。
        """
        detail = self._get_unified_trend_detail(symbol)
        if not detail:
            return 0.0
        try:
            direction = float(detail.get("direction", 0.0))
            adx_strength = float(detail.get("adx_strength", 0.0))
            if not math.isfinite(direction) or not math.isfinite(adx_strength):
                return 0.0
            if direction == 0.0:
                return 0.0
            aligned = (side == "buy" and direction > 0) or (side == "sell" and direction < 0)
            opposing = (side == "buy" and direction < 0) or (side == "sell" and direction > 0)
            weight = max(0.0, min(1.0, adx_strength))
            if aligned:
                return 0.10 * weight
            if opposing:
                return -0.10 * weight
        except (TypeError, ValueError):
            return 0.0
        return 0.0

    async def update_config(self, updates: Dict[str, Any]):
        """运行时热更新策略配置（不重启策略）

        支持的配置键：max_positions, max_hold_minutes, min_signal_quality,
        max_stop_loss_pct, max_single_trade_loss_usdt, leverage,
        position_sizing_mode 等
        """
        strategy_cfg = self.config.get("strategies", {}).get("scalping", {})
        strategy_cfg.update(updates)
        self.config.setdefault("strategies", {})["scalping"] = strategy_cfg

        attr_map = {
            "max_positions": "_max_positions",
            "max_hold_minutes": "_max_hold_minutes",
            "min_signal_quality": "_min_signal_quality",
            "max_stop_loss_pct": "_max_stop_loss_pct",
            "max_single_trade_loss_usdt": "_max_single_trade_loss_usdt",
            "leverage": "_leverage",
            "position_sizing_mode": "_position_sizing_mode",
            "stop_loss": "_stop_loss",
            "trailing_stop_activation": "_trailing_stop_activation",
            "trailing_stop_initial": "_trailing_stop_initial",
            "trailing_stop_min": "_trailing_stop_min",
            "rsi_overbought": "_rsi_overbought",
            "rsi_oversold": "_rsi_oversold",
            "take_profit_enabled": "_take_profit_enabled",
            "tp1_ratio": "_tp1_ratio", "tp2_ratio": "_tp2_ratio", "tp3_ratio": "_tp3_ratio",
            "tp1_pct": "_tp1_pct", "tp2_pct": "_tp2_pct", "tp3_trailing_pct": "_tp3_trailing_pct",
            "volatility_stop_enabled": "_volatility_stop_enabled",
            "vol_spike_threshold": "_vol_spike_threshold",
            "vol_stop_partial_pct": "_vol_stop_partial_pct",
            "volatility_lockout_minutes": "_volatility_lockout_minutes",
            "trailing_stop_enabled": "_trailing_stop_enabled",
            "trailing_stop_pct": "_trailing_stop_pct",
            "breakeven_trigger_pct": "_breakeven_trigger_pct",
            "breakeven_stop_pct": "_breakeven_stop_pct",
            "time_exit_enabled": "_time_exit_enabled",
            "max_hold_hours": "_max_hold_hours",
            "time_exit_after_hours": "_time_exit_after_hours",
            "time_exit_partial_pct": "_time_exit_partial_pct",
        }
        for cfg_key, attr_name in attr_map.items():
            if cfg_key in updates:
                setattr(self, attr_name, updates[cfg_key])
                logger.info(f"Scalping config hot-updated: {attr_name}={updates[cfg_key]}")

    def _dynamic_min_quality(self) -> float:
        """自适应信号质量阈值：连续亏损/风险熔断时上浮，收紧开仓。"""
        quality = self._min_signal_quality
        if not self._adaptive_enabled or self._adaptive_controller is None:
            return quality
        try:
            status = self._adaptive_controller.get_risk_budget_status()
            if status.get("streak_lock_active"):
                quality += self._risk_lock_quality_boost
        except Exception:
            # 风险锁查询失败时保守收紧阈值（fail-closed），避免在风控状态未知时放行
            logger.warning("Scalping risk budget status query failed; tightening min quality")
            quality += self._risk_lock_quality_boost
        return quality

    def _record_filter(self, symbol: str, reason: str):
        """记录一次过滤/拒绝原因（本地计数 + MetricsPipeline 埋点）。"""
        self._filter_stats[reason] = self._filter_stats.get(reason, 0) + 1
        try:
            self._increment_metric("scalping_filter_total", 1.0,
                                   {"reason": reason, "symbol": symbol})
        except Exception:
            pass
        logger.debug(f"Scalping filter: {symbol} {reason}")

    def _get_allocation(self) -> float:
        """获取当前资金分配比例：优先使用AdaptiveController动态分配，回退到config"""
        if self._adaptive_controller:
            try:
                return self._adaptive_controller.get_allocation("scalping")
            except Exception as e:
                logger.debug(f"[scalping] get_allocation failed, fallback to config: {e}")
        return self.config["trading"].get("scalping_allocation", 0.20)

    def _get_effective_capital(self) -> float:
        """获取有效资金：优先使用实际账户权益，回退到配置中的total_capital。30s TTL 缓存避免每次调用都 REST。"""
        import time
        now = time.time()
        if self._capital_cache_value > 0 and (now - self._capital_cache_ts) < self._capital_cache_ttl:
            return self._capital_cache_value
        try:
            account_info = self.okx_client.get_account_info()
            if account_info:
                details = account_info.get("details", [])
                for detail in details:
                    if detail.get("ccy") == "USDT":
                        eq = float(detail.get("eq", 0))
                        if eq > 0:
                            self._capital_cache_value = eq
                            self._capital_cache_ts = now
                            return eq
                total_eq = float(account_info.get("totalEq", 0))
                if total_eq > 0:
                    self._capital_cache_value = total_eq
                    self._capital_cache_ts = now
                    return total_eq
        except Exception as e:
            logger.warning(f"[scalping] get_account_info failed, fallback to config total_capital: {e}")
        fallback = self.config["trading"].get("total_capital", 100.0)
        if self._capital_cache_value <= 0:
            self._capital_cache_value = fallback
            self._capital_cache_ts = now
        return fallback

    def apply_param_update(self, params: Dict[str, Any]):
        """热更新策略参数（由StrategyOptimizer调用，无需重启）
        通用方法：遍历params，更新self.config和同名属性（若存在）
        """
        applied = []
        for key, value in params.items():
            # 更新config
            strategy_config = self.config["strategies"].get("scalping", {})
            if key not in strategy_config:
                continue

            attr_name = f"_{key}"
            config_changed = strategy_config[key] != value
            attribute_changed = (
                hasattr(self, attr_name) and getattr(self, attr_name) != value
            )
            if not config_changed and not attribute_changed:
                continue

            strategy_config[key] = value
            if hasattr(self, attr_name):
                setattr(self, attr_name, value)
            applied.append(key)
        if applied:
            logger.info(f"Scalping strategy params hot-updated: {applied}")
        return applied
