"""O4a: post_only 入场单被交易所秒撤时，按 fresh touch 重挂一次。

根因：post_only 挂在触价（bid/ask），在「下单前二次校验→REST 落单」的百毫秒窗口内
行情穿越，OKX 对会变成 taker 的 post_only 直接取消（state=canceled，存活通常 <10s）。
本地原先直接关闭记录为 cancelled，该次入场丢失。

O4a：检测到秒撤后用 fresh ticker 重报触价重挂 1 次。
约束：
  - 每信号限重挂 MAX_REPLACE_PER_SIGNAL 次（order_info._o4_replace_count 计数），防止循环；
  - 每 symbol 冷却 REPLACE_COOLDOWN_SEC，避免行情剧烈时高频 churn；
  - 仅入场单（非 reduce_only / 非平仓信号）；
  - 重挂失败（无 ticker / 仍穿越 / 下单失败）则回退原 cancelled 处理。
"""
import asyncio
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

from execution.pretrade_guard import requote_post_only
from ._critical_io import critical_to_thread

# 超过该时长仍被交易所 cancel 视为普通撤单（非秒撤穿价），不重挂
INSTANT_CANCEL_SEC = 10.0
# 同一 symbol 重挂冷却，避免行情剧烈时高频 churn
REPLACE_COOLDOWN_SEC = 30.0
# O4c：每信号最多重挂次数（震荡市秒撤常连续发生，1 次不足以等到扫单间隙）
MAX_REPLACE_PER_SIGNAL = 3
# O4b：挂单存活超过该时长才允许 amend（新单不追价）
AMEND_MIN_AGE_SEC = 5.0
# O4b：同一 symbol amend 冷却，限制行情跳动时的 amend 频率
AMEND_COOLDOWN_SEC = 10.0

_CLOSE_SIGNAL_KW = (
    "stop_loss", "take_profit", "close", "reduce",
    "exit", "tp", "liquidation", "margin_call",
)


