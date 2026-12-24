"""Entry price cache, active order tracking loop."""
import asyncio
import json
import os
import time
from datetime import datetime
from typing import Any, Dict

from loguru import logger

from kernel.direction_unifier import DirectionUnifier
from kernel.mini_backtester import get_mini_backtester, TradeRecord as MiniTradeRecord
from kernel.unified_layer import EventType
from data.sqlite_storage import TradeRecord
from execution.agi_signal_guard import agi_order_context
from execution.order_lifecycle_manager import OrderPhase, OrderStatus


def _merge_close_totals(open_rec, pnl: float, fee: float,
                        slippage: float, spread: float):
    """末次全平并入此前部分平仓的累计值，返回 (pnl, fees, slippage, spread, margin)。

    P2-1 的部分平仓把已实现盈亏累加进 open 记录（quantity 递减），但旧的全平分支只写
    最后一笔——前面各刀的 pnl/fees/滑点全部丢失（r120 结单链缺口）。此处按记录现值累加；
    open_rec 为空时退化为本次切片值，margin 供 pnl_percent 用整仓保证金作分母。
    """
    def _num(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    if not open_rec:
        return float(pnl), float(fee), float(slippage), float(spread), 0.0
    return (float(pnl) + _num(open_rec.get("pnl")),
            float(fee) + _num(open_rec.get("fees")),
            float(slippage) + _num(open_rec.get("slippage_cost")),
            float(spread) + _num(open_rec.get("spread_cost")),
            _num(open_rec.get("margin")))



class OrderTrackingMixin:
    """Entry price cache, active order tracking loop."""

    def _load_entry_price_cache(self):
            """P26: 从文件加载持久化的entry_price缓存"""
            try:
                if os.path.exists(self._entry_price_cache_file):
                    with open(self._entry_price_cache_file, 'r') as f:
                        data = json.load(f)
                        # 只加载TTL内的缓存（网络降级时使用更长的TTL）
                        ttl = self._entry_price_cache_ttl_degraded  # 启动时用降级TTL
                        now = time.time()
                        for symbol, entry in data.items():
                            if now - entry.get("cached_at", 0) < ttl:
                                self._entry_price_cache[symbol] = entry
                        if self._entry_price_cache:
                            logger.info(f"P26: Loaded {len(self._entry_price_cache)} entry_price cache entries from file")
            except Exception as e:
                logger.debug(f"P26: Failed to load entry_price cache file: {e}")

    def _save_entry_price_cache(self):
            """P26: 持久化entry_price缓存到文件"""
            try:
                os.makedirs(os.path.dirname(self._entry_price_cache_file), exist_ok=True)
                with open(self._entry_price_cache_file, 'w') as f:
                    json.dump(self._entry_price_cache, f)
            except Exception as e:
                logger.debug(f"P26: Failed to save entry_price cache: {e}")

    def _get_entry_price_cache_ttl(self) -> float:
            """P26: 根据网络状态返回合适的缓存TTL"""
            try:
                if hasattr(self.okx_client, 'is_network_degraded') and self.okx_client.is_network_degraded:
                    return self._entry_price_cache_ttl_degraded
            except Exception as e:
                logger.debug(f"Entry price cache TTL degraded check failed: {e}")
            return self._entry_price_cache_ttl

    def _get_entry_price_cache_ttl_for_source(self, source: str = "") -> float:
            """P27: 根据entry_price来源返回合适的TTL
            - position: 从交易所持仓avgPx获取，1小时TTL（avgPx不会变）
            - 其他来源: 使用默认TTL
            """
            if source == "position":
                return self._entry_price_cache_ttl_position
            return self._get_entry_price_cache_ttl()

    def _resolve_track_direction(self, order_info: Dict[str, Any]) -> str:
            """将 order_info 中的 direction 解析为 'long' 或 'short'

            处理 'close' 方向：根据 reduce_only 标记和 pos_side 推断实际方向。
            平仓信号的方向是持仓方向的反方向。
            """
            direction = order_info.get("direction", "long")
            if direction in ("long", "short"):
                return direction
            if direction in ("buy",):
                return "long"
            if direction in ("sell",):
                return "short"
            # direction == "close" 或其他未知值
            pos_side = order_info.get("pos_side", "")
            if pos_side in ("long", "short"):
                # close 信号：平仓方向与持仓方向相反
                return "short" if pos_side == "long" else "long"
            # 最后兜底：从 reduce_only + side 推断
            if order_info.get("reduce_only", False):
                side = order_info.get("side", "")
                if side == "buy":
                    return "short"  # 买入平仓 = 平空仓
                if side == "sell":
                    return "long"   # 卖出平仓 = 平多仓
            # 完全无法推断，默认 long
            logger.debug(f"Cannot resolve track direction from order_info: direction={direction}, pos_side={pos_side}, defaulting to long")
            return "long"

    async def _order_fill_via_ledger(self, runtime, exchange_order_id: str,
                                     order_status: Dict[str, Any],
                                     fill_data: Dict[str, Any]) -> str:
        """r228: 普通 order_tracking 的已成交平仓单先认领持久 ledger，再交 Journal。"""
        from data.fill_ledger import okx_fill_key

        symbol = str(fill_data.get("symbol") or "")
        trade_id = str(order_status.get("tradeId") or order_status.get("ordId")
                       or order_status.get("uTime") or exchange_order_id)
        key = okx_fill_key({"ordId": exchange_order_id, "tradeId": trade_id})
        try:
            created, row = runtime.ledger.enqueue_claim(
                key, symbol=symbol, source="order_tracking",
                gross=float(order_status.get("pnl") or 0),
                fee=abs(float(fill_data.get("fees") or 0)),
                size=float(order_status.get("accFillSz") or 0),
                px=float(fill_data.get("price") or 0),
                ord_id=exchange_order_id, trade_id=trade_id,
                bill_ts_ms=int(order_status.get("uTime") or order_status.get("cTime") or 0),
                coin_qty=float(fill_data.get("quantity") or 0),
                payload={"op": "fill", "fill_data": fill_data},
                strategy_name=str(fill_data.get("strategy_name") or ""),
                direction=str(fill_data.get("direction") or ""),
                exit_reason=str(fill_data.get("exit_reason") or ""))
            if not created:
                if row.get("_coverage_conflict"):
                    # r245: detail fills exist for this order but do not equal the
                    # aggregate yet. Never add the aggregate on top; the fill
                    # completeness sweep will claim the remaining authoritative fills.
                    logger.warning(
                        f"r245 order_tracking aggregate coverage pending: {symbol} "
                        f"ordId={exchange_order_id} {row.get('_coverage_conflict')}")
                    return "coverage_pending"
                status = str(row.get("status") or "")
                if status in ("pending", "journal_applied") and not row.get("group_id"):
                    return await runtime.resume(row["claim_key"])
                logger.info(
                    f"r228 order_tracking fill duplicate skipped: {symbol} ordId={exchange_order_id} "
                    f"status={status or 'duplicate'}")
                return status or "duplicate"
            return await runtime.resume(key)
        except Exception as e:
            logger.error(f"r228 order_tracking fill ledger claim failed {symbol} {exchange_order_id}: {e}")
            return "error"

    async def _track_active_orders(self):
            orders_to_remove = []

            for exchange_order_id, order_info in list(self._active_orders.items()):
                try:
                    order_status = await asyncio.wait_for(
                        asyncio.to_thread(self.okx_client.get_order, order_info["symbol"], exchange_order_id),
                        timeout=self._exchange_api_timeout
                    )

                    if order_status:
                        state = order_status.get("state", "")
                        strategy_name = order_info.get("strategy_name", "grid")
                        symbol = order_info.get("symbol", "")
                        quantity = order_info.get("quantity", 0)
                        price = order_info.get("price", 0)
                        leverage = order_info.get("leverage", 1)
                        margin_used = quantity * price / leverage

                        # 等位/post_only 挂单超时重评撤单（文档 5.3），避免僵尸挂单
                        is_post_only = order_info.get("pending_tier") or order_info.get("order_type") == "post_only"
                        if is_post_only and state in ("live", "partially_filled"):
                            if order_info.get("pending_tier"):
                                timeout_sec = float(self.config.get("strategies", {}).get("trend", {}).get("pending_timeout_seconds", 1800))
                                timeout_reason = "pending_tier_timeout"
                            else:
                                timeout_sec = float(self.config.get("execution", {}).get("post_only_timeout_sec", 60.0))
                                timeout_reason = "post_only_timeout"
                            create_time = order_info.get("create_time")
                            elapsed = (datetime.now() - create_time).total_seconds() if isinstance(create_time, datetime) else 0.0
                            if elapsed > timeout_sec:
                                logger.info(
                                    f"{timeout_reason}: {exchange_order_id} {order_info.get('symbol')} "
                                    f"live {elapsed:.0f}s > {timeout_sec:.0f}s, cancelling"
                                )
                                cancelled = False
                                try:
                                    if self._check_cancel_allowed(order_info.get("symbol", "")):
                                        cancel_res = await asyncio.wait_for(
                                            asyncio.to_thread(self.okx_client.cancel_order, order_info.get("symbol", ""), exchange_order_id),
                                            timeout=self._exchange_api_timeout
                                        )
                                        if cancel_res and not cancel_res.get("_failed", False):
                                            self._record_cancel(order_info.get("symbol", ""))
                                            cancelled = True
                                except Exception as e:
                                    logger.error(f"{timeout_reason} cancel error for {exchange_order_id}: {e}")
                                if cancelled:
                                    if self._account_manager:
                                        self._account_manager.notify_order_canceled(strategy_name, margin_used)
                                    # P3 埋点：post_only/等位挂单超时撤单 → 发布 ORDER_CANCELLED
                                    self._publish_event(EventType.ORDER_CANCELLED, {
                                        "symbol": order_info.get("symbol", ""),
                                        "exchange_order_id": exchange_order_id,
                                        "strategy_name": strategy_name,
                                        "reason": timeout_reason,
                                        "trace_id": order_info.get("trace_id", ""),
                                    })
                                    # P0-2: 撤单解锁資金
                                    self._unlock_order_locked_funds(exchange_order_id, order_info.get("symbol", ""))
                                    await self._lifecycle_manager.update_status(order_info.get("order_id"), OrderStatus.CANCELLED)
                                    # 终态未成交：清理 pending_fill 并丢弃延后载荷；若有成交则按成交量转正
                                    _acc_raw = float(order_status.get("accFillSz", "0") or 0)
                                    if _acc_raw > 0:
                                        # #426: 超时撤单若已有部分成交，回写币数成交量供终态落盘
                                        order_info["filled_quantity"] = await asyncio.to_thread(
                                            self.okx_client.contracts_to_coins, symbol, _acc_raw
                                        )
                                        self._promote_pending_fill_record(exchange_order_id, _acc_raw, float(order_status.get("avgPx", "0") or 0), order_info)
                                    else:
                                        self._close_pending_fill_record(exchange_order_id, timeout_reason)
                                    self._deferred_store().pop(exchange_order_id, None)
                                    orders_to_remove.append(exchange_order_id)
                                    continue
                            elif state == "live":  # O4b: 未超时则尝试贴触价 amend（入场 post_only）
                                await self._try_amend_post_only_to_touch(exchange_order_id, order_info)

                        # ── 生产级：部分成交检测与处理 ──
                        if state == "partially_filled":
                            # OKX 累计成交量字段为 accFillSz（合约张数）；fillSz 非 get_order 返回字段，误用会恒为 0
                            filled_qty = float(order_status.get("accFillSz", "0") or 0)
                            filled_price = float(order_status.get("avgPx", "0") or 0)
                            # #426: 部分成交即回写已成交币数，撤单/终止时终态落盘不丢成交量
                            order_info["filled_quantity"] = await asyncio.to_thread(
                                self.okx_client.contracts_to_coins, symbol, filled_qty
                            )
                            # total_qty 必须与 filled_qty 同为合约张数（_handle_partial_fill 的 remaining_qty 按张数换算回币数）
                            _sz_raw = order_status.get("sz")
                            if _sz_raw:
                                total_qty = float(_sz_raw)
                            else:
                                total_qty = await asyncio.to_thread(self.okx_client.coin_to_contracts, symbol, quantity)
                            if total_qty <= 0:
                                total_qty = await asyncio.to_thread(self.okx_client.coin_to_contracts, symbol, quantity)

                            logger.info(
                                f"Order partially filled: {exchange_order_id} "
                                f"{order_info.get('symbol')} filled={filled_qty}/{total_qty}"
                            )

                            # 处理部分成交
                            resolved = await self._handle_partial_fill(
                                exchange_order_id, order_info,
                                filled_qty, total_qty, filled_price
                            )
                            if resolved:
                                # 部分成交已处理，如果已全部成交则继续处理
                                if filled_qty >= total_qty * 0.999:
                                    # 接近全部成交，按filled处理
                                    state = "filled"
                                else:
                                    orders_to_remove.append(exchange_order_id)
                                    continue

                        if state == "filled":
                            filled_price = float(order_status.get("avgPx", "0") or 0)
                            order_info["filled_price"] = filled_price
                            order_info["status"] = "filled"

                            await self._lifecycle_manager.record_fill(order_info.get("order_id"), filled_price, order_info.get("quantity", 0))
                            await self._lifecycle_manager.update_status(order_info.get("order_id"), OrderStatus.FILLED, OrderPhase.SETTLEMENT)

                            # P1 埋点：成交 → 发布 ORDER_FILLED；平仓/减仓 → 再发布平仓事件
                            _fill_symbol = order_info.get("symbol", "")
                            _fill_reduce = bool(order_info.get("reduce_only", False))
                            _fill_sig = str(order_info.get("signal_type", "")).lower()
                            _acc_fill = float(order_status.get("accFillSz", "0") or 0)
                            _fill_filled_qty = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, _acc_fill) if _acc_fill > 0 else 0.0
                            # 成交确认：补挂延后的 TP/SL（按实际成交张数校准），并转正 pending_fill 记录
                            self._flush_deferred_conditional(exchange_order_id, _acc_fill)
                            _fill_payload = {
                                "symbol": _fill_symbol,
                                "exchange_order_id": exchange_order_id,
                                "direction": order_info.get("direction", ""),
                                "pos_side": order_info.get("pos_side", ""),
                                "signal_type": order_info.get("signal_type", ""),
                                "strategy_name": strategy_name,
                                "quantity": order_info.get("quantity", 0),
                                "filled_qty": _fill_filled_qty if _fill_filled_qty > 0 else order_info.get("quantity", 0),
                                "filled_price": filled_price,
                                "reduce_only": _fill_reduce,
                                "trace_id": order_info.get("trace_id", ""),
                            }
                            self._publish_event(EventType.ORDER_FILLED, _fill_payload)
                            if _fill_reduce:
                                if "stop_loss" in _fill_sig or "sl" in _fill_sig:
                                    _close_evt = EventType.STOP_LOSS_TRIGGERED
                                elif "take_profit" in _fill_sig or "tp" in _fill_sig:
                                    _close_evt = EventType.TAKE_PROFIT_TRIGGERED
                                else:
                                    _close_evt = EventType.POSITION_CLOSED
                                self._publish_event(_close_evt, _fill_payload)

                            # Phase 1: 成交回执桥 — 通知策略（ghost_close 专项，仅观察不改仓）
                            _acc_fill_full = float(order_status.get("accFillSz", "0") or 0)
                            filled_qty = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, _acc_fill_full) if _acc_fill_full > 0 else 0.0
                            if filled_qty <= 0:
                                filled_qty = quantity
                            elif filled_qty > quantity:
                                quantity = filled_qty  # r180：reduceOnly 平仓进位超量，按实际成交币数记账
                            # #426: 币数成交量回写 order_info —— 终态落盘 _persist_order_terminal 从这里取数
                            order_info["filled_quantity"] = filled_qty
                            self._notify_fill_callbacks({
                                "symbol": order_info.get("symbol", ""),
                                "direction": order_info.get("direction", ""),
                                "pos_side": order_info.get("pos_side", ""),
                                "signal_type": order_info.get("signal_type", ""),
                                "strategy_name": strategy_name,
                                "filled_qty": filled_qty,
                                "avg_price": filled_price,
                                "quantity": quantity,
                                "clOrdId": order_info.get("clOrdId", ""),
                                "exchange_order_id": exchange_order_id,
                                "reduce_only": order_info.get("reduce_only", False),
                            })
                            # P0-9: 成交后清除持仓缓存，确保下次查询获取最新状态
                            self._invalidate_positions_cache()

                            # L1: 成交后异步 verify 杠杆（仅开仓单，限流；失败不影响交易）
                            if not _fill_reduce:
                                try:
                                    _lev = int(order_info.get("leverage") or 0)
                                except (TypeError, ValueError):
                                    _lev = 0
                                _lev_key = f"{_fill_symbol}_{order_info.get('pos_side') or 'any'}"
                                if _lev > 0 and self._leverage_verify_due(_lev_key):
                                    self._spawn_background(
                                        self._verify_leverage_after_fill(
                                            _fill_symbol, order_info.get("pos_side"), _lev),
                                        name=f"lev_verify_{_lev_key}",
                                    )

                            # 使用 OKX 返回的真实手续费
                            actual_fee = abs(float(order_status.get("fee", "0"))) if order_status.get("fee") else filled_price * quantity * 0.0005

                            if self._account_manager:
                                self._account_manager.notify_order_filled(strategy_name, margin_used)

                            # P0-2 / 台账 #422: 成交后锁定资金转为已用（走解析器；池侧未加锁则不虚增 used）
                            if self._capital_manager is not None:
                                self._settle_order_lock_on_fill(exchange_order_id, symbol)

                            # 记录成交质量（滑点统计）
                            if self._fill_quality_tracker:
                                expected_px = order_info.get("price", price)
                                # side 和 order_type 从 order_info 获取，避免未定义错误
                                direction_norm = self._resolve_track_direction(order_info)
                                fill_side = DirectionUnifier.to_side(direction_norm)
                                order_type_norm = order_info.get("type", order_info.get("order_type", "market"))
                                self._fill_quality_tracker.record_fill(
                                    order_id=exchange_order_id,
                                    symbol=order_info["symbol"],
                                    strategy_name=strategy_name,
                                    side=fill_side,
                                    expected_price=float(expected_px),
                                    filled_price=filled_price,
                                    quantity=quantity,
                                    order_type=order_type_norm,
                                    slippage_tolerance=self._slippage_tolerance,
                                )

                            # 滑点优化器自适应学习：记录实际成交滑点
                            if self._slippage_optimizer:
                                try:
                                    expected_px = float(order_info.get("price", price))
                                    direction_norm = self._resolve_track_direction(order_info)
                                    fill_side = DirectionUnifier.to_side(direction_norm)
                                    offset = order_info.get("slippage_offset_applied", 0.0)
                                    symbol = order_info.get("symbol", "")
                                    self._slippage_optimizer.record_fill_slippage(
                                        symbol=symbol,
                                        side=fill_side,
                                        order_type=order_info.get("order_type", "limit"),
                                        expected_price=expected_px,
                                        filled_price=filled_price,
                                        quantity=quantity,
                                        offset_applied=float(offset),
                                    )
                                except Exception as e:
                                    logger.debug(f"SlippageOptimizer fill recording skipped: {e}")

                            # 记录算法执行质量（到达价格滑点/实现缺口等）
                            if self._execution_quality_monitor:
                                try:
                                    exp_px = float(order_info.get("price", price))
                                    # fill_side 独立计算，避免 tracker/optimizer 均未注入时 NameError
                                    eq_direction_norm = self._resolve_track_direction(order_info)
                                    eq_fill_side = DirectionUnifier.to_side(eq_direction_norm)
                                    actual_commission = abs(float(order_status.get("fee", "0"))) if order_status.get("fee") else filled_price * quantity * 0.0005
                                    self._execution_quality_monitor.record_execution(
                                        symbol=order_info["symbol"],
                                        side=eq_fill_side,
                                        quantity=quantity,
                                        execution_price=filled_price,
                                        arrival_price=exp_px,
                                        decision_price=exp_px,
                                        commission=actual_commission,
                                        strategy=strategy_name,
                                        filled=True,
                                        fill_quantity=quantity,
                                    )
                                except Exception as e:
                                    logger.debug(f"Execution quality recording skipped: {e}")

                            # ── 资金磨损分析：记录手续费 + 滑点 ──
                            if self._attrition_analyzer:
                                try:
                                    symbol_order = order_info.get("symbol", "")
                                    direction_norm = self._resolve_track_direction(order_info)
                                    fill_side = DirectionUnifier.to_side(direction_norm)
                                    trade_value = quantity * filled_price
                                    # 记录手续费
                                    expected_px = float(order_info.get("price", price))
                                    is_maker = order_info.get("order_type", "limit") == "limit"
                                    self._attrition_analyzer.record_fee(
                                        symbol_order, strategy_name, actual_fee,
                                        trade_value, fill_side, is_maker=is_maker
                                    )
                                    # 记录滑点
                                    if expected_px > 0 and filled_price > 0:
                                        self._attrition_analyzer.record_slippage(
                                            symbol_order, strategy_name,
                                            expected_px, filled_price, quantity, fill_side
                                        )
                                    # 更新自适应费率
                                    self._attrition_analyzer.update_adaptive_fee(
                                        actual_fee, trade_value, is_maker
                                    )
                                except Exception as e:
                                    logger.debug(f"Attrition recording skipped: {e}")

                            # 先判断是否为平仓信号（避免 close 信号被错误开仓）
                            close_signal_types = ["stop_loss", "take_profit", "close", "reduce", "liquidation", "margin_call", "exit", "trailing", "tp"]
                            sig_type_lower = str(order_info.get("signal_type", "")).lower()
                            is_close_order = any(st in sig_type_lower for st in close_signal_types)

                            symbol_order = order_info.get("symbol", "")

                            if is_close_order:
                                # 平仓单 direction=被平持仓方向（pos_side 优先）；退化为下单 side 时取反向持仓
                                direction = order_info.get("pos_side", "")
                                if direction not in ("long", "short"):
                                    # 兜底：_resolve_track_direction 返回下单 side（long/short 编码），
                                    # 平仓时被平的持仓方向与之相反（平多=sell→short 编码 → 持仓 long）
                                    direction = self._resolve_track_direction(order_info)
                                    direction = "short" if direction == "long" else "long"
                                okx_pnl = float(order_status.get("pnl", "0")) if order_status.get("pnl") else 0

                                # 获取正确的入场价：优先从trade_journal获取，其次从数据库open记录精确查询
                                entry_price = None
                                open_trade_id = None
                                open_rec = None

                                # P25: 路径0 - 检查entry_price缓存，避免重复无效查询
                                cache_entry = self._entry_price_cache.get(symbol_order)
                                cache_source = cache_entry.get("source", "") if cache_entry else ""
                                cache_ttl = self._get_entry_price_cache_ttl_for_source(cache_source)
                                if cache_entry and (time.time() - cache_entry["cached_at"]) < cache_ttl:
                                    entry_price = cache_entry["entry_price"]
                                    logger.debug(f"P27: Using cached entry_price={entry_price:.4f} for {symbol_order} (ttl={cache_ttl}s, source={cache_source})")

                                # 路径1: 从trade_journal内存中的_open_positions获取
                                if not entry_price and self._trade_journal and symbol_order in self._trade_journal._open_positions:
                                    pos = self._trade_journal._open_positions[symbol_order]
                                    entry_price = pos.avg_cost

                                # 路径2: 数据库 open 记录；open_trade_id 始终查询用于回写，entry_price 缺失才回填。
                                # 网格 FIFO（最早优先）避免多层网格误关最新记录；r180 无同策略记录时跨策略 FIFO 兜底
                                try:
                                    if "grid" in strategy_name.lower():
                                        open_rec = self.sqlite_storage.get_oldest_open_record(symbol_order, strategy_name)
                                    else:
                                        open_rec = self.sqlite_storage.get_latest_open_record(symbol_order, strategy_name)
                                    if not open_rec:
                                        open_rec = self.sqlite_storage.get_oldest_open_record(symbol_order)
                                        if open_rec:
                                            open_trade_id = open_rec["id"]
                                            entry_price = entry_price or open_rec.get("filled_price") or open_rec.get("price")
                                            logger.warning(f"r180: {symbol_order} 无 {strategy_name} open 记录，回退跨策略 FIFO {open_trade_id[:16]}...")
                                    if open_rec:
                                        open_trade_id = open_rec["id"]
                                        if not entry_price:
                                            # 优先用filled_price（开仓实际成交价），其次用price（下单价）
                                            entry_price = open_rec.get("filled_price") or open_rec.get("price")
                                            if entry_price and entry_price > 0:
                                                logger.debug(f"Recovered entry_price={entry_price:.4f} from DB open record {open_trade_id[:16]}...")
                                except Exception as e:
                                    logger.warning(f"Failed to query open record for {symbol_order}/{strategy_name}: {e}")

                                # 路径3: 兜底从order_info获取（但区分开仓价和平仓价）
                                if not entry_price:
                                    # order_info中的entry_price是开仓订单成交时记录的
                                    entry_price = order_info.get("entry_price")
                                    if entry_price:
                                        logger.debug(f"Using entry_price={entry_price:.4f} from order_info")

                                # 路径4: 实在找不到entry_price，记录警告，不要用filled_price凑（会导致pnl=0假数据）
                                if not entry_price or entry_price <= 0:
                                    # P27: 网络降级时跳过bills查询，直接走路径5（持仓avgPx）
                                    skip_bills = False
                                    try:
                                        if hasattr(self.okx_client, 'is_network_degraded') and self.okx_client.is_network_degraded:
                                            skip_bills = True
                                    except Exception as e:
                                        logger.debug(f"Network degradation check failed: {e}")

                                    if not skip_bills:
                                        logger.warning(f"No entry_price found for {symbol_order}/{strategy_name}, querying OKX bills for actual entry")
                                        # 尝试从OKX账单获取最近的开仓成交记录
                                        try:
                                            bills = await asyncio.to_thread(self.okx_client.get_bills, symbol_order, bill_type="2", limit=5)  # type=2是开仓
                                            if bills:
                                                for bill in bills:
                                                    bill_pnl = float(bill.get("pnl", "0"))
                                                    if bill_pnl == 0:  # 开仓记录pnl=0
                                                        entry_price = float(bill.get("px", "0") or 0)
                                                        if entry_price > 0:
                                                            logger.info(f"Recovered entry_price={entry_price:.4f} from OKX bills")
                                                            break
                                        except Exception as e:
                                            logger.warning(f"Failed to query OKX bills: {e}")
                                    else:
                                        logger.debug(f"P27: Skipping bills query for {symbol_order} (network degraded)")

                                if not entry_price or entry_price <= 0:
                                    # 路径5: 从交易所持仓数据获取avgPx（兜底，避免重复bill查询失败）
                                    # 适用于系统重启后数据库丢失open记录，或手动开仓等场景
                                    try:
                                        positions = await self.okx_client.get_positions_async()
                                        if positions:
                                            for pos in positions:
                                                if pos.get("instId") == symbol_order:
                                                    pos_avg_px = float(pos.get("avgPx", 0))
                                                    if pos_avg_px > 0:
                                                        entry_price = pos_avg_px
                                                        logger.info(
                                                            f"P25: Recovered entry_price={entry_price:.4f} for {symbol_order} "
                                                            f"from exchange position avgPx"
                                                        )
                                                        # 写入数据库缓存，避免下次重复查询
                                                        try:
                                                            self.sqlite_storage.update_trade_record(
                                                                exchange_order_id,
                                                                {"filled_price": entry_price}
                                                            )
                                                        except Exception as e:
                                                            logger.debug(f"Failed to cache entry_price in trade record: {e}")
                                                        break
                                    except Exception as e:
                                        logger.warning(f"P25: Failed to get entry_price from positions for {symbol_order}: {e}")

                                # P25/P26: 缓存成功获取的entry_price，避免重复查询，并持久化到文件
                                if entry_price and entry_price > 0:
                                    self._entry_price_cache[symbol_order] = {
                                        "entry_price": entry_price,
                                        "cached_at": time.time(),
                                        "source": "position"  # P27: 标记来源为交易所持仓
                                    }
                                    # P26: 持久化到文件（to_thread 不阻塞事件循环）
                                    try:
                                        await asyncio.to_thread(self._save_entry_price_cache)
                                    except Exception as e:
                                        logger.debug(f"Entry price cache persist failed: {e}")

                                if not entry_price or entry_price <= 0:
                                    # 最终兜底：跳过PnL计算，记录错误，不要写pnl=0的假数据
                                    logger.error(f"Cannot determine entry_price for {symbol_order}, skipping PnL calc to avoid fake pnl=0")
                                    # 移除止损状态
                                    for sm in self._stop_managers.values():
                                        sm.remove_position(symbol_order)
                                    self._position_strategy_map.pop(symbol_order, None)
                                    self._position_entry_time.pop(symbol_order, None)
                                    # P0-2: 即使无 entry_price 仍可算滑点（信号价 vs 成交价）
                                    _fb_exp = float(order_info.get("price", 0) or 0)
                                    _fb_slip = abs(_fb_exp - filled_price) * quantity if _fb_exp > 0 else 0.0
                                    # 标记订单为closed但pnl=None（数据库会存null而非0）
                                    self.sqlite_storage.update_trade_record(
                                        exchange_order_id,
                                        {"filled_price": filled_price, "status": "closed", "close_time": datetime.now().isoformat(),
                                         "exit_reason": order_info.get("exit_reason") or sig_type_lower or "close",
                                         "slippage_cost": _fb_slip}
                                    )
                                    orders_to_remove.append(exchange_order_id)
                                    continue

                                # 手动计算兜底：(平仓价 - 开仓价) * 数量 - 手续费；OKX 返回 okx_pnl 优先
                                if direction == "long":
                                    gross_pnl = (filled_price - entry_price) * quantity
                                else:
                                    gross_pnl = (entry_price - filled_price) * quantity
                                manual_pnl = gross_pnl - actual_fee

                                if okx_pnl != 0:
                                    pnl = okx_pnl
                                else:
                                    pnl = manual_pnl

                                # pnl_percent 基于 margin = entry_price * quantity / leverage
                                position_value = entry_price * quantity
                                margin_used = position_value / leverage if leverage > 0 else position_value
                                pnl_percent = (pnl / margin_used * 100) if margin_used > 0 else 0

                                # 移除止损状态
                                for sm in self._stop_managers.values():
                                    sm.remove_position(symbol_order)
                                self._position_strategy_map.pop(symbol_order, None)
                                self._position_entry_time.pop(symbol_order, None)
                                # P0: 清理防重复触发标记，避免永久阻塞该symbol的止损检查
                                self._stop_pending.discard(f"{symbol_order}:long")
                                self._stop_pending.discard(f"{symbol_order}:short")

                                # 记录到 trade_journal
                                authoritative_record_synced = False
                                ledger_claimed = False
                                runtime = getattr(self, "_fill_runtime", None)
                                if runtime is None and self._trade_journal is not None:
                                    runtime = getattr(self._trade_journal, "_fill_runtime", None)
                                _need_journal = runtime is not None or bool(
                                    self._trade_journal
                                    and symbol_order in self._trade_journal._open_positions)
                                if _need_journal:
                                    # r209: filled_price来自交易所订单实际成交均价；禁止再用ticker.last覆盖。
                                    exit_price = filled_price

                                    fill_data = {
                                        "trade_id": exchange_order_id,
                                        "symbol": symbol_order,
                                        "strategy_name": strategy_name,
                                        "direction": "sell" if direction == "long" else "buy",
                                        "price": exit_price,
                                        "quantity": quantity,
                                        "leverage": leverage,
                                        "fees": actual_fee,
                                        "authoritative_fill": True,
                                        "signal_type": order_info.get("signal_type", "unknown"),
                                        "exit_reason": order_info.get("exit_reason", sig_type_lower),
                                        **agi_order_context(order_info),
                                    }
                                    if runtime is not None:
                                        ledger_claimed = True
                                        _ledger_status = await self._order_fill_via_ledger(
                                            runtime, exchange_order_id, order_status, fill_data)
                                        authoritative_record_synced = _ledger_status in (
                                            "records_synced", "applied")
                                    else:
                                        await self._trade_journal.record_fill(fill_data)
                                        authoritative_record_synced = bool(
                                            fill_data.get("authoritative_record_synced"))

                                # P1: 回传平仓盈亏到策略（grid 日内亏损熔断等）
                                self._notify_strategy_pnl_callbacks(strategy_name, symbol_order, float(pnl))

                                # 通知 ProfitOptimizer 记录交易结果（用于凯利公式）
                                if self._profit_optimizer:
                                    self._profit_optimizer.record_trade_result(pnl, strategy_name)

                                # P24: 通知智能交易体记录交易结果（平仓时根据实际PnL记录）
                                if hasattr(self, '_intelligent_agent') and self._intelligent_agent:
                                    try:
                                        self._intelligent_agent.record_trade_result(
                                            strategy_name=strategy_name,
                                            symbol=symbol_order,
                                            pnl=float(pnl),
                                            is_win=float(pnl) > 0,
                                        )
                                    except Exception as e:
                                        logger.debug(f"IntelligentAgent record_trade error: {e}")

                                # 记录策略利润到磨损分析器（用于磨损率计算）
                                if self._attrition_analyzer:
                                    try:
                                        self._attrition_analyzer.record_profit(strategy_name, float(pnl))
                                    except Exception as e:
                                        logger.debug(f"Attrition profit recording skipped: {e}")

                                # RL Agent 训练反馈闭环：计算 reward + 更新 MAB 策略评分
                                if hasattr(self, '_rl_agent') and self._rl_agent:
                                    try:
                                        reward = self._rl_agent.compute_reward(float(pnl))
                                        self._rl_agent.update_mab(strategy_name, reward)
                                    except Exception as e:
                                        logger.debug(f"RL agent feedback skipped: {e}")

                                # P0-2: 滑点/点差成本互不重叠：slippage 相对实际挂出价，spread 相对优化器让出比例
                                _exp_px = float(order_info.get("price", 0) or 0)
                                _slip_cost = abs(_exp_px - filled_price) * quantity if _exp_px > 0 else 0.0
                                _spread_offset = float(order_info.get("slippage_offset_applied", 0) or 0)
                                _spread_cost = _spread_offset * _exp_px * quantity if _exp_px > 0 else 0.0

                                # 更新数据库中的开仓记录（区分全平 vs 部分平仓，避免部分平仓误关开仓记录）
                                if open_trade_id:
                                    # 计算平仓后剩余持仓量：open 记录原始数量 - 本次平仓数量
                                    open_qty = 0.0
                                    try:
                                        if open_rec:
                                            open_qty = float(open_rec.get("quantity", 0) or 0)
                                    except Exception as e:
                                        logger.debug(f"Open record quantity parse failed: {e}")
                                        open_qty = 0.0
                                    close_qty = float(quantity or 0)
                                    remaining_qty = open_qty - close_qty
                                    is_partial_close = open_qty > 0 and remaining_qty > 1e-8

                                    if is_partial_close:
                                        # P2-1: 部分平仓保持 open，回写剩余数量并累加已实现盈亏
                                        existing_pnl = 0.0
                                        try:
                                            existing_pnl = float(open_rec.get("pnl", 0) or 0)
                                        except Exception as e:
                                            logger.debug(f"Open record pnl parse failed: {e}")
                                            existing_pnl = 0.0
                                        accumulated_pnl = existing_pnl + float(pnl)

                                        # 计算累计手续费
                                        existing_fees = 0.0
                                        try:
                                            existing_fees = float(open_rec.get("fees", 0) or 0)
                                        except Exception as e:
                                            logger.debug(f"Open record fees parse failed: {e}")
                                            existing_fees = 0.0
                                        accumulated_fees = existing_fees + float(actual_fee)

                                        # 累加滑点/点差成本
                                        existing_slip = 0.0
                                        existing_spread = 0.0
                                        try:
                                            existing_slip = float(open_rec.get("slippage_cost", 0) or 0)
                                            existing_spread = float(open_rec.get("spread_cost", 0) or 0)
                                        except Exception:
                                            pass

                                        # r213: 权威fill已由TradeJournal按实际fill/费用同步trade_records；
                                        # 旧估算路径不得再覆盖其增量PnL/费用。
                                        if not authoritative_record_synced and not ledger_claimed:
                                            self.sqlite_storage.update_trade_record(
                                                open_trade_id,
                                                {
                                                    "quantity": remaining_qty,
                                                    "pnl": accumulated_pnl,
                                                    "fees": accumulated_fees,
                                                    "slippage_cost": existing_slip + _slip_cost,
                                                    "spread_cost": existing_spread + _spread_cost,
                                                }
                                            )
                                        logger.info(f"Position partially closed: {symbol_order} closed {close_qty:.4f}, remaining {remaining_qty:.4f}, PnL: {pnl:.4f} (accumulated: {accumulated_pnl:.4f})")
                                    else:
                                        # 全平：并入此前部分平仓的累计值，末次切片不得覆盖（r120）
                                        final_pnl, final_fees, final_slip, final_spread, rec_margin = (
                                            _merge_close_totals(open_rec, pnl, actual_fee,
                                                                _slip_cost, _spread_cost))
                                        final_percent = (final_pnl / rec_margin * 100
                                                         if rec_margin > 0 else pnl_percent)
                                        # 全平：更新开仓记录为 closed 状态（保留entry_price在price字段）
                                        if not authoritative_record_synced and not ledger_claimed:
                                            self.sqlite_storage.update_trade_record(
                                                open_trade_id,
                                                {
                                                    "filled_price": filled_price,
                                                    "status": "closed",
                                                    "pnl": final_pnl,
                                                    "pnl_percent": final_percent,
                                                    "fees": final_fees,
                                                    "close_time": datetime.now().isoformat(),
                                                    "exit_reason": order_info.get("exit_reason") or sig_type_lower or "close",
                                                    "slippage_cost": final_slip,
                                                    "spread_cost": final_spread,
                                                }
                                            )
                                        logger.info(f"Position closed: {symbol_order} entry={entry_price:.4f} exit={filled_price:.4f}, PnL: {final_pnl:.4f}, fee: {final_fees:.4f} (updated open record {open_trade_id[:16]}...)")
                                    # 通过路径：记录平仓盈亏到五层风控（L4连续亏损降杠杆/暂停跟踪）
                                    if self._risk_gate is not None:
                                        try:
                                            self._risk_gate.record_trade_result(float(pnl))
                                        except Exception as _rg_err:
                                            logger.debug(f"RiskGate record_trade_result error: {_rg_err}")
                                    # 通过路径：回传交易记录到MiniBacktester（盘中动态回测校验）
                                    try:
                                        mb = get_mini_backtester()
                                        strategy_id = f"{strategy_name}:{symbol_order}"
                                        trade_rec = MiniTradeRecord(
                                            timestamp=datetime.now(),
                                            symbol=symbol_order,
                                            side=direction,
                                            entry_price=entry_price,
                                            exit_price=filled_price,
                                            quantity=quantity,
                                            pnl=float(pnl),
                                            pnl_pct=float(pnl_percent) if pnl_percent else 0.0,
                                            hold_bars=0,
                                            signal_source=strategy_name,
                                            entry_reason=order_info.get("signal_type", ""),
                                            exit_reason=order_info.get("exit_reason", "close")
                                        )
                                        mb.add_trade(strategy_id, trade_rec)
                                    except Exception as _mb_err:
                                        logger.debug(f"MiniBacktester add_trade error: {_mb_err}")
                                else:
                                    # 找不到开仓记录：用平仓订单ID创建closed记录（记录entry_price便于后续对账）
                                    if not ledger_claimed:
                                        self.sqlite_storage.update_trade_record(
                                            exchange_order_id,
                                            {
                                                "filled_price": filled_price,
                                                "status": "closed",
                                                "pnl": pnl,
                                                "pnl_percent": pnl_percent,
                                                "fees": actual_fee,
                                                "close_time": datetime.now().isoformat(),
                                                "exit_reason": order_info.get("exit_reason") or sig_type_lower or "close",
                                                "slippage_cost": _slip_cost,
                                                "spread_cost": _spread_cost,
                                            }
                                        )
                                    logger.warning(f"Position closed (no open record): {symbol_order} entry={entry_price:.4f} exit={filled_price:.4f}, PnL: {pnl:.4f}")
                                    # P1: 回传平仓盈亏到策略（grid 日内亏损熔断等）
                                    self._notify_strategy_pnl_callbacks(strategy_name, symbol_order, float(pnl))
                                    # P24: 通知智能交易体记录交易结果
                                    if hasattr(self, '_intelligent_agent') and self._intelligent_agent:
                                        try:
                                            self._intelligent_agent.record_trade_result(
                                                strategy_name=strategy_name,
                                                symbol=symbol_order,
                                                pnl=float(pnl),
                                                is_win=float(pnl) > 0,
                                            )
                                        except Exception as e:
                                            logger.debug(f"IntelligentAgent record_trade error: {e}")
                                    # 通过路径：记录平仓盈亏到五层风控（L4连续亏损降杠杆/暂停跟踪）
                                    if self._risk_gate is not None:
                                        try:
                                            self._risk_gate.record_trade_result(float(pnl))
                                        except Exception as _rg_err:
                                            logger.debug(f"RiskGate record_trade_result error: {_rg_err}")
                                    # 通过路径：回传交易记录到MiniBacktester（盘中动态回测校验）
                                    try:
                                        mb = get_mini_backtester()
                                        strategy_id = f"{strategy_name}:{symbol_order}"
                                        trade_rec = MiniTradeRecord(
                                            timestamp=datetime.now(),
                                            symbol=symbol_order,
                                            side=direction,
                                            entry_price=entry_price,
                                            exit_price=filled_price,
                                            quantity=quantity,
                                            pnl=float(pnl),
                                            pnl_pct=float(pnl_percent) if pnl_percent else 0.0,
                                            hold_bars=0,
                                            signal_source=strategy_name,
                                            entry_reason=order_info.get("signal_type", ""),
                                            exit_reason=order_info.get("exit_reason", "close")
                                        )
                                        mb.add_trade(strategy_id, trade_rec)
                                    except Exception as _mb_err:
                                        logger.debug(f"MiniBacktester add_trade error: {_mb_err}")
                                    # RL Agent 训练反馈闭环（二级平仓路径）
                                    if hasattr(self, '_rl_agent') and self._rl_agent:
                                        try:
                                            reward = self._rl_agent.compute_reward(float(pnl))
                                            self._rl_agent.update_mab(strategy_name, reward)
                                        except Exception as e:
                                            logger.debug(f"RL agent feedback skipped: {e}")
                            else:
                                # 开仓订单：记录entry_price到order_info，便于后续平仓时获取
                                order_info["entry_price"] = filled_price

                                # 记录到 trade_journal
                                if self._trade_journal:
                                    fill_data = {
                                        "trade_id": exchange_order_id,
                                        "symbol": symbol_order,
                                        "strategy_name": strategy_name,
                                        "direction": self._resolve_track_direction(order_info),
                                        "price": filled_price,
                                        "quantity": quantity,
                                        "leverage": leverage,
                                        "fees": actual_fee,
                                        "signal_type": order_info.get("signal_type", "unknown"),
                                        "exit_reason": order_info.get("exit_reason", ""),
                                        **agi_order_context(order_info),
                                    }
                                    await self._trade_journal.record_fill(fill_data)

                                self.sqlite_storage.update_trade_record(
                                    exchange_order_id,
                                    {"filled_price": filled_price, "fees": actual_fee, "status": "open"}
                                )

                                # 从OKX获取实际持仓avgPx，校正数据库中的entry_price
                                # 避免本地filled_price与交易所实际均价不同步
                                try:
                                    await asyncio.sleep(0.3)  # 等待OKX持仓数据更新
                                    okx_positions = await asyncio.to_thread(self._get_positions_checked)
                                    if okx_positions is None:
                                        logger.error(
                                            f"Exchange position query failed after fill for "
                                            f"{symbol_order}; cannot backfill actual average price"
                                        )
                                        okx_positions = []
                                    actual_avg_px = None
                                    actual_pos_qty = None
                                    for pos_data in okx_positions:
                                        if pos_data.get("instId") == symbol_order:
                                            pos_qty = float(pos_data.get("pos", 0))
                                            if abs(pos_qty) > 0:
                                                actual_avg_px = float(pos_data.get("avgPx", 0))
                                                actual_pos_qty = abs(pos_qty)
                                                break

                                    if actual_avg_px and actual_avg_px > 0:
                                        # 用OKX实际均价校正数据库记录
                                        if abs(actual_avg_px - filled_price) / filled_price > 0.001:  # 差异>0.1%才更新
                                            logger.info(f"Syncing avgPx for {symbol_order}: local={filled_price:.4f} -> OKX={actual_avg_px:.4f}")
                                            self.sqlite_storage.update_trade_record(
                                                exchange_order_id,
                                                {"filled_price": actual_avg_px, "price": actual_avg_px}
                                            )
                                            # 同步更新order_info的entry_price
                                            order_info["entry_price"] = actual_avg_px
                                        else:
                                            # 差异很小，仅记录但不更新
                                            order_info["entry_price"] = actual_avg_px
                                except Exception as e:
                                    logger.debug(f"Failed to sync avgPx for {symbol_order}: {e}")

                                # 初始化强化止损状态
                                direction_norm = self._resolve_track_direction(order_info)
                                dir_norm = direction_norm  # 已是 'long' 或 'short'
                                sm = self._stop_managers.get(strategy_name) or self._stop_managers.get("default")
                                if sm and symbol_order:
                                    actual_entry = order_info.get("entry_price", filled_price)
                                    # actual_pos_qty 是 OKX API 返回的合约张数，需转为币数存入止损管理器
                                    # 止损管理器后续生成的止盈/止损信号量会经 place_order 统一做 coin→contracts 转换
                                    if actual_pos_qty and actual_pos_qty > 0:
                                        pos_quantity = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol_order, actual_pos_qty)
                                    else:
                                        # fallback：order_info["quantity"] 本身即币数（place_order 不回写合约张数），
                                        # 与上面的 contracts_to_coins 结果同单位，直接兜底，无需再乘 ctVal
                                        if actual_pos_qty is None:
                                            # 订单已 filled，但 get_positions() 未返回该 symbol 持仓：
                                            # 网络半死返回空 / 成交后立即被平，均无法确认交易所真实持仓，
                                            # 此时用下单量兜底初始化止损状态，存在后续被判 ghost 的风险，需显式可见。
                                            logger.warning(
                                                f"Order {exchange_order_id} filled for {symbol_order} but no matching "
                                                f"position from get_positions() (network half-dead or already closed); "
                                                f"initializing stop state with fallback quantity"
                                            )
                                        pos_quantity = float(order_info.get("quantity", quantity) or quantity)
                                    sm.init_position_stop(symbol_order, actual_entry, dir_norm, pos_quantity)
                                    self._position_strategy_map[symbol_order] = strategy_name
                                    self._position_entry_time[symbol_order] = datetime.now()

                            orders_to_remove.append(exchange_order_id)
                            logger.info(f"Order filled: {exchange_order_id} @ {filled_price:.4f}")

                        elif state in ("cancelled", "canceled", "mmp_canceled", "failed"):
                            # O4a: post_only 入场单被交易所秒撤（穿价）时按 fresh touch 重挂一次
                            # #426: 先回写已知成交量（部分成交后撤单），终态落盘不丢
                            _acc_cx = float(order_status.get("accFillSz", "0") or 0)
                            if _acc_cx > 0:
                                order_info["filled_quantity"] = await asyncio.to_thread(
                                    self.okx_client.contracts_to_coins, symbol, _acc_cx
                                )
                            if state != "failed" and await self._try_replace_post_only_on_instant_cancel(
                                    exchange_order_id, order_info, state):
                                if self._account_manager:
                                    self._account_manager.notify_order_canceled(strategy_name, margin_used)
                                await self._lifecycle_manager.update_status(order_info.get("order_id"), OrderStatus.CANCELLED)
                                orders_to_remove.append(exchange_order_id)
                                continue
                            if self._account_manager:
                                self._account_manager.notify_order_canceled(strategy_name, margin_used)

                            status_enum = OrderStatus.FAILED if state == "failed" else OrderStatus.CANCELLED
                            await self._lifecycle_manager.update_status(order_info.get("order_id"), status_enum)

                            # P3 埋点：交易所回报 cancelled → 发布 ORDER_CANCELLED（事件溯源落盘）
                            if state != "failed":
                                self._publish_event(EventType.ORDER_CANCELLED, {
                                    "symbol": order_info.get("symbol", ""),
                                    "exchange_order_id": exchange_order_id,
                                    "strategy_name": strategy_name,
                                    "reason": "exchange_state_cancelled",
                                    "trace_id": order_info.get("trace_id", ""),
                                })

                            # 开仓订单取消/失败时关闭预写 open 记录，避免遗留为幽灵仓；平仓单跳过（持仓仍在）
                            is_close_order = order_info.get("reduce_only", False) or any(
                                kw in str(order_info.get("signal_type", "")).lower()
                                for kw in ["stop_loss", "take_profit", "close", "reduce", "exit", "tp", "liquidation", "margin_call"]
                            )
                            if not is_close_order:
                                self._deferred_store().pop(exchange_order_id, None)
                                try:
                                    self.sqlite_storage.update_trade_record(
                                        exchange_order_id,
                                        {
                                            "status": "closed",
                                            "close_time": datetime.now().isoformat(),
                                            "exit_reason": "failed" if state == "failed" else "cancelled",
                                            "pnl": 0.0,
                                            "pnl_percent": 0.0,
                                        }
                                    )
                                except Exception as e:
                                    logger.debug(f"P2: Failed to close cancelled open record {exchange_order_id}: {e}")

                            orders_to_remove.append(exchange_order_id)
                            logger.info(f"Order cancelled/failed: {exchange_order_id}")
                except Exception as e:
                    logger.error(f"Error tracking order {exchange_order_id}: {e}")

            for order_id in orders_to_remove:
                _oi = self._active_orders.get(order_id)
                # 订单终态落盘（重启挂单丢失修复；r152/L3：走串行链，不阻塞循环）
                if _oi is not None:
                    await self._persist_order_terminal_async(order_id, _oi)
                self._active_orders.pop(order_id, None)
                # 方案A：同步删除落盘记录（fill 回执丢失根因修复）
                self._remove_active_order(order_id)
