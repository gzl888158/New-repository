"""Analysis mixin — analysis loops, contribution, optimization, param opt, backtest mapping."""
import asyncio
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from loguru import logger
import numpy as np

from configs.settings import get_all_symbols


class AnalysisMixin:
        """Analysis, contribution, optimization, parameter optimization, and backtest mapping loops."""

        async def _start_signal_listener(self):
            await self.signal_processor.start_signal_listener(self.redis_cache)

        async def _process_signal(self, signal_data: Dict[str, Any]):
            await self.signal_processor._process_signal(signal_data)

        async def _analysis_loop(self):
            while True:
                try:
                    analysis = self.analyzer.analyze_all_strategies()
                    report = self.analyzer.generate_analysis_report()

                    if report["summary"]["performance_rating"] in ["差", "一般"]:
                        logger.warning(f"Performance alert: {report['summary']['performance_rating']}, PnL: {report['summary']['total_pnl']:.2f}")

                    if analysis["shortcomings"]["total_shortcomings"] > 5:
                        logger.warning(f"High number of shortcomings: {analysis['shortcomings']['total_shortcomings']}")
                except Exception as e:
                    logger.error(f"Analysis loop error: {e}")

                await asyncio.sleep(self._get_loop_interval("analysis", 3600))

        async def _contribution_analysis_loop(self):
            """策略贡献度分析循环：定期执行多维度贡献度评估和快照持久化"""
            contrib_cfg = self.config.get("contribution", {})
            analysis_interval = contrib_cfg.get("analysis_interval_minutes", 120) * 60
            persist_interval = contrib_cfg.get("snapshot_persist_interval_minutes", 60) * 60
            last_persist = datetime.min

            while True:
                try:
                    if not self.contribution_analyzer:
                        await asyncio.sleep(600)
                        continue

                    # 同步动态分配权重
                    try:
                        if hasattr(self.adaptive_controller, 'get_allocations'):
                            allocations = self.adaptive_controller.get_allocations()
                            if allocations:
                                self.contribution_analyzer.set_dynamic_allocations(allocations)
                    except Exception as ae:
                        logger.debug(f"Contribution sync allocations error: {ae}")

                    # 执行7天窗口完整分析
                    snapshot = self.contribution_analyzer.analyze(window="7d")
                    overall_health = snapshot.overall_health_score

                    # P2: 贡献度分析结果回传调整策略权重（闭环反馈）
                    try:
                        suggestions = self.contribution_analyzer.get_capital_reallocation_suggestions(snapshot=snapshot)
                        if suggestions and hasattr(self.adaptive_controller, 'apply_contribution_feedback'):
                            self.adaptive_controller.apply_contribution_feedback(suggestions)
                    except Exception as fb_err:
                        logger.debug(f"Contribution feedback error (non-blocking): {fb_err}")

                    # 健康度告警
                    alert_threshold = contrib_cfg.get("alerts", {}).get("health_danger_threshold", 35)
                    if overall_health < alert_threshold:
                        logger.warning(
                            f"[CONTRIBUTION] System health LOW: {overall_health:.1f}/100 "
                            f"(threshold={alert_threshold})"
                        )

                    # 衰退策略告警
                    declining_count = sum(
                        1 for c in snapshot.strategies.values()
                        if c.trend == "declining"
                    )
                    total_active = sum(
                        1 for c in snapshot.strategies.values()
                        if c.total_trades > 0
                    )
                    declining_ratio = declining_count / max(total_active, 1)
                    declining_threshold = contrib_cfg.get("alerts", {}).get("declining_ratio_threshold", 0.5)
                    if declining_ratio > declining_threshold and total_active >= 2:
                        logger.warning(
                            f"[CONTRIBUTION] {declining_count}/{total_active} strategies declining "
                            f"({declining_ratio:.0%}), consider review"
                        )

                        # P3-3: 全策略衰退时自动恢复
                        if declining_ratio >= 1.0 and overall_health < 35:
                            await self._auto_recover_declining_strategies(
                                snapshot, declining_count, overall_health
                            )

                    # 协同效应告警
                    synergy_low = contrib_cfg.get("alerts", {}).get("synergy_low_threshold", 0.3)
                    if snapshot.synergy_score < synergy_low and len(snapshot.strategies) >= 2:
                        logger.warning(
                            f"[CONTRIBUTION] Strategy synergy LOW: {snapshot.synergy_score:.2f}"
                        )

                    # 持久化快照（按独立间隔）
                    now = datetime.now()
                    if (now - last_persist).total_seconds() >= persist_interval:
                        self.contribution_analyzer.persist_snapshot(snapshot)
                        last_persist = now

                    logger.debug(
                        f"[CONTRIBUTION] Analysis complete: health={overall_health:.1f}, "
                        f"synergy={snapshot.synergy_score:.2f}, "
                        f"lifecycle={snapshot.lifecycle_summary}"
                    )

                except Exception as e:
                    logger.error(f"Contribution analysis loop error: {e}")

                await asyncio.sleep(analysis_interval)

        async def _auto_recover_declining_strategies(self, snapshot, declining_count: int, health: float):
            """P3-3: 全策略衰退自动恢复

            当所有活跃策略都处于衰退趋势且系统健康度低于阈值时，自动执行恢复操作：
            1. 重置智能体过拒状态
            2. 降低信号质量阈值
            3. 清理策略性能计数器
            4. 记录恢复事件
            """
            try:
                # 冷却保护：6小时内不重复触发
                if hasattr(self, '_last_auto_recovery_ts'):
                    cooldown = timedelta(hours=6)
                    if datetime.now() - self._last_auto_recovery_ts < cooldown:
                        logger.debug(
                            f"P3-3: Auto-recovery cooldown active "
                            f"(last={self._last_auto_recovery_ts.strftime('%H:%M')}, "
                            f"next allowed after {(self._last_auto_recovery_ts + cooldown).strftime('%H:%M')})"
                        )
                        return

                logger.warning(
                    f"P3-3: Auto-recovery triggered - {declining_count} strategies declining, "
                    f"health={health:.1f}/100"
                )

                recovery_actions = []

                # 1. 重置智能体过拒状态
                if hasattr(self, 'intelligent_agent') and self.intelligent_agent:
                    try:
                        # P2-12: 检查已退出策略，跳过恢复
                        for strategy_name in list(snapshot.strategies.keys()):
                            if hasattr(self.intelligent_agent, 'is_strategy_exited') and \
                               self.intelligent_agent.is_strategy_exited(strategy_name):
                                logger.info(
                                    f"P2-12: Skipping auto-recovery for '{strategy_name}' "
                                    f"— strategy is permanently exited"
                                )
                                recovery_actions.append(f"{strategy_name} skipped (exited)")

                        if hasattr(self.intelligent_agent, '_auto_reset'):
                            self.intelligent_agent._auto_reset()
                            recovery_actions.append("intelligent_agent reset")
                    except Exception as e:
                        logger.debug(f"P3-3: Agent reset failed: {e}")

                # 2. 降低信号质量阈值（临时放宽以激活交易）
                if hasattr(self, 'adaptive_controller') and self.adaptive_controller:
                    try:
                        strategies_config = self.adaptive_controller.config.get("strategies", {})
                        mini_bt = getattr(getattr(self, "strategy_manager", None), "_mini_backtester", None)
                        for strategy_name in snapshot.strategies:
                            if snapshot.strategies[strategy_name].trend == "declining":
                                # 负期望策略不允许自动恢复，需人工确认
                                if mini_bt and mini_bt.has_negative_expectancy(strategy_name):
                                    logger.info(
                                        f"P3-3: Skipping auto-recovery for '{strategy_name}' "
                                        f"— negative expectancy (requires human review)"
                                    )
                                    recovery_actions.append(f"{strategy_name} skipped (negative expectancy)")
                                    continue
                                current_quality = strategies_config.get(strategy_name, {}).get(
                                    "min_signal_quality"
                                )
                                if current_quality is not None:
                                    # 降低10%但不超过下限，且只降不升（避免与空闲优化已放宽到0.10的阈值打架）
                                    new_quality = min(current_quality, max(0.10, current_quality * 0.9))
                                    strategies_config[strategy_name]["min_signal_quality"] = new_quality
                                    # 同步热更新运行中的策略实例
                                    optimizer = getattr(self.adaptive_controller, '_strategy_optimizer', None)
                                    if optimizer:
                                        instance = optimizer._strategy_instances.get(strategy_name)
                                        if instance and hasattr(instance, "apply_param_update"):
                                            try:
                                                instance.apply_param_update({"min_signal_quality": new_quality})
                                            except Exception:
                                                pass
                                    recovery_actions.append(
                                        f"{strategy_name} quality {current_quality:.3f}->{new_quality:.3f}"
                                    )
                    except Exception as e:
                        logger.debug(f"P3-3: Quality threshold adjust failed: {e}")

                # 3. 清理智能体性能计数器（性能追踪存于 intelligent_agent._strategy_performance）
                if hasattr(self, 'intelligent_agent') and self.intelligent_agent:
                    try:
                        perf = getattr(self.intelligent_agent, '_strategy_performance', None)
                        if isinstance(perf, dict):
                            for strategy_name in snapshot.strategies:
                                if perf.pop(strategy_name, None) is not None:
                                    recovery_actions.append(f"{strategy_name} performance cleared")
                    except Exception as e:
                        logger.debug(f"P3-3: Performance clear failed: {e}")

                # 4. 记录恢复事件
                logger.info(
                    f"P3-3: Auto-recovery complete: {len(recovery_actions)} actions: "
                    f"{', '.join(recovery_actions[:5])}"
                )

                # 防止短时间内重复触发
                self._last_auto_recovery_ts = datetime.now()

            except Exception as e:
                logger.error(f"P3-3: Auto-recovery error: {e}")

        async def _optimization_loop(self):
            while True:
                try:
                    recommendations = await self.optimizer.optimize_all_strategies()

                    optimized_count = sum(1 for s in recommendations.values() if isinstance(s, dict) and s.get("optimized"))
                    if optimized_count > 0:
                        logger.info(f"Optimization completed: {optimized_count} strategies optimized")

                        applied = await self.optimizer.apply_optimizations(recommendations)
                        if applied["total_applied"] > 0:
                            await self.optimizer.persist_config()
                            logger.info(f"Applied {applied['total_applied']} optimizations and persisted config")

                    progress = self.optimizer.get_learning_progress()
                    if progress["improvement_rate"] > 0.5:
                        logger.info(f"Learning improvement rate: {progress['improvement_rate']:.1%}")
                except Exception as e:
                    logger.error(f"Optimization loop error: {e}")

                await asyncio.sleep(self._get_loop_interval("optimization", 86400))

        def _map_params_to_backtest(self, strategy_name: str, params: Dict[str, Any]):
            """将策略参数映射到回测引擎的均线交叉参数。"""
            if strategy_name == "trend":
                fast = int(round(params.get("ema_fast", params.get("fast_period", 5))))
                slow = int(round(params.get("ema_slow", params.get("slow_period", 20))))
            else:
                fast = int(round(params.get("ema_fast", params.get("fast_period", 5))))
                slow = int(round(params.get("ema_slow", params.get("slow_period", 20))))
            if fast >= slow:
                fast = max(1, slow - 1)
            return fast, slow

        def _build_param_fitness_fn(self, strategy_name: str, symbol: str,
                                    candles: list) -> Any:
            """构建真实适应度函数：基于已加载K线的回测评估，返回夏普比率。

            修复：scalping 参数(RSI/止盈/止损/持仓时长)此前被 _map_params_to_backtest
            压平成不存在的 ema_fast/ema_slow 键 → 恒 MA(5,20)，导致所有候选参数回测
            结果相同、fitness 恒等退化为固定值。现按策略分支：scalping 走 RSI 均值回归
            回测(参数真实驱动)，其余策略走 MA 交叉回测。
            """
            def fitness(params: Dict[str, float], data=None) -> float:
                try:
                    # WF 门禁通道：data 传入蜡烛切片(list[dict])时按切片重估，
                    # 实现时序样本外验证；其余调用沿用闭包绑定的全量蜡烛
                    eff_candles = candles
                    if isinstance(data, list) and data and isinstance(data[0], dict):
                        eff_candles = data
                    if strategy_name == "scalping":
                        res = self.backtest_engine.run_scalping_with_candles(
                            eff_candles, symbol, strategy_name,
                            initial_capital=100.0, leverage=6,
                            rsi_period=int(round(params.get("rsi_period", 4))),
                            rsi_oversold=float(params.get("rsi_oversold", 30.0)),
                            rsi_overbought=float(params.get("rsi_overbought", 70.0)),
                            profit_target_min=float(params.get("profit_target_min", 0.008)),
                            stop_loss=float(params.get("stop_loss", 0.005)),
                            max_hold_minutes=int(round(params.get("max_hold_minutes", 10))),
                        )
                    else:
                        fast, slow = self._map_params_to_backtest(strategy_name, params)
                        res = self.backtest_engine.run_with_candles(
                            eff_candles, symbol, strategy_name,
                            initial_capital=100.0, leverage=6,
                            fast_period=fast, slow_period=slow,
                        )
                    summary = res.summary()
                    if "error" in summary:
                        return 0.0
                    sharpe = float(summary.get("sharpe_ratio", 0.0))
                    net_pnl = float(summary.get("net_pnl", 0.0))
                    # 无交易或零方差时退化为净收益
                    return sharpe if abs(sharpe) >= 1e-9 else net_pnl
                except Exception as e:
                    logger.debug(f"Backtest fitness eval error: {e}")
                    return float('-inf')
            return fitness

        def _build_param_opt_recommendation(self, strategy_name: str, result) -> Optional[Dict[str, Any]]:
            """将编排器最优参数转换为 StrategyOptimizer 可应用的建议（仅精确匹配键）。

            这是三层优化器的关键握手点：编排器(慢速全搜索) → StrategyOptimizer
            (应用+持久化+版本回滚)，ParameterAdaptor(在线微调) 随后以新配置为基线。
            """
            if not result or not result.best_params:
                return None
            strategies_cfg = self.config.get("strategies", {}) or {}
            strategy_cfg = strategies_cfg.get(strategy_name, {}) if isinstance(strategies_cfg, dict) else {}
            changes = {}
            for k, v in result.best_params.items():
                if k in strategy_cfg:
                    changes[k] = v
            if not changes:
                logger.info(f"Param optimization [{strategy_name}]: no exact-match config keys to apply "
                            f"(best_params={list(result.best_params.keys())})")
                return None
            return {
                strategy_name: {
                    "strategy": strategy_name,
                    "optimized": True,
                    "changes": changes,
                    "recommendations": [],
                }
            }

        async def _run_param_optimization(self):
            """执行统一参数优化编排（真实回测评估 + 调度触发闭环）。"""
            if not self.param_optimizer or not self.backtest_engine:
                logger.debug("ParameterOptimizationOrchestrator not available, skipping param optimization")
                return

            supported = {"trend", "grid", "scalping", "arbitrage"}
            try:
                strategy_names = [n for n in self.strategy_manager.get_enabled_strategy_names()
                                  if n in supported] if self.strategy_manager else ["trend"]
            except Exception:
                strategy_names = ["trend"]
            if not strategy_names:
                logger.debug("No supported strategies for param optimization")
                return

            try:
                symbols = get_all_symbols(self.config)
                symbol = symbols[0] if symbols else "BTC-USDT-SWAP"
            except Exception:
                symbol = "BTC-USDT-SWAP"

            opt_cfg = self.config.get("parameter_optimization", {})
            bar = opt_cfg.get("backtest_bar", "1H")
            days = int(opt_cfg.get("backtest_days", 30))

            for strategy_name in strategy_names:
                try:
                    candles = await asyncio.to_thread(
                        self.backtest_engine.fetch_historical_klines, symbol, bar, days
                    )
                    if len(candles) < 20:
                        logger.warning(f"Param optimization: insufficient candles for {symbol}, skip {strategy_name}")
                        continue

                    fitness_fn = self._build_param_fitness_fn(strategy_name, symbol, candles)
                    close_prices = np.array([float(c["close"]) for c in candles], dtype=np.float64)
                    param_defs = self.param_optimizer.define_strategy_params(strategy_name)

                    # 自动寻优闭环：优化 → 回测 → 上线 → 反馈（协调器 fail-closed 门控上线）
                    # candles 传入协调器供 #4 WF/MC 稳健性门禁做样本外切片重估
                    report = await self.auto_optimization.run_cycle(
                        strategy_name,
                        fitness_fn=fitness_fn,
                        param_defs=param_defs,
                        price_data=close_prices,
                        candles=candles,
                    )
                    logger.info(
                        f"Auto optimization [{strategy_name}] status={report.status} "
                        f"decision={report.deploy_decision} fitness={report.best_fitness:.4f} "
                        f"feedback_score={report.feedback_score:.3f} applied={report.deploy_applied}"
                    )
                except Exception as e:
                    logger.error(f"Param optimization failed for {strategy_name}: {e}")

        async def _param_optimization_loop(self):
            """统一参数优化调度循环（默认每周触发一次）。

            启动后先延迟首跑：避免每次重启立即触发「4 策略 × 千次回测」的完整优化，
            与启动阶段初始化和交易信号处理竞争 CPU/事件循环资源。
            """
            first_delay = self._get_loop_interval("param_optimization_first_delay", 3600)
            logger.info(f"Param optimization first run scheduled in {first_delay}s (avoid startup contention)")
            await asyncio.sleep(first_delay)
            while True:
                try:
                    await self._run_param_optimization()
                except Exception as e:
                    logger.error(f"Param optimization loop error: {e}")
                await asyncio.sleep(self._get_loop_interval("param_optimization", 86400 * 7))

