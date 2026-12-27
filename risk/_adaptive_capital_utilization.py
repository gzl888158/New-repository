"""
AdaptiveCapitalUtilizationMixin（从 risk/adaptive_controller.py 提取）
仅依赖 self.* 状态（AdaptiveController.__init__ 初始化），不单独实例化。
"""
import asyncio
import json
import os
from datetime import datetime
from typing import Any, Dict
import numpy as np
from loguru import logger
from kernel.capital_utilization_engine import (
    CapitalUtilizationEngine,
    UtilizationAction,
    UtilizationTier,
)
from kernel import contracts as coin_math
from kernel.numeric import safe_float
from kernel.spot_holdings import is_spot_symbol
from risk.manual_margin_snapshot import (
    fresh_manual_margin_snapshot,
    manual_margin_snapshot_note,
)
from risk.margin_attribution import split_margin_attribution
from risk.pending_order_margin import (
    classify_pending_order_margins,
    pending_margin_note,
    system_cl_ord_prefix,
)
from utils.atomic_writer import atomic_write_json


class AdaptiveCapitalUtilizationMixin:

    # ===================== 资金利用率优化 =====================

    async def _capital_utilization_loop(self):
        """资金利用率监控循环（重置命令由主进程控制通道分发，见 _monitoring._consume_control_commands）"""
        while True:
            try:
                await self._check_capital_utilization()
                await self._optimize_idle_cash_allocation()
                # #252：阈值放松决策只在 `_optimize_idle_cash_allocation` 里产生，而该函数
                # 跑在 `_check_capital_utilization` 尾部那次 persist 之后，下一轮又会用字面量
                # 整体重建 self._capital_utilization ⇒ 不在这里补一次落盘，决策必然在磁盘上消失。
                self._persist_utilization_state_if_decisions_changed()
                await self._sync_dynamic_allocator()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Capital utilization check error: {e}")
            await asyncio.sleep(self._utilization_check_interval)

    def reset_capital_utilization(self, source: str = "manual") -> Dict[str, Any]:
        """重置资金利用率状态：
        - 清空利用率历史
        - 重置 position_boost 为 1.0
        - 恢复信号质量阈值到初始值
        - 重置 warmup 起始时间，重新进入预热期

        Returns:
            重置前的状态快照
        """
        try:
            # 保存重置前快照
            snapshot = {
                "utilization_rate": self._capital_utilization.get("utilization_rate", 0),
                "position_boost": getattr(self, "_idle_cash_position_boost", 1.0),
                "status": self._capital_utilization.get("status", "normal"),
                "history_len": len(self._capital_utilization.get("history", [])),
            }

            # 1. 重置利用率状态（保留 by_strategy 结构，清零数值）
            self._capital_utilization = {
                "total_used": 0.0,
                "total_available": 0.0,
                "utilization_rate": 0.0,
                "target_utilization": self._target_utilization,
                "by_strategy": {},
                "history": [],
                "status": "warming_up",
                "reset_at": datetime.now().isoformat(),
                "reset_source": source,
            }

            # 2. 重置 position_boost 为 1.0
            self._idle_cash_position_boost = 1.0

            # 3. 恢复信号质量阈值到初始值（关闭 idle cash 放松）
            self._reset_idle_cash_optimizations()

            # 4. 重置 warmup 起始时间，重新进入预热期
            # P28: 持有仓位时缩短预热期
            self._start_time = datetime.now()
            self._detect_existing_positions_for_warmup()

            # 5. 企业级引擎完整重置（清空历史/快照/振荡状态/动态目标）
            engine_before = None
            try:
                if self._utilization_engine is not None:
                    engine_before = self._utilization_engine.reset_full_state()
            except Exception as e:
                logger.error(f"Utilization engine full reset failed: {e}")

            # 6. 清空最近一次引擎报告，避免下游读到过期建议
            self._latest_utilization_report = None
            snapshot["engine_reset"] = engine_before

            logger.info(
                f"Capital utilization reset by '{source}': "
                f"cleared {snapshot['history_len']} history entries, "
                f"position_boost {snapshot['position_boost']:.2f} -> 1.00, "
                f"warmup restarted. Previous utilization={snapshot['utilization_rate']:.1%}"
            )
            return snapshot
        except Exception as e:
            logger.error(f"reset_capital_utilization error: {e}")
            return {"error": str(e)}

    async def _check_capital_utilization(self):
        """检查资金利用率"""
        try:
            total_equity, used_margin, available = await asyncio.to_thread(self._fetch_account_margin_snapshot)

            # fail-closed：账户权益不可用/异常时，不得按"低利用率"触发加仓/boost
            # （否则 API 失败会被误判为空仓低利用率而放大敞口）。标记状态并跳过本轮优化。
            try:
                total_equity = float(total_equity)
                used_margin = float(used_margin)
                available = float(available)
            except (TypeError, ValueError):
                total_equity = 0.0
            if not np.isfinite(total_equity) or total_equity <= 0:
                self._capital_utilization["status"] = "unavailable"
                self._capital_utilization["total_equity"] = 0.0
                self._capital_utilization["utilization_rate"] = 0.0
                logger.warning("Capital utilization: account equity unavailable/invalid, skipping optimization (fail-closed)")
                self._persist_utilization_state()
                return
            if not np.isfinite(used_margin):
                used_margin = 0.0
            if not np.isfinite(available):
                available = 0.0
            # #134: 现货部署算资金占用，不把已部署现货当空闲现金（否则解除 fail-closed 后闲置加仓会过度投放）
            available = max(0.0, available - self._spot_deployment())

            utilization_rate = used_margin / total_equity if total_equity > 0 else 0

            (strategy_usage, strategy_used_margin,
             margin_reconciliation_delta, margin_reconciliation_ok,
             framework_external_margin) = self._compute_strategy_margin_usage(used_margin)
            margin_split = getattr(self, "_last_margin_split", None)

            self._capital_utilization = {
                "total_used": used_margin,
                "total_available": available,
                "total_equity": total_equity,
                "utilization_rate": utilization_rate,
                "target_utilization": self._target_utilization,
                "by_strategy": strategy_usage,
                "framework_external_margin": framework_external_margin,
                "strategy_pending_margin": getattr(margin_split, "strategy_pending_margin", 0.0),
                "external_pending_margin": getattr(margin_split, "external_pending_margin", 0.0),
                "strategy_notional": getattr(margin_split, "strategy_notional", 0.0),
                "timestamp": datetime.now().isoformat(),
                "history": self._capital_utilization.get("history", []),
                "reset_at": self._capital_utilization.get("reset_at"),
                "reset_source": self._capital_utilization.get("reset_source"),
            }

            self._capital_utilization["history"].append({
                "total_used": used_margin,
                "utilization_rate": utilization_rate,
                "timestamp": datetime.now().isoformat()
            })
            if len(self._capital_utilization["history"]) > 100:
                self._capital_utilization["history"] = self._capital_utilization["history"][-100:]

            if not margin_reconciliation_ok:
                # Account exposure is the authority. Do not turn an unreliable
                # ledger attribution into allocation, threshold, or size changes.
                self._latest_utilization_report = None
                self._idle_cash_position_boost = 1.0
                self._capital_utilization.update({
                    "status": "reconciliation_failed",
                    "recommended_action": UtilizationAction.HOLD.value,
                    "position_boost": 1.0,
                    "capital_efficiency_valid": False,
                    "strategy_used_margin": strategy_used_margin,
                    "margin_reconciliation_delta": margin_reconciliation_delta,
                    "margin_reconciliation_ok": False,
                })
                self._reset_idle_cash_optimizations()
                logger.warning(
                    "Capital utilization reconciliation failed: account used={}, "
                    "strategy ledger={}, framework external={}, delta={} "
                    "({}; {}); skipping offensive optimization",
                    used_margin,
                    strategy_used_margin,
                    framework_external_margin,
                    margin_reconciliation_delta,
                    manual_margin_snapshot_note(self),
                    pending_margin_note(getattr(self, "_pending_margin_split", None)),
                )
                self._persist_utilization_state()
                return

            report = self._run_utilization_engine_analysis(
                total_equity, used_margin, available, strategy_usage,
                strategy_used_margin, margin_reconciliation_delta,
                margin_reconciliation_ok, utilization_rate,
                deployed_notional=getattr(margin_split, "strategy_notional", 0.0),
            )

            await self._apply_utilization_status(report, utilization_rate, total_equity)

            # 持久化状态到文件，供 dashboard_api 和客户端读取
            self._persist_utilization_state()

        except Exception as e:
            logger.error(f"Error checking capital utilization: {e}")

    def _contracts_to_coins_for_pending(self, symbol: str, contracts: float) -> float:
        """挂单张数→币数；面值查不到就抛错，绝不用现货缺省 1.0 猜出虚高名义。"""
        info = self.okx_client.get_instrument_info(symbol)
        if not info:
            raise ValueError(f"instrument info unavailable: {symbol}")
        return coin_math.contracts_to_coins(contracts, coin_math.parse_face_value(info))

    def _fetch_pending_margin_split(self):
        """r172：抓一轮挂单并按 clOrdId 归属拆分保证金；失败返回 None（fail-closed）。"""
        checked = getattr(self.okx_client, "get_orders_checked", None)
        if not callable(checked):
            return None
        try:
            orders = checked("SWAP")
        except Exception as pe:
            logger.debug(f"Pending orders query failed: {pe}")
            return None
        if orders is None:
            logger.warning(
                "Pending orders query failed; pending margin not attributed this cycle "
                "(reconciliation stays fail-closed if the account used_margin needs it)"
            )
            return None
        try:
            return classify_pending_order_margins(
                orders,
                self._contracts_to_coins_for_pending,
                prefix=system_cl_ord_prefix(getattr(self, "config", None)),
            )
        except Exception as pe:
            logger.warning(f"Pending margin classification failed: {pe}")
            return None

    def _fetch_account_margin_snapshot(self):
        """优先从OKX获取实时账户数据，回退到account_manager。
        返回 (total_equity, used_margin, available)。"""
        total_equity = 0.0
        used_margin = 0.0
        available = 0.0
        self._pending_margin_split = None

        try:
            account_info = self.okx_client.get_account_info()
            if account_info:
                # 优先从USDT明细读取（account级别availEq常为空字符串）
                usdt_frozen = 0.0
                details = account_info.get("details", [])
                for detail in details:
                    if detail.get("ccy") == "USDT":
                        total_equity = float(detail.get("eq", 0) or 0)
                        available = float(detail.get("availBal", 0) or 0)
                        usdt_frozen = float(detail.get("frozenBal", 0) or 0)
                        break
                if total_equity <= 0:
                    total_equity = float(account_info.get("totalEq", 0) or 0)
                # frozenBal 只反映挂单冻结，不含持仓保证金（尤其cross模式）
                # 因此使用 frozenBal 和 (total_equity - available) 中较大值，并从 positions API 获取最准确值
                used_margin = max(usdt_frozen, max(0.0, total_equity - available))
                # 从 positions API 汇总实际保证金占用（cross用imr，isolated用margin）
                try:
                    positions = self.okx_client.get_positions()
                    positions_margin = 0.0
                    for pos in positions or []:
                        pos_qty = float(pos.get("pos", 0) or 0)
                        if pos_qty == 0:
                            continue
                        margin = pos.get("margin", "")
                        imr = pos.get("imr", "")
                        lever = float(pos.get("lever", 1) or 1)
                        notional = float(pos.get("notionalUsd", 0) or 0)
                        if margin and margin != "":
                            m = float(margin)
                        elif imr and imr != "":
                            m = float(imr)
                        elif lever > 0 and notional > 0:
                            m = notional / lever
                        else:
                            m = 0.0
                        positions_margin += m
                    if positions_margin > used_margin:
                        used_margin = positions_margin
                except Exception as pe:
                    logger.debug(f"Positions margin calc fallback failed: {pe}")
        except Exception:
            pass

        # r172：挂单占用与账户 used_margin 同源（frozenBal）。账户查询失败也尝试抓，
        # 因为 used_margin 可能来自 account_manager 回退；归属只由 clOrdId 前缀决定。
        self._pending_margin_split = self._fetch_pending_margin_split()

        # 回退到account_manager获取已用保证金
        if used_margin <= 0 and self.account_manager:
            summary = self.account_manager.get_account_summary()
            used_margin = float(summary.get("total_margin_used", 0) or 0)
            if total_equity <= 0:
                total_equity = float(summary.get("total_capital", 0) or 0)
            if available <= 0:
                available = total_equity - used_margin

        return total_equity, used_margin, available

    def _spot_deployment(self) -> float:
        """#134：现货持仓的名义部署（权益、不占保证金）——闲置资金优化不得把它当空闲现金。"""
        try:
            records = self.sqlite_storage.get_trade_records_by_status("open") or []
        except Exception:
            return 0.0
        total = 0.0
        for rec in records:
            if not rec.get("filled_price") or not is_spot_symbol(rec.get("symbol")):
                continue
            notional = safe_float(rec.get("margin"))
            if notional <= 0:
                notional = safe_float(rec.get("quantity")) * safe_float(rec.get("filled_price"))
            total += notional
        return total

    def _compute_strategy_margin_usage(self, used_margin: float):
        """按归属拆分持仓+挂单保证金并与账户级 used_margin 对账。
        返回 (strategy_usage, strategy_used_margin, delta, reconciliation_ok,
        framework_external_margin)，签名保持历史兼容；挂单与名义部署等 r172 字段
        通过 `self._last_margin_split` 供本轮状态落盘读取。
        口径与实盘失败模式见 `risk/margin_attribution.py`。
        """
        pending = getattr(self, "_pending_margin_split", None)
        split = split_margin_attribution(
            self.sqlite_storage.get_trade_records_by_status("open"), used_margin,
            manual_positions=fresh_manual_margin_snapshot(self),
            pending_strategy_margin=getattr(pending, "strategy_margin", 0.0),
            pending_external_margin=getattr(pending, "external_margin", 0.0),
        )
        self._last_margin_split = split
        return (
            split.strategy_usage,
            split.strategy_used_margin,
            split.delta,
            split.ok,
            split.framework_external_margin,
        )

    def _agi_owns_capital_utilization(self) -> bool:
        """r276: when AGI utilization allocation is enabled, AGI owns allocation_shift."""
        try:
            cfg = getattr(self, "config", {}) or {}
            agi_cfg = cfg.get("agi_orchestrator", {}) or {}
            if not isinstance(agi_cfg, dict) or not agi_cfg.get("enabled", False):
                return False
            util_cfg = agi_cfg.get("utilization_allocation", {}) or {}
            return isinstance(util_cfg, dict) and bool(util_cfg.get("enabled", False))
        except Exception:
            return False

    def _run_utilization_engine_analysis(
        self, total_equity, used_margin, available, strategy_usage,
        strategy_used_margin, margin_reconciliation_delta,
        margin_reconciliation_ok, utilization_rate,
        deployed_notional: float = 0.0,
    ):
        """企业级自适应资金利用率引擎分析，同步引擎输出到旧字段（兼容 dashboard / 下游）。"""
        atr_ratio = self._get_atr_ratio()
        recent_pnl = self._get_recent_strategy_pnl()
        drawdown_pct = self._get_total_drawdown_pct()
        efficiency_is_valid = (
            strategy_used_margin > CapitalUtilizationEngine.MIN_EFFICIENCY_MARGIN
            and bool(recent_pnl)
        )
        report = self._utilization_engine.analyze(
            total_equity=total_equity,
            used_margin=used_margin,
            available=available,
            strategy_usage=strategy_usage,
            recent_pnl=recent_pnl,
            atr_ratio=atr_ratio,
            total_drawdown_pct=drawdown_pct,
            deployed_notional=deployed_notional,
        )
        self._latest_utilization_report = report
        if not margin_reconciliation_ok:
            report.recommended_action = UtilizationAction.HOLD
            report.position_boost = 1.0

        self._capital_utilization["target_utilization"] = report.dynamic_target
        self._capital_utilization["utilization_tier"] = report.utilization_tier.value
        self._capital_utilization["recommended_action"] = report.recommended_action.value
        self._capital_utilization["capital_efficiency"] = report.capital_efficiency
        self._capital_utilization["capital_efficiency_valid"] = efficiency_is_valid
        self._capital_utilization["strategy_used_margin"] = strategy_used_margin
        self._capital_utilization["margin_reconciliation_delta"] = margin_reconciliation_delta
        self._capital_utilization["margin_reconciliation_ok"] = margin_reconciliation_ok
        self._capital_utilization["utilization_trend"] = report.utilization_trend
        self._capital_utilization["utilization_volatility"] = report.utilization_volatility
        self._capital_utilization["volatility_regime"] = report.volatility_regime
        self._capital_utilization["session"] = report.session
        self._capital_utilization["strategy_targets"] = report.strategy_targets
        # r172：帽约束感知与双口径落盘（名义为主、保证金为辅）
        self._capital_utilization["capacity_target"] = report.capacity_target
        self._capital_utilization["uncapped_target"] = report.uncapped_target
        self._capital_utilization["max_deployable_notional"] = report.max_deployable_notional
        self._capital_utilization["per_order_notional_cap"] = report.per_order_notional_cap
        self._capital_utilization["deployed_notional"] = report.deployed_notional
        self._capital_utilization["deployed_notional_ratio"] = report.deployed_notional_ratio
        self._capital_utilization["strategy_margin_ratio"] = (
            strategy_used_margin / total_equity if total_equity > 0 else 0.0
        )
        self._capital_utilization["capacity_notional_target"] = (
            report.max_deployable_notional / total_equity if total_equity > 0 else 0.0
        )
        self._capital_utilization["used_margin_ratio"] = utilization_rate
        self._capital_utilization["target_basis"] = "cap_clamped_margin"
        # 用引擎建议覆盖 position_boost，并施加 risk_budget 封顶
        self._idle_cash_position_boost = self._cap_position_boost_by_risk_budget(report.position_boost)
        self._capital_utilization["position_boost"] = self._idle_cash_position_boost

        # 接通 allocation_shift → 动态分配（r273：利用率循环受 min_interval_sec 节流）
        # r276：AGI 接管利用率分配时，由 AGI 感知→决策→reallocate 动作闭环执行，本循环不再直改权重
        if not self._agi_owns_capital_utilization():
            self._apply_allocation_shift(report.allocation_shift, force=False)

        cap_text = (
            f"{report.capacity_target:.0%}" if report.capacity_target is not None else "n/a"
        )
        logger.info(
            f"Capital utilization: {utilization_rate:.1%} (target: {report.dynamic_target:.0%}, "
            f"cap_target: {cap_text}, tier: {report.utilization_tier.value}, "
            f"action: {report.recommended_action.value}, vol: {report.volatility_regime}, "
            f"session: {report.session}, equity: {total_equity:.2f}, used: {used_margin:.2f}, "
            f"deployed_notional: {report.deployed_notional:.2f} "
            f"({report.deployed_notional_ratio:.1%}))"
        )
        return report

    async def _apply_utilization_status(self, report, utilization_rate, total_equity):
        """状态判断（基于引擎报告，迟滞防振荡）+ EquityMonitor 自适应参数注入。"""
        elapsed_minutes = (datetime.now() - self._start_time).total_seconds() / 60
        is_warmup = elapsed_minutes < self._warmup_minutes

        action = report.recommended_action
        tier = report.utilization_tier
        capacity_target = getattr(report, "capacity_target", None)
        at_capacity = (
            capacity_target is not None
            and utilization_rate >= max(0.0, float(capacity_target)) * 0.90
        )

        if action == UtilizationAction.EMERGENCY_FREEZE:
            self._capital_utilization["status"] = "emergency_blocked"
        elif action == UtilizationAction.FORCE_REBALANCE:
            logger.warning(
                f"Force rebalance triggered: capital efficiency {report.capital_efficiency:.4f} "
                f"< {CapitalUtilizationEngine.FORCE_REBALANCE_EFFICIENCY_THRESHOLD} "
                f"with equity {total_equity:.2f} > {CapitalUtilizationEngine.FORCE_REBALANCE_MIN_EQUITY}"
            )
            self._capital_utilization["status"] = "force_rebalance"
            await self._alert(
                "utilization_force_rebalance",
                f"资本效率过低触发强制再平衡：效率 {report.capital_efficiency:.4f}，权益 {total_equity:.2f}",
                "warning",
            )
        elif tier == UtilizationTier.CRITICAL_HIGH:
            logger.warning(f"Critical high capital utilization: {utilization_rate:.1%} > 98%")
            self._capital_utilization["status"] = "high"
            await self._trigger_utilization_alert("high", utilization_rate)
        elif tier == UtilizationTier.HIGH:
            logger.warning(f"High capital utilization: {utilization_rate:.1%} > 95%")
            self._capital_utilization["status"] = "high"
            await self._trigger_utilization_alert("high", utilization_rate)
        elif tier in (UtilizationTier.CRITICAL_LOW, UtilizationTier.LOW):
            if is_warmup:
                logger.info(f"Capital utilization low ({utilization_rate:.1%}) - system warming up ({elapsed_minutes:.0f}/{self._warmup_minutes} min), building positions")
                self._capital_utilization["status"] = "warming_up"
            elif at_capacity:
                # r172：目标按并发×单笔帽钳制；达到可达上限就不是“资金闲置”，
                # 不再按不可达的 33–36% 目标发 low 告警。
                logger.info(
                    f"Capital utilization reached cap-aware target: {utilization_rate:.1%} "
                    f">= 90% of {capacity_target:.1%}; no low-utilization alert"
                )
                self._capital_utilization["status"] = "at_capacity"
            else:
                logger.warning(f"Low capital utilization: {utilization_rate:.1%} (dynamic target: {report.dynamic_target:.0%})")
                self._capital_utilization["status"] = "low"
                await self._trigger_utilization_alert("low", utilization_rate)
        else:
            self._capital_utilization["status"] = "at_capacity" if at_capacity else "normal"

        # ── EquityMonitor 自适应参数注入 ──
        if self._equity_monitor is not None:
            eq_params = self._equity_monitor.get_adaptive_params()
            self._capital_utilization["equity_mode"] = eq_params.get("mode", "normal")
            self._capital_utilization["equity_position_multiplier"] = eq_params.get("position_multiplier", 1.0)
            self._capital_utilization["equity_signal_quality_offset"] = eq_params.get("signal_quality_offset", 0.0)
            self._capital_utilization["equity_risk_budget_ratio"] = eq_params.get("risk_budget_ratio", 1.0)
            self._capital_utilization["equity_account_tier"] = eq_params.get("account_tier", "nano")
            # 紧急模式：禁止开新仓
            if not self._equity_monitor.is_new_position_allowed():
                logger.warning("EquityMonitor EMERGENCY mode: blocking new positions")
                self._capital_utilization["status"] = "emergency_blocked"

    def _persist_utilization_state_if_decisions_changed(self):
        """#252：只在「自上次落盘后又评估过阈值放松」时补一次写盘。

        每 30 s 无条件重写是纯 IO 争用（实盘链跑在 BELOW_NORMAL，见 #52/#141），
        而 evaluated 计数器恰好就是「本轮新增了需要落盘的决策」的判据。
        """
        try:
            stats = self._signal_threshold_adaptation_stats_snapshot()
            evaluated = int(stats.get("evaluated") or 0)
        except Exception as e:
            logger.warning(f"[UTILIZATION-STATE] 决策计数读取失败，改为直接落盘: {e}")
            self._persist_utilization_state()
            return
        if evaluated != int(getattr(self, "_utilization_state_decision_watermark", 0) or 0):
            self._persist_utilization_state()

    def _sizing_config_summary(self) -> Dict[str, Any]:
        """#284：把「Kelly regime 放大到底开没开」从进程内存搬到磁盘可读处。

        `core/adaptive_position_sizer.py::get_config_summary()` 在生产里 **0 个消费方**
        （与 #258 完全同形），所以第70轮 #267 那句「默认禁用放大」在看板上读不出来，
        只能读代码证明。本方法只读、不参与任何下单量计算，并把「读不到」拆成三种
        互不折叠的形状，而不是统一返回一个假的 False：

        * `sizer_not_wired` —— `set_adaptive_position_sizer()` 没被调用（引擎装配顺序）
        * `summary_error`   —— 取摘要抛异常（契约/键名变了）
        * `ok`              —— 真读到了实例上生效的 `regime_amplify_allowed`
        """
        moment = datetime.now().isoformat(timespec="seconds")
        from kernel.unified_layer import writer_identity

        base = {"collected_at": moment, "writer": writer_identity()}
        sizer = getattr(self, "_adaptive_position_sizer", None)
        getter = getattr(sizer, "get_config_summary", None)
        if not callable(getter):
            return {**base, "shape": "sizer_not_wired", "regime_amplify_allowed": None}
        try:
            summary = getter()
        except Exception as exc:  # noqa: BLE001 - 取证口不得把利用率落盘带崩
            return {
                **base, "shape": "summary_error", "regime_amplify_allowed": None,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if not isinstance(summary, dict):
            return {
                **base, "shape": "summary_not_dict", "regime_amplify_allowed": None,
                "error": f"get_config_summary 返回 {type(summary).__name__}",
            }
        kelly = summary.get("kelly") if isinstance(summary.get("kelly"), dict) else {}
        return {
            **base, "shape": "ok",
            # #267 的生效口径：False ⇒ regime 乘数被钳在 unknown 基线之下，只可能缩小 Kelly
            "regime_amplify_allowed": kelly.get("regime_amplify_allowed"),
            "kelly_unknown_baseline": kelly.get("regime_multiplier_baseline_unknown"),
            "regime_multipliers": kelly.get("regime_multipliers"),
            "max_kelly_fraction": kelly.get("max_kelly_fraction"),
            "risk_fraction": {
                "default": summary.get("default_risk_fraction"),
                "min": summary.get("min_risk_fraction"),
                "max": summary.get("max_risk_fraction"),
                "min_notional_usd": summary.get("min_notional_usd"),
            },
        }

    def _persist_utilization_state(self):
        """将资金利用率状态持久化到 data/capital_utilization_state.json"""
        try:
            threshold_decisions = self._signal_threshold_adaptation_snapshot()
            threshold_stats = self._signal_threshold_adaptation_stats_snapshot()
            state = {
                "utilization_rate": self._capital_utilization.get("utilization_rate", 0),
                "total_used": self._capital_utilization.get("total_used", 0),
                "total_available": self._capital_utilization.get("total_available", 0),
                "total_equity": self._capital_utilization.get("total_equity", 0),
                "target_utilization": self._capital_utilization.get("target_utilization", self._target_utilization),
                "status": self._capital_utilization.get("status", "normal"),
                "reset_at": self._capital_utilization.get("reset_at"),
                "reset_source": self._capital_utilization.get("reset_source"),
                "position_boost": getattr(self, "_idle_cash_position_boost", 1.0),
                "timestamp": self._capital_utilization.get("timestamp", datetime.now().isoformat()),
                "by_strategy": self._capital_utilization.get("by_strategy", {}),
                "equity_mode": self._capital_utilization.get("equity_mode", "normal"),
                "equity_position_multiplier": self._capital_utilization.get("equity_position_multiplier", 1.0),
                "equity_account_tier": self._capital_utilization.get("equity_account_tier", "nano"),
                # 企业级引擎新增字段
                "utilization_tier": self._capital_utilization.get("utilization_tier", "unknown"),
                "recommended_action": self._capital_utilization.get("recommended_action", "none"),
                "capital_efficiency": self._capital_utilization.get("capital_efficiency", 0.0),
                "capital_efficiency_valid": self._capital_utilization.get("capital_efficiency_valid", False),
                "strategy_used_margin": self._capital_utilization.get("strategy_used_margin", 0.0),
                "framework_external_margin": self._capital_utilization.get("framework_external_margin", 0.0),
                "margin_reconciliation_delta": self._capital_utilization.get("margin_reconciliation_delta", 0.0),
                "margin_reconciliation_ok": self._capital_utilization.get("margin_reconciliation_ok"),
                "utilization_trend": self._capital_utilization.get("utilization_trend", 0.0),
                "utilization_volatility": self._capital_utilization.get("utilization_volatility", 0.0),
                "volatility_regime": self._capital_utilization.get("volatility_regime", "normal"),
                "session": self._capital_utilization.get("session", "unknown"),
                "strategy_targets": self._capital_utilization.get("strategy_targets", {}),
                # r172：帽约束感知 + 双口径（名义为主、保证金为辅）
                "capacity_target": self._capital_utilization.get("capacity_target"),
                "uncapped_target": self._capital_utilization.get("uncapped_target"),
                "max_deployable_notional": self._capital_utilization.get("max_deployable_notional", 0.0),
                "per_order_notional_cap": self._capital_utilization.get("per_order_notional_cap", 0.0),
                "deployed_notional": self._capital_utilization.get("deployed_notional", 0.0),
                "deployed_notional_ratio": self._capital_utilization.get("deployed_notional_ratio", 0.0),
                "strategy_margin_ratio": self._capital_utilization.get("strategy_margin_ratio", 0.0),
                "capacity_notional_target": self._capital_utilization.get("capacity_notional_target", 0.0),
                "used_margin_ratio": self._capital_utilization.get("used_margin_ratio", 0.0),
                "target_basis": self._capital_utilization.get("target_basis", "legacy"),
                "strategy_pending_margin": self._capital_utilization.get("strategy_pending_margin", 0.0),
                "external_pending_margin": self._capital_utilization.get("external_pending_margin", 0.0),
                "strategy_notional": self._capital_utilization.get("strategy_notional", 0.0),
                # #252：读跨周期不被重建抹掉的容器（老口径 signal_threshold_adaptation 语义不变），
                # 并附累计计数，让「24318 条拒绝」这类量级在快照里可见而不只在日志里。
                "signal_threshold_adaptation": threshold_decisions,
                "signal_threshold_adaptation_stats": threshold_stats,
                # #284：仓位参数生效口径随快照一起可读——审计端点只读这份文件即可回答
                # 「regime 放大开没开」，不必再靠读代码或扫日志。
                "sizing_config": self._sizing_config_summary(),
            }
            state_path = os.path.join("data", "capital_utilization_state.json")
            # #89/#122/#251 同一课：裸 open(...,"w") 会把上一份快照先截断，
            # 写中途失败＝整份状态丢史；改走带 WinError 5 有界重试的原子写。
            if atomic_write_json(state_path, state, indent=1):
                self._utilization_state_decision_watermark = int(
                    threshold_stats.get("evaluated") or 0
                )
            else:
                logger.warning(f"[UTILIZATION-STATE] 快照落盘失败: {state_path}")
        except Exception as e:
            logger.warning(f"Persist utilization state error: {type(e).__name__}: {e}")

    def _detect_existing_positions_for_warmup(self):
        """P28: 检测已有持仓，自动缩短预热期
        如果系统中已有持仓记录（如重启后恢复），预热期从30分钟缩短到10分钟
        """
        try:
            # 检查是否有持仓状态文件
            state_path = os.path.join("data", "capital_utilization_state.json")
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    state = json.load(f)
                total_used = state.get("total_used", 0)
                if total_used > 0:
                    self._warmup_minutes = self._warmup_minutes_with_positions
                    logger.info(
                        f"P28: Existing positions detected (used={total_used:.2f} USDT), "
                        f"warmup shortened to {self._warmup_minutes} min"
                    )
        except Exception as e:
            logger.debug(f"P28: Warmup detection error: {e}")

    async def _optimize_idle_cash_allocation(self):
        """优化空闲资金分配：企业级引擎驱动（强化版）
        1. 调整策略分配比例（向表现好的策略倾斜）
        2. 应用引擎的信号质量阈值放松量（连续函数，可正可负）
        3. 应用引擎的仓位乘数（连续函数，已在上游 _check_capital_utilization 更新）
        """
        if not self._idle_cash_allocation_enabled:
            return

        try:
            if self._capital_utilization.get("margin_reconciliation_ok") is False:
                # Defend against stale reports or alternate call ordering. The
                # account/ledger mismatch must be resolved before increasing
                # allocations, relaxing thresholds, or boosting position size.
                self._latest_utilization_report = None
                self._reset_idle_cash_optimizations()
                return

            utilization = self._capital_utilization.get("utilization_rate", 0)
            status = self._capital_utilization.get("status", "normal")
            report = self._latest_utilization_report

            # 目标利用率：优先使用引擎动态目标
            target = report.dynamic_target if report else self._target_utilization

            # 预热期内允许阈值放松和仓位放大，但不调整策略分配比例
            if status == "warming_up":
                if report is not None:
                    self._apply_engine_signal_relaxation(report.signal_relaxation)
                else:
                    severity = self._calculate_idle_severity(utilization)
                    if severity > 0:
                        self._apply_signal_threshold_relaxation(severity)
                        self._apply_position_size_boost(severity, utilization)
                return

            if utilization >= target:
                # 利用率达到动态目标，恢复默认参数
                if report is not None:
                    self._apply_engine_signal_relaxation(report.signal_relaxation)
                else:
                    self._reset_idle_cash_optimizations()
                return

            idle_ratio = 1.0 - utilization
            if idle_ratio < 0.1:
                return

            # === 1. 调整策略分配比例 ===
            target_increase = (target - utilization) * 0.5
            if target_increase > 0:
                strategy_performances = self._get_strategy_performances()

                allocation_adjustments = {}
                remaining_increase = target_increase

                for strategy in self._idle_cash_strategy_priority:
                    if remaining_increase <= 0:
                        break

                    # 闲置资金只投向「能开单」的策略，跳过退出/暂停/重黑名单策略
                    if self._strategy_deployability(strategy) < self._idle_cash_min_deployability:
                        continue

                    perf = strategy_performances.get(strategy, {})
                    win_rate = perf.get("win_rate", 0.5)
                    current_alloc = self._dynamic_allocations.get(strategy, 0)

                    if win_rate >= 0.5 or perf.get("total_trades", 0) < 3:
                        adjustment = min(remaining_increase, current_alloc * self._utilization_adjustment_factor)
                        if adjustment > 0.001:
                            allocation_adjustments[strategy] = adjustment
                            remaining_increase -= adjustment

                for strategy, adjustment in allocation_adjustments.items():
                    old_alloc = self._dynamic_allocations.get(strategy, 0)
                    new_alloc = old_alloc + adjustment
                    total_alloc = sum(self._dynamic_allocations.values())

                    if total_alloc + adjustment <= 1.0:
                        self._dynamic_allocations[strategy] = new_alloc
                        logger.info(f"Idle cash allocation: {strategy} {old_alloc:.1%} -> {new_alloc:.1%} (+{adjustment:.1%})")

                self._allocation_history.append({
                    "timestamp": datetime.now().isoformat(),
                    "reason": "idle_cash_optimization",
                    "allocations": dict(self._dynamic_allocations)
                })
                persist = getattr(self, "_persist_dynamic_allocations", None)
                if callable(persist):
                    persist()

            # === 2. 应用信号质量阈值放松（引擎优先）===
            # === 3. 仓位乘数已在 _check_capital_utilization 由引擎更新 ===
            if report is not None:
                self._apply_engine_signal_relaxation(report.signal_relaxation)
                logger.info(
                    f"Engine idle cash optimization: utilization={utilization:.1%}, "
                    f"target={target:.0%}, action={report.recommended_action.value}, "
                    f"boost={report.position_boost:.2f}, relax={report.signal_relaxation:+.3f}"
                )
            else:
                severity = self._calculate_idle_severity(utilization)
                if severity > 0:
                    self._apply_signal_threshold_relaxation(severity)
                    self._apply_position_size_boost(severity, utilization)
                    logger.info(f"Idle cash optimization: utilization={utilization:.1%}, severity={severity:.2f}, "
                               f"adjusting allocations + relaxing thresholds + boosting position size")

        except Exception as e:
            logger.error(f"Error optimizing idle cash allocation: {e}")

    def _calculate_idle_severity(self, utilization: float) -> float:
        """计算空闲资金严重程度：0.0-1.0，越高越严重"""
        if utilization >= self._target_utilization:
            return 0.0
        if utilization >= self._min_utilization:
            # 介于最低利用率和目标之间，轻微调整
            return 0.3
        if utilization >= 0.1:
            return 0.6
        if utilization > 0:
            return 0.8
        return 1.0
