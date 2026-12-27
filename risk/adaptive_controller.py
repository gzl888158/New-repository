"""
自主监控与资金自适应系统（强化版）
- 账户健康监控
- 策略性能分析
- 动态资金分配（多因子决策）
- 自动参数调优
- 异常告警
- 市场状态感知（与 MarketRegimeEngine 集成）
- 置信度衰减机制
- 风险预算动态绑定
"""
import asyncio
import json
import math
import os
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import numpy as np
from loguru import logger

from kernel.capital_utilization_engine import (
    CapitalUtilizationEngine,
    UtilizationReport,
)
from risk._adaptive_risk_budget import AdaptiveRiskBudgetMixin
from risk._adaptive_health_monitor import AdaptiveHealthMonitorMixin
from risk._adaptive_sizing import AdaptiveSizingMixin
from risk._adaptive_signal_relaxation import AdaptiveSignalRelaxationMixin
from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin
from risk._adaptive_tuning_closed_loop import AdaptiveTuningClosedLoopMixin
from kernel.strategy_switch_matrix import (
    EMERGENCY_REGIMES,
    EXTENDED_SWITCH_STRATEGIES,
    canonical_regime,
    regime_fit,
)
from kernel.regime_adaptation import (
    blend_regime_fit,
    regime_info_trusted,
    resolve_regime_confidence_gate,
    trend_phase_strategy_factor,
)
from kernel.regime_performance_feedback import (
    get_regime_performance_multiplier,
    resolve_feedback_stats,
)

