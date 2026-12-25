"""Adaptive TP/SL computation, stop loss placement, staged take profit."""
import asyncio
from typing import Dict, Any
from loguru import logger
from configs.settings import get_currency_tier
from kernel.direction_unifier import DirectionUnifier
from utils.helpers import calculate_stop_loss, calculate_take_profit, get_price_precision
from ._critical_io import critical_to_thread


class TpSlManagementMixin:
    """Adaptive TP/SL computation, stop loss placement, staged take profit."""

    def _compute_adaptive_tp_sl(self, symbol: str, entry_price: float, direction: str,
                                current_price: float = None, signal_stop_loss: float = None,
                                strategy_name: str = ""):
        """S3: 使用 AdaptiveTpSlEngine 计算开仓 TP/SL，返回 (sl, tp) 或 None。

        作为「主计算路径」与「_adjust_tp_sl 兜底」共用的单一计算入口，消除两处重复逻辑。
        引擎未注入 / 计算异常 / 结果无效时返回 None，调用方回退到固定重算或跳过挂单。

        P1-4: signal_stop_loss（信号层给定止损）作为收紧锚点 —— 自适应引擎输出的 SL
        只能比信号 SL 更紧、不得改宽（long 取 max，short 取 min）。事故根因：mode=none
        下引擎仍用 vol/regime/perf 乘数把信号层统一 2% 改成 1.17%~3.22% 飘忽宽度，
        放宽的 3.22% 直接放大单笔亏损。TP 不做约束（保留让利润奔跑逻辑）。
        """
        if self._adaptive_tp_sl_engine is None:
            return None
        try:
            ctx = self._adaptive_tp_sl_engine.build_context(symbol)
            adaptive = self._adaptive_tp_sl_engine.compute(
                symbol=symbol,
                entry_price=entry_price,
                direction=direction,
                current_price=current_price,
                apply_smoothing=False,
                strategy_name=strategy_name,
                **{k: v for k, v in ctx.items() if k != "symbol"},
            )
            if adaptive.get("stop_loss") and adaptive.get("take_profit"):
                precision = get_price_precision(symbol)
                adaptive_sl = adaptive["stop_loss"]
                mode = adaptive.get("protection_mode")
                # P1-4: 止损单向棘轮 —— 只允许相对信号 SL 收紧，禁止任何模式下改宽
                clipped_note = ""
                try:
                    if signal_stop_loss and signal_stop_loss > 0 and entry_price > 0:
                        norm_dir = DirectionUnifier.normalize(direction)
                        if norm_dir == "long":
                            bounded_sl = max(float(adaptive_sl), float(signal_stop_loss))
                        elif norm_dir == "short":
                            bounded_sl = min(float(adaptive_sl), float(signal_stop_loss))
                        else:
                            bounded_sl = float(adaptive_sl)
                        if abs(bounded_sl - float(adaptive_sl)) > entry_price * 1e-6:
                            clipped_note = (
                                f", signal_SL={signal_stop_loss} 约束: "
                                f"{adaptive_sl:.{precision}f} -> {bounded_sl:.{precision}f}（只紧不宽）"
                            )
                        adaptive_sl = bounded_sl
                except Exception as bound_err:
                    logger.debug(f"P1-4 SL tighten bound skipped for {symbol}: {bound_err}")
                logger.info(
                    f"AdaptiveTpSlEngine computed TP/SL for {symbol}: "
                    f"SL={adaptive_sl}, TP={adaptive['take_profit']} "
                    f"(mode={mode}){clipped_note}"
                )
                return round(adaptive_sl, precision), round(adaptive["take_profit"], precision)
        except Exception as e:
            logger.warning(f"AdaptiveTpSlEngine compute failed for {symbol}: {e}")
        return None

    def _adjust_tp_sl(self, symbol: str, entry_price: float, direction: str, stop_loss: float, take_profit: float, current_price: float = None, strategy_name: str = "") -> tuple:
        """P27: 完全重新计算TP/SL，不再依赖传入的旧值（可能来自错误方向）"""
        # P28: 归一化方向，避免 direction='buy'/'sell' 被 else 分支误判为 short
        try:
            direction = DirectionUnifier.normalize(direction)
        except Exception as e:
            logger.error(f"Direction normalization failed in _adjust_tp_sl (dir={direction}): {e}, aborting TP/SL recalculation")
            return None, None

        # 企业级：统一自适应止损止盈引擎兜底（注入后优先使用，融合波动率/市场状态/策略表现/盈亏）
        computed = self._compute_adaptive_tp_sl(symbol, entry_price, direction, current_price, strategy_name=strategy_name)
        if computed is not None:
            return computed

        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]
        slippage = tier_settings.get("slippage", 0.001)
        precision = get_price_precision(symbol)

        # P27: 使用entry_price作为基准，确保TP/SL方向正确
        # 不再使用传入的旧TP/SL值，而是从配置重新计算
        # 对于long: TP必须 > entry_price, SL必须 < entry_price
        # 对于short: TP必须 < entry_price, SL必须 > entry_price

        # 使用更大的margin确保TP/SL不会被市场波动立刻触发
        tp_pct = max(tier_settings.get("grid_spacing_min", 0.006) * 4, 0.02)  # 至少2%
        # P28: 止损间距设下限（至少0.3%），避免 grid_spacing_min 过小导致 SL 距离过近被判定无效
        sl_pct = max(tier_settings.get("grid_spacing_min", 0.006), 0.003)

        if direction == "long":
            # Long: TP在entry之上, SL在entry之下
            take_profit = calculate_take_profit(entry_price, "long", tp_pct, slippage, precision)
            stop_loss = calculate_stop_loss(entry_price, "long", sl_pct, slippage, precision)
            # 确保SL < TP
            if stop_loss >= take_profit:
                stop_loss = entry_price * 0.98
                take_profit = entry_price * 1.02
        else:
            # Short: TP在entry之下, SL在entry之上
            take_profit = calculate_take_profit(entry_price, "short", tp_pct, slippage, precision)
            stop_loss = calculate_stop_loss(entry_price, "short", sl_pct, slippage, precision)
            # 确保SL > TP
            if stop_loss <= take_profit:
                stop_loss = entry_price * 1.02
                take_profit = entry_price * 0.98

        # 如果current_price可用，确保TP/SL不低于/高于当前市价
        if current_price and current_price > 0:
            if direction == "long" and take_profit <= current_price:
                take_profit = current_price * (1 + tp_pct * 0.5)
                logger.debug(f"P27: TP adjusted for current price: {take_profit:.{precision}f}")
            elif direction == "short" and take_profit >= current_price:
                take_profit = current_price * (1 - tp_pct * 0.5)
                logger.debug(f"P27: TP adjusted for current price: {take_profit:.{precision}f}")

        return round(stop_loss, precision), round(take_profit, precision)

    async def _place_stop_loss(self, order_data: Dict[str, Any], stop_price: float, ticker: dict = None) -> bool:
        """放置止损。返回 True 表示成功，False 表示失败。"""
        symbol = order_data["symbol"]
        direction = order_data["direction"]
        quantity = order_data["quantity"]
        leverage = order_data["leverage"]

        # 账本一致性（修复4）：仅用「币数→张数」取整结果做最小手数判断，quantity 保持币数
        _sl_contracts = await critical_to_thread(self, self.okx_client.coin_to_contracts, symbol, quantity)
        contracts_check = await critical_to_thread(self, self.okx_client.round_quantity_to_lot, symbol, _sl_contracts)
        if contracts_check <= 0:
            logger.warning(f"Stop loss quantity too small for {symbol}, skipping")
            return False

        # 归一化方向：direction 可能是 long/short/buy/sell，统一转为 long/short
        if direction in ("buy", "sell"):
            pos_side = DirectionUnifier.to_pos_side(direction)
        else:
            pos_side = direction

        # P27: 预放置价格检查 - 复用调用方传入的 ticker，避免重复 REST 调用
        try:
            if ticker is None:
                ticker = await self.okx_client.get_ticker_async(symbol)
            if ticker:
                current_price = float(ticker.get("last", 0))
                if current_price > 0:
                    if DirectionUnifier.is_long(pos_side) and stop_price >= current_price:
                        # Long SL必须低于市价，调整到市价以下
                        old_sl = stop_price
                        stop_price = round(current_price * 0.98, get_price_precision(symbol))
                        logger.info(f"P27: SL adjusted for long {symbol}: {old_sl:.4f} -> {stop_price:.4f} (market={current_price:.4f})")
                    elif DirectionUnifier.is_short(pos_side) and stop_price <= current_price:
                        # Short SL必须高于市价，调整到市价以上
                        old_sl = stop_price
                        stop_price = round(current_price * 1.02, get_price_precision(symbol))
                        logger.info(f"P27: SL adjusted for short {symbol}: {old_sl:.4f} -> {stop_price:.4f} (market={current_price:.4f})")
        except Exception as e:
            logger.debug(f"SL price adjustment failed: {e}")

        # 优先使用 ConditionOrderManager 统一管理，避免双轨问题。
        # P0-fix: manager 返回 None/异常一律不再降级 direct-API——熔断、限流、
        # 立即触发保护等安全拒绝会被 fallback 绕过，且绕过 _active_orders 追踪
        # 会产生孤儿条件单（实测单日 68 次 fallback 双挂 SL）。失败交心跳自愈。
        if self._conditional_manager:
            try:
                result = await self._conditional_manager.place_stop_loss(
                    symbol=symbol, side=pos_side, quantity=quantity,
                    trigger_price=stop_price, leverage=leverage, is_new_position=True
                )
                if result:
                    logger.info(f"Stop loss placed via manager for {symbol}: {stop_price:.4f} (algoId={result})")
                    return True
                logger.warning(f"Stop loss declined by manager for {symbol} @ {stop_price:.4f} (skip/protect), no fallback")
                return False
            except Exception as e:
                logger.error(f"Stop loss via manager error for {symbol}: {e}")
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="tp_sl_warning",
                            message=f"{symbol} 止损管理器异常: {e}",
                            severity="WARNING",
                            symbol=symbol,
                            metadata={"stop_price": stop_price, "error": str(e)},
                        )
                    except Exception as e2:
                        logger.debug(f"Stop loss alert failed: {e2}")
                return False

        close_direction = "sell" if pos_side == "long" else "buy"
        # 条件单幂等键：算法单走 algoClOrdId，与主单区分，网络重试/重复放置可去重
        sl_clordid = ""
        if self._idempotency_enabled:
            sl_clordid = self._generate_idempotency_key(
                symbol, order_data.get("strategy_name", ""), "stop_loss"
            )
        try:
            result = await asyncio.wait_for(
                critical_to_thread(self, 
                    self.okx_client.place_order,
                    symbol=symbol,
                    side=close_direction,
                    order_type="conditional",
                    quantity=quantity,
                    leverage=leverage,
                    stop_price=stop_price,
                    reduce_only=True,
                    pos_side=pos_side,
                    conditional_type="stop_loss",
                    clOrdId=sl_clordid,
                ),
                timeout=self._exchange_api_timeout,
            )

            if result and not result.get("_failed", False):
                logger.info(f"Stop loss placed for {symbol}: {stop_price:.4f}")
                return True
            elif result and result.get("_failed"):
                logger.warning(f"Stop loss failed for {symbol}: {result.get('sMsg', '')}")
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            "stop_loss_failed",
                            f"Stop loss failed for {symbol} at {stop_price:.4f}: {result.get('sMsg', '')}",
                            severity="CRITICAL",
                            symbol=symbol,
                        )
                    except Exception as e:
                        logger.error(f"SL failed critical alert failed: {e}")
                return False
        except Exception as e:
            logger.error(f"Failed to place stop loss: {e}")
            if self._alert_manager:
                try:
                    await self._alert_manager.send_alert(
                        "stop_loss_failed",
                        f"Stop loss exception for {symbol} at {stop_price:.4f}: {e}",
                        severity="CRITICAL",
                        symbol=symbol,
                    )
                except Exception as e:
                    logger.error(f"Stop loss failure alert failed: {e}")
            return False
        return False

    async def _place_staged_take_profit(self, order_data: Dict[str, Any], base_tp_price: float, entry_price: float, ticker: dict = None) -> bool:
        """分段止盈（r142：pct 固定距离档位，配比默认 40/50/10），锁定利润防止回吐。返回 True 表示至少一档成功。"""
        symbol = order_data["symbol"]
        direction = order_data["direction"]
        total_quantity = order_data["quantity"]
        leverage = order_data["leverage"]
        success_count = 0

        # 归一化方向：direction 可能是 long/short/buy/sell，统一转为 long/short
        if direction in ("buy", "sell"):
            pos_side = DirectionUnifier.to_pos_side(direction)
        else:
            pos_side = direction

        # P0: 复用调用方传入的 ticker，避免重复 REST 调用
        current_price = entry_price
        try:
            if ticker is None:
                ticker = await self.okx_client.get_ticker_async(symbol)
            if ticker:
                current_price = float(ticker.get("last", entry_price))
        except Exception as e:
            logger.debug(f"Ticker query failed for staged TP {symbol}: {e}")

        # 根据当前市价修正 base_tp_price，避免 OKX 51279 "TP trigger price cannot be lower/higher than last price"
        precision = get_price_precision(symbol)
        if DirectionUnifier.is_long(pos_side) and base_tp_price <= current_price:
            # 多头止盈应高于市价，基于市价重新计算
            base_tp_price = round(current_price * 1.003, precision)  # 市价 + 0.3%
            logger.info(f"TP adjusted for long {symbol}: base TP raised to {base_tp_price} (market={current_price})")
        elif DirectionUnifier.is_short(pos_side) and base_tp_price >= current_price:
            # 空头止盈应低于市价
            base_tp_price = round(current_price * 0.997, precision)  # 市价 - 0.3%
            logger.info(f"TP adjusted for short {symbol}: base TP lowered to {base_tp_price} (market={current_price})")

        # 优先使用 ConditionOrderManager 统一管理
        if self._conditional_manager:
            try:
                placed_ids = await self._conditional_manager.place_staged_take_profit(
                    symbol=symbol, side=pos_side, total_quantity=total_quantity,
                    base_tp_price=base_tp_price, entry_price=entry_price, leverage=leverage
                )
                if placed_ids:
                    logger.info(f"Staged TP placed via manager for {symbol}: {len(placed_ids)} stages")
                    return True
                else:
                    logger.warning(f"Staged TP via manager returned no IDs for {symbol}, falling back to direct API")
            except Exception as e:
                logger.error(f"Staged TP via manager error for {symbol}: {e}, falling back to direct API")

        close_direction = DirectionUnifier.to_side(DirectionUnifier.opposite(pos_side))

        # r142（B3-P2）：档位价/配比统一由管理器 resolver 解析（pct 固定距离优先、ratio 回退）；
        # 管理器不可用或解析失败时退回旧硬编码 0.6/1.0/1.5×range。
        stages = None
        if self._conditional_manager is not None:
            try:
                stages = self._conditional_manager.resolve_staged_tp_levels(
                    entry_price, base_tp_price, pos_side
                )
            except Exception as e:
                logger.debug(f"resolve_staged_tp_levels failed for {symbol}: {e}")
        if not stages:
            if DirectionUnifier.is_long(pos_side):
                tp_range = base_tp_price - entry_price
                stages = [
                    (entry_price + tp_range * 0.6, 0.40, "near"),
                    (base_tp_price, 0.50, "mid"),
                    (entry_price + tp_range * 1.5, 0.10, "far"),
                ]
            else:
                tp_range = entry_price - base_tp_price
                stages = [
                    (entry_price - tp_range * 0.6, 0.40, "near"),
                    (base_tp_price, 0.50, "mid"),
                    (entry_price - tp_range * 1.5, 0.10, "far"),
                ]

        # P17: 逐档验证触发价是否高于当前市价（long）/低于市价（short），防止 sCode 51279
        guarded_stages = []
        for idx, (tp_price, ratio, stage_name) in enumerate(stages):
            if DirectionUnifier.is_long(pos_side):
                if tp_price <= current_price:
                    tp_price = round(current_price * (1.002 + 0.001 * idx), precision)
                    logger.debug(f"P17: {stage_name} adjusted to {tp_price} (was below market {current_price})")
            else:
                if tp_price >= current_price:
                    tp_price = round(current_price * (0.998 - 0.001 * idx), precision)
                    logger.debug(f"P17: {stage_name} adjusted to {tp_price} (was above market {current_price})")
            guarded_stages.append((tp_price, ratio, stage_name))
        stages = guarded_stages

        # 企业级：精确分配各档数量（前 N-1 档向下取整、最后一档剩余量），避免 TP 超挂
        if self._conditional_manager is not None:
            stage_qtys = self._conditional_manager.allocate_staged_quantities(
                symbol, total_quantity, [r for _, r, _ in stages]
            )
        else:
            stage_qtys = [total_quantity * r for _, r, _ in stages]

        for (tp_price, ratio, stage_name), stage_qty in zip(stages, stage_qtys):
            # 账本一致性（单位残留修复）：total_quantity 为币数，阶段仓位按币数计算，
            # 交由 place_order 内部统一 coin→contracts 转换；最小手数判断单独用张数取整结果。
            _stage_contracts = await critical_to_thread(self, self.okx_client.coin_to_contracts, symbol, stage_qty)
            contracts_check = await critical_to_thread(self, self.okx_client.round_quantity_to_lot, symbol, _stage_contracts, round_up=False)
            if contracts_check <= 0:
                logger.warning(f"Staged TP {stage_name} qty too small for {symbol}, skipping")
                continue

            try:
                # 分段止盈条件单幂等键：按阶段区分（near/mid/far）
                stage_clordid = ""
                if self._idempotency_enabled:
                    stage_clordid = self._generate_idempotency_key(
                        symbol, order_data.get("strategy_name", ""), f"tp_{stage_name}"
                    )
                result = await asyncio.wait_for(
                    critical_to_thread(self, 
                        self.okx_client.place_order,
                        symbol=symbol,
                        side=close_direction,
                        order_type="conditional",
                        quantity=stage_qty,
                        leverage=leverage,
                        stop_price=round(tp_price, precision),
                        reduce_only=True,
                        pos_side=pos_side,
                        conditional_type="take_profit",
                        clOrdId=stage_clordid,
                    ),
                    timeout=self._exchange_api_timeout,
                )
                if result and not result.get("_failed", False):
                    logger.info(f"Staged TP {stage_name} placed for {symbol}: {tp_price:.4f} ({ratio*100:.0f}%)")
                    success_count += 1
                elif result and result.get("_failed"):
                    logger.warning(f"Staged TP {stage_name} failed for {symbol}: {result.get('sMsg', '')}")
                    if self._alert_manager:
                        try:
                            await self._alert_manager.send_alert(
                                "take_profit_failed",
                                f"Staged TP {stage_name} failed for {symbol} at {tp_price:.4f}: {result.get('sMsg', '')}",
                                severity="WARNING",
                                symbol=symbol,
                            )
                        except Exception as e:
                            logger.debug(f"Staged TP {stage_name} alert failed: {e}")
            except Exception as e:
                logger.error(f"Failed to place staged TP {stage_name} for {symbol}: {e}")
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            "take_profit_failed",
                            f"Staged TP {stage_name} exception for {symbol} at {tp_price:.4f}: {e}",
                            severity="WARNING",
                            symbol=symbol,
                        )
                    except Exception as e2:
                        logger.debug(f"Staged TP exception alert failed: {e2}")
        return success_count > 0

