"""Spread, orderbook depth, pending tier orders, conditional orders placement."""
import asyncio
from datetime import datetime
from typing import Dict, Any, Optional, List
from loguru import logger
from kernel.direction_unifier import DirectionUnifier
from execution.order_lifecycle_manager import OrderPhase, OrderStatus
from utils.helpers import get_price_precision, validate_tp_sl_prices


class OrderPlacementMixin:
    """Spread, orderbook depth, pending tier orders, conditional orders placement."""

    async def _get_current_spread_pct(self, symbol: str) -> float:
        """P22-7: 获取当前买卖价差百分比
        
        Returns:
            价差百分比，获取失败返回0（表示价差未知，保守使用限价单）
        """
        try:
            # 优先使用异步版本避免阻塞事件循环
            ticker = await self.okx_client.get_ticker_async(symbol)
            if ticker:
                bid = float(ticker.get("bidPx", 0))
                ask = float(ticker.get("askPx", 0))
                if bid > 0 and ask > 0:
                    return (ask - bid) / bid
        except Exception as e:
            logger.debug(f"Spread calculation failed for {symbol}: {e}")
        return 0.0  # 价差未知，保守返回0

    async def _check_orderbook_depth(self, symbol: str, quantity: float, side: str,
                                     ref_price: Optional[float] = None) -> bool:
        """P2-盘口深度检查：判断盘口前 3 档流动性是否足够覆盖下单量。

        r151 L2（r133 §2.3）：下单前一次性快照或按名义额豁免——
        ref_price 有效且 quantity×ref_price 低于
        execution.orderbook_depth_exempt_notional_usd（默认 100.0）时直接放行，零 REST。
        ref_price 缺失/0 不豁免（防误放行），维持原 REST 兜底。

        Returns:
            True = 深度足够，可用限价单; False = 深度不足，建议市价单
        """
        try:
            if quantity <= 0:
                return True
            # r151 L2：小额名义豁免盘口 REST（深盘判断对低名义订单无经济意义）
            try:
                exempt_usd = float(
                    (self.config.get("execution", {}) or {}).get(
                        "orderbook_depth_exempt_notional_usd", 100.0
                    ) or 0.0
                )
            except (TypeError, ValueError, AttributeError):
                exempt_usd = 100.0
            if ref_price and ref_price > 0 and exempt_usd > 0 and quantity * ref_price < exempt_usd:
                return True
            # 直接调用异步 API 获取盘口
            path = f"/api/v5/market/books?instId={symbol}&sz=5"
            data = await self.okx_client._async_make_request("GET", path)
            if not data or data.get("code") != "0" or not data.get("data"):
                return True  # 获取失败，保守放行
            book = data["data"][0]
            bids = book.get("bids", [])
            asks = book.get("asks", [])
            # 取前 3 档累计量
            avail = 0.0
            levels = min(3, len(asks) if side in ("buy", "long") else len(bids))
            if side in ("buy", "long"):
                for i in range(levels):
                    avail += float(asks[i][1]) if i < len(asks) else 0
            else:
                for i in range(levels):
                    avail += float(bids[i][1]) if i < len(bids) else 0
            # 深度不足阈值：订单量 > 前3档总量的 50%
            return avail <= 0 or quantity <= avail * 0.5
        except Exception:
            return False  # 盘口深度未知，保守走市价单（fail-closed）

    def _build_pending_tier_prices(self, direction: str, pending_price: float, tier_count: int, spread: float) -> List[float]:
        """生成等位挂单分档价格列表（文档 5.3）。

        等位挂单铁则：趋势确认后不追行情，在支撑/压力位附近分档挂 maker 单等回踩/反弹。
        - 开多（long/buy）：锚点为支撑位，分档价自锚点向下逐档加深（更优价格、离市价更远）
        - 开空（short/sell）：锚点为压力位，分档价自锚点向上逐档抬高
        返回按「离市价由近到远」排序的挂单价，首档最接近锚点。
        """
        prices: List[float] = []
        d = str(direction).lower()
        for i in range(tier_count):
            if d in ("long", "buy"):
                p = pending_price * (1 - spread * i)
            else:
                p = pending_price * (1 + spread * i)
            prices.append(p)
        return prices

    async def _place_pending_tier_orders(self, order_data: Dict[str, Any], symbol: str, side: str,
                                         pos_side: str, quantity: float, leverage: int, order_type: str,
                                         strategy_name: str, signal_type: str, order_id: str,
                                         pending_price: float, clordid: str):
        """等位挂单分档：将仓位拆分为 2-3 档 post_only maker 单，挂在支撑/压力位附近。

        SL/TP 不在下单时立即挂出：分档单成交前仓位尚不存在，立即挂条件单会产生
        与未成交档错配的冗余止损单；成交后由 _track_active_orders 的成交回执桥 +
        止损管理器动态接管离场，故此处只挂 maker 限价单。
        """
        cfg = self.config.get("strategies", {}).get("trend", {})
        tier_count = max(2, int(cfg.get("pending_tier_count", 3)))
        spread = float(cfg.get("pending_tier_spread", 0.005))
        # 震荡期边缘（挂单间距翻倍）：策略层透传乘数，扩大每档间距以等更深回踩
        spread *= float(order_data.get("pending_spread_multiplier", 1.0) or 1.0)
        direction = str(order_data.get("direction", "long")).lower()

        prices = self._build_pending_tier_prices(direction, pending_price, tier_count, spread)

        # 均分数量：per_tier_qty 保持「币数」交给 place_order（place_order 内部统一
        # coin→contracts→lot 取整）。此处仅用张数做「是否够最小手数」的退化判断，
        # 避免币↔张往返转换引入浮点精度损失（3张↔0.03币往返会变成2.999…张）。
        per_tier_qty = quantity / tier_count
        _per_tier_contracts = await asyncio.to_thread(self.okx_client.coin_to_contracts, symbol, per_tier_qty)
        per_tier_contracts_check = await asyncio.to_thread(self.okx_client.round_quantity_to_lot, symbol, _per_tier_contracts)
        if per_tier_contracts_check <= 0:
            # 兜底：均分后不足最小手数，则退化为单档全量挂锚点
            per_tier_qty = quantity
            _full_contracts = await asyncio.to_thread(self.okx_client.coin_to_contracts, symbol, quantity)
            full_check = await asyncio.to_thread(self.okx_client.round_quantity_to_lot, symbol, _full_contracts)
            prices = [pending_price]
            if full_check <= 0:
                logger.warning(f"Pending tier quantity too small for {symbol}, skipping order")
                await self._reject_order_async(order_id, order_data)
                return

        placed = 0
        # P1-5: 批量下单 — 构建所有档位订单体，一次 API 调用发出
        is_spot = "-SWAP" not in symbol
        order_bodies = []  # (index, tier_price, tier_clordid, body_dict)
        for i, tier_price in enumerate(prices):
            # 每档唯一幂等键（clordid + 档位序号）
            tier_clordid = ""
            if self._idempotency_enabled:
                base = clordid or self._generate_idempotency_key(symbol, strategy_name, signal_type)
                # 预留档位后缀空间：base 满 32 位时若直接拼接再截断会吃掉后缀，
                # 导致各档 clordid 相同而被幂等去重跳过，故先截 base 再拼后缀。
                suffix = f"T{i + 1}"
                tier_clordid = f"{base[:32 - len(suffix)]}{suffix}"
                if self._check_idempotency(tier_clordid):
                    logger.info(f"Pending tier {i + 1} duplicate skipped for {symbol}: {tier_clordid}")
                    continue

            # post_only 单价格精度对齐
            try:
                tier_price = round(tier_price, get_price_precision(symbol))
            except Exception as e:
                logger.debug(f"post_only tier_price round failed for {symbol}: {e}")

            # 构建订单体（与 place_order 内部逻辑一致）
            contracts_qty = await asyncio.to_thread(self.okx_client.coin_to_contracts, symbol, per_tier_qty)
            rounded_qty = await asyncio.to_thread(self.okx_client.round_quantity_to_lot, symbol, contracts_qty, round_up=False)
            if rounded_qty <= 0:
                continue

            body = {
                "instId": symbol,
                "side": side,
                "ordType": "post_only",
                "sz": str(rounded_qty),
                "px": str(tier_price),
            }
            if is_spot:
                body["tdMode"] = "cash"
            else:
                body["tdMode"] = "isolated"
                body["lever"] = str(leverage)
                body["posSide"] = pos_side
            if tier_clordid:
                body["clOrdId"] = tier_clordid

            order_bodies.append((i, tier_price, tier_clordid, body))

        # 批量发送
        if order_bodies:
            batch_bodies = [item[3] for item in order_bodies]
            try:
                batch_results = await asyncio.to_thread(self.okx_client.place_batch_orders, batch_bodies)
            except Exception as e:
                logger.error(f"Pending tier batch order error for {symbol}: {e}")
                batch_results = [{"_failed": True, "sMsg": str(e)}] * len(order_bodies)

            # 处理每档结果
            for idx, (i, tier_price, tier_clordid, _) in enumerate(order_bodies):
                result = batch_results[idx] if idx < len(batch_results) else {"_failed": True, "sMsg": "No result"}
                is_failed = isinstance(result, dict) and result.get("_failed", False)
                exchange_order_id = result.get("ordId", "") if isinstance(result, dict) and not is_failed else ""

                if is_failed or not exchange_order_id:
                    msg = ""
                    if isinstance(result, dict):
                        msg = result.get("sMsg", "")
                    logger.warning(f"Pending tier {i + 1} rejected for {symbol}: {msg or result}")
                    continue

                placed += 1
                self._record_open_accepted(strategy_name)
                self._active_orders[exchange_order_id] = {
                    **order_data,
                    "status": "pending",
                    "exchange_order_id": exchange_order_id,
                    "filled_price": 0,
                    "create_time": datetime.now(),
                    "slippage_offset_applied": 0.0,
                    "clOrdId": tier_clordid,
                    "price": tier_price,
                    "quantity": per_tier_qty,
                    "pending_tier": True,
                    "pending_price": pending_price,
                    "tier_index": i + 1,
                }

                # 方案A：活跃订单落盘（pending tier，fill 回执丢失根因修复）
                self._persist_active_order(exchange_order_id, self._active_orders[exchange_order_id])

                if self._idempotency_enabled and tier_clordid:
                    self._record_idempotency_key(tier_clordid, exchange_order_id)

                await self._lifecycle_manager.set_exchange_order_id(order_id, exchange_order_id)

            if self._account_manager:
                self._account_manager.notify_order_placed(strategy_name, per_tier_qty * tier_price / max(leverage, 1))

            logger.info(
                f"Pending tier {i + 1}/{len(prices)}: {symbol} {direction} post_only @ {tier_price:.6f} "
                f"qty={per_tier_qty:.4f} (anchor={pending_price})"
            )

        if placed > 0:
            await self._lifecycle_manager.update_status(order_id, OrderStatus.PENDING, OrderPhase.TRACKING)
            if self._risk_gate is not None:
                try:
                    self._risk_gate.record_trade()
                except Exception as _rg_err:
                    logger.debug(f"RiskGate record_trade error in pending tier: {_rg_err}")
            if order_id:
                await self._order_queue.update_order_status(order_id, "executed")
            logger.info(f"Pending tier orders placed for {symbol}: {placed}/{len(prices)} tiers (anchor={pending_price})")
        else:
            logger.warning(f"All pending tiers failed for {symbol}, no order placed")
            await self._reject_order_async(order_id, order_data)

    async def _place_conditional_orders(self, order_data: Dict[str, Any], order_id: str, prefetched_ticker: Optional[Dict[str, Any]] = None) -> Dict[str, bool]:
        """放置条件单（TP/SL）。返回 {"tp_placed": bool, "sl_placed": bool, "error": str|None}"""
        result = {"tp_placed": False, "sl_placed": False, "error": None}
        stop_loss = order_data.get("stop_loss")
        take_profit = order_data.get("take_profit")
        # 修复2：entry_price 优先取成交回报价（下单回报的 avgPx/fillPx，已由调用方回写为 entry_price），
        # 其次取真实下单价（含滑点调整的 price），避免用信号原始 price 计算 TP/SL 导致挂错侧。
        entry_price = order_data.get("entry_price") or order_data.get("price")
        direction = order_data.get("direction")
        symbol = order_data.get("symbol")

        # S3: AdaptiveTpSlEngine 主计算路径（开关默认关闭）。
        # 开启后，引擎以 entry_price/direction + 市场状态上下文计算 TP/SL 并覆盖策略传入值，
        # 即使策略未显式传入 TP/SL，也能为开仓补齐保护（而非仅在下方校验失败时兜底）。
        if self._adaptive_tp_sl_enabled and entry_price and symbol:
            try:
                adaptive_direction = DirectionUnifier.normalize(direction)
            except Exception as e:
                logger.debug(f"Adaptive TP/SL direction normalization failed: {e}")
                adaptive_direction = None
            if adaptive_direction in ("long", "short"):
                # P1-4: 传入信号层 SL 作为收紧锚点，自适应引擎只许收紧不许改宽
                computed = self._compute_adaptive_tp_sl(
                    symbol, entry_price, adaptive_direction,
                    signal_stop_loss=stop_loss,
                )
                if computed is not None:
                    stop_loss, take_profit = computed
                    order_data["direction"] = adaptive_direction
                    order_data["stop_loss"] = stop_loss
                    order_data["take_profit"] = take_profit

        if stop_loss and take_profit and entry_price:
            try:
                ticker = prefetched_ticker if prefetched_ticker else await self.okx_client.get_ticker_async(symbol)
            except Exception as e:
                logger.debug(f"Ticker query failed for {symbol} during TP/SL validation: {e}")
                ticker = prefetched_ticker
            last = ticker.get("last") if ticker else None
            try:
                current_price = float(last)
            except (TypeError, ValueError):
                current_price = None
            # 数值防御：None/NaN/非正 一律回退到 entry_price，避免 float(None) 抛错被
            # 外层误判整单失败触发重试/FAILED 状态。
            if current_price is None or current_price != current_price or current_price <= 0:
                current_price = entry_price

            # P26: 归一化方向，direction 可能是 long/short/buy/sell
            # TP/SL 必须与开仓方向一致，不能以交易所持仓为准：
            # 1) 新开仓在订单成交前查不到持仓；
            # 2) 双向持仓模式下同一 symbol 可能同时存在 long+short 两笔持仓，
            #    遍历取第一笔会拿到错误方向。
            # 因此直接使用订单自身的开仓方向（_execute_order 已解析 close/pos_side）。
            try:
                verified_direction = DirectionUnifier.normalize(direction)
            except Exception as e:
                logger.error(f"Direction normalization failed for {symbol} (dir={direction}): {e}, aborting TP/SL placement")
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="tp_sl_error",
                            message=f"{symbol} TP/SL方向归一化失败，止盈止损挂单已跳过: {e}",
                            severity="WARNING",
                            symbol=symbol,
                            metadata={"direction": direction, "error": str(e)},
                        )
                    except Exception as e2:
                        logger.debug(f"TP/SL direction normalization alert failed: {e2}")
                return
            order_data["direction"] = verified_direction

            # P17: 使用实际市场价而非订单限价作为TP/SL验证基准
            # 订单限价可能与实际成交价有偏差（滑点），导致TP在错误一侧
            # 例如：long限价0.0789，成交价0.0799，TP=0.0795会低于成交价被拒
            ref_price = current_price if current_price > 0 else entry_price

            validation = validate_tp_sl_prices(ref_price, verified_direction, take_profit, stop_loss, current_price)

            if not validation["valid"]:
                logger.warning(f"TP/SL validation failed for {symbol} (dir={verified_direction}): {validation['errors']}")
                # P18-3: 传入current_price，确保调整后的TP/SL不低于/高于当前市价
                stop_loss, take_profit = self._adjust_tp_sl(symbol, entry_price, verified_direction, stop_loss, take_profit, current_price)
                if stop_loss is None or take_profit is None:
                    logger.error(f"TP/SL recalculation failed for {symbol} (invalid direction), using fallback SL")
                    if self._alert_manager:
                        try:
                            await self._alert_manager.send_alert(
                                alert_type="tp_sl_error",
                                message=f"{symbol} TP/SL重算失败，降级到固定止损",
                                severity="WARNING",
                                symbol=symbol,
                                metadata={"direction": verified_direction, "entry_price": entry_price},
                            )
                        except Exception as e2:
                            logger.debug(f"TP/SL recalculation alert failed: {e2}")
                    fallback_sl_pct = 0.15
                    precision = get_price_precision(symbol)
                    if verified_direction == "long":
                        stop_loss = round(ref_price * (1 - fallback_sl_pct), precision)
                    else:
                        stop_loss = round(ref_price * (1 + fallback_sl_pct), precision)
                    take_profit = None
                else:
                    logger.info(f"Adjusted TP/SL: SL={stop_loss:.4f}, TP={take_profit:.4f}")

                # P25: 调整后重新验证，确保调整后的值有效
                if stop_loss and take_profit:
                    re_validation = validate_tp_sl_prices(ref_price, verified_direction, take_profit, stop_loss, current_price)
                    if not re_validation["valid"]:
                        logger.error(
                            f"P26: TP/SL still invalid after adjustment for {symbol}: "
                            f"{re_validation['errors']}, skipping conditional order placement"
                        )
                        if self._alert_manager:
                            try:
                                await self._alert_manager.send_alert(
                                    alert_type="tp_sl_error",
                                    message=f"{symbol} TP/SL调整后仍无效，止盈止损挂单已跳过: {re_validation['errors']}",
                                    severity="WARNING",
                                    symbol=symbol,
                                    metadata={"errors": re_validation['errors'], "ref_price": ref_price},
                                )
                            except Exception as e2:
                                logger.debug(f"TP/SL re-validation alert failed: {e2}")
                        # P0-3: 降级方案 — TP 跳过，但用固定宽幅止损保护持仓
                        fallback_sl_pct = 0.15
                        precision = get_price_precision(symbol)
                        if verified_direction == "long":
                            fallback_sl = round(ref_price * (1 - fallback_sl_pct), precision)
                        else:
                            fallback_sl = round(ref_price * (1 + fallback_sl_pct), precision)
                        stop_loss = fallback_sl
                        take_profit = None
                        logger.warning(
                            f"P0-3: TP/SL degradation for {symbol}: using fallback SL={fallback_sl:.6f} "
                            f"(ref={ref_price:.6f}, -{fallback_sl_pct:.0%}), TP skipped"
                        )
                    else:
                        for warning in re_validation["warnings"]:
                            logger.warning(f"TP/SL warning for {symbol}: {warning}")
            else:
                for warning in validation["warnings"]:
                    logger.warning(f"TP/SL warning for {symbol}: {warning}")

        if stop_loss or take_profit:
            # P0: TP/SL 并行放置 + ticker 复用，消除子函数内的重复 REST 调用
            sl_task = self._place_stop_loss(order_data, stop_loss, ticker=ticker) if stop_loss else None
            tp_task = self._place_staged_take_profit(order_data, take_profit, entry_price, ticker=ticker) if take_profit else None
            if sl_task and tp_task:
                sl_result, tp_result = await asyncio.gather(sl_task, tp_task, return_exceptions=True)
                if isinstance(sl_result, Exception):
                    logger.error(f"SL placement exception for {symbol}: {sl_result}")
                    result["sl_placed"] = False
                else:
                    result["sl_placed"] = sl_result
                if isinstance(tp_result, Exception):
                    logger.error(f"TP placement exception for {symbol}: {tp_result}")
                    result["tp_placed"] = False
                else:
                    result["tp_placed"] = tp_result
            elif sl_task:
                result["sl_placed"] = await sl_task
            elif tp_task:
                result["tp_placed"] = await tp_task

        # P0-条件单放置验证：如果 TP/SL 都失败，记录错误并告警
        if stop_loss and not result["sl_placed"]:
            result["error"] = "stop_loss_failed"
            logger.error(f"Stop loss placement FAILED for {symbol} (order {order_id})")
        if take_profit and not result["tp_placed"]:
            result["error"] = (result["error"] + "_" if result["error"] else "") + "take_profit_failed"
            logger.error(f"Take profit placement FAILED for {symbol} (order {order_id})")

        return result