class PostOnlyRequoteMixin:
    """post_only 秒撤重挂（O4a）。"""

    async def _try_replace_post_only_on_instant_cancel(
        self, exchange_order_id: str, order_info: Dict[str, Any], state: str
    ) -> bool:
        """post_only 入场单被交易所秒撤时重挂一次；成功返回 True。

        成功时：登记新订单到 _active_orders / pending_fill / deferred_store，
        并关闭旧 open 记录（exit_reason=cancelled）。调用方仍需把旧 exchange_order_id
        加入 orders_to_remove。
        """
        if state == "failed":
            return False
        replace_count = int(order_info.get("_o4_replace_count", 0) or 0)
        if order_info.get("order_type") != "post_only" or replace_count >= MAX_REPLACE_PER_SIGNAL:
            return False
        reduce_only = bool(order_info.get("reduce_only", False))
        signal_type = str(order_info.get("signal_type", "")).lower()
        if reduce_only or any(k in signal_type for k in _CLOSE_SIGNAL_KW):
            return False
        create_time = order_info.get("create_time")
        if not isinstance(create_time, datetime):
            return False
        if (datetime.now() - create_time).total_seconds() > INSTANT_CANCEL_SEC:
            return False
        symbol = order_info.get("symbol", "")
        cooldown = getattr(self, "_o4_replace_cooldown", None)
        if cooldown is None:
            cooldown = self._o4_replace_cooldown = {}
        last = cooldown.get(symbol)
        if last and (datetime.now() - last).total_seconds() < REPLACE_COOLDOWN_SEC:
            return False

        try:
            ticker = await self.okx_client.get_ticker_async(symbol)
            if not ticker:
                return False
            bid = float(ticker.get("bidPx", 0) or 0)
            ask = float(ticker.get("askPx", 0) or 0)
            if not (bid > 0 and ask > 0):
                return False
            direction = order_info.get("direction") or order_info.get("side") or ""
            d = str(direction).lower()
            old_price = float(order_info.get("price", 0) or 0)
            new_price: Optional[float] = requote_post_only(old_price, direction, bid, ask)
            if new_price is None:
                # 未穿越但仍被秒撤：按方向贴触价重挂
                new_price = ask if d in ("short", "sell") else bid
            if new_price <= 0 or new_price == old_price:
                return False

            side = order_info.get("side") or ("sell" if d in ("short", "sell") else "buy")
            result = await asyncio.wait_for(
                critical_to_thread(self, 
                    self.okx_client.place_order,
                    symbol=symbol, side=side, order_type="post_only",
                    quantity=float(order_info.get("quantity", 0) or 0),
                    price=new_price,
                    leverage=int(order_info.get("leverage", 1) or 1),
                    pos_side=order_info.get("pos_side"),
                    reduce_only=False,
                ),
                timeout=15.0,
            )
            if not isinstance(result, dict) or result.get("_failed") or not result.get("ordId"):
                return False
            new_id = str(result["ordId"])
            new_info = dict(order_info)
            new_info["exchange_order_id"] = new_id
            new_info["price"] = new_price
            new_info["create_time"] = datetime.now()
            new_info["_o4_replace_count"] = replace_count + 1
            new_info["status"] = "pending"
            self._active_orders[new_id] = new_info
            self._persist_active_order(new_id, new_info)
            await critical_to_thread(self, self._persist_order_pending, new_info, new_id)  # r152/L3
            # 新订单登记延后 TP/SL 与 pending_fill 记录，与原下单链路一致
            self._defer_conditional(new_id, new_info, symbol)
            self._save_entry_trade_record({
                "id": new_id,
                "symbol": symbol,
                "strategy_name": order_info.get("strategy_name", ""),
                "side": direction,
                "order_type": "post_only",
                "signal_type": order_info.get("signal_type", ""),
                "quantity": float(order_info.get("quantity", 0) or 0),
                "price": new_price,
                "filled_price": 0.0,
                "leverage": int(order_info.get("leverage", 1) or 1),
                "margin": float(order_info.get("quantity", 0) or 0) * new_price
                    / int(order_info.get("leverage", 1) or 1),
                "pnl": 0.0, "pnl_percent": 0.0, "fees": 0.0,
                "create_time": datetime.now(),
                "trace_id": order_info.get("trace_id", ""),
            }, new_id, True)
            # 关闭旧 open 记录（旧订单已被交易所撤销）
            self._deferred_store().pop(exchange_order_id, None)
            try:
                self.sqlite_storage.update_trade_record(
                    exchange_order_id,
                    {
                        "status": "closed",
                        "close_time": datetime.now().isoformat(),
                        "exit_reason": "cancelled",
                        "pnl": 0.0, "pnl_percent": 0.0,
                    },
                )
            except Exception as e:
                logger.debug(f"O4a: close old record failed {exchange_order_id}: {e}")
            cooldown[symbol] = datetime.now()
            logger.info(
                f"O4a instant-cancel re-place: {symbol} {direction} "
                f"{old_price:.4f}->{new_price:.4f} old={exchange_order_id} new={new_id}"
            )
            return True
        except Exception as e:
            logger.debug(f"O4a re-place failed for {exchange_order_id}: {e}")
            return False

    async def _try_amend_post_only_to_touch(
        self, exchange_order_id: str, order_info: Dict[str, Any]
    ) -> bool:
        """O4b: live 入场 post_only 挂单贴最新触价 amend（不改 ordId）。

        触价漂移后挂单会滞留簿内（成交率下降），或行情反向穿越时被交易所秒撤。
        amend 在撤单发生前把价格跟到触价，O4a 仅作为秒撤后的兜底。
        约束：仅入场单；挂单存活 >= AMEND_MIN_AGE_SEC；每 symbol 冷却 AMEND_COOLDOWN_SEC；
        触价未漂移（new==old）不动；amend 被拒（如已终态）静默回退，交给 O4a/超时逻辑处理。
        """
        if order_info.get("pending_tier") or order_info.get("order_type") != "post_only":
            return False
        if bool(order_info.get("reduce_only", False)):
            return False
        signal_type = str(order_info.get("signal_type", "")).lower()
        if any(k in signal_type for k in _CLOSE_SIGNAL_KW):
            return False
        create_time = order_info.get("create_time")
        if not isinstance(create_time, datetime):
            return False
        if (datetime.now() - create_time).total_seconds() < AMEND_MIN_AGE_SEC:
            return False
        symbol = order_info.get("symbol", "")
        cooldown = getattr(self, "_o4_amend_cooldown", None)
        if cooldown is None:
            cooldown = self._o4_amend_cooldown = {}
        last = cooldown.get(symbol)
        if last and (datetime.now() - last).total_seconds() < AMEND_COOLDOWN_SEC:
            return False
        try:
            ticker = await self.okx_client.get_ticker_async(symbol)
            if not ticker:
                return False
            bid = float(ticker.get("bidPx", 0) or 0)
            ask = float(ticker.get("askPx", 0) or 0)
            if not (bid > 0 and ask > 0):
                return False
            direction = order_info.get("direction") or order_info.get("side") or ""
            d = str(direction).lower()
            old_price = float(order_info.get("price", 0) or 0)
            new_price: Optional[float] = requote_post_only(old_price, direction, bid, ask)
            if new_price is None:
                # 未穿越：贴当前触价（long→bid / short→ask），触价未漂移则不动
                new_price = ask if d in ("short", "sell") else bid
            if new_price <= 0 or new_price == old_price:
                return False
            result = await asyncio.wait_for(
                critical_to_thread(self, 
                    self.okx_client.amend_order, symbol, exchange_order_id, new_price
                ),
                timeout=15.0,
            )
            if not result:
                return False
            order_info["price"] = new_price
            self._persist_active_order(exchange_order_id, order_info)
            cooldown[symbol] = datetime.now()
            logger.info(
                f"O4b amend to touch: {symbol} {direction} "
                f"{old_price:.4f}->{new_price:.4f} ord={exchange_order_id}"
            )
            return True
        except Exception as e:
            logger.debug(f"O4b amend failed for {exchange_order_id}: {e}")
            return False
