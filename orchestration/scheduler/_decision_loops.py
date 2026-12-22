"""Decision loops mixin — verification, learning, decision engine, coordinator, risk budget loops."""
import asyncio
import math
import time
from datetime import datetime
from typing import Dict, Any
from loguru import logger

from app.services.trading_pipeline.pipeline_orchestrator import PipelineStage
from core.strategy_manager import StrategyHealth, StrategyLifecycle
from kernel.contracts import PSEUDO_SOURCES


def split_learned_param_key(param_key: str, strategy_names=None) -> tuple:
    """#54：按已知策略名做最长前缀反查，多词策略名不再被首个下划线切错。

    `spot_grid_min_confidence_threshold` + {'spot_grid','spot'} →
    ('spot_grid', 'min_confidence_threshold')；未知策略回退旧 partition 行为。
    """
    for name in sorted(set(strategy_names or ()), key=len, reverse=True):
        if param_key.startswith(name + "_"):
            return name, param_key[len(name) + 1:]
    strategy_name, _, param_name = param_key.partition("_")
    return strategy_name, param_name


class DecisionLoopsMixin:
        """Verification, learning, intelligent analysis, decision engine/coordinator, rule/ml/rl maintenance, risk budget loops."""

        async def _verification_loop(self):
            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("verification", 86400 * 7))

                    await self.verification_runner.run_full_verification()
                    report = self.verification_runner.generate_verification_report()

                    if report["summary"]["overall_status"] == "FAIL":
                        logger.error("Weekly verification failed!")
                        await self.alert_manager.send_alert("VERIFICATION_FAILURE", report)
                    else:
                        logger.info(f"Weekly verification passed. Total return: {report['summary']['key_metrics']['total_return']:.2%}")
                except Exception as e:
                    logger.error(f"Verification loop error: {e}")

        async def _learning_loop(self):
            while True:
                try:
                    ingested = await self._ingest_closed_trade_learning_samples()
                    if ingested:
                        logger.info("OnlineLearner received {} settled trade sample(s)", ingested)
                    await self.online_learner.process_batch()

                    adaptions = await self.parameter_adaptor.adapt_parameters()
                    if adaptions:
                        logger.info(f"Parameter adaptions applied: {len(adaptions)}")

                    evolution = await self.strategy_evolver.evolve_strategies()
                    if len(evolution) > 0:
                        logger.info(f"Strategy evolution completed: {len(evolution)} strategies evolved")

                    feedback_updates = await self._update_settled_performance_feedback()
                    if feedback_updates:
                        logger.info("PerformanceFeedback updated with {} settled trade(s)", feedback_updates)

                    # P0: 元学习器跨策略知识迁移
                    meta_result = await self.meta_learner.meta_update()
                    if meta_result:
                        logger.debug(f"MetaLearner updated: {meta_result.get('status', 'unknown')}")

                    # P0: 定期衰减知识库
                    if hasattr(self.knowledge_base, '_apply_decay'):
                        self.knowledge_base._apply_decay()

                    # P0: 智能交易体成长性学习 - 从历史交易中学习优化参数
                    if hasattr(self, 'intelligent_agent') and self.intelligent_agent:
                        try:
                            if self.intelligent_agent.should_learn():
                                # 从trade_journal获取历史交易记录
                                trade_records = []
                                try:
                                    trade_records = self.trade_journal.get_recent_trades(limit=1000)
                                except Exception as e:
                                    logger.debug(f"Failed to get trade records for agent learning: {e}")

                                if trade_records:
                                    learning_result = self.intelligent_agent.learn_from_history(trade_records)

                                    # P1: 正期望符号白名单重排（基于近 7 天交易记录）
                                    try:
                                        wl_result = self.intelligent_agent.rebuild_whitelist(trade_records)
                                        if wl_result.get("added") or wl_result.get("removed"):
                                            logger.info(
                                                f"P1: whitelist rebuilt +{len(wl_result.get('added', []))} "
                                                f"-{len(wl_result.get('removed', []))}"
                                            )
                                    except Exception as e:
                                        logger.error(f"P1: whitelist rebuild error: {e}")

                                    if learning_result.get("learned"):
                                        learned_params = learning_result.get("learned_params", {})
                                        if learned_params:
                                            logger.info(f"IntelligentAgent learned {len(learned_params)} params: "
                                                       f"{ {k: round(v, 4) if isinstance(v, float) else v for k, v in list(learned_params.items())[:5]} }")

                                            # 将学习到的参数同步到策略
                                            await self._apply_learned_params(learned_params)

                                        # P11: 输出增强学习结果
                                        blacklist = learning_result.get("blacklist", {})
                                        if blacklist:
                                            logger.warning(f"P11-1: Agent blacklist active: {list(blacklist.keys())}")
                                        paused = learning_result.get("paused_strategies", {})
                                        if paused:
                                            logger.warning(f"P11-2: Agent paused strategies: {list(paused.keys())}")
                                        hour_updates = learning_result.get("hour_risk_updates", [])
                                        if hour_updates:
                                            logger.info(f"P11-3: Agent hour risk updated: {hour_updates}")
                                        bl_updates = learning_result.get("blacklist_updates", [])
                                        if bl_updates:
                                            for bu in bl_updates:
                                                logger.warning(f"P11-1: Blacklist {bu['action']}: {bu.get('symbol', '')}")
                                        pause_updates = learning_result.get("pause_updates", [])
                                        if pause_updates:
                                            for pu in pause_updates:
                                                logger.warning(f"P11-2: Strategy {pu['action']}: {pu.get('strategy', '')}")
                                else:
                                    logger.debug("IntelligentAgent: no trade records available for learning")
                        except Exception as e:
                            logger.error(f"IntelligentAgent learning error: {e}")

                except Exception as e:
                    logger.error(f"Learning loop error: {e}")

                await asyncio.sleep(self._get_loop_interval("learning", 300))

        async def _ingest_closed_trade_learning_samples(self) -> int:
            """Feed deduplicated, settled trade outcomes into OnlineLearner.

            Open positions and incomplete ledger rows are deliberately excluded:
            learning from their unrealized PnL would leak transient mark-price
            noise into model calibration and strategy evolution.
            """
            storage = getattr(self, "sqlite_storage", None)
            learner = getattr(self, "online_learner", None)
            if storage is None or learner is None:
                return 0
            get_closed = getattr(storage, "get_trade_records_by_status", None)
            add_sample = getattr(learner, "add_sample", None)
            if not callable(get_closed) or not callable(add_sample):
                return 0

            try:
                records = get_closed("closed", limit=500) or []
            except Exception as exc:
                logger.warning("Settled-trade learning query failed: {}", exc)
                return 0

            seen = getattr(self, "_learning_settled_trade_ids", None)
            if seen is None:
                seen = set()
                self._learning_settled_trade_ids = seen

            ingested = 0
            for record in reversed(records):
                if not isinstance(record, dict):
                    continue
                trade_id = str(record.get("id") or "").strip()
                strategy = str(record.get("strategy_name") or "").strip()
                if not trade_id or not strategy or not record.get("close_time"):
                    continue
                if trade_id in seen:
                    continue
                try:
                    realized_pnl = float(record.get("pnl", 0.0) or 0.0)
                    margin = float(record.get("margin", 0.0) or 0.0)
                    leverage = float(record.get("leverage", 0.0) or 0.0)
                    fees = float(record.get("fees", 0.0) or 0.0)
                    slippage = float(record.get("slippage_cost", 0.0) or 0.0)
                    funding = float(record.get("funding_cost", 0.0) or 0.0)
                    spread = float(record.get("spread_cost", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                values = (realized_pnl, margin, leverage, fees, slippage, funding, spread)
                if not all(math.isfinite(value) for value in values):
                    continue

                await add_sample(
                    strategy_features={
                        "margin": max(0.0, margin),
                        "leverage": max(0.0, leverage),
                        "fees": max(0.0, fees),
                        "slippage_cost": max(0.0, slippage),
                        "funding_cost": max(0.0, funding),
                        "spread_cost": max(0.0, spread),
                    },
                    # Do not fabricate a zero prediction. Calibration and drift
                    # detection only consume keys present in both mappings.
                    predictions={},
                    actuals={"realized_pnl": realized_pnl},
                    outcome={
                        "trade_id": trade_id,
                        "strategy": strategy,
                        "symbol": str(record.get("symbol") or ""),
                        "side": str(record.get("side") or ""),
                        "close_time": str(record.get("close_time")),
                        "exit_reason": str(record.get("exit_reason") or ""),
                        "settled": True,
                    },
                )
                seen.add(trade_id)
                ingested += 1

            if len(seen) > 5000:
                self._learning_settled_trade_ids = set(list(seen)[-2500:])
            return ingested

        async def _update_settled_performance_feedback(self) -> int:
            """Append only new settled trades to performance feedback.

            PerformanceFeedback retains its own rolling history, so repeatedly
            passing the full ledger would duplicate trades and distort scores.
            """
            storage = getattr(self, "sqlite_storage", None)
            feedback = getattr(self, "performance_feedback", None)
            equity_monitor = getattr(self, "equity_monitor", None)
            if storage is None or feedback is None or equity_monitor is None:
                return 0
            get_closed = getattr(storage, "get_trade_records_by_status", None)
            update = getattr(feedback, "update", None)
            get_curve = getattr(equity_monitor, "get_equity_curve", None)
            if not callable(get_closed) or not callable(update) or not callable(get_curve):
                return 0

            try:
                curve = get_curve(limit=200) or []
                records = get_closed("closed", limit=500) or []
            except Exception as exc:
                logger.warning("Settled performance feedback query failed: {}", exc)
                return 0
            if not curve:
                return 0

            seen = getattr(self, "_performance_feedback_trade_ids", None)
            if seen is None:
                seen = set()
                self._performance_feedback_trade_ids = seen
            settled = []
            for record in reversed(records):
                if not isinstance(record, dict):
                    continue
                trade_id = str(record.get("id") or "").strip()
                if not trade_id or trade_id in seen or not record.get("close_time"):
                    continue
                try:
                    pnl = float(record.get("pnl", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(pnl):
                    continue
                settled.append(dict(record))
                seen.add(trade_id)

            if not settled:
                return 0
            await update(trades=settled, equity_curve=curve, strategy="all")
            if len(seen) > 5000:
                self._performance_feedback_trade_ids = set(list(seen)[-2500:])
            return len(settled)

        async def _intelligent_analysis_loop(self):
            """企业级智能交易记录分析循环（默认 6 小时）：
            生成综合分析报告 + 优化方向报告，将关键结论记录到日志。
            """
            while True:
                try:
                    if not hasattr(self, 'analysis_agent') or not self.analysis_agent:
                        return

                    analysis = await self.analysis_agent.generate_analysis_report(include_adx=True)
                    optimization = await self.analysis_agent.generate_optimization_report()

                    summary = analysis.get("summary", {})
                    opt_summary = optimization.get("summary", {})
                    adx_summary = summary.get("adx_summary", {})
                    logger.info(
                        f"[智能分析] 市场={summary.get('market_regime')} "
                        f"强度={summary.get('market_strength')} "
                        f"健康度={summary.get('overall_health_grade')} "
                        f"信号质量={summary.get('signal_quality_grade')} "
                        f"ADX确认={adx_summary.get('confirmed_symbols', 0)}币种"
                    )
                    logger.info(
                        f"[优化方向] 增仓={opt_summary.get('increase_count')} "
                        f"减仓={opt_summary.get('reduce_count')} "
                        f"优先级行动={opt_summary.get('priority_action_count')}"
                    )
                    for action in optimization.get("priority_actions", [])[:5]:
                        logger.info(
                            f"  - [{action.get('priority')}] {action.get('type')}: "
                            f"{action.get('reason', '')}"
                        )
                except Exception as e:
                    logger.error(f"Intelligent analysis loop error: {e}")

                await asyncio.sleep(self._get_loop_interval("intelligent_analysis", 21600))

        async def _apply_learned_params(self, learned_params: dict):
            """将智能体学习到的参数应用到各策略 + P12深度集成"""
            names = set(PSEUDO_SOURCES)
            for n in (getattr(self, "config", {}) or {}).get("strategies", {}):
                names.add(str(n))
            mgr = getattr(self, "strategy_manager", None)
            enabled_names = None
            if mgr is not None:
                try:
                    enabled_names = {str(n) for n in (mgr.get_enabled_strategy_names() or [])}
                    names.update(enabled_names)
                except Exception:
                    pass
            grouped: dict = {}
            for param_key, param_value in learned_params.items():
                try:
                    strategy_name, param_name = split_learned_param_key(param_key, names)
                    if not param_name or strategy_name in PSEUDO_SOURCES:
                        continue
                    grouped.setdefault(strategy_name, {})[param_name] = param_value
                except Exception as e:
                    logger.debug(f"Failed to parse learned param {param_key}: {e}")

            for strategy_name, params in grouped.items():
                if mgr is not None:
                    # r207: disabled策略未注册（如暂停的HLS）不尝试热更新，避免每次学习回放打印ERROR噪音。
                    if enabled_names is not None and strategy_name not in enabled_names:
                        logger.debug(f"Skip learned params for disabled strategy: {strategy_name}")
                        continue
                    try:
                        ok = await mgr.hot_reload_config(
                            strategy_name, params, reason="learned_params",
                        )
                        if ok:
                            logger.info(f"Applied learned params via guard: {strategy_name}.{list(params.keys())}")
                        else:
                            logger.debug(f"hot_reload_config returned False for {strategy_name}")
                        continue
                    except Exception as e:
                        logger.debug(f"hot_reload_config failed for {strategy_name}: {e}")

                # 降级路径：无 StrategyManager 时直接 setattr
                legacy_attrs = {
                    "grid": "grid_strategy", "trend": "trend_strategy",
                    "scalping": "scalping_strategy", "arbitrage": "arbitrage_strategy",
                }
                attr_name = legacy_attrs.get(strategy_name)
                instance = getattr(self, attr_name, None) if attr_name else None
                if instance is None and mgr is not None:
                    instance = mgr.get_strategy(strategy_name)
                if instance:
                    for pn, pv in params.items():
                        if hasattr(instance, pn):
                            setattr(instance, pn, pv)
                            logger.debug(f"Applied learned param (no guard): {strategy_name}.{pn} = {pv}")

            # P12: 注入时段风险乘数到策略
            if hasattr(self, 'intelligent_agent') and self.intelligent_agent:
                try:
                    hour_multiplier = self.intelligent_agent.get_hour_risk_multiplier()
                    if hour_multiplier < 1.0:
                        for strategy_attr in ['grid_strategy', 'trend_strategy', 'scalping_strategy', 'arbitrage_strategy']:
                            strategy = getattr(self, strategy_attr, None)
                            if strategy and hasattr(strategy, 'position_multiplier'):
                                base_mult = getattr(strategy, 'position_multiplier', 1.0)
                                adjusted = base_mult * hour_multiplier
                                setattr(strategy, 'position_multiplier', adjusted)
                                logger.debug(f"P12 Hour risk: {strategy_attr} position_multiplier={adjusted:.2f}")
                except Exception as e:
                    logger.debug(f"P12 Hour risk injection error: {e}")

        async def _handle_signal_receive(self, context):
            context.set_stage_start(PipelineStage.SIGNAL_RECEIVE)
            context.validated_signal = context.signal
            context.set_stage_end(PipelineStage.SIGNAL_RECEIVE)
            return True

        async def _handle_signal_validation(self, context):
            context.set_stage_start(PipelineStage.SIGNAL_VALIDATION)
            result = await self.signal_pipeline.process(context.validated_signal)
            if result["valid"]:
                context.validated_signal = result["signal"]
                context.set_stage_end(PipelineStage.SIGNAL_VALIDATION)
                return True
            context.set_stage_end(PipelineStage.SIGNAL_VALIDATION)
            return False

        async def _handle_decision_making(self, context):
            context.set_stage_start(PipelineStage.DECISION_MAKING)
            decision = await self.decision_coordinator.submit_decision(
                context.validated_signal
            )
            if decision:
                context.decision = decision
                context.set_stage_end(PipelineStage.DECISION_MAKING)
                return True
            context.set_stage_end(PipelineStage.DECISION_MAKING)
            return False

        async def _handle_order_generation(self, context):
            context.set_stage_start(PipelineStage.ORDER_GENERATION)
            order = await self.decision_executor.generate_order(context.decision)
            if order:
                context.order = order
                context.set_stage_end(PipelineStage.ORDER_GENERATION)
                return True
            context.set_stage_end(PipelineStage.ORDER_GENERATION)
            return False

        async def _handle_order_placement(self, context):
            context.set_stage_start(PipelineStage.ORDER_PLACEMENT)
            result = await self.order_executor.execute_order(context.order)
            if result:
                context.execution_result = result
                context.set_stage_end(PipelineStage.ORDER_PLACEMENT)
                return True
            context.set_stage_end(PipelineStage.ORDER_PLACEMENT)
            return False

        async def _handle_execution_monitoring(self, context):
            context.set_stage_start(PipelineStage.EXECUTION_MONITORING)
            try:
                # 真实成交确认/订单状态跟踪：从执行结果与订单中提取状态
                exec_result = context.execution_result or {}
                order = context.order or {}
                symbol = order.get("symbol", "") if isinstance(order, dict) else ""
                strategy = order.get("strategy_name", "") if isinstance(order, dict) else ""

                if isinstance(exec_result, dict):
                    status = exec_result.get("status", "")
                    order_id = exec_result.get("order_id") or exec_result.get("ordId") or ""
                else:
                    status = "unknown"
                    order_id = ""

                # 记录订单事件到执行监控器（吞吐量/成功率统计）
                if hasattr(self, 'execution_monitor') and self.execution_monitor:
                    try:
                        quantity = float(order.get("quantity", 0)) if isinstance(order, dict) else 0
                        price = float(order.get("price", 0)) if isinstance(order, dict) else 0
                        await self.execution_monitor.record_order_event(
                            event_type="order_execution",
                            order_id=str(order_id),
                            symbol=symbol,
                            strategy=strategy,
                            quantity=quantity,
                            price=price,
                            status=status,
                            metadata={"stage": "execution_monitoring"},
                        )
                    except Exception as e:
                        logger.debug(f"ExecutionMonitor record_order_event error: {e}")

                # 失败/超时检测：触发企业级自愈（RecoveryHandler）
                if status in ("failed", "error", "rejected", "timeout"):
                    logger.warning(f"Order execution status '{status}' for {symbol} {strategy}, triggering recovery")
                    if hasattr(self, 'recovery_handler') and self.recovery_handler:
                        try:
                            failure_type = "order_failed" if status != "timeout" else "performance_degradation"
                            await self.recovery_handler.handle_failure(failure_type, {
                                "symbol": symbol,
                                "strategy": strategy,
                                "order_data": order,
                                "error": f"Execution status: {status}",
                            })
                        except Exception as e:
                            logger.error(f"RecoveryHandler error in execution_monitoring: {e}")

                context.set_stage_end(PipelineStage.EXECUTION_MONITORING)
                return True
            except Exception as e:
                logger.error(f"Execution monitoring error: {e}")
                context.set_stage_end(PipelineStage.EXECUTION_MONITORING)
                return True

        async def _handle_settlement(self, context):
            context.set_stage_start(PipelineStage.SETTLEMENT)
            # P2 修复：TradeJournal 不存在 record_trade 方法，且真实记账已在
            # order_executor.execute_order 的成交回调中完成（record_fill）。
            # 此处仅落结算结果到上下文，避免调用不存在方法导致 AttributeError。
            if context.execution_result:
                context.settlement_result = context.execution_result
            context.set_stage_end(PipelineStage.SETTLEMENT)
            return True

        # ---- 策略管理器回调 ----

        async def _on_strategy_error(self, name: str, error_msg: str):
            """策略错误回调：记录日志并触发通知"""
            mgr_cfg = self.config.get("strategy_manager", {})
            if mgr_cfg.get("auto_restart_on_error", True):
                instance = self.strategy_manager.get_instance(name)
                restart_attempts = getattr(instance, '_restart_attempts', 0) if instance else 0
                max_attempts = mgr_cfg.get("max_restart_attempts", 3)
                if restart_attempts < max_attempts:
                    logger.warning(f"Strategy '{name}' error, auto-restarting ({restart_attempts + 1}/{max_attempts})")
                    if instance:
                        instance._restart_attempts = restart_attempts + 1
                    await self.strategy_manager.restart_strategy(name)
                else:
                    logger.error(f"Strategy '{name}' exceeded max restart attempts, leaving in ERROR state")
            try:
                await self.notification_manager.broadcast(
                    f"Strategy '{name}' ERROR: {error_msg[:200]}",
                    "Strategy Error", "CRITICAL"
                )
            except Exception:
                pass

        async def _on_strategy_health_change(self, name: str, data: Any = None):
            """策略健康状态变化回调"""
            health = self.strategy_manager._health_statuses.get(name)
            if health and health == StrategyHealth.CRITICAL:
                logger.warning(f"Strategy '{name}' health CRITICAL: {data}")
                try:
                    await self.notification_manager.broadcast(
                        f"Strategy '{name}' health CRITICAL: {data}",
                        "Strategy Health Alert", "WARNING"
                    )
                except Exception:
                    pass

        async def _strategy_manager_health_loop(self):
            """策略管理器健康检查循环"""
            mgr_cfg = self.config.get("strategy_manager", {})
            interval = mgr_cfg.get("health_check_interval_seconds", 60)
            heartbeat_timeout = mgr_cfg.get("heartbeat_timeout_seconds", 120)
            logger.info(f"StrategyManager health loop started (interval={interval}s)")

            while True:
                try:
                    await asyncio.sleep(interval)
                    if not self.strategy_manager:
                        continue

                    # 全量健康检查
                    health_report = await self.strategy_manager.check_all_health()
                    summary = health_report.get("summary", {})
                    if summary.get("critical", 0) > 0:
                        logger.warning(
                            f"StrategyManager health: {summary.get('healthy', 0)}H/"
                            f"{summary.get('warning', 0)}W/{summary.get('critical', 0)}C"
                        )

                    # 自动启动新启用的 auto 策略（IntelligentAgent 刷新后可能新激活）
                    try:
                        for name in self.strategy_manager.get_enabled_strategy_names():
                            state = self.strategy_manager.get_lifecycle_state(name)
                            if state != StrategyLifecycle.RUNNING:
                                await self.strategy_manager.init_strategy(name)
                                started = await self.strategy_manager.start_strategy(name)
                                if started:
                                    logger.info(f"StrategyManager: auto-started {name}")
                    except Exception as e:
                        logger.debug(f"Auto-start check failed: {e}")

                    # 心跳超时检测
                    now = datetime.now()
                    for name in self.strategy_manager.get_enabled_strategy_names():
                        state = self.strategy_manager.get_lifecycle_state(name)
                        if state != StrategyLifecycle.RUNNING:
                            continue
                        instance = self.strategy_manager.get_instance(name)
                        if not instance:
                            continue
                        # 检查最后信号时间
                        last_signal = getattr(instance, '_last_signal_time', None)
                        if last_signal:
                            if isinstance(last_signal, str):
                                last_signal = datetime.fromisoformat(last_signal.replace('Z', '+00:00'))
                            elif isinstance(last_signal, datetime):
                                pass  # already a datetime
                            elif isinstance(last_signal, dict):
                                # 网格等策略按 symbol 存储多时间戳，取最近的时间
                                recent_values = [v for v in last_signal.values() if isinstance(v, (int, float))]
                                if recent_values:
                                    last_signal = datetime.fromtimestamp(max(recent_values))
                                else:
                                    logger.debug(f"Strategy '{name}' _last_signal_time dict is empty, skipping heartbeat check")
                                    continue
                            else:
                                logger.debug(f"Strategy '{name}' _last_signal_time is unexpected type: {type(last_signal)}, skipping heartbeat check")
                                continue
                            elapsed = (now - last_signal.replace(tzinfo=None)).total_seconds()
                            if elapsed > heartbeat_timeout:
                                logger.warning(f"Strategy '{name}' heartbeat timeout: {elapsed:.0f}s since last signal")

                    # P0: 自动重试启动卡在 PREPARED 的策略（启动时被门禁拦截后无自动恢复，
                    # 当持仓/权益等条件改善时需重新尝试通过门禁）。
                    try:
                        prepared = [
                            name for name in self.strategy_manager.get_enabled_strategy_names()
                            if self.strategy_manager.get_lifecycle_state(name) == StrategyLifecycle.PREPARED
                        ]
                        if prepared:
                            logger.info(f"StrategyManager: retrying start for {len(prepared)} prepared strategies: {prepared}")
                            for name in prepared:
                                ok = await self.strategy_manager.start_strategy(name)
                                if ok:
                                    logger.info(f"Strategy '{name}' auto-retry start succeeded -> RUNNING")
                                else:
                                    logger.debug(f"Strategy '{name}' auto-retry start still blocked (will retry later)")
                    except Exception as e:
                        logger.error(f"Strategy prepared-retry error: {e}")

                    # P1: 自动恢复被 AGI 暂停（PAUSED）的策略。
                    # 暂停 → 无交易 → 休眠(dormant) → AGI 再暂停 形成死锁；
                    # 这里给策略一次恢复交易的机会，首笔成交后 lifecycle_last_trade_age_hours 归零，
                    # 休眠状态自动解除。resume 同样经过 prelaunch_gate 兜底，安全。
                    try:
                        paused = [
                            name for name in self.strategy_manager.get_enabled_strategy_names()
                            if self.strategy_manager.get_lifecycle_state(name) == StrategyLifecycle.PAUSED
                        ]
                        if paused:
                            logger.info(f"StrategyManager: auto-resuming {len(paused)} paused strategies: {paused}")
                            for name in paused:
                                ok = await self.strategy_manager.resume_strategy(name)
                                if ok:
                                    logger.info(f"Strategy '{name}' auto-resume succeeded -> RUNNING")
                                else:
                                    logger.debug(f"Strategy '{name}' auto-resume blocked (will retry later)")
                    except Exception as e:
                        logger.error(f"Strategy paused-resume error: {e}")

                    # 持久化状态
                    self.strategy_manager.persist_state()

                    # P2-12: 处理到期的参数变更验证，自动回滚退化配置
                    try:
                        metrics = self._collect_strategy_metrics()
                        rollbacks = await self.strategy_manager.process_pending_parameter_validations(
                            current_metrics_by_strategy=metrics
                        )
                        if rollbacks:
                            logger.info(f"StrategyManager parameter validation processed: {list(rollbacks.keys())}")
                    except Exception as e:
                        logger.error(f"Parameter validation processing error: {e}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"StrategyManager health loop error: {e}")
                    await asyncio.sleep(interval * 2)

        def _collect_strategy_metrics(self) -> Dict[str, Dict[str, Any]]:
            """采集各策略当前 PnL/胜率指标，供参数变更验证回滚判断使用。"""
            metrics: Dict[str, Dict[str, Any]] = {}
            if not self.strategy_manager:
                return metrics
            try:
                for name in self.strategy_manager.get_enabled_strategy_names():
                    stats = self.trade_journal.get_strategy_stats(name)
                    metrics[name] = {
                        "trades": stats.get("total_trades", 0),
                        "pnl": stats.get("total_pnl", 0.0),
                        "win_rate": stats.get("win_rate", 0.0),
                    }
            except Exception as e:
                logger.debug(f"Collect strategy metrics for validation error: {e}")
            return metrics

        async def _decision_engine_loop(self):
            """
            智能决策引擎循环

            职责：
              1. 每60秒更新自适应决策阈值（基于市场状态）
              2. 每300秒持久化审计链到磁盘
              3. 监控决策延迟并记录性能指标
              4. 检测决策异常并触发告警
            """
            interval = self._get_loop_interval("decision_engine", 60)
            persist_counter = 0
            logger.info(f"DecisionEngine loop started (interval={interval}s)")

            while True:
                try:
                    await asyncio.sleep(interval)
                    ide = self.intelligent_decision_engine
                    if not ide:
                        continue

                    # ── 1. 自适应阈值更新 ──
                    try:
                        market_regime = "unknown"
                        volatility_pct = 0.5
                        if hasattr(self, 'market_regime_engine'):
                            regime_output = self.market_regime_engine.get_regime()
                            if regime_output and isinstance(regime_output, dict):
                                market_regime = regime_output.get("regime", "unknown")
                                volatility_pct = regime_output.get("volatility_percentile", 0.5)

                        # 计算近期胜率
                        recent_win_rate = 0.5
                        if ide._decision_history:
                            last_50 = list(ide._decision_history)[-50:]
                            wins = sum(1 for d in last_50 if d.get("success", False))
                            recent_win_rate = wins / max(len(last_50), 1)

                        new_threshold = ide.adapt_threshold(
                            market_regime=market_regime,
                            recent_win_rate=recent_win_rate,
                            volatility_percentile=volatility_pct,
                            equity_drawdown=self._get_current_drawdown(),
                        )
                        logger.debug(f"Decision threshold adapted: {new_threshold:.2%} "
                                    f"(regime={market_regime}, wr={recent_win_rate:.1%})")
                    except Exception as e:
                        logger.debug(f"Decision threshold adaptation error: {e}")

                    # ── 2. 审计链持久化（每5次循环=5分钟）──
                    # #479：5.5 MB 同步写盘整段离开循环（#481 已把两个写者串行化）
                    persist_counter += 1
                    if persist_counter >= 5:
                        try:
                            await asyncio.to_thread(ide.persist_audit_chain)
                            persist_counter = 0
                            logger.debug("Audit chain persisted to disk (decision loop)")
                        except Exception as e:
                            logger.debug(f"Audit chain persist error: {e}")

                    # ── 3. 延迟监控 ──
                    try:
                        avg_latency = ide.get_average_latency()
                        p95_latency = ide.get_latency_percentile(95)
                        if p95_latency > 1000:
                            logger.warning( f"Decision latency high: avg={avg_latency:.0f}ms, p95={p95_latency:.0f}ms" )
                    except Exception:
                        pass

                    # ── 4. 决策质量趋势告警 ──
                    try:
                        if ide._consecutive_losses >= 5:
                            logger.warning(
                                f"Consecutive decision losses: {ide._consecutive_losses} — "
                                f"consider reducing exposure or switching to EMERGENCY_ONLY mode"
                            )
                    except Exception:
                        pass

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"DecisionEngine loop error: {e}")
                    await asyncio.sleep(30)

            logger.info("DecisionEngine loop stopped")

        async def _decision_coordinator_loop(self):
            """
            决策协调器处理循环

            职责：
              1. 周期性调用 process_decisions() 处理队列中的决策
              2. 自动过期清理、优先级升级、依赖拓扑排序执行
              3. 记录协调器统计指标
              4. 检测异常（如审批率过低、冲突率过高）并发出告警
            """
            interval = self._get_loop_interval("decision_coordinator", 1)
            logger.info(f"DecisionCoordinator loop started (interval={interval}s)")
            alert_cooldown = 0  # 告警冷却计数器

            while True:
                try:
                    await asyncio.sleep(interval)
                    dc = self.decision_coordinator
                    if not dc:
                        continue

                    # ── 1. 处理决策队列（含过期清理、优先级升级、拓扑排序）──
                    try:
                        processed = await dc.process_decisions()
                        if processed:
                            approved = sum(1 for d in processed if d.status.value == "approved")
                            rejected = sum(1 for d in processed if d.status.value == "rejected")
                            expired = sum(1 for d in processed if d.status.value == "expired")
                            logger.debug(
                                f"DecisionCoordinator processed: {len(processed)} decisions "
                                f"(approved={approved}, rejected={rejected}, expired={expired})"
                            )
                    except Exception as e:
                        logger.error(f"DecisionCoordinator process error: {e}")

                    # ── 2. 统计指标检查 ──
                    try:
                        stats = dc.get_stats()
                        total = stats.get("decisions", {}).get("total", 0)
                        approved = stats.get("decisions", {}).get("approved", 0)
                        conflict_rate = stats.get("conflict_rate", 0)

                        # 审批率异常告警（每60次循环=60秒冷却一次）
                        if total > 50 and alert_cooldown <= 0:
                            approval_rate = approved / max(total, 1)
                            if approval_rate < 0.1:
                                logger.warning(
                                    f"DecisionCoordinator approval rate critically low: "
                                    f"{approval_rate:.1%} ({approved}/{total})"
                                )
                                alert_cooldown = 60

                            if conflict_rate > 0.3:
                                logger.warning( f"DecisionCoordinator conflict rate high: " f"{conflict_rate:.1%}" )
                                alert_cooldown = 60

                        if alert_cooldown > 0:
                            alert_cooldown -= 1

                    except Exception as e:
                        logger.debug(f"DecisionCoordinator stats error: {e}")

                    # ── 3. 批处理状态更新 ──
                    try:
                        for batch_id, batch in list(dc._active_batches.items()):
                            if batch.status.value in ("completed", "rolled_back"):
                                dc._active_batches.pop(batch_id, None)
                    except Exception:
                        pass

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"DecisionCoordinator loop error: {e}")
                    await asyncio.sleep(5)

            logger.info("DecisionCoordinator loop stopped")

        async def _rule_engine_maintenance_loop(self):
            """
            规则引擎维护循环

            职责：
              1. 周期性冲突检测并报告
              2. 清理过期条件缓存
              3. 收集规则性能统计数据
              4. 检测规则效果退化（过高误报率）并发出告警
              5. 标记低效规则建议优化
            """
            rule_cfg = self.config.get("rule_engine", {})
            interval = rule_cfg.get("maintenance_interval_seconds", 300)
            logger.info(f"RuleEngine maintenance loop started (interval={interval}s)")
            alert_cooldown = 0

            while True:
                try:
                    await asyncio.sleep(interval)
                    re = self.rule_engine
                    if not re:
                        continue

                    # ── 1. 冲突检测 ──
                    try:
                        conflicts = re.detect_conflicts()
                        if conflicts:
                            conflict_report = re.get_conflict_report()
                            logger.warning( f"RuleEngine: {conflict_report['conflict_count']} rule conflicts detected" )
                            for c in conflicts[:5]:
                                logger.debug(f"  Conflict: {c[0]} ↔ {c[1]} ({c[2]})")
                    except Exception as e:
                        logger.debug(f"RuleEngine conflict detection error: {e}")

                    # ── 2. 缓存统计与清理 ──
                    try:
                        cache_stats = re.get_cache_stats()
                        if cache_stats.get("entries", 0) > 1000:
                            re.invalidate_cache()
                            logger.info("RuleEngine: condition cache invalidated (size > 1000)")
                    except Exception as e:
                        logger.debug(f"RuleEngine cache stats error: {e}")

                    # ── 3. 规则性能分析 ──
                    try:
                        stats = re.get_rule_stats()
                        low_precision_rules = []
                        for rid, s in stats.items():
                            # 高误报率告警：匹配次数>50且精度<30%
                            if s["matches"] > 50 and s["precision"] < 0.3:
                                low_precision_rules.append((rid, s["precision"], s["matches"]))
                            # 高延迟告警：评估延迟>5000us
                            if s["avg_eval_latency_us"] > 5000:
                                logger.debug( f"RuleEngine: rule '{rid}' high eval latency: " f"{s['avg_eval_latency_us']:.0f}us" )

                        if low_precision_rules and alert_cooldown <= 0:
                            logger.warning(
                                f"RuleEngine: {len(low_precision_rules)} rules with low precision "
                                f"(<30%), consider review"
                            )
                            alert_cooldown = 3  # 3个周期冷却
                    except Exception as e:
                        logger.debug(f"RuleEngine stats error: {e}")

                    # ── 4. 规则组统计 ──
                    try:
                        group_summary = re.get_group_summary()
                        engine_stats = re.get_engine_stats()
                        logger.debug(
                            f"RuleEngine: {engine_stats['total_rules']} rules, "
                            f"{engine_stats['enabled_rules']} enabled, "
                            f"{engine_stats['total_matches']} matches, "
                            f"groups={dict(group_summary)}"
                        )
                    except Exception as e:
                        logger.debug(f"RuleEngine group summary error: {e}")

                    if alert_cooldown > 0:
                        alert_cooldown -= 1

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"RuleEngine maintenance loop error: {e}")
                    await asyncio.sleep(30)

            logger.info("RuleEngine maintenance loop stopped")

        async def _ml_decision_maintenance_loop(self):
            """
            ML决策引擎维护循环

            职责：
              1. 周期性检查是否需要增量重训练（基于漂移检测/时间间隔）
              2. 特征漂移检测（PSI计算 + 漂移级别判定）
              3. 预测质量退化监控
              4. A/B模型对比与自动回滚
              5. 生成模型健康报告日志
            """
            ml_cfg = self.config.get("ml_decision", {})
            interval = ml_cfg.get("maintenance_interval_seconds", 300)
            logger.info(f"MLDecisionEngine maintenance loop started (interval={interval}s)")
            drift_alert_cooldown = 0

            while True:
                try:
                    await asyncio.sleep(interval)
                    ml = self.ml_decision_engine
                    if not ml or not ml._enabled:
                        continue

                    # ── 1. 增量重训练检查 ──
                    try:
                        retrain_result = ml.check_and_retrain()
                        if retrain_result:
                            logger.info(
                                f"MLDecisionEngine: auto-retrained → v{retrain_result.version}, "
                                f"status={retrain_result.status.value}"
                            )
                    except Exception as e:
                        logger.debug(f"MLDecisionEngine retrain check error: {e}")

                    # ── 2. 漂移检测 & 健康报告 ──
                    try:
                        online_status = ml.online_trainer.get_drift_status()
                        drift_level = online_status.get("drift_level", "none")

                        if drift_level != "none" and drift_alert_cooldown <= 0:
                            logger.warning(
                                f"MLDecisionEngine: drift detected — "
                                f"level={drift_level}, "
                                f"mean_err={online_status.get('mean_error', 0):.4f}, "
                                f"buffer={online_status.get('buffer_size', 0)}"
                            )
                            drift_alert_cooldown = 2
                    except Exception as e:
                        logger.debug(f"MLDecisionEngine drift check error: {e}")

                    # ── 3. 预测质量退化检查 ──
                    try:
                        degraded, degradation = ml.health_monitor.check_quality_degradation()
                        if degraded:
                            logger.warning( f"MLDecisionEngine: prediction quality degraded " f"({degradation:.1%}), consider retrain"
                            )
                    except Exception as e:
                        logger.debug(f"MLDecisionEngine quality check error: {e}")

                    # ── 4. A/B模型对比 & 自动回滚 ──
                    try:
                        rolled_back = ml.model_registry.compare_and_rollback(ml._model_id)
                        if rolled_back:
                            logger.warning( f"MLDecisionEngine: auto-rolled back to version {rolled_back}" )
                    except Exception as e:
                        logger.debug(f"MLDecisionEngine rollback check error: {e}")

                    # ── 5. 模型版本摘要日志 ──
                    try:
                        active_v = ml.model_registry.get_active_model(ml._model_id)
                        version_history = ml.model_registry.get_version_history(ml._model_id)
                        prediction_count = ml._prediction_counter
                        n_versions = len(version_history)
                        logger.debug(
                            f"MLDecisionEngine health: active=v{active_v}, "
                            f"versions={n_versions}, predictions={prediction_count}, "
                            f"fitted={ml.model_ensemble.is_fitted()}"
                        )
                    except Exception as e:
                        logger.debug(f"MLDecisionEngine summary error: {e}")

                    if drift_alert_cooldown > 0:
                        drift_alert_cooldown -= 1

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"MLDecisionEngine maintenance loop error: {e}")
                    await asyncio.sleep(30)

            logger.info("MLDecisionEngine maintenance loop stopped")

        async def _rl_agent_maintenance_loop(self):
            """
            RL智能体维护循环

            职责：
              1. 周期性执行训练步（从经验回放中采样学习）
              2. Epsilon衰减监控（含时间衰减：无交易时也逐步降低探索率）
              3. 定期持久化模型
              4. 探索率与性能统计日志
            """
            rl_cfg = self.config.get("rl_agent", {})
            interval = rl_cfg.get("maintenance_interval_seconds", 120)
            logger.info(f"TradingRLAgent maintenance loop started (interval={interval}s)")
            persist_counter = 0
            _last_epsilon_decay = time.time()

            while True:
                try:
                    await asyncio.sleep(interval)
                    rl = self.rl_agent
                    if not rl or not rl.is_enabled():
                        continue

                    # 实盘在线训练显式 opt-in；默认只维护和观测模型，不让权重随运行漂移。
                    if rl._online_training_enabled and not rl._training_frozen:
                        replay_size = len(rl._replay_buffer) if hasattr(rl._replay_buffer, '__len__') else 0
                        if replay_size >= rl._batch_size:
                            for _ in range(min(5, max(1, replay_size // rl._batch_size))):
                                loss = rl.train_step()
                                if loss is not None:
                                    break  # 完成一批次训练
                        else:
                            # 无经验数据时进行时间衰减：避免冷启动时 epsilon=1.0 永久不变
                            now = time.time()
                            if now - _last_epsilon_decay >= 600:  # 每10分钟衰减一次
                                rl._epsilon = max(rl._epsilon_min, rl._epsilon * 0.98)
                                _last_epsilon_decay = now

                    # ── 2. 状态日志 ──
                    stats = rl.get_stats()
                    logger.debug(
                        f"TradingRLAgent: steps={stats['total_steps']}, "
                        f"episodes={stats['episodes_completed']}, "
                        f"epsilon={stats['epsilon']:.4f}, "
                        f"avg_reward={stats['avg_reward']:.4f}, "
                        f"replay={stats['replay_size']}"
                    )

                    # ── 3. 定期持久化 ──
                    persist_counter += 1
                    if persist_counter >= 5:  # 每5个周期保存一次
                        rl._save()
                        persist_counter = 0

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"TradingRLAgent maintenance loop error: {e}")
                    await asyncio.sleep(30)

            logger.info("TradingRLAgent maintenance loop stopped")

        async def _audit_chain_persist_loop(self):
            """
            智能决策引擎审计链持久化循环

            职责：
              1. 周期性将内存中的审计链持久化到磁盘
              2. 清理超过上限的旧审计条目
              3. 确保数据不丢失
            """
            interval = self.config.get("decision", {}).get("audit_persist_interval_seconds", 300)
            logger.info(f"Audit chain persistence loop started (interval={interval}s)")

            while True:
                try:
                    await asyncio.sleep(interval)
                    if not self.intelligent_decision_engine:
                        continue

                    # 持久化审计链（#465：整段落盘走 to_thread，不占事件循环）
                    await asyncio.to_thread(
                        self.intelligent_decision_engine.persist_audit_chain
                    )
                    logger.debug("Audit chain persisted to disk")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Audit chain persistence loop error: {e}")
                    await asyncio.sleep(30)

            logger.info("Audit chain persistence loop stopped")

        async def _risk_budget_refresh_loop(self):
            """
            风险预算周期性刷新循环

            职责：
              1. 每N分钟重新计算风险预算方案
              2. 更新策略收益率和已消耗风险数据
              3. 自动触发阈值突破告警
              4. 持久化快照状态
            """
            rb_cfg = self.config.get("risk_budget", {})
            realloc_cfg = rb_cfg.get("reallocation", {})
            interval = realloc_cfg.get("interval_minutes", 5) * 60  # 默认5分钟
            logger.info(f"RiskBudget refresh loop started (interval={interval}s)")

            while True:
                try:
                    await asyncio.sleep(interval)

                    rbe = self.risk_budget_engine
                    if not rbe or not rbe._enabled:
                        continue

                    # 获取总权益
                    total_equity = 5000.0
                    try:
                        if hasattr(self, 'account_manager') and self.account_manager:
                            total_equity = self.account_manager.get_total_equity()
                        elif rbe._account_manager:
                            total_equity = rbe._account_manager.get_total_equity()
                    except Exception:
                        total_equity = float(
                            self.config.get("trading", {}).get("total_capital", 5000.0)
                        )

                    # 获取活跃策略名称
                    strategy_names = []
                    if self.strategy_manager:
                        strategy_names = self.strategy_manager.get_enabled_strategy_names()
                    elif hasattr(self, 'strategy_engine'):
                        try:
                            container = self.strategy_engine._strategy_container
                            strategy_names = [
                                inst.strategy_type.value if hasattr(inst.strategy_type, 'value')
                                else str(inst.strategy_type)
                                for inst in container.get_all_instances()
                            ]
                        except Exception:
                            strategy_names = ["scalping", "trend", "grid", "arbitrage"]

                    if not strategy_names:
                        strategy_names = list(rbe._strategy_budget_pcts.keys())

                    # 收集策略指标
                    strategy_metrics: Dict[str, Dict[str, float]] = {}
                    current_risk_consumed: Dict[str, float] = {}
                    try:
                        agent = self.allocation_agent if hasattr(self, 'allocation_agent') else None
                        for name in strategy_names:
                            m = {}
                            if agent and hasattr(agent, '_get_strategy_metrics'):
                                m = agent._get_strategy_metrics(name)
                                m["consecutive_losses"] = agent._get_consecutive_count(name, "loss") if hasattr(agent, '_get_consecutive_count') else 0
                            strategy_metrics[name] = m
                            # 估算已消耗风险（当前持仓的VaR估计）
                            mtd = m or {}
                            current_risk_consumed[name] = mtd.get("position_value", 0) * 0.02  # 简化

                        # 更新收益率序列
                        for name in strategy_names:
                            if agent and hasattr(agent, '_get_strategy_returns'):
                                returns = agent._get_strategy_returns(name)
                                if returns:
                                    rbe.update_strategy_returns(name, returns)
                    except Exception as e:
                        logger.debug(f"Failed to collect strategy metrics: {e}")

                    # 获取市场状态
                    market_regime = "unknown"
                    try:
                        if hasattr(self, 'market_regime_engine'):
                            regime_output = self.market_regime_engine.get_regime()
                            if regime_output and isinstance(regime_output, dict):
                                market_regime = regime_output.get("regime", "unknown")
                    except Exception:
                        pass

                    # 计算风险预算方案
                    plan = await rbe.compute_risk_budget_plan(
                        total_equity=total_equity,
                        strategy_names=strategy_names,
                        strategy_metrics=strategy_metrics,
                        current_risk_consumed=current_risk_consumed,
                        market_regime=market_regime,
                    )

                    # ── 阈值突破告警 ──
                    await self._check_risk_budget_alerts(plan)

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"RiskBudget refresh loop error: {e}", exc_info=True)
                    await asyncio.sleep(30)

            logger.info("RiskBudget refresh loop stopped")

        async def _check_risk_budget_alerts(self, plan):
            """
            检查风险预算阈值并触发告警

            告警条件：
              - 总体利用率 > 90% → CRITICAL
              - 总体利用率 > 75% → WARNING
              - 任何策略预算耗尽 → CRITICAL
              - VaR回测失败（Kupiec p < 0.01）→ WARNING
              - 币种集中度超限 → WARNING
              - 预算趋势预测将超过90% → WARNING
            """
            try:
                # 总体利用率告警
                if plan.overall_utilization >= 0.90:
                    msg = (f"[RISK CRITICAL] 总体风险预算利用率 {plan.overall_utilization:.1%}，"
                           f"剩余预算 {plan.total_risk_budget * (1 - plan.overall_utilization):.0f} USDT")
                    logger.warning(msg)
                    if hasattr(self, 'notification_manager'):
                        await self.notification_manager.broadcast(msg, "Risk Budget Alert", "CRITICAL")
                elif plan.overall_utilization >= 0.75:
                    logger.warning(f"[RISK WARNING] 总体风险预算利用率 {plan.overall_utilization:.1%}")

                # 策略耗尽告警
                for name in plan.exhausted_strategies:
                    msg = f"[RISK CRITICAL] 策略 '{name}' 风险预算已耗尽，停止新开仓"
                    logger.warning(msg)
                    if hasattr(self, 'notification_manager'):
                        await self.notification_manager.broadcast(msg, "Strategy Risk Exhausted", "WARNING")

                # 币种集中度告警
                if hasattr(plan, '_symbol_concentration'):
                    for sym, srb in plan._symbol_concentration.items():
                        if srb.warning_level == "critical":
                            msg = (f"[RISK CRITICAL] 币种集中度超限: {sym} VaR95={srb.total_var_95:.0f}USDT, "
                                   f"涉及策略: {srb.contributing_strategies}")
                            logger.warning(msg)

                # VaR回测告警
                if hasattr(plan, '_var_backtest') and plan._var_backtest.status == "fail":
                    msg = f"[RISK WARNING] VaR模型回测失败 (Kupiec p={plan._var_backtest.kupiec_pvalue_95:.4f})，风险估计可能不准确"
                    logger.warning(msg)

                # 预算趋势告警
                if hasattr(plan, '_budget_trend'):
                    trend = plan._budget_trend.get("trend", "")
                    if trend == "rapidly_increasing":
                        msg = f"[RISK WARNING] 风险预算消耗趋势急剧上升，预测将很快超过90%"
                        logger.warning(msg)

            except Exception as e:
                logger.error(f"Risk budget alert check error: {e}")
