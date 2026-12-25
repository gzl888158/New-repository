"""现货平仓数量裁剪：按 base 币可卖余额校正（现货没有"持仓"）。

根因：`/api/v5/account/positions` 只返回衍生品条目，现货是余额不是持仓。
平仓数量守卫沿用合约侧的持仓裁剪，对 ETH-USDT 现货恒得到 0 → 数量被裁成 0，
止损/止盈信号在 `_executor` 里被当成"已成交"直接丢弃（2026-11-14 实盘每轮
spot_grid 止损都在此空转，仓位既平不掉也记不到账）。

口径与策略侧一致：`spot_grid_strategy._get_current_holdings` 取的是
`get_spot_balance(base)["available"]`，所以这里也必须按 available 裁剪，
否则会出现"策略按持仓记账下单、执行按全部余额放行"的超卖。

失败语义（决定 fail-open 还是确认空仓，必须区分）：
- None  → 查询失败/响应异常 → 保留原数量，止损优先保平仓；
- 0.0   → 交易所确认无币 → 归零，跳过下单，避免无效卖单；
- 0<x<qty → 裁到 x，残量由成交后清尾补齐。
"""
import asyncio
from typing import Optional

from loguru import logger
from ._critical_io import critical_to_thread


class SpotCloseQtyMixin:
    """现货平仓数量裁剪（由 CloseQtyGuardMixin 继承使用）。"""

    def _spot_available_checked(self, symbol: str) -> Optional[float]:
        """现货 base 币可卖余额（同步，供 to_thread 卸载）；None=查询失败，0=确认无币。"""
        base_ccy = str(symbol or "").split("-")[0]
        try:
            balance = self.okx_client.get_spot_balance(base_ccy)
        except Exception as exc:
            logger.debug(f"[CLOSE-QTY] spot balance query error {symbol}: {exc}")
            return None
        if not isinstance(balance, dict):
            return None
        try:
            return max(0.0, float(balance.get("available") or 0.0))
        except (TypeError, ValueError):
            return None

    async def _cap_close_qty_to_spot_balance(self, symbol: str, quantity: float) -> float:
        """现货平仓数量裁剪到可卖余额（与策略侧 holdings 同口径：available）。"""
        try:
            held = await critical_to_thread(self, self._spot_available_checked, symbol)
        except Exception as exc:
            logger.debug(f"[CLOSE-QTY] spot balance task error {symbol}: {exc}")
            return float(quantity)
        if held is None:
            return float(quantity)  # fail-open：查不到余额不能阻止止损
        if held <= 0:
            return 0.0
        capped = min(float(quantity), held)
        if capped < float(quantity):
            logger.info(
                f"[CLOSE-QTY] cap spot close qty {symbol}: {quantity:.6f} -> {capped:.6f} "
                f"(available {held:.6f})"
            )
        return capped
