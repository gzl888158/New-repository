"""现货网格的资金基数与买入敞口预检（#409 签字）。

从 `spot_grid_strategy` 抽出：复杂度冻结门禁要求新逻辑进新文件，且 `_trigger_grid_order`
已在超长函数名单里。全部为机械搬移＋#409 口径修正，行为以逐行等价为准。
"""
from typing import Tuple

from loguru import logger

from strategies.spot_grid_dust import dust_adjusted_exposure


def effective_capital(strategy) -> float:
    """账户总权益 totalEq 为资金基数（USDT 现金腿只作回退），失败 fail-closed 0。30s TTL 缓存。

    #409 实盘因果：旧实现先取 USDT 现金腿 eq（5.1533）而非 totalEq（29.1118），策略帽被压到
    0.82 USDT（< 执行器 5.0 下限）仍被统一仓位覆盖成 6.41 成交。资金基数＝整本账权益；
    可买性另由 `_get_available_usdt_balance` 在下单前把关，两者口径不混用。
    """
    import time
    now = time.time()
    if strategy._capital_cache_value > 0 and (now - strategy._capital_cache_ts) < strategy._capital_cache_ttl:
        return strategy._capital_cache_value
    try:
        account_info = strategy.okx_client.get_account_info()
        if account_info:
            total_eq = float(account_info.get("totalEq", 0) or 0)
            if total_eq > 0:
                strategy._capital_cache_value = total_eq
                strategy._capital_cache_ts = now
                return total_eq
            for detail in account_info.get("details", []):
                if detail.get("ccy") == "USDT":
                    eq = float(detail.get("eq", 0) or 0)
                    if eq > 0:
                        strategy._capital_cache_value = eq
                        strategy._capital_cache_ts = now
                        return eq
    except Exception as e:
        logger.warning(f"[spot_grid] get_account_info failed: {e}")
    logger.warning("[spot_grid] 账户权益查询失败，返回 0（fail-closed）")
    return 0.0


async def buy_exposure_headroom(strategy, symbol: str, base_position: float, price: float,
                                trading_capital: float, allocation: float) -> Tuple[bool, float, float]:
    """买入前的单币种/全策略敞口预检；返回 (ok, 钳后 base_position, 剩余策略帽)。

    ok=False ⇒ 已达敞口上限，调用方应跳过下单；剩余策略帽随信号携带（#409-B），
    由 signal_processor 在统一仓位之后钳制最终数量。
    """
    max_symbol_exposure = trading_capital * allocation * 1.0
    base_position = min(base_position, max_symbol_exposure)
    current_holdings = await strategy._get_current_holdings(symbol)
    ticker = await strategy.okx_client.get_ticker_async(symbol)
    current_holdings_value = await dust_adjusted_exposure(
        strategy.okx_client, symbol, current_holdings, float(ticker["last"]) if ticker else price)
    remaining_cap = max(0.0, max_symbol_exposure - current_holdings_value)
    if current_holdings_value + base_position > max_symbol_exposure + 1e-9:
        logger.debug(
            f"Spot Grid {symbol}: skip buy, symbol exposure {current_holdings_value:.2f} + "
            f"{base_position:.2f} > cap {max_symbol_exposure:.2f}")
        return False, base_position, remaining_cap

    total_exposure = 0.0
    for sym, pos in strategy._active_positions.items():
        pos_qty = float(pos.get("quantity", 0))
        if pos_qty <= 0:
            continue
        if sym == symbol:
            # 同币种用上面已查的实时价（#412：旧 ref_price 从未定义，命中即 NameError 打断下单）
            pos_price = float(ticker["last"]) if ticker else price
        else:
            t = await strategy.okx_client.get_ticker_async(sym)
            pos_price = float(t["last"]) if t else float(pos.get("avg_price", 0))
        total_exposure += pos_qty * pos_price
    if total_exposure + base_position > trading_capital * allocation * 1.0 + 1e-9:
        logger.debug(
            f"Spot Grid {symbol}: skip buy, total exposure {total_exposure:.2f} + "
            f"{base_position:.2f} > strategy cap {trading_capital * allocation * 1.0:.2f}")
        return False, base_position, remaining_cap
    return True, base_position, remaining_cap