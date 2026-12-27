"""AGI orchestrator mixin — deployers, kill switch, orchestrator loops, compute feedback."""
import asyncio
import os
from datetime import datetime
from typing import Dict, Any
import psutil
from loguru import logger

from configs.settings import get_all_symbols


class AGIOrchestratorMixin:
        """AGI orchestrator loops, action deployers, kill switch, and compute feedback."""

        async def _debounce_stats_export_loop(self) -> None:
            """防抖动统计导出循环：周期性把 AntiDebounceEngine 状态快照写入 JSON，供 dashboard 独立进程读取。"""
            interval = self._get_loop_interval("debounce_stats_export", 5)
            filepath = os.path.join(os.path.dirname(__file__), "..", "data", "debounce_status.json")
            logger.info(f"AntiDebounce stats export loop started ({interval}s interval -> {filepath})")
            while True:
                try:
                    await asyncio.sleep(interval)
                    engine = getattr(self, "debounce_engine", None)
                    if engine is not None:
                        engine.export_status(filepath)
                except Exception as e:
                    logger.warning(f"AntiDebounce stats export failed: {e}")

        def _record_agent_action_results(self, route_result: Dict[str, Any]) -> None:
            """Publish restricted execution receipts into shared cross-agent memory."""
            memory = getattr(self, "agent_learning_memory", None)
            if memory is None:
                return
            for item in route_result.get("action_results") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    memory.record(
                        agent="restricted_execution_channel",
                        kind="action_result",
                        trace_id=item.get("trace_id"),
                        decision=item.get("type"),
                        outcome={
                            "status": item.get("status"),
                            "reason": item.get("reason", ""),
                        },
                        veto=item.get("status") == "rejected",
                    )
                except Exception as e:
                    logger.debug(f"Shared execution memory write failed: {e}")

        def _agi_opening_readiness_snapshot(self) -> Dict[str, Any]:
            """Return a read-only, JSON-safe opening-readiness snapshot for AGI.

            The trading gate remains the execution authority. This snapshot makes
            its state and recent signal rejection distribution observable upstream,
            so AGI can distinguish an executable-but-selective market from a hard
            execution outage without weakening any downstream guard.
            """
            snapshot: Dict[str, Any] = {
                "available": True,
                "trading_gate": {"configured": False, "open": None, "reason": ""},
                "hard_block_reason": "",
                "enabled_strategies": [],
                "signal_rejections": {
                    "total": 0,
                    "top_by_layer": {},
                    "top_by_reason": {},
                    "top_by_strategy_reason": {},
                },
            }

            gate = getattr(self, "order_gate", None)
            if gate is not None and hasattr(gate, "get_state"):
                try:
                    gate_state = gate.get_state()
                    is_open = bool(gate_state.get("open", False))
                    reason = str(gate_state.get("reason") or "")
                    snapshot["trading_gate"] = {
                        "configured": True,
                        "open": is_open,
                        "reason": reason,
                    }
                    if not is_open:
                        snapshot["hard_block_reason"] = (
                            f"trading_gate_closed:{reason or 'unknown'}"
                        )
                except Exception as exc:
                    logger.warning("[AGI-Open] trading gate status unavailable: {}", exc)
                    snapshot["available"] = False
                    snapshot["hard_block_reason"] = "trading_gate_status_unavailable"

            manager = getattr(self, "strategy_manager", None)
            if manager is not None and hasattr(manager, "get_enabled_strategy_names"):
                try:
                    snapshot["enabled_strategies"] = list(
                        manager.get_enabled_strategy_names()
                    )
                except Exception as exc:
                    logger.warning("[AGI-Open] enabled strategy snapshot failed: {}", exc)

            try:
                from core.signal_flow_stats import get_signal_flow_stats

                flow = get_signal_flow_stats()
                rejections = flow.get("rejections") or {}
                totals = flow.get("totals") or {}
                by_layer = rejections.get("by_layer") or {}
                by_reason = rejections.get("by_reason") or {}
                by_strategy_reason = rejections.get("by_strategy_reason") or {}
                enabled_strategies = set(snapshot["enabled_strategies"])
                strategy_reason_summary = {}
                if isinstance(by_strategy_reason, dict):
                    for strategy_name, reasons in by_strategy_reason.items():
                        if (
                            strategy_name not in enabled_strategies
                            or not isinstance(reasons, dict)
                        ):
                            continue
                        strategy_reason_summary[strategy_name] = dict(
                            sorted(
                                reasons.items(),
                                key=lambda item: (-item[1], item[0]),
                            )[:3]
                        )
                snapshot["signal_rejections"] = {
                    "total": int(totals.get("signal_rejected", 0) or 0),
                    "top_by_layer": dict(
                        sorted(by_layer.items(), key=lambda item: (-item[1], item[0]))[:5]
                    ),
                    "top_by_reason": dict(
                        sorted(by_reason.items(), key=lambda item: (-item[1], item[0]))[:5]
                    ),
                    "top_by_strategy_reason": strategy_reason_summary,
                }
            except Exception as exc:
                logger.warning("[AGI-Open] signal rejection snapshot failed: {}", exc)

            return snapshot

        def _agi_strategy_health_snapshot(self) -> Dict[str, Any]:
            """Return read-only per-strategy runtime health snapshot for AGI perception (r262)."""
            snapshot: Dict[str, Any] = {}
            manager = getattr(self, "strategy_manager", None)
            instances = getattr(manager, "_strategy_instances", None)
            if not isinstance(instances, dict):
                return snapshot
            for name, strategy in instances.items():
                if strategy is None or not hasattr(strategy, "get_health"):
                    continue
                try:
                    health = strategy.get_health()
                    if isinstance(health, dict):
                        snapshot[str(name)] = dict(health)
                except Exception as exc:
                    logger.debug(
                        "[AGI-StrategyActivity] health snapshot failed for {}: {}",
                        name, exc,
                    )
            return snapshot

        def _agi_top_level_linkage_snapshot(self) -> Dict[str, Any]:
            """Return read-only TopLevelAGI linkage state for AGI coordination (r263)."""
            coordinator = getattr(self, "top_level_agi", None)
            if coordinator is None:
                return {}
            try:
                getter = getattr(coordinator, "get_linkage_state", None)
                if callable(getter):
                    state = getter()
                    return dict(state) if isinstance(state, dict) else {}
            except Exception as exc:
                logger.debug("[AGI-Coordination] top-level linkage snapshot failed: {}", exc)
            return {}

        def _agi_pending_actions_snapshot(self) -> Dict[str, Any]:
            """Return read-only pending confirmation summary for AGI coordination (r263)."""
            channel = getattr(self, "restricted_execution_channel", None)
            if channel is None:
                return {}
            try:
                getter = getattr(channel, "get_pending_summary", None)
                if callable(getter):
                    summary = getter()
                    return dict(summary) if isinstance(summary, dict) else {}
            except Exception as exc:
                logger.debug("[AGI-Coordination] pending actions snapshot failed: {}", exc)
            return {}

        def _agi_capital_reconciliation_snapshot(self) -> Dict[str, Any]:
            """Return the controller's current account-versus-ledger margin state."""
            snapshot: Dict[str, Any] = {"available": False}
            controller = getattr(self, "adaptive_controller", None)
            getter = getattr(controller, "get_capital_utilization", None)
            if not callable(getter):
                return snapshot
            try:
                utilization = getter()
                if not isinstance(utilization, dict):
                    logger.warning("[AGI-Capital] utilization snapshot is invalid")
                    return snapshot
                snapshot.update({
                    "available": True,
                    "status": str(utilization.get("status") or "unknown"),
                    "margin_reconciliation_ok": utilization.get("margin_reconciliation_ok"),
                    "account_used_margin": utilization.get("total_used"),
                    "strategy_used_margin": utilization.get("strategy_used_margin"),
                    "margin_reconciliation_delta": utilization.get(
                        "margin_reconciliation_delta"
                    ),
                    "timestamp": utilization.get("timestamp"),
                })
            except Exception as exc:
                logger.warning("[AGI-Capital] utilization snapshot failed: {}", exc)
            return snapshot

        def _agi_capital_utilization_snapshot(self) -> Dict[str, Any]:
            """r276: read-only capital utilization snapshot handed to AGI allocation."""
            snapshot: Dict[str, Any] = {"available": False}
            controller = getattr(self, "adaptive_controller", None)
            getter = getattr(controller, "get_capital_utilization", None)
            if not callable(getter):
                return snapshot
            try:
                data = getter()
                if not isinstance(data, dict) or not data:
                    return snapshot
                snap = dict(data)

                def _num(v, default=0.0):
                    try:
                        f = float(v)
                        return f if f == f and abs(f) != float("inf") else default
                    except (TypeError, ValueError):
                        return default

                cur = _num(snap.get("utilization_rate", snap.get("current_utilization")), 0.0)
                tgt = _num(snap.get("target_utilization", snap.get("dynamic_target")), 0.0)
                status = str(snap.get("status") or "unknown")
                snap["available"] = (
                    status not in ("unavailable", "unknown", "warming_up", "")
                    and tgt > 0
                )
                snap["current_utilization"] = cur
                snap["dynamic_target"] = tgt
                snap["utilization_gap"] = round(tgt - cur, 4)
                return snap
            except Exception as exc:
                logger.warning("[AGI-Capital] utilization allocation snapshot failed: {}", exc)
                return snapshot

        def _agi_allocation_weights_snapshot(self) -> Dict[str, Any]:
            """r278: live deployable allocation weights for AGI live HHI."""
            snapshot: Dict[str, Any] = {"weights": {}, "timestamp": None}
            controller = getattr(self, "adaptive_controller", None)
            getter = getattr(controller, "get_allocations", None)
            if not callable(getter):
                return snapshot
            try:
                weights = getter()
                if not isinstance(weights, dict):
                    return snapshot
                cleaned = {}
                for name, raw in weights.items():
                    try:
                        val = float(raw)
                    except (TypeError, ValueError):
                        continue
                    if val == val and abs(val) != float("inf") and val > 0:
                        cleaned[str(name)] = val
                snapshot["weights"] = cleaned
                snapshot["timestamp"] = datetime.now().isoformat()
            except Exception as exc:
                logger.debug("[AGI-Capital] allocation weights snapshot failed: {}", exc)
            return snapshot

        def _capital_reconciliation_failed(self) -> bool:
            snapshot = self._agi_capital_reconciliation_snapshot()
            return snapshot.get("margin_reconciliation_ok") is False

        async def _idle_cash_deployer(self, action: Dict[str, Any]) -> Dict[str, Any]:
            """低风险闲置资金归集落地：小幅提升 A/B 级核心策略的资金权重。

            - 仅接受 RestrictedExecutionChannel 判定为低风险的 idle_cash_deploy 动作。
            - 通过 AdaptiveController._apply_allocation_shift 做有界正偏移 + 归一化，
              不直接下单；真实开仓仍由策略信号 + RiskGate 六层决定。
            - fail-closed：目标缺失 / 控制器缺失 / 异常时返回未部署，绝不静默放行。
            """
            strategy = str(action.get("strategy") or "").strip()
            if not strategy:
                return {"deployed": False, "reason": "no_strategy"}
            if self._capital_reconciliation_failed():
                return {"deployed": False, "reason": "capital_reconciliation_failed"}
            ac = getattr(self, "adaptive_controller", None)
            if ac is None or not hasattr(ac, "_apply_allocation_shift"):
                return {"deployed": False, "reason": "no_adaptive_controller"}
            try:
                # 有界小幅正偏移，_apply_allocation_shift 内部 clamp + 归一化，避免权重漂移
                try:
                    shift = float((self.config.get("agi_orchestrator") or {}).get("idle_deploy_shift", 0.05))
                except (TypeError, ValueError):
                    shift = 0.05
                shift = max(0.01, min(0.15, shift))
                before = float(ac._dynamic_allocations.get(strategy, 0.0))
                ac._apply_allocation_shift({strategy: shift})
                after = float(ac._dynamic_allocations.get(strategy, before))
                # r277: 以真实权重变化作为 deployed 判据，被宽限/钉回/死区吞掉时不虚报成功
                if after <= before + 1e-6:
                    logger.warning(
                        f"[AGI] idle cash deploy no effect: {strategy} "
                        f"before={before:.4f} after={after:.4f} shift={shift:+.4f}"
                    )
                    return {
                        "deployed": False,
                        "reason": "allocation_shift_no_effect",
                        "strategy": strategy,
                        "before": before,
                        "after": after,
                        "shift": shift,
                    }
                logger.info(
                    f"[AGI] idle cash deploy: boost {strategy} +{shift:.2f} "
                    f"({before:.4f}->{after:.4f})"
                )
                return {
                    "deployed": True,
                    "strategy": strategy,
                    "shift": shift,
                    "before": before,
                    "after": after,
                }
            except Exception as e:
                logger.warning(f"[AGI] idle cash deploy failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        def _is_kill_switch_active(self) -> bool:
            """全局 Kill Switch 熔断检查（供 RestrictedExecutionChannel 完全自主模式查询）。

            fail-closed：无法确认时返回 True（视为熔断），绝不在无法确认安全时放行资金动作。
            """
            rg = getattr(self, "risk_gate", None)
            if rg is None:
                return False
            try:
                return bool(rg.is_kill_switch_enabled())
            except Exception as e:
                logger.warning(f"[AGI] kill switch check failed (fail-closed): {e}")
                return True

        def _on_kill_switch_change(self, action: str, reason: str, by: str) -> None:
            """KillSwitch 状态变更告警回调——通过 alert_manager 通知运营者。

            action: "enable" | "disable"

            AlertManager.send_alert 是协程，同步回调里调用只会得到一个从未执行的
            coroutine（2026-11-17 09:45:56 实盘 KillSwitch 启用，运营者零告警），
            所以取 coroutine 后投递到当前事件循环，无环时显式记 ALERT_DROPPED。
            """
            am = getattr(self, "alert_manager", None)
            if am is None:
                return
            try:
                if action == "enable":
                    severity = "CRITICAL"
                    alert_type = "kill_switch_enabled"
                    title = "⛔ KillSwitch 已启用 — 所有开仓已暂停"
                    msg = f"全局开仓暂停开关已启用（平仓照常放行）。原因: {reason or '未说明'}，操作者: {by or '未知'}"
                else:
                    # #356：削弱安全的动作不能只留一行 INFO——13:09:15 那次人为解除就是
                    # 这样在告警面上「没发生」的（当时外部投递通道 0 条，INFO 连日志桥都不进）。
                    severity = "CRITICAL"
                    alert_type = "kill_switch_disabled"
                    title = "⚠️ KillSwitch 已解除 — 开仓恢复"
                    msg = f"全局开仓暂停开关已解除。原因: {reason or '未说明'}，操作者: {by or '未知'}"
                coro = am.send_alert(alert_type, f"{title}｜{msg}", severity=severity,
                                     metadata={"reason": reason, "by": by})
                if asyncio.iscoroutine(coro):
                    try:
                        asyncio.get_running_loop().create_task(coro)
                    except RuntimeError:
                        coro.close()
                        logger.warning(f"[ALERT_DROPPED] {alert_type}: no running event loop")
            except Exception as e:
                logger.warning(f"KillSwitch alert delivery failed: {e}")

        async def _reallocate_deployer(self, action: Dict[str, Any]) -> Dict[str, Any]:
            """完全自主：落地 reallocate 动作（把策略权重调整到 target_allocation）。

            - 通过 AdaptiveController._apply_allocation_shift 做有界相对偏移（单步幅度 clamp），
              不直接下单；真实开仓仍由策略信号 + RiskGate 六层决定。
            - 仅接受资金池内策略（_dynamic_allocations 中已配置的策略）；
              sync/manual_override 等占位标签不在池内，返回未部署（降级为通知）。
            - fail-closed：目标缺失 / 控制器缺失 / 异常时返回未部署，绝不静默放行。
            """
            strategy = str(action.get("strategy") or "").strip()
            target = action.get("target_allocation")
            if not strategy or target is None:
                return {"deployed": False, "reason": "missing_strategy_or_target"}
            ac = getattr(self, "adaptive_controller", None)
            if ac is None or not hasattr(ac, "_apply_allocation_shift"):
                return {"deployed": False, "reason": "no_adaptive_controller"}
            try:
                target_f = float(target)
                if strategy not in getattr(ac, "_dynamic_allocations", {}):
                    return {"deployed": False, "reason": f"not_in_pool:{strategy}"}
                current = float(ac._dynamic_allocations.get(strategy, 0.0))
                shift = target_f - current
                agi_cfg = self.config.get("agi_orchestrator") if isinstance(getattr(self, "config", None), dict) else {}
                try:
                    override_ttl = float((agi_cfg or {}).get("allocation_target_ttl_seconds", 1800.0) or 1800.0)
                except (TypeError, ValueError):
                    override_ttl = 1800.0
                if abs(shift) < 1e-6:
                    setter = getattr(ac, "set_agi_allocation_target", None)
                    if callable(setter):
                        setter(strategy, target_f, override_ttl)
                    return {
                        "deployed": False,
                        "reason": "already_at_target",
                        "strategy": strategy,
                        "current": current,
                        "override_refreshed": callable(setter),
                    }
                if shift > 0 and self._capital_reconciliation_failed():
                    return {"deployed": False, "reason": "capital_reconciliation_failed"}
                ac._apply_allocation_shift({strategy: shift})
                after = float(ac._dynamic_allocations.get(strategy, current))
                applied = after - current
                # r277: 只有真实权重按期望方向变化才算 deployed；被宽限吞掉或被钉回
                # 反向移动时降级为 notified 并记录原因，供审计/效果闭环消费
                if abs(applied) < 1e-6 or applied * shift < 0:
                    logger.warning(
                        f"[AGI] reallocate no effect: {strategy} -> target {target_f:.4f} "
                        f"(shift {shift:+.4f}, before {current:.4f}, after {after:.4f})"
                    )
                    return {
                        "deployed": False,
                        "reason": "allocation_shift_no_effect",
                        "strategy": strategy,
                        "target_allocation": target_f,
                        "before": current,
                        "after": after,
                        "shift": shift,
                    }
                # r278: 登记目标权重覆盖，DynamicAllocator 同步期间不得把权重回拉
                setter = getattr(ac, "set_agi_allocation_target", None)
                override_registered = False
                if callable(setter):
                    try:
                        setter(strategy, target_f, override_ttl)
                        override_registered = True
                    except Exception as oe:
                        logger.debug(f"[AGI] set allocation override failed: {oe}")
                logger.info(
                    f"[AGI] reallocate deploy: {strategy} -> target {target_f:.4f} "
                    f"(shift {shift:+.4f}, applied {applied:+.4f}: {current:.4f}->{after:.4f})"
                )
                return {
                    "deployed": True,
                    "strategy": strategy,
                    "target_allocation": target_f,
                    "before": current,
                    "after": after,
                    "applied": applied,
                    "override_registered": override_registered,
                    "override_ttl_seconds": override_ttl,
                }
            except Exception as e:
                logger.warning(f"[AGI] reallocate deploy failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        async def _close_position_deployer(self, action: Dict[str, Any]) -> Dict[str, Any]:
            """账户级收益落袋平仓落地：按浮盈降序平掉 close_ratio 比例的浮盈持仓。

            - 遍历当前非零持仓，计算每仓浮盈比例，仅挑有浮盈（pnl > 0）的仓位。
            - 按浮盈比例降序，平掉「累计名义价值达到目标」的仓位（reduce_only 全平单仓），
              实现账户级利润落袋（优先落袋最肥的仓位）。
            - 手动单（manual_override）跳过，不触碰。
            - fail-closed：无 order_executor / 无浮盈持仓 / 异常时返回未部署，绝不静默放行。
            """
            try:
                close_ratio = float(action.get("close_ratio") or 0.0)
            except (TypeError, ValueError):
                close_ratio = 0.0
            if close_ratio <= 0:
                return {"deployed": False, "reason": "invalid_close_ratio"}
            executor = getattr(self, "order_executor", None)
            if executor is None or not hasattr(executor, "handle_signal"):
                return {"deployed": False, "reason": "no_order_executor"}
            try:
                positions = await asyncio.to_thread(self.okx_client.get_positions)
                if not positions:
                    return {"deployed": False, "reason": "no_positions"}
                manual_symbols = self._manual_override_symbols()
                profitable = []
                total_notional = 0.0
                for pos_data in positions:
                    try:
                        position = self.okx_client._parse_position(pos_data)
                    except Exception:
                        continue
                    if not position or float(position.quantity) == 0:
                        continue
                    symbol = position.symbol
                    side = position.side
                    if side not in ("long", "short"):
                        continue
                    if symbol in manual_symbols:
                        continue
                    entry = float(position.avg_cost)
                    mark = float(position.mark_price)
                    if entry <= 0 or mark <= 0:
                        continue
                    pnl_pct = (mark - entry) / entry if side == "long" else (entry - mark) / entry
                    if pnl_pct <= 0:
                        continue  # 只平有浮盈的仓位
                    notional = float(position.notional_usd)
                    profitable.append({
                        "symbol": symbol,
                        "side": side,
                        "notional": notional,
                        "pnl_pct": pnl_pct,
                        "quantity": abs(float(position.quantity)),
                        "leverage": int(position.leverage) if position.leverage > 0 else 1,
                    })
                    total_notional += notional
                if not profitable:
                    return {"deployed": False, "reason": "no_profitable_positions"}
                profitable.sort(key=lambda x: -x["pnl_pct"])
                target_notional = total_notional * close_ratio
                closed_notional = 0.0
                closed = 0
                for p in profitable:
                    if closed_notional >= target_notional:
                        break
                    size = await asyncio.to_thread(self.okx_client.contracts_to_coins, p["symbol"], p["quantity"])
                    if size <= 0:
                        continue
                    close_signal = {
                        "signal_type": "take_profit",
                        "symbol": p["symbol"],
                        "direction": "sell" if p["side"] == "long" else "buy",
                        "pos_side": p["side"],
                        "reduce_only": True,
                        "close_position": True,
                        "price": 0.0,
                        "quantity": size,
                        "leverage": p["leverage"],
                        "strategy_name": "agi_profit_take",
                        "exit_reason": "agi_profit_take",
                        "reason": (
                            f"AGI profit take: close profitable {p['symbol']} "
                            f"({p['pnl_pct']:.2%})"
                        ),
                        "priority": 700,
                        "timestamp": datetime.now().isoformat(),
                    }
                    await executor.handle_signal(close_signal)
                    closed_notional += p["notional"]
                    closed += 1
                logger.info(
                    f"[AGI] profit take deploy: close_ratio={close_ratio:.2f}, "
                    f"closed={closed} positions, notional~{closed_notional:.2f}"
                )
                return {"deployed": True, "closed_positions": closed, "close_ratio": close_ratio}
            except Exception as e:
                logger.warning(f"[AGI] profit take close failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        async def _param_adjust_deployer(self, action: Dict[str, Any]) -> Dict[str, Any]:
            """策略参数自适应落地：调 strategy_manager.hot_reload_config 下调策略杠杆。

            - 仅接受 RestrictedExecutionChannel 判定为低风险的 param_adjust 动作。
            - 支持 symbol 维度：action 含 symbol 时落地到 currencies.symbol_overrides，
              实现 ARB 等币种在 tier 默认参数之上单独定制更精细的杠杆/间距。
            - 通过策略管理器热重载指定参数（默认 leverage），策略实例自身的 update_config
              负责生效；参数变更后由 ParameterRollbackGuard 做 30 分钟验证，可回滚。
            - fail-closed：目标缺失 / 策略未注册 / 热重载失败时返回未部署，绝不静默放行。
            """
            strategy = str(action.get("strategy") or "").strip()
            symbol = str(action.get("symbol") or "").strip()
            param = str(action.get("param") or "leverage").strip()
            value = action.get("value")
            if not strategy and not symbol:
                return {"deployed": False, "reason": "missing_strategy_or_symbol"}
            if value is None:
                return {"deployed": False, "reason": "missing_value"}
            try:
                value_f = float(value)
            except (TypeError, ValueError):
                return {"deployed": False, "reason": "invalid_value"}

            # r283 安全闸：低数据代理兜底的杠杆调整只允许下调，禁止反向抬杠杆
            if param == "leverage" and "proxy_feedback_low" in str(action.get("reason") or ""):
                try:
                    current_leverage = float(
                        (((self.config.get("strategies") or {}).get(strategy) or {})
                         .get("leverage"))
                    )
                except (TypeError, ValueError):
                    current_leverage = None
                if current_leverage is not None and value_f >= current_leverage:
                    return {
                        "deployed": False,
                        "reason": (
                            f"proxy_fallback_not_defensive:{value_f}>={current_leverage}"
                        ),
                    }

            # 逐币种维度：落到 currencies.symbol_overrides（grid 读取 live，无需策略重载）
            if symbol:
                return self._deploy_symbol_param_adjust(symbol, param, value_f)

            mgr = getattr(self, "strategy_manager", None)
            if mgr is None or not hasattr(mgr, "hot_reload_config"):
                return {"deployed": False, "reason": "no_strategy_manager"}
            try:
                # 经 ParameterWriteGateway 单一入口：白名单 + 幂等 + 冷却 + 审计
                res = await mgr.param_gateway.write(strategy, param, value_f, source="agi_param_adaptation")
                if res["status"] == "applied":
                    logger.info(f"[AGI] param adjust deploy: {strategy}.{param} -> {value_f}")
                    return {"deployed": True, "strategy": strategy, "param": param, "value": value_f}
                return {"deployed": False, "reason": f"gateway_{res['status']}:{res.get('reason','')}"}
            except Exception as e:
                logger.warning(f"[AGI] param adjust deploy failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        def _deploy_symbol_param_adjust(self, symbol: str, param: str, value: float) -> Dict[str, Any]:
            """逐币种参数调整落地：写入 currencies.symbol_overrides[base][param]。

            - 共享 config 对象：grid 策略通过 get_symbol_config(symbol, self.config) 读取
              同一份 config，写入后即时生效（无需策略重启）。
            - fail-closed：config 缺失 / base 提取失败时返回未部署。
            """
            base = symbol.replace("-USDT", "").replace("USDT-", "").replace("-SWAP", "").strip()
            if not base:
                return {"deployed": False, "reason": "invalid_symbol"}
            try:
                currencies = self.config.setdefault("currencies", {})
                overrides = currencies.setdefault("symbol_overrides", {})
                entry = overrides.setdefault(base, {})
                entry[param] = value
                logger.info(f"[AGI] symbol param deploy: {base}.{param} -> {value}")
                return {"deployed": True, "symbol": symbol, "param": param, "value": value}
            except Exception as e:
                logger.warning(f"[AGI] symbol param deploy failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        async def _strategy_pause_deployer(self, action: Dict[str, Any]) -> Dict[str, Any]:
            """策略生命周期落地：调 strategy_manager.pause_strategy 停开新仓。

            - 仅接受 RestrictedExecutionChannel 判定为低风险的 strategy_pause 动作。
            - 暂停策略实例（停止产生新开仓信号），不触碰已有持仓（孤儿仓仍走人工确认）。
            - fail-closed：策略未注册 / 暂停失败时返回未部署，绝不静默放行。
            """
            strategy = str(action.get("strategy") or "").strip()
            if not strategy:
                return {"deployed": False, "reason": "missing_strategy"}
            mgr = getattr(self, "strategy_manager", None)
            if mgr is None or not hasattr(mgr, "pause_strategy"):
                return {"deployed": False, "reason": "no_strategy_manager"}
            try:
                ok = await mgr.pause_strategy(strategy)
                if ok:
                    logger.info(f"[AGI] strategy pause deploy: {strategy}")
                    return {"deployed": True, "strategy": strategy}
                return {"deployed": False, "reason": f"pause_rejected:{strategy}"}
            except Exception as e:
                logger.warning(f"[AGI] strategy pause deploy failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        async def _strategy_resume_deployer(self, action: Dict[str, Any]) -> Dict[str, Any]:
            """策略恢复落地：调 strategy_manager.resume_strategy 恢复开仓。

            - 仅接受 RestrictedExecutionChannel 判定为低风险的 strategy_resume 动作。
            - 恢复策略实例（重新产生开仓信号），resume_strategy 内部有 P2-12 上线门禁
              （退出/暂停/迷你回测健康）兜底，不直接下单。
            - fail-closed：策略未注册 / 恢复失败时返回未部署，绝不静默放行。
            """
            strategy = str(action.get("strategy") or "").strip()
            if not strategy:
                return {"deployed": False, "reason": "missing_strategy"}
            mgr = getattr(self, "strategy_manager", None)
            if mgr is None or not hasattr(mgr, "resume_strategy"):
                return {"deployed": False, "reason": "no_strategy_manager"}
            try:
                ok = await mgr.resume_strategy(strategy)
                if ok:
                    logger.info(f"[AGI] strategy resume deploy: {strategy}")
                    return {"deployed": True, "strategy": strategy}
                return {"deployed": False, "reason": f"resume_rejected:{strategy}"}
            except Exception as e:
                logger.warning(f"[AGI] strategy resume deploy failed (fail-closed): {e}")
                return {"deployed": False, "reason": str(e)[:200]}

        async def _agi_orchestrator_loop(self) -> None:
            """量化AGI自治协调器循环：周期性触发 run_cycle 形成感知→诊断→决策→执行→反馈闭环。

            - 由 config["agi_orchestrator"]["enabled"] 控制是否装配；未装配则本循环立即退出。
            - run_cycle 内部带 cooldown 幂等，循环间隔 >= cooldown 时每次真正执行一次闭环。
            - 动作指令经 RestrictedExecutionChannel 路由：高风险动作只排队待人工确认，
              绝不自动下单；低风险降风险动作通过受限 deployer 落地，并把逐动作结果反馈给 AGI。
            """
            orchestrator = getattr(self, "agi_orchestrator", None)
            if orchestrator is None:
                logger.debug("QuantAGIOrchestrator disabled, _agi_orchestrator_loop exits")
                return
            interval = self._get_loop_interval("agi_orchestrator", 300)
            logger.info(f"QuantAGIOrchestrator loop started (interval={interval}s)")
            while True:
                try:
                    await asyncio.sleep(interval)
                    report = await orchestrator.run_cycle()
                    alerts = (report.get("diagnosis") or {}).get("alerts") or []
                    critical = [a for a in alerts if a.get("level") == "critical"]
                    health = (report.get("reflection") or {}).get("health_grade", "N/A")

                    # 受限执行通道：路由动作指令（高风险排队待人工确认，低风险告警）
                    channel = getattr(self, "restricted_execution_channel", None)
                    if channel is not None:
                        try:
                            route_result = await channel.route(report)
                            self._record_agent_action_results(route_result)
                            # 决策→执行→反馈闭环：把执行结果回传 orchestrator，供下一周期诊断感知
                            if (
                                route_result.get("status") not in ("cached_report", "no_actions", "no_report")
                                and hasattr(orchestrator, "report_execution_result")
                            ):
                                orchestrator.report_execution_result(route_result)
                            if route_result.get("queued"):
                                logger.warning(
                                    f"[AGI] cycle={report.get('cycle')} "
                                    f"queued={route_result['queued']} manual-confirmation-required"
                                )
                        except Exception as e:
                            logger.warning(f"[AGI] restricted execution route failed: {e}")

                    if critical:
                        logger.warning(
                            f"[AGI] cycle={report.get('cycle')} status={report.get('status')} "
                            f"critical_alerts={len(critical)}"
                        )
                    else:
                        logger.info(
                            f"[AGI] cycle={report.get('cycle')} status={report.get('status')} health={health}"
                        )
                except Exception as e:
                    logger.warning(f"[AGI] orchestrator loop failed (degraded): {e}")

        async def _ops_self_heal_loop(self) -> None:
            """运维自愈闭环循环：周期性拉取 AnomalyDetector 异常，做根因分析 + 自动恢复。

            - 监控环节：从 anomaly_detector 拉取最近 5 分钟内的异常
            - 根因分析 + 决策 + 恢复：交由 OpsSelfHealCoordinator.handle_event 完成
            - 冷却幂等：同一故障类型在冷却期内跳过，避免重复恢复
            - fail-closed：高风险根因（行情/风险）不自动恢复，仅告警
            """
            orchestrator = getattr(self, "ops_self_heal", None)
            if orchestrator is None:
                logger.debug("OpsSelfHealCoordinator disabled, _ops_self_heal_loop exits")
                return
            interval = self._get_loop_interval("ops_self_heal", 60)
            logger.info(f"OpsSelfHeal loop started (interval={interval}s)")
            while True:
                try:
                    await asyncio.sleep(interval)
                    detector = self.anomaly_detector
                    if detector is None:
                        continue
                    anomalies = detector.get_anomalies(limit=30)
                    now = datetime.now()
                    recent = [a for a in anomalies if (now - a.timestamp).total_seconds() < 300]
                    for a in recent:
                        await orchestrator.handle_event(
                            a.type.value,
                            {"message": a.message, "severity": a.severity.value, "details": a.details},
                        )
                except Exception as e:
                    logger.warning(f"[OpsSelfHeal] loop failed (degraded): {e}")

        async def _top_level_agi_loop(self) -> None:
            """顶层 AGI 编排循环：周期性聚合四闭环状态并运行跨闭环联动规则。

            - 由 config["top_level_agi"]["enabled"] 控制是否装配；未装配则本循环立即退出。
            - run_cycle 内部带 cooldown 幂等，且仅产出「低风险标记 + 高风险建议」，
              不自动执行改参/暂停等危险动作。
            """
            orchestrator = getattr(self, "top_level_agi", None)
            if orchestrator is None:
                logger.debug("TopLevelAGICoordinator disabled, _top_level_agi_loop exits")
                return
            interval = self._get_loop_interval("top_level_agi", 60)
            logger.info(f"TopLevelAGI loop started (interval={interval}s)")
            while True:
                try:
                    await asyncio.sleep(interval)
                    report = orchestrator.run_cycle()
                    actions = report.get("actions") or []
                    if actions:
                        logger.info(
                            f"[TopAGI] cycle={report.get('cycle')} linkage_actions={len(actions)}"
                        )
                    else:
                        logger.debug(f"[TopAGI] cycle={report.get('cycle')} no linkage actions")

                    decision_plan = report.get("decision_plan") or {}
                    if decision_plan.get("auto_execute") and not report.get("cooldown"):
                        channel = getattr(self, "restricted_execution_channel", None)
                        if channel is None:
                            logger.warning( "[TopAGI] auto-executable action withheld: RestrictedExecutionChannel unavailable" )
                        else:
                            report["decision_id"] = f"top-agi-{report.get('cycle', 0)}"
                            route_result = await channel.route(report)
                            self._record_agent_action_results(route_result)
                            logger.info(
                                f"[TopAGI] routed cycle={report.get('cycle')} "
                                f"deployed={route_result.get('deployed', 0)} "
                                f"rejected={route_result.get('rejected', 0)}"
                            )
                except Exception as e:
                    logger.warning(f"[TopAGI] loop failed (degraded): {e}")

        async def _compute_feedback_loop(self) -> None:
            """
            算力调度反馈循环

            职责：
            1. 周期性采集 CPU/内存使用率，推送给 ComputeScheduler（过载降频闭环）
            2. 从 MarketRegimeEngine 拉取 per-symbol 波动率分位数，推送给 ComputeScheduler（优先级动态调整）
            3. CPU过载时自动延长非实时循环周期（_health_scoring_loop 已内置，此处作为独立保底）
            """
            logger.info(f"Compute feedback loop started (interval={self._get_loop_interval('compute_feedback', 10)}s)")
            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("compute_feedback", 10))

                    # 1. 采集 CPU/内存 → ComputeScheduler
                    try:
                        cpu_percent = psutil.cpu_percent(interval=0.5)
                        memory = psutil.virtual_memory()
                        self.compute_scheduler.update_cpu_memory(cpu_percent, memory.percent)
                    except Exception as e:
                        logger.debug(f"CPU/memory采集失败: {e}")

                    # 2. 从 MarketRegimeEngine 拉取 per-symbol 波动率 → ComputeScheduler + CapitalManager
                    try:
                        if hasattr(self.market_regime_engine, 'get_symbol_regime'):
                            for symbol in get_all_symbols(self.config):
                                regime = self.market_regime_engine.get_symbol_regime(symbol)
                                if regime and isinstance(regime, dict):
                                    vol_pct = regime.get("volatility_percentile")
                                    if vol_pct is not None:
                                        self.compute_scheduler.update_symbol_volatility(symbol, float(vol_pct))
                                        # 同步推送给资金管理器（波动率感知仓位分配）
                                        try:
                                            vol_value = regime.get("volatility", 0.02)
                                            momentum = regime.get("momentum", 0.0)
                                            await asyncio.to_thread(
                                                self.capital_manager.update_symbol_metrics,
                                                symbol, float(vol_value), float(momentum), 0.5
                                            )
                                        except Exception:
                                            pass
                                    # 刷新 per-symbol 策略激活状态（驱动 auto 策略启用判定）
                                    try:
                                        provider = getattr(self.market_regime_engine, "get_symbol_trend_detail", None)
                                        detail = (provider(symbol) if provider else None) or {}
                                        atr_val = float(regime.get("atr_norm", 0.02))
                                        adx_val = float(detail.get("adx", 0.0))  # 真实 ADX(0~100)，非 trend_strength
                                        self.intelligent_agent.refresh_strategy_weights(symbol, atr=atr_val, adx=adx_val)
                                    except Exception as e:
                                        logger.debug(f"刷新策略激活权重失败 {symbol}: {e}")
                    except Exception as e:
                        logger.debug(f"MarketRegime波动率反馈失败: {e}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Compute feedback loop error: {e}")
                    await asyncio.sleep(self._get_loop_interval("compute_feedback", 10))
