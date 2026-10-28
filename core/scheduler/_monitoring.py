"""Monitoring mixin — health scoring, auto-recovery, compliance, observability, risk gate sync."""
import asyncio
import os
import time
import psutil
from datetime import datetime
from loguru import logger

from core.atomic_writer import atomic_write_json
from configs.settings import get_all_symbols


class MonitoringMixin:
        """Health scoring, auto-recovery, compliance checks, observability export, risk gate signal consumption."""

        async def _start_monitoring_components(self):
            """启动P2级监控告警组件"""
            try:
                # 启动指标收集
                self.metrics_collector.start_collection(interval_seconds=60)
                logger.info("MetricsCollector started")
            except Exception as e:
                logger.warning(f"Failed to start MetricsCollector: {e}")

            try:
                # 启动健康度评分
                self._register_task("health_scoring", self._health_scoring_loop())
                logger.info("HealthScorer loop started")
            except Exception as e:
                logger.warning(f"Failed to start HealthScorer: {e}")

            try:
                # 启动自动恢复
                self._register_task("auto_recovery", self._auto_recovery_loop())
                logger.info("AutoRecovery loop started")
            except Exception as e:
                logger.warning(f"Failed to start AutoRecovery: {e}")

            # P1 重放恢复：启动后立即对账一次（回溯最近 24h 事件，发现崩溃窗口悬单）
            try:
                from datetime import timedelta as _td
                self._reconcile_event_order_state(
                    from_ts=datetime.now() - _td(hours=24),
                )
                logger.info("Event order state reconcile completed at startup")
            except Exception as e:
                logger.warning(f"Startup event replay reconcile failed: {e}")

            # 启动对账：按交易所真实持仓清理 EnhancedStopLoss 幽灵止损/止盈状态
            try:
                self._reconcile_stop_loss_states()
            except Exception as e:
                logger.warning(f"Startup stop-loss state reconcile failed: {e}")

        def _reconcile_stop_loss_states(self) -> None:
            """启动对账：按交易所真实持仓清理 EnhancedStopLoss 的幽灵止损/止盈状态。

            安全保护（fail-safe）：get_positions 返回空列表时无法区分「真空仓」与「API 失败」，
            此时跳过对账，避免把 API 失败误判为空仓而误删全部止损状态。
            """
            if not self.okx_client or not hasattr(self.okx_client, "get_positions"):
                return
            if not self.order_executor or not hasattr(self.order_executor, "reconcile_stop_loss_states"):
                return
            try:
                positions = self.okx_client.get_positions() or []
            except Exception as e:
                logger.warning(f"Startup stop-loss reconcile: get_positions failed: {e}")
                return
            if not positions:
                logger.info("Startup stop-loss reconcile skipped: no positions returned")
                return
            active_symbols: set = set()
            for p in positions:
                if not isinstance(p, dict):
                    continue
                inst = p.get("instId") or p.get("symbol")
                if not inst:
                    continue
                try:
                    pos = float(p.get("pos", 0) or 0)
                except (ValueError, TypeError):
                    pos = 0.0
                if pos != 0:
                    active_symbols.add(inst)
            if not active_symbols:
                logger.warning("Startup stop-loss reconcile skipped: positions present but no non-zero size")
                return
            cleaned = self.order_executor.reconcile_stop_loss_states(active_symbols)
            logger.info(f"Startup stop-loss reconcile: active={sorted(active_symbols)}, cleaned={cleaned}")

        async def _health_scoring_loop(self):
            """健康度评分循环"""
            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("health_scoring", 30))

                    # 收集各组件健康状态
                    component_scores = {}
                    cpu_percent = 50.0
                    memory = None

                    # CPU健康度
                    try:
                        cpu_percent = await asyncio.to_thread(psutil.cpu_percent, interval=1)
                        component_scores["cpu"] = max(0, 100 - cpu_percent * 2)
                    except Exception:
                        component_scores["cpu"] = 50

                    # 内存健康度
                    try:
                        memory = psutil.virtual_memory()
                        component_scores["memory"] = max(0, 100 - memory.percent)
                    except Exception:
                        component_scores["memory"] = 50

                    # 算力调度反馈：将CPU/内存数据推送给 ComputeScheduler（过载降频闭环）
                    try:
                        if hasattr(self, 'compute_scheduler') and self.compute_scheduler is not None and memory is not None:
                            self.compute_scheduler.update_cpu_memory(cpu_percent, memory.percent)
                            # CPU过载时自动延长非实时循环周期（降频保护）
                            if cpu_percent >= self.compute_scheduler._cpu_critical_threshold:
                                self.set_loop_intervals({
                                    "health_scoring": 60,
                                    "auto_recovery": 120,
                                    "monitoring": 600,
                                    "analysis": 7200,
                                    "learning": 600,
                                })
                            elif cpu_percent < self.compute_scheduler._cpu_throttle_threshold * 0.85:
                                # CPU恢复：恢复默认周期
                                self.set_loop_intervals({
                                    "health_scoring": 30,
                                    "auto_recovery": 60,
                                    "monitoring": 300,
                                    "analysis": 3600,
                                    "learning": 300,
                                })
                    except Exception as e:
                        logger.debug(f"ComputeScheduler CPU feedback error: {e}")

                    # API健康度
                    try:
                        api_latency = self.performance_monitor.get_api_latency() if hasattr(self.performance_monitor, 'get_api_latency') else 0
                        component_scores["api"] = max(0, 100 - api_latency / 50)
                    except Exception:
                        component_scores["api"] = 50

                    # Redis健康度
                    try:
                        # 如果Redis在配置中禁用，给予满分（不拖累整体健康度）
                        redis_config = self.config.get("redis", {})
                        if redis_config.get("enabled", True) is False:
                            component_scores["redis"] = 100
                        else:
                            redis_available = self.redis_cache.is_available() if hasattr(self.redis_cache, 'is_available') else False
                            component_scores["redis"] = 100 if redis_available else 30
                    except Exception:
                        component_scores["redis"] = 30

                    # DataCleaner健康度
                    try:
                        if hasattr(self, 'data_cleaner') and self.data_cleaner is not None:
                            dc_health = self.data_cleaner.get_health_status()
                            dc_score = 100.0
                            if dc_health.get("status") == "degraded":
                                dc_score = 60.0
                            if dc_health.get("error_count", 0) > 0:
                                dc_score = max(30.0, dc_score - dc_health["error_count"] * 5)
                            # 检查是否有分级清理逾期
                            overdue_tiers = sum(
                                1 for t in dc_health.get("last_tier_runs", {}).values()
                                if t.get("overdue", False)
                            )
                            dc_score = max(20.0, dc_score - overdue_tiers * 10)
                            component_scores["data_cleaner"] = dc_score
                    except Exception:
                        component_scores["data_cleaner"] = 50

                    # 计算综合健康度
                    overall_score = sum(component_scores.values()) / len(component_scores)

                    # 保存健康状态
                    health_data = {
                        "overall_score": round(overall_score, 1),
                        "overall_level": "good" if overall_score >= 75 else "warning" if overall_score >= 50 else "critical",
                        "timestamp": datetime.now().isoformat(),
                        "components": {k: {"score": round(v, 1)} for k, v in component_scores.items()},
                        "data_cleaner": dc_health if 'dc_health' in dir() else None,
                    }

                    os.makedirs("./data", exist_ok=True)
                    atomic_write_json("./data/health_status.json", health_data)

                    # 记录指标
                    self.metrics_collector.record("system_cpu_usage", component_scores.get("cpu", 0))
                    self.metrics_collector.record("system_memory_usage", component_scores.get("memory", 0))
                    self.metrics_collector.record("system_api_health", component_scores.get("api", 0))

                    # 打通「指标→阈值→告警→通知」闭环：将已采集的系统/性能指标送入规则引擎。
                    # 仅评估系统资源类指标（CPU/内存/API 延迟），触发动作仅为通知/日志清理，
                    # 不涉及任何交易动作（pause/close 等 action 未注册 handler，天然为空操作）。
                    try:
                        alert_metrics = {
                            "cpu_usage_pct": cpu_percent,
                            "memory_usage_pct": memory.percent if memory is not None else 0,
                            "api_latency_ms": locals().get("api_latency", 0),
                        }
                        self.alert_registry.evaluate(alert_metrics)
                    except Exception as e:
                        logger.debug(f"AlertRegistry evaluate error: {e}")

                    if overall_score < 50:
                        logger.warning(f"System health score critical: {overall_score:.1f}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Health scoring error: {e}")
                    await asyncio.sleep(self._get_loop_interval("health_scoring", 30))

        def _export_risk_gate_status(self) -> None:
            """导出 L4/L5 五层风控状态到文件，供 dashboard（独立进程）读取真实暂停状态。

            手动平仓后 L4 连续亏损暂停会阻止开仓，但该状态此前不导出，前端无法感知，
            导致「长时间无交易」却看不到原因。此方法每轮导出 L4/L5 状态。
            """
            try:
                import os as _os
                import json as _json
                if self.risk_gate is None:
                    return
                status = self.risk_gate.get_status() if hasattr(self.risk_gate, "get_status") else {}
                export = {
                    "l4": status.get("L4_daily", {}) or {},
                    "l5": status.get("L5_emergency", {}) or {},
                    "trading_paused": bool(status.get("trading_paused", False)),
                    "last_update": datetime.now().isoformat(),
                }
                path = "./data/risk_gate_status.json"
                _os.makedirs(_os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump(export, f, ensure_ascii=False)
            except Exception as e:
                logger.debug(f"Risk gate status export error: {e}")

        def _export_observability_stats(self) -> None:
            """导出「进程内实时」可观测统计到文件，供独立 dashboard 进程读取。

            dashboard 与主交易进程分离，无法通过 _get_scheduler_attr 访问主进程的
            signal_processor / ops_self_heal / auto_optimization / top_level_agi 等
            进程内组件（这些组件只在主进程存在）。此方法每轮把这些组件的统计汇总到
            data/observability_stats.json，dashboard 端点读文件即可展示真实数据，
            避免「拒单分析」子面板因后端 503 长期卡在「加载中」。
            """
            try:
                import os as _os
                import json as _json
                export = {"last_update": datetime.now().isoformat()}

                try:
                    from core.signal_flow_stats import get_signal_flow_stats
                    export["signal_flow"] = get_signal_flow_stats()
                except Exception as e:
                    logger.debug(f"Signal flow stats export error: {e}")

                sp = getattr(self, "signal_processor", None)
                if sp is not None and hasattr(sp, "get_regime_gate_stats"):
                    try:
                        export["regime_gate"] = sp.get_regime_gate_stats()
                    except Exception:
                        pass
                if sp is not None and hasattr(sp, "get_perception_stats"):
                    try:
                        export["perception"] = sp.get_perception_stats()
                    except Exception:
                        pass

                orch = getattr(self, "ops_self_heal", None)
                if orch is not None and hasattr(orch, "get_self_heal_summary"):
                    try:
                        export["ops_self_heal"] = orch.get_self_heal_summary()
                    except Exception:
                        pass

                orch = getattr(self, "auto_optimization", None)
                if orch is not None and hasattr(orch, "get_summary"):
                    try:
                        export["auto_optimization"] = orch.get_summary()
                    except Exception:
                        pass

                orch = getattr(self, "top_level_agi", None)
                if orch is not None and hasattr(orch, "get_status"):
                    try:
                        export["top_level_agi"] = orch.get_status()
                    except Exception:
                        pass

                orch = getattr(self, "agi_orchestrator", None)
                if orch is not None and hasattr(orch, "get_last_report"):
                    try:
                        export["agi_orchestrator"] = orch.get_last_report()
                    except Exception:
                        pass
                if orch is not None and hasattr(orch, "get_decision_history"):
                    try:
                        export["agi_decision_history"] = orch.get_decision_history(limit=50)
                    except Exception:
                        pass

                path = "./data/observability_stats.json"
                _os.makedirs(_os.path.dirname(path) or ".", exist_ok=True)
                # default=str 兜底：组件统计里若混入 numpy/枚举等非 JSON 类型，降级为字符串
                # 而非整体导出失败，避免影响主循环。
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump(export, f, ensure_ascii=False, default=str)
            except Exception as e:
                logger.debug(f"Observability stats export error: {e}")

        def _reconcile_event_order_state(self, from_ts=None, orphan_timeout_seconds: int = 600) -> None:
            """P1 重放恢复：从事件日志重建订单生命周期并对账（清理悬单）。

            - 启动时调用一次：发现崩溃窗口内的悬单（已下单未成交）并告警
            - 自动恢复循环周期性调用：持续兜底，检测并清理悬单
            - 修复：存量 orphan 订单（已下单未成交）需主动撤销，而非仅日志告警
            """
            if self.event_replayer is None:
                return
            try:
                report = self.event_replayer.reconcile(
                    from_ts=from_ts, orphan_timeout_seconds=orphan_timeout_seconds,
                )
                s = report.get("summary", {})
                orphans = report.get("orphan_placed_no_fill", []) or []
                if orphans:
                    # 悬单 = 风险信号，必须可见
                    logger.warning(
                        f"Event replay reconcile: {s.get('open_positions', 0)} open / "
                        f"{s.get('in_flight', 0)} in-flight / "
                        f"{s.get('orphan_placed_no_fill', 0)} orphan_placed_no_fill"
                    )

                    # 清理悬单：检查交易所并撤销仍存在的订单
                    cancelled = 0
                    already_gone = 0
                    for o in orphans:
                        order_id = o.get("exchange_order_id")
                        symbol = o.get("symbol", "")
                        if not order_id:
                            continue

                        try:
                            # 检查订单是否仍在交易所活跃（pending orders）
                            pending_orders = self.okx_client.get_orders()
                            order_exists = any(
                                str(oo.get("ordId")) == str(order_id)
                                for oo in (pending_orders or [])
                            )

                            if order_exists:
                                # 订单仍存在，撤销
                                cancel_result = self.okx_client.cancel_order(order_id, symbol)
                                if cancel_result and cancel_result.get("success"):
                                    cancelled += 1
                                    logger.info(
                                        f"✓ orphan order cancelled: {symbol} order={order_id} "
                                        f"placed_at={o.get('placed_at')}"
                                    )
                                else:
                                    err = (cancel_result or {}).get("error", "unknown")
                                    logger.warning(
                                        f"✗ orphan order cancel failed: {symbol} order={order_id}: {err}"
                                    )
                            else:
                                # 订单已不在交易所（已撤销/过期/成交），无需处理
                                already_gone += 1
                                logger.debug(
                                    f"orphan order already resolved: {symbol} order={order_id} "
                                    f"placed_at={o.get('placed_at')}"
                                )
                        except Exception as e:
                            logger.warning(f"orphan order cleanup error: {symbol} order={order_id}: {e}")

                    if cancelled > 0 or already_gone > 0:
                        logger.info(
                            f"orphan cleanup: {cancelled} cancelled, {already_gone} already resolved"
                        )
                else:
                    logger.debug(
                        f"Event replay reconcile OK: {s.get('placed', 0)} placed / "
                        f"{s.get('filled', 0)} filled / {s.get('closed', 0)} closed"
                    )
            except Exception as e:
                logger.debug(f"Event replay reconcile error: {e}")

        def _control_gate(self):
            """惰性获取控制命令幂等闸门（单例，跨重启从审计日志回放去重集合）。"""
            gate = getattr(self, "_control_command_gate", None)
            if gate is None:
                from core.control_audit import ControlCommandGate
                self._control_command_gate = ControlCommandGate()
                gate = self._control_command_gate
            return gate

        def _consume_risk_gate_reset_signal(self) -> None:
            """消费跨进程风控重置信号（由 dashboard /api/risk/reset_pause 写入）。

            dashboard 与主进程分离，无法直接调用内存中的 risk_gate.reset_daily()；
            通过 data/risk_gate_reset.json 信号文件触发 L4/L5 重置，恢复开仓能力。
            解决「手动平仓后连续亏损暂停导致长时间无交易且重置按钮无效」的问题。
            """
            try:
                import os as _os
                import json as _json
                path = "./data/risk_gate_reset.json"
                if not _os.path.exists(path):
                    return
                reason = "manual reset"
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        payload = _json.load(f) or {}
                    reason = payload.get("reason", reason)
                except Exception:
                    payload = {}
                    pass
                # 2-4 第二步：请求 ID 幂等去重（无 request_id 命令向后兼容照常执行）
                gate = self._control_gate()
                request_id = payload.get("request_id")
                if not gate.should_process(request_id):
                    gate.record("risk_gate_reset", payload, "duplicate_skipped", request_id=request_id)
                    logger.warning(f"Risk gate reset signal skipped (duplicate request_id={request_id})")
                    try:
                        _os.remove(path)
                    except OSError:
                        pass
                    return
                if self.risk_gate is not None:
                    if hasattr(self.risk_gate, "reset_daily"):
                        self.risk_gate.reset_daily()
                    if hasattr(self.risk_gate, "reset_emergency"):
                        self.risk_gate.reset_emergency()
                    logger.warning(f"Risk gate reset applied via cross-process signal: {reason}")
                # 2-4 止血：控制命令审计（纯追加，不影响执行语义）
                gate.record("risk_gate_reset", payload, "applied", request_id=request_id)
                try:
                    _os.remove(path)
                except OSError:
                    pass
            except Exception as e:
                logger.debug(f"Risk gate reset signal error: {e}")

        def _consume_grid_reset_signal(self) -> None:
            """消费跨进程网格重置信号（由 dashboard /api/grid/reset_coin 写入）。

            与 _consume_risk_gate_reset_signal 同理：dashboard 与主交易进程分离，
            无法直接调用内存中的 grid_strategy.reset_coin_grid_state()。
            """
            try:
                import os as _os
                import json as _json
                path = "./data/grid_reset_request.json"
                if not _os.path.exists(path):
                    return
                with open(path, "r", encoding="utf-8") as f:
                    payload = (_json.load(f) or {})
                    symbol = payload.get("symbol", "")
                gate = self._control_gate()
                request_id = payload.get("request_id")
                if not gate.should_process(request_id):
                    gate.record("grid_reset", payload, "duplicate_skipped", request_id=request_id)
                    logger.warning(f"Grid reset signal skipped (duplicate request_id={request_id})")
                    _os.remove(path)
                    return
                if symbol and self.grid_strategy is not None:
                    result = self.grid_strategy.reset_coin_grid_state(symbol)
                    logger.warning(f"Grid state reset via cross-process signal: {result}")
                    # 2-4 止血：控制命令审计
                    gate.record("grid_reset", payload, f"applied:{result}", request_id=request_id)
                _os.remove(path)
            except Exception as e:
                logger.debug(f"Grid reset signal error: {e}")

        def _consume_kill_switch_signal(self) -> None:
            """消费跨进程 Kill Switch 信号（由 dashboard /api/kill_switch/toggle 写入）。

            dashboard 与主进程分离，无法直接调用内存中的 risk_gate.enable/disable_kill_switch()；
            通过 data/kill_switch_toggle.json 信号文件触发，实现 Dashboard 一键开关。
            """
            try:
                import os as _os
                import json as _json
                path = "./data/kill_switch_toggle.json"
                if not _os.path.exists(path):
                    return
                payload = {}
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        payload = _json.load(f) or {}
                except Exception:
                    pass
                enable = bool(payload.get("enable", False))
                reason = payload.get("reason", "dashboard_manual")
                by = payload.get("by", "dashboard")
                gate = self._control_gate()
                request_id = payload.get("request_id")
                if not gate.should_process(request_id):
                    gate.record("kill_switch_toggle", payload, "duplicate_skipped", request_id=request_id)
                    logger.warning(f"Kill switch signal skipped (duplicate request_id={request_id})")
                    try:
                        _os.remove(path)
                    except OSError:
                        pass
                    return
                if self.risk_gate is not None:
                    if enable:
                        self.risk_gate.enable_kill_switch(reason=reason, by=by)
                    else:
                        self.risk_gate.disable_kill_switch(reason=reason, by=by)
                    logger.warning(
                        f"Kill Switch {'ENABLED' if enable else 'DISABLED'} via cross-process signal: {reason}"
                    )
                    # 2-4 止血：控制命令审计
                    gate.record(
                        "kill_switch_toggle", payload,
                        "enabled" if enable else "disabled",
                        request_id=request_id,
                    )
                try:
                    _os.remove(path)
                except OSError:
                    pass
            except Exception as e:
                logger.debug(f"Kill switch signal error: {e}")

        def _kill_switch_auto_trip_check(self) -> None:
            """企业级自适应：严重风险信号自动 fail-closed Kill Switch（人工解除，不自动解禁）。

            联动两类「需要人工介入」的紧急风险信号，当任一出现时自动 enable：
              1. EquityMonitor 进入 EMERGENCY（权益大幅回撤/紧急冻结）
              2. RiskGate L5 EmergencyCircuitBreaker 已触发（极端行情瞬间熔断）
            触发后仅禁止新开仓（平仓穿透），且保持 fail-closed——本方法永不自动 disable，
            需运维通过 Dashboard /api/kill_switch/toggle 显式解除，避免风险期间自动恢复。
            """
            try:
                if self.risk_gate is None:
                    return
                if self.risk_gate.is_kill_switch_enabled():
                    return  # 已启用，无需重复触发

                reasons = []
                em = getattr(self, "equity_monitor", None)
                if em is not None:
                    try:
                        if not em.is_new_position_allowed():
                            reasons.append("equity_monitor_emergency")
                    except Exception:
                        pass
                try:
                    if self.risk_gate.is_emergency_triggered():
                        reasons.append("l5_emergency_circuit_breaker")
                except Exception:
                    pass

                if reasons:
                    reason = "auto_trip: " + ",".join(reasons)
                    self.risk_gate.enable_kill_switch(reason=reason, by="auto")
                    logger.warning(f"[KILL_SWITCH] auto fail-closed triggered: {reason}")
            except Exception as e:
                logger.debug(f"Kill switch auto trip check error: {e}")

        async def _auto_recovery_loop(self):
            """自动恢复检测循环（带防抖：避免每分钟重复日志轰炸）"""
            _last_recovery_log_time = None   # 防抖：上次日志时间
            _last_recovery_log_minutes = 0   # 防抖：上次日志时的无交易分钟数

            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("auto_recovery", 60))

                    # P5: 跨进程风控重置 + L4/L5 状态导出（手动平仓后连续亏损暂停的恢复入口）
                    try:
                        self._consume_risk_gate_reset_signal()
                        self._export_risk_gate_status()
                    except Exception as e:
                        logger.debug(f"Risk gate reset/status sync error: {e}")

                    # 跨进程网格重置信号（dashboard /api/grid/reset_coin 手动重置单币网格状态）
                    try:
                        self._consume_grid_reset_signal()
                    except Exception as e:
                        logger.debug(f"Grid reset signal sync error: {e}")

                    # P5: 可观测统计跨进程导出（拒单分析子面板：regime_gate/perception/
                    # ops_self_heal/auto_optimization/top_level_agi）
                    try:
                        self._export_observability_stats()
                    except Exception as e:
                        logger.debug(f"Observability stats sync error: {e}")

                    # P0: 跨进程 Kill Switch 信号（Dashboard 一键开关）
                    try:
                        self._consume_kill_switch_signal()
                    except Exception as e:
                        logger.debug(f"Kill switch signal sync error: {e}")

                    # P0: 自适应风控联动自动触发（L5 熔断 / 权益 EMERGENCY → auto fail-closed）
                    try:
                        self._kill_switch_auto_trip_check()
                    except Exception as e:
                        logger.debug(f"Kill switch auto trip error: {e}")

                    # P1: 定时事件溯源对账（每 15 分钟，仅发现悬单时告警）
                    if not hasattr(self, "_last_event_reconcile_ts"):
                        self._last_event_reconcile_ts = datetime.min
                    try:
                        from datetime import timedelta as _td
                        if (datetime.now() - self._last_event_reconcile_ts).total_seconds() >= 900:
                            self._reconcile_event_order_state(
                                from_ts=datetime.now() - _td(hours=24),
                            )
                            self._last_event_reconcile_ts = datetime.now()
                    except Exception as e:
                        logger.debug(f"Periodic event reconcile error: {e}")

                    # 检测长时间无交易（防抖：仅变化超过 10% 或间隔超过 30 分钟才重新日志）
                    try:
                        import sqlite3
                        conn = sqlite3.connect(self.config.get("sqlite", {}).get("db_path", "./data/trading.db"))
                        c = conn.cursor()
                        c.execute("SELECT MAX(create_time) FROM trade_records")
                        row = c.fetchone()
                        conn.close()

                        if row and row[0]:
                            last_trade_time = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
                            minutes_since = (datetime.now() - last_trade_time).total_seconds() / 60

                            if minutes_since > 60:
                                # 防抖：仅在分钟数变化 >10% 或距上次日志 >30 分钟时才记录
                                should_log = (
                                    _last_recovery_log_time is None or
                                    (datetime.now() - _last_recovery_log_time).total_seconds() > 1800 or
                                    abs(minutes_since - _last_recovery_log_minutes) / max(_last_recovery_log_minutes, 1) > 0.1
                                )
                                if should_log:
                                    logger.warning(f"No trade activity for {minutes_since:.0f} minutes, triggering recovery check")
                                    _last_recovery_log_time = datetime.now()
                                    _last_recovery_log_minutes = minutes_since
                                else:
                                    logger.debug(f"No trade activity: {minutes_since:.0f} min (debounced)")

                                await self.trading_recovery.manual_recovery()
                    except Exception as e:
                        logger.debug(f"Trade activity check error: {e}")

                    # 检测API延迟异常
                    try:
                        if hasattr(self.performance_monitor, 'get_api_latency'):
                            latency = self.performance_monitor.get_api_latency()
                            if latency > 5000:
                                logger.warning(f"API latency critical: {latency:.0f}ms, triggering reconnect")
                                # 触发WebSocket重连
                                if hasattr(self.okx_client, '_reconnect'):
                                    await self.okx_client._reconnect()
                    except Exception as e:
                        logger.debug(f"API latency check error: {e}")

                    # P5: L4风控自动恢复 - 连续亏损暂停超过2小时后自动重置
                    try:
                        if self.risk_gate and self.risk_gate.is_trading_paused():
                            l4_state = self.risk_gate.get_l4_state()
                            if l4_state and l4_state.get("trading_paused"):
                                pause_reason = l4_state.get("pause_reason", "")
                                # 仅对连续亏损暂停做自动恢复（硬亏损限制不自动恢复）
                                if "连续亏损" in pause_reason:
                                    # 检查暂停持续时间
                                    if hasattr(self.risk_gate._l4, '_pause_started_at'):
                                        pause_duration = time.time() - self.risk_gate._l4._pause_started_at
                                        # 超过2小时自动恢复
                                        if pause_duration > 7200:
                                            logger.warning(
                                                f"L4 consecutive loss pause exceeds 2h ({pause_duration/3600:.1f}h), "
                                                f"auto-resetting risk control"
                                            )
                                            self.risk_gate._l4.reset()
                                            logger.info("L4 risk control auto-reset: trading resumed")
                    except Exception as e:
                        logger.debug(f"L4 auto-recovery check error: {e}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Auto recovery loop error: {e}")
                    await asyncio.sleep(self._get_loop_interval("auto_recovery", 60) // 2)

        async def _monitoring_loop(self):
            """综合监控循环"""
            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("monitoring", 300))

                    # 保存监控指标
                    try:
                        self.metrics_collector.save_to_file("./data/metrics_latest.json")
                    except Exception as e:
                        logger.debug(f"Metrics save error: {e}")

                    # 检查系统整体状态
                    try:
                        with open("./data/health_status.json", "r", encoding="utf-8") as f:
                            import json as _json
                            health = _json.load(f)

                        score = health.get("overall_score", 0)
                        if score < 50:
                            logger.warning(f"System health degraded: {score:.1f}/100")
                            # 发送通知
                            await self.notification_manager.broadcast(
                                f"System health degraded: {score:.1f}/100. Components: {health.get('components', {})}",
                                "System Health Alert",
                                "WARNING"
                            )
                    except Exception as e:
                        logger.debug(f"Health check error: {e}")

                    # 心跳检测：确保所有持仓都有止损条件单
                    try:
                        restored = await self.conditional_order_manager.heartbeat_check()
                        if restored > 0:
                            logger.warning(f"Conditional order heartbeat: restored {restored} missing SL orders")
                    except Exception as e:
                        logger.debug(f"Heartbeat check error: {e}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Monitoring loop error: {e}")
                    await asyncio.sleep(self._get_loop_interval("monitoring", 300) // 5)

        async def _compliance_check_loop(self):
            """P22-8: 生产级红线合规检查循环"""
            # 首次检查延迟30秒，等待系统完成初始化
            await asyncio.sleep(30)

            while True:
                try:
                    interval = self._get_loop_interval("compliance_check", 3600)
                    await asyncio.sleep(interval)

                    if not self.compliance_checker.enabled:
                        continue

                    result = await self.compliance_checker.run_full_check()

                    if not result["passed"]:
                        # 合规检查失败 - 发送告警
                        issue_names = [i["name"] for i in result["issues"]]
                        logger.error(
                            f"P22-8: COMPLIANCE CHECK FAILED - {len(result['issues'])} issues: "
                            f"{', '.join(issue_names[:5])}"
                        )

                        # 自动修复
                        if result.get("auto_fix_actions"):
                            logger.info(f"P22-8: Auto-fix applied: {result['auto_fix_actions']}")

                        # 发送通知
                        try:
                            await self.notification_manager.broadcast(
                                f"Compliance Check FAILED: {len(result['issues'])} issues\n"
                                f"Issues: {', '.join(issue_names[:5])}\n"
                                f"Auto-fix: {result.get('auto_fix_actions', [])}",
                                "P22-8: Compliance Alert",
                                "CRITICAL"
                            )
                        except Exception:
                            pass

                        # 连续失败3次以上，触发紧急处理
                        # P29: 仅严重问题（资金不足、熔断、负权益）触发紧急暂停，集中度等问题不暂停
                        CRITICAL_ISSUE_KEYWORDS = ["资金不足", "可用余额不足", "保证金不足", "熔断", "circuit", "负权益", "negative equity"]
                        has_critical_issue = any(
                            any(kw in issue.get("name", "") or kw in issue.get("message", "")
                                for kw in CRITICAL_ISSUE_KEYWORDS)
                            for issue in result.get("issues", [])
                        )

                        if result["consecutive_failures"] >= 3 and has_critical_issue:
                            logger.critical(
                                f"P29: Compliance check failed {result['consecutive_failures']} times consecutively - "
                                f"CRITICAL issues detected, triggering emergency protocol"
                            )
                            # 暂停所有策略开仓
                            for strategy_attr in [
                                "grid_strategy", "trend_strategy", "scalping_strategy",
                                "arbitrage_strategy", "spot_grid_strategy", "spot_martingale_strategy",
                            ]:
                                strategy = getattr(self, strategy_attr, None)
                                if strategy and hasattr(strategy, "pause_opening"):
                                    strategy.pause_opening = True
                                    logger.warning(f"P29: Emergency pause opening for {strategy_attr}")
                        elif result["consecutive_failures"] >= 3:
                            logger.warning(
                                f"P29: Compliance check failed {result['consecutive_failures']} times - "
                                f"non-critical issues only, skipping emergency protocol"
                            )

                    else:
                        # P29: 合规检查通过时，自动恢复策略开仓
                        for strategy_attr in [
                            "grid_strategy", "trend_strategy", "scalping_strategy",
                            "arbitrage_strategy", "spot_grid_strategy", "spot_martingale_strategy",
                        ]:
                            strategy = getattr(self, strategy_attr, None)
                            if strategy and hasattr(strategy, "pause_opening") and getattr(strategy, "pause_opening", False):
                                strategy.pause_opening = False
                                logger.info(f"P29: Auto-resumed opening for {strategy_attr} (compliance check passed)")

                        if result.get("warnings"):
                            # 有警告
                            warning_names = [w["name"] for w in result["warnings"]]
                            logger.warning(
                                f"P22-8: Compliance check WARN - {len(result['warnings'])} warnings: "
                                f"{', '.join(warning_names[:3])}"
                            )
                        else:
                            logger.debug(
                                f"P22-8: Compliance check PASS - "
                                f"{result['passed_checks']}/{result['total_checks']} checks passed"
                            )

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"P22-8: Compliance check loop error: {e}")
                    await asyncio.sleep(300)

        async def _health_check(self):
            checks = [
                ("Redis", self.redis_cache.health_check()),
                ("SQLite", self.sqlite_storage.health_check())
            ]

            for name, result in checks:
                if result:
                    if self._health_suppressed.get(name):
                        logger.info(f"{name} health check recovered")
                        self._health_suppressed[name] = False
                        self._health_fail_count[name] = 0
                    else:
                        logger.debug(f"{name} health check passed")
                else:
                    count = self._health_fail_count.get(name, 0) + 1
                    self._health_fail_count[name] = count
                    if count <= 3:
                        logger.error(f"{name} health check failed (x{count})")
                    elif count == 10:
                        logger.warning(f"{name} health check consistently failed ({count}x), suppressing further logs")
                        self._health_suppressed[name] = True
                    else:
                        logger.debug(f"{name} health check failed (x{count}, suppressed)")

        async def _subscribe_market_data(self):
            symbols = get_all_symbols(self.config)

            async def tick_handler(tick):
                self.redis_cache.set_tick(tick)
                # R4: WS tick 同步写入 okx_client 缓存，策略 get_ticker_async 可命中跳过 REST
                try:
                    symbol = tick.get("instId")
                    if symbol and self.okx_client:
                        self.okx_client.update_ticker_from_ws(symbol, tick)
                except Exception:
                    pass

            self.market_data_service.register_tick_callback(tick_handler)

            await self.market_data_service.subscribe_market_data(symbols)

            logger.info(f"Subscribed to market data for {len(symbols)} symbols")

