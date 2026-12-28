"""调度器配置装配层（Config Builder）。

从 _scheduler.py 拆出的 17 个分段装配方法：TradingScheduler.__init__ 仅按序调用，
装配逻辑集中于 ConfigBuilderMixin，分段可测、启动可观测。
"""
import asyncio
import concurrent.futures
import os
from datetime import datetime
from typing import Dict, Any
from loguru import logger

from core.okx_client import OKXClient
from core.account_manager import AccountManager
from core.equity_monitor import EquityMonitor
from core.trade_journal import TradeJournal
from core.unified_layer import EventType, get_unified_layer
from core.state_manager import get_global_state
from core.apm_monitor import get_apm_monitor
from data.redis_cache import RedisCache
from data.sqlite_storage import SQLiteStorage

from risk.strategy_risk import StrategyRiskControl
from risk.global_risk import GlobalRiskControl
from risk.notebook_fallback import NotebookFallbackControl
from kernel.profit_optimizer import ProfitOptimizer
from kernel.independent_lane import lane_position_ceilings
from kernel.regime_performance_feedback import make_regime_performance_provider
from risk.adaptive_controller import AdaptiveController
from risk.pnl_reconciler import PnLReconciler
from risk.correlation_risk import CorrelationRiskControl
from risk.black_swan_protection import BlackSwanProtection
from risk.allocation_agent import AllocationAgent
from risk.contract_risk_analyzer import ContractRiskAnalyzer
from review.review_engine import ReviewEngine
from eval.verification_runner import VerificationRunner
from execution.order_queue import OrderQueue
from execution.order_executor import OrderExecutor
from execution.order_attempt_tracker import OrderAttemptTracker
from execution.slippage_optimizer import SlippageOptimizer
from execution.fill_quality_tracker import FillQualityTracker
from execution.stale_order_manager import StaleOrderManager
from execution.order_lifecycle_manager import OrderLifecycleManager
from execution.execution_monitor import ExecutionMonitor
from execution.order_synchronizer import OrderStateSynchronizer
from execution.order_persistence import (
    OrderStore,
    TradingGate,
    OrderStartupSynchronizer,
    OrderPatrolService,
)
from execution.algo_orders import (
    SmartOrderRouter, AlgoExecutionEngine, AlgoOrderType, TWAPExecutor, VWAPExecutor, IcebergOrderExecutor, DarkPoolRouter,
    EnhancedExecutionQualityMonitor,
)
from core.stop_loss_manager import StopLossManager
from core.reversal_take_profit_engine import ReversalTakeProfitEngine
from core.profit_lock_engine import ProfitLockEngine
from core.tp_sl_monitor import TpSlMonitor
from core.conditional_order_manager import ConditionalOrderManager
from core.adaptive_tp_sl_engine import AdaptiveTpSlEngine
from core.adaptive_position_sizer import AdaptivePositionSizer
from core.order_fingerprint_masker import OrderFingerprintMasker
from utils.helpers import resolve_data_dir  # #269 冲突日志权威路径（不再依赖 cwd）
from monitoring.alert_manager import AlertManager
from monitoring.alert_delivery import enable_critical_log_bridge_for
from monitoring.performance_monitor import PerformanceMonitor
from core.alert_registry import get_alert_registry
from monitoring.health_scorer import HealthScorer
from monitoring.auto_recovery import AutoRecovery
from monitoring.notification_channels import NotificationManager
from monitoring.metrics_collector import get_metrics_collector
from analysis.historical_analyzer import HistoricalAnalyzer
from analysis.strategy_optimizer import StrategyOptimizer
from analysis.contribution_analyzer import get_contribution_analyzer
from analysis.intelligent_analysis_agent import IntelligentAnalysisAgent

# P0: 策略组合优化引擎（MPT优化、相关性矩阵、VaR、绩效归因、策略组合模板）
from core.portfolio_optimizer import get_portfolio_optimizer
from risk.dynamic_allocator import get_dynamic_allocator
from risk.risk_budget_engine import get_risk_budget_engine
from risk.strategy_correlation import StrategyCorrelationAnalyzer
from risk.diversification_optimizer import DiversificationOptimizer
from risk.portfolio_rebalancer import PortfolioRebalancer
from configs.settings import get_all_symbols

# P0: 统一参数优化系统（GA + BO + WF + MC）
from analysis.parameter_optimization import (
    ParameterOptimizationOrchestrator,
)
from backtest.backtest_engine import BacktestEngine
from services.signal_processor import SignalProcessor
from services.signal_normalizer import SignalNormalizer
from services.agi_signal_wiring import wire_agi_signal_chain
from orchestration.copy_position_wiring import build_copy_position_analysis
from services.market_regime_engine import MarketRegimeEngine
from services.signal_quality_engine import SignalQualityEngine
from services.strategy_coordinator import (
    StrategyCoordinator, SignalAggregationHub,
    CircuitBreakerLinker, StrategyHealthMonitor,
)
from services.trading_recovery import TradingRecoveryService
from services.market_data_service import MarketDataService

# P0: 策略计算引擎（指标计算、信号生成、仓位规划、策略容器、迷你回测）
from core.strategy_engine import get_strategy_engine

# P0: 资金与仓位管理（资金池分区、币种权重、杠杆分级、盈亏再分配、对冲调度）
from core.capital_manager import get_capital_manager
from core.capital_adaptive_allocator import CapitalAdaptiveAllocator
from core.position_manager import PositionManager

# P0: 多层级风控拦截（五层串行校验，任意一层拦截直接驳回下单）
from core.risk_gate import get_risk_gate

# P2: 独立风控裁决器（traceID 贯穿 + 裁决事件溯源 + 唯一下单裁决入口）
from core.risk_adjudicator import RiskAdjudicator

# 实时风险监控引擎（保证金率/回撤 fail-closed，R1/R2 线上生效）
from core.risk_monitor import RealTimeRiskMonitor

# P22-8: 生产级红线合规检查器
from core.compliance_checker import ComplianceChecker

# P0: 算力动态调度（高波动提升优先级，低波动降频，CPU过载全局降频）
from core.compute_scheduler import get_compute_scheduler

# P0: 统一策略管理器（生命周期/热重载/健康监控/依赖管理）
from core.strategy_manager import get_strategy_manager
from core.mini_backtester import get_mini_backtester

from decision.decision_coordinator import DecisionCoordinator
from decision.rule_based_engine import RuleBasedEngine
from decision.ensemble_decision_maker import EnsembleDecisionMaker
from decision.validator_factory import build_decision_validator
from decision.decision_quality_evaluator import DecisionQualityEvaluator
from decision.confidence_calibrator import ConfidenceCalibrator
from decision.intelligent_decision_engine import (
    get_intelligent_decision_engine,
)
from decision.ml_decision_engine import (
    MLDecisionEngine,
)
from decision.rl_agent import (
    get_rl_agent,
)

from app.services.trading_pipeline import (
    PipelineOrchestrator,
    PipelineStage,
    SignalProcessingPipeline,
    DecisionExecutor,
    AnomalyDetector,
    RecoveryHandler,
    PriceSpikeDetector,
    VolumeSurgeDetector,
    OrderFailureRateDetector,
    LatencySpikeDetector,
    SignalFrequencyDetector,
    PNLDropDetector,
)

from app.services.adaptive_learning import (
    OnlineLearner,
    ParameterAdaptor,
    StrategyEvolver,
    MarketRegimeDetector,
    PerformanceFeedback,
    KnowledgeBase,
    MetaLearner,
)

from ._boot_equity import apply_boot_equity, resolve_boot_account_info

def build_order_persistence_config(root_config):
    """装配巡检/启动同步的 config —— 必须带上 `execution` 段（#450）。

    两个类的 `__init__` 按 `config["execution"]["patrol_api_timeout"]` 取超时，而这里原本
    只递 `order_persistence` 子字典 ⇒ 取数恒空，`config.yaml` 的巡检超时旋钮从未生效。
    """
    root = root_config or {}
    cfg = dict(root.get("order_persistence") or {})
    cfg["execution"] = dict(root.get("execution") or {})
    return cfg

