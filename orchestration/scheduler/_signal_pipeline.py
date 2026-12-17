"""Signal pipeline mixin — daily review/report, risk callbacks, contract scan, algo maintenance."""
import asyncio
import os
import time
from datetime import datetime, timedelta
from loguru import logger

from core.event_id import EventIDGenerator
from utils.atomic_writer import atomic_write_json
from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol
from kernel.independent_lane import lane_symbol_ceiling
from risk.contract_risk_analyzer import RiskLevel


class SignalPipelineMixin:
        """Daily review/report loops, risk event callbacks, contract risk scan, algo orders maintenance, strategy signal handling."""

        async def _on_daily_review_completed(self, report) -> None:
            """每日复盘完成回调：发送通知"""
            try:
                summary = report.summary
                recs = report.recommendations
                msg = (
                    f"📊 每日复盘 [{report.date}]\n"
                    f"交易: {summary.get('total_trades', 0)}笔 | "
                    f"净盈亏: {summary.get('total_net_pnl', 0):.2f}U | "
                    f"有效币种: {summary.get('effective_symbols', 0)}/{summary.get('symbols_reviewed', 0)}\n"
                )
                if recs:
                    msg += "建议:\n" + "\n".join(f"  • {r}" for r in recs[:3])
                await self.notification_manager.broadcast(msg, "Daily Review", "INFO")
            except Exception as e:
                logger.debug(f"Daily review notification error: {e}")

        async def _on_monthly_plan_generated(self, plan) -> None:
            """月度迭代计划生成回调：发送通知"""
            try:
                summary = plan.summary
                msg = (
                    f"📈 月度迭代计划 [{plan.month}]\n"
                    f"月收益: {summary.get('monthly_return_pct', 0):.2%} | "
                    f"淘汰币种: {len(plan.symbols_to_remove)} | "
                    f"参数调整: {len(plan.strategy_param_adjustments)}项 | "
                    f"系统修复: {len(plan.system_fixes)}项\n"
                )
                if plan.symbols_to_remove:
                    msg += f"淘汰: {', '.join(plan.symbols_to_remove[:5])}\n"
                await self.notification_manager.broadcast(msg, "Monthly Iteration Plan", "INFO")
            except Exception as e:
                logger.debug(f"Monthly plan notification error: {e}")

        async def _daily_review_loop(self) -> None:
            """
            每日复盘循环

            每天凌晨02:00执行昨日复盘，生成DailyReviewReport并持久化
            """
            logger.info("Daily review loop started")
            while True:
                try:
                    now = datetime.now()
                    # 计算到下一个02:00的等待时间
                    target = now.replace(hour=2, minute=0, second=0, microsecond=0)
                    if now >= target:
                        target = target + timedelta(days=1)
                    wait_seconds = (target - now).total_seconds()
                    logger.info(f"Next daily review at {target.isoformat()} (in {wait_seconds/3600:.1f}h)")
                    await asyncio.sleep(wait_seconds)

                    # 执行复盘（复盘昨日）
                    yesterday = datetime.now() - timedelta(days=1)
                    await self.review_engine.run_daily_review(yesterday)

                    # 检查是否月初（1-3号），触发月度迭代（幂等：每天最多触发一次）
                    if 1 <= datetime.now().day <= 3:
                        month_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m")
                        plan = self.review_engine.get_monthly_plan(month_str)
                        if plan is None:
                            await self.review_engine.run_monthly_iteration()

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Daily review loop error: {e}")
                    await asyncio.sleep(3600)

        async def _daily_report_loop(self) -> None:
            """每日账单生成与历史分析循环

            每天凌晨 03:00 生成前一日交易账单，保存到 data/reports/ 目录。
            每周日凌晨 04:00 生成历史分析报告（含优化建议）。
            同时保存 TradeAuditor 状态。
            """
            logger.info("Daily report loop started (bill generation + historical analysis)")
            while True:
                try:
                    now = datetime.now()
                    # 计算到下一个 03:00 的等待时间
                    target = now.replace(hour=3, minute=0, second=0, microsecond=0)
                    if now >= target:
                        target = target + timedelta(days=1)
                    wait_seconds = (target - now).total_seconds()
                    logger.info(f"Next daily report at {target.isoformat()} (in {wait_seconds/3600:.1f}h)")
                    await asyncio.sleep(wait_seconds)

                    # ── 1. 生成日账单 ──
                    if hasattr(self, 'trade_auditor') and self.trade_auditor:
                        try:
                            daily_report = self.trade_auditor.generate_daily_report()
                            if daily_report:
                                # 保存日账单到文件
                                report_dir = os.path.join(
                                    self.config.get("data_dir", "./data"), "reports"
                                )
                                os.makedirs(report_dir, exist_ok=True)
                                report_date = daily_report.get("date", datetime.now().date().isoformat())
                                report_path = os.path.join(report_dir, f"daily_report_{report_date}.json")
                                atomic_write_json(report_path, daily_report)

                                summary = daily_report.get("summary", {})
                                logger.info( f"Daily report generated: {report_date} | " f"trades={summary.get('total_trades', 0)} | "
                                    f"win_rate={summary.get('win_rate', 0):.1%} | "
                                    f"net_pnl={summary.get('net_pnl', 0):.4f} | "
                                    f"fee={summary.get('total_fee', 0):.4f} | "
                                    f"saved to {report_path}"
                                )
                        except Exception as e:
                            logger.error(f"Daily report generation error: {e}")

                    # ── 2. 保存审核状态 ──
                    if hasattr(self, 'trade_auditor') and self.trade_auditor:
                        try:
                            self.trade_auditor.save_state()
                            logger.debug("TradeAuditor state saved")
                        except Exception as e:
                            logger.error(f"TradeAuditor save state error: {e}")

                    # ── 3. 每周日生成历史分析报告 ──
                    if now.weekday() == 6:  # Sunday
                        if hasattr(self, 'trade_auditor') and self.trade_auditor:
                            try:
                                history = self.trade_auditor.generate_history_analysis(days=7)
                                if history and "error" not in history:
                                    report_dir = os.path.join(
                                        self.config.get("data_dir", "./data"), "reports"
                                    )
                                    os.makedirs(report_dir, exist_ok=True)
                                    week_str = now.strftime("%Y-W%W")
                                    report_path = os.path.join(report_dir, f"weekly_analysis_{week_str}.json")
                                    atomic_write_json(report_path, history)

                                    summary = history.get("summary", {})
                                    suggestions = history.get("suggestions", [])
                                    logger.info( f"Weekly analysis generated: {week_str} | " f"trades={summary.get('total_trades', 0)} | "
                                        f"win_rate={summary.get('win_rate', 0):.1%} | "
                                        f"total_pnl={summary.get('total_pnl', 0):.4f} | "
                                        f"max_dd={summary.get('max_drawdown', 0):.4f} | "
                                        f"suggestions={len(suggestions)} | "
                                        f"saved to {report_path}"
                                    )
                                    # 打印优化建议
                                    for s in suggestions:
                                        logger.info(f"  [Suggestion] {s}")
                            except Exception as e:
                                logger.error(f"Weekly analysis generation error: {e}")

                    # ── 4. 每月1日生成月度分析报告 ──
                    if now.day == 1:
                        if hasattr(self, 'trade_auditor') and self.trade_auditor:
                            try:
                                history = self.trade_auditor.generate_history_analysis(days=30)
                                if history and "error" not in history:
                                    report_dir = os.path.join(
                                        self.config.get("data_dir", "./data"), "reports"
                                    )
                                    os.makedirs(report_dir, exist_ok=True)
                                    month_str = now.strftime("%Y-%m")
                                    report_path = os.path.join(report_dir, f"monthly_analysis_{month_str}.json")
                                    atomic_write_json(report_path, history)
                                    logger.info(f"Monthly analysis generated: {month_str} | saved to {report_path}")
                            except Exception as e:
                                logger.error(f"Monthly analysis generation error: {e}")

                    # ── 5. 智能体性能摘要 + P12健康状态 ──
                    if hasattr(self, 'intelligent_agent') and self.intelligent_agent:
                        try:
                            perf_summary = self.intelligent_agent.get_performance_summary()
                            logger.info(
                                f"IntelligentAgent status: epoch={perf_summary.get('learning_epoch', 0)} | "
                                f"alerts={perf_summary.get('active_alerts', 0)} | "
                                f"strategies={len(perf_summary.get('strategies', {}))}"
                            )

                            # P12: 健康状态报告
                            health = self.intelligent_agent.get_health_status()
                            logger.info(
                                f"P12 AgentHealth: {health['health']} | "
                                f"audits={health['decision_stats']['total_audits']} | "
                                f"approve={health['decision_stats']['approve_rate']:.1%} | "
                                f"reject={health['decision_stats']['reject_rate']:.1%} | "
                                f"reject_1h={health['decision_stats']['rejection_rate_1h']:.1%} | "
                                f"bl={health['blacklist_count']} paused={health['paused_strategies_count']} | "
                                f"hr_risk={health['current_hour_risk']}"
                            )

                            # P12: 决策统计报告
                            d_stats = self.intelligent_agent.get_decision_stats()
                            if d_stats["total_audits"] > 0:
                                logger.info(
                                    f"P12 DecisionStats: {d_stats['total_audits']} audits | "
                                    f"approve={d_stats['approve_rate']:.1%} reject={d_stats['reject_rate']:.1%} "
                                    f"reduce={d_stats.get('reduce_rate', 0):.1%} delay={d_stats.get('delay_rate', 0):.1%} | "
                                    f"reject_1h={d_stats['rejection_rate_1h']:.1%} | "
                                    f"consec_rej={d_stats['consecutive_rejections']}"
                                )
                                if d_stats["top_rejection_reasons"]:
                                    top_reason = d_stats["top_rejection_reasons"][0]
                                    logger.info(f"P12 Top rejection: {top_reason[0][:60]} ({top_reason[1]}次)")

                            # P12: 健康异常告警
                            if not health["is_healthy"]:
                                logger.warning(
                                    f"P12 Agent UNHEALTHY: {health['health']} | "
                                    f"stale_data={health['market_data_stale']} | "
                                    f"reject_1h={health['decision_stats']['rejection_rate_1h']:.1%}"
                                )
                        except Exception as e:
                            logger.error(f"IntelligentAgent summary error: {e}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Daily report loop error: {e}")
                    await asyncio.sleep(3600)

        # ---- 激进合约风险分析回调 ----

        async def _on_risk_pause_new(self, alert) -> None:
            """风险响应：暂停开新仓"""
            logger.warning(f"[RiskAction] 暂停开新仓: {alert.message}")
            # 通过全局风控标记暂停
            if hasattr(self.global_risk, 'set_new_order_paused'):
                self.global_risk.set_new_order_paused(True, alert.message)

        async def _on_risk_pause_strategy(self, alert) -> None:
            """风险响应：暂停策略"""
            logger.warning(f"[RiskAction] 暂停策略: {alert.message}")
            self._emergency_stop_strategies(alert.message)

        async def _on_risk_emergency_close(self, alert) -> None:
            """风险响应：紧急全平"""
            logger.critical(f"[RiskAction] 紧急全平: {alert.message}")
            self._emergency_close_all(alert.message)

        async def _on_risk_reduce_size(self, alert) -> None:
            """风险响应：缩仓30%"""
            symbol = alert.symbol
            if not symbol:
                return
            # #166：仓位数量取自 get_positions()＝交易所全量持仓，豁免合约整体不碰
            if is_protected_symbol(symbol, "合约风险缩仓30%"):
                guard_skip_receipt(symbol, "合约风险缩仓30%")
                return

            # P6: 冷却期检查，防止同一币种频繁缩仓
            now = time.time()
            last_ts = self._last_reduce_size_ts.get(symbol, 0)
            if now - last_ts < self._reduce_size_cooldown:
                logger.debug(f"P6: reduce_size cooldown for {symbol}, {now - last_ts:.0f}s remaining")
                return

            logger.warning(f"[RiskAction] 缩仓30%: {symbol} - {alert.message}")
            if self.okx_client:
                try:
                    positions = await asyncio.to_thread(self.okx_client.get_positions)
                    for pos_data in (positions or []):
                        inst_id = pos_data.get("instId", "")
                        if inst_id == symbol:
                            pos_qty = float(pos_data.get("pos", 0))
                            if pos_qty != 0:
                                pos_side = pos_data.get("posSide", "long")
                                reduce_signal = {
                                    "symbol": symbol,
                                    "strategy_name": "system",
                                    "signal_type": "reduce_position",
                                    "direction": "sell" if pos_side == "long" else "buy",
                                    "price": 0,
                                    "quantity": await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, abs(pos_qty) * 0.3),
                                    "leverage": 5,
                                    "reduce_ratio": 0.3,
                                    "confidence": 1.0,
                                    "reduce_only": True,
                                    "reason": f"contract_risk: {alert.message}",
                                    "priority": 500,
                                    "timestamp": datetime.now().isoformat()
                                }
                                await self.order_executor.handle_signal(reduce_signal)
                                self._last_reduce_size_ts[symbol] = now
                                break
                except Exception as e:
                    logger.error(f"Risk reduce_size error: {e}")

        async def _on_risk_adjust_leverage(self, alert) -> None:
            """风险响应：降低杠杆（r185：按交易所持仓实际 mgnMode/posSide 下发）"""
            symbol = alert.symbol
            logger.warning(f"[RiskAction] 降低杠杆: {symbol} - {alert.message}")
            # 安全检查：过滤无效的交易对名称（如"ALL"、空字符串等）
            if not symbol or symbol == "ALL" or "-" not in symbol:
                logger.warning(f"[RiskAction] 跳过无效交易对: {symbol}")
                return
            # r185：手动仓不碰（降杠杆会改交易所持仓设置）；与缩仓30%共用 guard-disposition 回执
            if is_protected_symbol(symbol, "合约风险调整杠杆"):
                guard_skip_receipt(symbol, "合约风险调整杠杆")
                return
            if not self.okx_client or not hasattr(self.okx_client, 'set_leverage'):
                return
            try:
                target_leverage = 5
                positions = await asyncio.to_thread(self.okx_client.get_positions) or []
                targets = []
                for pos_data in positions:
                    if pos_data.get("instId") != symbol:
                        continue
                    try:
                        if abs(float(pos_data.get("pos", 0) or 0)) <= 0:
                            continue
                    except (TypeError, ValueError):
                        continue
                    targets.append(pos_data)
                if not targets:
                    logger.warning(f"[RiskAction] 降低杠杆跳过 {symbol}: 交易所无持仓（可能已平仓）")
                    return
                for pos_data in targets:
                    mgn_mode = str(pos_data.get("mgnMode") or "").strip().lower()
                    if mgn_mode not in ("cross", "isolated"):
                        mgn_mode = "isolated"
                    pos_side = pos_data.get("posSide")
                    if pos_side == "net":
                        pos_side = None
                    try:
                        cur_lever = float(pos_data.get("lever") or 0)
                    except (TypeError, ValueError):
                        cur_lever = 0.0
                    # r186：独立高杠杆短线通道自有持仓在其杠杆封顶内不被降杠杆（20x 是通道设计上限）
                    _lane_ceiling = lane_symbol_ceiling(
                        getattr(self, "config", None),
                        getattr(getattr(self, "trade_journal", None), "_open_positions", None), symbol)
                    if _lane_ceiling and cur_lever and cur_lever <= _lane_ceiling:
                        logger.info(f"[RiskAction] 降低杠杆跳过 {symbol}: 独立通道持仓 {cur_lever:.0f}x ≤ 通道封顶 {_lane_ceiling}x")
                        continue
                    if cur_lever and cur_lever <= target_leverage:
                        logger.info(f"[RiskAction] 降低杠杆跳过 {symbol}: 当前 {cur_lever:.0f}x ({mgn_mode}) 已 ≤ {target_leverage}x")
                        continue
                    result = await asyncio.to_thread(
                        self.okx_client.set_leverage, symbol, target_leverage,
                        pos_side=pos_side, mgn_mode=mgn_mode)
                    if result is None:
                        logger.error(f"[RiskAction] 降低杠杆失败 {symbol}: set_leverage 返回 None (mgnMode={mgn_mode}, posSide={pos_side})")
                    else:
                        got = str((result or {}).get("lever") or "")
                        if got and got != str(target_leverage):
                            logger.warning(f"[RiskAction] 降低杠杆回执不一致 {symbol}: 目标 {target_leverage}x，回执 {got}x")
                        logger.warning(
                            f"[RiskAction] 降低杠杆已生效 {symbol}: {cur_lever:.0f}x→{target_leverage}x "
                            f"mgnMode={mgn_mode} posSide={pos_side} lever回执={got or '?'}")
            except Exception as e:
                logger.error(f"Risk adjust_leverage error: {e}")

        async def _contract_risk_scan_loop(self) -> None:
            """
            激进合约风险扫描循环

            周期性执行三维风险扫描（市场行情+程序技术+策略逻辑），
            自动执行分级响应，联动五层风控
            """
            interval = self._get_loop_interval("contract_risk_scan", 30)
            logger.info(f"Contract risk scan loop started (interval={interval}s)")
            while True:
                try:
                    await asyncio.sleep(interval)

                    # 获取持仓数据
                    positions = []
                    try:
                        raw_positions = await asyncio.to_thread(self.okx_client.get_positions)
                        positions = raw_positions if raw_positions else []
                    except Exception:
                        pass

                    # 获取策略统计（从策略引擎收集）
                    strategy_stats = {}
                    try:
                        if hasattr(self, 'strategy_engine'):
                            container = self.strategy_engine._strategy_container
                            for instance in container.get_all_instances():
                                strat_name = instance.strategy_type.value if hasattr(instance.strategy_type, 'value') else str(instance.strategy_type)
                                metrics = instance.metrics if hasattr(instance, 'metrics') else None
                                key = f"{strat_name}:{instance.symbol}"
                                strategy_stats[key] = {
                                    "strategy_name": strat_name,
                                    "symbol": instance.symbol,
                                    "consecutive_losses": getattr(metrics, 'losing_trades', 0) if metrics else 0,
                                    "drawdown_pct": getattr(metrics, 'max_drawdown', 0) if metrics else 0,
                                    "live_win_rate": getattr(metrics, 'win_rate', 0.5) if metrics else 0.5,
                                    "backtest_win_rate": 0.5,
                                    "live_trades": (getattr(metrics, 'winning_trades', 0) + getattr(metrics, 'losing_trades', 0)) if metrics else 0,
                                    "leverage": instance.config.get('leverage', 5) if hasattr(instance, 'config') else 5,
                                    "position_ratio": abs(instance.position_size) / max(float(self.config.get("trading", {}).get("total_capital", 509.0)), 1) if hasattr(instance, 'position_size') else 0.0,
                                }
                    except Exception as e:
                        logger.debug(f"Strategy stats collection error: {e}")

                    # 记录API调用结果到技术风险检测器（每次扫描记录一次汇总状态）
                    try:
                        if hasattr(self.risk_gate, '_api_call_times'):
                            error_count = getattr(self.risk_gate, '_api_error_count', 0)
                            total_count = len(self.risk_gate._api_call_times)
                            # 记录本次扫描周期内的错误增量
                            if total_count > 0 and error_count > 0:
                                self.contract_risk_analyzer._technical.record_api_result(
                                    is_error=True,
                                    error_code="api_error_summary"
                                )
                            else:
                                self.contract_risk_analyzer._technical.record_api_result(
                                    is_error=False,
                                    error_code=""
                                )
                    except Exception:
                        pass

                    # 执行全维度扫描
                    alerts = await self.contract_risk_analyzer.full_scan(
                        positions=positions,
                        strategy_stats=strategy_stats
                    )

                    # 记录EMERGENCY/CRITICAL级别告警到通知
                    for alert in alerts:
                        if alert.level in (RiskLevel.EMERGENCY, RiskLevel.CRITICAL):
                            try:
                                await self.notification_manager.broadcast(
                                    f"[{alert.level.value.upper()}] {alert.category.value}: {alert.message}",
                                    "Contract Risk Alert",
                                    alert.level.value.upper()
                                )
                            except Exception:
                                pass

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Contract risk scan loop error: {e}")
                    await asyncio.sleep(interval * 2)

        async def _algo_orders_maintenance_loop(self) -> None:
            """算法订单维护循环：刷新场所行情 + 更新成交量分布"""
            interval = self._get_loop_interval("algo_orders_maintenance", 60)
            if not self.smart_order_router:
                return
            logger.info(f"Algo orders maintenance loop started (interval={interval}s)")

            # 使用配置中启用的所有交易对
            from configs.settings import get_all_symbols
            try:
                symbols = get_all_symbols(self.config)
            except Exception:
                symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"]

            while True:
                try:
                    await asyncio.sleep(interval)

                    # 1. 刷新场所实时行情（价差、深度）
                    if self.smart_order_router and self.okx_client:
                        await self.smart_order_router.refresh_venue_market_data(symbols[:5])

                    # 2. 刷新 VWAP 成交量分布（每5个循环刷新一次，节省API调用）
                    if self.vwap_executor and getattr(self, '_algo_maintenance_count', 0) % 5 == 0:
                        for sym in symbols[:3]:
                            try:
                                await self.vwap_executor.refresh_volume_profile(sym, bar="1H", lookback_bars=168)
                            except Exception:
                                pass

                    self._algo_maintenance_count = getattr(self, '_algo_maintenance_count', 0) + 1

                    # 3. 持久化执行监控数据到文件（供 Dashboard 读取）——#445：同步文件写不得坐在维护循环上
                    if self.algo_execution_engine:
                        await asyncio.to_thread(self.algo_execution_engine.persist_monitor_state)
                    if self.execution_quality_monitor:
                        await asyncio.to_thread(self._persist_quality_monitor_state)

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Algo orders maintenance loop error: {e}")
                    await asyncio.sleep(interval * 2)

        def _on_strategy_signal(self, signal) -> None:
            """
            策略引擎信号回调

            将策略计算引擎产生的高质量信号传递给信号处理器
            """
            try:
                symbol = signal.symbol
                signal_type = signal.signal_type.value
                weight = signal.weight
                reason = signal.reason

                logger.info(f"StrategyEngine signal: {symbol} {signal_type} (weight={weight:.2f}) - {reason}")

                # 将信号写入Redis，供信号处理器消费
                # P0: 信号生成阶段即生成全链路 traceID，贯穿 信号→裁决→订单→记账
                trace_id = EventIDGenerator.get_instance().generate()
                signal_data = {
                    "trace_id": trace_id,
                    "symbol": symbol,
                    "signal_type": signal_type,
                    "price": signal.price,
                    "quantity": signal.quantity,
                    "weight": weight,
                    "level": signal.level.value,
                    "source": signal.source.value,
                    "reason": reason,
                    "timestamp": signal.timestamp.isoformat(),
                    "strategy_id": signal.strategy_id,
                    "metadata": signal.metadata
                }

                self.redis_cache.publish_signal(signal_data)
                self.redis_cache.cache_signal(symbol, signal_data)

                # P3 埋点：策略信号统一经事件总线投递（SIGNAL_GENERATED 落盘，供重放/审计）
                self.unified_layer.event_bus.publish_signal(signal_data)

                # 更新策略指标
                signal_record = {
                    "timestamp": signal.timestamp.isoformat(),
                    "symbol": symbol,
                    "type": signal_type,
                    "weight": weight,
                    "processed": False
                }
                self.trade_journal.record_signal(signal_record)

            except Exception as e:
                logger.error(f"Error processing strategy signal: {e}")

