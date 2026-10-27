"""Order persistence, rejection, and event publishing."""
import asyncio
import time
from typing import Dict, Any, Optional
from loguru import logger
from kernel.direction_unifier import DirectionUnifier
from kernel.unified_layer import Event, EventType
from execution.order_lifecycle_manager import OrderStatus
from ..order_attempt_tracker import build_rejected_payload
from ..order_persistence import PersistedOrderStatus


class OrderPersistenceMixin:
    """Order persistence, rejection, and event publishing."""

    def _persist_order_init(self, order_data: Dict[str, Any]):
        """订单创建（INIT）立即落盘，保证重启后能识别「已创建未受理」的订单。"""
        if self._order_store is None:
            return
        try:
            # 归一化方向字段：策略层常只传 direction（long/short），需推导标准 side(buy/sell)/pos_side(long/short)。
            # 否则 orders 表（历史委托）的 side/pos_side 会存脏数据（side=long、pos_side=""），污染对账与后续分析。
            direction = str(order_data.get("direction", "") or "").strip().lower()
            pos_side = str(order_data.get("pos_side", "") or "").strip().lower()
            side = str(order_data.get("side", "") or "").strip().lower()

            # 平仓信号判定：与 _execute_order_impl 的 is_close_signal 保持一致。
            # 平仓信号的 direction 是「平仓 side」的归一化值（buy→long、sell→short），
            # 与持仓方向相反；若按开仓语义 normalize 会落反 pos_side。
            is_close = bool(order_data.get("reduce_only", False)) or bool(order_data.get("close_position", False))
            if not is_close:
                signal_type = str(order_data.get("signal_type", "") or "").strip().lower()
                is_close = any(st in signal_type for st in (
                    "stop_loss", "stop", "take_profit", "close", "reduce",
                    "liquidation", "margin_call", "exit", "trailing", "tp",
                ))

            # pos_side：显式值优先；否则按开仓/平仓语义从 direction 推导。
            if pos_side not in ("long", "short") and direction in ("long", "short", "buy", "sell"):
                normalized = DirectionUnifier.normalize(direction)
                pos_side = DirectionUnifier.opposite(normalized) if is_close else normalized

            # side：开仓与持仓同向、平仓反向（统一由 pos_side 推导，保证一致性）。
            if side not in ("buy", "sell") and pos_side in ("long", "short"):
                side = DirectionUnifier.to_side(
                    DirectionUnifier.opposite(pos_side) if is_close else pos_side
                )

            self._order_store.create_order({
                "trace_id": order_data.get("trace_id", ""),
                "symbol": order_data.get("symbol", ""),
                "side": side,
                "pos_side": pos_side,
                "order_type": order_data.get("order_type", ""),
                "price": order_data.get("price", 0),
                "quantity": order_data.get("quantity", 0),
                "strategy": order_data.get("strategy_name", ""),
                "cl_ord_id": order_data.get("clOrdId", ""),
                "raw_json": order_data,
            })
        except Exception as e:
            logger.warning(f"[order_persistence] init persist failed: {e}")

    def _persist_order_pending(self, order_data: Dict[str, Any], exchange_order_id: str):
        """下单受理（INIT → PENDING）立即落盘，回填交易所 order_id。"""
        if self._order_store is None:
            return
        try:
            trace_id = order_data.get("trace_id", "")
            if not trace_id:
                return
            self._order_store.set_exchange_order_id(trace_id, exchange_order_id)
            self._order_store.transition_status(
                trace_id, PersistedOrderStatus.PENDING,
                exchange_order_id=exchange_order_id,
                # 回填归一化后的方向/订单类型，修正 INIT 落盘时尚未确定（空/脏）的字段
                side=order_data.get("side", ""),
                pos_side=order_data.get("pos_side", ""),
                order_type=order_data.get("order_type", ""),
            )
        except Exception as e:
            logger.warning(f"[order_persistence] pending persist failed: {e}")

    def _persist_order_terminal(self, exchange_order_id: str, order_info: Dict[str, Any]):
        """订单终态（成交/撤单/失败）落盘。"""
        if self._order_store is None:
            return
        try:
            trace_id = order_info.get("trace_id", "")
            if not trace_id:
                return
            status_str = str(order_info.get("status", "")).lower()
            if status_str == "filled":
                new_status = PersistedOrderStatus.FILLED
            else:
                new_status = PersistedOrderStatus.CANCELLED
            filled_qty = float(order_info.get("filled_quantity")
                               or order_info.get("filled_qty") or 0)
            self._order_store.transition_status(
                trace_id, new_status, filled_quantity=filled_qty,
            )
        except Exception as e:
            logger.warning(f"[order_persistence] terminal persist failed: {e}")

    def _persist_order_rejected(self, order_data: Dict[str, Any]):
        """订单被风控/智能体/审计等拒绝（未受理，INIT → REJECTED）立即落盘。

        与 _persist_order_terminal 的区别：后者用于「已受理订单」的成交/撤单终态，
        通过 exchange_order_id 反查；本方法用于「从未提交交易所」的终态拒绝，
        直接按 trace_id 流转，避免拒绝订单残留 INIT 直到下次重启才被启动同步兜底清理。
        重试路径（_retry_order）不调用本方法，订单保持 INIT 等待重试。
        """
        if self._order_store is None:
            return
        try:
            trace_id = order_data.get("trace_id", "")
            if not trace_id:
                return
            self._order_store.transition_status(trace_id, PersistedOrderStatus.REJECTED)
        except Exception as e:
            logger.warning(f"[order_persistence] rejected persist failed: {e}")

    async def _reject_order_async(
        self,
        order_id: Optional[str],
        order_data: Dict[str, Any],
        status: str = "failed",
    ) -> None:
        """统一异步拒绝路径 — 链路 await 模式深化。

        将 order_queue 状态更新、SQLite 拒绝落盘、生命周期 FAILED 三步聚合为
        单一异步入口，所有同步 I/O（SQLite transition_status 等）走 to_thread，
        避免在 _execute_order_impl 的 await 链路中阻塞事件循环。

        与 _persist_order_rejected 的关系：本方法是它的 async 包装 + 队列/生命周期
        状态联动；调用方无需再单独调用 _persist_order_rejected。
        """
        if order_id:
            await self._order_queue.update_order_status(order_id, status)
        # SQLite 同步 I/O 通过 to_thread 卸载到默认线程池，不阻塞事件循环
        await asyncio.to_thread(self._persist_order_rejected, order_data)
        await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)

    def _get_min_notional(self, symbol: str, price: float, strategy_name: str = "") -> float:
        """获取最低名义价值：确保每笔交易利润能覆盖手续费且有实际意义
        
        手续费来回 0.1%(taker*2)，要求利润 >= 手续费*3，按最低可接受利润率 0.5% 反算。
        网格/抢单/马丁策略：最低利润率 0.3%, 趋势/套利：最低利润率 0.5%
        """
        try:
            taker_fee = self.config.get("trading", {}).get("taker_fee_rate", 0.0005)
            round_trip_fee = taker_fee * 2  # 开平各一次

            # 按策略类型选择最低目标利润率
            low_margin_strategies = {"grid", "scalping", "spot_grid", "spot_martingale"}
            min_target_profit_pct = 0.003 if strategy_name in low_margin_strategies else 0.005

            # 安全利润 = 手续费 * 3 / 目标利润率 = 最低名义价值
            safe_profit_needed = round_trip_fee * 3
            min_notional = safe_profit_needed / min_target_profit_pct

            # 根据账户资金动态调整下限（P0-5: 缓存2秒，避免每笔订单REST调用）
            now = time.time()
            total_eq = 0.0
            if self._account_equity_cache and (now - self._account_equity_cache[1]) < self._account_equity_cache_ttl:
                total_eq = self._account_equity_cache[0]
            else:
                account_info = self.okx_client.get_account_info()
                if account_info:
                    total_eq = float(account_info.get("totalEq", 0))
                    self._account_equity_cache = (total_eq, now)

            if total_eq > 0:
                # 每笔交易占用不超过总资金的 25%（小资金场景放宽）
                max_per_trade = total_eq * 0.25
                # 但不低于 1 USDT（适配小资金场景，OKX最低名义价值约2-3U）
                return max(min(min_notional, max_per_trade), 1.0)

            return max(min_notional, 1.0)  # R67: 2.0→1.0
        except Exception:
            return 1.0  # R67: 2.0→1.0

    def set_event_bus(self, event_bus):
        """P1 埋点：注入事件总线，下单/成交/平仓时发布事件（配合事件溯源落盘）。"""
        self._event_bus = event_bus

    def _reject_attempt(self, order_data: Dict[str, Any], layer: str,
                        reason_code: str, reason: str, is_close: bool = False) -> None:
        """#15: 执行门禁拒绝的统一出口——发布 ORDER_REJECTED（order_attempts 漏斗落库）。"""
        self._publish_event(EventType.ORDER_REJECTED, build_rejected_payload(
            order_data, layer=layer, reason_code=reason_code,
            reason=reason, is_close=is_close))

    async def _log_account_diag(self) -> None:
        """#17a: 下单前账户余额诊断（纯观测，异常静默）。仅 acct_diag_enabled 开启时调用。"""
        try:
            # P0-C: 使用异步账户查询避免阻塞事件循环
            acct = await self.okx_client.get_account_info_async()
            if acct:
                usdt_detail = None
                for d in acct.get("details", []):
                    if d.get("ccy") == "USDT":
                        usdt_detail = d
                        break
                logger.debug(
                    f"[ACCT_DIAG] totalEq={acct.get('totalEq')}, mgnRatio={acct.get('mgnRatio')}, "
                    f"acctLv={acct.get('acctLv')}, "
                    f"USDT: eq={usdt_detail.get('eq') if usdt_detail else 'N/A'}, "
                    f"availBal={usdt_detail.get('availBal') if usdt_detail else 'N/A'}, "
                    f"cashBal={usdt_detail.get('cashBal') if usdt_detail else 'N/A'}, "
                    f"frozenBal={usdt_detail.get('frozenBal') if usdt_detail else 'N/A'}"
                )
        except Exception as e:
            logger.debug(f"Balance diagnostic query failed: {e}")

    def _publish_event(self, event_type, data: Dict[str, Any]):
        """P1 埋点：通过事件总线发布事件。失败不影响下单主流程（仅 DEBUG 记录）。"""
        if event_type == EventType.ORDER_REJECTED:
            try:
                from kernel.signal_flow_stats import record_signal_flow_event
                record_signal_flow_event(
                    "order_rejected_close" if data.get("is_close") else "order_rejected",
                    strategy=str(data.get("strategy_name", data.get("strategy", "")) or ""),
                    layer=str(data.get("layer", "order_executor") or "order_executor"),
                    reason=str(data.get("reason_code", data.get("reason", "unknown")) or "unknown"),
                )
            except Exception as e:
                logger.debug(f"Signal flow order rejection metric failed: {e}")
        try:
            if self._event_bus is None:
                return
            self._event_bus.publish_sync(Event(event_type, data))
        except Exception as e:
            logger.debug(f"Event publish skipped ({getattr(event_type, 'value', event_type)}): {e}")

    def _record_open_rejection(self, strategy_name: str, layer: str, reason: str) -> None:
        try:
            from kernel.signal_flow_stats import record_signal_flow_event
            record_signal_flow_event(
                "order_rejected",
                strategy=str(strategy_name or ""),
                layer=layer,
                reason=reason,
            )
        except Exception as e:
            logger.debug(f"Signal flow prequeue rejection metric failed: {e}")

        try:
            if not hasattr(self, "_rejection_tracker"):
                self._rejection_tracker = {}
            key = str(strategy_name or "unknown")
            now = time.time()
            window = 300
            if key not in self._rejection_tracker:
                self._rejection_tracker[key] = []
            self._rejection_tracker[key].append(now)
            self._rejection_tracker[key] = [t for t in self._rejection_tracker[key] if now - t < window]
            if len(self._rejection_tracker[key]) >= 5 and self._alert_manager:
                try:
                    self._spawn_background(self._alert_manager.send_alert(
                        "repeated_rejection",
                        f"Strategy {key} rejected {len(self._rejection_tracker[key])} times in {window}s. Latest: layer={layer}, reason={reason}",
                        severity="WARNING",
                    ), name="repeated_rejection_alert")
                except Exception as e:
                    logger.debug(f"Repeated rejection alert failed: {e}")
        except Exception as e:
            logger.debug(f"_record_open_rejected tracking error: {e}")

    @staticmethod
    def _record_open_accepted(strategy_name: str) -> None:
        try:
            from kernel.signal_flow_stats import record_signal_flow_event
            record_signal_flow_event(
                "exchange_open_accepted", strategy=str(strategy_name or "")
            )
        except Exception as e:
            logger.debug(f"Signal flow accepted-open metric failed: {e}")

    def _spawn_background(self, coro, name: str = None):
        """A2: 创建后台任务并存入 self._background_tasks，挂 done 回调记录异常后 discard。

        裸 asyncio.create_task 的返回值若不保存，任务引用可能在完成前被 GC 回收导致
        任务被取消、异常静默丢失。无运行中事件循环时返回 None（调用方需容忍）。
        """
        try:
            loop = asyncio.get_event_loop()
            if not loop.is_running():
                coro.close()
                logger.debug(f"_spawn_background skipped (no running loop): {name}")
                return None
            task = loop.create_task(coro, name=name)
        except RuntimeError:
            try:
                coro.close()
            except Exception:
                pass
            logger.debug(f"_spawn_background skipped (RuntimeError): {name}")
            return None
        self._background_tasks.add(task)

        def _done(t: asyncio.Task, _name=name):
            self._background_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.warning(f"Background task {_name} failed: {exc}")

        task.add_done_callback(_done)
        return task

    # ═══════════════════════════════════════════════════════════════
    # 生产级幂等键管理
    # ═══════════════════════════════════════════════════════════════

