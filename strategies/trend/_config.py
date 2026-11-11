"""TrendStrategy mixin — 配置加载/依赖注入/热更新/资金分配。

由 strategies/trend_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import time
import numpy as np
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_trailing_stop, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from risk.dynamic_allocator import AdaptiveKelly
from strategies.trend_sub_strategies import (
    evaluate_ma_trend,
    evaluate_donchian,
    macd_zero_axis,
    rolling_return,
)
from strategies.funding_rate_enhancer import FundingRateEnhancer
from services.trend_vote import compute_trend_vote


class TrendConfigMixin:
    """配置加载/依赖注入/热更新/资金分配。"""

    def __init__(self, config: Dict[str, Any], okx_client, redis_cache):
        # P0-4: 初始化 PersistentStrategy 基类
        super().__init__()
        self.config = config
        self.okx_client = okx_client
        self.redis_cache = redis_cache
        # P-资金费率: 统一挂载资金费率增强模块，替换旧的内联费率逻辑
        self._funding_enhancer = FundingRateEnhancer(config, okx_client)

        self._enabled = config["strategies"]["trend"]["enabled"]
        self._confirmation_periods = config["strategies"]["trend"]["confirmation_periods"]
        self._max_additions = config["strategies"]["trend"]["max_additions"]
        self._initial_position_ratio = config["strategies"]["trend"]["initial_position_ratio"]
        self._addition_ratio = config["strategies"]["trend"]["addition_ratio"]
        # P0: 最大并发持仓数 - 防止资金过度分散，历史数据显示12个持仓无法有效管理
        self._max_concurrent_positions = config["strategies"]["trend"].get("max_concurrent_positions", 6)
        self._profit_targets = config["strategies"]["trend"]["profit_targets"]
        self._trailing_stop_tier1 = config["strategies"]["trend"]["trailing_stop_tier1"]
        self._trailing_stop_tier2 = config["strategies"]["trend"]["trailing_stop_tier2"]
        self._trailing_stop_tier3 = config["strategies"]["trend"]["trailing_stop_tier3"]
        self._false_break_threshold = config["strategies"]["trend"]["false_break_threshold"]

        self._trailing_stop_initial = config["strategies"]["trend"].get("trailing_stop_initial", 0.02)
        self._trailing_stop_min = config["strategies"]["trend"].get("trailing_stop_min", 0.005)
        self._volatility_adaptive_sl = config["strategies"]["trend"].get("volatility_adaptive_sl", True)
        self._max_stop_loss_pct = config["strategies"]["trend"].get("max_stop_loss_pct", 0.025)
        self._profit_protection_max_drawdown = config["strategies"]["trend"].get("profit_protection_max_drawdown", 0.5)
        self._reversal_confirmation_bars = config["strategies"]["trend"].get("reversal_confirmation_bars", 2)
        self._reversal_adx_threshold = config["strategies"]["trend"].get("reversal_adx_threshold", 30)
        # 最小持仓时长（分钟）：避免闪开闪平吃手续费
        self._min_hold_minutes = config.get("trading", {}).get("min_hold_minutes", 5)

        self._adaptive_enabled = config["strategies"]["trend"].get("adaptive_enabled", True)
        # P32: 降低信号质量门槛，从0.5降至0.35，激活趋势策略信号产出
        self._min_signal_quality = config["strategies"]["trend"].get("min_signal_quality", 0.35)
        self._market_state_lookback = config["strategies"]["trend"].get("market_state_lookback", 20)

        self._breakout_confirmation = config["strategies"]["trend"].get("breakout_confirmation", True)
        self._multi_timeframe_confirmation = config["strategies"]["trend"].get("multi_timeframe_confirmation", True)
        self._trend_strength_filter = config["strategies"]["trend"].get("trend_strength_filter", True)

        # P32: 降低趋势强度阈值，从0.3降至0.2，允许弱趋势入场
        self._min_trend_strength = config["strategies"]["trend"].get("min_trend_strength", 0.2)
        self._breakout_volume_factor = config["strategies"]["trend"].get("breakout_volume_factor", 1.5)
        self._pullback_entry = config["strategies"]["trend"].get("pullback_entry", True)
        self._pullback_depth = config["strategies"]["trend"].get("pullback_depth", 0.005)

        # 企业级趋势开单强化：软加权门控（把 MTF/量/ADX 硬否决改为综合评分，减少误杀）
        #   min_confirmation_count: MTF/量/ADX 三项至少通过几项（默认 1，替代原"三项全过"）
        #   confidence_threshold: 融合后置信度门槛（默认 0.30，略高于原 0.20 以补偿放宽的门控）
        #   detector_confidence_weight: 检测器置信度在融合中的权重（0-1，剩余给多因子软评分）
        self._min_confirmation_count = config["strategies"]["trend"].get("min_confirmation_count", 1)
        self._confidence_threshold = config["strategies"]["trend"].get("confidence_threshold", 0.30)
        self._detector_confidence_weight = config["strategies"]["trend"].get("detector_confidence_weight", 0.4)

        # 共享趋势判断投票（services/trend_vote）：与 MarketRegimeEngine 复用同一套
        # ADX+结构+EMA排列+DI 投票，校准 _detect_trend 的方向与置信度
        self._shared_trend_vote_enabled = config["strategies"]["trend"].get("shared_trend_vote_enabled", True)
        self._shared_trend_vote_weight = config["strategies"]["trend"].get("shared_trend_vote_weight", 0.15)
        self._shared_vote_adx_floor = config["strategies"]["trend"].get("shared_vote_adx_floor", 15.0)
        self._shared_vote_adx_saturation = config["strategies"]["trend"].get("shared_vote_adx_saturation", 40.0)
        # 等位挂单：post_only 开启后，开仓用 post_only 限价单（maker 单）挂在盘口 maker 侧，避免 taker 手续费与追单
        self._post_only = config["strategies"]["trend"].get("post_only", False)

        self._trend_performance: Dict[str, Any] = {
            "wins": 0, "losses": 0, "total_pnl": 0, "count": 0,
            "pnl_list": [], "total_profit": 0, "total_loss": 0,
            "consecutive_wins": 0, "consecutive_losses": 0,
            "peak_equity": 0, "max_drawdown": 0,
        }
        # P33: 企业级凯利引擎（贝叶斯胜率收缩 + 赔率收缩 + 半方差 + 负偏度惩罚）
        self._adaptive_kelly = AdaptiveKelly(config.get("adaptive_kelly", {}))
        self._consecutive_periods_required = config["strategies"]["trend"].get("consecutive_periods", 2)

        # === 生产级 v2.0 参数 ===
        # 多级止盈
        self._take_profit_enabled = config["strategies"]["trend"].get("take_profit_enabled", True)
        self._tp1_ratio = config["strategies"]["trend"].get("tp1_ratio", 0.4)
        self._tp1_pct = config["strategies"]["trend"].get("tp1_pct", 0.6)
        self._tp2_ratio = config["strategies"]["trend"].get("tp2_ratio", 0.5)
        self._tp2_pct = config["strategies"]["trend"].get("tp2_pct", 1.0)
        self._tp3_ratio = config["strategies"]["trend"].get("tp3_ratio", 0.1)
        self._tp3_trailing_pct = config["strategies"]["trend"].get("tp3_trailing_pct", 0.02)
        # 时间退出
        self._time_exit_enabled = config["strategies"]["trend"].get("time_exit_enabled", True)
        self._max_hold_hours = config["strategies"]["trend"].get("max_hold_hours", 72.0)
        self._time_exit_after_hours = config["strategies"]["trend"].get("time_exit_after_hours", 48.0)
        self._time_exit_partial_pct = config["strategies"]["trend"].get("time_exit_partial_pct", 0.5)
        # 波动率退出
        self._volatility_stop_enabled = config["strategies"]["trend"].get("volatility_stop_enabled", True)
        self._vol_spike_threshold = config["strategies"]["trend"].get("vol_spike_threshold", 2.0)
        self._vol_stop_partial_pct = config["strategies"]["trend"].get("vol_stop_partial_pct", 0.3)
        self._volatility_lockout_minutes = config["strategies"]["trend"].get("volatility_lockout_minutes", 30)
        # 动态ADX
        self._dynamic_adx_threshold = config["strategies"]["trend"].get("dynamic_adx_threshold", True)
        self._adx_vol_high = max(20, self._safe_float(config["strategies"]["trend"].get("adx_vol_high", 30), 30))
        self._adx_vol_low = max(20, self._safe_float(config["strategies"]["trend"].get("adx_vol_low", 20), 20))
        self._adx_vol_normal = max(20, self._safe_float(config["strategies"]["trend"].get("adx_vol_normal", 25), 25))
        # Chandelier Exit
        self._chandelier_exit_enabled = config["strategies"]["trend"].get("chandelier_exit_enabled", True)
        self._chandelier_atr_period = config["strategies"]["trend"].get("chandelier_atr_period", 22)
        self._chandelier_multiplier_base = config["strategies"]["trend"].get("chandelier_multiplier_base", 3.0)
        self._chandelier_profit_threshold = config["strategies"]["trend"].get("chandelier_profit_threshold", 0.02)
        # 背离检测
        self._divergence_detection = config["strategies"]["trend"].get("divergence_detection", True)
        self._divergence_lookback_bars = config["strategies"]["trend"].get("divergence_lookback_bars", 30)
        self._divergence_min_strength = config["strategies"]["trend"].get("divergence_min_strength", 0.6)
        # 市场结构
        self._market_structure_enabled = config["strategies"]["trend"].get("market_structure_enabled", True)
        self._min_swing_points = config["strategies"]["trend"].get("min_swing_points", 3)
        self._swing_window = config["strategies"]["trend"].get("swing_window", 5)

        self._market_state: Dict[str, Dict[str, Any]] = {}

        self._rsi_period = 14
        self._rsi_overbought = 70
        self._rsi_oversold = 30
        self._adx_period = 14
        self._adx_threshold = 25
        self._atr_period = 14
        self._atr_multiplier = config["strategies"]["trend"].get("atr_sl_multiplier", 2.0)
        self._atr_tp_multiplier = config["strategies"]["trend"].get("atr_tp_multiplier", 2.5)

        self._position_state: Dict[str, Dict[str, Any]] = {}
        # ghost_close 专项 Phase 4: 待确认开仓意图（成交回执驱动仓位写入）
        self._pending_entries: Dict[str, Dict[str, Any]] = {}
        self._use_fill_driven_position = config["strategies"]["trend"].get("use_fill_driven_position", False)
        # ghost_close 专项 Phase 4: 观测指标
        self._fill_callback_hits = 0
        self._pending_timeout_cleaned = 0
        self._last_signal_time: Dict[str, datetime] = {}
        self._last_cleanup_time = datetime.min
        self._last_exchange_sync_time = datetime.min  # P7-1: 交易所持仓同步时间戳
        # 信号饥饿诊断：周期性汇总开单漏斗各层通过情况，定位"长时间不开单"瓶颈
        self._signal_starvation_stats: Dict[str, int] = {
            "scanned": 0, "detected": 0, "macd_pass": 0,
            "mtf_pass": 0, "vol_pass": 0, "adx_pass": 0, "generated": 0,
        }
        self._starvation_last_log = datetime.min
        self._starvation_log_interval = config["strategies"]["trend"].get("starvation_log_interval", 1800)
        self._indicator_cache: Dict[str, Dict[str, Dict[str, float]]] = {}
        self._dx_cache: Dict[str, List[float]] = {}  # ADX计算缓存：每个symbol的dx历史序列
        # 生产级状态变量
        self._volatility_lockout_until: Dict[str, datetime] = {}  # 波动率尖峰后锁仓
        self._position_entry_times: Dict[str, datetime] = {}      # 持仓入场时间（用于时间退出）
        # 动量排名缓存（多品种相对强弱，减少 4h K线 API 调用）
        self._momentum_rank_cache: Dict[str, float] = {}
        self._momentum_rank_ts: float = 0.0
        self._momentum_rank_ttl: float = 1800.0  # 30分钟刷新一次

        # === 企业级趋势子策略配置（均线/唐奇安/MACD零轴/动量） ===
        # 主评估周期：均线/唐奇安/MACD 在此周期上计算（中长线基准）
        self._sub_trend_bar = config["strategies"]["trend"].get("sub_strategy_bar", "1H")
        self._sub_ma_atr_threshold = config["strategies"]["trend"].get("sub_ma_atr_threshold", 0.003)
        self._sub_donchian_period = config["strategies"]["trend"].get("sub_donchian_period", 20)
        self._sub_donchian_atr_sl = config["strategies"]["trend"].get("sub_donchian_atr_sl", 2.0)
        self._sub_donchian_atr_tp = config["strategies"]["trend"].get("sub_donchian_atr_tp", 3.0)
        self._sub_momentum_top_n = config["strategies"]["trend"].get("sub_momentum_top_n", 3)
        self._sub_momentum_bottom_n = config["strategies"]["trend"].get("sub_momentum_bottom_n", 3)

        self._all_symbols = []
        # 小账户(<2000 USDT)下 tier1(BTC/ETH) 最小下单保证金过高(约154 USDT)远超单仓额度，
        # 趋势类频繁小单策略跳过 tier1，聚焦 tier2/tier3 低价币（阈值与 signal_processor 一致）
        _total_capital = float(config.get("trading", {}).get("total_capital", 0) or 0)
        _btc_min_equity = float(config.get("trading", {}).get("high_value_equity_threshold", 2000.0) or 2000.0)
        _skip_high_value = _total_capital > 0 and _total_capital < _btc_min_equity
        for tier in ["tier1", "tier2", "tier3"]:
            if _skip_high_value and tier == "tier1":
                continue
            for base in config["currencies"][f"{tier}_symbols"]:
                # 使用合约格式
                self._all_symbols.append(f"{base}-USDT-SWAP")

        self._adaptive_controller = None  # 动态分配控制器（由scheduler注入）
        self._stop_loss_manager = None    # 统一止损管理器（由scheduler注入）

        # P0-4: 启用状态持久化（redis_cache 当前同步接口，StatePersistence 内部会自动降级到 JSON 文件）
        self.init_state_persistence("trend", redis_cache)

        self._capital_cache_value = 0.0
        self._capital_cache_ts = 0.0
        self._capital_cache_ttl = 30.0

    def set_adaptive_controller(self, controller):
        """注入AdaptiveController实例，用于获取动态资金分配"""
        self._adaptive_controller = controller

    def set_stop_loss_manager(self, manager):
        """注入StopLossManager实例，用于统一止损管理"""
        self._stop_loss_manager = manager

    def set_coordinator(self, coordinator):
        """注入StrategyCoordinator实例"""
        self._coordinator = coordinator

    def set_conditional_order_manager(self, manager):
        """注入ConditionalOrderManager实例，用于平仓时立即撤销条件单"""
        self._conditional_order_manager = manager

    async def update_config(self, updates: Dict[str, Any]):
        """运行时热更新策略配置（不重启策略）

        支持的配置键：max_concurrent_positions, initial_position_ratio,
        addition_ratio, max_additions, min_signal_quality, max_stop_loss_pct,
        trailing_stop_initial 等
        """
        strategy_cfg = self.config.get("strategies", {}).get("trend", {})
        strategy_cfg.update(updates)
        self.config.setdefault("strategies", {})["trend"] = strategy_cfg

        attr_map = {
            "max_concurrent_positions": "_max_concurrent_positions",
            "initial_position_ratio": "_initial_position_ratio",
            "addition_ratio": "_addition_ratio",
            "max_additions": "_max_additions",
            "min_signal_quality": "_min_signal_quality",
            "max_stop_loss_pct": "_max_stop_loss_pct",
            "trailing_stop_initial": "_trailing_stop_initial",
            "trailing_stop_min": "_trailing_stop_min",
            "take_profit_enabled": "_take_profit_enabled",
            "tp1_ratio": "_tp1_ratio", "tp2_ratio": "_tp2_ratio", "tp3_ratio": "_tp3_ratio",
            "tp1_pct": "_tp1_pct", "tp2_pct": "_tp2_pct", "tp3_trailing_pct": "_tp3_trailing_pct",
            "time_exit_enabled": "_time_exit_enabled",
            "time_exit_after_hours": "_time_exit_after_hours",
            "max_hold_hours": "_max_hold_hours",
            "time_exit_partial_pct": "_time_exit_partial_pct",
            "volatility_stop_enabled": "_volatility_stop_enabled",
            "vol_spike_threshold": "_vol_spike_threshold",
            "vol_stop_partial_pct": "_vol_stop_partial_pct",
            "volatility_lockout_minutes": "_volatility_lockout_minutes",
            "divergence_detection": "_divergence_detection",
            "market_structure_enabled": "_market_structure_enabled",
            "chandelier_exit_enabled": "_chandelier_exit_enabled",
            "chandelier_multiplier_base": "_chandelier_multiplier_base",
            "chandelier_profit_threshold": "_chandelier_profit_threshold",
            "dynamic_adx_threshold": "_dynamic_adx_threshold",
            "adx_vol_high": "_adx_vol_high",
            "adx_vol_low": "_adx_vol_low",
            "adx_vol_normal": "_adx_vol_normal",
            "false_break_threshold": "_false_break_threshold",
            "profit_protection_max_drawdown": "_profit_protection_max_drawdown",
        }
        for cfg_key, attr_name in attr_map.items():
            if cfg_key in updates:
                setattr(self, attr_name, updates[cfg_key])
                logger.info(f"Trend config hot-updated: {attr_name}={updates[cfg_key]}")

        # ADX阈值硬下限：不得低于20（历史教训：ADX<20 趋势无效）
        self._adx_vol_high = max(20, self._safe_float(self._adx_vol_high, 30))
        self._adx_vol_low = max(20, self._safe_float(self._adx_vol_low, 20))
        self._adx_vol_normal = max(20, self._safe_float(self._adx_vol_normal, 25))

    def _get_allocation(self) -> float:
        """获取当前资金分配比例：优先使用AdaptiveController动态分配，回退到config"""
        if self._adaptive_controller:
            try:
                return self._adaptive_controller.get_allocation("trend")
            except Exception as e:
                logger.debug(f"[trend] get_allocation failed, fallback to config: {e}")
        return self.config["trading"].get("trend_allocation", 0.35)

    def _get_effective_capital(self) -> float:
        """获取有效资金：优先使用实际账户权益，回退到配置中的total_capital。30s TTL 缓存。"""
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
            logger.warning(f"[trend] get_account_info failed, fallback to config total_capital: {e}")
        fallback = self.config["trading"].get("total_capital", 100.0)
        if self._capital_cache_value <= 0:
            self._capital_cache_value = fallback
            self._capital_cache_ts = now
        return fallback

    def _get_small_cap_multiplier(self, total_capital: float) -> float:
        """小资金适配乘数：资金越少，乘数越大，确保单笔保证金足够"""
        if total_capital >= 1500:
            return 1.0
        elif total_capital >= 800:
            return 1.5
        elif total_capital >= 500:
            return 2.0
        elif total_capital >= 200:
            return 3.0
        elif total_capital >= 100:
            return 4.0
        elif total_capital >= 50:
            return 6.0
        else:
            return 10.0

    def apply_param_update(self, params: Dict[str, Any]):
        """热更新策略参数（由StrategyOptimizer调用，无需重启）"""
        applied = []
        param_map = {
            "confirmation_periods": "_confirmation_periods",
            "max_additions": "_max_additions",
            "initial_position_ratio": "_initial_position_ratio",
            "addition_ratio": "_addition_ratio",
            "profit_targets": "_profit_targets",
            "trailing_stop_tier1": "_trailing_stop_tier1",
            "trailing_stop_tier2": "_trailing_stop_tier2",
            "trailing_stop_tier3": "_trailing_stop_tier3",
        }
        for key, attr_name in param_map.items():
            if key in params:
                setattr(self, attr_name, params[key])
                self.config["strategies"]["trend"][key] = params[key]
                applied.append(key)
        if applied:
            logger.info(f"Trend strategy params hot-updated: {applied}")
        return applied
