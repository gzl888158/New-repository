"""网格策略层的长线持仓闸门。

`_check_stop_loss_orders` 是复杂度已冻结的超长函数，把「时间止盈（§3）」与「时间衰减
退出（AGI-Enh4）」两条强制退出分支连同趋势底仓判定析出到这里，是为了让守仓逻辑落在
新模块而不是继续加厚巨石函数；§5 真实止损判定留在原处，永不经过本闸门。

判定语义（详见 `services/long_hold_guard`）：强上升趋势确认后，浮盈多头的时间/衰减退出
被整笔压制——趋势仍在时把底仓清光，随后要么高价回补、要么永久踏空，是纯成本磨损；
而浮亏、空头、数据缺失一律按原逻辑退出，止损永远放行。
"""
import math
import time
from typing import Any, Optional

from loguru import logger

from services.long_hold_guard import (
    SCOPE_TIME_EXIT,
    HoldVerdict,
    get_long_hold_guard,
    release_verdict,
)


def hold_pnl_pct(direction: Any, entry_price: Any, current_price: Any) -> float:
    """持仓方向浮盈比例；非法输入返回 NaN（调用方据此放行，不做任何压制）。"""
    try:
        entry = float(entry_price)
        last = float(current_price)
    except (TypeError, ValueError):
        return float("nan")
    if entry <= 0 or last <= 0:
        return float("nan")
    if str(direction or "").lower() == "short":
        return (entry - last) / entry
    return (last - entry) / entry


def _guard_for(strategy: Any):
    guard = getattr(strategy, "_long_hold_guard", None)
    if guard is not None:
        return guard
    return get_long_hold_guard(getattr(strategy, "config", None))


def verdict(strategy: Any, symbol: str, *, direction: str, entry_price: Any,
            current_price: Any, requested_ratio: float = 1.0) -> HoldVerdict:
    """强制退出前的底仓判定；引擎缺失、数据陈旧或任何异常一律按原动作放行。"""
    try:
        engine = getattr(strategy, "_regime_engine", None)
        detail: Optional[Any] = None
        regime: Optional[Any] = None
        if engine is not None:
            getter = getattr(engine, "get_symbol_trend_detail", None)
            if callable(getter):
                detail = getter(symbol)
            regime_getter = getattr(engine, "get_symbol_regime", None)
            if callable(regime_getter):
                regime = regime_getter(symbol)
        guard = _guard_for(strategy)
        result = guard.verdict(
            symbol, trend_detail=detail, regime=regime,
            pnl_pct=hold_pnl_pct(direction, entry_price, current_price),
            requested_ratio=requested_ratio, scope=SCOPE_TIME_EXIT, position_side=direction,
        )
        guard.log_verdict(result, context=f"{direction} entry={entry_price}")
        return result
    except Exception as exc:
        logger.debug(f"[LONG_HOLD] grid verdict failed for {symbol}: {exc}, releasing")
        return release_verdict(requested_ratio, symbol=symbol, scope=SCOPE_TIME_EXIT,
                               reason="grid_bridge_error")


async def check_time_exit(strategy: Any, symbol: str, sl_order: dict, *, direction: str,
                          entry_price: Any, last_price: Any, sl_price: float):
    """§3 时间止盈分支。返回 ``(handled, sl_price)``；handled=True 表示已强制退出。

    超时强平被底仓压制时返回 (False, 原 sl_price)：调用方继续走 §4/§5，止损不受影响。
    """
    hold_hours = (time.time() - strategy._position_entry_time[symbol]) / 3600.0
    if hold_hours >= strategy._max_hold_hours:
        hold = verdict(strategy, symbol, direction=direction, entry_price=entry_price,
                       current_price=last_price)
        if hold.suppress:
            logger.info(
                f"Time exit suppressed for {symbol} ({direction}): held {hold_hours:.1f}h, "
                f"trend holds the base position ({hold.reason})"
            )
            return False, sl_price
        logger.info(
            f"Time exit triggered for {symbol}: held {hold_hours:.1f}h >= "
            f"max {strategy._max_hold_hours}h, force closing position"
        )
        await strategy._trigger_stop_loss(symbol, sl_order)
        return True, sl_price

    if hold_hours >= strategy._time_exit_after_hours and strategy._time_exit_partial_pct > 0:
        # 部分退出：把止盈价收紧到接近当前价，让执行层做部分平仓（仅多头，与原逻辑一致）
        if direction == "long" and entry_price:
            tight_target = float(entry_price) * (1 + strategy._breakeven_trigger_pct * 0.5)
            if tight_target > sl_price:
                logger.info(
                    f"Time partial exit for {symbol}: held {hold_hours:.1f}h >= "
                    f"{strategy._time_exit_after_hours}h, tightening stop to breakeven"
                )
                await strategy._update_stop_loss_order(symbol, tight_target)
                sl_price = tight_target
    return False, sl_price


async def check_urgency_exit(strategy: Any, symbol: str, sl_order: dict, *, direction: str,
                             entry_price: Any, last_price: Any) -> None:
    """AGI-Enh4 时间衰减退出（持仓过久且利润微薄时主动平仓），同样先过底仓闸门。

    根因：亏损交易持仓 40-95 分钟、价格波幅仅 0.02-0.10%，最终被 ghost_close 兜底随机
    归因 "unknown"；这里主动退出并记录正确原因。但强趋势里的微利多头退出只是把底仓
    换成一次全额往返成本，故由闸门压制。
    """
    entry_ts = getattr(strategy, "_position_entry_time", {}).get(symbol, 0)
    if entry_ts <= 0:
        return
    hold_hours = (time.time() - entry_ts) / 3600.0
    unrealized_pnl_pct = hold_pnl_pct(direction, entry_price, last_price)
    if not math.isfinite(unrealized_pnl_pct):
        return
    urgency_hours = getattr(strategy, "_urgency_exit_hours", 2.0)
    urgency_min_pnl = getattr(strategy, "_urgency_exit_min_pnl_pct", 0.0015)
    if hold_hours <= urgency_hours or abs(unrealized_pnl_pct) >= urgency_min_pnl:
        return
    hold = verdict(strategy, symbol, direction=direction, entry_price=entry_price,
                   current_price=last_price)
    if hold.suppress:
        logger.info(
            f"AGI-Enh4: Urgency exit suppressed for {symbol} ({direction}) — held "
            f"{hold_hours:.1f}h, unrealized_pnl={unrealized_pnl_pct:.4%}, "
            f"trend holds the base position ({hold.reason})"
        )
        return
    logger.info(
        f"AGI-Enh4: Urgency exit for {symbol} ({direction}) — held {hold_hours:.1f}h > "
        f"{urgency_hours:.1f}h, unrealized_pnl={unrealized_pnl_pct:.4%} < "
        f"{urgency_min_pnl:.4%}, closing to prevent cost erosion"
    )
    # 触发止损流程（复用 _trigger_stop_loss 的清理逻辑）
    sl_order["status"] = "triggered"
    sl_order["exit_reason"] = "urgency_exit"
    await strategy._trigger_stop_loss(symbol, sl_order)
