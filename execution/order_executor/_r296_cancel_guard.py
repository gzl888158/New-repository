"""r296 P2-5 撤单未成交入场单不再落 open 记录（ghost_close 源头修复）。

实盘 2026-12-28 17:10:34：XRP post_only 7 张在回报解析期间被交易所撤单（零成交），
旧流程仍进入后置落库写 open 记录，7 秒后被对账 ghost_close 并计预估手续费、发
ghost_close WARNING。仅当非平仓单、终态 canceled/cancelled 且零成交时跳过落库；
其余状态（已成交/状态未知/平仓单）行为不变。
"""
from loguru import logger


def handle_canceled_unfilled(order_state, fill_sz, fill_px, is_close_signal,
                             symbol, exchange_order_id) -> bool:
    if is_close_signal:
        return False
    state = str(order_state or "").lower()
    if state not in ("canceled", "cancelled"):
        return False
    try:
        if float(fill_sz or 0) > 0 or float(fill_px or 0) > 0:
            return False
    except (TypeError, ValueError):
        return False
    logger.info(
        f"Skipping entry trade record for canceled unfilled order "
        f"{exchange_order_id} {symbol}"
    )
    return True
