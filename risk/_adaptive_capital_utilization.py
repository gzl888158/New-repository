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


class AdaptiveCapitalUtilizationMixin:

    # ===================== 资金利用率优化 =====================

    async def _capital_utilization_loop(self):
        """资金利用率监控循环"""
        # 记录上次处理的重置信号时间戳，避免重复处理
        self._last_reset_signal_ts: float = 0.0
        while True:
            try:
                # 检测重置信号文件（由 dashboard_api 写入）
                await self._check_reset_signal()
                await self._check_capital_utilization()
                await self._optimize_idle_cash_allocation()
                await self._sync_dynamic_allocator()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Capital utilization check error: {e}")
            await asyncio.sleep(self._utilization_check_interval)

    async def _check_reset_signal(self):
        """检测资金利用率重置信号文件"""
        try:
            reset_path = os.path.join("data", "capital_utilization_reset.json")
            if not os.path.exists(reset_path):
                return
            with open(reset_path, "r", encoding="utf-8") as f:
                signal = json.load(f)
            signal_ts = float(signal.get("timestamp", 0) or 0)
            # 仅处理比上次更新的信号
            if signal_ts <= self._last_reset_signal_ts:
                return
            self._last_reset_signal_ts = signal_ts
            source = signal.get("source", "unknown")
            logger.info(f"Capital utilization reset signal received (source={source}, ts={signal_ts})")
            self.reset_capital_utilization(source=source)
            # 处理完成后删除信号文件
            try:
                os.remove(reset_path)
            except OSError:
                pass
        except Exception as e:
            logger.debug(f"Reset signal check error: {e}")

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

            utilization_rate = used_margin / total_equity if total_equity > 0 else 0

            (strategy_usage, strategy_used_margin,
             margin_reconciliation_delta,
             margin_reconciliation_ok) = self._compute_strategy_margin_usage(used_margin)

            self._capital_utilization = {
                "total_used": used_margin,
                "total_available": available,
                "total_equity": total_equity,
                "utilization_rate": utilization_rate,
                "target_utilization": self._target_utilization,
                "by_strategy": strategy_usage,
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
                    "strategy ledger={}, delta={}; skipping offensive optimization",
                    used_margin,
                    strategy_used_margin,
                    margin_reconciliation_delta,
                )
                self._persist_utilization_state()
                return

            report = self._run_utilization_engine_analysis(
                total_equity, used_margin, available, strategy_usage,
                strategy_used_margin, margin_reconciliation_delta,
                margin_reconciliation_ok, utilization_rate,
            )

            await self._apply_utilization_status(report, utilization_rate, total_equity)

            # 持久化状态到文件，供 dashboard_api 和客户端读取
            self._persist_utilization_state()

        except Exception as e:
            logger.error(f"Error checking capital utilization: {e}")

    def _fetch_account_margin_snapshot(self):
        """优先从OKX获取实时账户数据，回退到account_manager。
        返回 (total_equity, used_margin, available)。"""
        total_equity = 0.0
        used_margin = 0.0
        available = 0.0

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

        # 回退到account_manager获取已用保证金
        if used_margin <= 0 and self.account_manager:
            summary = self.account_manager.get_account_summary()
            used_margin = float(summary.get("total_margin_used", 0) or 0)
            if total_equity <= 0:
                total_equity = float(summary.get("total_capital", 0) or 0)
            if available <= 0:
                available = total_equity - used_margin

        return total_equity, used_margin, available

    def _compute_strategy_margin_usage(self, used_margin: float):
        """按策略汇总持仓保证金占用，并与账户级 used_margin 对账。
        返回 (strategy_usage, strategy_used_margin, delta, reconciliation_ok)。"""
        strategy_usage = {}
        positions = self.sqlite_storage.get_trade_records_by_status("open")
        managed_position_keys = {
            type(self)._position_record_key(pos)
            for pos in positions
            if type(self)._is_managed_position_record(pos)
        }
        for pos in positions:
            _ph = type(self)._is_placeholder_position_record(pos)
            if _ph and type(self)._position_record_key(pos) in managed_position_keys:
                continue
            if not pos.get("filled_price"):
                continue
            strategy = pos.get("strategy_name") or pos.get("strategy") or "unknown"
            margin = pos.get("margin", 0)
            strategy_usage[strategy] = strategy_usage.get(strategy, 0) + margin
        strategy_used_margin = sum(strategy_usage.values())
        margin_reconciliation_delta = strategy_used_margin - used_margin
        reconciliation_tolerance = max(1.0, abs(used_margin) * 0.05, abs(strategy_used_margin) * 0.05)
        margin_reconciliation_ok = abs(margin_reconciliation_delta) <= reconciliation_tolerance
        return (strategy_usage, strategy_used_margin, margin_reconciliation_delta, margin_reconciliation_ok)

    def _run_utilization_engine_analysis(
        self, total_equity, used_margin, available, strategy_usage,
        strategy_used_margin, margin_reconciliation_delta,
        margin_reconciliation_ok, utilization_rate,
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
        # 用引擎建议覆盖 position_boost，并施加 risk_budget 封顶
        self._idle_cash_position_boost = self._cap_position_boost_by_risk_budget(report.position_boost)
        self._capital_utilization["position_boost"] = self._idle_cash_position_boost

        # 接通 allocation_shift → 动态分配
        self._apply_allocation_shift(report.allocation_shift)

        logger.info(
            f"Capital utilization: {utilization_rate:.1%} (target: {report.dynamic_target:.0%}, "
            f"tier: {report.utilization_tier.value}, action: {report.recommended_action.value}, "
            f"vol: {report.volatility_regime}, session: {report.session}, equity: {total_equity:.2f}, used: {used_margin:.2f})"
        )
        return report

    async def _apply_utilization_status(self, report, utilization_rate, total_equity):
        """状态判断（基于引擎报告，迟滞防振荡）+ EquityMonitor 自适应参数注入。"""
        elapsed_minutes = (datetime.now() - self._start_time).total_seconds() / 60
        is_warmup = elapsed_minutes < self._warmup_minutes

        action = report.recommended_action
        tier = report.utilization_tier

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
            else:
                logger.warning(f"Low capital utilization: {utilization_rate:.1%} (dynamic target: {report.dynamic_target:.0%})")
                self._capital_utilization["status"] = "low"
                await self._trigger_utilization_alert("low", utilization_rate)
        else:
            self._capital_utilization["status"] = "normal"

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

    def _persist_utilization_state(self):
        """将资金利用率状态持久化到 data/capital_utilization_state.json"""
        try:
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
                "margin_reconciliation_delta": self._capital_utilization.get("margin_reconciliation_delta", 0.0),
                "margin_reconciliation_ok": self._capital_utilization.get("margin_reconciliation_ok"),
                "utilization_trend": self._capital_utilization.get("utilization_trend", 0.0),
                "utilization_volatility": self._capital_utilization.get("utilization_volatility", 0.0),
                "volatility_regime": self._capital_utilization.get("volatility_regime", "normal"),
                "session": self._capital_utilization.get("session", "unknown"),
                "strategy_targets": self._capital_utilization.get("strategy_targets", {}),
                "signal_threshold_adaptation": self._capital_utilization.get(
                    "signal_threshold_adaptation", {}
                ),
            }
            state_path = os.path.join("data", "capital_utilization_state.json")
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
        except Exception as e:
            logger.debug(f"Persist utilization state error: {e}")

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
