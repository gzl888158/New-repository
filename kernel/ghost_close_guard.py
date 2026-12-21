"""在途平仓单守卫（r200）。

ghost_close 竞态的根因：引擎平仓单已经成交、交易所持仓已归零，但 OrderExecutor
的成交跟踪尚未处理这笔平仓回报（实测 11:50:27 成交、11:50:30 才处理）；期间
对账只看「交易所无持仓」就把 open 记录写成 ghost_close+pnl=0，随后真实平仓
回报又找不到 open 记录。本模块只读内存/交易所挂单快照，判断某条本地 open
记录是否正被一笔在途引擎平仓单覆盖；命中时调用方延后 ghost_close 一轮。

覆盖来源：
1. OrderExecutor._active_orders：已受理、尚未完成终态处理的 reduce-only 平仓单；
2. get_orders() 返回的交易所未完结挂单（reduceOnly），覆盖重启后本地内存丢失。

口径保守：无法判断平仓单对应 long 还是 short（如 direction='close' 且无
pos_side）时，对该 symbol 的所有 open 记录都延后，宁可晚一轮也不抢跑错账。
"""
from collections.abc import Mapping
from typing import Any, Iterable, Optional, Set, Tuple

__all__ = ["closing_order_target", "collect_closing_targets", "has_inflight_close"]

# 与 OrderExecutor._prelude 的平仓 signal_type 判据保持同一组词根。
_CLOSE_SIGNAL_TOKENS = (
    "stop_loss", "stop", "take_profit", "close", "reduce",
    "liquidation", "margin_call", "exit", "trailing", "tp",
)
_POSITION_SIDES = ("long", "short")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("true", "1", "yes")


def _position_side(value: Any) -> Optional[str]:
    side = str(value or "").strip().lower()
    return side if side in _POSITION_SIDES else None


def closing_order_target(
    order_info: Mapping[str, Any], *, exchange_pending: bool = False
) -> Optional[Tuple[str, Optional[str]]]:
    """若 order_info 是平仓单，返回 (symbol, 被平持仓方向 long/short/None 未知)。"""
    if not isinstance(order_info, Mapping):
        return None
    is_close = _truthy(order_info.get("reduceOnly" if exchange_pending else "reduce_only"))
    if not is_close and not exchange_pending:
        signal_type = str(order_info.get("signal_type") or "").lower()
        is_close = any(token in signal_type for token in _CLOSE_SIGNAL_TOKENS)
    if not is_close:
        return None
    symbol = str(
        order_info.get("instId") if exchange_pending else order_info.get("symbol")
    )
    if not symbol:
        symbol = str(order_info.get("symbol") or order_info.get("instId") or "")
    if not symbol:
        return None

    held_side = _position_side(order_info.get("posSide") or order_info.get("pos_side"))
    if held_side is None:
        action = str(order_info.get("direction") or "").strip().lower()
        if action not in ("buy", "sell", "long", "short"):
            action = str(order_info.get("side") or "").strip().lower()
        # 内部 order_data 的 direction=buy/sell 是“下单动作”：买平空、卖平多；
        # direction=long/short 已直接表示被平持仓方向（见 _resolve_track_direction）。
        if action == "buy":
            held_side = "short"
        elif action == "sell":
            held_side = "long"
        elif action in _POSITION_SIDES:
            held_side = action
    return symbol, held_side


def collect_closing_targets(
    active_orders: Any, pending_orders: Optional[Iterable[Mapping[str, Any]]] = None
) -> Set[Tuple[str, Optional[str]]]:
    """汇总内存活跃单与交易所挂单中的在途平仓目标（symbol, held_side）。"""
    targets: Set[Tuple[str, Optional[str]]] = set()
    if isinstance(active_orders, Mapping):
        for info in list(active_orders.values()):
            target = closing_order_target(info)
            if target is not None:
                targets.add(target)
    for order in pending_orders or ():
        target = closing_order_target(order, exchange_pending=True)
        if target is not None:
            targets.add(target)
    return targets


def has_inflight_close(
    record: Mapping[str, Any], closing_targets: Set[Tuple[str, Optional[str]]]
) -> bool:
    """本地 open 记录是否正被在途平仓单覆盖（方向未知时保守返回 True）。"""
    if not closing_targets or not isinstance(record, Mapping):
        return False
    symbol = str(record.get("symbol") or "")
    if not symbol:
        return False
    raw_side = str(record.get("side") or "").strip().lower()
    record_side = _position_side(raw_side)
    if record_side is None:
        # 开仓记录兼容旧口径 side=buy/sell：buy=做多、sell=做空。
        if raw_side == "buy":
            record_side = "long"
        elif raw_side == "sell":
            record_side = "short"
    for target_symbol, target_side in closing_targets:
        if target_symbol != symbol:
            continue
        if target_side is None or record_side is None or target_side == record_side:
            return True
    return False
