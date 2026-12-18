"""
AgentSignalAuditMixin（从 core/intelligent_agent.py 提取）
仅依赖 self.* 状态（主类 __init__ 初始化），不单独实例化。
"""
import time
from datetime import datetime
from typing import Any, Dict, Optional
from loguru import logger
from core._agent_shared import (
    AgentDecision,
    DecisionLevel,
    MarketRegime,
    _safe_float,
)


class AgentSignalAuditMixin:

    def audit_signal(
        self,
        symbol: str,
        strategy_name: str,
        signal_type: str,
        direction: str,
        price: float,
        quantity: float,
        confidence: float,
        is_close: bool = False,
        regime_trend_allowance: str = "",
    ) -> AgentDecision:
        """审核交易信号，多维度判断是否应该执行

        r115: regime_trend_allowance 为 r112/r113 签字政策盖在信号上的豁免戳
        （HIGH_RISK regime 名）；仅在紧急 regime 下对趋势类解除 deep3 硬拒，
        其余维度照常审核。无戳调用方保持原 fail-closed 行为。

        Returns:
            AgentDecision with action: approve/reject/reduce/delay
        """
        decision_id = f"audit_{int(time.time()*1000)}_{symbol}"
        trend_emergency_allowance = self._trend_emergency_allowance(regime_trend_allowance)

        # deep2: 持续刷新策略权重——原冷启动只在首次触发，之后 regime 变化时 per-symbol 状态永不更新，
        # 导致资金分配基于过期 regime。改为每次 audit_signal 都调（内部 300s 冷却节流，紧急 regime 绕过）。
        try:
            self._select_active_strategies(symbol)
        except Exception as e:
            logger.debug(f"audit_signal strategy refresh failed for {symbol}: {e}")

        # P12: 自动健康检查
        self._maybe_health_check()

        # 企业级：统一多层前置过滤链优先（注入后收敛各维度 + 短路 + 可解释报告），
        # 框架异常时回退到下方手写串行维度，保证下单链路不因框架故障中断。
        if self._signal_pre_filter_chain is not None:
            try:
                return self._audit_via_chain(
                    decision_id, symbol, strategy_name, signal_type,
                    direction, price, quantity, confidence, is_close,
                    trend_emergency_allowance=trend_emergency_allowance,
                )
            except Exception as e:
                logger.warning(f"SignalPreFilterChain failed, falling back to legacy audit_signal: {e}")

        # 维度1 自适应阈值与维度2 regime 在编排器计算，下传各维度辅助
        adaptive_threshold = self._get_adaptive_confidence_threshold(strategy_name)
        regime = self.get_market_regime(symbol)

        decision = self._audit_dim_blacklist(decision_id, symbol, strategy_name, confidence)
        if decision is not None:
            return decision
        decision = self._audit_dim_strategy_pause(decision_id, symbol, strategy_name, confidence, is_close)
        if decision is not None:
            return decision
        decision = self._audit_dim_confidence(decision_id, symbol, strategy_name, confidence, adaptive_threshold)
        if decision is not None:
            return decision
        decision = self._audit_dim_regime_active(
            decision_id, symbol, strategy_name, direction, confidence, is_close, regime,
            trend_emergency_allowance=trend_emergency_allowance,
        )
        if decision is not None:
            return decision
        decision = self._audit_dim_trend_alignment(decision_id, symbol, strategy_name, direction, quantity, confidence, is_close)
        if decision is not None:
            return decision
        decision = self._audit_dim_performance(decision_id, symbol, strategy_name, confidence, is_close)
        if decision is not None:
            return decision
        decision = self._audit_dim_frequency(decision_id, symbol, strategy_name, confidence, is_close)
        if decision is not None:
            return decision
        decision = self._audit_dim_hour_risk(decision_id, symbol, strategy_name, quantity, confidence, is_close, adaptive_threshold)
        if decision is not None:
            return decision
        decision = self._audit_dim_volatility(decision_id, symbol, strategy_name, quantity, confidence, is_close, regime)
        if decision is not None:
            return decision
        decision = self._audit_dim_min_profit(decision_id, symbol, strategy_name, direction, price, quantity, confidence, is_close)
        if decision is not None:
            return decision
        decision = self._audit_dim_wear_type(decision_id, symbol, strategy_name, price, quantity, confidence, is_close)
        if decision is not None:
            return decision
        decision = self._audit_dim_mtf(decision_id, symbol, strategy_name, signal_type, direction, price, confidence, is_close)
        if decision is not None:
            return decision

        # 通过审核
        decision = AgentDecision(
            decision_id=decision_id,
            timestamp=datetime.now(),
            level=DecisionLevel.STRATEGY,
            action="approve",
            reason="审核通过",
            confidence=confidence,
            source="audit_pass",
        )
        if is_close:
            self._attach_emergency_close_advisory(decision, symbol)  # debt3: 不阻断，仅附加 WARNING 建议
        self._record_decision(decision, symbol, strategy_name, confidence)
        return decision

    def _audit_dim_blacklist(self, decision_id, symbol, strategy_name, confidence) -> Optional[AgentDecision]:
        # P11-1: 维度0 - 币种×策略黑名单检查（最高优先级）
        # 先查复合键 symbol|strategy，再查全局 symbol 键（兼容旧格式与全局拉黑）
        for key in (self._make_blacklist_key(symbol, strategy_name), symbol):
            if key not in self._symbol_blacklist:
                continue
            blacklist_info = self._symbol_blacklist[key]
            if blacklist_info["until"] > datetime.now():
                _bl_symbol, _bl_strategy = self._parse_blacklist_key(key)
                strategy_label = _bl_strategy or "全局"
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.SYMBOL,
                    action="reject",
                    reason=f"Symbol {symbol}（策略 {strategy_label}）在黑名单中: {blacklist_info['reason']}，解禁时间 {blacklist_info['until'].strftime('%H:%M')}",
                    confidence=0.95,
                    source="audit_blacklist",
                    details={"blacklist_info": blacklist_info, "strategy": _bl_strategy},
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
            else:
                # 黑名单已过期，自动清除
                del self._symbol_blacklist[key]
                logger.info(f"P11-1: {key} blacklist expired, auto-cleared")
                self._deferred_save_state()
        return None

    def _audit_dim_strategy_pause(self, decision_id, symbol, strategy_name, confidence, is_close) -> Optional[AgentDecision]:
        # P11-2: 维度0.5 - 策略自动暂停检查
        if strategy_name in self._strategy_pause:
            pause_info = self._strategy_pause[strategy_name]
            if pause_info["until"] > datetime.now() and not is_close:
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.STRATEGY,
                    action="reject",
                    reason=f"策略 {strategy_name} 已暂停: {pause_info['reason']}，恢复时间 {pause_info['until'].strftime('%H:%M')}",
                    confidence=0.9,
                    source="audit_strategy_pause",
                    details={"pause_info": pause_info},
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
            elif pause_info["until"] <= datetime.now():
                del self._strategy_pause[strategy_name]
                logger.info(f"P11-2: {strategy_name} auto-pause expired, strategy resumed")
                self._deferred_save_state()
        return None

    def _audit_dim_confidence(self, decision_id, symbol, strategy_name, confidence, adaptive_threshold) -> Optional[AgentDecision]:
        # 维度1: 置信度检查（自适应阈值）
        if confidence < adaptive_threshold:
            decision = AgentDecision(
                decision_id=decision_id,
                timestamp=datetime.now(),
                level=DecisionLevel.STRATEGY,
                action="reject",
                reason=f"信号置信度过低: {confidence:.2f} < {adaptive_threshold:.2f} (adaptive)",
                confidence=confidence,
                source="audit_confidence",
                details={"adaptive_threshold": adaptive_threshold},
            )
            self._record_decision(decision, symbol, strategy_name, confidence)
            return decision
        return None

    def _audit_dim_regime_active(self, decision_id, symbol, strategy_name, direction, confidence, is_close, regime,
                                 trend_emergency_allowance: bool = False) -> Optional[AgentDecision]:
        # 维度2: 市场状态适配
        if not is_close:
            regime_ok, regime_reason = self._check_regime_compatibility(
                strategy_name, regime, direction, symbol,
                trend_emergency_allowance=trend_emergency_allowance,
                signal_confidence=confidence,
            )
            if not regime_ok:
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.SYMBOL,
                    action="reject",
                    reason=regime_reason,
                    confidence=0.7,
                    source="audit_regime",
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision

            # deep5b: per-symbol 激活门控——恢复窗口拦截 trend 信号
            active_ok, active_reason = self._check_per_symbol_active(symbol, strategy_name)
            if not active_ok:
                self._record_decision(AgentDecision(
                    decision_id=decision_id, timestamp=datetime.now(),
                    level=DecisionLevel.SYMBOL, action="reject",
                    reason=active_reason, confidence=0.7,
                    source="audit_strategy_active",
                ), symbol, strategy_name, confidence)
                return decision
        return None

    def _audit_dim_trend_alignment(self, decision_id, symbol, strategy_name, direction, quantity, confidence, is_close) -> Optional[AgentDecision]:
        # 维度2.5: 趋势方向一致性（regime 方向 + 整体 strength 交叉验证）
        # 中等强度逆势软降仓而非硬拒；deep4: scalping 跳过（快进快出不依赖方向）。
        if not is_close and direction in ("long", "short") and not self._is_scalping_strategy(strategy_name):
            fused = self._get_fused_regime_data(symbol)
            if fused is not None:
                regime_str = fused["regime_str"]
                strength = fused["strength"]
                opposing = (
                    (regime_str == "trend_bearish" and direction == "long")
                    or (regime_str == "trend_bullish" and direction == "short")
                )
                if opposing and strength > 0.35:
                    reduced_qty = quantity * 0.6
                    decision = AgentDecision(
                        decision_id=decision_id,
                        timestamp=datetime.now(),
                        level=DecisionLevel.SYMBOL,
                        action="reduce",
                        reason=f"趋势方向与信号相反 (regime={regime_str}, strength={strength:.2f}, direction={direction})，仓位降至60%: {reduced_qty:.4f}",
                        confidence=0.7,
                        source="audit_trend_alignment",
                        details={"reduced_quantity": reduced_qty, "regime": regime_str, "strength": strength},
                    )
                    self._record_decision(decision, symbol, strategy_name, confidence)
                    return decision
        return None

    def _audit_dim_performance(self, decision_id, symbol, strategy_name, confidence, is_close) -> Optional[AgentDecision]:
        # 维度3: 策略表现检查 - P20动态阈值
        perf = self._strategy_performance.get(strategy_name, {})
        consecutive_losses = perf.get("consecutive_losses", 0)
        dynamic_threshold = self._get_dynamic_consecutive_loss_threshold(strategy_name)
        if consecutive_losses >= dynamic_threshold and not is_close:
            decision = AgentDecision(
                decision_id=decision_id,
                timestamp=datetime.now(),
                level=DecisionLevel.STRATEGY,
                action="delay",
                reason=f"策略连续亏损 {consecutive_losses} 次(阈值={dynamic_threshold})，暂停开仓",
                confidence=0.8,
                source="audit_performance",
                details={"consecutive_losses": consecutive_losses, "dynamic_threshold": dynamic_threshold},
            )
            self._record_decision(decision, symbol, strategy_name, confidence)
            return decision
        # P20: 中间预警阈值 = 动态阈值的60%，不低于3
        early_warning = max(3, int(dynamic_threshold * 0.6))
        if consecutive_losses >= early_warning and not is_close:
            logger.warning(f"P20 early warning: {strategy_name} consecutive_losses={consecutive_losses} (threshold={dynamic_threshold}, early_warning={early_warning}), monitoring but not blocking")
        return None

    def _audit_dim_frequency(self, decision_id, symbol, strategy_name, confidence, is_close) -> Optional[AgentDecision]:
        # 维度4: 交易频率检查
        symbol_perf = self._symbol_performance.get(symbol, {})
        recent_trades = symbol_perf.get("trades_last_hour", 0)
        if recent_trades > 10 and not is_close:
            decision = AgentDecision(
                decision_id=decision_id,
                timestamp=datetime.now(),
                level=DecisionLevel.SYMBOL,
                action="delay",
                reason=f"{symbol} 1小时内交易 {recent_trades} 次，频率过高",
                confidence=0.65,
                source="audit_frequency",
            )
            self._record_decision(decision, symbol, strategy_name, confidence)
            return decision
        return None

    def _audit_dim_hour_risk(self, decision_id, symbol, strategy_name, quantity, confidence, is_close, adaptive_threshold) -> Optional[AgentDecision]:
        # P11-3: 维度5 - 时段风险调整
        if not is_close:
            hour_risk = self._get_hour_risk_level()
            if hour_risk == "high":
                reduced_qty = quantity * 0.4
                # 量纲对齐：高风险时段门槛 = 正常自适应阈值 + 0.1，硬地板 0.50。
                # 旧 0.60 地板与 IDE 0.43 全局阈值量纲错配（价差 +17pp），且因
                # adaptive_threshold 封顶 0.50，max(0.60, 0.6) 恒为 0.60，使
                # 「+0.1 时段溢价」完全失效。恢复「正常门槛+0.1」的时段溢价，
                # 地板降至与 mean_reversion 归一化「刚过线=0.5」一致，防止误杀。
                risk_confidence = max(adaptive_threshold + 0.1, 0.50)
                if confidence < risk_confidence:
                    decision = AgentDecision(
                        decision_id=decision_id,
                        timestamp=datetime.now(),
                        level=DecisionLevel.GLOBAL,
                        action="reject",
                        reason=f"高风险时段({datetime.now().hour}时)，置信度{confidence:.2f}<{risk_confidence:.2f}",
                        confidence=0.85,
                        source="audit_hour_risk",
                    )
                    self._record_decision(decision, symbol, strategy_name, confidence)
                    return decision
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.GLOBAL,
                    action="reduce",
                    reason=f"高风险时段({datetime.now().hour}时)，仓位降至40%: {reduced_qty:.4f}",
                    confidence=0.8,
                    source="audit_hour_risk",
                    details={"reduced_quantity": reduced_qty, "risk_level": "high"},
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
            elif hour_risk == "medium":
                reduced_qty = quantity * 0.7
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.GLOBAL,
                    action="reduce",
                    reason=f"中风险时段({datetime.now().hour}时)，仓位降至70%: {reduced_qty:.4f}",
                    confidence=0.7,
                    source="audit_hour_risk",
                    details={"reduced_quantity": reduced_qty, "risk_level": "medium"},
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
        return None

    def _audit_dim_volatility(self, decision_id, symbol, strategy_name, quantity, confidence, is_close, regime) -> Optional[AgentDecision]:
        # 维度6: 高波动市场减少仓位；deep4: scalping 跳过（快进快出降仓反损手续费）。
        if regime == MarketRegime.HIGH_VOLATILITY and not is_close and not self._is_scalping_strategy(strategy_name):
            reduced_qty = quantity * 0.5
            decision = AgentDecision(
                decision_id=decision_id,
                timestamp=datetime.now(),
                level=DecisionLevel.SYMBOL,
                action="reduce",
                reason=f"高波动市场，建议减少仓位至 {reduced_qty:.4f}",
                confidence=0.75,
                source="audit_volatility",
                details={"reduced_quantity": reduced_qty},
            )
            self._record_decision(decision, symbol, strategy_name, confidence)
            return decision
        return None

    def _audit_dim_min_profit(self, decision_id, symbol, strategy_name, direction, price, quantity, confidence, is_close) -> Optional[AgentDecision]:
        # P30: 维度7 - 最低盈利阈值检查（防止手续费蚕食利润）
        if not is_close and price > 0 and quantity > 0:
            min_profit = self._check_minimum_profit_threshold(
                symbol, strategy_name, price, quantity, direction
            )
            if not min_profit:
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.SYMBOL,
                    action="reject",
                    reason=f"预期利润不足以覆盖手续费，拒绝交易以保护资金",
                    confidence=0.85,
                    source="audit_min_profit",
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
        return None

    def _audit_dim_wear_type(self, decision_id, symbol, strategy_name, price, quantity, confidence, is_close) -> Optional[AgentDecision]:
        # P32: 维度8 - 磨损型交易检测(WTI)
        # 数据分析：62.1%交易在-0.01~0 USDT区间，持续磨损资金
        if not is_close and price > 0 and quantity > 0:
            is_wear_type, wear_reason = self._check_wear_type_trade(
                symbol, strategy_name, price, quantity
            )
            if is_wear_type:
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.SYMBOL,
                    action="reject",
                    reason=f"WTI: 检测到磨损型交易 - {wear_reason}",
                    confidence=0.80,
                    source="audit_wear_type",
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
        return None

    def _audit_dim_mtf(self, decision_id, symbol, strategy_name, signal_type, direction, price, confidence, is_close) -> Optional[AgentDecision]:
        # P32: 维度9 - 多时间框架确认
        # 确保信号方向与更大时间框架的市场趋势一致
        if not is_close and direction in ("long", "short"):
            mtf_confirmed, mtf_reason = self._check_multi_timeframe(
                symbol, strategy_name, signal_type, direction, price
            )
            if not mtf_confirmed:
                decision = AgentDecision(
                    decision_id=decision_id,
                    timestamp=datetime.now(),
                    level=DecisionLevel.SYMBOL,
                    action="reject",
                    reason=f"MTF: 多时间框架未确认 - {mtf_reason}",
                    confidence=0.75,
                    source="audit_multi_timeframe",
                )
                self._record_decision(decision, symbol, strategy_name, confidence)
                return decision
        return None

    # ========== 企业级：统一多层前置过滤链桥接 ==========

    def _audit_via_chain(self, decision_id, symbol, strategy_name, signal_type,
                         direction, price, quantity, confidence, is_close,
                         trend_emergency_allowance: bool = False) -> AgentDecision:
        """走统一过滤器框架，把 FilterChainResult 映射回 AgentDecision。"""
        from core.signal_pre_filter import SignalContext

        ctx = SignalContext(
            symbol=symbol, strategy_name=strategy_name, signal_type=signal_type,
            direction=direction, price=price, quantity=quantity,
            confidence=confidence, is_close=is_close,
        )
        state = self._build_pre_filter_state(
            symbol, strategy_name, signal_type, direction, price, quantity, is_close,
            trend_emergency_allowance=trend_emergency_allowance, signal_confidence=confidence,
        )
        result = self._signal_pre_filter_chain.evaluate(ctx, state)
        decision = self._chain_result_to_decision(decision_id, symbol, strategy_name, confidence, result)

        # 企业级：开仓信号审核通过后记录到防抖动引擎，冷却期内拦截同品种+方向重复开仓。
        # 平仓信号不记录（风控退路不受防抖动限制）；record 异常不阻断主下单链路。
        if decision.action == "approve" and not is_close and self._debounce_engine is not None:
            try:
                self._debounce_engine.record(
                    symbol=symbol,
                    strategy_name=strategy_name,
                    direction=direction,
                    signal_type=signal_type,
                    is_close=False,
                    pnl_usdt=0.0,
                )
            except Exception as e:
                logger.debug(f"AntiDebounceEngine record failed: {e}")

        if is_close and decision.action == "approve":
            self._attach_emergency_close_advisory(decision, symbol)  # debt3: 不阻断，仅附加 WARNING 建议
        return decision

    def _build_pre_filter_state(self, symbol, strategy_name, signal_type, direction, price, quantity, is_close,
                                trend_emergency_allowance: bool = False,
                                signal_confidence: Optional[float] = None) -> Dict[str, Any]:
        """把智能体内部状态组装为过滤链所需 state（重字段惰性求值，保持短路性能）。"""
        state: Dict[str, Any] = {}

        # 维度0/0.5：黑名单 / 策略暂停（含过期清理副作用）
        hit, reason, until, label = self._resolve_blacklist_hit(symbol, strategy_name)
        state["blacklist"] = {"hit": hit, "reason": reason, "until": until, "strategy_label": label}
        hit, reason = self._resolve_strategy_pause_hit(strategy_name)
        state["strategy_paused"] = {"hit": hit, "reason": reason}

        # 维度1：自适应置信度阈值
        state["adaptive_threshold"] = self._get_adaptive_confidence_threshold(strategy_name)

        # 维度2：市场状态兼容性 + 高波动
        regime = self.get_market_regime(symbol)
        state["high_volatility"] = (regime == MarketRegime.HIGH_VOLATILITY)
        if is_close:
            state["regime_ok"] = True
            state["regime_reason"] = "OK"
        else:
            ok, reason = self._check_regime_compatibility(
                strategy_name, regime, direction, symbol,
                trend_emergency_allowance=trend_emergency_allowance,
                signal_confidence=signal_confidence,
            )
            state["regime_ok"] = ok
            state["regime_reason"] = reason

        # 维度2.5：趋势方向一致性
        state["trend_alignment"] = self._resolve_trend_alignment(symbol, direction)

        # 维度2.5b：趋势确认因子（ADX/单边检测/背离，统一口径）
        state["trend_confirmation"] = self._pack_trend_confirmation(symbol)

        # 维度3：连续亏损
        perf = self._strategy_performance.get(strategy_name, {})
        state["consecutive_losses"] = perf.get("consecutive_losses", 0)
        state["dynamic_threshold"] = self._get_dynamic_consecutive_loss_threshold(strategy_name)

        # 维度4：交易频率
        symbol_perf = self._symbol_performance.get(symbol, {})
        state["trades_last_hour"] = symbol_perf.get("trades_last_hour", 0)
        state["max_trades_per_hour"] = 10

        # 维度5：时段风险
        state["hour_risk_level"] = self._get_hour_risk_level()

        # 维度7：最低盈利阈值（防手续费蚕食利润）
        if is_close or price <= 0 or quantity <= 0:
            state["min_profit_ok"] = True
        else:
            state["min_profit_ok"] = self._check_minimum_profit_threshold(
                symbol, strategy_name, price, quantity, direction
            )

        # 维度8/9：磨损型交易 / 多时间框架（重逻辑，惰性求值以保持短路性能）
        state["wear_type"] = lambda: self._pack_wear_type(symbol, strategy_name, price, quantity)
        state["mtf"] = lambda: self._pack_mtf(symbol, strategy_name, signal_type, direction, price)

        # 企业级：统一防抖动引擎（注入后 AntiDebounceFilter 生效）
        state["debounce_engine"] = self._debounce_engine
        state["volatility"] = self._get_volatility_for_symbol(symbol)
        state["drawdown"] = self._get_current_drawdown()
        state["account_tier"] = self._get_account_tier_for_debounce()

        return state

    def is_signal_blocked(self, symbol: str, strategy_name: str) -> tuple:
        """快速检查信号是否被黑名单或策略暂停阻断（O(1) 字典查找，不经过过滤链）。

        Returns:
            (blocked: bool, reason: str)
        """
        bl_hit, bl_reason, _bl_until, bl_strategy = self._resolve_blacklist_hit(symbol, strategy_name)
        if bl_hit:
            return True, f"Symbol {symbol}（策略 {bl_strategy}）在黑名单中: {bl_reason}"

        paused, pause_reason = self._resolve_strategy_pause_hit(strategy_name)
        if paused:
            return True, f"策略 {strategy_name} 已暂停: {pause_reason}"

        return False, ""

    def _trend_emergency_allowance(self, regime_trend_allowance: str) -> bool:
        """r115: 签字豁免戳归一化——仅 HIGH_RISK 集合内的 regime 名生效。

        戳由 services.signal_processor（r112）在 HIGH_RISK regime × 趋势类信号上盖出，
        经 order_data 透传（r113）。未知/空/非高风险值一律不生效，保持 fail-closed。
        """
        return str(regime_trend_allowance or "") in self._EMERGENCY_REGIMES

    def _resolve_blacklist_hit(self, symbol, strategy_name):
        """查询黑名单（复合键优先，回退全局键），过期自动清理。"""
        for key in (self._make_blacklist_key(symbol, strategy_name), symbol):
            if key not in self._symbol_blacklist:
                continue
            info = self._symbol_blacklist[key]
            if info["until"] > datetime.now():
                _, bl_strategy = self._parse_blacklist_key(key)
                return True, info["reason"], info["until"].strftime("%H:%M"), bl_strategy or "全局"
            del self._symbol_blacklist[key]
            logger.info(f"P11-1: {key} blacklist expired, auto-cleared")
            self._save_state()
        return False, "", "", ""

    def _resolve_strategy_pause_hit(self, strategy_name):
        """查询策略暂停状态，过期自动清理。"""
        if strategy_name in self._strategy_pause:
            info = self._strategy_pause[strategy_name]
            if info["until"] > datetime.now():
                return True, info["reason"]
            del self._strategy_pause[strategy_name]
            logger.info(f"P11-2: {strategy_name} auto-pause expired, strategy resumed")
            self._save_state()
        return False, ""

    def _resolve_trend_alignment(self, symbol, direction):
        """趋势方向一致性（复用 MarketRegimeEngine 融合 regime）。"""
        if direction not in ("long", "short"):
            return {"opposing": False, "regime_str": None, "strength": 0.0}
        fused = self._get_fused_regime_data(symbol)
        if fused is None:
            return {"opposing": False, "regime_str": None, "strength": 0.0}
        regime_str = fused["regime_str"]
        strength = fused["strength"]
        opposing = (
            (regime_str == "trend_bearish" and direction == "long")
            or (regime_str == "trend_bullish" and direction == "short")
        )
        return {"opposing": opposing, "regime_str": regime_str, "strength": strength}

    def _pack_trend_confirmation(self, symbol):
        """趋势确认因子（ADX/单边检测/背离）——框架层过滤链统一口径数据源。

        - one_sided：ADX 强且方向一致（单边行情），均值回归/区间类信号在此环境下失效。
        - divergence：综合方向（EMA+斜率+结构+DI）与 DI 方向符号相反，市场结构不一致需谨慎。
        """
        fused = self._get_fused_regime_data(symbol)
        if fused is None:
            return {
                "adx": 0.0, "adx_strength": 0.0,
                "trend_direction": 0.0, "di_dir": 0.0,
                "one_sided": False, "divergence": False,
            }
        adx = _safe_float(fused.get("adx"), 0.0)
        adx_strength = _safe_float(fused.get("adx_strength"), 0.0)
        trend_direction = _safe_float(fused.get("trend_direction"), 0.0)
        di_dir = _safe_float(fused.get("di_dir"), 0.0)

        # ADX 调制：震荡市 direction 发散（|direction|>=0.5 达 63%）会被低 adx_strength 压回 0，
        # 用调制后的有效方向做单边/背离判定，避免方向发散放大 one_sided/divergence 误判。
        effective_direction = trend_direction * adx_strength

        one_sided = adx_strength >= 0.5 and abs(effective_direction) >= 0.25
        # 背离：有效方向足够明确 且 与 DI 方向符号相反（adx_strength 非负，调制不改变符号方向）
        divergence = (
            abs(effective_direction) >= 0.15
            and di_dir != 0.0
            and (effective_direction * di_dir < 0.0)
        )
        return {
            "adx": adx, "adx_strength": adx_strength,
            "trend_direction": trend_direction, "di_dir": di_dir,
            "one_sided": one_sided, "divergence": divergence,
        }

    def _pack_wear_type(self, symbol, strategy_name, price, quantity):
        is_wear, reason = self._check_wear_type_trade(symbol, strategy_name, price, quantity)
        return {"hit": is_wear, "reason": reason}

    def _pack_mtf(self, symbol, strategy_name, signal_type, direction, price):
        ok, reason = self._check_multi_timeframe(symbol, strategy_name, signal_type, direction, price)
        return {"ok": ok, "reason": reason}

    def _chain_result_to_decision(self, decision_id, symbol, strategy_name, confidence, result) -> AgentDecision:
        """把 FilterChainResult 映射为 AgentDecision（保持对外接口不变）。"""
        if result.passed:
            decision = AgentDecision(
                decision_id=decision_id,
                timestamp=datetime.now(),
                level=DecisionLevel.STRATEGY,
                action="approve",
                reason="审核通过",
                confidence=confidence,
                source="audit_pass",
                details={"chain_breakdown": result.breakdown},
            )
        else:
            d = result.decision
            level_map = {
                "strategy": DecisionLevel.STRATEGY,
                "symbol": DecisionLevel.SYMBOL,
                "portfolio": DecisionLevel.PORTFOLIO,
                "global": DecisionLevel.GLOBAL,
            }
            decision = AgentDecision(
                decision_id=decision_id,
                timestamp=datetime.now(),
                level=level_map.get(d.level, DecisionLevel.SYMBOL),
                action=d.action,
                reason=d.reason,
                confidence=d.confidence,
                source=d.source,
                details=d.details,
            )
        self._record_decision(decision, symbol, strategy_name, confidence)
        return decision