class AdaptiveController(AdaptiveRiskBudgetMixin, AdaptiveOrphanPositionMixin, AdaptiveCapitalUtilizationMixin, AdaptiveSignalRelaxationMixin, AdaptiveSizingMixin, AdaptiveHealthMonitorMixin, AdaptiveTuningClosedLoopMixin):
    """自适应控制器：监控 + 分析 + 调优一体化（强化版）

    mixin 分解：风险预算系统见 risk/_adaptive_risk_budget.py
    """

    def __init__(self, config: Dict[str, Any], okx_client, sqlite_storage,
                 trade_journal, profit_optimizer, account_manager=None, equity_monitor=None):
        self.config = config
        self.okx_client = okx_client
        self.sqlite_storage = sqlite_storage
        self.trade_journal = trade_journal
        self.profit_optimizer = profit_optimizer
        self.account_manager = account_manager
        self._equity_monitor = equity_monitor
        # 后台监控/自适应 task 引用（防止 create_task 结果被 GC，支持
        self._adaptive_tp_sl_engine = None
        self._adaptive_position_sizer = None
        self._intelligent_agent = None
        self._orphan_close_orders: Dict[str, str] = {}

        # ── 企业级资金管理引擎：可部署性感知分配 + 资金流动加速 ──
        cm_cfg = config.get("capital_management", {})
        dep_cfg = cm_cfg.get("deployability", {})
        self._deployability_enabled = bool(dep_cfg.get("enabled", True))
        self._deployability_exited_factor = float(dep_cfg.get("exited_factor", 0.0))
        self._deployability_paused_factor = float(dep_cfg.get("paused_factor", 0.15))
        self._deployability_blacklist_pair_penalty = float(dep_cfg.get("blacklist_pair_penalty", 0.12))
        self._deployability_max_blacklist_penalty = float(dep_cfg.get("max_blacklist_penalty", 0.7))
        self._idle_cash_min_deployability = float(cm_cfg.get("idle_cash_min_deployability", 0.3))
        # 平滑权重：新分配占比越高，低效→高效策略资金转移越快
        self._allocation_smoothing_new_weight = float(cm_cfg.get("smoothing_new_weight", 0.7))  # R45: 0.5→0.7 加速收敛

        self._health_check_interval = 60
        self._rebalance_interval = int(cm_cfg.get("rebalance_interval", 600))  # R46: 1800→600s（30min→10min）
        self._optimization_interval = 7200
        self._utilization_check_interval = 30  # R58: 120→30s（快速检测闲置资金并重新分配）

        self._health_status: Dict[str, Any] = {
            "account": "unknown",
            "strategies": {},
            "system": "unknown",
            "last_check": None
        }

        self._dynamic_allocations: Dict[str, float] = {}
        self._allocation_history: List[Dict[str, Any]] = []

        self._adaptive_params: Dict[str, Dict[str, Any]] = {}

        self._alert_cooldown: Dict[str, datetime] = {}

        self._performance_window_hours = 24

        trading_cfg = config.get("trading", {})
        strategies_cfg = config.get("strategies", {})
        # 动态构建基础分配：优先 trading.{name}_allocation，兜底 strategies.{name}.capital_allocation
        self._base_allocations: Dict[str, float] = {}
        for sname in strategies_cfg.keys():
            # 过滤空字符串和无效策略名
            if not sname or not sname.strip():
                continue
            # R33: 跳过禁用策略，将其分配比例重分配给启用策略
            # 支持 enabled: true 或 enabled: auto 模式
            enabled_val = strategies_cfg.get(sname, {}).get("enabled", False)
            if enabled_val is False or enabled_val == "false":
                continue
            base = trading_cfg.get(f"{sname}_allocation")
            if base is None:
                base = strategies_cfg.get(sname, {}).get("capital_allocation", 0.1)
            try:
                self._base_allocations[sname] = max(0.0, float(base))
            except (TypeError, ValueError):
                self._base_allocations[sname] = 0.1
        # 兜底：config 中无 strategies 段时使用已知策略名
        if not self._base_allocations:
            self._base_allocations = {
                "grid": 0.12, "trend": 0.25, "scalping": 0.28, "arbitrage": 0.13,
                "spot_grid": 0.12, "spot_martingale": 0.10,
            }
        # R33: 归一化 — 禁用策略的分配比例按比例分配给启用策略，总和=1.0
        total_alloc = sum(self._base_allocations.values())
        if total_alloc > 0:
            for sname in self._base_allocations:
                self._base_allocations[sname] /= total_alloc
        self._dynamic_allocations = dict(self._base_allocations)
        # r284: 动态权重与 AGI 目标跨重启持久化（默认关闭，由 config 显式启用）
        alloc_state_cfg = cm_cfg.get("allocation_state", {}) or {}
        if not isinstance(alloc_state_cfg, dict):
            alloc_state_cfg = {}
        self._dynamic_allocation_persist_enabled = bool(
            alloc_state_cfg.get("enabled", False))
        self._dynamic_allocation_state_path = str(
            alloc_state_cfg.get(
                "state_path", os.path.join("data", "adaptive_dynamic_allocations.json")))
        self._dynamic_allocation_state_ttl_seconds = float(
            alloc_state_cfg.get("ttl_seconds", 86400.0) or 0.0)
        self._agi_allocation_targets: Dict[str, Dict[str, Any]] = {}
        if self._dynamic_allocation_persist_enabled:
            self._load_dynamic_allocations_state()

        self._pnl_verification_log: List[Dict[str, Any]] = []

        self._equity_history: List[Dict[str, Any]] = []
        self._last_equity_check: Optional[datetime] = None

        self._factor_log: List[Dict[str, Any]] = []

        self._sizing_log: List[Dict[str, Any]] = []

        self._capital_utilization: Dict[str, Any] = {
            "total_used": 0.0,
            "total_available": 0.0,
            "utilization_rate": 0.0,
            "by_strategy": {},
            "history": []
        }
        self._target_utilization = config.get("trading", {}).get("target_utilization", 0.85)
        self._min_utilization = config.get("trading", {}).get("min_utilization", 0.5)
        self._utilization_adjustment_factor = 0.1
        self._start_time = datetime.now()
        # asyncio task 生命周期：保存引用、幂等启停
        self._tasks: list = []
        self._started = False
        self._stopped = False
        self._warmup_minutes = 10  # R40: 30→10min，缩短冷启动资本闲置期
        self._warmup_minutes_with_positions = 5  # R40: 10→5min

        # P28: 初始化时检测已有持仓，自动缩短预热期
        self._detect_existing_positions_for_warmup()

        self._idle_cash_allocation_enabled = config.get("trading", {}).get("idle_cash_allocation", True)
        self._idle_cash_strategy_priority = ["grid", "oscillation_harvest", "donchian", "sniper"]
        self._idle_cash_position_boost = 1.0
        self._strategy_optimizer = None
        self._strategy_manager = None  # 由 Scheduler 注入，作为策略名称单一事实来源
        self._signal_rejection_snapshot_provider = None
        adaptive_cfg = config.get("adaptive_strategy", {}) or {}
        self._regime_confidence_gate = resolve_regime_confidence_gate(adaptive_cfg)
        self._signal_relaxation_min_samples = max(1, int(adaptive_cfg.get("signal_relaxation_min_samples", 3) or 3))

        # ── 企业级自适应资金利用率引擎 ──
        self._utilization_engine = CapitalUtilizationEngine(config)
        self._utilization_engine.set_equity_monitor(equity_monitor)
        # 最近一次利用率报告（供外部获取）
        self._latest_utilization_report: Optional[UtilizationReport] = None
        # r172：本轮挂单归属快照 + 最近一次保证金拆分（对账/双口径落盘用）
        self._pending_margin_split = None
        self._last_margin_split = None

        # 保存策略初始信号质量阈值，用于 auto-tune 回调参考
        self._initial_signal_quality = {}
        for sname, scfg in config.get("strategies", {}).items():
            self._initial_signal_quality[sname] = scfg.get("min_signal_quality", 0.30)

        # 分策略信号质量 floor：放松机制不得低于此值（防止阈值被下调漂移）
        self._signal_quality_floor = {
            "grid": 0.35,
            "trend": 0.30,
            "scalping": 0.15,
            "arbitrage": 0.10,
        }

        # 加载锁定参数列表：locked_params 中的参数不会被自动调优覆盖
        self._locked_params: Dict[str, set] = {}
        for sname, scfg in config.get("strategies", {}).items():
            if isinstance(scfg, dict):
                locked = scfg.get("locked_params", [])
                self._locked_params[sname] = set(locked) if locked else set()
        if self._locked_params:
            logger.info(f"Loaded locked params: { {k: list(v) for k, v in self._locked_params.items() if v} }")

        # 风险预算系统 —— 从 config.yaml risk_budget 段初始化
        risk_budget_cfg = config.get("risk_budget", {})
        self._risk_budget_enabled = risk_budget_cfg.get("enabled", True)
        self._risk_budget_state_path = str(
            risk_budget_cfg.get("state_path", os.path.join("data", "risk_budget_state.json"))
        )
        self._daily_risk_budget_pct = risk_budget_cfg.get("daily_risk_budget_pct", 0.03)
        self._hourly_max_loss_pct = risk_budget_cfg.get("hourly_max_loss_pct", 0.015)
        self._max_per_trade_risk_pct = risk_budget_cfg.get("max_per_trade_risk_pct", 0.008)
        # 策略级风险预算
        self._risk_budget: Dict[str, float] = {}
        self._strategy_risk_limits: Dict[str, float] = {}
        strategy_budgets = risk_budget_cfg.get("strategy_budgets", {})
        for sname, budget_ratio in strategy_budgets.items():
            self._strategy_risk_limits[sname] = self._risk_budget[sname] = float(budget_ratio)
        for sname in self._base_allocations:
            self._risk_budget.setdefault(sname, 0.2)
            self._strategy_risk_limits.setdefault(sname, 0.2)  # r84: 同步登记，防 strategy_status 漏策略→allocation=0 零成交
        # 风险预算转移配置
        realloc_cfg = risk_budget_cfg.get("reallocation", {})
        self._rb_realloc_enabled = realloc_cfg.get("enabled", True)
        self._rb_realloc_interval = realloc_cfg.get("interval_minutes", 60) * 60
        self._rb_max_shift = realloc_cfg.get("max_shift_ratio", 0.15)
        self._rb_transfer_out_wr = realloc_cfg.get("transfer_out_winrate_threshold", 0.35)
        self._rb_transfer_out_dd = realloc_cfg.get("transfer_out_drawdown_threshold", 0.08)
        self._rb_min_trades_shift = realloc_cfg.get("min_trades_for_shift", 5)
        self._rb_transfer_in_wr = realloc_cfg.get("transfer_in_winrate_threshold", 0.50)
        self._rb_transfer_in_pf = realloc_cfg.get("transfer_in_profit_factor_threshold", 1.2)
        # 集中度限制
        conc_cfg = risk_budget_cfg.get("concentration", {})
        self._max_symbol_risk_pct = conc_cfg.get("max_single_symbol_risk_pct", 0.008)
        self._max_correlated_risk_pct = conc_cfg.get("max_correlated_group_risk_pct", 0.02)
        self._correlation_threshold = conc_cfg.get("high_correlation_threshold", 0.7)
        # 连续亏损熔断
        streak_cfg = risk_budget_cfg.get("loss_streak", {})
        self._max_consecutive_losses = streak_cfg.get("max_consecutive_losses", 5)
        self._streak_reduce_pct = streak_cfg.get("loss_streak_reduce_pct", 0.50)
        self._streak_recovery_wins = streak_cfg.get("recovery_consecutive_wins", 3)
        self._streak_probe_after_seconds = max(
            0.0, float(streak_cfg.get("probe_after_seconds", 1800.0))  # R39: 7200s→1800s（2h→30min）
        )
        self._streak_probe_risk_pct = max(
            0.0, min(0.01, float(streak_cfg.get("probe_max_risk_pct", 0.001)))
        )
        # 运行时风险跟踪
        self._daily_risk_consumed: Dict[str, float] = {}  # 策略 -> 当日已消耗风险(USDT)
        self._hourly_pnl: float = 0.0  # 当前小时盈亏
        self._hour_start: datetime = datetime.now()
        self._last_risk_realloc: datetime = datetime.min
        self._consecutive_loss_count: int = 0
        self._consecutive_win_count: int = 0
        self._streak_lock_active: bool = False  # 熔断锁
        self._streak_lock_started_at: Optional[datetime] = None
        self._symbol_risk_exposure: Dict[str, float] = {}  # 币种 -> 风险敞口
        self._risk_budget_log: List[Dict[str, Any]] = []   # 风险预算操作日志
        self._risk_state_lock = threading.Lock()

        self._dynamic_leverage_enabled = config.get("trading", {}).get("dynamic_leverage", True)
        self._base_leverage = config.get("trading", {}).get("default_leverage", 5)

        self._confidence_decay: Dict[str, float] = {}
        self._confidence_half_life_hours = 24
        self._confidence_min_threshold = 0.1

        self._multi_factor_weights = {
            "performance": 0.40,
            "market_regime": 0.30,
            "risk_budget": 0.15,
            "utilization": 0.15,
        }

        self._restore_risk_budget_state()

        logger.info("AdaptiveController initialized (enhanced)")

    def set_position_manager(self, position_manager):
        """#120：注入 PositionManager，供 P7-4 判「策略在管 symbol」集合。"""
        self._position_manager = position_manager

    def set_conditional_order_manager(self, manager):
        """r187 B：注入 ConditionalOrderManager——孤儿保护性止损经 COM 共享锁/在途登记提交与认领。"""
        self._conditional_order_manager = manager

    def _get_managed_position_symbols(self):
        """#120：返回策略在管的 symbol 集合（PositionManager 中 strategy_name 非空的持仓）。

        拿不到 PositionManager 或异常时返回 None（保持 p7_4_adoption 的「守卫不可用」语义，
        由 plan_unmanaged_adoption 限频告警），不猜、不静默。
        """
        pm = getattr(self, "_position_manager", None)
        if pm is None:
            return None
        try:
            return {p.symbol for p in pm.get_all_positions() if getattr(p, "strategy_name", "")}
        except Exception:
            return None

    def set_regime_engine(self, engine):
        """注入MarketRegimeEngine实例"""
        self._regime_engine = engine
        logger.info("MarketRegimeEngine injected")

    def set_adaptive_tp_sl_engine(self, engine):
        """注入统一自适应止损止盈引擎（供策略/上层获取自适应 SL/TP 参考）"""
        self._adaptive_tp_sl_engine = engine
        logger.info("AdaptiveTpSlEngine injected into AdaptiveController")

    def set_adaptive_position_sizer(self, engine):
        """注入统一自适应仓位引擎（供策略/上层复用统一仓位口径）"""
        self._adaptive_position_sizer = engine
        logger.info("AdaptivePositionSizer injected into AdaptiveController")

    def set_intelligent_agent(self, agent):
        """注入IntelligentTradingAgent，用于可部署性感知分配（信号产出/拒单/黑名单）。"""
        self._intelligent_agent = agent
        logger.info("IntelligentTradingAgent injected into AdaptiveController")

    def compute_adaptive_tp_sl(self, symbol: str, entry_price: float, direction: str, **kwargs) -> dict:
        """基于统一引擎计算自适应止损止盈（策略/上层复用入口）。

        引擎未注入时返回空 dict，调用方应自行回退。
        """
        if self._adaptive_tp_sl_engine is None:
            return {}
        try:
            ctx = self._adaptive_tp_sl_engine.build_context(symbol)
            params = {k: v for k, v in ctx.items() if k != "symbol"}
            params.update(kwargs)
            return self._adaptive_tp_sl_engine.compute(
                symbol=symbol, entry_price=entry_price, direction=direction, **params
            )
        except Exception as e:
            logger.warning(f"compute_adaptive_tp_sl failed for {symbol}: {e}")
            return {}

    def compute_position_size(self, symbol: str, price: float, account_balance: float,
                              strategy_name: str = "grid", **kwargs) -> dict:
        """基于统一仓位引擎计算自适应仓位（策略/上层复用入口）。

        引擎未注入时返回空 dict，调用方应回退到旧路径
        （PositionPlanner / AdaptiveKelly / StrategyRisk）。
        """
        if self._adaptive_position_sizer is None:
            return {}
        try:
            result = self._adaptive_position_sizer.compute(
                symbol=symbol,
                price=price,
                account_balance=account_balance,
                strategy_name=strategy_name,
                **kwargs,
            )
            return result.to_dict()
        except Exception as e:
            logger.warning(f"compute_position_size failed for {symbol}: {e}")
            return {}

    def set_strategy_optimizer(self, optimizer):
        """注入StrategyOptimizer实例，用于热更新策略参数"""
        self._strategy_optimizer = optimizer

    def set_equity_monitor(self, monitor):
        """注入EquityMonitor实例，用于资金变动自适应检测"""
        self._equity_monitor = monitor
        logger.info("EquityMonitor injected into AdaptiveController")

    def set_strategy_manager(self, strategy_manager) -> None:
        """注入 StrategyManager 作为策略名称的单一事实来源。

        注入后，所有策略迭代循环将通过 get_enabled_strategy_names() 获取
        启用的策略列表，避免硬编码遗漏 spot_grid / spot_martingale 等策略。
        """
        self._strategy_manager = strategy_manager
        descriptor_names = set(strategy_manager.get_all_descriptors())
        if not descriptor_names:
            raise RuntimeError("StrategyManager has no registered strategy descriptors")

        removed = set(self._base_allocations) - descriptor_names
        eligible = {
            name: weight
            for name, weight in self._base_allocations.items()
            if name in descriptor_names
        }
        total = sum(eligible.values())
        if total <= 0:
            logger.error(
                f"No positive allocation remains. "
                f"_base_allocations={self._base_allocations}, "
                f"descriptor_names={sorted(descriptor_names)}, "
                f"eligible={eligible}"
            )
            raise RuntimeError("No positive allocation remains for registered strategies")

        if removed:
            logger.warning( "Excluded non-strategy config entries from capital allocation: " f"{sorted(removed)}"
            )
        self._base_allocations = {
            name: weight / total for name, weight in eligible.items()
        }
        self._dynamic_allocations = dict(self._base_allocations)
        # r284: 注入 StrategyManager 过滤后，恢复上次持久化的动态权重与 AGI 目标
        if getattr(self, "_dynamic_allocation_persist_enabled", False):
            self._load_dynamic_allocations_state()
        logger.info(
            f"StrategyManager injected into AdaptiveController "
            f"({len(strategy_manager.get_enabled_strategy_names()) if strategy_manager else 0} enabled)"
        )

    def _load_dynamic_allocations_state(self) -> bool:
        """r284: 从 JSON 恢复 _dynamic_allocations 与未过期 AGI 目标（fail-open 回退 base）。"""
        if not getattr(self, "_dynamic_allocation_persist_enabled", False):
            return False
        path = getattr(self, "_dynamic_allocation_state_path", "")
        if not path or not os.path.exists(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict):
                return False
            weights = payload.get("weights")
            if not isinstance(weights, dict):
                return False
            updated_at = str(payload.get("updated_at") or "")
            ttl = float(getattr(self, "_dynamic_allocation_state_ttl_seconds", 0.0) or 0.0)
            if ttl > 0 and updated_at:
                try:
                    age = datetime.now().timestamp() - datetime.fromisoformat(updated_at).timestamp()
                except (TypeError, ValueError):
                    age = 0.0
                if age > ttl:
                    logger.info(
                        f"[AllocationPersist] ignore expired state (age={age:.0f}s > ttl={ttl:.0f}s)")
                    return False
            # r284 修正：以 _base_allocations（已由 StrategyManager 过滤）为准，
            # 不再用 _is_strategy_enabled 过滤——auto 模式策略（如 grid）启动早期
            # intelligent_agent 尚未注入会被误判为未启用而丢弃权重
            enabled_names = list(self._base_allocations.keys())
            if not enabled_names:
                return False
            if any(name not in weights for name in enabled_names):
                logger.debug("[AllocationPersist] ignore state: strategy set mismatch")
                return False
            loaded: Dict[str, float] = {}
            for name in enabled_names:
                val = float(weights.get(name, 0.0))
                if not math.isfinite(val):
                    return False
                loaded[name] = max(0.0, val)
            total = sum(loaded.values())
            if total <= 0:
                return False
            new_alloc = {name: 0.0 for name in self._dynamic_allocations}
            for name in enabled_names:
                new_alloc[name] = loaded[name] / total
            self._dynamic_allocations = new_alloc
            targets = payload.get("agi_targets")
            if isinstance(targets, dict):
                now_ts = datetime.now().timestamp()
                restored: Dict[str, Dict[str, Any]] = {}
                for sname, rec in targets.items():
                    if not isinstance(rec, dict):
                        continue
                    expires = float(rec.get("expires_ts", 0.0) or 0.0)
                    if expires <= now_ts:
                        continue
                    target = float(rec.get("target", 0.0) or 0.0)
                    if not math.isfinite(target):
                        continue
                    restored[str(sname)] = {
                        "target": max(0.0, min(1.0, target)),
                        "set_ts": float(rec.get("set_ts", now_ts) or now_ts),
                        "expires_ts": expires,
                        "source": str(rec.get("source") or "agi_reallocate"),
                    }
                if restored:
                    self._agi_allocation_targets = restored
            logger.info(
                "[AllocationPersist] restored dynamic allocations from "
                f"{path}: "
                f"{ {k: round(v, 4) for k, v in self._dynamic_allocations.items() if v > 0} }"
            )
            return True
        except Exception as e:
            logger.warning(f"[AllocationPersist] load failed (fail-open to base): {e}")
            return False

    def _persist_dynamic_allocations(self) -> None:
        """r284: 原子持久化 _dynamic_allocations 与未过期 AGI 目标权重。"""
        if not getattr(self, "_dynamic_allocation_persist_enabled", False):
            return
        path = getattr(self, "_dynamic_allocation_state_path", "")
        if not path:
            return
        try:
            enabled_names = [
                s for s in self._base_allocations if s in self._dynamic_allocations
            ]
            weights: Dict[str, float] = {}
            for name in enabled_names:
                val = float(self._dynamic_allocations.get(name, 0.0))
                if math.isfinite(val) and val >= 0:
                    weights[name] = round(val, 8)
            if not weights:
                return
            targets = {}
            getter = getattr(self, "get_agi_allocation_targets", None)
            if callable(getter):
                targets = getter()
            payload = {
                "version": 1,
                "updated_at": datetime.now().isoformat(),
                "weights": weights,
                "enabled": sorted(enabled_names),
                "agi_targets": targets,
            }
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp_path = path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception as e:
            logger.debug(f"[AllocationPersist] save failed: {e}")

    def _get_enabled_strategy_names(self):
        """返回当前启用的策略名称列表（单一事实来源）。

        优先使用 StrategyManager.get_enabled_strategy_names()；
        未注入时回退到从 config 直接读取（与 StrategyManager 同口径）。

        P2-fix-2026-10-12: auto 模式策略需通过 _is_strategy_enabled 运行时判定，
        不能简单按 config truthy 过滤。auto 策略当 _strategy_active=False 时
        不在启用列表中，避免被调度执行。
        """
        if self._strategy_manager is not None:
            try:
                return list(self._strategy_manager.get_enabled_strategy_names())
            except Exception as e:
                logger.debug(f"StrategyManager.get_enabled_strategy_names failed: {e}")
        strategies_cfg = self.config.get("strategies", {})
        # auto 模式策略通过 _is_strategy_enabled 运行时判定
        return [
            name for name, cfg in strategies_cfg.items()
            if self._is_strategy_enabled(name)
        ]

    async def start(self):
        """启动所有监控和自适应循环（幂等）"""
        if self._started:
            return
        self._started = True
        self._stopped = False
        # 保存 task 引用，避免被 GC 回收/泄漏；后续 stop 可统一 cancel
        self._tasks = [
            asyncio.create_task(self._health_monitor_loop()),
            asyncio.create_task(self._rebalance_loop()),
            asyncio.create_task(self._optimization_loop()),
            asyncio.create_task(self._pnl_verification_loop()),
            asyncio.create_task(self._capital_utilization_loop()),
        ]
        # 启动企业级资金利用率引擎（加载状态 + 持久化循环）
        await self._utilization_engine.start()
        logger.info("AdaptiveController started")

    async def stop(self):
        """停止所有监控和自适应循环（幂等优雅关闭）"""
        if self._stopped:
            return
        self._stopped = True
        self._started = False
        tasks = self._tasks
        self._tasks = []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._utilization_engine.stop()
        logger.info("AdaptiveController stopped")

    # ===================== 资金自适应 =====================

    async def _rebalance_loop(self):
        """资金再平衡循环（含风险预算转移）"""
        while True:
            try:
                await self._enhanced_rebalance_allocations()
                # 风险预算转移：从表现差的策略转出预算
                await self._reallocate_risk_budgets()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Rebalance loop error: {e}")
            await asyncio.sleep(self._rebalance_interval)

    async def _rebalance_allocations(self):
        """基于多因子决策动态调整资金分配（强化版）
        
        已废弃：当前使用 _enhanced_rebalance_allocations，此方法保留用于未来AB测试
        """
        strategy_perf = self._analyze_strategy_performance()

        if not strategy_perf:
            return

        performance_scores = self._calculate_performance_scores(strategy_perf)

        regime_scores = self._calculate_regime_scores()

        risk_scores = self._calculate_risk_scores(strategy_perf)

        utilization_scores = self._calculate_utilization_scores()

        composite_scores = self._calculate_composite_scores(
            performance_scores, regime_scores, risk_scores, utilization_scores
        )

        self._update_confidence_decay(composite_scores)

        new_allocations = self._compute_final_allocations(composite_scores)

        old_alloc = dict(self._dynamic_allocations)
        self._dynamic_allocations = new_allocations

        if old_alloc != new_allocations:
            logger.info(f"Allocation rebalanced (multi-factor): {old_alloc} -> {new_allocations}")
            self._allocation_history.append({
                "timestamp": datetime.now().isoformat(),
                "old": old_alloc,
                "new": new_allocations,
                "reason": "multi_factor_decision",
                "factor_scores": {
                    "performance": performance_scores,
                    "regime": regime_scores,
                    "risk": risk_scores,
                    "utilization": utilization_scores,
                    "composite": composite_scores,
                }
            })

    def _calculate_performance_scores(self, strategy_perf: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
        """计算性能因子得分（0-1），融入夏普/卡尔玛/索提诺比率"""
        scores = {}

        for strategy, perf in strategy_perf.items():
            if perf["total_trades"] < 3:
                scores[strategy] = self._base_allocations.get(strategy, 0.25)
            else:
                win_rate = perf.get("win_rate", 0.5)
                profit_factor = perf.get("profit_factor", 1.0)
                avg_pnl = perf.get("avg_pnl", 0)
                max_drawdown = perf.get("max_drawdown", 0)
                sharpe = perf.get("sharpe_ratio", 0)
                calmar = perf.get("calmar_ratio", 0)
                sortino = perf.get("sortino_ratio", 0)

                # 夏普得分：0附近=0.5，正值加、负值减 (限[-5, 5]区间)
                sharpe_score = 0.5 + max(-0.5, min(0.5, sharpe * 0.1))
                # 卡尔玛得分：>0为优秀
                calmar_score = 0.5 + max(-0.5, min(0.5, calmar * 0.05))
                # 索提诺得分：同理
                sortino_score = 0.5 + max(-0.5, min(0.5, sortino * 0.1))

                score = (
                    win_rate * 0.20 +
                    min(profit_factor, 3.0) / 3.0 * 0.15 +
                    (1 if avg_pnl > 0 else 0.3) * 0.15 +
                    min(perf["total_trades"] / 20, 1.0) * 0.10 +
                    max(0, 1 - max_drawdown * 5) * 0.10 +
                    sharpe_score * 0.10 +
                    calmar_score * 0.10 +
                    sortino_score * 0.10
                )
                scores[strategy] = max(0.1, min(1.0, score))

        return scores

    def _calculate_regime_scores(self) -> Dict[str, float]:
        """计算市场状态因子得分（基于 MarketRegimeEngine）"""
        scores = {s: 0.5 for s in self._base_allocations}

        if self._regime_engine:
            adjustment = self._regime_engine.get_position_adjustment()
            for strategy in self._base_allocations:
                strat_adjust = adjustment.get(strategy, adjustment.get("overall", 1.0))
                scores[strategy] = min(1.0, max(0.1, strat_adjust))

            # 趋势/震荡 regime 下的方向性倾斜：趋势跟随类（trend/arbitrage）与
            # 均值回归类（grid/scalping）在相反 regime 中调低权重，使资金向当前
            # regime 下更易开仓的策略集中，提升小账户资金利用率（配合 RegimeGate 顺趋势放行）。
            ro: Dict[str, Any] = {}
            regime_str = ""
            try:
                ro = self._regime_engine.get_regime() or {}
                regime_str = str(ro.get("regime", "") or "").lower()
            except Exception:
                ro, regime_str = {}, ""
            canon = canonical_regime(regime_str) if regime_str else "unknown"
            gate = float(getattr(self, "_regime_confidence_gate", 0.5) or 0.5)
            # r273: 低置信/过期 regime 不做方向倾斜与 fit 混合（保持引擎 adjustment 原值）
            if not regime_info_trusted(ro, gate):
                return scores

            if canon in ("trend_bullish", "trend_bearish"):
                for s in ("trend", "arbitrage"):
                    if s in scores:
                        scores[s] = min(1.0, scores[s] + 0.2)
                for s in ("grid", "scalping"):
                    if s in scores:
                        scores[s] = max(0.1, scores[s] - 0.2)
            elif canon == "range_bound":
                for s in ("grid", "scalping"):
                    if s in scores:
                        scores[s] = min(1.0, scores[s] + 0.2)
                for s in ("trend", "arbitrage"):
                    if s in scores:
                        scores[s] = max(0.1, scores[s] - 0.2)
            # r267: 新策略按统一适配矩阵倾斜（旧策略保持原口径，不重复叠加）
            # r268: emergency/unknown 不得用 regime_fit 覆盖引擎已收缩的仓位因子
            # r273: 按 regime 置信度在引擎 adjustment 与 regime_fit 间插值（缺失 confidence 保持纯 fit）
            if canon not in ("", "unknown") and canon not in EMERGENCY_REGIMES:
                conf = ro.get("confidence")
                for s in EXTENDED_SWITCH_STRATEGIES:
                    if s in scores:
                        scores[s] = max(0.1, min(1.0, blend_regime_fit(
                            scores[s], regime_fit(s, canon), conf, gate)))
            # r274: 趋势阶段（加速/衰竭）+ regime 条件历史胜率反馈
            phase = ro.get("trend_phase")
            if phase:
                for s in list(scores):
                    factor = trend_phase_strategy_factor(s, phase, canon)
                    if factor != 1.0:
                        scores[s] = max(0.1, min(1.0, scores[s] * factor))
            return self._apply_regime_performance_feedback(scores, canon)

        return scores

    def _apply_regime_performance_feedback(self, scores: Dict[str, float], canon: str) -> Dict[str, float]:
        """r274: multiply scores by bounded regime-conditional win-rate multiplier."""
        if canon in ("", "unknown") or canon in EMERGENCY_REGIMES:
            return scores
        cfg = (getattr(self, "config", None) or {}).get("adaptive_strategy", {}) or {}
        if not isinstance(cfg, dict) or not cfg.get("regime_performance_feedback_enabled", False):
            return scores
        provider = getattr(self, "_regime_performance_provider", None)
        try:
            stats = resolve_feedback_stats(provider, cfg)
        except Exception:
            return scores
        for s in list(scores):
            mult = get_regime_performance_multiplier(stats, s, canon)
            if mult != 1.0:
                scores[s] = max(0.1, min(1.0, scores[s] * mult))
        return scores

    def _calculate_risk_scores(self, strategy_perf: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
        """计算风险预算因子得分（0-1）
        
        基于已消耗风险预算 vs 分配预算的比率：
        - 已消耗少 → 高分（风险空间充足）
        - 已消耗多 → 低分（风险空间不足，需要收紧）
        """
        scores = {}
        if not self._risk_budget_enabled:
            return {s: 0.5 for s in strategy_perf}

        # 获取当前权益作为计算基准
        total_equity = self._capital_utilization.get("total_equity", 0)
        try:
            total_equity = float(total_equity) if total_equity is not None else 0.0
        except (TypeError, ValueError):
            total_equity = 0.0
        if not np.isfinite(total_equity) or total_equity <= 0:
            fallback = self.config.get("trading", {}).get("total_capital", 559.29)
            try:
                total_equity = float(fallback) if fallback is not None else 0.0
            except (TypeError, ValueError):
                total_equity = 0.0
            if not np.isfinite(total_equity):
                total_equity = 0.0

        for strategy in strategy_perf:
            budget_ratio = self._strategy_risk_limits.get(strategy, 0.2)
            # 该策略当日预算上限(USDT)
            daily_budget_usdt = total_equity * self._daily_risk_budget_pct * budget_ratio
            consumed = self._daily_risk_consumed.get(strategy, 0)
            # 已用比例
            used_ratio = abs(consumed) / daily_budget_usdt if daily_budget_usdt > 0 else 0
            # 剩余空间大→高分, 已耗尽→低分
            score = max(0.1, 1.0 - used_ratio)

            # 额外惩罚：如果该策略正在亏损且已消耗超过60%
            if strategy_perf.get(strategy, {}).get("total_pnl", 0) < 0 and used_ratio > 0.6:
                score *= 0.7

            scores[strategy] = score

        return scores

    def _calculate_utilization_scores(self) -> Dict[str, float]:
        """计算资金利用率因子得分（0-1）"""
        scores = {s: 0.5 for s in self._base_allocations}

        utilization = self._capital_utilization.get("utilization_rate", 0)
        strategy_usage = self._capital_utilization.get("by_strategy", {})

        for strategy in self._base_allocations:
            strat_usage = strategy_usage.get(strategy, 0)
            alloc = self._dynamic_allocations.get(strategy, 0)

            if alloc > 0:
                actual_ratio = strat_usage / (utilization + 0.01) if utilization > 0 else 0
                target_ratio = alloc

                if actual_ratio < target_ratio * 0.5:
                    scores[strategy] = 0.8
                elif actual_ratio > target_ratio * 1.5:
                    scores[strategy] = 0.4
                else:
                    scores[strategy] = 0.6

        return scores

    def _calculate_composite_scores(self, performance: Dict[str, float],
                                    regime: Dict[str, float], risk: Dict[str, float],
                                    utilization: Dict[str, float]) -> Dict[str, float]:
        """计算多因子综合得分"""
        scores = {}

        for strategy in self._base_allocations:
            perf_score = performance.get(strategy, 0.5)
            regime_score = regime.get(strategy, 0.5)
            risk_score = risk.get(strategy, 0.5)
            util_score = utilization.get(strategy, 0.5)

            confidence = self._confidence_decay.get(strategy, 1.0)

            composite = (
                perf_score * self._multi_factor_weights["performance"] +
                regime_score * self._multi_factor_weights["market_regime"] +
                risk_score * self._multi_factor_weights["risk_budget"] +
                util_score * self._multi_factor_weights["utilization"]
            ) * confidence

            scores[strategy] = max(0.1, min(1.0, composite))

        return scores

    def _update_confidence_decay(self, scores: Dict[str, float]):
        """更新置信度衰减（基于时间和表现）"""
        datetime.now()

        for strategy in self._base_allocations:
            score = scores[strategy]

            if strategy not in self._confidence_decay:
                self._confidence_decay[strategy] = 1.0

            if score > 0.7:
                self._confidence_decay[strategy] = min(1.0, self._confidence_decay[strategy] + 0.05)
            elif score < 0.3:
                self._confidence_decay[strategy] = max(self._confidence_min_threshold,
                                                       self._confidence_decay[strategy] * 0.9)
            else:
                half_life_seconds = self._confidence_half_life_hours * 3600
                decay_factor = np.exp(-np.log(2) / half_life_seconds * 3600)
                self._confidence_decay[strategy] = max(self._confidence_min_threshold,
                                                       self._confidence_decay[strategy] * decay_factor)

    def _compute_final_allocations(self, composite_scores: Dict[str, float]) -> Dict[str, float]:
        """计算最终资金分配"""
        new_allocations = {}

        for strategy, score in composite_scores.items():
            base = self._base_allocations.get(strategy, 0.25)
            scores_sum = sum(composite_scores.values())

            if scores_sum > 0:
                perf_ratio = score / scores_sum
            else:
                perf_ratio = base

            new_allocations[strategy] = base * 0.6 + perf_ratio * 0.4

        total_new = sum(new_allocations.values())
        if total_new > 0:
            for s in new_allocations:
                new_allocations[s] = new_allocations[s] / total_new

        for strategy in new_allocations:
            old = self._dynamic_allocations.get(strategy, 0.25)
            new = new_allocations[strategy]
            # R1: 下限 0.05，防止 old=0 时 max_change=0 导致策略永远无法从零爬升
            max_change = max(old * 0.15, 0.05)
            if abs(new - old) > max_change:
                if new > old:
                    new_allocations[strategy] = old + max_change
                else:
                    new_allocations[strategy] = old - max_change

        total_final = sum(new_allocations.values())
        if total_final > 0:
            for s in new_allocations:
                new_allocations[s] = new_allocations[s] / total_final

        return new_allocations

    def _analyze_strategy_performance(self, days: int = 3) -> Dict[str, Dict[str, Any]]:
        """分析各策略表现（强化版：增加最大回撤+夏普/卡尔玛/索提诺比率）
        
        Args:
            days: 仅分析最近N天的交易数据，避免陈旧数据误导auto-tune
        """
        performances = {}
        cutoff = datetime.now() - timedelta(days=days)
        total_equity = self._capital_utilization.get("total_equity", 0)
        try:
            total_equity = float(total_equity or 0)
        except (TypeError, ValueError):
            total_equity = 0.0
        if not math.isfinite(total_equity) or total_equity <= 0:
            try:
                total_equity = float(
                    self.config.get("trading", {}).get("total_capital", 1.0) or 1.0
                )
            except (TypeError, ValueError):
                total_equity = 1.0
            if not math.isfinite(total_equity) or total_equity <= 0:
                total_equity = 1.0

        for strategy_name in self._get_enabled_strategy_names():
            records = self.sqlite_storage.get_trade_records(
                strategy_name=strategy_name, limit=200
            )

            closed = [r for r in records if r.get("status") == "closed"]

            # P6-1: 时间过滤 - 仅使用最近N天的交易数据
            recent_closed = []
            for r in closed:
                close_time = r.get("close_time") or r.get("exit_time")
                if close_time:
                    if isinstance(close_time, str):
                        try:
                            close_time = datetime.fromisoformat(close_time)
                        except (ValueError, TypeError):
                            close_time = None
                    if close_time and close_time >= cutoff:
                        recent_closed.append(r)
                else:
                    # 无close_time的记录保守处理：跳过
                    pass

            if not recent_closed:
                performances[strategy_name] = {
                    "total_trades": 0,
                    "win_rate": 0.5,
                    "profit_factor": 1.0,
                    "total_pnl": 0,
                    "avg_pnl": 0,
                    "avg_win": 0,
                    "avg_loss": 1,
                    "max_drawdown": 0.0,
                    "sharpe_ratio": 0.0,
                    "calmar_ratio": 0.0,
                    "sortino_ratio": 0.0,
                    "stale": True,  # P6-1: 标记数据陈旧，禁止auto-tune
                }
                continue

            # 使用过滤后的recent_closed替换原closed
            closed = recent_closed
            # 归一化 pnl：数据库记录 pnl 可能为 None（未平仓即写入/历史脏数据），
            # 统一按 0.0 处理，避免 `None > 0` 等比较抛 TypeError（fail-safe）
            for r in closed:
                if r.get("pnl") is None:
                    r["pnl"] = 0.0
            wins = [r for r in closed if r.get("pnl", 0) > 0]
            losses = [r for r in closed if r.get("pnl", 0) < 0]

            total_pnl = sum(r.get("pnl", 0) for r in closed)
            win_rate = len(wins) / len(closed) if closed else 0.5

            avg_win = np.mean([r["pnl"] for r in wins]) if wins else 0
            avg_loss = abs(np.mean([r["pnl"] for r in losses])) if losses else 1
            profit_factor = avg_win / avg_loss if avg_loss > 0 else 1.0

            strategy_weight = self._dynamic_allocations.get(strategy_name, 0.0)
            try:
                strategy_weight = float(strategy_weight or 0)
            except (TypeError, ValueError):
                strategy_weight = 0.0
            if not math.isfinite(strategy_weight) or strategy_weight <= 0:
                try:
                    strategy_weight = float(
                        self._base_allocations.get(strategy_name, 0.0) or 0.0
                    )
                except (TypeError, ValueError):
                    strategy_weight = 0.0
            capital_base = total_equity * strategy_weight
            if capital_base <= 0:
                capital_base = total_equity
            max_drawdown = self._calculate_max_drawdown(closed, capital_base)

            # === P1: 夏普/卡尔玛/索提诺比率 ===
            pnl_list = [r.get("pnl", 0) for r in closed]
            sharpe = 0.0
            calmar = 0.0
            sortino = 0.0

            if len(pnl_list) >= 3:
                pnl_arr = np.array(pnl_list, dtype=float)
                mean_pnl = float(np.mean(pnl_arr))
                std_pnl = float(np.std(pnl_arr))
                # 年化近似：交易次数开方
                trade_factor = np.sqrt(max(len(pnl_arr), 1))
                if std_pnl > 0:
                    sharpe = mean_pnl / std_pnl * trade_factor
                # 卡尔玛 = 总收益 / 最大回撤
                if max_drawdown > 0:
                    calmar = total_pnl / max_drawdown
                # 索提诺 = 均值 / 下行标准差
                down_pnl = pnl_arr[pnl_arr < 0]
                if len(down_pnl) > 0:
                    down_std = float(np.std(down_pnl))
                    if down_std > 0:
                        sortino = mean_pnl / down_std * trade_factor

            performances[strategy_name] = {
                "total_trades": len(closed),
                "win_rate": win_rate,
                "profit_factor": profit_factor,
                "total_pnl": total_pnl,
                "avg_pnl": total_pnl / len(closed) if closed else 0,
                "avg_win": avg_win,
                "avg_loss": avg_loss,
                "max_drawdown": max_drawdown,
                "sharpe_ratio": sharpe,
                "calmar_ratio": calmar,
                "sortino_ratio": sortino,
            }

        return performances

    def _calculate_max_drawdown(
        self, trades: List[Dict[str, Any]], capital_base: float
    ) -> float:
        """计算最大回撤

        回撤按策略分配资本归一化。累计已实现 PnL 从零起算，不能把 PnL
        峰值当作策略权益，否则小额盈亏会被错误放大为高回撤并冻结策略。
        """
        if not trades:
            return 0.0

        capital_base = float(capital_base)
        if not math.isfinite(capital_base) or capital_base <= 0:
            raise ValueError("capital_base must be a finite positive number")

        equity_curve = []
        running_total = 0.0

        for trade in sorted(trades, key=lambda x: x.get("close_time", "")):
            running_total += (trade.get("pnl") or 0.0)
            equity_curve.append(running_total)

        if not equity_curve:
            return 0.0

        max_equity = equity_curve[0]
        max_dd = 0.0

        for eq in equity_curve:
            max_equity = max(max_equity, eq)
            dd = (max_equity - eq) / capital_base
            max_dd = max(max_dd, dd)

        return max_dd

    def get_allocation(self, strategy_name: str, symbol: str = None) -> float:
        """获取策略动态分配比例（symbol 非空时穿透 per-symbol 可部署性判定）。"""
        base = self._dynamic_allocations.get(
            strategy_name,
            self._base_allocations.get(strategy_name, 0.25)
        )
        if self._strategy_deployability(strategy_name, symbol) <= 0.0:
            return 0.0
        return base

    def get_allocations(self) -> Dict[str, float]:
        """获取全部策略的最终可部署分配（单一聚合读取入口，供 dashboard/下游统一口径）。"""
        return {
            s: self.get_allocation(s)
            for s in self._base_allocations
        }

    def apply_contribution_feedback(self, suggestions: list, blend_factor: float = 0.3) -> Dict[str, float]:
        """将贡献度分析的重分配建议平滑融合进 _dynamic_allocations。

        blend_factor 控制单次调整幅度（0=不调整，1=直接跳到目标），默认 0.3 表示
        每次只向目标移动 30%，避免分析噪声导致分配剧烈震荡。

        Returns:
            调整后的 _dynamic_allocations 快照
        """
        if not suggestions:
            return dict(self._dynamic_allocations)

        old = dict(self._dynamic_allocations)
        for s in suggestions:
            sname = s.get("strategy", "")
            if sname not in self._dynamic_allocations:
                continue
            action = s.get("action", "hold")
            if action == "hold":
                continue
            target = float(s.get("target_allocation", self._dynamic_allocations[sname]))
            current = self._dynamic_allocations[sname]
            new_val = current + blend_factor * (target - current)
            self._dynamic_allocations[sname] = max(0.0, new_val)

        enabled = [s for s in self._dynamic_allocations if self._is_strategy_enabled(s)]
        total = sum(self._dynamic_allocations[s] for s in enabled)
        if total > 0:
            for s in enabled:
                self._dynamic_allocations[s] /= total

        if old != self._dynamic_allocations:
            logger.info(f"Contribution feedback applied: {old} -> {self._dynamic_allocations}")
            self._persist_dynamic_allocations()
        return dict(self._dynamic_allocations)

    def _is_strategy_enabled(self, strategy_name: str, symbol: str = None) -> bool:
        """判断策略是否启用（auto 模式时 symbol 非空查 per-symbol 视图）。"""
        val = self.config.get("strategies", {}).get(strategy_name, {}).get("enabled", True)
        if isinstance(val, bool):
            return val
        if val == "auto":
            return self._auto_strategy_active(strategy_name, symbol)
        return bool(val)  # fail-closed

    def _auto_strategy_active(self, name: str, symbol: str = None) -> bool:
        """auto 模式：查 IntelligentAgent 运行时策略激活状态（symbol 非空时 per-symbol）。"""
        if self._intelligent_agent is None:
            return False
        try:
            active = (self._intelligent_agent.get_active_strategies_for_symbol(symbol)
                      if symbol else self._intelligent_agent.get_active_strategies())
            return bool(active.get(name, False))
        except Exception as e:
            logger.debug(f"_auto_strategy_active({name}, {symbol}) failed: {e}")
            return False

    def _strategy_deployability(self, strategy_name: str, symbol: str = None) -> float:
        """单一决策源：策略可部署性因子 [0, 1]。symbol 非空时穿透 per-symbol 判定。"""
        if not self._deployability_enabled:
            return 1.0
        if not self._is_strategy_enabled(strategy_name, symbol):
            return 0.0
        if self._intelligent_agent is None:
            return 1.0

        # 0. #391 A案：spot_grid 在 config 里硬开（不走 'auto'），步骤 1-3 的 grid 判定
        #    过去打不到它。仅在当前 regime 读数 ∈ BREAKOUT_REGIMES 时归零，退出即自动恢复。
        if strategy_name == "spot_grid" and self._spot_grid_regime_blocked(symbol):
            return 0.0

        # 1. 策略永久退出 → 完全无法开单
        try:
            if self._intelligent_agent.is_strategy_exited(strategy_name):
                return self._deployability_exited_factor
        except Exception as e:
            logger.debug(f"Deployability exit check error for {strategy_name}: {e}")

        # 2. 策略暂停 → 近乎无法开单
        try:
            if self._intelligent_agent.is_strategy_paused(strategy_name):
                return self._deployability_paused_factor
        except Exception as e:
            logger.debug(f"Deployability pause check error for {strategy_name}: {e}")

        # 3. 币种黑名单覆盖：该策略被拉黑的 (symbol, strategy) 对越多，可部署性越低
        try:
            pairs = self._intelligent_agent.get_blacklisted_strategy_pairs()
            n_pairs = sum(1 for (_sym, st) in pairs if st == strategy_name)
            if n_pairs > 0:
                penalty = min(
                    self._deployability_max_blacklist_penalty,
                    n_pairs * self._deployability_blacklist_pair_penalty,
                )
                return max(0.0, 1.0 - penalty)
        except Exception as e:
            logger.debug(f"Deployability blacklist check error for {strategy_name}: {e}")

        return 1.0

    def _spot_grid_regime_blocked(self, symbol: str = None) -> bool:
        """把 agent 的 regime 谓词接到可部署性上；谓词缺失或异常一律按「不拦」降级。

        「不拦」＝保持改动前行为（可部署性由原有 1-3 步决定），不把 #391 的接线
        变成新的 fail-closed 零放行路径。证据行节流 60 s，且刻意不用 `[FUNNEL]` 前缀
        （漏斗计数只由 signal_processor 一个写主产生，否则举证会双计）。
        """
        checker = getattr(self._intelligent_agent, "is_spot_grid_regime_blocked", None)
        if checker is None:
            return False
        try:
            blocked = bool(checker(symbol))
        except Exception as e:
            logger.debug(f"_spot_grid_regime_blocked({symbol}) failed: {e}")
            return False
        if blocked:
            now = datetime.now().timestamp()
            if now - getattr(self, "_spot_grid_block_log_ts", 0.0) >= 60.0:
                self._spot_grid_block_log_ts = now
                logger.info(
                    "[SPOT_GRID_REGIME_BLOCK] strategy=spot_grid gate=regime_gate "
                    f"reason=spot_grid_breakout_regime symbol={symbol or 'any'}"
                )
        return blocked

    # ===================== 自动调优 =====================

    async def _optimization_loop(self):
        """自动参数优化循环"""
        while True:
            try:
                await self._auto_tune_parameters()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Optimization loop error: {e}")
            await asyncio.sleep(self._optimization_interval)

    async def _auto_tune_parameters(self):
        """基于历史表现自动调优策略参数（受 locked_params 约束）
        
        P6-1: 仅使用最近3天的交易数据，陈旧数据不参与调优
        """
        strategy_perf = self._analyze_strategy_performance(days=3)

        # 闭环第一步：结算上一轮调参实验（观察窗结束，恶化即回滚）
        self._evaluate_pending_tunings(strategy_perf)

        for strategy_name, perf in strategy_perf.items():
            # P6-1: 数据陈旧或无近期交易，跳过调优
            if perf.get("stale"):
                logger.debug(f"Auto-tune {strategy_name}: no recent trades (3d), skipping")
                continue

            if perf["total_trades"] < 5:
                logger.debug(f"Auto-tune {strategy_name}: only {perf['total_trades']} recent trades, need >=5, skipping")
                continue

            # 闭环：冷却期内或已有未结算实验时，不叠加新调参
            if self._should_skip_tuning(strategy_name):
                continue

            strategy_cfg = self.config["strategies"].get(strategy_name, {})
            changes = {}
            locked = self._locked_params.get(strategy_name, set())

            # 胜率低于40%，提高信号质量要求
            if perf["win_rate"] < 0.40 and "min_signal_quality" not in locked:
                current_quality = strategy_cfg.get("min_signal_quality", 0.30)
                new_quality = min(0.70, current_quality + 0.05)
                if new_quality > current_quality:
                    changes["min_signal_quality"] = new_quality
                    self._record_tuning(strategy_name, "min_signal_quality", current_quality, new_quality, perf, "low_win_rate")
                    logger.info(f"Auto-tune {strategy_name}: min_signal_quality {current_quality} -> {new_quality} (low win_rate)")

            # 胜率恢复正常或资金利用率低，回调阈值（避免只升不降）
            elif perf["win_rate"] >= 0.45 and "min_signal_quality" not in locked:
                current_quality = strategy_cfg.get("min_signal_quality", 0.30)
                # 读取该策略的初始阈值
                initial_quality = self._initial_signal_quality.get(strategy_name, current_quality)
                if current_quality > initial_quality:
                    new_quality = max(initial_quality, current_quality - 0.05)
                    if new_quality < current_quality:
                        changes["min_signal_quality"] = new_quality
                        # #251：放宽同样是阈值写入，必须留回执；但不得伪装成胜率实验
                        # （receipt 不进观察窗，不给实盘新增 _should_skip_tuning 拦截）
                        self._record_tuning(strategy_name, "min_signal_quality", current_quality, new_quality, perf, "win_rate_recovered", status="receipt")
                        logger.info(f"Auto-tune {strategy_name}: min_signal_quality {current_quality} -> {new_quality} (win_rate recovered)")

            # 资金利用率过低时，强制回调阈值
            utilization = self._capital_utilization.get("utilization_rate", 0)
            if utilization < self._min_utilization and not changes.get("min_signal_quality") and "min_signal_quality" not in locked:
                current_quality = strategy_cfg.get("min_signal_quality", 0.30)
                initial_quality = self._initial_signal_quality.get(strategy_name, current_quality)
                if current_quality > initial_quality:
                    new_quality = max(initial_quality, current_quality - 0.05)
                    changes["min_signal_quality"] = new_quality
                    self._record_tuning(strategy_name, "min_signal_quality", current_quality, new_quality, perf, "low_utilization", status="receipt")
                    logger.info(f"Auto-tune {strategy_name}: min_signal_quality {current_quality} -> {new_quality} (low utilization {utilization:.0%})")

            # 盈亏比低于1.0，收紧止损
            if perf["profit_factor"] < 1.0 and "stop_loss_pct" not in locked:
                if strategy_name == "grid":
                    current_sl = strategy_cfg.get("stop_loss_pct", 0.02)
                    new_sl = max(0.008, current_sl * 0.9)
                    changes["stop_loss_pct"] = new_sl
                    self._record_tuning(strategy_name, "stop_loss_pct", current_sl, new_sl, perf, "low_profit_factor")
                    logger.info(f"Auto-tune {strategy_name}: stop_loss {current_sl} -> {new_sl} (low PF)")

            # 连续亏损，降低仓位
            if perf["total_pnl"] < 0 and perf["total_trades"] > 5:
                current_alloc = self._dynamic_allocations.get(strategy_name, 0.25)
                self._dynamic_allocations[strategy_name] = current_alloc * 0.9
                logger.info(f"Auto-tune {strategy_name}: allocation reduced by 10% (losing streak)")

            # 应用配置变更
            if changes:
                if strategy_name in self.config["strategies"]:
                    self.config["strategies"][strategy_name].update(changes)

        # 重新归一化分配
        total = sum(self._dynamic_allocations.values())
        if total > 0:
            for s in self._dynamic_allocations:
                self._dynamic_allocations[s] /= total

        # 更新 ProfitOptimizer 的交易历史
        self._sync_trade_history_to_optimizer()

        # 记录因子状态
        if self.profit_optimizer:
            stats = self.profit_optimizer.get_stats()
            self._factor_log.append({
                "timestamp": datetime.now().isoformat(),
                "compound_factor": stats.get("compound_factor", 1.0),
                "kelly_factor": stats.get("kelly_factor", 1.0),
                "drawdown_factor": stats.get("drawdown_factor", 1.0),
                "current_equity": stats.get("current_equity", 0),
                "peak_equity": stats.get("peak_equity", 0),
                "drawdown": stats.get("drawdown", 0),
                "win_rate": stats.get("win_rate", 0),
                "profit_factor": stats.get("profit_factor", 0),
                "total_trades": stats.get("total_trades", 0),
            })
            if len(self._factor_log) > 100:
                self._factor_log = self._factor_log[-100:]
            logger.info(
                f"[FACTORS] compound={stats.get('compound_factor', 1.0):.3f}, "
                f"kelly={stats.get('kelly_factor', 1.0):.3f}, "
                f"drawdown={stats.get('drawdown_factor', 1.0):.3f}, "
                f"equity={stats.get('current_equity', 0):.2f}, "
                f"win_rate={stats.get('win_rate', 0):.1%}, "
                f"trades={stats.get('total_trades', 0)}"
            )

    def _sync_trade_history_to_optimizer(self):
        """同步交易历史到ProfitOptimizer（用于凯利公式）
        
        P0: 使用已同步交易ID集合去重，避免重复记录导致胜率统计膨胀
        """
        if not self.profit_optimizer:
            return

        # P1: 初始化已同步集合（persistent across calls）
        if not hasattr(self, '_synced_trade_ids'):
            self._synced_trade_ids = set()

        closed_trades = self.sqlite_storage.get_trade_records(limit=100)
        new_trades = 0

        for t in closed_trades:
            trade_id = t.get("id") or t.get("order_id", "")
            if trade_id and trade_id in self._synced_trade_ids:
                continue
            if t.get("status") == "closed" and (t.get("pnl") or 0) != 0:
                pnl = t.get("pnl") or 0.0
                strategy = t.get("strategy_name", "")
                self.profit_optimizer.record_trade_result(pnl, strategy)
                new_trades += 1
                if trade_id:
                    self._synced_trade_ids.add(trade_id)

        # 防止已同步集合无限膨胀（保留最近200条）
        if len(self._synced_trade_ids) > 200:
            self._synced_trade_ids = set(list(self._synced_trade_ids)[-100:])

        if new_trades > 0:
            logger.debug(f"Synced {new_trades} trades to ProfitOptimizer")

    # ===================== 盈亏验证 =====================

    async def _pnl_verification_loop(self):
        """盈亏计算验证循环"""
        while True:
            try:
                await self._verify_pnl_calculation()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"PnL verification error: {e}")
            await asyncio.sleep(self._rebalance_interval)

    async def _verify_pnl_calculation(self):
        """验证盈亏计算准确性（对比OKX数据和数据库数据）"""
        try:
            positions = await asyncio.to_thread(self.okx_client.get_positions)
            verification_results = []

            for pos_data in positions:
                pos = self.okx_client._parse_position(pos_data)
                if not pos or abs(pos.quantity) == 0:
                    continue

                # 查找数据库中对应的open持仓
                db_open = self.sqlite_storage.get_trade_records_by_status("open")
                matched = None
                for rec in db_open:
                    if rec.get("symbol") == pos.symbol:
                        side = (rec.get("side", "") or rec.get("direction", "") or "").lower()
                        if side in ("buy", "long") and pos.side == "long":
                            matched = rec
                            break
                        elif side in ("sell", "short") and pos.side == "short":
                            matched = rec
                            break

                if matched:
                    # 数值防御：DB 记录与 OKX 仓位字段可能为 None/非数值，先安全转换
                    try:
                        db_entry_price = float(matched.get("price") or 0)
                        okx_entry_price = float(pos.avg_cost or 0)
                        mark_price = float(pos.mark_price or 0)
                        quantity = float(pos.quantity or 0)
                        actual_pnl = float(pos.unrealized_pnl or 0)
                    except (TypeError, ValueError):
                        continue
                    if not all(np.isfinite(v) for v in (db_entry_price, okx_entry_price, mark_price, quantity, actual_pnl)):
                        continue

                    price_diff_pct = abs(db_entry_price - okx_entry_price) / okx_entry_price if okx_entry_price > 0 else 0

                    # 计算期望PnL vs OKX实际PnL
                    direction = 1 if pos.side == "long" else -1
                    expected_pnl = (mark_price - okx_entry_price) * abs(quantity) * direction
                    pnl_diff = abs(expected_pnl - actual_pnl)

                    verification_results.append({
                        "symbol": pos.symbol,
                        "side": pos.side,
                        "db_entry_price": db_entry_price,
                        "okx_entry_price": okx_entry_price,
                        "price_diff_pct": price_diff_pct,
                        "expected_pnl": expected_pnl,
                        "actual_pnl": actual_pnl,
                        "pnl_diff": pnl_diff,
                        "accurate": price_diff_pct < 0.01 and pnl_diff < abs(actual_pnl) * 0.05
                    })

            if verification_results:
                accurate_count = sum(1 for v in verification_results if v["accurate"])
                accuracy = accurate_count / len(verification_results)
                self._pnl_verification_log.append({
                    "timestamp": datetime.now().isoformat(),
                    "total": len(verification_results),
                    "accurate": accurate_count,
                    "accuracy": accuracy
                })

                if accuracy < 0.8:
                    logger.warning(f"PnL verification accuracy low: {accuracy:.1%}")

        except Exception as e:
            logger.error(f"PnL verification failed: {e}")

    # ===================== 告警系统 =====================

    async def _alert(self, alert_id: str, message: str, severity: str = "info"):
        """发送告警（带冷却）"""
        cooldown_map = {
            "critical": 600,
            "warning": 1800,
            "info": 3600,
        }
        cooldown = cooldown_map.get(severity, 3600)

        last_alert = self._alert_cooldown.get(alert_id)
        now = datetime.now()
        if last_alert and (now - last_alert).total_seconds() < cooldown:
            return

        self._alert_cooldown[alert_id] = now
        log_func = {
            "critical": logger.critical,
            "warning": logger.warning,
            "info": logger.info,
        }.get(severity, logger.info)

        log_func(f"[ALERT-{severity.upper()}] {alert_id}: {message}")

    # ===================== 状态查询 =====================

    def get_status(self) -> Dict[str, Any]:
        """获取当前监控状态"""
        return {
            "health": self._health_status,
            "allocations": self._dynamic_allocations,
            "base_allocations": self._base_allocations,
            "allocation_history_count": len(self._allocation_history),
            "pnl_verification": self._pnl_verification_log[-1] if self._pnl_verification_log else None,
            "profit_optimizer": self.profit_optimizer.get_stats() if self.profit_optimizer else {},
            "factor_log_count": len(self._factor_log),
            "sizing_log_count": len(self._sizing_log),
            "equity_history_count": len(self._equity_history),
            "latest_factors": self._factor_log[-1] if self._factor_log else None,
            "equity_monitor": self.get_equity_monitor_status(),
        }

    def get_equity_monitor_status(self) -> Dict[str, Any]:
        """获取EquityMonitor资金变动状态"""
        if self._equity_monitor is None:
            return {"available": False}
        return self._equity_monitor.get_equity_status()

    def get_adjusted_position_size(self, strategy_name: str, base_margin: float, symbol: str = None) -> float:
        """获取调整后的仓位大小（融合动态分配+复利+凯利+增强凯利）"""
        # 动态分配比例
        alloc_ratio = self.get_allocation(strategy_name, symbol)
        base_ratio = self._base_allocations.get(strategy_name, 0.25)
        alloc_multiplier = alloc_ratio / base_ratio if base_ratio > 0 else 1.0

        # P2-3: 增强凯利因子（策略级贝叶斯+波动率惩罚）
        enhanced_kelly_factor = self._get_enhanced_kelly_factor(strategy_name)

        # ProfitOptimizer 优化
        if self.profit_optimizer:
            optimized = self.profit_optimizer.get_optimal_position_size(
                base_margin * alloc_multiplier, 5
            )

            # P2-3: 应用增强凯利因子
            optimized *= enhanced_kelly_factor

            # 记录因子明细（每10次记录一次，避免过多日志）
            stats = self.profit_optimizer.get_stats()
            if len(self._sizing_log) == 0 or \
               (datetime.now() - self._sizing_log[-1]["timestamp"]).total_seconds() > 300:
                self._sizing_log.append({
                    "timestamp": datetime.now(),
                    "strategy": strategy_name,
                    "base_margin": base_margin,
                    "alloc_multiplier": alloc_multiplier,
                    "compound_factor": stats.get("compound_factor", 1.0),
                    "kelly_factor": stats.get("kelly_factor", 1.0),
                    "drawdown_factor": stats.get("drawdown_factor", 1.0),
                    "enhanced_kelly_factor": enhanced_kelly_factor,
                    "final_margin": optimized,
                    "adjustment_ratio": optimized / base_margin if base_margin > 0 else 1.0
                })
                if len(self._sizing_log) > 100:
                    self._sizing_log = self._sizing_log[-100:]
                logger.info(
                    f"[SIZING] {strategy_name}: base={base_margin:.4f}, "
                    f"alloc_x{alloc_multiplier:.2f}, "
                    f"compound_x{stats.get('compound_factor', 1.0):.2f}, "
                    f"kelly_x{stats.get('kelly_factor', 1.0):.2f}, "
                    f"dd_x{stats.get('drawdown_factor', 1.0):.2f}, "
                    f"enhkelly_x{enhanced_kelly_factor:.2f}, "
                    f"final={optimized:.4f} "
                    f"({optimized/base_margin*100:.1f}% of base)" if base_margin > 0 else ""
                )

            return optimized

        return base_margin * alloc_multiplier * enhanced_kelly_factor

    def get_sizing_log(self, limit: int = 20) -> List[Dict[str, Any]]:
        """获取仓位调整日志"""
        return self._sizing_log[-limit:] if self._sizing_log else []

    def get_equity_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        """获取权益历史"""
        return self._equity_history[-limit:] if self._equity_history else []

    def _get_strategy_performances(self) -> Dict[str, Dict[str, Any]]:
        """获取各策略表现"""
        performances = {}

        try:
            records = self.sqlite_storage.get_trade_records(limit=500)
            strategy_trades = {}

            for rec in records:
                strategy = rec.get("strategy_name", rec.get("strategy", "unknown"))
                if strategy not in strategy_trades:
                    strategy_trades[strategy] = {"wins": 0, "losses": 0, "total_pnl": 0}

                pnl = rec.get("pnl", 0) or 0
                if pnl > 0:
                    strategy_trades[strategy]["wins"] += 1
                else:
                    strategy_trades[strategy]["losses"] += 1
                strategy_trades[strategy]["total_pnl"] += pnl

            for strategy, data in strategy_trades.items():
                total = data["wins"] + data["losses"]
                performances[strategy] = {
                    "win_rate": data["wins"] / total if total > 0 else 0.5,
                    "total_trades": total,
                    "total_pnl": data["total_pnl"]
                }
        except Exception as e:
            logger.error(f"Error getting strategy performances: {e}")

        return performances

    async def _trigger_utilization_alert(self, level: str, utilization: float):
        """触发资金利用率告警"""
        alert_id = f"utilization_{level}"
        message = f"Capital utilization {level}: {utilization:.1%}"
        severity = "warning" if level in ("high", "low") else "info"
        await self._alert(alert_id, message, severity)

    def get_capital_utilization(self) -> Dict[str, Any]:
        """获取资金利用率信息"""
        return dict(self._capital_utilization)

    # ── 企业级利用率引擎辅助方法 ──

    def _get_atr_ratio(self) -> float:
        """从 MarketRegimeEngine 提取波动率，映射为 ATR 比率。

        volatility score ∈ [-1, 1]，映射到 atr_ratio ∈ [0.3, 2.5]：
        - score=0（中性）→ atr_ratio=1.0
        - score=0.6（极端高波动）→ atr_ratio=1.6
        - score=-0.5（极低波动）→ atr_ratio=0.5
        """
        try:
            if self._regime_engine is not None:
                regime = self._regime_engine.get_regime()
                vol_score = float(regime.get("factor_scores", {}).get("volatility", 0) or 0)
                return max(0.3, min(2.5, 1.0 + vol_score))
        except Exception as e:
            logger.debug(f"Failed to get atr_ratio from regime engine: {e}")
        return 1.0

    def _get_recent_strategy_pnl(self) -> Dict[str, float]:
        """提取各策略近期已平仓交易的累计盈亏（USDT 净额）。

        优先使用 TradeJournal `trades` 表权威口径（pnl_usdt），与 PnL 对账一致，
        避免 trade_records.pnl 被 ghost_close 污染（约 93% closed 记录 pnl=NULL/0）
        导致 capital_efficiency 严重失真。当 trades 表无窗口内数据时回退到
        trade_records 口径（只统计 close_time 落在最近 _performance_window_hours 内）。
        """
        try:
            authoritative = self.sqlite_storage.get_recent_strategy_pnl_authoritative(
                hours=self._performance_window_hours
            )
            if authoritative:
                # 样本笔数不足时效率值不可信，返回空 dict 让调用方按「无有效样本」处理
                if self.sqlite_storage.get_recent_pnl_sample_count(
                        hours=self._performance_window_hours
                ) < CapitalUtilizationEngine.MIN_EFFICIENCY_SAMPLES:
                    return {}
                return authoritative
        except Exception as e:
            logger.debug(f"Failed to get authoritative recent pnl, fallback to trade_records: {e}")

        cutoff = datetime.now() - timedelta(hours=self._performance_window_hours)
        pnl_by_strategy: Dict[str, float] = {}
        nonzero_samples = 0
        try:
            records = self.sqlite_storage.get_trade_records_by_status("closed", limit=500)
            for rec in records:
                close_time = rec.get("close_time")
                if close_time is None:
                    continue
                if isinstance(close_time, str):
                    try:
                        close_time = datetime.fromisoformat(close_time)
                    except (ValueError, TypeError):
                        continue
                if close_time < cutoff:
                    continue
                strategy = rec.get("strategy_name") or rec.get("strategy") or "unknown"
                pnl = rec.get("pnl", 0) or 0
                if abs(float(pnl)) > 0.001:
                    nonzero_samples += 1
                pnl_by_strategy[strategy] = pnl_by_strategy.get(strategy, 0.0) + float(pnl)
        except Exception as e:
            logger.debug(f"Failed to get recent strategy pnl: {e}")
            return {}
        if nonzero_samples < CapitalUtilizationEngine.MIN_EFFICIENCY_SAMPLES:
            return {}
        return pnl_by_strategy

    def _get_total_drawdown_pct(self) -> float:
        """从 EquityMonitor 提取当前总回撤百分比"""
        try:
            if self._equity_monitor is not None:
                status = self._equity_monitor.get_equity_status()
                return float(status.get("max_drawdown_pct", 0) or 0)
        except Exception as e:
            logger.debug(f"Failed to get total drawdown pct: {e}")
        return 0.0

    def _get_dynamic_allocator(self):
        """懒加载全局单例 DynamicAllocator（三级资金池引擎）。"""
        try:
            from risk.dynamic_allocator import get_dynamic_allocator
            return get_dynamic_allocator(self.config)
        except Exception as e:
            logger.debug(f"Get dynamic allocator error: {e}")
            return None

    def _map_market_regime(self):
        """将 MarketRegimeEngine 的 regime 字符串映射为 DynamicAllocator.MarketRegime。"""
        try:
            from risk.dynamic_allocator import MarketRegime
            regime_str = "unknown"
            if self._regime_engine is not None:
                ro = self._regime_engine.get_regime()
                if isinstance(ro, dict):
                    regime_str = str(ro.get("regime", "unknown") or "unknown").lower()
            mapping = {
                "trending_up": MarketRegime.TRENDING_UP,
                "trending_down": MarketRegime.TRENDING_DOWN,
                "trend_bullish": MarketRegime.TRENDING_UP,
                "trend_bearish": MarketRegime.TRENDING_DOWN,
                "breakout": MarketRegime.BREAKOUT,
                "breakdown": MarketRegime.BREAKDOWN,
                "reversal": MarketRegime.REVERSAL,
                "ranging": MarketRegime.RANGING,
                "range_bound": MarketRegime.RANGING,
                "high_volatility": MarketRegime.HIGH_VOLATILITY,
                "extreme_volatility": MarketRegime.HIGH_VOLATILITY,
                "funding_crush": MarketRegime.HIGH_VOLATILITY,
                "liquidity_crisis": MarketRegime.HIGH_VOLATILITY,
                "low_volatility": MarketRegime.LOW_VOLATILITY,
            }
            mapped = mapping.get(regime_str)
            if mapped is None:
                # r273: 本地/历史别名（sideways/strong_trend_up/uptrend 等）先归一再映射
                mapped = mapping.get(canonical_regime(regime_str))
            return mapped or MarketRegime.UNKNOWN
        except Exception:
            from risk.dynamic_allocator import MarketRegime
            return MarketRegime.UNKNOWN

    async def _sync_dynamic_allocator(self):
        """打通 DynamicAllocator 三级资金池 → _dynamic_allocations。

        调用 compute_allocation_plan() 得到各策略目标权重，
        平滑融合进 _dynamic_allocations 并归一化，让三级资金池分配结果真正驱动下单仓位。
        """
        try:
            total_equity = float(self._capital_utilization.get("total_equity", 0) or 0)
            if total_equity <= 0:
                return

            # 紧急模式：保持 _enhanced_rebalance_allocations 的归零结果，禁止重新放大
            if self._equity_monitor is not None:
                eq_params = self._equity_monitor.get_adaptive_params()
                if eq_params.get("mode", "normal") == "emergency":
                    return

            allocator = self._get_dynamic_allocator()
            if allocator is None:
                return

            strategy_names = list(self._dynamic_allocations.keys())
            enabled_names = [
                s for s in strategy_names
                if self._is_strategy_enabled(s)
            ]
            if not enabled_names:
                logger.info(
                    "Skipping DynamicAllocator sync: no strategy is currently deployable; "
                    "preserving the last valid allocation"
                )
                return

            strategy_perf = self._analyze_strategy_performance(days=3)
            strategy_metrics = {
                s: {
                    "win_rate": float(p.get("win_rate", 0.5) or 0.5),
                    "sharpe_ratio": float(p.get("sharpe_ratio", 0.0) or 0.0),
                    "profit_factor": float(p.get("profit_factor", 1.0) or 1.0),
                    "max_drawdown": float(p.get("max_drawdown", 0.0) or 0.0),
                    "trade_count": int(p.get("total_trades", 0) or 0),
                }
                for s, p in strategy_perf.items() if s in self._dynamic_allocations
            }

            regime = self._map_market_regime()

            plan = await allocator.compute_allocation_plan(
                total_capital=total_equity,
                total_equity=total_equity,
                strategy_names=strategy_names,
                strategy_metrics=strategy_metrics,
                market_regime=regime,
                current_weights=dict(self._dynamic_allocations),
            )

            old = dict(self._dynamic_allocations)
            new_weights = {}
            for sname in self._dynamic_allocations:
                if not self._is_strategy_enabled(sname):
                    # disabled 策略不占用资金权重，强制归零
                    new_weights[sname] = 0.0
                    continue
                sa = plan.strategy_allocations.get(sname)
                target = float(sa.target_weight) if sa is not None else self._dynamic_allocations.get(sname, 0.0)
                new_weights[sname] = old.get(sname, 0.0) * 0.7 + target * 0.3

            # 仅对启用策略归一化，disabled 权重保持 0
            total = sum(new_weights[s] for s in enabled_names)
            if total > 0:
                for s in enabled_names:
                    new_weights[s] /= total
            else:
                base_weights = {
                    s: w for s, w in self._base_allocations.items()
                    if self._is_strategy_enabled(s)
                }
                base_total = sum(base_weights.values())
                if base_total <= 0:
                    logger.warning( "DynamicAllocator produced no enabled allocation; " "preserving the last valid allocation" )
                    return
                new_weights = {
                    s: w / base_total for s, w in base_weights.items()
                }

            self._pin_graced_weights(new_weights, enabled_names)
            # r278: AGI 目标权重棘轮——同步不得把 AGI 正在收敛的权重反向拉回
            self._apply_agi_allocation_ratchet(new_weights, enabled_names)
            self._dynamic_allocations = new_weights

            if old != self._dynamic_allocations:
                logger.info(f"DynamicAllocator synced: {old} -> {self._dynamic_allocations}")
                self._allocation_history.append({
                    "timestamp": datetime.now().isoformat(),
                    "old": old,
                    "new": dict(self._dynamic_allocations),
                    "reason": "dynamic_allocator_pools",
                    "method": "dynamic_allocator_3pool",
                })
                self._persist_dynamic_allocations()
        except Exception as e:
            logger.debug(f"Sync dynamic allocator error: {e}")

    def get_utilization_engine_summary(self) -> Dict[str, Any]:
        """获取企业级利用率引擎摘要（供 dashboard 使用）"""
        try:
            if self._utilization_engine is None:
                return {"available": False}
            return self._utilization_engine.get_utilization_summary()
        except Exception as e:
            logger.debug(f"Failed to get utilization engine summary: {e}")
            return {"available": False, "error": str(e)}

    def get_utilization_heatmap(self, limit: int = 50) -> List[Dict[str, Any]]:
        """获取利用率热力图数据"""
        try:
            if self._utilization_engine is None:
                return []
            return self._utilization_engine.get_utilization_heatmap(limit)
        except Exception as e:
            logger.debug(f"Failed to get utilization heatmap: {e}")
            return []

    def get_utilization_oscillation_status(self) -> Dict[str, Any]:
        """获取利用率振荡防抖状态"""
        try:
            if self._utilization_engine is None:
                return {"available": False}
            return self._utilization_engine.get_oscillation_status()
        except Exception as e:
            logger.debug(f"Failed to get oscillation status: {e}")
            return {"available": False, "error": str(e)}