class ConfigBuilderMixin:
    """配置装配 mixin：按依赖顺序分段构建 TradingScheduler 的全部组件。"""

    def _init_infrastructure(self):
        """初始化基础设施：任务注册表、统一抽象层、事件存储、状态/APM、OKX/Redis/SQLite。"""
        # P0: 后台任务注册表，支持优雅关闭和崩溃检测
        self._tasks: Dict[str, asyncio.Task] = {}
        logger.info("Initializing TradingScheduler - step 1: UnifiedAbstractionLayer")
        # P2: 初始化统一抽象层
        self.unified_layer = get_unified_layer(self.config)
        logger.info("UnifiedAbstractionLayer initialized")
        self.event_store = None
        try:
            from core.event_store import EventStore
            self.event_store = EventStore()
            self.unified_layer.event_bus.set_event_store(self.event_store)
            self.order_attempt_tracker = OrderAttemptTracker(self.unified_layer.event_bus, db_path=self.config.get("sqlite", {}).get("db_path"))  # #15 开单漏斗→order_attempts
            logger.info("EventStore wired into event bus (event sourcing enabled)")
        except Exception as e:
            logger.warning(f"EventStore wiring failed (event sourcing disabled): {e}")

        self.agent_learning_memory = None
        try:
            from core.agent_learning_memory import AgentLearningMemory
            memory_cfg = self.config.get("agent_learning_memory", {})
            self.agent_learning_memory = AgentLearningMemory(
                event_store=self.event_store,
                max_entries=memory_cfg.get("max_entries", 5000),
                enabled=memory_cfg.get("enabled", True),
            )
            logger.info("Shared AgentLearningMemory initialized")
        except Exception as e:
            logger.warning(f"Shared AgentLearningMemory unavailable (degraded): {e}")

        # P1: 事件溯源重放器——从事件日志重建订单状态（只读对账，不修改业务状态）
        self.event_replayer = None
        try:
            from core.event_replay import EventReplayer
            self.event_replayer = EventReplayer(event_store=self.event_store)
            logger.info("EventReplayer initialized (order state replay/reconcile enabled)")
        except Exception as e:
            logger.warning(f"EventReplayer init failed (replay disabled): {e}")

        logger.info("Initializing TradingScheduler - step 2: GlobalStateManager")
        # P2: 初始化全局状态管理器
        self.state_manager = get_global_state(self.config)
        self.state_manager.load_state()
        logger.info("GlobalStateManager initialized and loaded")

        logger.info("Initializing TradingScheduler - step 3: APMMonitor")
        # P2: 初始化APM监控器
        self.apm_monitor = get_apm_monitor(self.config)
        logger.info("APMMonitor initialized")

        logger.info("Initializing TradingScheduler - step 4: OKXClient")
        self.okx_client = OKXClient(self.config)
        logger.info("OKXClient initialized")

        logger.info("Initializing TradingScheduler - step 5: RedisCache")
        self.redis_cache = RedisCache(self.config)
        logger.info("RedisCache initialized")

        logger.info("Initializing TradingScheduler - step 6: SQLiteStorage")
        self.sqlite_storage = SQLiteStorage(self.config)
        logger.info("SQLiteStorage initialized")

    def _init_accounting_and_alerting(self, boot_account_info=None):
        """初始化健康计数/冷却、利润锁定引擎、账户权益同步、告警/账户/资金/记账组件。

        #471：`boot_account_info` 由 main() 在循环外预取后注入（dict；取数失败时为 `{}`）。
        注入即不再就地发 REST；未注入的入口（live/runner、scripts/*）保持原路径。
        """
        # 健康检查失败抑制：连续失败 N 次后不再重复 ERROR 日志
        self._health_fail_count: Dict[str, int] = {}
        self._health_suppressed: Dict[str, bool] = {}
        # P6: reduce_size冷却期，防止同一币种频繁缩仓
        self._last_reduce_size_ts: Dict[str, float] = {}
        self._reduce_size_cooldown: int = 300  # 5分钟冷却
        # P8: 黑名单持仓平仓冷却期，防止平仓失败后每5秒重复下单
        self._blacklist_close_ts: Dict[str, float] = {}
        self._blacklist_close_cooldown: int = 60  # 60秒冷却

        # 统一利润锁定梯度引擎（手工仓 + 策略仓）：保本位移 → 部分落袋 → 紧追踪 → 反转落袋。
        self._tp_lock_cfg = self.config.get("trailing_take_profit", {})
        self._tp_lock_check_interval = int(self._tp_lock_cfg.get("check_interval", 5))
        self._tp_lock_min_notional = float(self._tp_lock_cfg.get("min_notional_usd", 1.0))
        # 利润锁定梯度引擎（纯计算 + 状态管理，README 见 core/profit_lock_engine.py）
        self.profit_lock_engine = ProfitLockEngine(self.config)
        self._tp_lock_enabled = self.profit_lock_engine.enabled
        # 统一止盈止损口径（fee-aware 保本缓冲 + 保护视图），供利润锁定引擎复用
        self.tp_sl_monitor = TpSlMonitor(self.config)
        # 利润锁定审计表（落库锁利动作，供复盘「是否盈利时落袋」）
        self._profit_lock_db_path = self.config.get("sqlite", {}).get("db_path", "./data/trading.db")
        self._init_profit_lock_audit_table()
        # 利润锁定状态持久化：watchdog 重启后恢复梯度进度
        self._init_profit_lock_state_table()
        self._load_profit_lock_states()

        # 同步实际账户权益到配置：解决策略仍按初始小资金计算仓位导致资金利用率低的问题
        # #471：live 入口已在循环外预取（main.py 的 to_thread），这里只做赋值；
        # 未注入的入口保留原就地取数路径（带 10 s 超时）。
        try:
            if boot_account_info is not None:
                account_info = boot_account_info or None
                if not account_info:
                    # #486：{} ＝ 预取失败/超时 ⇒ 资金基准沿用 config 陈旧值（52.0 而实盘 181.5）。
                    # 该值未经账户确认，风控侧按 is_equity_verified=False 跳过破坏性处置。
                    logger.warning("[BOOT-EQUITY-NO-ACCOUNT] capital_config: boot 权益取数失败，"
                                   "资金基准沿用 config 陈旧值（unverified，非账户读数）")
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(self.okx_client.get_account_info)
                    account_info = future.result(timeout=10)  # 10秒超时
            apply_boot_equity(self.config, self.okx_client, account_info)
        except concurrent.futures.TimeoutError:
            logger.warning("Timeout fetching account equity for capital config, using configured value "
                           "(#486: unverified seed, not an account reading)")
        except Exception as e:
            logger.warning(f"Could not fetch account equity for capital config: {e}")

        self.alert_manager = AlertManager(self.config)
        # #148 第二条缺口：窗内 198 条裸 logger.critical（171 #232 regime + 27 #129 豁免发布）
        # 不经 AlertManager ⇒ 投递账本 0 行与「系统没事」同形。桥只留痕、不投递、不起协程、不下单。
        _bridge_on = enable_critical_log_bridge_for(self.alert_manager, self.config)
        logger.info(f"[alert-receipt] CRITICAL 日志桥安装: {_bridge_on}")
        self.performance_monitor = PerformanceMonitor(self.config, self.alert_manager)
        # 注入redis和okx_client引用，用于监控其状态
        self.performance_monitor.set_dependencies(redis_cache=self.redis_cache, okx_client=self.okx_client)

        # ── 企业级资金变动自适应检测器 ──
        self.equity_monitor = EquityMonitor(self.config)

        self.account_manager = AccountManager(self.config, self.okx_client, self.redis_cache, equity_monitor=self.equity_monitor)
        self.capital_adaptive_allocator = CapitalAdaptiveAllocator(self.config, account_manager=self.account_manager)
        # r275: 闭环——把 regime×策略历史表现反馈注入聚焦排序（未启用/无配置不注入）
        _adaptive_fb_cfg = self.config.get("adaptive_strategy", {}) or {}
        if isinstance(_adaptive_fb_cfg, dict) and _adaptive_fb_cfg.get("regime_performance_feedback_enabled", False):
            self.capital_adaptive_allocator.set_regime_performance_provider(
                make_regime_performance_provider(_adaptive_fb_cfg))
        self.unified_layer.event_bus.subscribe(
            EventType.ORDER_REJECTED,
            self.capital_adaptive_allocator.record_execution_rejection,
        )
        self.trade_journal = TradeJournal(self.config, self.sqlite_storage, self.redis_cache, self.okx_client)
        # P0-2 记账事件化：注入事件总线到 TradeJournal（开仓/平仓落账发布 POSITION_OPENED/TRADE_RECORDED）
        self.trade_journal.set_event_bus(self.unified_layer.event_bus)
        # r228: 权威 fill/bill 持久账本 + outbox runtime（只参与记账幂等，不改交易/风控放行）
        self.fill_ledger = None
        self.fill_runtime = None
        if (self.config.get("fill_ledger") or {}).get("enabled", True):
            try:
                from data.fill_ledger import AuthoritativeFillLedger
                from data.fill_ledger_runtime import FillLedgerRuntime
                self.fill_ledger = AuthoritativeFillLedger(self.sqlite_storage._db_path)
                self.fill_runtime = FillLedgerRuntime(self.fill_ledger, self.trade_journal)
                self.trade_journal.set_fill_runtime(self.fill_runtime)
                logger.info(f"[r228] authoritative fill ledger ready: {self.sqlite_storage._db_path}")
            except Exception as e:
                logger.error(f"[r228] fill ledger init failed; runtime wiring disabled: {e}")
        else:
            logger.info("[r228] fill ledger disabled by config (legacy accounting path)")

    def _init_risk_controls(self, account_info=None):
        """初始化风控拦截器、利润优化器、自适应控制器、PnL对账、相关性风控 + 权益同步。

        #477：account_info 由 main() 在循环外预取后注入；未注入入口走 resolver 原路径。
        """
        self.strategy_risk = StrategyRiskControl(self.config, self.account_manager)
        self.global_risk = GlobalRiskControl(self.config, self.redis_cache, self.okx_client, alert_manager=self.alert_manager)
        self.global_risk.set_account_manager(self.account_manager)  # P1-⑤：单一权益基准源
        # r117d（#503）：账户 tick 内的引擎归属计算与风控共用同一本持仓台账
        # （EngineBookReader，30s TTL）——foreign_upl/raw/ring 必须同段同源。
        self.account_manager.set_engine_book_provider(self.global_risk.engine_book_symbols)
        # r185（#503 配对）：ext（框架外已实现）与 raw/ring/foreign 同段提交，
        # 杜绝「旧 am 快照 − 新 ext」双扣导致的伪时亏暂停。
        self.account_manager.set_external_realized_provider(self.global_risk.external_realized_since_boot)
        # r117（#500）：EquityMonitor 与风控同一权益口径（圈存跟单权益扣除后判定），
        # 否则跟单暴跌仍会把 EMERGENCY→L0 自动武装（15:37 现场）。
        self.global_risk.set_equity_monitor(self.equity_monitor)
        # #344: 下单链路走的是 global_risk._is_paused，state_manager 原先只在 init
        # 写死 trading.paused=False 后再无人更新 → /api/global_state/summary 会对
        # 操作者印出与真实闸门相反的 trading_paused:false。这里把权威源接上。
        self.state_manager.set_pause_authority(
            lambda: bool(getattr(self.global_risk, "_is_paused", False)))
        self.strategy_risk.set_global_risk(self.global_risk)
        self.notebook_fallback = NotebookFallbackControl(self.config, self.okx_client, self.redis_cache)
        self.profit_optimizer = ProfitOptimizer(self.config)
        self.adaptive_controller = AdaptiveController(self.config, self.okx_client, self.sqlite_storage, self.trade_journal, self.profit_optimizer, self.account_manager, equity_monitor=self.equity_monitor)
        from core.signal_flow_stats import get_signal_flow_stats
        self.adaptive_controller.set_signal_rejection_snapshot_provider(get_signal_flow_stats)
        self.pnl_reconciler = PnLReconciler(self.config, self.okx_client, self.sqlite_storage)
        if getattr(self, "fill_ledger", None) is not None:
            self.pnl_reconciler._fill_ledger = self.fill_ledger
        self.correlation_risk = CorrelationRiskControl(self.config, self.okx_client, self.redis_cache)

        # 初始化权益同步（#477：注入优先，未注入才由 resolver 就地取数）
        try:
            info = resolve_boot_account_info(account_info, self.okx_client,
                                             site="_init_risk_controls")
            if info:
                equity = float(info.get("totalEq", 0))
                if equity > 0:
                    self.profit_optimizer.update_equity(equity)
                    self._reanchor_profit_optimizer_if_verified(equity)
                    logger.info(f"ProfitOptimizer initialized with equity: {equity:.2f}")
        except Exception as e:
            logger.warning(f"Failed to initialize ProfitOptimizer equity: {e}")

    def _init_order_execution(self):
        """初始化订单执行链：队列/执行器、黑天鹅、订单同步、持久化、成交质量、滑点/指纹、风控注入。"""
        self.order_queue = OrderQueue(self.config)
        self.order_executor = OrderExecutor(self.config, self.okx_client, self.redis_cache, self.sqlite_storage, self.account_manager, self.trade_journal)
        if getattr(self, "fill_runtime", None) is not None:
            self.order_executor._fill_runtime = self.fill_runtime
        self.order_executor.set_order_queue(self.order_queue)
        self.order_executor.set_profit_optimizer(self.profit_optimizer)
        self.order_executor.set_alert_manager(self.alert_manager)
        # 执行质量闭环：共用自适应控制器的统一调参账本（audit 型条目）
        self.order_executor.set_adaptive_controller(self.adaptive_controller)
        # P1 埋点：注入事件总线到 OrderExecutor（下单/成交/平仓发布事件）
        self.order_executor.set_event_bus(self.unified_layer.event_bus)

        # 黑天鹅保护：必须在 self.order_executor 创建之后构造（依赖 self.order_executor）
        self.black_swan_protection = BlackSwanProtection(
            self.config, self.okx_client,
            global_risk=self.global_risk,
            order_executor=self.order_executor,
        )

        # 订单状态同步器（实时同步挂单/成交 + 定期全量对账 + 差异主动修复）
        self.order_state_synchronizer = OrderStateSynchronizer(
            self.config, self.okx_client, self.alert_manager
        )
        logger.info("OrderStateSynchronizer initialized")

        # ── 重启挂单丢失修复：订单持久化 + 下单闸门 + 启动同步 + 后台巡检 ──
        order_persistence_cfg = build_order_persistence_config(self.config)
        if order_persistence_cfg.get("enabled", True):
            order_db_path = order_persistence_cfg.get("db_path", "data/orders.db")
            self.order_store = OrderStore(order_db_path)
            self.order_gate = TradingGate(initially_open=False)
            # 注入到 OrderExecutor：下单前检查闸门 + INIT/PENDING/终态落盘
            self.order_executor.set_order_store(self.order_store)
            self.order_executor.set_trading_gate(self.order_gate)
            self.order_startup_synchronizer = OrderStartupSynchronizer(
                self.order_store, self.order_gate, self.okx_client,
                alert_manager=self.alert_manager, config=order_persistence_cfg,
            )
            self.order_patrol = OrderPatrolService(
                self.order_store, self.order_gate, self.okx_client,
                alert_manager=self.alert_manager, config=order_persistence_cfg,
            )
            logger.info(
                f"OrderPersistence initialized: db={order_db_path}, gate=closed (fail-closed)"
            )
        else:
            self.order_store = None
            self.order_gate = None
            self.order_startup_synchronizer = None
            self.order_patrol = None
            logger.info("OrderPersistence disabled, skip init")

        # 注入成交质量追踪器
        self.fill_quality_tracker = FillQualityTracker(self.config, self.sqlite_storage)
        self.order_executor.set_fill_quality_tracker(self.fill_quality_tracker)

        # 注入滑点优化器（动态限价偏移+自适应学习）
        self.slippage_optimizer = SlippageOptimizer(self.config)
        self.order_executor.set_slippage_optimizer(self.slippage_optimizer)
        logger.info("SlippageOptimizer injected into OrderExecutor")

        # P1: 注入订单指纹混淆器（防针对量化第二层防护，默认关闭）
        self.fingerprint_masker = OrderFingerprintMasker(self.config)
        self.order_executor.set_fingerprint_masker(self.fingerprint_masker)
        logger.info(f"OrderFingerprintMasker injected into OrderExecutor (enabled={self.fingerprint_masker.enabled})")

        # 风控前置：注入 order_executor 到 global_risk（平仓/减仓信号走五层风控校验）
        self.global_risk.set_order_executor(self.order_executor)
        # 预置手动开单白名单：global_risk 有独立 _monitor_loop，若等 position_risk_monitor
        # 首轮（5s）才同步，启动窗口内它仍可能对用户手动仓下 reduceOnly 单。
        self._sync_manual_override_to_risk_gate()
        # 注入 order_executor 到 correlation_risk（相关性减仓也走五层风控）
        self.correlation_risk.order_executor = self.order_executor
        self.correlation_risk.set_alert_manager(self.alert_manager)

    def _init_order_safety_components(self):
        """初始化止损/条件单管理器、反转止盈、挂单时效、WS检查、数据清理、残留清理。"""
        # P0: 统一止损管理器（确保止损信号直达OrderExecutor）
        self.stop_loss_manager = StopLossManager(self.config, self.okx_client, self.redis_cache, self.trade_journal, self.order_executor)
        self.stop_loss_manager.set_alert_callback(self.alert_manager.send_alert)

        # P0: 条件单管理器（补挂失败处理、存量仓位风险控制、交易所同步）
        self.conditional_order_manager = ConditionalOrderManager(self.config, self.okx_client, self.redis_cache)
        self.conditional_order_manager.set_fill_quality_tracker(self.fill_quality_tracker)
        self.conditional_order_manager.set_trade_journal(self.trade_journal)
        if getattr(self, "fill_runtime", None) is not None:
            self.conditional_order_manager._fill_runtime = self.fill_runtime
        # r141（B3-P1）：单一出场仲裁器接入——条件单触发成交设最高优先冷却锚
        self.conditional_order_manager.set_exit_arbiter(self.order_executor.get_exit_arbiter())
        self.order_executor.set_conditional_manager(self.conditional_order_manager)
        self.stop_loss_manager.set_conditional_manager(self.conditional_order_manager)
        # r187 B：孤儿仓保护性止损经 COM 共享 per-(symbol,side) 锁/在途登记提交与认领（消重复 SL/#205 不认领）
        self.adaptive_controller.set_conditional_order_manager(self.conditional_order_manager)

        # 行情反转智能计算落袋自适应引擎（HMM 为主 + 指标兜底，动态止盈 + 反转落袋）
        self.reversal_take_profit_engine = ReversalTakeProfitEngine(self.config)
        self.stop_loss_manager.set_reversal_take_profit_engine(self.reversal_take_profit_engine)
        logger.info("ReversalTakeProfitEngine initialized and injected into StopLossManager")

        # 挂单时效管理器（检测长时间未成交挂单、智能重定价/撤销）
        self.stale_order_manager = StaleOrderManager(self.config)
        self.stale_order_manager.set_dependencies(self.okx_client, self.order_executor)
        logger.info("StaleOrderManager initialized and injected into OrderExecutor")

        # P5: 注入WS状态检查器到订单生命周期管理器，WS断开时延长订单超时
        if hasattr(self, 'order_lifecycle') and self.order_lifecycle:
            self.order_lifecycle.set_ws_status_checker(
                lambda: self.okx_client.is_ws_public_connected() if self.okx_client else True
            )
            logger.info("WS status checker injected into OrderLifecycleManager")

        # 统一数据清理引擎（定期清理DB/文件/内存/Redis）
        from core.data_cleaner import DataCleaner
        self.data_cleaner = DataCleaner(self.config)
        self.data_cleaner.set_sqlite_storage(self.sqlite_storage)
        self.data_cleaner.set_redis_cache(self.redis_cache)
        self.data_cleaner.set_trade_journal(self.trade_journal)
        self.data_cleaner.set_stop_loss_manager(self.stop_loss_manager)
        self.data_cleaner.set_order_queue(self.order_executor._order_queue if hasattr(self.order_executor, '_order_queue') else None)
        logger.info("DataCleaner initialized")

        # 过期残留自动清理器（定时+阈值触发清理过期临时残留；白名单审计数据只归档绝不删除）
        from core.expired_residue_cleaner import ExpiredResidueCleaner
        self.residue_cleaner = ExpiredResidueCleaner(self.config)
        self.residue_cleaner.set_live_probe(self._has_live_strategy)
        logger.info("ExpiredResidueCleaner initialized")

    def _init_analysis_components(self):
        """初始化成本分析器、交易审核器、智能体、分析/优化器、市场状态引擎、前置过滤链、防抖引擎。"""
        # P0: 精准交易成本分析器 - 杜绝磨损型交易
        from core.trade_cost_analyzer import TradeCostAnalyzer
        self.trade_cost_analyzer = TradeCostAnalyzer(self.config.get("trade_cost", {}))
        self.trade_cost_analyzer.set_okx_client(self.okx_client)  # #483：prefetch_fee 挪到 Scheduler.start() 首步 to_thread
        self.order_executor.set_trade_cost_analyzer(self.trade_cost_analyzer)
        self.trade_journal.set_trade_cost_analyzer(self.trade_cost_analyzer)
        logger.info("TradeCostAnalyzer initialized and injected into OrderExecutor and TradeJournal")

        # P0: 交易审核器 - 全链路审核
        from core.trade_auditor import TradeAuditor
        self.trade_auditor = TradeAuditor(self.config.get("trade_auditor", {}), data_dir=self.config.get("data_dir", "./data"), sqlite_storage=self.sqlite_storage)
        self.trade_auditor.load_state()
        self.order_executor.set_trade_auditor(self.trade_auditor)
        logger.info("TradeAuditor initialized and injected into OrderExecutor")

        # P0: 智能交易体 - 自适应判断 + 成长性学习 + 分层协调
        from core.intelligent_agent import IntelligentTradingAgent
        agent_cfg = dict(self.config.get("intelligent_agent", {}))
        # r275: 透传顶层 adaptive_strategy（P32 闭环反馈读取 adaptive_strategy.regime_performance_*）
        if "adaptive_strategy" not in agent_cfg and isinstance(self.config.get("adaptive_strategy"), dict):
            agent_cfg["adaptive_strategy"] = self.config.get("adaptive_strategy")
        # P0: 注入真实账户权益，供智能体黑名单小账户判定使用。
        if "total_capital" not in agent_cfg:
            agent_cfg["total_capital"] = self.config.get("trading", {}).get("total_capital", 100.0)
        self.intelligent_agent = IntelligentTradingAgent(agent_cfg)
        if self.agent_learning_memory is not None:
            self.intelligent_agent.set_learning_memory(self.agent_learning_memory)
        self.intelligent_agent.set_alert_manager(self.alert_manager)
        self.order_executor.set_intelligent_agent(self.intelligent_agent)
        self.capital_adaptive_allocator.set_blacklist_provider(self.intelligent_agent.get_active_blacklist_symbols)  # #12 黑名单→聚焦池递补
        # 企业级资金管理：注入智能体到 AdaptiveController，驱动可部署性感知分配
        self.adaptive_controller.set_intelligent_agent(self.intelligent_agent)
        logger.info("IntelligentTradingAgent initialized and injected into OrderExecutor")

        # 提前初始化analyzer和optimizer，供后续策略注册使用
        self.analyzer = HistoricalAnalyzer(self.trade_journal)
        self.optimizer = StrategyOptimizer(self.trade_journal, self.config)

        # 提前初始化 market_regime_engine（供 StrategyCoordinator 和 StrategyManager 使用）
        self.market_regime_engine = MarketRegimeEngine(self.config, self.okx_client)
        self.market_regime_engine.set_alert_manager(self.alert_manager)
        logger.info("MarketRegimeEngine initialized for unified market state fusion")

        # r129 B1/1a: 全局趋势扫描器（只读公开行情；默认 off、不接交易门、不影响任何判定）
        self.market_trend_scanner = None
        try:
            from services.market_trend_scanner import MarketTrendScanner
            self.market_trend_scanner = MarketTrendScanner(self.config, self.okx_client)
            _ts_cfg = self.config.get("trend_scan") or {}
            logger.info(
                f"MarketTrendScanner initialized "
                f"(enabled={bool(_ts_cfg.get('enabled', False))}, "
                f"top_n={_ts_cfg.get('top_n', 24)}, interval={_ts_cfg.get('interval_sec', 60)}s)"
            )
        except Exception as e:
            logger.warning(f"MarketTrendScanner unavailable (disabled): {e}")

        # P0: 注入 MarketRegimeEngine 到智能体，让智能体的市场状态感知复用多因子融合结果，
        # 消除 get_market_regime 永远返回 UNKNOWN 的双套逻辑漂移（智能体旧版从未被喂数据）。
        if hasattr(self, 'intelligent_agent') and self.intelligent_agent:
            self.intelligent_agent.set_regime_engine(self.market_regime_engine)
            logger.info("MarketRegimeEngine injected into IntelligentTradingAgent")

        self.capital_adaptive_allocator.set_regime_provider(self.market_regime_engine.get_symbol_regime)  # 剔除窗口按币种 regime 置信度自适应（须在 engine 初始化后接线）
        self.capital_adaptive_allocator.set_focus_regime_provider(self.market_regime_engine.get_regime)  # r267: AUTO 聚焦策略按 regime 适配矩阵排序

        # 企业级：多层信号前置过滤链（收敛 audit_signal 9 维度 + RegimeGate 为统一口径，
        # 黑名单最高优先短路 + 可解释 breakdown；未注入时智能体回退 legacy 手写串行维度）
        from core.signal_pre_filter import SignalPreFilterChain
        self.signal_pre_filter_chain = SignalPreFilterChain(config=self.config)
        self.intelligent_agent.set_signal_pre_filter_chain(self.signal_pre_filter_chain)
        logger.info("SignalPreFilterChain initialized and injected into IntelligentTradingAgent")

        # 企业级：统一防抖动/防频繁交易引擎（收敛品种冷却+信号去重+策略冷却+全局冷却+亏损冷却+刷单检测+自适应冷却）
        from core.anti_debounce_engine import AntiDebounceEngine
        self.debounce_engine = AntiDebounceEngine(config=self.config)
        self.intelligent_agent.set_debounce_engine(self.debounce_engine)
        logger.info("AntiDebounceEngine initialized and injected into IntelligentTradingAgent")

    def _init_strategy_manager(self):
        """初始化策略协调器/策略管理器、动态加载策略、优化器注册、网格/剥头皮注入。"""
        # 强化自适应智能体：注入 MetricsPipeline，把决策动作/拒绝率/学习质量/自愈动作外发到统一指标流水线
        from core.metrics_pipeline import get_metrics_pipeline
        self.metrics_pipeline = get_metrics_pipeline(self.config)
        self.intelligent_agent.set_metrics_pipeline(self.metrics_pipeline)
        logger.info("MetricsPipeline initialized and injected into IntelligentTradingAgent")

        # 提前初始化 strategy_coordinator（供 StrategyManager.inject_services 使用）
        self.strategy_coordinator = StrategyCoordinator(self.config, self.trade_journal, self.market_regime_engine, self.adaptive_controller)
        logger.info("StrategyCoordinator initialized for strategy collaboration")

        # P0: 初始化统一策略管理器（生命周期/热重载/健康监控）
        mgr_cfg = self.config.get("strategy_manager", {})
        if mgr_cfg.get("enabled", True):
            self.strategy_manager = get_strategy_manager(self.config)
            self.strategy_manager.inject_services(
                coordinator=self.strategy_coordinator,
                adaptive_controller=self.adaptive_controller,
                stop_loss_manager=self.stop_loss_manager,
                order_executor=self.order_executor,
                okx_client=self.okx_client,
                market_regime_engine=self.market_regime_engine,
                intelligent_agent=self.intelligent_agent,
                mini_backtester=get_mini_backtester(self.config),
                stress_test_engine=self._build_stress_test_engine(self.config),
                account_manager=getattr(self, "account_manager", None),
                conditional_order_manager=self.conditional_order_manager,
            )

            # P0: 使用 StrategyLoader 动态加载所有策略（替代硬编码）
            load_report = self.strategy_manager.load_and_register_all(
                redis_cache=self.redis_cache,
            )
            logger.info(f"StrategyManager: dynamic loading complete — "
                       f"{load_report.loaded} loaded, {load_report.skipped} skipped")

            # 设置便捷引用（向后兼容）
            all_instances = self.strategy_manager.get_all_instances()
            self.grid_strategy = all_instances.get("grid")
            self.trend_strategy = all_instances.get("trend")
            self.scalping_strategy = all_instances.get("scalping")
            self.arbitrage_strategy = all_instances.get("arbitrage")
            self.spot_grid_strategy = all_instances.get("spot_grid")
            self.spot_martingale_strategy = all_instances.get("spot_martingale")

            # 注册 symbol -> strategy 精确映射，修正 _infer_strategy_from_symbol 误判
            if self.account_manager is not None:
                if self.spot_grid_strategy is not None and hasattr(self.spot_grid_strategy, "_all_symbols"):
                    for sym in self.spot_grid_strategy._all_symbols:
                        self.account_manager.register_symbol_strategy(sym, "spot_grid")
                if self.spot_martingale_strategy is not None and hasattr(self.spot_martingale_strategy, "_all_symbols"):
                    for sym in self.spot_martingale_strategy._all_symbols:
                        self.account_manager.register_symbol_strategy(sym, "spot_martingale")

            # 注册生命周期回调
            self.strategy_manager.on("on_error", self._on_strategy_error)
            self.strategy_manager.on("on_health_change", self._on_strategy_health_change)
        else:
            self.strategy_manager = None
            logger.info("StrategyManager disabled")

        # 注入 strategy_manager 到 adaptive_controller（策略名称单一事实来源）
        if self.strategy_manager is not None:
            self.adaptive_controller.set_strategy_manager(self.strategy_manager)

        # 注册策略实例到优化器，支持参数热更新
        if self.strategy_manager:
            all_instances = self.strategy_manager.get_all_instances()
            self.optimizer.register_all_strategies(**{
                k: v for k, v in all_instances.items() if v is not None
            })
            # 注入 StrategyManager 和 MiniBacktester 到优化器
            self.optimizer.set_strategy_manager(self.strategy_manager)
            if self.strategy_manager._mini_backtester:
                self.optimizer.set_mini_backtester(self.strategy_manager._mini_backtester)
            logger.info(f"Strategy instances registered to optimizer for hot-update "
                       f"({len(all_instances)} strategies)")
        else:
            logger.warning("StrategyManager not available, optimizer registration skipped")

        # 注入StrategyOptimizer到AdaptiveController，支持空闲资金优化时热更新参数
        self.adaptive_controller.set_strategy_optimizer(self.optimizer)
        # 统一账本：optimizer 调参收编进 AdaptiveTuningClosedLoop（冷却/登记/回滚/冻结）
        self.optimizer.set_tuning_controller(self.adaptive_controller)

        # P0: 注入trade_journal到grid_strategy，用于网格对账确认实际成交
        if self.grid_strategy and hasattr(self.grid_strategy, 'set_trade_journal'):
            self.grid_strategy.set_trade_journal(self.trade_journal)

        # 注入 grid 主动管理持仓 symbol 提供器到 OrderExecutor
        if self.grid_strategy and hasattr(self.grid_strategy, 'get_active_position_symbols'):
            self.order_executor.set_managed_position_symbols_provider(
                self.grid_strategy.get_active_position_symbols
            )

        # P0: 注入sqlite_storage到scalping_strategy，用于孤儿持仓恢复与对账
        if self.scalping_strategy and hasattr(self.scalping_strategy, 'set_sqlite_storage'):
            self.scalping_strategy.set_sqlite_storage(self.sqlite_storage)

    def _init_portfolio_and_risk_budget(self):
        """初始化资金分配代理、组合优化、动态分配、相关性/分散化/再平衡、风险预算引擎。"""
        self.allocation_agent = AllocationAgent(self.config, self.trade_journal, self.profit_optimizer, self.account_manager)
        if self.agent_learning_memory is not None:
            self.allocation_agent.set_learning_memory(self.agent_learning_memory)
        if self.strategy_manager is not None:
            self.allocation_agent.set_strategy_manager(self.strategy_manager)
        self.allocation_agent.set_adaptive_controller(self.adaptive_controller)
        logger.info("AllocationAgent initialized for dynamic capital allocation")

        # P0: 初始化策略组合优化引擎（MPT优化、相关性矩阵、VaR、绩效归因、策略组合模板）
        self.portfolio_optimizer = get_portfolio_optimizer(self.config)
        # 将 PortfolioOptimizer 与 AllocationAgent 关联
        self.allocation_agent.set_portfolio_optimizer(self.portfolio_optimizer)

        # P0: 初始化动态资金分配引擎（三级资金池、Kelly公式、优先级瀑布）
        self.dynamic_allocator = get_dynamic_allocator(self.config)
        self.allocation_agent.set_dynamic_allocator(self.dynamic_allocator)
        self.capital_adaptive_allocator.set_strategy_allocation_provider(
            self.dynamic_allocator.get_strategy_allocations
        )
        self.capital_adaptive_allocator.set_strategy_risk_budget_provider(
            self.adaptive_controller.get_risk_budget_status
        )
        logger.info("DynamicAllocator initialized and injected into AllocationAgent")

        # ── 策略协同系统：相关性分析、分散化优化、组合再平衡（需在 RiskBudgetEngine 之前初始化）──
        self.strategy_correlation = StrategyCorrelationAnalyzer(self.config)
        logger.info("StrategyCorrelationAnalyzer initialized for strategy correlation analysis")

        self.diversification_optimizer = DiversificationOptimizer(self.config)
        logger.info("DiversificationOptimizer initialized for portfolio diversification optimization")

        self.portfolio_rebalancer = PortfolioRebalancer(self.config)
        logger.info("PortfolioRebalancer initialized for portfolio rebalancing management")

        # P0: 初始化风险预算引擎（风险分解、风险平价、RAPM、动态预算调整）
        self.risk_budget_engine = get_risk_budget_engine(self.config)
        self.risk_budget_engine.set_portfolio_optimizer(self.portfolio_optimizer)
        self.risk_budget_engine.set_correlation_analyzer(self.strategy_correlation)
        self.risk_budget_engine.set_diversification_optimizer(self.diversification_optimizer)
        logger.info("RiskBudgetEngine initialized for risk budget allocation")

        logger.info("PortfolioOptimizer initialized for portfolio-level optimization")

    def _init_compute_and_capital(self):
        """初始化行情服务、策略计算引擎、资金与仓位管理器。"""
        self.market_data_service = MarketDataService(self.config, self.okx_client, self.redis_cache, alert_manager=self.alert_manager)
        logger.info("MarketDataService initialized for robust market data ingestion")

        # P0: 初始化策略计算引擎（核心收益引擎，高波动捕捉、多策略并行）
        self.strategy_engine = get_strategy_engine(self.config)
        self.strategy_engine.initialize()
        logger.info("StrategyEngine initialized for high-frequency strategy computation")

        # P0: 注入真实仓位源到 StrategyContainer，恢复 P22 状态无漂移校验
        if self.okx_client and hasattr(self.okx_client, "get_positions"):
            self.strategy_engine._strategy_container.set_position_provider(self.okx_client.get_positions)
            logger.info("PositionProvider injected into StrategyContainer (P22 drift verification restored)")

        # 注册策略引擎信号回调（将策略信号传递给信号处理器）
        self.strategy_engine.register_signal_callback(self._on_strategy_signal)
        logger.info("StrategyEngine signal callback registered")

        # P0: 初始化资金与仓位管理器（资金池分区、币种权重、杠杆分级、盈亏再分配、对冲调度）
        self.capital_manager = get_capital_manager(self.config)
        all_symbols = get_all_symbols(self.config)
        trading_capital = float(self.config.get("trading", {}).get("total_capital", 100.0))
        self.capital_manager.initialize(all_symbols, trading_capital)
        # 连接 AdaptiveController 实现风险预算协作
        self.capital_manager.set_adaptive_controller(self.adaptive_controller)
        # r182: 外部资金流后运行期同步资金池基座（入金/出金不再等重启）
        self.account_manager.set_capital_manager(self.capital_manager)
        # P0-2: 注入资金管理器到订单执行器（挂单锁定/成交转用/撤单解锁）
        self.order_executor.set_capital_manager(self.capital_manager)
        logger.info(f"CapitalManager initialized: {len(all_symbols)} symbols, "
                    f"capital={trading_capital:.2f} USDT")

    def _init_risk_gate_and_positions(self, account_info=None):
        """初始化五层风控闸门、持仓管理器、独立风控裁决器、实时风险监控。

        #477：account_info 由 main() 在循环外预取后注入；未注入入口走 resolver 原路径。
        """
        # P0: 初始化五层风控拦截器（事前/事中/持仓实时/单日/紧急熔断）
        self.risk_gate = get_risk_gate(self.config, okx_client=self.okx_client)
        logger.info("RiskGate initialized: 5-layer serial risk control")

        # P0: KillSwitch 状态变更告警回调——运营者能感知全局开仓暂停开关被开启/关闭
        self.risk_gate._kill_switch.register_change_callback(
            lambda action, reason, by: self._on_kill_switch_change(action, reason, by)
        )

        # 持仓同步失败达到阈值时由 RiskGate 冻结新开仓。
        self.position_manager = PositionManager(
            self.config,
            self.okx_client,
            self.sqlite_storage,
            self.redis_cache,
        )
        self.position_manager.set_alert_manager(self.alert_manager)
        self.risk_gate.set_position_manager(self.position_manager)
        # #120：P7-4 判「策略在管 symbol」——注入 PositionManager 到 AdaptiveController
        self.adaptive_controller.set_position_manager(self.position_manager)
        # P0-手动平仓清理链：注册持仓移除回调，触发 OrderExecutor 清理止损/策略/状态
        self.position_manager.on_position_removal(self.order_executor.handle_position_removal)
        # P1: position_ws 通道集成——WS 持仓数据直接驱动 PositionManager 增量更新
        self.okx_client.position_callback = self.position_manager.update_position_from_ws
        # P1: 注入 PositionManager 到 OrderStateSynchronizer，用于对账时检查 WS 同步健康度
        self.order_state_synchronizer.set_position_manager(self.position_manager)
        logger.info("PositionManager initialized and connected to RiskGate + OrderExecutor removal callback + position_ws")

        # S1: 注入 PositionManager 到所有 TrendStrategyBase 子类，激活跨策略持仓相关性检查
        try:
            container = self.strategy_engine._strategy_container
            for strategy in container._strategies.values():
                if hasattr(strategy, "set_position_manager"):
                    strategy.set_position_manager(self.position_manager)
            logger.info("PositionManager injected into all TrendStrategyBase strategies (cross-strategy conflict check)")
        except Exception as e:
            logger.warning(f"Failed to inject PositionManager into strategies: {e}")

        # P1: 注入SQLite存储，持久化风控拦截事件到 risk_events 表（修复审计缺口）
        self.risk_gate.set_sqlite_storage(self.sqlite_storage)
        logger.info("RiskGate SQLite storage injected for risk event persistence")

        # R283: 注入相关性风控模块到 RiskGate，实现开仓前相关性集中度检查
        self.risk_gate.set_correlation_risk_control(self.correlation_risk)
        logger.info("CorrelationRiskControl injected into RiskGate for pre-trade correlation check")

        # P2: 独立风控裁决器——复用六层 RiskGate + traceID 贯穿 + 裁决事件溯源（发布到 EventStore）
        self.risk_adjudicator = RiskAdjudicator(
            risk_gate=self.risk_gate,
            event_bus=self.unified_layer.event_bus,
        )
        logger.info("RiskAdjudicator initialized (independent risk adjudication choke point)")

        # P2: 实时风险监控引擎（保证金率/回撤 fail-closed，R1/R2 线上生效）
        self.risk_monitor = RealTimeRiskMonitor(self.config)
        self.risk_monitor.inject_dependencies(
            okx_client=self.okx_client,
            account_manager=self.account_manager,
            capital_manager=self.capital_manager,
            position_manager=self.position_manager,
            risk_gate=self.risk_gate,
            equity_monitor=self.equity_monitor,
            global_risk=self.global_risk,
        )
        logger.info(
            "RealTimeRiskMonitor initialized and dependencies injected "
            "(#126-b mitigation wired: emergency_stop→L0 KillSwitch, reduce_position→global_risk)"
        )

        # P2: 将 RealTimeRiskMonitor 注入 StrategyEngine，使 R1/R2 风险门控在信号执行前真正生效
        self.strategy_engine.inject_dependencies(risk_monitor=self.risk_monitor)
        logger.info("StrategyEngine: RealTimeRiskMonitor injected for pre-trade risk gate")

        # 启动时立即同步账户权益到 RiskGate，避免 equity=0 导致首次下单误拦截
        # #477：注入优先，未注入才由 resolver 就地取数
        try:
            info = resolve_boot_account_info(account_info, self.okx_client,
                                             site="_init_risk_gate_and_positions")
            if info:
                equity = float(info.get("totalEq", 0))
                if equity > 0:
                    account = self.okx_client._parse_account_info(info)
                    self.risk_gate.update_account_status(
                        equity=equity,
                        available_margin=float(account.available_balance),
                        daily_pnl=float(account.unrealized_pnl),
                        daily_start_equity=equity - float(account.unrealized_pnl)
                    )
                    logger.info(f"RiskGate equity initialized: {equity:.2f}")
        except Exception as e:
            logger.warning(f"Failed to initialize RiskGate equity: {e}")

        # P0: 注入五层风控到订单执行器（通过路径：记录开仓次数/平仓盈亏给L4）
        self.order_executor.set_risk_gate(self.risk_gate)
        logger.info("RiskGate injected into OrderExecutor for L4 trade tracking")

        # P2: 注入独立风控裁决器到订单执行器（下单前最终裁决 + traceID 全链路串联）
        self.order_executor.set_risk_adjudicator(self.risk_adjudicator)
        logger.info("RiskAdjudicator injected into OrderExecutor for final adjudication")

    def _init_decision_engines(self):
        """初始化决策/分析引擎：复盘/合约风险/贡献度/信号质量/协同增强/决策编排/规则/集成/验证。"""
        # P0: 注入风控埋点到OKX客户端（L2事中风控：API频率限流+网络延迟监控）
        self.okx_client.set_risk_callbacks(
            on_api_call=self.risk_gate.record_api_call,
            on_latency=self.risk_gate.record_latency
        )
        logger.info("RiskGate L2 callbacks injected into OKXClient for API rate/latency monitoring")

        # 复盘迭代指导框架引擎（每日复盘+月度迭代）— 必须在 risk_gate 赋值之后
        self.review_engine = ReviewEngine(
            self.config, okx_client=self.okx_client, risk_gate=self.risk_gate,
            trade_journal=self.trade_journal
        )
        self.review_engine.set_callbacks(
            on_daily_review=self._on_daily_review_completed,
            on_monthly_plan=self._on_monthly_plan_generated,
        )
        logger.info("ReviewEngine initialized: daily review + monthly iteration")

        # 激进合约专属风险分析引擎（市场行情+程序技术+策略逻辑三维扫描）
        self.contract_risk_analyzer = ContractRiskAnalyzer(self.config, self.okx_client, self.risk_gate)
        self.contract_risk_analyzer.set_callbacks(
            on_pause_new=self._on_risk_pause_new,
            on_pause_strategy=self._on_risk_pause_strategy,
            on_emergency_close=self._on_risk_emergency_close,
            on_reduce_size=self._on_risk_reduce_size,
            on_adjust_leverage=self._on_risk_adjust_leverage,
        )
        # r186：独立高杠杆短线通道自有持仓（≤通道封顶 20x）不触发合约风控高杠杆/降杠杆告警
        self.contract_risk_analyzer.set_independent_lane_provider(
            lambda: lane_position_ceilings(self.config, getattr(self.trade_journal, "_open_positions", None)))
        logger.info("ContractRiskAnalyzer initialized: 3-dimension risk scan (market/technical/strategy)")

        # 策略贡献度分析引擎（多窗口PnL拆解+健康度+生命周期+资金重分配）
        contrib_cfg = self.config.get("contribution", {})
        if contrib_cfg.get("enabled", True):
            self.contribution_analyzer = get_contribution_analyzer(
                sqlite_storage=self.sqlite_storage,
                trade_journal=self.trade_journal,
                config=self.config,
                okx_client=self.okx_client,
                account_manager=self.account_manager,
            )
            allocations = self.adaptive_controller.get_allocations() if hasattr(self.adaptive_controller, 'get_allocations') else {}
            self.contribution_analyzer.set_dynamic_allocations(allocations)
            logger.info("ContributionAnalyzer initialized: multi-window PnL + lifecycle + health scoring")
            self._contribution_task = None
        else:
            self.contribution_analyzer = None
            logger.info("ContributionAnalyzer disabled")

        # 验证运行器（周度策略验证）
        self.verification_runner = VerificationRunner(self.config)
        logger.info("VerificationRunner initialized")

        self.signal_quality_engine = SignalQualityEngine(self.config, self.market_regime_engine, self.trade_journal)
        logger.info("SignalQualityEngine initialized for multi-factor signal scoring")

        # 注册所有策略到协调器（动态方式，替代硬编码）
        if self.strategy_manager:
            for name, instance in self.strategy_manager.get_all_instances().items():
                if instance is not None:
                    self.strategy_coordinator.register_strategy(name, instance)
            logger.info(f"All strategies registered to StrategyCoordinator from StrategyManager")
        else:
            self.strategy_coordinator.register_strategy("grid", self.grid_strategy)
            self.strategy_coordinator.register_strategy("trend", self.trend_strategy)
            self.strategy_coordinator.register_strategy("scalping", self.scalping_strategy)
            self.strategy_coordinator.register_strategy("arbitrage", self.arbitrage_strategy)
            self.strategy_coordinator.register_strategy("spot_grid", self.spot_grid_strategy)
            self.strategy_coordinator.register_strategy("spot_martingale", self.spot_martingale_strategy)
            logger.info("All strategies registered to StrategyCoordinator (fallback)")

        # ── 策略协同增强组件 ──
        self.signal_hub = SignalAggregationHub(self.config, self.strategy_coordinator)
        logger.info("SignalAggregationHub initialized for multi-strategy signal consolidation")

        self.breaker_linker = CircuitBreakerLinker(self.config, self.strategy_coordinator)
        logger.info("CircuitBreakerLinker initialized for strategy-circuit-breaker coordination")

        self.health_monitor = StrategyHealthMonitor(self.config)
        logger.info("StrategyHealthMonitor initialized for real-time strategy health tracking")

        self.strategy_coordinator.link_signal_hub(self.signal_hub)
        self.strategy_coordinator.link_breaker(self.breaker_linker)
        self.strategy_coordinator.link_health_monitor(self.health_monitor)
        logger.info("Strategy coordinator enhanced components linked successfully")

        # P1-⑥：熔断统一 —— 将策略协调层 CircuitBreakerLinker 注入 GlobalRiskControl
        self.global_risk.set_breaker_linker(self.breaker_linker)

        # P1-①：熔断写路径统一（全量接线）—— L5 紧急熔断与黑天鹅保护也写入同一 linker，
        # linker 成为熔断状态唯一汇聚点；恢复路径统一走 linker.reset()。
        self.risk_gate.set_breaker_linker(self.breaker_linker)
        self.black_swan_protection.set_breaker_linker(self.breaker_linker)
        logger.info("RiskGate.L5 + BlackSwan wired into CircuitBreakerLinker (unified write path)")

        self.decision_coordinator = DecisionCoordinator(self.config)
        self.decision_coordinator.set_account_manager(self.account_manager)
        logger.info("DecisionCoordinator initialized for decision orchestration")

        self.rule_engine = RuleBasedEngine(self.config)
        rule_cfg = self.config.get("rule_engine", {})
        if rule_cfg.get("load_default_templates", True):
            templates = self.rule_engine.load_default_templates()
            logger.info(f"RuleBasedEngine loaded {len(templates)} default rule templates")
        logger.info("RuleBasedEngine initialized for rule-based decision making")

        self.ensemble_maker = EnsembleDecisionMaker()
        enabled_names = self.strategy_manager.get_enabled_strategy_names() if self.strategy_manager else [
            "grid", "trend", "scalping", "arbitrage", "spot_grid", "spot_martingale"
        ]
        for name in enabled_names:
            self.ensemble_maker.register_source(name, weight=1.0, reliability=0.5)
        logger.info(f"EnsembleDecisionMaker initialized with {len(enabled_names)} signal sources")

        self.decision_validator = build_decision_validator(self.config, self.okx_client)
        # P1-①：linker 状态分发 —— 熔断触发/恢复同步到决策层校验，
        # 激活 DecisionValidator._validate_circuit_breaker（原 set_circuit_breaker_state 零调用方死代码）
        self.breaker_linker.register_state_listener(self.decision_validator.set_circuit_breaker_state)

        self.decision_evaluator = DecisionQualityEvaluator(self.config)
        logger.info("DecisionQualityEvaluator initialized for performance tracking")

    def _init_smart_decision_engines(self):
        """初始化分析智能体、置信度校准、智能/ML/RL决策引擎、流水线、决策执行、异常/自愈。"""
        # 企业级智能交易记录分析智能体（市场状态/策略方向/信号质量/ADX确认/分析与优化方向报告）
        self.analysis_agent = IntelligentAnalysisAgent(
            config=self.config,
            trade_journal=self.trade_journal,
            sqlite_storage=self.sqlite_storage,
            market_regime_engine=self.market_regime_engine,
            decision_quality_evaluator=self.decision_evaluator,
            okx_client=self.okx_client,
            historical_analyzer=self.analyzer,
            contribution_analyzer=self.contribution_analyzer,
            strategy_optimizer=self.optimizer,
        )
        logger.info("IntelligentAnalysisAgent initialized for trading record analysis")

        self.confidence_calibrator = ConfidenceCalibrator()
        self.trade_journal.set_confidence_calibrator(self.confidence_calibrator)

        # ── P0: 智能决策核心引擎 ──
        self.intelligent_decision_engine = get_intelligent_decision_engine(self.config)
        self.intelligent_decision_engine.set_ensemble_maker(self.ensemble_maker)
        if self.risk_gate:
            self.intelligent_decision_engine.set_risk_gate(self.risk_gate)
        if self.portfolio_optimizer:
            self.intelligent_decision_engine.set_portfolio_optimizer(self.portfolio_optimizer)
        audit_path = os.path.join(
            self.config.get("data_dir", "./data"),
            self.config.get("decision", {}).get("audit_file", "decision_audit_chain.json")
        )
        self.intelligent_decision_engine.set_audit_persist_path(audit_path)  # #482：load_audit_chain 挪到 Scheduler.start() 首步 to_thread
        logger.info("IntelligentDecisionEngine initialized with audit chain support")

        # r129 B1/1b: 决策审计链事件侧回写（观测语义；update_runtime_state=False，不改判定）
        self.decision_audit_writeback = None
        try:
            from decision.audit_writeback import DecisionAuditWriteback
            _bus = getattr(getattr(self, "unified_layer", None), "event_bus", None)
            if _bus is not None:
                self.decision_audit_writeback = DecisionAuditWriteback(
                    _bus, self.intelligent_decision_engine)
                logger.info("DecisionAuditWriteback subscribed (order/trade events → audit chain)")
            else:
                logger.warning("DecisionAuditWriteback skipped: event bus unavailable")
        except Exception as e:
            logger.warning(f"DecisionAuditWriteback unavailable (observation disabled): {e}")

        # ── P0: 机器学习决策引擎 ──
        ml_cfg = self.config.get("ml_decision", {})
        self.ml_decision_engine = MLDecisionEngine(self.config) if ml_cfg.get("enabled", True) else None
        if self.ml_decision_engine:
            logger.info(
                f"MLDecisionEngine initialized: model={self.ml_decision_engine._model_id}, "
                f"enabled={self.ml_decision_engine._enabled}"
            )
        else:
            logger.info("MLDecisionEngine disabled per config")

        # ── P0: 强化学习智能体 ──
        rl_cfg = self.config.get("rl_agent", {})
        self.rl_agent = get_rl_agent(self.config) if rl_cfg.get("enabled", True) else None
        if self.rl_agent:
            if self.agent_learning_memory is not None:
                self.rl_agent.set_learning_memory(self.agent_learning_memory)
            logger.info(
                f"TradingRLAgent '{self.rl_agent.name}' initialized: "
                f"mode={self.rl_agent.mode.value}, epsilon={self.rl_agent._epsilon:.3f}"
            )
            if hasattr(self, 'market_regime_engine') and self.market_regime_engine:
                self.rl_agent.set_regime_engine(self.market_regime_engine)
                logger.info("MarketRegimeEngine injected into TradingRLAgent")
            if hasattr(self, 'order_executor') and self.order_executor:
                self.order_executor.set_rl_agent(self.rl_agent)
        else:
            logger.info("TradingRLAgent disabled per config")

        self.pipeline_orchestrator = PipelineOrchestrator(self.config)
        logger.info("PipelineOrchestrator initialized for trading pipeline management")

        self.signal_pipeline = SignalProcessingPipeline(
            self.config,
            quality_engine=self.signal_quality_engine,
            regime_engine=self.market_regime_engine,
            strategy_coordinator=self.strategy_coordinator,
        )
        logger.info("SignalProcessingPipeline initialized for signal processing")

        self.decision_executor = DecisionExecutor(
            self.config,
            order_executor=self.order_executor,
            decision_validator=self.decision_validator,
            confidence_calibrator=self.confidence_calibrator,
        )
        logger.info("DecisionExecutor initialized for decision execution")

        self.anomaly_detector = AnomalyDetector(self.config)
        self.anomaly_detector.register_detector(PriceSpikeDetector(self.config))
        self.anomaly_detector.register_detector(VolumeSurgeDetector(self.config))
        self.anomaly_detector.register_detector(OrderFailureRateDetector(self.config))
        self.anomaly_detector.register_detector(LatencySpikeDetector(self.config))
        self.anomaly_detector.register_detector(SignalFrequencyDetector(self.config))
        self.anomaly_detector.register_detector(PNLDropDetector(self.config))
        logger.info("AnomalyDetector initialized with 6 anomaly detectors")

        self.recovery_handler = RecoveryHandler(self.config)
        logger.info("RecoveryHandler initialized for automated recovery")

        # ── 运维自愈闭环协调器（监控告警 → 根因分析 → 自动恢复 → 反馈）──
        ops_self_heal_cfg = self.config.get("ops_self_heal") or {}
        self.ops_self_heal = None
        if ops_self_heal_cfg.get("enabled", False):
            from core.ops_self_heal import OpsSelfHealCoordinator
            self.ops_self_heal = OpsSelfHealCoordinator(
                anomaly_detector=self.anomaly_detector,
                recovery_handler=self.recovery_handler,
                alert_manager=self.alert_manager,
                config=ops_self_heal_cfg,
            )
            logger.info("OpsSelfHealCoordinator initialized (ops_self_heal.enabled=true)")
        else:
            logger.debug("OpsSelfHealCoordinator disabled (ops_self_heal.enabled=false)")

    def _init_order_lifecycle_and_learning(self):
        """初始化订单生命周期/执行监控/算法订单、恢复链接、流水线、学习/参数/状态/知识组件。"""
        # ── P0: 订单生命周期管理器 ──
        self.order_lifecycle = OrderLifecycleManager(self.config)
        self.order_lifecycle.set_timeout_order_handler(
            self.order_executor._confirm_lifecycle_timeout
        )
        self.order_lifecycle.set_alert_manager(self.alert_manager)
        logger.info("OrderLifecycleManager initialized for order lifecycle tracking")

        # ── P0: 执行监控器 ──
        self.execution_monitor = ExecutionMonitor(self.config)
        logger.info("ExecutionMonitor initialized for real-time latency/throughput/SLA tracking")

        # ── P0: 算法订单执行系统 ──
        algo_cfg = self.config.get("algo_orders", {})
        if algo_cfg.get("enabled", True):
            # 智能订单路由器（注册默认场所 + 注入OKX客户端用于实时行情）
            self.smart_order_router = SmartOrderRouter(self.config)
            self.smart_order_router.setup_default_venues(okx_client=self.okx_client)
            logger.info("SmartOrderRouter initialized with default venues and real-time market data capability")

            # 算法执行器
            self.twap_executor = TWAPExecutor(self.config)
            self.vwap_executor = VWAPExecutor(self.config)
            self.vwap_executor.set_okx_client(self.okx_client)
            self.iceberg_executor = IcebergOrderExecutor(self.config)
            self.dark_pool_router = DarkPoolRouter(self.config)
            logger.info("Algo executors initialized: TWAP, VWAP, Iceberg, DarkPool")

            # 算法执行引擎（注册执行器）
            self.algo_execution_engine = AlgoExecutionEngine(self.config)
            self.algo_execution_engine.register_executor(AlgoOrderType.TWAP, self.twap_executor)
            self.algo_execution_engine.register_executor(AlgoOrderType.VWAP, self.vwap_executor)
            self.algo_execution_engine.register_executor(AlgoOrderType.ICEBERG, self.iceberg_executor)
            # 注入外部依赖
            self.algo_execution_engine.set_order_executor(self.order_executor)
            self.algo_execution_engine.set_okx_client(self.okx_client)
            logger.info("AlgoExecutionEngine initialized with 3 executors registered")

            # 执行质量监控器
            self.execution_quality_monitor = EnhancedExecutionQualityMonitor(self.config)
            # 注入到订单执行器，实现自动化执行质量记录
            self.order_executor.set_execution_quality_monitor(self.execution_quality_monitor)
            logger.info("ExecutionQualityMonitor initialized and hooked into OrderExecutor")
        else:
            self.smart_order_router = None
            self.algo_execution_engine = None
            self.execution_quality_monitor = None
            logger.info("Algo orders system disabled")

        # ── 关联恢复处理器与熔断器 ──
        self.recovery_handler.set_circuit_breaker(self.emergency_cb if hasattr(self, 'emergency_cb') else None)
        self.recovery_handler.set_alert_manager(self.alert_manager)
        self.recovery_handler.set_okx_client(self.okx_client)

        self.pipeline_orchestrator.register_stage_handlers({
            PipelineStage.SIGNAL_RECEIVE: [self._handle_signal_receive],
            PipelineStage.SIGNAL_VALIDATION: [self._handle_signal_validation],
            PipelineStage.DECISION_MAKING: [self._handle_decision_making],
            PipelineStage.ORDER_GENERATION: [self._handle_order_generation],
            PipelineStage.ORDER_PLACEMENT: [self._handle_order_placement],
            PipelineStage.EXECUTION_MONITORING: [self._handle_execution_monitoring],
            PipelineStage.SETTLEMENT: [self._handle_settlement],
        })
        logger.info("Pipeline stage handlers registered")

        self.pipeline_orchestrator.set_event_bus(self.unified_layer.event_bus)
        logger.info("EventBus injected into PipelineOrchestrator for lifecycle event sourcing")

        self.online_learner = OnlineLearner(self.config)
        logger.info("OnlineLearner initialized for real-time learning")

        self.parameter_adaptor = ParameterAdaptor(self.config)
        logger.info("ParameterAdaptor initialized for adaptive parameter adjustment")

        self.strategy_evolver = StrategyEvolver(self.config)
        logger.info("StrategyEvolver initialized for strategy evolution")

        self.market_regime_detector = MarketRegimeDetector(self.config)
        logger.info("MarketRegimeDetector initialized for adaptive market state detection")
        self.stop_loss_manager.set_market_regime_detector(self.market_regime_detector)

        # RegimeArbiter：融合主引擎+检测器输出，统一注入所有下游（含止损）
        try:
            from services.regime_arbiter import RegimeArbiter
            # #269（第70轮）：冲突证据面必须走权威 data_dir（旧默认是 CWD 相对量，#242/#264 同族）
            _arbiter_cfg = dict(self.config.get("regime_arbiter", {}) or {})
            _arbiter_cfg.setdefault("data_dir", resolve_data_dir(self.config, "RegimeArbiter"))
            self.regime_arbiter = RegimeArbiter(
                main_engine=self.market_regime_engine,
                detector=self.market_regime_detector,
                config=_arbiter_cfg,
            )
            logger.info(
                f"#269 RegimeArbiter conflict log 权威路径={self.regime_arbiter._conflict_log} "
                f"rotate_keep={self.regime_arbiter._conflict_log_keep} "
                f"max_bytes={self.regime_arbiter._conflict_log_max_bytes} "
                f"repeat_suppress_s={self.regime_arbiter._repeat_suppress_seconds}"
            )
            self.market_regime_engine.set_regime_arbiter(self.regime_arbiter)
            self.market_regime_engine.set_detector(self.market_regime_detector)
            self.stop_loss_manager.set_regime_arbiter(self.regime_arbiter)
            logger.info("RegimeArbiter initialized and injected into main engine and StopLossManager")
        except Exception as e:
            self.regime_arbiter = None
            self.market_regime_engine.set_detector(self.market_regime_detector)
            logger.warning(f"RegimeArbiter assembly failed (degraded): {e}")

        self.knowledge_base = KnowledgeBase(self.config)
        logger.info("KnowledgeBase initialized for trading experience storage")

        self.meta_learner = MetaLearner(self.config)
        logger.info("MetaLearner initialized for cross-strategy learning transfer")

        self.performance_feedback = PerformanceFeedback(self.config)
        logger.info("PerformanceFeedback initialized for strategy performance evaluation")

    def _init_parameter_optimization(self):
        """初始化参数优化编排器、回测引擎、自动寻优闭环、知识库链接。"""
        # ── P0: 统一参数优化编排器 ──
        param_opt_cfg = self.config.get("parameter_optimization", {})
        if param_opt_cfg.get("enabled", True):
            self.param_optimizer = ParameterOptimizationOrchestrator(self.config)
            # 默认占位适应度函数，实际优化时由 _run_param_optimization 注入真实回测评估函数
            self.param_optimizer.set_fitness_fn(
                lambda params: 0.0  # placeholder, replaced at runtime
            )
            self.backtest_engine = BacktestEngine(self.config)
            logger.info(
                f"ParameterOptimizationOrchestrator initialized: "
                f"strategy={self.param_optimizer._default_strategy.value}"
            )
        else:
            self.param_optimizer = None
            self.backtest_engine = None
            logger.info("ParameterOptimizationOrchestrator disabled per config")

        # ── 自动寻优闭环协调器（参数优化 → 回测 → 上线 → 反馈调参）──
        self.auto_optimization = None
        try:
            from core.auto_optimization_loop import AutoOptimizationCoordinator
            self.auto_optimization = AutoOptimizationCoordinator(
                param_optimizer=self.param_optimizer,
                optimizer=self.optimizer,
                performance_feedback=self.performance_feedback,
                recommendation_builder=self._build_param_opt_recommendation,
                config=self.config.get("auto_optimization", {}),
            )
            logger.info("AutoOptimizationCoordinator initialized for auto optimization closed loop")
        except Exception as e:
            self.auto_optimization = None
            logger.warning(f"AutoOptimizationCoordinator assembly failed (degraded): {e}")

        # P0: 将知识库链接到在线学习器，实现经验闭环
        self.online_learner.set_knowledge_base(self.knowledge_base)
        logger.info("KnowledgeBase linked to OnlineLearner")

    def _init_signal_chain(self):
        """初始化信号处理链：SignalProcessor、RegimeGate、感知闭环、自适应 TP/SL 与仓位、各类注入。"""
        self.signal_processor = SignalProcessor(
            self.config,
            global_risk=self.global_risk,
            strategy_risk=self.strategy_risk,
            order_executor=self.order_executor,
            alert_manager=self.alert_manager,
            trade_journal=self.trade_journal,
            adaptive_controller=self.adaptive_controller,
            profit_optimizer=self.profit_optimizer,
            account_manager=self.account_manager,
        )
        # 开仓全链路拒单溯源：注入事件总线，信号层丢弃时发布 SIGNAL_REJECTED
        self.signal_processor.set_event_bus(self.unified_layer.event_bus)
        logger.info("SignalProcessor initialized with service layer")

        self.signal_normalizer = SignalNormalizer(self.config)
        logger.info("SignalNormalizer initialized for signal standardization")
        self.signal_processor.set_regime_engine(self.market_regime_engine)
        self.signal_processor.set_quality_engine(self.signal_quality_engine)
        self.signal_processor.set_coordinator(self.strategy_coordinator)
        self.signal_processor.set_normalizer(self.signal_normalizer)
        wire_agi_signal_chain(self, build_copy_position_analysis(self))
        # P1-① 熔断读路径接线：linker 阻断状态在信号入口消费（开仓阻断、平仓穿透）
        self.signal_processor.set_breaker_linker(self.breaker_linker)

        # P1: L0 市场状态总门控 - 在信号进入审计前按 regime 硬过滤不匹配开仓信号
        from services.regime_gate import RegimeGate
        self.regime_gate = RegimeGate(
            self.market_regime_engine,
            whitelist_provider=lambda: self.intelligent_agent.get_whitelisted_symbols(),
            config=self.config.get("regime_gate", {}),
            regime_arbiter=getattr(self, "regime_arbiter", None),
        )
        self.signal_processor.set_regime_gate(self.regime_gate)
        logger.info("RegimeGate (L0) initialized and injected into SignalProcessor")

        # 感知侧闭环：Regime识别门控 + 信号质量 统一感知决策（串成信号级感知闭环）
        self.signal_perception_loop = None
        try:
            from core.signal_perception_loop import SignalPerceptionCoordinator
            self.signal_perception_loop = SignalPerceptionCoordinator(
                regime_engine=self.market_regime_engine,
                regime_gate=self.regime_gate,
                quality_engine=self.signal_quality_engine,
                config=self.config,
            )
            self.signal_processor.set_perception_loop(self.signal_perception_loop)
            logger.info("SignalPerceptionCoordinator (perception loop) initialized and injected into SignalProcessor")
        except Exception as e:
            self.signal_perception_loop = None
            logger.warning(f"SignalPerceptionCoordinator assembly failed (degraded): {e}")

        self.signal_processor.set_decision_components(
            decision_coordinator=self.decision_coordinator,
            rule_engine=self.rule_engine,
            ensemble_maker=self.ensemble_maker,
            decision_validator=self.decision_validator,
            decision_evaluator=self.decision_evaluator,
            confidence_calibrator=self.confidence_calibrator,
        )
        self.adaptive_controller.set_regime_engine(self.market_regime_engine)

        # P0: 统一自适应止损止盈引擎（融合波动率+市场状态+策略表现+盈亏，收敛分散 TP/SL 逻辑）
        self.adaptive_tp_sl_engine = AdaptiveTpSlEngine(self.config, regime_engine=self.market_regime_engine)
        self.adaptive_controller.set_adaptive_tp_sl_engine(self.adaptive_tp_sl_engine)
        self.order_executor.set_adaptive_tp_sl_engine(self.adaptive_tp_sl_engine)
        # P1-5: 注入自适应TP/SL引擎到条件单管理器，用于心跳恢复时使用当前自适应TP水平
        self.conditional_order_manager.set_adaptive_tp_sl_engine(self.adaptive_tp_sl_engine)
        # r185：心跳补挂 SL/TP 只对引擎台账自有仓生效（手动/框架外仓不替它挂单）
        self.conditional_order_manager.set_engine_book_provider(self.global_risk.engine_book_symbols)
        logger.info("AdaptiveTpSlEngine initialized and injected into AdaptiveController + OrderExecutor")

        # P0: 统一自适应仓位引擎（融合 Kelly + 权益模式 + 信号 + 波动率 + 策略资金占比 + tier + 杠杆）
        self.adaptive_position_sizer = AdaptivePositionSizer(self.config)
        self.adaptive_controller.set_adaptive_position_sizer(self.adaptive_position_sizer)
        logger.info("AdaptivePositionSizer initialized and injected into AdaptiveController")

        # P0: 把统一仓位引擎接入下单链路（开仓信号统一计算仓位，收敛分散口径）
        self.signal_processor.set_position_sizing_provider(self._compute_unified_position_size)
        logger.info("AdaptivePositionSizer wired into SignalProcessor order chain (unified sizing)")

        self.signal_processor.set_capital_allocator(self.capital_adaptive_allocator)
        logger.info("CapitalAdaptiveAllocator wired into SignalProcessor (focused allocation gate)")

        logger.info("Smart decision engines and decision system components injected into SignalProcessor and AdaptiveController")

        self.signal_processor.set_pipeline_components(
            anomaly_detector=self.anomaly_detector,
            recovery_handler=self.recovery_handler,
        )
        logger.info("Trading pipeline components injected into SignalProcessor")

        # P0: 注入执行监控器到信号处理器，实现端到端延迟/SLA 追踪埋点
        self.signal_processor.set_execution_monitor(self.execution_monitor)
        logger.info("ExecutionMonitor injected into SignalProcessor")

        # P0: 注入智能决策引擎到信号处理器（决策上下文丰富化、审计记录、异常检测）
        self.signal_processor.set_intelligent_decision_engine(self.intelligent_decision_engine)
        logger.info("IntelligentDecisionEngine injected into SignalProcessor")

        # P0: 注入 ML 决策引擎到信号处理器（实时置信度 soft 修正，fail-open）
        self.signal_processor.set_ml_decision_engine(self.ml_decision_engine)
        logger.info("MLDecisionEngine injected into SignalProcessor (real-time confidence correction)")

        # P0: 注入五层风控拦截器到信号链路（L5→L4→L1→L2→L3 串行校验）
        self.signal_processor.set_risk_gate(self.risk_gate)
        logger.info("RiskGate (5-layer serial risk control) injected into SignalProcessor")

        # P2: 注入独立风控裁决器到信号链路（信号级裁决 + traceID 生成贯穿全链路）
        self.signal_processor.set_risk_adjudicator(self.risk_adjudicator)
        logger.info("RiskAdjudicator injected into SignalProcessor for signal-level adjudication")

        # P1: 注入相关性风控到信号链路（开仓前检查同向高相关集中度）
        self.signal_processor.set_correlation_risk(self.correlation_risk)
        logger.info("CorrelationRiskControl injected into SignalProcessor for pre-trade correlation check")

        # P1: 注入组合再平衡器到信号链路（总敞口硬限制门控）
        self.signal_processor.set_portfolio_rebalancer(self.portfolio_rebalancer)
        logger.info("PortfolioRebalancer injected into SignalProcessor for exposure limit check")

    def _init_monitoring_and_compute(self):
        """初始化交易恢复、P2 监控告警组件、算力调度器、循环周期配置。"""
        self.trading_recovery = TradingRecoveryService(self.config, okx_client=self.okx_client)
        logger.info("TradingRecoveryService initialized for automatic trading recovery")

        # 初始化P2级监控告警组件
        self.notification_manager = NotificationManager(self.config.get("notifications", {}))
        self.alert_registry = get_alert_registry()
        self.health_scorer = HealthScorer(self.config)
        self.auto_recovery = AutoRecovery(self.config, self.alert_manager)
        # 注入依赖：strategy_coordinator 使 RESET_STATE 动作能真正恢复策略状态，
        # okx_client 供持仓一致性检查使用；缺失会导致这些恢复动作静默失效
        self.auto_recovery.set_dependencies(
            strategy_coordinator=self.strategy_coordinator,
            okx_client=self.okx_client,
            redis_cache=self.redis_cache,
        )
        self.metrics_collector = get_metrics_collector()
        logger.info("P2 monitoring components initialized: AlertRegistry, HealthScorer, AutoRecovery, MetricsCollector")

        # P0: 算力动态调度器（高波动提升优先级，低波动/CPU过载降频，适配本地7×24小时运行）
        self.compute_scheduler = get_compute_scheduler(self.config)
        # 注入到 StrategyEngine（统一分发到 IndicatorEngine + StrategyContainer）
        try:
            self.strategy_engine.set_compute_scheduler(self.compute_scheduler)
        except Exception as e:
            logger.warning(f"Failed to inject ComputeScheduler into StrategyEngine: {e}")
        # 为所有交易对注册到调度器
        try:
            for sym in get_all_symbols(self.config):
                self.compute_scheduler.register_symbol(sym)
        except Exception as e:
            logger.debug(f"ComputeScheduler symbol registration error: {e}")
        logger.info("ComputeScheduler initialized and injected into StrategyEngine")

        # P0: 循环周期可调（CPU过载降频时通过 set_loop_intervals 动态延长，保护本地设备）
        loop_cfg = self.config.get("scheduler_intervals", {})
        self._loop_intervals = {
            "position_risk_monitor": loop_cfg.get("position_risk_monitor", 5),       # 持仓风控（实时性要求高）
            "health_scoring": loop_cfg.get("health_scoring", 30),
            "auto_recovery": loop_cfg.get("auto_recovery", 60),
            "monitoring": loop_cfg.get("monitoring", 300),
            "analysis": loop_cfg.get("analysis", 3600),
            "optimization": loop_cfg.get("optimization", 86400),
            "verification": loop_cfg.get("verification", 86400 * 7),
            "learning": loop_cfg.get("learning", 300),
            "compute_feedback": loop_cfg.get("compute_feedback", 10),  # CPU/算力反馈循环
            "contract_risk_scan": loop_cfg.get("contract_risk_scan", 30),  # 合约风险扫描循环
            "decision_coordinator": loop_cfg.get("decision_coordinator", 5),  # 决策协调器处理循环（5秒足够，降低CPU）
            "algo_orders_maintenance": loop_cfg.get("algo_orders_maintenance", 60),  # 算法订单维护循环
            "compliance_check": loop_cfg.get("compliance_check", 3600),  # P22-8: 合规红线检查循环
            "intelligent_analysis": loop_cfg.get("intelligent_analysis", 21600),  # 智能交易记录分析（6小时）
            "param_optimization": loop_cfg.get("param_optimization", 86400 * 7),  # 参数优化循环（周）
            "param_optimization_first_delay": loop_cfg.get("param_optimization_first_delay", 3600),  # 参数优化首跑延迟
            "agi_orchestrator": loop_cfg.get("agi_orchestrator", 300),  # 量化AGI自治协调器循环
            "ops_self_heal": loop_cfg.get("ops_self_heal", 60),  # 运维自愈闭环循环
            "top_level_agi": loop_cfg.get("top_level_agi", 60),  # 顶层AGI跨闭环联动循环
        }
        logger.info(f"Scheduler loop intervals configured: {self._loop_intervals}")

    def _init_compliance_and_agi(self):
        """初始化合规检查器、CPU 绑定、统一自治协调器与顶层 AGI 编排器。"""
        # P22-8: 初始化生产级红线合规检查器
        self.compliance_checker = ComplianceChecker(
            self.config,
            okx_client=self.okx_client,
            trade_journal=self.trade_journal,
            account_manager=self.account_manager,
            redis_cache=self.redis_cache,
            scheduler=self,
        )
        logger.info("P22-8: ComplianceChecker initialized in scheduler")

        # P3-3: 自动恢复时间戳（防止重复触发）
        self._last_auto_recovery_ts = datetime.min

        self._bind_cpu_cores()

        # ── 统一自治协调器（可选装配，默认关闭）──
        agi_cfg = self.config.get("agi_orchestrator") or {}
        self.agi_orchestrator = None
        self.restricted_execution_channel = None
        if agi_cfg.get("enabled", False):
            try:
                from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
                from core.restricted_execution_channel import RestrictedExecutionChannel
                self.agi_orchestrator = QuantAGIOrchestrator(
                    config=self.config,
                    regime_engine=getattr(self, "market_regime_engine", None),
                    contribution_analyzer=getattr(self, "contribution_analyzer", None),
                    capital_allocator=getattr(self, "capital_adaptive_allocator", None),
                    dynamic_allocator=getattr(self, "dynamic_allocator", None),
                    account_manager=getattr(self, "account_manager", None),
                    equity_monitor=getattr(self, "equity_monitor", None),
                    strategy_correlation=getattr(self, "strategy_correlation", None),
                    regime_arbiter=getattr(self, "regime_arbiter", None),
                    rl_agent=getattr(self, "rl_agent", None),
                    okx_client=getattr(self, "okx_client", None),
                )
                if self.strategy_manager is not None:
                    self.agi_orchestrator.set_deployable_strategy_names_provider(
                        self.strategy_manager.get_enabled_strategy_names
                    )
                self.agi_orchestrator.set_strategy_health_provider(
                    self._agi_strategy_health_snapshot
                )
                self.agi_orchestrator.set_opening_readiness_provider(
                    self._agi_opening_readiness_snapshot
                )
                self.agi_orchestrator.set_capital_reconciliation_provider(
                    self._agi_capital_reconciliation_snapshot
                )
                self.agi_orchestrator.set_capital_utilization_provider(
                    self._agi_capital_utilization_snapshot
                )
                self.agi_orchestrator.set_allocation_weights_provider(
                    self._agi_allocation_weights_snapshot
                )
                from orchestration.quant_agi_orchestrator._r288_stale_target_cleanup import clear_agi_target
                self.agi_orchestrator.set_allocation_target_clearer(lambda s, r="": clear_agi_target(getattr(self, "adaptive_controller", None), s, r))
                self.restricted_execution_channel = RestrictedExecutionChannel(
                    event_store=getattr(self, "event_store", None),
                    alert_manager=getattr(self, "alert_manager", None),
                    pending_path=agi_cfg.get("pending_path", "data/agi_pending_actions.json"),
                    idle_cash_deployer=self._idle_cash_deployer,
                    autonomous=bool(agi_cfg.get("autonomous", False)),
                    reallocate_deployer=self._reallocate_deployer,
                    kill_switch_check=self._is_kill_switch_active,
                    close_position_deployer=self._close_position_deployer,
                    param_adjust_deployer=self._param_adjust_deployer,
                    strategy_pause_deployer=self._strategy_pause_deployer,
                    strategy_resume_deployer=self._strategy_resume_deployer,
                    always_require_confirmation=agi_cfg.get("always_require_confirmation", ["reallocate"]),
                    pending_ttl_seconds=agi_cfg.get("pending_action_ttl_seconds", 86400),
                )
                self.agi_orchestrator.set_pending_actions_provider(
                    self._agi_pending_actions_snapshot
                )
                logger.info("QuantAGIOrchestrator assembled (agi_orchestrator.enabled=true)")
            except Exception as e:
                self.agi_orchestrator = None
                self.restricted_execution_channel = None
                logger.warning(f"QuantAGIOrchestrator assembly failed (degraded): {e}")
        else:
            logger.debug("QuantAGIOrchestrator disabled (agi_orchestrator.enabled=false)")

        if self.agi_orchestrator is not None:
            self.signal_processor.set_bear_case_open_gate(
                self.agi_orchestrator.get_bear_case_open_block_reason
            )
            logger.info("AGI bear-case opening gate injected into SignalProcessor")
            try:
                from dashboard_api import inject_dashboard_dependencies
                inject_dashboard_dependencies(
                    okx_client=self.okx_client,
                    capital_manager=self.capital_manager,
                    state_manager=self.state_manager,
                    account_manager=self.account_manager,
                    strategy_manager=self.strategy_manager,
                    agi_orchestrator=self.agi_orchestrator,
                )
            except Exception as e:
                logger.warning(f"DashboardEngine dependency injection failed (degraded): {e}")

        # ── 顶层 AGI 编排器（跨闭环联动：聚合四闭环状态 → 联动诊断）──
        top_agi_cfg = self.config.get("top_level_agi") or {}
        self.top_level_agi = None
        if top_agi_cfg.get("enabled", False):
            try:
                from core.top_level_agi import TopLevelAGICoordinator
                self.top_level_agi = TopLevelAGICoordinator(
                    quant_agi=getattr(self, "agi_orchestrator", None),
                    perception=getattr(self, "signal_perception_loop", None),
                    ops_self_heal=getattr(self, "ops_self_heal", None),
                    auto_optimization=getattr(self, "auto_optimization", None),
                    learning_memory=self.agent_learning_memory,
                    config=top_agi_cfg,
                )
                if self.agi_orchestrator is not None:
                    self.agi_orchestrator.set_top_level_linkage_provider(
                        self._agi_top_level_linkage_snapshot
                    )
                logger.info("TopLevelAGICoordinator assembled (top_level_agi.enabled=true)")
            except Exception as e:
                self.top_level_agi = None
                logger.warning(f"TopLevelAGICoordinator assembly failed (degraded): {e}")
        else:
            logger.debug("TopLevelAGICoordinator disabled (top_level_agi.enabled=false)")
