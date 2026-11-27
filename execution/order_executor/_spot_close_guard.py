"""#461 现货平仓腿的持仓真值尺（ghost 门里现货那一腿）。

`_executor.py` 是冻结件（`complexity_freeze` 规则 B：存量文件不许膨胀），新逻辑按门禁指示
另立模块，这里只放一件事：把「这笔现货平仓到底有没有仓」的判据收敛成一把尺。

为什么必须另有一把尺（2026-11-27 实盘取证，原件 `docs/ops/_r102b_load_and_window.txt` §4）：
`/api/v5/account/positions` 只返回衍生品行，现货交易对永远不在里面。ghost 门把它当唯一凭证，
于是 ETH-USDT 的真金（交易所现金余额 0.0276424548 ETH ≈ 48.1 USDT）全天 115 次被判成幻影，
`data/orders.db` 里 `rejected` + `exchange_order_id IS NULL`——交易所从未受理；而止盈与软件
止损共用同一条 close，两条腿都在这道门前面被挡掉 ⇒ 引擎活着也出不去。

尺子本身沿用 `kernel/spot_holdings` 的三态契约：True＝有持币（不是幻影）、
False＝余额确实为 0（可以按幻影处理）、None＝无法核验（调用方必须保持 skip 且不得清账）。
"""
import asyncio
from typing import Any, Dict, Optional, Tuple

from loguru import logger

from kernel.spot_holdings import fetch_spot_holdings, is_spot_symbol, spot_quantity_held


class SpotCloseGuardMixin:
    """ghost 门的现货腿：现金余额才是凭证。宿主＝OrderExecutor（只用 `self.okx_client`）。"""

    async def spot_leg_holding(self, symbol: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """返回 (可提交的最小持仓行, 无法核验标志)；非现货交易对一律 (None, False)＝不参与。"""
        if not is_spot_symbol(symbol):
            return None, False
        held = spot_quantity_held(
            await asyncio.to_thread(fetch_spot_holdings, self.okx_client), symbol
        )
        if held is None:
            logger.warning(
                f"P10 spot holdings unverifiable for {symbol}: keeping the ghost-skip "
                f"and NOT closing the open record (fail-closed)"
            )
            return None, True
        if held <= 0:
            return None, False
        logger.info(
            f"P10 spot holding confirmed for {symbol}: cash balance {held:g} > 0, "
            f"not a ghost — submitting the close"
        )
        return {"instId": symbol, "pos": str(held), "posSide": ""}, False

    async def close_ghost_open_record(self, symbol: str) -> None:
        """真幻影：把 `trade_records` 里该 symbol 的 open 记录关掉，免得每 ≈110 s 重新判一次。

        #459＝这里原本调 `SQLiteStorage.delete_open_record(symbol, pos_side)`：该方法不存在，
        且第二参在真实 API（`:609 close_open_record`）里是 `strategy_name`。2026-11-27 实盘
        123/123 次清理全部抛 AttributeError，并被 `except Exception` 的 DEBUG 判词吞掉类型
        ——日志里 `AttributeError` 一词 0 次，本地账因此永远清不掉。判词现按 `类型名: 消息` 打。
        """
        try:
            await asyncio.to_thread(
                self.sqlite_storage.close_open_record, symbol, None, "ghost_close"
            )
        except Exception as exc:
            logger.warning(f"Ghost position cleanup failed: {type(exc).__name__}: {exc}")
