"""Execution rejection bookkeeping and event publishing.

注意：本类曾有整套订单持久化实现（_persist_order_init / _pending / _terminal / _rejected /
_reject_order_async / _get_min_notional），与 DependencySetupMixin 逐字重复。OrderExecutor 的
MRO 里 DependencySetupMixin 在前，重复体永远取不到——在这里改持久化等于没改，两份实际已经
漂移过一次（_get_min_notional 只差行尾空白）。持久化的权威实现只在
execution/order_executor/_dependency_setup.py 一处。
"""
import asyncio
import time
from typing import Any, Dict

from loguru import logger

from kernel.unified_layer import Event, EventType

from ..order_attempt_tracker import build_rejected_payload


class OrderPersistenceMixin:
    """拒绝埋点/事件发布（订单持久化与拒单收尾见 DependencySetupMixin）。"""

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
            # L4: 读共享账户快照（to_thread 卸载，与下单热路径共用一次取数）
            acct = await asyncio.to_thread(self._get_account_info_cached)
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

