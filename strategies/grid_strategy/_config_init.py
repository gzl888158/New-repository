"""Mixin module for GridStrategy decomposition."""
from typing import Dict, Any, Optional
from loguru import logger



class ConfigInitMixin:
    """ConfigInitMixin — extracted from monolithic GridStrategy."""

    def set_adaptive_controller(self, controller):
        """注入AdaptiveController实例，用于获取动态资金分配"""
        self._adaptive_controller = controller


    def set_stop_loss_manager(self, manager):
        """注入StopLossManager实例，用于统一止损管理"""
        self._stop_loss_manager = manager


    def set_coordinator(self, coordinator):
        """注入StrategyCoordinator实例"""
        self._coordinator = coordinator


    def set_regime_engine(self, engine):
        """注入MarketRegimeEngine，供内部评分复用统一 ADX/DI 趋势明细（消除口径漂移）。"""
        self._regime_engine = engine


    def set_position_manager(self, manager):
        """注入 PositionManager，用于跨策略持仓冲突检查（R1）。"""
        self._position_manager = manager


    def set_conditional_order_manager(self, manager):
        """P0-fix: 注入 ConditionalOrderManager，用于网格重建前撤销交易所侧 SL/TP 条件单。"""
        self._conditional_order_manager = manager


    def _check_cross_strategy_conflict(self, symbol: str, side: str) -> bool:
        """检查跨策略持仓冲突：同 symbol 同方向是否已被其他策略持有。

        返回 True 表示存在冲突，应拒绝开仓。
        """
        if self._position_manager is None:
            return False
        try:
            allowed, reason = self._position_manager.would_create_cross_strategy_duplicate(
                symbol, side, "grid"
            )
            if not allowed:
                logger.debug(f"[grid] 跨策略持仓冲突: {symbol} {side} — {reason}")
                return True
        except Exception:
            pass
        return False


    def _get_unified_trend_detail(self, symbol: str) -> Optional[Dict[str, Any]]:
        """读取 MarketRegimeEngine 的统一 ADX/DI 趋势明细（get_symbol_trend_detail）。

        与框架层 TrendConfirmationFilter 同源，供 grid 内部评分复用，避免与策略内部
        自算 ADX 口径漂移。引擎未注入/币种未被监控/数据不足时返回 None（调用方回退）。
        """
        engine = getattr(self, "_regime_engine", None)
        if engine is None:
            return None
        try:
            return engine.get_symbol_trend_detail(symbol)
        except Exception:
            return None


    def set_trade_journal(self, trade_journal):
        """注入TradeJournal实例，用于网格对账时查询实际成交"""
        self._trade_journal = trade_journal


    async def update_config(self, updates: Dict[str, Any]):
        """运行时热更新策略配置（不重启策略）

        支持的配置键：grid_count_max, grid_count_min, min_grid_spacing,
        max_grid_spacing, atr_multiplier, stop_loss_pct, min_signal_quality,
        leverage, martingale_coefficient, martingale_layers 等
        """
        strategy_cfg = self.config.get("strategies", {}).get("grid", {})
        strategy_cfg.update(updates)
        self.config.setdefault("strategies", {})["grid"] = strategy_cfg

        # 更新实例属性
        attr_map = {
            "grid_count_max": "grid_count_max",
            "grid_count_min": "grid_count_min",
            "min_grid_spacing": "min_grid_spacing",
            "max_grid_spacing": "max_grid_spacing",
            "atr_multiplier": "atr_multiplier",
            "stop_loss_pct": "stop_loss_pct",
            "min_signal_quality": "min_signal_quality",
            "leverage": "leverage",
            "martingale_coefficient": "martingale_coefficient",
            "martingale_layers": "martingale_layers",
            "take_profit_enabled": "take_profit_enabled",
            "tp1_ratio": "tp1_ratio", "tp2_ratio": "tp2_ratio", "tp3_ratio": "tp3_ratio",
            "tp1_pct": "tp1_pct", "tp2_pct": "tp2_pct",
            "time_exit_enabled": "time_exit_enabled",
            "time_exit_after_hours": "time_exit_after_hours",
            "max_hold_hours": "max_hold_hours",
            "volatility_stop_enabled": "volatility_stop_enabled",
            "vol_spike_threshold": "vol_spike_threshold",
            "volatility_lockout_minutes": "volatility_lockout_minutes",
            "trailing_stop_enabled": "trailing_stop_enabled",
            "trailing_stop_pct": "trailing_stop_pct",
            "breakeven_trigger_pct": "breakeven_trigger_pct",
            "breakeven_stop_pct": "breakeven_stop_pct",
            "max_stop_loss_pct": "max_stop_loss_pct",
            "dynamic_grid_count": "dynamic_grid_count",
            "volatility_adaptive_spacing": "volatility_adaptive_spacing",
            "multi_symbol_scheduling": "multi_symbol_scheduling",
            # 生产级各币种网格状态管理
            "coin_health_check_interval": "coin_health_check_interval",
            "coin_max_lifecycle_events": "coin_max_lifecycle_events",
            "coin_health_max_errors": "coin_health_max_errors",
            "coin_health_degraded_score": "coin_health_degraded_score",
            "coin_auto_pause_on_error": "coin_auto_pause_on_error",
        }
        for cfg_key, attr_name in attr_map.items():
            if cfg_key in updates:
                setattr(self, attr_name, updates[cfg_key])
                logger.info(f"Grid config hot-updated: {attr_name}={updates[cfg_key]}")


    def _get_signal_relaxation(self) -> float:
        """获取资金利用率引擎的信号质量放松量（仅取正数放松部分）。

        正数=放松（降低门槛，让更多信号通过），作用于最终门槛；
        负数=收紧方向由上层 AdaptiveController 通过 min_signal_quality 路径处理，
        此处只取正数避免双重计数。
        """
        try:
            if self._adaptive_controller and hasattr(self._adaptive_controller, "get_signal_relaxation"):
                return max(0.0, float(self._adaptive_controller.get_signal_relaxation()))
        except Exception as e:
            logger.debug(f"[grid] get_signal_relaxation failed: {e}")
        return 0.0


    def _get_allocation(self) -> float:
        """获取当前资金分配比例：优先使用AdaptiveController动态分配，回退到config"""
        if self._adaptive_controller:
            try:
                return self._adaptive_controller.get_allocation("grid")
            except Exception as e:
                logger.debug(f"[grid] get_allocation failed, fallback to config: {e}")
        return self.config["trading"].get("grid_allocation", 0.30)


    def _get_effective_capital(self) -> float:
        """获取有效资金；账户权益无法确认时返回 0，禁止按静态配置扩大仓位。30s TTL 缓存。"""
        import time
        now = time.time()
        if self._capital_cache_value > 0 and (now - self._capital_cache_ts) < self._capital_cache_ttl:
            return self._capital_cache_value
        try:
            account_info = self.okx_client.get_account_info()
            if account_info:
                details = account_info.get("details", [])
                for detail in details:
                    if detail.get("ccy") == "USDT":
                        eq = float(detail.get("eq", 0))
                        if eq > 0:
                            self._capital_cache_value = eq
                            self._capital_cache_ts = now
                            return eq
                total_eq = float(account_info.get("totalEq", 0))
                if total_eq > 0:
                    self._capital_cache_value = total_eq
                    self._capital_cache_ts = now
                    return total_eq
        except Exception as e:
            logger.warning(f"[grid] get_account_info failed, refusing new exposure: {e}")
        return 0.0


    def _get_existing_symbol_margin(self, symbol: str) -> Optional[float]:
        """查询该币种现有持仓的累计保证金（与 global_risk 单币种上限口径一致）。

        返回该币种所有方向持仓的 margin 之和；margin 为 0 时按 notionalUsd/lever 估算，
        避免跨/逐仓模式下 margin 字段为空导致累计上限失效。
        """
        try:
            positions = self.okx_client.get_positions()
            if positions is None:
                return None
            total_margin = 0.0
            for p in positions:
                if p.get("instId", "") != symbol:
                    continue
                margin = float(p.get("margin", 0) or 0)
                if margin <= 0:
                    notional = float(p.get("notionalUsd", 0) or 0)
                    lever = float(p.get("lever", 1) or 1)
                    if notional > 0 and lever > 0:
                        margin = notional / lever
                total_margin += margin
            return total_margin
        except Exception as e:
            logger.warning(f"Grid: failed to query existing margin for {symbol}; refusing new exposure: {e}")
            return None


    def _get_symbol_side_position(self, symbol: str, side: str) -> Optional[Dict[str, Any]]:
        """P0-A：查询交易所端该 symbol 指定方向那条腿的持仓。

        与 `_get_symbol_net_position` 不同，该方法不做多空占优方合并，只返回
        与 `side` (long/short) 匹配的腿的 `{"avg_px": float, "qty": float}`。
        双持仓腿并存时（比如对冲模式下同时有 residual long + 主体 short），
        浮亏门禁只需要在"新方向那条腿有持仓"时才判劣化，不应被另一方向的
        占优方遮蔽——这正是 20:16 逆势空单放行的根因。
        """
        target = "short" if side == "sell" else "long"
        try:
            positions = self.okx_client.get_positions()
            if not positions:
                return None
            qty = 0.0
            cost = 0.0
            for p in positions:
                if p.get("instId", "") != symbol:
                    continue
                raw = float(p.get("pos", 0) or 0)
                if raw == 0:
                    continue
                pos_side = str(p.get("posSide", "") or "").lower()
                this_side = pos_side if pos_side in ("long", "short") else ("long" if raw > 0 else "short")
                if this_side != target:
                    continue
                qty += abs(raw)
                cost += abs(raw) * float(p.get("avgPx", 0) or 0)
            if qty <= 0 or cost <= 0:
                return None
            return {"avg_px": cost / qty, "qty": qty}
        except Exception as e:
            logger.warning(f"Grid: side position query failed for {symbol} {target}: {e}")
            return None


    def _get_symbol_net_position(self, symbol: str) -> Optional[Dict[str, Any]]:
        """P0-3: 查询交易所端该 symbol 的净持仓（多空分别汇总后取数量占优方）。

        返回 {"side": "long"/"short", "avg_px": float, "qty": float}；
        无持仓或查询失败返回 None（调用方按 fail-open 处理，margin 查询另有 fail-closed 兜底）。
        """
        try:
            positions = self.okx_client.get_positions()
            if not positions:
                # P1-fix: API 返回空列表，重试一次以区分"无持仓"与"瞬时 API 失败"
                import time
                time.sleep(0.1)  # 100ms 延迟后重试
                positions = self.okx_client.get_positions()
                if not positions:
                    logger.debug(f"Grid: get_positions() returned empty for {symbol} after retry (exchange may have no positions)")
                    return None
                logger.info(f"Grid: get_positions() succeeded on retry for {symbol} (initial call returned empty)")

            long_qty = 0.0
            short_qty = 0.0
            long_cost = 0.0  # qty * avgPx 累加，用于反推加权均价
            short_cost = 0.0
            matched_positions = 0
            for p in positions:
                if p.get("instId", "") != symbol:
                    continue
                matched_positions += 1
                raw_pos = float(p.get("pos", 0) or 0)
                qty = abs(raw_pos)
                if qty <= 0:
                    # P1-fix: 记录 qty=0 的情况
                    logger.debug(f"Grid: position for {symbol} has qty=0, skipping (posSide={p.get('posSide')}, raw_pos={raw_pos})")
                    continue
                avg_px = float(p.get("avgPx", 0) or 0)
                if avg_px <= 0:
                    # P1-fix: 记录 avg_px=0 的情况（新仓位尚未成交）
                    logger.debug(f"Grid: position for {symbol} has avg_px=0, skipping (qty={qty}, posSide={p.get('posSide')})")
                    continue
                pos_side = str(p.get("posSide", "") or "").lower()
                is_long = pos_side == "long" if pos_side in ("long", "short") else raw_pos > 0
                if is_long:
                    long_qty += qty
                    long_cost += qty * avg_px
                else:
                    short_qty += qty
                    short_cost += qty * avg_px
            if long_qty <= 0 and short_qty <= 0:
                # P1-fix: 记录匹配到持仓但全部被过滤的情况
                if matched_positions > 0:
                    logger.warning(
                        f"Grid: found {matched_positions} position(s) for {symbol} but all filtered out "
                        f"(qty<=0 or avg_px<=0). This may cause P10 to incorrectly rebuild grid."
                    )
                return None
            if long_qty >= short_qty:
                return {"side": "long", "avg_px": long_cost / long_qty, "qty": long_qty}
            return {"side": "short", "avg_px": short_cost / short_qty, "qty": short_qty}
        except Exception as e:
            logger.warning(f"Grid: net position query failed for {symbol}: {e}")
            return None


    def apply_param_update(self, params: Dict[str, Any]):
        """热更新策略参数（由StrategyOptimizer调用，无需重启）
        params: 参数字典，键为参数名，值为新值
        支持的参数：grid_count_min, grid_count_max, martingale_layers,
                   martingale_coefficient, volatility_threshold, atr_period, atr_multiplier,
                   stop_loss_pct, trailing_stop_pct, breakeven_trigger_pct, breakeven_stop_pct,
                   tp1_pct, tp2_pct, max_hold_hours, time_exit_after_hours
        """
        applied = []
        param_map = {
            "grid_count_min": "_grid_count_min",
            "grid_count_max": "_grid_count_max",
            "martingale_layers": "_martingale_layers",
            "martingale_coefficient": "_martingale_coefficient",
            "volatility_threshold": "_volatility_threshold",
            "atr_period": "_atr_period",
            "atr_multiplier": "_atr_multiplier",
            "stop_loss_pct": "_stop_loss_pct",
            "trailing_stop_pct": "_trailing_stop_pct",
            "breakeven_trigger_pct": "_breakeven_trigger_pct",
            "breakeven_stop_pct": "_breakeven_stop_pct",
            "breakeven_enabled": "_breakeven_enabled",
            "tp1_pct": "_tp1_pct",
            "tp2_pct": "_tp2_pct",
            "max_hold_hours": "_max_hold_hours",
            "time_exit_after_hours": "_time_exit_after_hours",
            "max_stop_loss_pct": "_max_stop_loss_pct",
            "long_only": "_long_only",
            "min_signal_quality": "_min_signal_quality",
            "trend_mode_cooldown": "_trend_mode_cooldown",
            "post_exit_cooldown": "_post_exit_cooldown",
            # StoplossGuard: 连续止损保护参数热更新
            "stoploss_guard_window": "_stoploss_guard_window",
            "stoploss_guard_max_stops": "_stoploss_guard_max_stops",
            "stoploss_guard_lock_sec": "_stoploss_guard_lock_sec",
            # LowProfitPairs: 逐币期望值熔断参数热更新
            "low_profit_min_trades": "_low_profit_min_trades",
            "low_profit_window_hours": "_low_profit_window_hours",
            "low_profit_exp_threshold": "_low_profit_exp_threshold",
            "low_profit_relock_sec": "_low_profit_relock_sec",
            # 生产级各币种网格状态管理
            "coin_health_check_interval": "_coin_health_check_interval",
            "coin_health_max_errors": "_coin_health_max_errors",
            "coin_health_degraded_score": "_coin_health_degraded_score",
        }
        for cfg_key, attr_name in param_map.items():
            if cfg_key in params:
                setattr(self, attr_name, params[cfg_key])
                self.config["strategies"]["grid"][cfg_key] = params[cfg_key]
                applied.append(cfg_key)
        if applied:
            logger.info(f"Grid strategy params hot-updated: {applied}")
        return applied


    def _get_tier_from_symbol(self, symbol_or_price) -> str:
        if isinstance(symbol_or_price, str):
            symbol = symbol_or_price
            # 同时处理 "BTC-USDT-SWAP"（合约）和 "BTC-USDT"（现货）格式
            if "-USDT-SWAP" in symbol:
                base = symbol.replace("-USDT-SWAP", "")
            elif "-USDT" in symbol:
                base = symbol.replace("-USDT", "")
            else:
                base = symbol.split("-")[0] if "-" in symbol else symbol
            for tier in ["tier1", "tier2", "tier3"]:
                if base in self.config["currencies"].get(f"{tier}_symbols", []):
                    return tier
        return "tier2"


