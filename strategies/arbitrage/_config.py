"""ArbitrageStrategy mixin — 配置加载/依赖注入/热更新/资金分配。

由 strategies/arbitrage_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import time
import uuid
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from collections import deque
import numpy as np
from loguru import logger

from core.models import Signal
from core.enums import MarketRegime
from configs.settings import get_currency_tier
from risk.dynamic_allocator import AdaptiveKelly

try:
    from execution.algo_orders.twap_executor import TWAPExecutor, TWAPConfig
    from execution.algo_orders.algo_execution_engine import AlgoOrderConfig
    _TWAP_AVAILABLE = True
except ImportError:
    _TWAP_AVAILABLE = False
    TWAPExecutor = None
    TWAPConfig = None
    AlgoOrderConfig = None


class ArbitrageConfigMixin:
    """配置加载/依赖注入/热更新/资金分配。"""

    def __init__(self, config: Dict[str, Any], okx_client, redis_cache):
        super().__init__()
        self.config = config
        self.okx_client = okx_client
        self.redis_cache = redis_cache

        # ---- 配置加载 ----
        arb_cfg = config.get("strategies", {}).get("arbitrage", {})

        self._enabled = arb_cfg.get("enabled", False)
        self._funding_rate_threshold = arb_cfg.get("funding_rate_threshold", 0.0001)
        self._consecutive_periods = arb_cfg.get("consecutive_periods", 3)
        self._close_threshold = arb_cfg.get("close_threshold", 0.00005)
        self._leverage = arb_cfg.get("leverage", 3)
        self._hedge_leverage = arb_cfg.get("hedge_leverage", self._leverage)
        self._basis_threshold = arb_cfg.get("basis_threshold", 0.001)
        self._basis_reversal_threshold = arb_cfg.get("basis_reversal_threshold", 0.0005)
        self._rate_forecast_window = arb_cfg.get("rate_forecast_window", 8)
        self._stop_loss_pct = arb_cfg.get("stop_loss_pct", 0.02)
        self._take_profit_pct = arb_cfg.get("take_profit_pct", 0.015)
        self._max_hold_hours = arb_cfg.get("max_hold_hours", 16)
        self._min_net_profit_pct = arb_cfg.get("min_net_profit_pct", 0.0015)
        self._taker_fee = config.get("trading", {}).get("taker_fee_rate", 0.0005)
        self._max_slippage = config.get("trading", {}).get("max_slippage_pct", 0.0015)

        # ---- 生产级增强参数 ----
        self._kelly_enabled = arb_cfg.get("kelly_enabled", True)
        self._kelly_fraction = arb_cfg.get("kelly_fraction", self.KELLY_FRACTION)
        # P32: 企业级凯利引擎（贝叶斯胜率收缩 + 赔率收缩 + 半方差 + 负偏度惩罚）
        self._adaptive_kelly = AdaptiveKelly(config.get("adaptive_kelly", {}))
        self._atr_stop_enabled = arb_cfg.get("atr_stop_enabled", True)
        self._atr_stop_mult = arb_cfg.get("atr_stop_multiplier", self.ATR_STOP_MULTIPLIER)
        self._regime_adaptive = arb_cfg.get("regime_adaptive", True)
        self._batch_execution = arb_cfg.get("batch_execution", True)
        self._batch_min_notional = arb_cfg.get("batch_min_notional", self.BATCH_MIN_NOTIONAL)
        self._batch_count = arb_cfg.get("batch_count", self.BATCH_COUNT)
        self._batch_interval_sec = arb_cfg.get("batch_interval_sec", self.BATCH_INTERVAL_SEC)
        self._alert_integration = arb_cfg.get("alert_integration", True)
        self._max_net_exposure_pct = arb_cfg.get("max_net_exposure_pct", 0.05)

        # ---- r265 有限套利约束（解析逻辑见 _limited_mixin）----
        self._init_limited_config(arb_cfg)

        # ---- TWAP 执行器 ----
        self._twap_executor: Optional[Any] = None
        if _TWAP_AVAILABLE and self._batch_execution:
            self._twap_executor = TWAPExecutor(config)
            logger.info("TWAP executor initialized for arbitrage batch execution")

        # ---- 状态存储 ----
        self._positions: Dict[str, Dict[str, Any]] = {}
        self._funding_history: Dict[str, List[float]] = {}
        self._basis_history: Dict[str, List[float]] = {}
        self._correlation_history: Dict[str, List[float]] = {}
        self._oi_history: Dict[str, List[float]] = {}
        self._volume_history: Dict[str, List[float]] = {}
        self._price_history: Dict[str, deque] = {}
        self._hedge_positions: Dict[str, Dict[str, Any]] = {}
        self._total_fee_earned: Dict[str, float] = {}
        self._rate_forecast_cache: Dict[str, float] = {}

        # ---- 市场状态 ----
        self._market_regimes: Dict[str, str] = {}
        self._atr_cache: Dict[str, float] = {}

        # ---- 相关性矩阵缓存 ----
        self._correlation_matrix: Dict[str, Dict[str, float]] = {}
        self._correlation_cache_time: float = 0

        # ---- 套利类型配置 ----
        self._arbitrage_types_enabled = arb_cfg.get("arbitrage_types", ["funding", "basis", "correlation"])
        self._check_interval = arb_cfg.get("check_interval", 900)
        self._forecast_interval = arb_cfg.get("forecast_interval", 7200)
        self._adaptive_params = arb_cfg.get("adaptive_params", True)

        # ---- 性能追踪 ----
        self._arbitrage_performance: Dict[str, Dict[str, Any]] = {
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
        self._trade_history: deque = deque(maxlen=200)

        self._rate_prediction_model: Dict[str, Dict[str, Any]] = {}
        self._min_opportunity_score = arb_cfg.get("min_opportunity_score", 0.6)
        self._max_concurrent_arbitrage = arb_cfg.get("max_concurrent", 5)

        # 企业级增强：风险预算感知动态阈值（连续亏损/熔断时上浮机会分数阈值收紧开仓）
        self._risk_lock_quality_boost = arb_cfg.get("risk_lock_quality_boost", 0.10)
        # 企业级增强：过滤理由本地计数（get_health 暴露 + MetricsPipeline 埋点）
        self._filter_stats: Dict[str, int] = {}

        # ---- 品种列表 ----
        self._all_symbols = []
        for tier in ["tier1", "tier2", "tier3"]:
            for base in config["currencies"][f"{tier}_symbols"]:
                self._all_symbols.append(f"{base}-USDT-SWAP")

        # ---- 外部依赖注入 ----
        self._adaptive_controller = None
        self._coordinator = None
        self._risk_gate = None
        self._alert_registry = None
        self._position_provider = None

        # ---- 紧急状态 ----
        self._emergency_stop = False
        self._last_hedge_failure: Dict[str, float] = {}

        self._capital_cache_value = 0.0
        self._capital_cache_ts = 0.0
        self._capital_cache_ttl = 30.0

    # ============================================================
    # 依赖注入
    # ============================================================

    def set_adaptive_controller(self, controller):
        self._adaptive_controller = controller

    def set_coordinator(self, coordinator):
        self._coordinator = coordinator

    def set_risk_gate(self, risk_gate):
        """注入五层风控拦截器"""
        self._risk_gate = risk_gate

    def set_alert_registry(self, alert_registry):
        """注入告警注册中心"""
        self._alert_registry = alert_registry

    def set_position_provider(self, provider):
        """注入仓位提供函数，供 P22 状态漂移校验获取交易所真实仓位。"""
        self._position_provider = provider

    # ============================================================
    # 配置热更新
    # ============================================================

    async def update_config(self, updates: Dict[str, Any]):
        strategy_cfg = self.config.get("strategies", {}).get("arbitrage", {})
        strategy_cfg.update(updates)
        self.config.setdefault("strategies", {})["arbitrage"] = strategy_cfg

        attr_map = {
            "funding_rate_threshold": "funding_rate_threshold",
            "basis_threshold": "basis_threshold",
            "max_hold_hours": "max_hold_hours",
            "hedge_leverage": "hedge_leverage",
            "leverage": "leverage",
            "min_net_profit_pct": "min_net_profit_pct",
            "stop_loss_pct": "stop_loss_pct",
            "take_profit_pct": "take_profit_pct",
            "rate_forecast_window": "rate_forecast_window",
            "kelly_enabled": "kelly_enabled",
            "kelly_fraction": "kelly_fraction",
            "atr_stop_enabled": "atr_stop_enabled",
            "atr_stop_multiplier": "atr_stop_mult",
            "min_opportunity_score": "min_opportunity_score",
            "max_symbol_notional_pct": "max_symbol_notional_pct",
            "max_total_notional_pct": "max_total_notional_pct",
            "limited_slippage_pct": "limited_slippage_pct",
            "limited_basis_convergence_ratio": "limited_basis_convergence_ratio",
            "limited_min_notional": "limited_min_notional",
        }
        for cfg_key, attr_name in attr_map.items():
            if cfg_key in updates:
                setattr(self, f"_{attr_name}", updates[cfg_key])
                logger.info(f"Arbitrage config hot-updated: _{attr_name}={updates[cfg_key]}")

    def apply_param_update(self, params: Dict[str, Any]):
        applied = []
        for key, value in params.items():
            if key in self.config["strategies"].get("arbitrage", {}):
                self.config["strategies"]["arbitrage"][key] = value
                attr_name = f"_{key}"
                if hasattr(self, attr_name):
                    setattr(self, attr_name, value)
                applied.append(key)
        if applied:
            logger.info(f"Arbitrage strategy params hot-updated: {applied}")
        return applied

    # ============================================================
    # 资金管理
    # ============================================================

    def _dynamic_min_opportunity_score(self) -> float:
        """自适应机会分数阈值：连续亏损/风险熔断时上浮，收紧开仓。"""
        score = self._min_opportunity_score
        if not self._adaptive_params or self._adaptive_controller is None:
            return score
        try:
            status = self._adaptive_controller.get_risk_budget_status()
            if status.get("streak_lock_active"):
                score += self._risk_lock_quality_boost
        except Exception as e:
            # fail-closed: 风险预算状态查询失败时保守上浮阈值（收紧开仓），而非放行
            logger.warning(f"[arbitrage] 风险预算状态查询失败，保守上浮机会分数阈值: {e}")
            score += self._risk_lock_quality_boost
        return score

    def _record_filter(self, symbol: str, reason: str):
        """记录一次过滤/拒绝原因（本地计数 + MetricsPipeline 埋点）。"""
        self._filter_stats[reason] = self._filter_stats.get(reason, 0) + 1
        try:
            self._increment_metric("arbitrage_filter_total", 1.0,
                                   {"reason": reason, "symbol": symbol})
        except Exception:
            pass
        logger.debug(f"Arbitrage filter: {symbol} {reason}")

    def _get_allocation(self) -> float:
        if self._adaptive_controller:
            try:
                return self._adaptive_controller.get_allocation("arbitrage")
            except Exception as e:
                # fail-closed: 资金分配查询失败时返回 0，拒绝开仓，避免风险收缩失效
                logger.warning(f"[arbitrage] 资金分配查询失败，返回 0（fail-closed）: {e}")
                return 0.0
        return self.config["trading"].get("arbitrage_allocation", 0.15)

    def _get_effective_capital(self) -> float:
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
                        eq = self._safe_float(detail.get("eq"), 0.0)
                        if eq > 0:
                            self._capital_cache_value = eq
                            self._capital_cache_ts = now
                            return eq
                total_eq = self._safe_float(account_info.get("totalEq"), 0.0)
                if total_eq > 0:
                    self._capital_cache_value = total_eq
                    self._capital_cache_ts = now
                    return total_eq
        except Exception as e:
            logger.warning(f"[arbitrage] get_account_info failed: {e}")
        logger.warning("[arbitrage] 账户权益查询失败，返回 0（fail-closed）")
        return 0.0
