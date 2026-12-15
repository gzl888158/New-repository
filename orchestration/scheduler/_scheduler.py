"""交易系统核心调度器，负责初始化并编排各交易组件、风控模块与主运行循环。"""
import asyncio
from typing import Dict, Any
from loguru import logger

from orchestration.scheduler._task_infra import TaskInfraMixin
from orchestration.scheduler._signal_pipeline import SignalPipelineMixin
from orchestration.scheduler._risk_monitor import RiskMonitorMixin
from orchestration.scheduler._risk_gate_sync import RiskGateSyncMixin
from orchestration.scheduler._monitoring import MonitoringMixin
from orchestration.scheduler._manual_protection import ManualProtectionMixin
from orchestration.scheduler._analysis import AnalysisMixin
from orchestration.scheduler._decision_loops import DecisionLoopsMixin
from orchestration.scheduler._agi_orchestrator import AGIOrchestratorMixin

from orchestration.scheduler._config_builder import ConfigBuilderMixin
from orchestration.scheduler._authorization_chain import AuthorizationChainMixin


class TradingScheduler(
    ConfigBuilderMixin,
    TaskInfraMixin,
    SignalPipelineMixin,
    RiskMonitorMixin,
    RiskGateSyncMixin,
    MonitoringMixin,
    ManualProtectionMixin,
    AnalysisMixin,
    DecisionLoopsMixin,
    AGIOrchestratorMixin,
    AuthorizationChainMixin,
):
    def __init__(self, config: Dict[str, Any], boot_account_info=None,
                 risk_controls_account_info=None, risk_gate_account_info=None):
        self.config = config
        self.position_manager = None

        self._init_infrastructure()

        # #471：boot 权益由 main() 在循环外预取后注入，装配阶段不再阻塞等 REST
        self._init_accounting_and_alerting(boot_account_info=boot_account_info)

        self._init_risk_controls(account_info=risk_controls_account_info)

        self._init_order_execution()

        self._init_order_safety_components()

        self._init_analysis_components()

        self._init_strategy_manager()

        self._init_portfolio_and_risk_budget()

        self._init_compute_and_capital()

        self._init_risk_gate_and_positions(account_info=risk_gate_account_info)

        self._init_decision_engines()

        self._init_smart_decision_engines()

        self._init_order_lifecycle_and_learning()

        self._init_parameter_optimization()

        self._init_signal_chain()

        self._init_monitoring_and_compute()

        self._init_compliance_and_agi()

    async def start(self):
        logger.info("Initializing Trading Scheduler...")
        await asyncio.to_thread(self.intelligent_decision_engine.load_audit_chain)  # #482：审计链 5.2 MB 读盘搬离循环
        await asyncio.to_thread(self.trade_cost_analyzer.prefetch_fee)  # #483：费率预取 REST 搬离循环
        await self._health_check()
        # P2: 启动统一抽象层
        await self.unified_layer.start()

        # P2: 启动状态持久化
        await self.state_manager.start_persistence()

        # 强化自适应智能体：启动指标流水线（聚合/快照/健康检查后台循环）
        if getattr(self, 'metrics_pipeline', None) is not None:
            await self.metrics_pipeline.start()
            logger.info("MetricsPipeline started")

        # P2: 启动APM监控
        await self.apm_monitor.start_monitoring()

        await self.global_risk.start()
        await self.notebook_fallback.start()
        await self.performance_monitor.start()
        await self.account_manager.start()
        await self.equity_monitor.start()
        await self.trade_journal.start()
        if self.position_manager is not None:
            await self.position_manager.start()
        await self.adaptive_controller.start()
        await self.allocation_agent.start()
        await self.risk_monitor.start()

        await self.market_regime_engine.start()
        logger.info("MarketRegimeEngine started for real-time market state monitoring")

        # r129 B1/1a: 全局趋势扫描（默认 off；enabled 时启动 60s 只读扫描循环）
        try:
            if getattr(self, "market_trend_scanner", None) is not None:
                await self.market_trend_scanner.start()
        except Exception as _ts_err:
            logger.warning(f"TrendScanner start failed (observation degraded): {_ts_err}")

        await self.strategy_coordinator.start()
        logger.info("StrategyCoordinator started for strategy collaboration")

        # 启动协调循环（问题检测与自动修复）
        await self.strategy_coordinator.start_coordination_loop()
        logger.info("StrategyCoordinator coordination loop started for automatic issue detection and resolution")
        self._register_task("pnl_reconciler", self.pnl_reconciler.start())
        self._register_task("correlation_risk", self.correlation_risk.start())
        from services.copy_position_analysis import register_copy_position_task
        register_copy_position_task(self)
        await self.black_swan_protection.start()
        logger.info("BlackSwanProtection started for extreme market monitoring")

        await self._subscribe_market_data()

        await self.order_executor.start()

        # ── 重启挂单丢失修复：启动强制同步（双向比对，通过后才开放下单闸门） ──
        if getattr(self, "order_startup_synchronizer", None) is not None:
            sync_result = await self.order_startup_synchronizer.run()
            if not sync_result.get("ok"):
                logger.critical(f"[order_persistence] 启动同步未通过，暂停新委托: {sync_result.get('error')}")
            else:
                logger.info("[order_persistence] 启动同步通过，下单闸门已开放")
            # 巡检无条件启动：dirty_orders 只有巡检能自愈并重开闸门，挂在成功分支=闸门永久关闭
            if getattr(self, "order_patrol", None) is not None:
                self._register_task("order_patrol", self.order_patrol.run_loop())
                logger.info("[order_persistence] OrderPatrolService started")

        # 启动条件单管理器（补挂失败处理、交易所同步）
        await self.conditional_order_manager.start()
        logger.info("ConditionalOrderManager started")

        # 启动挂单时效管理器（检测超时挂单、智能重定价）
        await self.stale_order_manager.start()
        logger.info("StaleOrderManager started")

        # 启动统一数据清理引擎（定期清理DB/文件/内存/Redis）
        await self.data_cleaner.start()
        logger.info("DataCleaner started")

        # 启动过期残留自动清理器（定时+阈值触发；白名单审计数据只归档绝不删除）
        if getattr(self.residue_cleaner, "enable_cleaner", False):
            self._register_task("expired_residue_cleaner", self.residue_cleaner.run_loop())
            logger.info("ExpiredResidueCleaner started")
        else:
            logger.info("ExpiredResidueCleaner disabled, skip start")

        # 通过策略管理器按依赖顺序统一启动所有已启用策略
        if self.strategy_manager:
            start_results = await self.strategy_manager.start_all(ordered=True)
            started = sum(1 for v in start_results.values() if v)
            logger.info(f"StrategyManager: {started}/{len(start_results)} strategies started")
        else:
            if self.grid_strategy: await self.grid_strategy.start()
            if self.trend_strategy: await self.trend_strategy.start()
            if self.scalping_strategy: await self.scalping_strategy.start()
            if self.arbitrage_strategy: await self.arbitrage_strategy.start()
            if self.spot_grid_strategy: await self.spot_grid_strategy.start()
            if self.spot_martingale_strategy: await self.spot_martingale_strategy.start()

        # 配置信号路由（必须在策略启动后执行）
        self._setup_signal_routing()

        # 注册持仓清理回调（处理51169无持仓错误时自动清理策略状态）
        if self.scalping_strategy is not None:
            self.order_executor.register_position_cleanup_callback(self.scalping_strategy.cleanup_position)
            self.order_executor.register_fill_callback(self.scalping_strategy.on_order_filled)  # ghost_close 专项 Phase 1: 成交回执桥
            logger.info("Position cleanup callbacks registered for scalping strategy")
        else:
            logger.info("Scalping strategy disabled, skipping cleanup callback registration")

        if self.grid_strategy is not None:
            self.order_executor.register_position_cleanup_callback(self.grid_strategy.cleanup_position)  # P6: 网格幽灵仓位清理
            logger.info("Position cleanup callback registered for grid strategy")
        else:
            logger.info("Grid strategy disabled, skipping cleanup callback registration")

        # ghost_close 专项 Phase 4: 注册 grid / trend 成交回执回调
        if self.grid_strategy is not None:
            self.order_executor.register_fill_callback(self.grid_strategy.on_order_filled)
            self.order_executor.register_strategy_pnl_callback(self.grid_strategy.on_close_pnl)  # P1: 平仓盈亏回传（日内亏损熔断）
            logger.info("Fill callback registered for grid strategy")
        if self.trend_strategy is not None:
            self.order_executor.register_fill_callback(self.trend_strategy.on_order_filled)
            logger.info("Fill callback registered for trend strategy")

        await self.optimizer.start()

        await self.pipeline_orchestrator.start()
        logger.info("PipelineOrchestrator started")

        await self.anomaly_detector.start()
        logger.info("AnomalyDetector started")

        await self.recovery_handler.start()
        logger.info("RecoveryHandler started")

        await self.order_lifecycle.start()
        logger.info("OrderLifecycleManager started")

        await self.execution_monitor.start()
        logger.info("ExecutionMonitor started")

        await self.order_state_synchronizer.start()
        logger.info("OrderStateSynchronizer started")

        await self.online_learner.start()
        logger.info("OnlineLearner started")

        await self.parameter_adaptor.start()
        logger.info("ParameterAdaptor started")

        await self.strategy_evolver.start()
        logger.info("StrategyEvolver started")

        await self.knowledge_base.start()
        logger.info("KnowledgeBase started")

        await self.market_regime_detector.start()
        logger.info("MarketRegimeDetector started")

        await self.performance_feedback.start()
        logger.info("PerformanceFeedback started")

        await self.meta_learner.start()
        logger.info("MetaLearner started")

        await self.trading_recovery.start()
        logger.info("TradingRecoveryService started for automatic trading recovery")

        # P0: 启动策略引擎定期回测（盘中滚动回测，失效自动冻结策略）
        self.strategy_engine.start_periodic_backtest(interval_seconds=60)
        logger.info("StrategyEngine periodic backtest started for strategy health monitoring")

        # P0: 启动资金管理定期任务（权重再平衡、资金池再平衡）
        await self.capital_manager.start_periodic_tasks()
        logger.info("CapitalManager periodic tasks started for capital rebalancing")

        # P0: 设置五层风控拦截器紧急熔断回调
        self.risk_gate.set_emergency_callbacks(
            close_all_cb=self._emergency_close_all,
            stop_strategies_cb=self._emergency_stop_strategies
        )
        # 币种隔离：注册单币种冻结回调（单币种极端行情只冻结该币种，不全盘停盘）
        self.risk_gate.set_freeze_symbol_callback(self._freeze_symbol)
        # 启动持仓风控监控循环
        self._register_task("position_risk_monitor", self._position_risk_monitor_loop())
        logger.info("RiskGate emergency callbacks + per-symbol freeze callback set, position risk monitor started")
        # 启动统一移动止盈锁利监控循环（手工仓 + 策略仓）
        self._register_task("trailing_tp_monitor", self._trailing_tp_monitor_loop())
        logger.info("Trailing take-profit lock monitor registered")

        # 启动P2级监控告警组件
        await self._start_monitoring_components()
        logger.info("P2 monitoring components started")
        from kernel.profit_sweep import attach_profit_sweep  # 现货利润落袋：利润达阈值后按比例划转至资金账户
        self._register_task("profit_sweep", attach_profit_sweep(self))

        await self._start_signal_listener()

        self._register_task("analysis_loop", self._analysis_loop())
        self._register_task("optimization_loop", self._optimization_loop())
        self._register_task("verification_loop", self._verification_loop())
        self._register_task("learning_loop", self._learning_loop())
        self._register_task("monitoring_loop", self._monitoring_loop())
        # P0: 统一参数优化编排循环（真实回测评估 + 每周触发）
        if self.param_optimizer:
            self._register_task("param_optimization", self._param_optimization_loop())
        # 策略贡献度分析循环
        if self.contribution_analyzer:
            self._contribution_task = self._register_task(
                "contribution_analysis", self._contribution_analysis_loop())
        # 算力调度反馈循环：周期性推送 CPU/内存数据 + MarketRegime波动率到 ComputeScheduler
        self._register_task("compute_feedback", self._compute_feedback_loop())
        # 激进合约风险扫描循环：三维风险扫描（市场行情+程序技术+策略逻辑）
        self._register_task("contract_risk_scan", self._contract_risk_scan_loop())
        # 复盘迭代循环：每日02:00复盘+月初月度迭代
        self._register_task("daily_review", self._daily_review_loop())
        # 策略管理器健康检查循环
        if self.strategy_manager:
            self._register_task("strategy_manager_health", self._strategy_manager_health_loop())
        # P0: 每日账单生成与历史分析循环
        self._register_task("daily_report", self._daily_report_loop())
        # 企业级智能交易记录分析循环（6小时：市场状态/策略方向/信号质量/ADX确认/优化方向报告）
        if self.analysis_agent:
            self._register_task("intelligent_analysis", self._intelligent_analysis_loop())

        # P0: 风险预算刷新循环（周期性风险预算计算 + 阈值突破告警）
        if self.risk_budget_engine:
            self._register_task("risk_budget_refresh", self._risk_budget_refresh_loop())
            # 启动时加载历史状态
            try:
                self.risk_budget_engine._load_state()
                logger.info("RiskBudgetEngine historical state loaded")
            except Exception as e:
                logger.warning(f"Failed to load risk budget state: {e}")

        # P0: 智能决策引擎循环（自适应阈值更新、审计链持久化、决策质量监控）
        if self.intelligent_decision_engine:
            self._register_task("decision_engine", self._decision_engine_loop())
            logger.info("IntelligentDecisionEngine loop registered")

        # P0: 决策协调器处理循环（过期清理、优先级升级、依赖拓扑排序执行）
        self._register_task("decision_coordinator", self._decision_coordinator_loop())
        logger.info("DecisionCoordinator processing loop registered")

        # P0: 规则引擎维护循环（冲突检测、缓存清理、性能统计、规则效果评估）
        if self.rule_engine:
            self._register_task("rule_engine_maintenance", self._rule_engine_maintenance_loop())
            logger.info("RuleBasedEngine maintenance loop registered")

        # P0: ML决策引擎维护循环（重训练检查、特征漂移检测、模型健康报告）
        if self.ml_decision_engine:
            self._register_task("ml_decision_maintenance", self._ml_decision_maintenance_loop())
            logger.info("MLDecisionEngine maintenance loop registered")

        # P0: RL智能体维护循环（训练步、探索衰减、模型持久化）
        if self.rl_agent:
            self._register_task("rl_agent_maintenance", self._rl_agent_maintenance_loop())
            logger.info("TradingRLAgent maintenance loop registered")

        # P0: 智能决策引擎审计链持久化循环
        if self.intelligent_decision_engine:
            self._register_task("audit_chain_persist", self._audit_chain_persist_loop())
            logger.info("Audit chain persistence loop registered")

        # P0: 算法订单维护循环（场所行情刷新 + 成交量分布更新）
        if self.smart_order_router:
            self._register_task("algo_orders_maintenance", self._algo_orders_maintenance_loop())
            logger.info("AlgoOrders maintenance loop registered")

        # P22-8: 合规红线检查循环
        if self.compliance_checker.enabled:
            self._register_task("compliance_check", self._compliance_check_loop())
            logger.info("P22-8: Compliance check loop registered")

        # 企业级：防抖动统计导出循环（跨进程供 dashboard 展示拦截命中情况）
        if getattr(self, "debounce_engine", None) is not None:
            self._register_task("debounce_stats_export", self._debounce_stats_export_loop())
            logger.info("AntiDebounce stats export loop registered")

        # 量化AGI自治协调器循环（感知→诊断→决策→执行→反馈闭环）
        if getattr(self, "agi_orchestrator", None) is not None:
            self._register_task("agi_orchestrator", self._agi_orchestrator_loop())
            logger.info("QuantAGIOrchestrator loop registered")

        # 运维自愈闭环循环（监控告警→根因分析→自动恢复→反馈）
        if getattr(self, "ops_self_heal", None) is not None:
            self._register_task("ops_self_heal", self._ops_self_heal_loop())
            logger.info("OpsSelfHeal loop registered")

        # 顶层 AGI 编排循环（跨闭环联动：聚合四闭环状态 → 联动诊断）
        if getattr(self, "top_level_agi", None) is not None:
            self._register_task("top_level_agi", self._top_level_agi_loop())
            logger.info("TopLevelAGI loop registered")

        logger.info("Trading Scheduler started successfully")

    async def shutdown(self):
        logger.info("Initiating graceful shutdown...")

        # 取消所有注册的后台任务（防止无限循环阻止关闭）
        await self._cancel_all_tasks()

        if self.position_manager is not None:
            try:
                await self.position_manager.stop()
                logger.info("PositionManager stopped")
            except Exception as e:
                logger.error(f"Error stopping PositionManager: {e}")

        # P0: 关闭 RiskGate 复用线程池
        if self.risk_gate is not None:
            try:
                self.risk_gate.shutdown()
                logger.info("RiskGate executor shutdown")
            except Exception as e:
                logger.error(f"Error shutting down RiskGate: {e}")

        # P0: 持久化智能决策审计链
        if self.intelligent_decision_engine:
            try:
                self.intelligent_decision_engine.persist_audit_chain()
                logger.info("IntelligentDecisionEngine audit chain persisted")
            except Exception as e:
                logger.warning(f"Failed to persist audit chain: {e}")

        # P0: 持久化ML决策引擎模型注册表
        if self.ml_decision_engine:
            try:
                self.ml_decision_engine.model_registry.persist(self.ml_decision_engine._model_id)
                logger.info("MLDecisionEngine model registry persisted")
            except Exception as e:
                logger.warning(f"Failed to persist ML model registry: {e}")

        # P0: 推荐策略管理器停止所有策略（按逆序优雅停止）
        if self.strategy_manager:
            try:
                stop_results = await self.strategy_manager.stop_all()
                stopped = sum(1 for v in stop_results.values() if v)
                logger.info(f"StrategyManager: {stopped}/{len(stop_results)} strategies stopped")
                self.strategy_manager.persist_state()
            except Exception as e:
                logger.error(f"Error stopping StrategyManager: {e}")

        # P0: 停止条件单管理器（保存状态、取消后台循环）
        try:
            await self.conditional_order_manager.stop()
            logger.info("ConditionalOrderManager stopped")
        except Exception as e:
            logger.error(f"Error stopping ConditionalOrderManager: {e}")

        # P0: 停止市场状态引擎（避免后台协程在清理阶段继续访问OKX客户端）
        try:
            if hasattr(self, 'market_regime_engine') and self.market_regime_engine:
                await self.market_regime_engine.stop()
                logger.info("MarketRegimeEngine stopped")
        except Exception as e:
            logger.error(f"Error stopping MarketRegimeEngine: {e}")

        # r129 B1/1a: 停止全局趋势扫描循环
        try:
            if getattr(self, "market_trend_scanner", None) is not None:
                await self.market_trend_scanner.stop()
                logger.info("MarketTrendScanner stopped")
        except Exception as e:
            logger.error(f"Error stopping MarketTrendScanner: {e}")

        # P0: 停止相关性风控监控循环
        try:
            if hasattr(self, 'correlation_risk') and self.correlation_risk:
                self.correlation_risk._is_running = False
                logger.info("CorrelationRiskControl stopped")
        except Exception as e:
            logger.error(f"Error stopping CorrelationRiskControl: {e}")

        # P0: 停止黑天鹅保护监控
        try:
            if hasattr(self, 'black_swan_protection') and self.black_swan_protection:
                await self.black_swan_protection.stop()
                logger.info("BlackSwanProtection stopped")
        except Exception as e:
            logger.error(f"Error stopping BlackSwanProtection: {e}")

        # P0: 停止自适应控制器
        try:
            if hasattr(self, 'adaptive_controller') and self.adaptive_controller:
                if hasattr(self.adaptive_controller, 'stop'):
                    await self.adaptive_controller.stop()
                logger.info("AdaptiveController stopped")
        except Exception as e:
            logger.error(f"Error stopping AdaptiveController: {e}")

        # P0: 停止资金变动监控器（持久化状态）
        try:
            if hasattr(self, 'equity_monitor') and self.equity_monitor:
                await self.equity_monitor.stop()
                logger.info("EquityMonitor stopped")
        except Exception as e:
            logger.error(f"Error stopping EquityMonitor: {e}")

        # P0: 停止自适应学习系统各组件
        try:
            await self.meta_learner.stop()
            logger.info("MetaLearner stopped")
            await self.performance_feedback.stop()
            logger.info("PerformanceFeedback stopped")
            await self.market_regime_detector.stop()
            logger.info("MarketRegimeDetector stopped")
            await self.knowledge_base.stop()
            logger.info("KnowledgeBase stopped")
            await self.strategy_evolver.stop()
            logger.info("StrategyEvolver stopped")
            await self.parameter_adaptor.stop()
            logger.info("ParameterAdaptor stopped")
            await self.online_learner.stop()
            logger.info("OnlineLearner stopped")
        except Exception as e:
            logger.error(f"Error stopping adaptive learning components: {e}")

        # P0: 停止执行监控器和订单生命周期管理器
        try:
            await self.execution_monitor.stop()
            logger.info("ExecutionMonitor stopped")
            await self.order_state_synchronizer.stop()
            logger.info("OrderStateSynchronizer stopped")
            await self.order_lifecycle.stop()
            logger.info("OrderLifecycleManager stopped")
            # ── 重启挂单丢失修复：优雅关闭订单巡检与持久化存储 ──
            if getattr(self, "order_patrol", None) is not None:
                await self.order_patrol.stop()
                logger.info("OrderPatrolService stopped")
            if getattr(self, "order_store", None) is not None:
                self.order_store.close()
                logger.info("OrderStore closed")
            await self.pipeline_orchestrator.stop()
            logger.info("PipelineOrchestrator stopped")
            if getattr(self, 'metrics_pipeline', None) is not None:
                await self.metrics_pipeline.stop()
                logger.info("MetricsPipeline stopped")
            await self.anomaly_detector.stop()
            logger.info("AnomalyDetector stopped")
            await self.recovery_handler.stop()
            logger.info("RecoveryHandler stopped")
        except Exception as e:
            logger.error(f"Error stopping pipeline/monitor components: {e}")

        # P0: 关闭策略引擎（停止回测、清理策略实例）
        try:
            logger.info("Step 0.5: Shutting down StrategyEngine and CapitalManager...")
            self.strategy_engine.shutdown()
            await self.capital_manager.stop_periodic_tasks()
            await self.risk_monitor.stop()
            logger.info("StrategyEngine and CapitalManager shutdown complete")
        except Exception as e:
            logger.error(f"Error shutting down StrategyEngine/CapitalManager: {e}")

        # P0: 关闭风控拦截器监控
        try:
            logger.info("Step 0.6: RiskGate position monitor will be cancelled by event loop shutdown")
        except Exception as e:
            logger.error(f"Error in risk gate shutdown: {e}")

        try:
            logger.info("Step 0: Stopping P2 monitoring components...")
            await self.apm_monitor.stop_monitoring()
            await self.state_manager.stop_persistence()
            await self.unified_layer.shutdown()
            self.state_manager.save_state()
            logger.info("P2 monitoring components stopped")
        except Exception as e:
            logger.error(f"Error stopping P2 components: {e}")

        try:
            logger.info("Step 1: Canceling all pending orders...")
            await self.order_queue.clear_queue()
            self.conditional_order_manager.cancel_all_conditional_orders()
            logger.info("Pending orders canceled")
        except Exception as e:
            logger.error(f"Error canceling orders: {e}")

        try:
            logger.info("Step 2: Closing all positions...")
            positions = await asyncio.to_thread(self.okx_client.get_positions)
            # P1-5: 批量平仓优化 — 一次 API 调用平所有仓位
            order_bodies = []
            for pos_data in positions:
                position = self.okx_client._parse_position(pos_data)
                if position and float(position.quantity) > 0:
                    side = "sell" if position.side == "long" else "buy"
                    await asyncio.to_thread(self.okx_client.contracts_to_coins, position.symbol, abs(float(position.quantity)))

                    # 构建订单体
                    is_spot = "-SWAP" not in position.symbol
                    contracts_qty = abs(float(position.quantity))
                    if not is_spot:
                        contracts_qty = await asyncio.to_thread(self.okx_client.round_quantity_to_lot, position.symbol, contracts_qty, round_up=True)
                    if contracts_qty <= 0:
                        continue

                    body = {
                        "instId": position.symbol,
                        "side": side,
                        "ordType": "market",
                        "sz": str(contracts_qty),
                    }
                    if is_spot:
                        body["tdMode"] = "cash"
                    else:
                        body["tdMode"] = "isolated"
                        body["lever"] = str(int(position.leverage))
                        body["posSide"] = position.side
                    order_bodies.append((position.symbol, body))

            if order_bodies:
                batch_results = await asyncio.to_thread(self.okx_client.place_batch_orders, [b[1] for b in order_bodies])
                closed_count = sum(1 for r in batch_results if not r.get("_failed", False))
            else:
                closed_count = 0
            logger.info(f"Closed {closed_count} positions")
        except Exception as e:
            logger.error(f"Error closing positions: {e}")

        try:
            logger.info("Step 3: Closing WebSocket connections...")
            await self.okx_client.close_websocket()
            logger.info("WebSocket connections closed")
        except Exception as e:
            logger.error(f"Error closing WebSocket: {e}")

        try:
            logger.info("Step 4: Flushing SQLite storage...")
            self.sqlite_storage._Session().commit()
            logger.info("SQLite flushed")
        except Exception as e:
            logger.error(f"Error flushing SQLite: {e}")

        try:
            logger.info("Step 5: Generating final report...")
            summary = self.performance_monitor.get_trade_summary()
            await self.alert_manager.send_daily_summary(summary)
            logger.info("Final report generated")
        except Exception as e:
            logger.error(f"Error generating report: {e}")

        try:
            logger.info("Step 6: Saving learning state...")
            await self.optimizer._save_learning_state()
            logger.info("Learning state saved")
        except Exception as e:
            logger.error(f"Error saving learning state: {e}")

        try:
            logger.info("Step 7: Generating analysis report...")
            analysis_report = self.analyzer.generate_analysis_report()
            await self.alert_manager.send_alert("SHUTDOWN_ANALYSIS", analysis_report)
            logger.info("Analysis report generated")
        except Exception as e:
            logger.error(f"Error generating analysis report: {e}")

        logger.info("Graceful shutdown completed")