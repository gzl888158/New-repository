"""Monitoring mixin — health scoring, auto-recovery, compliance, observability, risk gate sync."""
import asyncio
import os
import time
import psutil
from datetime import datetime
from loguru import logger

from utils.atomic_writer import atomic_write_json
from utils.pause_ownership import RESUME_REJECTED_HARD_PAUSE
from configs.settings import get_all_symbols


def build_risk_gate_export(status: dict, global_status: dict | None,
                           now: datetime | None = None) -> dict:
    """r169/R1-3：把 L4/L5 与全局熔断合成唯一一份看板暂停状态。

    修改前只导出 L4/L5；全局熔断（risk_status.is_paused）不在这份文件里，dashboard
    的干预面板因此可能显示 `trading_paused=false`，而引擎实际被 EXTREME 熔断锁停
    （2026-12-12 02:42 起 12h 的实盘口径分叉）。

    约定：
    - `global` 块是全局熔断的只读镜像；`reset_required` 只在授权解除回执为
      `rejected:pause_not_operator_resumable` 时为真（EXTREME 属这一类）。
    - 顶层 `trading_paused` = 任一源暂停（全局/L4/L5/风控门自身），看板只读它。
    - `pause_source` 给出首个命中源，便于排障时不反推布尔值。
    """
    status = status or {}
    global_status = global_status or {}
    l4 = status.get("L4_daily", {}) or {}
    l5 = status.get("L5_emergency", {}) or {}
    global_paused = bool(global_status.get("is_paused"))
    l4_paused = bool(l4.get("trading_paused"))
    l5_triggered = bool(l5.get("emergency_triggered"))
    gate_paused = bool(status.get("trading_paused"))
    trading_paused = gate_paused or global_paused or l4_paused or l5_triggered

    if global_paused:
        pause_source = "global"
    elif l4_paused:
        pause_source = "l4"
    elif l5_triggered:
        pause_source = "l5"
    elif gate_paused:
        pause_source = "gate"
    else:
        pause_source = "none"

    receipt = str(global_status.get("resume_receipt_if_requested") or "")
    return {
        "l4": l4,
        "l5": l5,
        "global": {
            "is_paused": global_paused,
            "pause_reason": global_status.get("pause_reason"),
            "pause_owner": global_status.get("pause_owner"),
            "pause_time": global_status.get("pause_time"),
            "reset_required": bool(global_paused and receipt == RESUME_REJECTED_HARD_PAUSE),
            "resume_receipt_if_requested": receipt or None,
        },
        "trading_paused": trading_paused,
        "pause_source": pause_source,
        "last_update": (now or datetime.now()).isoformat(),
    }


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

            try:
                # r237: 独立轻量节拍刷新 risk_gate_status；auto_recovery 后半段网络/对账耗时
                # 不应把 gate 快照拖成 >180s 并被 r236 readiness 判 stale。
                self._register_task("risk_gate_export", self._risk_gate_export_loop())
                logger.info("RiskGate export loop started")
            except Exception as e:
                logger.warning(f"Failed to start RiskGate export loop: {e}")

            try:
                # 台账#362：价格新鲜度补偿依赖盘上那份时钟偏移读数，读数超龄即自动失效并
                # 挡住开仓（fail-closed 方向没错，但不该靠人记得手动跑工具）——开机即测、
                # 之后周期重测；联网放在线程里，不占事件循环。
                self._register_task("clock_skew_refresh", self._clock_skew_refresh_loop())
                logger.info("ClockSkew refresh loop started")
            except Exception as e:
                logger.warning(f"Failed to start ClockSkew refresh loop: {e}")

            try:
                # 台账#388/#389/#390：L0 → 运营者授权窗口 → 待授权队列 的编排环。
                # 没接上也只是「没有窗口可走」——L0 本体的 fail-closed 结论一字不变。
                if self.wire_authorization_chain():
                    self._register_task("authorization_chain",
                                        self._authorization_chain_loop())
                    logger.info("AuthorizationChain loop started")
                else:
                    logger.warning("AuthorizationChain 未接线（risk_gate 不支持），"
                                   "L0 拦截的信号仍按老语义丢弃")
            except Exception as e:
                logger.warning(f"Failed to start AuthorizationChain loop: {e}")

            # P1 重放恢复：启动后立即对账一次（回溯最近 24h 事件，发现崩溃窗口悬单）
            try:
                from datetime import timedelta as _td
                await asyncio.to_thread(
                    self._reconcile_event_order_state,
                    from_ts=datetime.now() - _td(hours=24),
                )
                logger.info("Event order state reconcile completed at startup")
            except Exception as e:
                logger.warning(f"Startup event replay reconcile failed: {e}")

            # 启动对账：按交易所真实持仓清理幽灵止损/止盈状态（台账#490：同步 REST 整段搬线程）
            try:
                await asyncio.to_thread(self._reconcile_stop_loss_states)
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

        async def _risk_gate_export_loop(self):
            """r237: 独立轻量导出 risk_gate_status，不依附可能长时间阻塞的 auto_recovery。

            首次仍等 60s 让新引擎初始化真实风险基线；之后每 30s 写一次 last_update。
            只做进程内快照写 JSON，不调用交易所、不改任何交易/风控决定。
            """
            await asyncio.sleep(self._get_loop_interval("risk_gate_export_initial", 60))
            while True:
                try:
                    self._export_risk_gate_status()
                except Exception as e:
                    logger.debug(f"Risk gate export loop error: {e}")
                await asyncio.sleep(self._get_loop_interval("risk_gate_export", 30))

        def _export_risk_gate_status(self) -> None:
            """导出 L4/L5 + 全局熔断状态，供 dashboard（独立进程）读取唯一暂停真源。

            r169/R1-3：修改前只导出 L4/L5，全局熔断只写在 risk_status；两个文件各说
            各话时（2026-12-12：全局 true / gate false）看板会误读。现在全局块并入
            本文件，顶层 `trading_paused` 是并集，dashboard 只读该文件。
            """
            try:
                if self.risk_gate is None:
                    return
                status = self.risk_gate.get_status() if hasattr(self.risk_gate, "get_status") else {}
                global_status = {}
                try:
                    global_risk = getattr(self, "global_risk", None)
                    if global_risk is not None and hasattr(global_risk, "get_status"):
                        global_status = global_risk.get_status() or {}
                except Exception as e:
                    logger.debug(f"Global risk status read error: {e}")
                export = build_risk_gate_export(status, global_status)
                atomic_write_json("./data/risk_gate_status.json", export)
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
                                # 订单仍存在，撤销（签名 cancel_order(symbol, order_id)，实参曾颠倒）
                                cancel_result = self.okx_client.cancel_order(symbol, order_id)
                                if cancel_result and str(cancel_result.get("sCode", "0")) == "0":
                                    cancelled += 1
                                    logger.info( f"✓ orphan order cancelled: {symbol} order={order_id} " f"placed_at={o.get('placed_at')}"
                                    )
                                else:
                                    err = (cancel_result or {}).get("sMsg", "unknown")
                                    logger.warning( f"✗ orphan order cancel failed: {symbol} order={order_id}: {err}" )
                            else:
                                # 订单已不在交易所（已撤销/过期/成交），无需处理
                                already_gone += 1
                                logger.debug( f"orphan order already resolved: {symbol} order={order_id} " f"placed_at={o.get('placed_at')}"
                                )
                        except Exception as e:
                            logger.warning(f"orphan order cleanup error: {symbol} order={order_id}: {e}")

                    if cancelled > 0 or already_gone > 0:
                        logger.info( f"orphan cleanup: {cancelled} cancelled, {already_gone} already resolved" )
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

        def _control_dispatcher(self):
            """惰性获取单一控制命令通道分发器（2-4 第三步：JSONL 通道替换文件信号总线）。"""
            d = getattr(self, "_control_cmd_dispatcher", None)
            if d is None:
                from core.control_channel import CommandDispatcher
                d = CommandDispatcher(gate=self._control_gate())
                d.register("risk_gate_reset", self._handle_risk_gate_reset)
                d.register("grid_reset", self._handle_grid_reset)
                d.register("kill_switch_toggle", self._handle_kill_switch_toggle)
                d.register("capital_utilization_reset", self._handle_capital_utilization_reset)
                self._control_cmd_dispatcher = d
            return d

        def _consume_control_commands(self) -> None:
            """消费单一控制通道命令（dashboard 经 data/control_commands.jsonl 下发）。"""
            self._control_dispatcher().poll()

        def _handle_risk_gate_reset(self, payload) -> str:
            """L4/L5 风控重置（解决手动平仓后连亏暂停导致长时间无交易且重置无效）。"""
            if self.risk_gate is None:
                return "no_risk_gate"
            if hasattr(self.risk_gate, "reset_daily"):
                self.risk_gate.reset_daily()
            if hasattr(self.risk_gate, "reset_emergency"):
                self.risk_gate.reset_emergency()
            logger.warning(f"Risk gate reset applied via control channel: {payload.get('reason', 'manual reset')}")
            return "applied"

        def _handle_grid_reset(self, payload) -> str:
            """单币种网格状态重置（dashboard /api/grid/reset_coin 下发）。"""
            symbol = payload.get("symbol", "")
            if not symbol or self.grid_strategy is None:
                return "no_symbol_or_strategy"
            result = self.grid_strategy.reset_coin_grid_state(symbol)
            logger.warning(f"Grid state reset via control channel: {result}")
            return f"applied:{result}"

        def _handle_kill_switch_toggle(self, payload) -> str:
            """全局 Kill Switch 一键开关（dashboard /api/kill_switch/toggle 下发）。

            #355：解除方向（enable=false）在这里再判一次——看板出口拒了不等于通道里进不来，
            运营者现行令「KillSwitch 不得由人解除」由 `utils.operator_authorization` 这把尺执行。
            """
            if self.risk_gate is None:
                return "no_risk_gate"
            enable = bool(payload.get("enable", False))
            reason = payload.get("reason", "dashboard_manual")
            by = payload.get("by", "dashboard")
            if enable:
                self.risk_gate.enable_kill_switch(reason=reason, by=by)
                return "enabled"
            from utils.operator_authorization import (
                RECEIPT_APPLIED_PROOF, verify_disable_proof,
            )
            receipt = verify_disable_proof(payload.get("disable_proof"),
                                           payload.get("request_id"))
            if receipt != RECEIPT_APPLIED_PROOF:
                logger.warning(
                    f"[KILL_SWITCH] DISABLE 被运营者授权门拒绝: {receipt} "
                    f"(by={by} actor={payload.get('actor', {})})"
                )
                return receipt
            self.risk_gate.disable_kill_switch(reason=reason, by=by, receipt=receipt,
                                                actor=payload.get("actor"),
                                                # #386：rid 原样下推，磁盘块与 control_audit 同源
                                                request_id=payload.get("request_id", ""))
            logger.critical(f"[KILL_SWITCH] DISABLED（运营者令牌核验通过）: by={by} reason={reason}")
            return RECEIPT_APPLIED_PROOF

        def _handle_capital_utilization_reset(self, payload) -> str:
            """资金利用率完整重置（dashboard /api/capital_utilization/reset 下发）。"""
            adaptive = getattr(self, "adaptive_controller", None)
            if adaptive is None or not hasattr(adaptive, "reset_capital_utilization"):
                return "no_adaptive_controller"
            adaptive.reset_capital_utilization(source=payload.get("source", "control_channel"))
            logger.warning("Capital utilization reset applied via control channel")
            return "applied"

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

        async def _risk_status_staleness_check(self) -> None:
            """r177.2：账户级监控心跳看门狗——risk_status.json 停更 >120s 即 CRITICAL 告警。

            12-14 事故：GlobalRisk `_monitor_loop` 因裸 wait_for 超时静默死亡 6h，
            导出停摆却无任何告警（本检查所在 auto_recovery 环独立于该循环，60s 节拍）。
            只对本进程写主告警（writer.pid==自身，boot 初读到上一进程残留不算）；
            只告警不自动重启（重启须人工）；600s 限频，避免停更期间轰炸。
            """
            path = "./data/risk_status.json"
            try:
                age = time.time() - os.path.getmtime(path)
            except OSError:
                return
            if age <= 120:
                return
            try:
                import json
                with open(path, encoding="utf-8") as f:
                    writer = json.load(f).get("writer") or {}
                if int(writer.get("pid") or 0) != os.getpid():
                    return
            except (OSError, ValueError, TypeError):
                return
            now = time.monotonic()
            if now - getattr(self, "_risk_status_stale_alert_ts", 0.0) < 600:
                return
            self._risk_status_stale_alert_ts = now
            logger.critical(
                f"[r177.2] risk_status.json 停更 {age:.0f}s（>120s）：账户级监控循环疑似死亡/卡死，"
                f"回撤阶梯/日时周亏/EXTREME 熔断可能未执行——需人工检查并重启引擎")
            am = getattr(self, "alert_manager", None)
            if am is not None and hasattr(am, "send_alert"):
                try:
                    await am.send_alert(
                        "RISK_MONITOR_STALE",
                        f"risk_status 停更 {age:.0f}s，账户级监控疑似死亡（需人工处理）",
                        severity="CRITICAL")
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"[r177.2] stale alert send failed: {e}")

        async def _clock_skew_refresh_loop(self):
            """台账#362：本机↔交易所时钟偏移的周期刷新——新鲜度补偿的唯一数据源。

            方向性说明：测量失败的记录保留上一次好读数（#403-①），读侧在 FAILURE_REUSE_CYCLES／
            TRADING_MAX_AGE_S／COMPENSATION_CAP_S 三条界内沿用并标 basis=stale_offset_applied。
            台账#392：重测环 1800→600 s——运营者修好 OS 时钟后，盘上那份旧偏移最长能污染
            新鲜度判据 30 分钟（`TRADING_MAX_AGE_S=6h` 不会让它失效），600 s 是暴露窗上限。
            """
            from utils.clock_skew import refresh_measured_skew

            while True:
                try:
                    proxy = ""
                    client = getattr(self, "okx_client", None)
                    if client is not None and hasattr(client, "active_proxy"):
                        proxy = client.active_proxy()
                    res = await asyncio.to_thread(
                        refresh_measured_skew, proxy, "scheduler.clock_skew_refresh")
                    if res.get("ok"):
                        logger.info(
                            f"[CLOCK-SKEW] 偏移刷新 skew_ms={res.get('skew_ms')} "
                            f"basis={res.get('basis')} rtt_ms={res.get('rtt_ms')} "
                            f"egress={'proxy' if proxy else 'direct'}")
                    else:
                        logger.warning(
                            f"[CLOCK-SKEW] 偏移刷新失败，按有界沿用（#403-①）；超出沿用界后退回"
                            f"改动前口径（裸本机比较）: {res.get('detail')}")
                except Exception as e:
                    logger.warning(f"[CLOCK-SKEW] 刷新循环异常（不致命）: {type(e).__name__}: {e}")
                await asyncio.sleep(self._get_loop_interval("clock_skew_refresh", 600))

        async def _auto_recovery_loop(self):
            """自动恢复检测循环（带防抖：避免每分钟重复日志轰炸）"""
            _last_recovery_log_time = None   # 防抖：上次日志时间
            _last_recovery_log_minutes = 0   # 防抖：上次日志时的无交易分钟数

            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("auto_recovery", 60))

                    # 2-4 第三步：单一控制命令通道（risk_gate_reset / grid_reset /
                    # kill_switch_toggle / capital_utilization_reset 统一经 JSONL 通道消费）
                    try:
                        self._consume_control_commands()
                    except Exception as e:
                        logger.debug(f"Control command sync error: {e}")

                    # P5: L4/L5 风控状态跨进程导出（手动平仓后连续亏损暂停的恢复入口）
                    try:
                        self._export_risk_gate_status()
                    except Exception as e:
                        logger.debug(f"Risk gate status sync error: {e}")

                    # P5: 可观测统计跨进程导出（拒单分析子面板：regime_gate/perception/
                    # ops_self_heal/auto_optimization/top_level_agi）
                    try:
                        self._export_observability_stats()
                    except Exception as e:
                        logger.debug(f"Observability stats sync error: {e}")

                    # P0: 自适应风控联动自动触发（L5 熔断 / 权益 EMERGENCY → auto fail-closed）
                    try:
                        self._kill_switch_auto_trip_check()
                    except Exception as e:
                        logger.debug(f"Kill switch auto trip error: {e}")

                    # r177.2: 账户级监控心跳看门狗（risk_status 停更 >120s → CRITICAL）
                    try:
                        await self._risk_status_staleness_check()
                    except Exception as e:
                        logger.debug(f"Risk status staleness check error: {e}")

                    # r179 P1-b/c: 手动豁免表巡检（所有权冲突/裸口覆盖；只读只告警）
                    try:
                        await self._manual_protection_tick()
                    except Exception as e:
                        logger.debug(f"Manual protection tick error: {e}")

                    # P1: 定时事件溯源对账（每 15 分钟，仅发现悬单时告警）
                    if not hasattr(self, "_last_event_reconcile_ts"):
                        self._last_event_reconcile_ts = datetime.min
                    try:
                        from datetime import timedelta as _td
                        if (datetime.now() - self._last_event_reconcile_ts).total_seconds() >= 900:
                            await asyncio.to_thread(
                                self._reconcile_event_order_state,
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

