"""
AdaptiveOrphanPositionMixin（从 risk/adaptive_controller.py 提取）
仅依赖 self.* 状态（AdaptiveController.__init__ 初始化），不单独实例化。
"""
import asyncio
import hashlib
import math
from datetime import datetime
from typing import Any, Dict
from loguru import logger

from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol
from kernel.sl_inflight_registry import get_sl_inflight_registry


class AdaptiveOrphanPositionMixin:

    @staticmethod
    def _position_record_key(record: Dict[str, Any]) -> str:
        symbol = record.get("symbol", "")
        side = (record.get("side", "") or record.get("direction", "") or "").lower()
        if side in ("buy", "long"):
            side = "long"
        elif side in ("sell", "short"):
            side = "short"
        return f"{symbol}:{side}"

    @staticmethod
    def _is_placeholder_position_record(record: Dict[str, Any]) -> bool:
        strategy = (record.get("strategy_name") or record.get("strategy") or "").strip().lower()
        return strategy in ("", "sync", "unknown")

    @staticmethod
    def _is_sync_placeholder_record(record: Dict[str, Any]) -> bool:
        strategy = (record.get("strategy_name") or record.get("strategy") or "").strip().lower()
        return strategy == "sync"

    @classmethod
    def _is_managed_position_record(cls, record: Dict[str, Any]) -> bool:
        return not cls._is_placeholder_position_record(record)

    async def _place_orphan_stop_loss(
        self, pos, position_token: str = "", position_created_at=None
    ):
        """措施6: 为 sync 孤儿仓自动挂保护性止损条件单。

        止损触发后若仓位仍存在，确认触发生成的平仓子单已终态，再用
        reduce-only 市价单退出剩余仓位。
        """
        try:
            exec_cfg = self.config.get("execution", {})
            if not exec_cfg.get("orphan_stop_loss_enabled", True):
                return
            pct = float(exec_cfg.get("orphan_stop_loss_pct", 0.03))
            if pct <= 0:
                return

            side = (getattr(pos, "side", "") or "").lower()
            if side not in ("long", "short"):
                logger.warning(f"orphan stop loss skipped: unknown side {getattr(pos, 'side', '')!r} for {pos.symbol}")
                return

            position_key = f"{pos.symbol}:{side}"
            lifecycle_key = f"{position_key}:{position_token or 'legacy'}"
            if await self._orphan_close_order_pending(pos, side, position_key, lifecycle_key):
                return

            # r187 B：引擎 SL 在途/本地已登记（COM 慢响应窗口）→ 不再走孤儿兜底，防重复挂 SL（r183 17:55 现场）
            if self._orphan_sl_protected_locally(pos.symbol, side):
                logger.info(f"orphan {pos.symbol} {side} SL in-flight/local (COM/registry), skip placing")
                return

            stop_client_id = self._orphan_stop_client_id(
                pos.symbol, side, position_token
            )

            existing = await self._get_conditional_orders_fail_closed(pos, side)
            if existing is None:
                return
            has_active_stop = any(
                str(order.get("posSide", "") or "").lower() in (str(side).lower(), "", "net")
                and (
                    str(order.get("algoClOrdId", "") or "") == stop_client_id
                    or (order.get("slTriggerPx", "") or "0") not in ("", "0")
                )
                for order in existing
            )
            if has_active_stop:
                logger.info(f"orphan {pos.symbol} {side} already has SL, skip placing")
            elif await self._handle_triggered_orphan_stop(
                pos, side, stop_client_id, position_created_at,
                exec_cfg, position_key, lifecycle_key,
            ):
                return

            await self._submit_orphan_stop_order(pos, side, pct, stop_client_id)
        except Exception as e:
            logger.error(f"orphan stop loss error for {getattr(pos, 'symbol', '?')}: {e}")

    def _orphan_sl_protected_locally(self, symbol: str, side: str) -> bool:
        """r187 B：本地是否已有在途/在挂的止损保护（共享在途登记 ∪ COM `_active_orders`）。"""
        try:
            if get_sl_inflight_registry().has_inflight(symbol, side):
                return True
        except Exception:
            pass
        com = getattr(self, "_conditional_order_manager", None)
        if com is not None and callable(getattr(com, "has_active_stop_loss", None)):
            try:
                return bool(com.has_active_stop_loss(symbol, side))
            except Exception:
                return False
        return False

    async def _orphan_close_order_pending(self, pos, side, position_key, lifecycle_key) -> bool:
        """已跟踪的孤儿平仓单仍在途/无法核实 → True（中止挂止损，防重复平仓）。"""
        tracked_close_id = getattr(self, "_orphan_close_orders", {}).get(
            lifecycle_key
        )
        if not tracked_close_id:
            return False
        try:
            close_status = await asyncio.to_thread(self.okx_client.get_order, pos.symbol, tracked_close_id)
        except Exception as exc:
            await self._alert(
                f"orphan_stop_close_status_failed:{pos.symbol}:{side}",
                f"Cannot verify orphan market-close order {tracked_close_id}: {exc}",
                "critical",
            )
            return True
        if not isinstance(close_status, dict):
            await self._alert(
                f"orphan_stop_close_status_unknown:{pos.symbol}:{side}",
                f"Cannot verify orphan market-close order {tracked_close_id}; "
                "will not submit a duplicate close",
                "critical",
            )
            return True
        close_state = str(close_status.get("state", "")).lower()
        if close_state in {"live", "partially_filled"}:
            return True
        self._orphan_close_orders.pop(position_key, None)
        return False

    async def _get_conditional_orders_fail_closed(self, pos, side):
        """查询现存条件单（幂等去重依据）；查询失败/响应非法时告警并返回 None（不放行下单）。

        P0：algo 层 clOrdId 全局唯一，但 orders-algo-pending 按 ordType 分类返回。
        历史事故：孤儿止损以 trigger 类型存在，仅查 conditional 漏检 → 重复提交 → 51068。
        故合并查询 conditional / trigger 两类。
        """
        try:
            existing = []
            for ord_type in ("conditional", "trigger"):
                batch = await asyncio.to_thread(
                    self.okx_client.get_algo_orders, pos.symbol, ord_type=ord_type
                )
                if (
                    batch is None
                    or not isinstance(batch, list)
                    or any(not isinstance(order, dict) for order in batch)
                ):
                    message = (
                        f"orphan stop loss dedup query unavailable/invalid for "
                        f"{pos.symbol} {side} (ordType={ord_type}); skipping placement "
                        "to avoid duplicate protection orders"
                    )
                    logger.error(message)
                    await self._alert(
                        f"orphan_stop_loss_dedup_failed:{pos.symbol}:{side}",
                        message,
                        "critical",
                    )
                    return None
                existing.extend(batch)
            return existing
        except Exception as e:
            message = (
                f"orphan stop loss dedup query failed for {pos.symbol} {side}: {e}; "
                "skipping placement"
            )
            logger.error(message)
            await self._alert(
                f"orphan_stop_loss_dedup_failed:{pos.symbol}:{side}",
                message,
                "critical",
            )
            return None

    async def _handle_triggered_orphan_stop(
        self, pos, side, stop_client_id, position_created_at,
        exec_cfg, position_key, lifecycle_key,
    ) -> bool:
        """无活动止损时核查历史是否已触发；已处理（告警或兜底平仓）→ True。"""
        history_query = getattr(
            self.okx_client, "get_algo_order_history", None
        )
        if not callable(history_query):
            await self._alert(
                f"orphan_stop_history_unavailable:{pos.symbol}:{side}",
                f"Cannot check whether orphan stop triggered for "
                f"{pos.symbol} {side}; refusing to replace it blindly",
                "critical",
            )
            return True
        history = history_query(
            symbol=pos.symbol, ord_type="conditional", state="effective"
        )
        if history is None or not isinstance(history, list):
            await self._alert(
                f"orphan_stop_history_failed:{pos.symbol}:{side}",
                f"Failed to query orphan stop history for {pos.symbol} "
                f"{side}; refusing to replace protection blindly",
                "critical",
            )
            return True
        if any(not isinstance(item, dict) for item in history):
            await self._alert(
                f"orphan_stop_history_invalid:{pos.symbol}:{side}",
                f"Invalid orphan stop history response for {pos.symbol} "
                f"{side}; refusing to replace protection blindly",
                "critical",
            )
            return True

        triggered = None
        for item in history:
            if str(item.get("state", "")).lower() != "effective":
                continue
            if item.get("posSide", "") != side:
                continue
            if item.get("algoClOrdId") != stop_client_id:
                if not self._legacy_stop_matches_position(
                    item, position_created_at
                ):
                    continue
            try:
                trigger_price = float(item.get("slTriggerPx") or 0)
            except (TypeError, ValueError):
                trigger_price = 0.0
            if not math.isfinite(trigger_price) or trigger_price <= 0:
                await self._alert(
                    f"orphan_stop_history_invalid:{pos.symbol}:{side}",
                    f"Triggered orphan stop history has invalid trigger price "
                    f"for {pos.symbol} {side}; refusing to replace protection",
                    "critical",
                )
                return True
            triggered = item
            break
        if not triggered:
            return False
        if not exec_cfg.get(
            "orphan_stop_loss_failure_auto_close", False
        ):
            await self._alert(
                f"orphan_stop_triggered_position_open:{pos.symbol}:{side}",
                f"Orphan stop triggered but position {pos.symbol} {side} "
                "remains open; automatic fallback close is disabled",
                "critical",
            )
            return True
        await self._close_orphan_position_after_stop_trigger(
            pos, triggered, position_key, lifecycle_key
        )
        return True

    async def _submit_orphan_stop_order(self, pos, side, pct, stop_client_id):
        """计算触发价并提交保护性止损条件单（恒在有效侧，不立即触发）。"""
        if is_protected_symbol(pos.symbol, "孤儿持仓保护性止损"):
            guard_skip_receipt(pos.symbol, "孤儿持仓保护性止损")
            return  # 手动开单仓：不替它挂条件单（触发即交易所替用户平仓）
        ticker = await self.okx_client.get_ticker_async(pos.symbol)
        last = float(ticker.get("last") or 0) if ticker else 0.0
        if last <= 0:
            logger.warning(f"orphan stop loss skipped: no last price for {pos.symbol}")
            return

        # 触发价：long 挂 last*(1-pct)，short 挂 last*(1+pct)，恒在有效侧（不立即触发）
        trigger = last * (1 - pct) if side == "long" else last * (1 + pct)
        close_side = "sell" if side == "long" else "buy"
        qty_coins = await asyncio.to_thread(self.okx_client.contracts_to_coins, pos.symbol, abs(getattr(pos, "quantity", 0) or 0))
        if qty_coins <= 0:
            logger.warning(f"orphan stop loss skipped: zero quantity for {pos.symbol}")
            return

        # r187 B：提交前复核本地在途/在挂保护（封死查询后到提交前的窗口）
        if self._orphan_sl_protected_locally(pos.symbol, side):
            logger.info(f"orphan {pos.symbol} {side} SL in-flight/local (COM/registry), skip submit")
            return

        # r187 B：优先经 COM 提交——与引擎 SL 共享 per-(symbol,side) 锁/在途登记，并登记 _active_orders
        # （ForeignAlgoScope 按 algoId 认领，消除「#205 非本系统条件单不认领」与对账计数差）
        com = getattr(self, "_conditional_order_manager", None)
        if com is not None and callable(getattr(com, "place_orphan_stop_loss", None)):
            try:
                oid = await com.place_orphan_stop_loss(
                    pos.symbol, side, qty_coins, trigger, int(getattr(pos, "leverage", 1) or 1),
                    stop_client_id=stop_client_id, is_new_position=True,
                )
            except Exception as exc:
                logger.error(f"orphan stop loss via COM error for {pos.symbol} {side}: {exc}")
                oid = None
            if oid:
                logger.info(f"orphan stop loss placed/confirmed via COM for {pos.symbol} {side} @ {trigger:.6f} (algoId={oid})")
                await self._alert("orphan_stop_loss_placed",
                                  f"孤儿仓 {pos.symbol} {side} 已挂保护性止损 {trigger:.6f}", "warning")
            else:
                logger.warning(f"orphan stop loss via COM failed/skipped for {pos.symbol} {side}")
            return

        # 兼容路径（COM 未注入：单测/旧装配）：直连提交，仍以共享在途登记防与其它路径并发
        _sl_registry = get_sl_inflight_registry()
        _sl_token = _sl_registry.begin(pos.symbol, side, "orphan_stop_loss", ttl_sec=60.0)
        if _sl_token is None:
            logger.info(f"orphan stop loss skipped for {pos.symbol} {side}: in-flight SL held by other owner")
            return
        try:
            result = await asyncio.to_thread(
                self.okx_client.place_order,
                symbol=pos.symbol,
                side=close_side,
                order_type="conditional",
                quantity=qty_coins,
                leverage=int(getattr(pos, "leverage", 1) or 1),
                stop_price=trigger,
                reduce_only=True,
                pos_side=side,
                conditional_type="stop_loss",
                clOrdId=stop_client_id,
            )
        finally:
            _sl_registry.end(_sl_token)

        if (
            isinstance(result, dict)
            and not result.get("_failed", False)
            and str(result.get("sCode", "0")) == "0"
        ):
            oid = result.get("algoId", "") or result.get("ordId", "")
            if not oid:
                message = (
                    f"orphan stop loss response missing order id for "
                    f"{pos.symbol} {side}; verify exchange protection"
                )
                logger.error(message)
                await self._alert(
                    f"orphan_stop_loss_unconfirmed:{pos.symbol}:{side}",
                    message,
                    "critical",
                )
                return
            logger.info(f"orphan stop loss placed for {pos.symbol} {side} @ {trigger:.6f} (algoId={oid})")
            await self._alert("orphan_stop_loss_placed",
                              f"孤儿仓 {pos.symbol} {side} 已挂保护性止损 {trigger:.6f}", "warning")
        else:
            if self._is_already_exists(result):
                logger.info(
                    f"orphan stop loss already exists for {pos.symbol} {side} "
                    f"({stop_client_id}), treat as placed"
                )
                return
            logger.warning(f"orphan stop loss placement failed for {pos.symbol} {side}: {result}")

    @staticmethod
    def _is_already_exists(result) -> bool:
        """51068 / already exists：交易所侧已有同 clOrdId 的保护单，视为已挂成功。"""
        if not isinstance(result, dict):
            return "already exist" in str(result).lower()
        code = str(result.get("sCode", "") or "")
        msg = str(result.get("sMsg", "") or result.get("msg", "") or "").lower()
        return code == "51068" or "already exist" in msg

    @staticmethod
    def _orphan_stop_client_id(
        symbol: str, side: str, position_token: str = ""
    ) -> str:
        identity = position_token or f"{symbol}:{side}:legacy"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        return f"ORPHAN{digest}"

    @staticmethod
    def _legacy_stop_matches_position(
        stop_order: Dict[str, Any], position_created_at
    ) -> bool:
        """Match pre-client-ID stop history only when it postdates this position."""
        if position_created_at is None:
            return False
        try:
            if isinstance(position_created_at, datetime):
                position_timestamp = position_created_at.timestamp()
            else:
                position_timestamp = datetime.fromisoformat(
                    str(position_created_at)
                ).timestamp()

            order_created = stop_order.get("cTime") or stop_order.get("uTime")
            if order_created is None:
                return False
            order_timestamp = float(order_created) / 1000.0
            return math.isfinite(order_timestamp) and order_timestamp >= position_timestamp
        except (TypeError, ValueError, OSError):
            return False

    async def _close_orphan_position_after_stop_trigger(
        self,
        pos,
        triggered_stop: Dict[str, Any],
        position_key: str,
        lifecycle_key: str,
    ) -> None:
        """Market-close only after the stop's exchange-generated order is terminal."""
        child_order_id = await self._verify_triggered_child_order(
            pos, triggered_stop, position_key
        )
        if child_order_id is None:
            return

        side = str(getattr(pos, "side", "")).lower()
        outcome, current_position = await self._locate_current_orphan_position(
            pos, side, position_key
        )
        if outcome == "abort":
            return
        if outcome == "none":
            logger.info( f"Protective stop closed orphan position {position_key}; " "no market-close remainder" )
            return

        quantity = abs(float(current_position.quantity))
        if side not in {"long", "short"} or not math.isfinite(quantity) or quantity <= 0:
            await self._alert(
                f"orphan_stop_remaining_invalid:{position_key}",
                f"Invalid remaining orphan position after stop trigger: "
                f"side={side!r}, quantity={quantity!r}",
                "critical",
            )
            return

        quantity_coins = await asyncio.to_thread(
            self.okx_client.contracts_to_coins, current_position.symbol, quantity
        )
        if not math.isfinite(quantity_coins) or quantity_coins <= 0:
            await self._alert(
                f"orphan_stop_remaining_invalid:{position_key}",
                f"Invalid converted close quantity for orphan position {position_key}",
                "critical",
            )
            return

        await self._submit_orphan_market_close(
            current_position, side, quantity_coins, child_order_id,
            position_key, lifecycle_key,
        )

    async def _verify_triggered_child_order(
        self, pos, triggered_stop: Dict[str, Any], position_key: str
    ):
        """确认止损触发生成的子单已终态；未确认（告警）→ None，否则返回子单 ID。"""
        child_order_ids = triggered_stop.get("ordIdList") or []
        child_order_id = triggered_stop.get("ordId")
        if not child_order_id and child_order_ids:
            child_order_id = child_order_ids[0]
        if not child_order_id:
            await self._alert(
                f"orphan_stop_child_order_missing:{position_key}",
                f"Orphan stop triggered for {position_key}, but no child order ID "
                "is available; refusing to submit a duplicate close",
                "critical",
            )
            return None

        try:
            child_status = await asyncio.to_thread(self.okx_client.get_order, pos.symbol, str(child_order_id))
        except Exception as exc:
            await self._alert(
                f"orphan_stop_child_status_failed:{position_key}",
                f"Cannot verify triggered orphan stop order {child_order_id}: {exc}",
                "critical",
            )
            return None
        if not isinstance(child_status, dict):
            await self._alert(
                f"orphan_stop_child_status_unknown:{position_key}",
                f"Cannot verify triggered orphan stop order {child_order_id}; "
                "will not submit a duplicate close",
                "critical",
            )
            return None

        child_state = str(child_status.get("state", "")).lower()
        if child_state in {"live", "partially_filled"}:
            return None
        if child_state not in {
            "filled", "canceled", "cancelled", "mmp_canceled", "rejected",
        }:
            await self._alert(
                f"orphan_stop_child_state_unknown:{position_key}",
                f"Triggered orphan stop child order {child_order_id} has "
                f"unrecognized state {child_state!r}; refusing duplicate close",
                "critical",
            )
            return None
        return child_order_id

    async def _locate_current_orphan_position(self, pos, side, position_key):
        """查询并解析当前孤儿仓位。返回 (outcome, position)：abort=已告警中止；none=仓位已平；found=仍有残余。"""
        checked_query = getattr(self.okx_client, "get_positions_checked", None)
        if not callable(checked_query):
            await self._alert(
                f"orphan_stop_position_query_unavailable:{position_key}",
                f"Cannot verify current orphan position {position_key} after its "
                "protective stop triggered; refusing market-close escalation",
                "critical",
            )
            return "abort", None
        try:
            raw_positions = checked_query()
        except Exception as exc:
            await self._alert(
                f"orphan_stop_position_query_failed:{position_key}",
                f"Failed to query current orphan position {position_key}: {exc}",
                "critical",
            )
            return "abort", None
        if raw_positions is None or not isinstance(raw_positions, list):
            await self._alert(
                f"orphan_stop_position_query_failed:{position_key}",
                f"Could not confirm current orphan position {position_key} after "
                "its protective stop triggered; refusing market-close escalation",
                "critical",
            )
            return "abort", None

        try:
            for raw_position in raw_positions:
                if not isinstance(raw_position, dict):
                    raise ValueError("position response contains a non-object record")
                if (
                    raw_position.get("instId") != pos.symbol
                    or str(raw_position.get("posSide", "")).lower() != side
                ):
                    continue
                parsed_position = self.okx_client._parse_position(raw_position)
                if parsed_position is None:
                    raise ValueError("exchange position could not be parsed")
                if abs(float(parsed_position.quantity)) > 0:
                    return "found", parsed_position
        except (TypeError, ValueError, AttributeError) as exc:
            await self._alert(
                f"orphan_stop_position_invalid:{position_key}",
                f"Invalid current orphan position response for {position_key}: {exc}",
                "critical",
            )
            return "abort", None
        return "none", None

    async def _submit_orphan_market_close(
        self, current_position, side, quantity_coins, child_order_id,
        position_key, lifecycle_key,
    ):
        """提交 reduce-only 市价平仓并登记跟踪；失败仅告警不放行。"""
        if is_protected_symbol(current_position.symbol, "孤儿持仓止损触发后兜底平仓"):
            guard_skip_receipt(current_position.symbol, "孤儿持仓止损触发后兜底平仓")
            return
        market_side = "sell" if side == "long" else "buy"
        try:
            result = await asyncio.to_thread(
                self.okx_client.place_order,
                symbol=current_position.symbol,
                side=market_side,
                order_type="market",
                quantity=quantity_coins,
                leverage=int(getattr(current_position, "leverage", 1) or 1),
                reduce_only=True,
                pos_side=side,
                clOrdId=f"ORPHANCLOSE{hashlib.sha256(str(child_order_id).encode('utf-8')).hexdigest()[:20]}",
            )
        except Exception as exc:
            result = None
            error = str(exc)
        else:
            error = "exchange did not confirm market-close order"

        if (
            not isinstance(result, dict)
            or result.get("_failed", False)
            or str(result.get("sCode", "0")) != "0"
            or not result.get("ordId")
        ):
            if isinstance(result, dict):
                error = result.get("sMsg") or result.get("error") or error
            await self._alert(
                f"orphan_stop_market_close_failed:{position_key}",
                f"Protective stop triggered but reduce-only market close failed "
                f"for {position_key}: {error}",
                "critical",
            )
            return

        self._orphan_close_orders[lifecycle_key] = str(result["ordId"])
        await self._alert(
            f"orphan_stop_market_close_submitted:{position_key}",
            f"Protective stop triggered; submitted reduce-only market close for "
            f"remaining orphan position {position_key}",
            "critical",
        )

    async def _emergency_drawdown_protection(self, drawdown: float):
        """紧急回撤保护：降低仓位和杠杆"""
        logger.warning(f"Emergency drawdown protection activated: {drawdown:.1%}")

        # 按回撤程度降权
        reduction_factor = max(0.3, 1 - drawdown * 3)

        for strategy in self._dynamic_allocations:
            self._dynamic_allocations[strategy] *= reduction_factor

        # 不再归一化：归一化会把各策略权重按比例拉回 1.0，导致统一降权被完全抵消。
        # 保留权重和 < 1.0 的缺口，剩余资金自动回到现金，从而真实降低总敞口。
        total = sum(self._dynamic_allocations.values())
        logger.info(f"Emergency allocation adjustment (total={total:.3f}): {self._dynamic_allocations}")
        persist = getattr(self, "_persist_dynamic_allocations", None)
        if callable(persist):
            persist()
