"""r178.1 策略层止损档位上报口径（策略 → 执行层统一入口）。

策略族只维护自己的本地止损档位（state["stop_loss"] / dynamic_stop_loss / pos["stop_loss"]），
本模块把「档位被收紧」的事实上报给 ConditionalOrderManager.tighten_stop_loss
（source="strategy"：独立 60s 节流窗口，只紧不松/立即触发守卫/fail-closed 换单仍在 CM 侧统一执行）。

全程 fail-open：上报失败绝不阻断策略自身的软件止损触发链。
"""

from typing import Any

from loguru import logger

from utils.helpers import get_price_precision


async def report_stop_to_exchange(
    strategy: Any,
    symbol: str,
    direction: str,
    stop_price: float,
    stop_type: str,
) -> None:
    """将策略本地收紧后的止损价上报交易所兜底 SL（经 tighten_stop_loss 统一守卫）。"""
    try:
        cm = getattr(strategy, "_conditional_order_manager", None)
        if cm is None:
            return
        if direction not in ("long", "short"):
            return
        try:
            price = float(stop_price)
        except (TypeError, ValueError):
            return
        if not price or price <= 0:
            return
        trigger = round(price, get_price_precision(symbol))
        await cm.tighten_stop_loss(
            symbol, direction, trigger, stop_type=stop_type, source="strategy"
        )
    except Exception as e:
        logger.debug(f"[SL_SYNC] strategy stop report failed for {symbol} ({stop_type}): {e}")
