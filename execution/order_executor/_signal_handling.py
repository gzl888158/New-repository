"""Signal handling, orphan risk management, dynamic stop loss, take profit actions, metrics export."""
import asyncio
import time
from datetime import datetime
from typing import Dict, Any
from loguru import logger
from execution.agi_signal_guard import agi_order_context, reject_invalid_agi_context
from kernel.direction_unifier import DirectionUnifier
from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol
from kernel.r272_guards import manual_override_open_conflict
from ._critical_io import critical_to_thread

class SignalHandlingMixin:
    """Signal handling, orphan risk management, dynamic stop loss, take profit actions, metrics export."""

    def _reject_manual_override_open(self, signal_data: Dict[str, Any], symbol: str,
                                     strategy_name: str) -> bool:
        """r272：同 symbol 存在 manual_override 持仓时禁止自动开新仓（隔离手动/自动冲突）。"""
        conflict = manual_override_open_conflict(
            getattr(self, "_manual_override_positions", None), symbol)
        if not conflict:
            return False
        logger.warning(
            f"[r272] Signal rejected: {symbol} {strategy_name} "
            f"{signal_data.get('signal_type', '')} blocked by manual_override isolation ({conflict})"
        )
        self._record_open_rejection(strategy_name, "manual_override_isolation", conflict)
        return True

    async def handle_signal(self, signal_data: Dict[str, Any]) -> bool:
        if self._order_queue is None:
            logger.error("Order queue not set")
            self._record_open_rejection(
                signal_data.get("strategy_name", ""),
                "execution_queue",
                "queue_unavailable",
            )
            return False

        symbol = signal_data.get("symbol", "")
        confidence = signal_data.get("confidence", 0.0)
        strategy_name = signal_data.get("strategy_name", "")
        signal_type = signal_data.get("signal_type", "")

        # 平仓/止损信号不过滤，直接执行
        # 优先检查显式传入的 reduce_only 标记（最高优先级，最准确）
        is_close_signal = signal_data.get("reduce_only", False)
        if not is_close_signal:
            is_close_signal = any(kw in signal_type.lower() for kw in [
                "close", "stop_loss", "stop", "exit", "hedge", "reduce", "liquidation", "margin_call", "trailing", "tp", "take_profit"
            ])

        if is_close_signal:
            pos_side = signal_data.get("pos_side", "")
            guard_key = f"{symbol}:{pos_side}" if pos_side else symbol
            now = time.time()
            last_ts = self._close_signal_guard.get(guard_key, 0)
            if now - last_ts < self._close_signal_guard_ttl:
                logger.info(
                    f"Close signal dedup: {symbol} {strategy_name} skipped "
                    f"(already closing within {self._close_signal_guard_ttl}s, source={signal_type})"
                )
                return False
            self._close_signal_guard[guard_key] = now
            stale_cutoff = now - self._close_signal_guard_ttl * 3
            for k in [k for k, v in self._close_signal_guard.items() if v < stale_cutoff]:
                self._close_signal_guard.pop(k, None)
            # r141（B3-P1）：单一出场仲裁器 — 保护性出场在 (symbol:pos_side) 上 60s 冷却
            # 去重（交易所条件单成交 > 保本 > 分批 > 移动 > 策略TP）；止损/风控/紧急等
            # 安全出场永久旁路。决策日志 exit_decision.v1 全量留痕，失败 fail-open。
            if not self._exit_arbiter_pass(signal_data):
                return False
        if reject_invalid_agi_context(self, signal_data, is_close_signal) or (not is_close_signal and self._reject_manual_override_open(signal_data, symbol, strategy_name)): return False
        if not is_close_signal:
            # 信号质量阈值
            min_quality = self.config.get("strategies", {}).get(strategy_name, {}).get("min_signal_quality", 0.20)
            if confidence < min_quality:
                logger.debug(f"Signal filtered: {strategy_name} {signal_type} confidence {confidence:.2f} < {min_quality}")
                self._record_open_rejection(strategy_name, "execution_quality", "below_min_signal_quality")
                return False

            # AGI-Enh2: 信号动量/速度检测 — 追踪同币种信号频率，识别确认信号 vs 羊群风险
            now_ts = time.time()
            if not hasattr(self, '_signal_velocity_window'):
                self._signal_velocity_window: Dict[str, list] = {}  # {symbol: [timestamps]}
                self._signal_velocity_direction: Dict[str, list] = {}  # {symbol: [directions]}
            vel_key = symbol
            window = self._signal_velocity_window.setdefault(vel_key, [])
            directions = self._signal_velocity_direction.setdefault(vel_key, [])
            # 清理 5 分钟外的旧记录
            cutoff = now_ts - 300
            window[:] = [t for t in window if t > cutoff]
            directions[:] = [d for d, t in zip(directions, window) if t > cutoff] if len(directions) == len(window) else []
            # 记录当前信号
            sig_direction = signal_data.get("direction", "")
            window.append(now_ts)
            directions.append(sig_direction)
            # 动量评估
            signal_count = len(window)
            same_dir_count = sum(1 for d in directions if d == sig_direction) if directions else 0
            if signal_count >= 3 and same_dir_count == signal_count:
                # 3+ 同方向信号在 5 分钟内 → 确认信号，提升置信度
                boost = min(0.15, 0.05 * (signal_count - 2))
                signal_data["confidence"] = min(1.0, float(confidence) + boost)
                signal_data["velocity_boost"] = boost
                logger.info(
                    f"AGI-Enh2: Signal velocity boost for {symbol} — "
                    f"{signal_count} signals in 5min, all {sig_direction}, "
                    f"confidence {confidence:.2f} → {signal_data['confidence']:.2f} (+{boost:.2f})"
                )
            elif signal_count >= 4 and same_dir_count <= signal_count // 2:
                # 4+ 信号但方向不一致 → 羊群风险，降低置信度
                penalty = 0.10
                signal_data["confidence"] = max(0.0, float(confidence) - penalty)
                signal_data["velocity_penalty"] = penalty
                logger.warning(
                    f"AGI-Enh2: Signal conflict penalty for {symbol} — "
                    f"{signal_count} signals in 5min, only {same_dir_count} same direction, "
                    f"confidence {confidence:.2f} → {signal_data['confidence']:.2f} (-{penalty:.2f})"
                )
                # 更新局部 confidence 引用，下游费用检查用新值
                confidence = signal_data["confidence"]
                if confidence < min_quality:
                    self._record_open_rejection(strategy_name, "execution_quality", "velocity_conflict_penalty")
                    return False

            # === 4层手续费+收益保护（杜绝手续费大于收益） ===
            price = signal_data.get("price", 0)
            quantity = signal_data.get("quantity", 0)
            leverage = signal_data.get("leverage", 1)

            if price > 0 and quantity > 0 and leverage > 0:
                position_value = quantity * price
                margin = position_value / leverage

                # L4: 读共享账户快照（每笔订单至多一次 REST），供第1层/第3层共用
                _shared_account_info = None
                try:
                    _shared_account_info = await critical_to_thread(self, self._get_account_info_cached)
                except Exception as e:
                    logger.debug(f"Shared account info query failed in sizing check: {e}")
                    _shared_account_info = None

                # ─ 第1层：最低保证金 ─
                min_margin = self._get_effective_min_margin(account_info=_shared_account_info)
                if margin < min_margin:
                    logger.debug(
                        f"Signal rejected: {symbol} margin={margin:.4f} < min={min_margin:.4f} "
                        f"(pos_value={position_value:.2f} USD)"
                    )
                    self._record_open_rejection(strategy_name, "execution_sizing", "minimum_margin")
                    return False

                # ─ 第2层：最低名义价值 ─
                min_notional = self.config.get("trading", {}).get("min_notional_usd", 1.0)
                if position_value < min_notional:
                    logger.debug( f"Signal rejected: {symbol} notional={position_value:.2f} USD < min={min_notional} USD" )
                    self._record_open_rejection(strategy_name, "execution_sizing", "minimum_notional")
                    return False

                # 成本计算：开仓taker + 平仓taker（保守采用taker费率）
                # P2: 从 TradeCostAnalyzer 获取统一费率，避免与下游成本层参数分歧
                _cost_params = None
                if hasattr(self, '_trade_cost_analyzer') and self._trade_cost_analyzer:
                    try:
                        _cost_params = self._trade_cost_analyzer.get_cost_params()
                    except Exception as e:
                        logger.debug(f"Trade cost params query failed, using config fallback: {e}")
                        _cost_params = None
                if _cost_params:
                    taker_fee = _cost_params["taker_fee"]
                    max_slippage = _cost_params["slippage_pct"]
                else:
                    taker_fee = self.config.get("trading", {}).get("taker_fee_rate", 0.001)
                    max_slippage = self.config.get("trading", {}).get("max_slippage_pct", 0.001)
                total_fee_cost = position_value * taker_fee * 2  # 开+平 taker 费
                slippage_cost = position_value * max_slippage   # 滑点成本
                total_cost = total_fee_cost + slippage_cost

                tp = signal_data.get("take_profit")
                sl = signal_data.get("stop_loss")

                # ─ 第3层：收益成本比（仅当信号有止盈止损时） ─
                if tp and sl:
                    direction = signal_data.get("direction", "")
                    if direction in ["long", "buy"]:
                        expected_profit_usd = (tp - price) * quantity
                    else:
                        expected_profit_usd = (price - tp) * quantity

                    if expected_profit_usd > 0 and total_cost > 0:
                        ratio = expected_profit_usd / total_cost
                        min_ratio = self._get_effective_profit_cost_ratio(strategy_name, account_info=_shared_account_info)
                        if ratio < min_ratio:
                            logger.warning(
                                f"Signal rejected: {symbol} {strategy_name} "
                                f"profit/cost={ratio:.2f} < {min_ratio} "
                                f"(expected_profit={expected_profit_usd:.4f} USD, total_cost={total_cost:.4f} USD)"
                            )
                            self._record_open_rejection(strategy_name, "execution_cost", "profit_cost_ratio")
                            return False

                # ─ 第4层：净收益硬门槛（扣费后利润必须为正） ─
                # 即使没有明确tp/sl，也需要确保有足够的价格空间覆盖费用
                if tp and price > 0:
                    direction = signal_data.get("direction", "")
                    if direction in ["long", "buy"]:
                        price_move_pct = (tp - price) / price
                    else:
                        price_move_pct = (price - tp) / price

                    # 最小所需价格变动 = 总费率 * 2（确保扣费后有正收益）
                    min_move_pct = taker_fee * 2 * 1.5  # taker开平 * 1.5倍安全边际（网格策略需要更小的盈利空间）
                    if price_move_pct < min_move_pct:
                        logger.warning(
                            f"Signal rejected: {symbol} {strategy_name} "
                            f"tp_move={price_move_pct:.4%} < min_required={min_move_pct:.4%} "
                            f"(fee would consume all profit)"
                        )
                        self._record_open_rejection(strategy_name, "execution_cost", "minimum_profit_move")
                        return False

                # ProfitOptimizer 综合判断（凯利仓位 + 复利 + 回撤保护 + 最小保证金 + AGI-Enh1 置信度缩放）
                # unified 信号已由统一仓位引擎完成仓位计算，跳过二次折扣，避免微单被拒
                if self._profit_optimizer and leverage > 0 and signal_data.get("position_sizing") != "unified":
                    base_margin = margin
                    # AGI-Enh1: 将信号置信度传入仓位优化器，高置信度信号获得更大仓位
                    signal_confidence = float(signal_data.get("confidence", 0.5) or 0.5)
                    adjusted_margin = self._profit_optimizer.get_optimal_position_size(base_margin, leverage, confidence=signal_confidence)
                    if adjusted_margin <= 0:
                        logger.debug(f"Signal filtered by ProfitOptimizer: {strategy_name} {signal_data.get('symbol')} margin too small after optimization")
                        self._record_open_rejection(strategy_name, "execution_sizing", "profit_optimizer_zero_size")
                        return False
                    # 按比例调整 quantity（保持币数口径，交由 place_order 统一 coin→contracts 转换）
                    if base_margin > 0:
                        ratio = adjusted_margin / base_margin
                        new_qty = quantity * ratio
                        # 最小手数检查用张数取整结果，quantity 仍为币数，避免张数被当币数二次转换
                        _new_qty_contracts = await critical_to_thread(self, self.okx_client.coin_to_contracts, symbol, new_qty)
                        contracts_check = await critical_to_thread(self, self.okx_client.round_quantity_to_lot, symbol, _new_qty_contracts)
                        if contracts_check > 0:
                            signal_data = dict(signal_data)
                            signal_data["quantity"] = new_qty

        # 防御性规范化 direction：将 'close' 等非标准方向提前解析为 'long'/'short'
        raw_direction = signal_data.get("direction", "long")
        if raw_direction in ("long", "short", "buy", "sell"):
            # P-复盘修复：归一化 buy→long, sell→short，保证 trade_records.side 方向编码一致。
            # 注意：开仓时 direction 语义为持仓方向（long/short）；平仓时策略层常以「平仓 side」
            # （buy/sell）作为 direction 传入，经 normalize 后语义变为「平仓 side 的归一化值」，
            # 与持仓方向相反。下游 _persist_order_init / _execute_order_impl 已按 is_close_signal
            # 反推持仓方向，故此处 normalize 的语义反转不影响最终下单方向，请勿在此再增加反转。
            resolved_dir = DirectionUnifier.normalize(raw_direction)
        else:
            # 尝试从 pos_side 推断
            pos_side = signal_data.get("pos_side", "")
            if pos_side in ("long", "short"):
                # close 信号：平仓方向与持仓方向相反
                resolved_dir = "short" if pos_side == "long" else "long"
            elif signal_data.get("reduce_only", False):
                resolved_dir = "long"  # 兜底
            else:
                resolved_dir = "long"
            logger.debug(f"Normalized non-standard direction '{raw_direction}' -> '{resolved_dir}' via pos_side={pos_side}")

        order_data = {
            "symbol": signal_data["symbol"],
            "direction": resolved_dir,
            "price": signal_data["price"],
            "quantity": signal_data["quantity"],
            "leverage": signal_data["leverage"],
            "strategy_name": signal_data["strategy_name"],
            "signal_type": signal_data["signal_type"],
            # ghost_close 专项 Phase 2: 透传策略生成的 clOrdId 用于成交回执关联
            "clOrdId": signal_data.get("clOrdId", ""),
            # 透传显式指定的订单类型（风控减仓/全平仓明确要求市价单）
            "order_type": signal_data.get("order_type", ""),
            # 等位挂单价：>0 表示挂在支撑/压力位等回踩/反弹（post_only 时生效）
            "pending_price": signal_data.get("pending_price", 0.0),
            # 等位挂单间距乘数：震荡期边缘=2.0 翻倍间距
            "pending_spread_multiplier": signal_data.get("pending_spread_multiplier", 1.0),
            "stop_loss": signal_data.get("stop_loss"),
            "take_profit": signal_data.get("take_profit"),
            "expected_hold_hours": signal_data.get("expected_hold_hours"),
            **agi_order_context(signal_data),
            "timestamp": datetime.fromisoformat(signal_data["timestamp"]),
            # 透传平仓标记和持仓方向（_handle_take_profit_action / _check_dynamic_stop_loss 会显式传入）
            "reduce_only": signal_data.get("reduce_only", False),
            "pos_side": signal_data.get("pos_side", ""),
            "close_position": signal_data.get("close_position", False),
            "reason": signal_data.get("reason", ""),
            # 透传离场原因，供平仓时回写到 trade_records.exit_reason（避免复盘时 exit_reason=None）
            "exit_reason": signal_data.get("exit_reason", ""),
            # r113：信号层盖的高风险趋势豁免戳，供波动率门按同一政策面定向放行
            "regime_trend_allowance": signal_data.get("regime_trend_allowance", ""),
        }

        order_id = await self._order_queue.add_order(order_data)
        if not order_id and not is_close_signal:
            self._record_open_rejection(strategy_name, "execution_queue", "order_queue_rejected")
        return bool(order_id)

    def get_exit_arbiter(self):
        """r141（B3-P1）：懒创建单一出场仲裁器（config 缺省即关闭，零行为变化）。"""
        arbiter = getattr(self, "_exit_arbiter", None)
        if arbiter is None:
            from kernel.exit_arbiter import ExitArbiter
            arbiter = ExitArbiter(getattr(self, "config", None))
            self._exit_arbiter = arbiter
        return arbiter

    def _exit_arbiter_pass(self, signal_data: Dict[str, Any]) -> bool:
        """r141（B3-P1）：出场仲裁闸门。True=放行（安全旁路或获准）；False=60s 冷却拒绝。"""
        try:
            allowed, reason = self.get_exit_arbiter().check_and_record(signal_data)
            if not allowed:
                logger.info(
                    f"Exit arbiter dedup: {signal_data.get('symbol', '')} "
                    f"{signal_data.get('strategy_name', '')} "
                    f"{signal_data.get('signal_type', '')} skipped ({reason})"
                )
            return bool(allowed)
        except Exception as e:  # 仲裁器故障 fail-open：绝不因协调层阻塞出场
            logger.debug(f"Exit arbiter gate failed open: {e}")
            return True

    async def _manage_orphan_risk(self, symbol: str, position):
        """为无策略归属的持仓（orphan/sync）提供基本止损和止盈管理。

        历史问题：orphan_stop_loss_pct 配置从未被读取，sync 持仓无止损止盈，
        7 天内 24 笔交易亏损 16.31 USDT，0 笔止盈，平均亏损是平均盈利的 3 倍。

        手动开单白名单不参与：本循环 5s 一轮、`orphan_stop_loss_pct` 只有 1%，
        用户自己开的仓在这里会被整仓市价平掉（#81/#96 同族越权）。
        """
        exec_cfg = self.config.get("execution", {})
        if not exec_cfg.get("orphan_stop_loss_enabled", False):
            return
        if is_protected_symbol(symbol, "孤儿持仓止损/止盈循环"):
            guard_skip_receipt(symbol, "孤儿持仓止损/止盈循环")
            return
        # r187 B：已有在挂/在途保护性止损（COM 管理/孤儿路径）时不重复处置，交由保护单/统一路径
        try:
            from kernel.sl_inflight_registry import get_sl_inflight_registry
            _cm = getattr(self, "_conditional_manager", None)
            _has_com_sl = (_cm is not None and callable(getattr(_cm, "has_active_stop_loss", None))
                           and _cm.has_active_stop_loss(symbol, getattr(position, "side", "")))
            if get_sl_inflight_registry().has_inflight(symbol) or _has_com_sl:
                return
        except Exception:
            pass

        sl_pct = float(exec_cfg.get("orphan_stop_loss_pct", 0.015))
        tp_pct = float(exec_cfg.get("orphan_take_profit_pct", sl_pct * 1.5))

        if not hasattr(self, '_orphan_entry_prices'):
            self._orphan_entry_prices = {}

        avg_cost = float(position.avg_cost) if position.avg_cost > 0 else 0
        if avg_cost <= 0:
            return

        if symbol not in self._orphan_entry_prices:
            self._orphan_entry_prices[symbol] = avg_cost
            logger.info(f"Orphan position tracked: {symbol} entry={avg_cost:.6f} side={position.side}")

        entry = self._orphan_entry_prices[symbol]
        current_price = float(position.mark_price) if position.mark_price > 0 else 0
        if current_price <= 0:
            return

        is_long = position.side == "long" or (position.side not in ("long", "short") and float(position.quantity) > 0)

        if is_long:
            pnl_pct = (current_price - entry) / entry
        else:
            pnl_pct = (entry - current_price) / entry

        if pnl_pct <= -sl_pct:
            logger.warning(f"Orphan SL triggered: {symbol} {position.side} entry={entry:.6f} price={current_price:.6f} pnl={pnl_pct:.2%}")
            try:
                result = await asyncio.wait_for(
                    critical_to_thread(self, self.okx_client.close_position, symbol, position.side),
                    timeout=self._exchange_api_timeout
                )
                if result and result.get("success"):
                    logger.info(f"Orphan SL closed: {symbol} {position.side}")
                    self._orphan_entry_prices.pop(symbol, None)
                else:
                    logger.error(f"Orphan SL close failed: {symbol}: {(result or {}).get('error', 'unknown')}")
            except Exception as e:
                logger.error(f"Orphan SL close error: {symbol}: {e}")

        elif pnl_pct >= tp_pct:
            logger.info(f"Orphan TP triggered: {symbol} {position.side} entry={entry:.6f} price={current_price:.6f} pnl={pnl_pct:.2%}")
            try:
                result = await asyncio.wait_for(
                    critical_to_thread(self, self.okx_client.close_position, symbol, position.side),
                    timeout=self._exchange_api_timeout
                )
                if result and result.get("success"):
                    logger.info(f"Orphan TP closed: {symbol} {position.side}")
                    self._orphan_entry_prices.pop(symbol, None)
                else:
                    logger.error(f"Orphan TP close failed: {symbol}: {(result or {}).get('error', 'unknown')}")
            except Exception as e:
                logger.error(f"Orphan TP close error: {symbol}: {e}")

    async def _dynamic_stop_loss_loop(self):
        """动态止损循环：移动止损 + 保本止损 + 最小持仓周期检查"""
        while True:
            try:
                await self._check_dynamic_stop_loss()
            except Exception as e:
                logger.error(f"Dynamic stop loss loop error: {e}")
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="system_error",
                            message=f"动态止损循环异常（移动止损/保本止损可能停止工作）: {e}",
                            severity="CRITICAL",
                            symbol="SYSTEM",
                            metadata={"loop": "_dynamic_stop_loss_loop", "error": str(e)},
                        )
                    except Exception as e2:
                        logger.error(f"Dynamic stop loss loop critical alert failed: {e2}")
            await asyncio.sleep(5)

    async def _check_dynamic_stop_loss(self):
        """检查所有持仓的动态止损（集成分级止盈+时间止盈+波动率保护+止损联动）"""
        if not self._position_strategy_map:
            return

        positions = await critical_to_thread(self, self._get_positions_checked)
        if positions is None:
            logger.error(
                "Dynamic stop-loss scan skipped: exchange position query failed; "
                "local strategy state was preserved"
            )
            return
        if not positions:
            return

        datetime.now()

        for pos_data in positions:
            try:
                position = self.okx_client._parse_position(pos_data)
                if not position or abs(float(position.quantity)) == 0:
                    continue

                symbol = position.symbol
                strategy_name = self._position_strategy_map.get(symbol)
                if not strategy_name:
                    await self._manage_orphan_risk(symbol, position)
                    continue

                sm = self._stop_managers.get(strategy_name)
                if not sm:
                    continue

                entry_time = self._position_entry_time.get(symbol)

                current_price = float(position.mark_price) if position.mark_price > 0 else 0
                if current_price <= 0:
                    continue

                # 获取 ATR（带缓存，5分钟刷新一次）
                atr = await self._get_cached_atr(symbol)

                # 分级止盈（必须在 update_stop 前！）：check_take_profit 设 tp1_filled/tp2_filled，
                # update_stop 的 tp1_breakeven/tp2_sl_uplift 依赖这些标记——先 TP 后 SL 才能让本轮
                # 循环内 TP 触发 → 联动 SL 上移（否则要等 5s 下一轮才生效）。
                if hasattr(sm, 'check_take_profit'):
                    tp_actions = sm.check_take_profit(symbol, current_price)
                    for tp_action in tp_actions:
                        await self._handle_take_profit_action(
                            symbol, strategy_name, position, tp_action
                        )

                # ==================== 时间止盈检查 ====================
                if hasattr(sm, 'check_time_exit') and entry_time:
                    time_action = sm.check_time_exit(symbol, current_price)
                    if time_action:
                        await self._handle_take_profit_action(
                            symbol, strategy_name, position, time_action
                        )

                # ==================== 波动率紧急止损检查 ====================
                if hasattr(sm, 'check_volatility_spike') and atr > 0:
                    vol_action = sm.check_volatility_spike(symbol, current_price)
                    if vol_action:
                        await self._handle_take_profit_action(
                            symbol, strategy_name, position, vol_action
                        )

                # 更新止损（在 check_take_profit 之后，此时 tp1_filled/tp2_filled 已更新，
                # update_stop 能立即触发 tp1_breakeven / tp2_sl_uplift 联动）。
                new_stop, stop_type = sm.update_stop(symbol, current_price, atr)

                # r178: 引擎侧保本/移动止损上移 → 同步交易所兜底 SL。
                # 只紧不松/最小步长/节流/fail-closed 均在 ConditionalOrderManager 内；
                # 影子窗口、受保护仓、grid 仓在此跳过；异常 fail-open 不影响止损主循环。
                if new_stop and stop_type and strategy_name != "grid":
                    await self._sync_engine_sl_uplift(symbol, position, new_stop, stop_type)

                # ==================== 止损检查（不受最小持仓周期限制） ====================
                # P0-19 修复：原逻辑 min_hold_ok=False 时连止损检查也跳过，导致开仓后
                # 前 min_hold 分钟内止损失效——恰是入场波动最大、最需要保护的窗口。
                # min_hold 仅应限制主动/获利平仓，止损触发即价格已到危险位，必须立即执行。
                stop_key = f"{symbol}:{position.side}"
                if stop_key in self._stop_pending:
                    continue

                if sm.check_stop_trigger(symbol, current_price) and strategy_name != "grid":  # 管辖权(复盘): grid 仓由交易所SL/分批TP兜底, 本地止损砍浮亏格是24h大亏92%源
                    direction = "long" if position.side == "long" else "short"
                    close_side = "sell" if direction == "long" else "buy"

                    logger.info(f"Dynamic stop triggered: {symbol} {stop_type} stop={new_stop:.4f} price={current_price:.4f}")

                    # position.quantity 是合约张数，需转换为币数（place_order 会统一做 coin→contracts 转换）
                    pos_qty_contracts = abs(float(position.quantity))
                    pos_qty_coins = await critical_to_thread(self, self.okx_client.contracts_to_coins, symbol, pos_qty_contracts)

                    close_signal = {
                        "type": "signal",
                        "data": {
                            "symbol": symbol,
                            "strategy_name": strategy_name,
                            "signal_type": f"dynamic_{stop_type}_stop",
                            "direction": close_side,
                            "pos_side": direction,
                            "price": current_price,
                            "quantity": pos_qty_coins,
                            "leverage": position.leverage,
                            "stop_loss": new_stop,
                            "take_profit": None,
                            "confidence": 0.95,
                            "timestamp": datetime.now().isoformat(),
                            # 显式标记平仓，避免执行层把动态止损误判为开仓（方向反转 bug）
                            "reduce_only": True,
                            "close_position": True,
                        }
                    }
                    # r141（B3-P1）：直排队列的动态止损同样过单一仲裁闸门
                    # （止损执行属安全旁路，永远放行，仅设冷却锚防止利润锁紧随重复减仓）
                    if self._order_queue and self._exit_arbiter_pass(close_signal["data"]):
                        await self._order_queue.add_order(close_signal["data"])
                        self._stop_pending.add(stop_key)
            except Exception as e:
                logger.error(f"Error checking dynamic stop for position: {e}")

    async def _sync_engine_sl_uplift(self, symbol: str, position, new_stop: float, stop_type: str) -> None:
        """r178: 把 EnhancedStopLoss 上移后的止损同步到交易所条件 SL（兜底防进程死亡）。

        安全边界：
        - 影子窗口（shadow）跳过，避免观测期产生新的交易所委托；
        - 受保护仓（手动干预范围）跳过，永不触碰；
        - 仅同步「收紧型」stop_type（保本/移动族）；其余类型由交易所初始 SL 兜底；
        - 只紧不松/最小步长/节流/fail-closed 在 ConditionalOrderManager.tighten_stop_loss 内；
        - 全程 fail-open：同步失败绝不阻断引擎侧止损触发链路。
        """
        try:
            shadow = getattr(self, "_shadow_mirror", None)
            if shadow is not None and shadow.is_enabled() and shadow.is_shadow():
                return
            conditional_manager = getattr(self, "_conditional_manager", None)
            if not conditional_manager:
                return
            if is_protected_symbol(symbol, "SL上移同步"):
                guard_skip_receipt(symbol, "SL上移同步")
                return
            if stop_type not in {
                "breakeven", "trailing", "tp1_breakeven",
                "tp2_sl_uplift", "partial_breakeven", "tp3_trailing",
            }:
                return
            from utils.helpers import get_price_precision

            direction = "long" if position.side == "long" else "short"
            trigger = round(float(new_stop), get_price_precision(symbol))
            await conditional_manager.tighten_stop_loss(
                symbol, direction, trigger, stop_type=stop_type
            )
        except Exception as e:
            logger.debug(f"[SL_SYNC] engine SL uplift sync failed for {symbol}: {e}")

    async def _handle_take_profit_action(self, symbol: str, strategy_name: str,
                                         position, action: Dict[str, Any]):
        """处理止盈/减仓动作（TP1/TP2/TP3/时间止盈/波动率止损）"""
        try:
            action_type = action.get("action", "")
            side = action.get("side", "sell")
            quantity = float(action.get("quantity", 0))
            price = float(action.get("price", 0))
            reason = action.get("reason", action_type)

            if quantity <= 0:
                return

            # position.quantity 是合约张数，转换为币数后与止盈量（币数）比较
            pos_qty_contracts = abs(float(position.quantity))
            pos_qty_coins = await critical_to_thread(self, self.okx_client.contracts_to_coins, symbol, pos_qty_contracts)
            quantity = min(quantity, pos_qty_coins)

            logger.info(f"Take-profit action: {symbol} {action_type} qty={quantity:.4f} price={price:.4f} reason={reason}")

            tp_signal = {
                "symbol": symbol,
                "strategy_name": strategy_name,
                "signal_type": f"tp_{action_type}",
                "direction": side,
                "pos_side": position.side,
                "price": price,
                "quantity": quantity,
                "leverage": position.leverage,
                "stop_loss": None,
                "take_profit": price,
                "confidence": 0.9,
                "timestamp": datetime.now().isoformat(),
                "reduce_only": True,
                "close_position": action.get("close_position", False),
                "reason": reason
            }

            # r141（B3-P1）：阶梯TP/时间止盈属保护性出场，过仲裁闸门（60s 冷却去重）；
            # 拒绝时不再执行后续止损联动（本轮 TP 未发生）。
            if not self._exit_arbiter_pass(tp_signal):
                return
            if self._order_queue:
                await self._order_queue.add_order(tp_signal)

            # 止盈触发后联动止损上移
            if action_type in ("tp1", "tp2") and self._conditional_manager:
                await self._conditional_manager.update_stop_loss_after_tp(symbol, action_type)

            # 记录部分平仓到 EnhancedStopLoss
            sm = self._stop_managers.get(strategy_name)
            if sm and hasattr(sm, 'record_partial_close'):
                sm.record_partial_close(symbol, quantity)

        except Exception as e:
            logger.error(f"Error handling take-profit action for {symbol}: {e}")

    async def _get_cached_atr(self, symbol: str) -> float:
        """获取 ATR 值，自适应缓存（高波动 60s，低波动 300s）"""
        now = time.time()
        if not hasattr(self, '_atr_cache'):
            self._atr_cache = {}

        cache_entry = self._atr_cache.get(symbol)
        if cache_entry:
            age = now - cache_entry["ts"]
            cached_val = cache_entry["value"]
            ttl = 60.0 if (cached_val > 0 and cache_entry.get("price", 0) > 0
                           and cached_val / cache_entry["price"] > 0.01) else 300.0
            if age < ttl:
                return cached_val

        try:
            atr = await asyncio.wait_for(
                critical_to_thread(self, self.okx_client.get_atr, symbol),
                timeout=self._exchange_api_timeout
            )
            ticker = await self.okx_client.get_ticker_async(symbol)
            price = float(ticker.get("last") or 0) if ticker else 0.0
            self._atr_cache[symbol] = {"value": atr, "ts": now, "price": price}
            return atr
        except Exception as e:
            logger.debug(f"Failed to get ATR for {symbol}: {e}")
            return 0.0

    def export_metrics(self):
        """导出 OrderExecutor 核心指标到 MetricsCollector"""
        try:
            from monitoring.metrics_collector import get_metrics_collector
            mc = get_metrics_collector()
            if not mc:
                return

            mc.record("order_executor.active_orders", len(self._active_orders))

            locked = sum(v.get("amount", 0) for v in self._order_locked_amounts.values())
            mc.record("order_executor.locked_capital_usd", locked)

            mc.record("order_executor.symbol_fail_count", len(self._symbol_fail_state))
            mc.record("order_executor.cancel_rate_window", len(self._cancel_timestamps))
            mc.record("order_executor.entry_price_cache_size", len(self._entry_price_cache))
            mc.record("order_executor.idempotency_keys_cached", len(self._sent_clordids))

            strategy_counts = {}
            for order_info in self._active_orders.values():
                strat = order_info.get("strategy_name", "unknown")
                strategy_counts[strat] = strategy_counts.get(strat, 0) + 1
            for strat, count in strategy_counts.items():
                mc.record("order_executor.active_orders_by_strategy", count, {"strategy": strat})

            cb_open = 0
            if getattr(self, "_circuit_breaker_enabled", False):
                trip_time = getattr(self, "_cb_trip_time", 0.0)
                cooldown = getattr(self, "_cb_cooldown_sec", 60.0)
                if trip_time > 0 and (time.time() - trip_time) < cooldown:
                    cb_open = 1
            mc.record("order_executor.circuit_breaker_open", cb_open)

            mc.record("order_executor.manual_override_active", len(self._manual_override_positions))

            bg_tasks = {t for t in self._tp_sl_background_tasks if not t.done()}
            mc.record("order_executor.background_tasks_active", len(bg_tasks))

            mc.record("order_executor.partial_fill_tracked", len(self._partial_fill_tracker))

        except Exception as e:
            logger.debug(f"export_metrics error: {e}")
