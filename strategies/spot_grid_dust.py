"""现货网格粉尘敞口判定（2026-11-22 首单永拒根因修复，方案 A）。

粉尘定义（满足其一即视为不可交易余额）：余额市值 < 0.01 USDT；数量 < max(minSz, lotSz)。
粉尘低于交易所最小下单量、无法卖出；若计入敞口，dust + base_position(=cap) > cap + 1e-9
恒真，首单必被自家上限拦截（生产实测 ARB 粉尘市值 4.78e-06 USDT 即触发）。
"""
from utils.helpers import safe_float


async def dust_adjusted_exposure(okx_client, symbol: str, holdings: float, ref_price: float) -> float:
    """返回计入敞口的持仓市值；粉尘按 0 计，真实持仓返回 holdings * ref_price。"""
    value = holdings * ref_price
    if value < 0.01:
        return 0.0
    if holdings > 0:
        info = await okx_client.get_instrument_info_async(symbol) or {}
        if holdings < max(safe_float(info.get("minSz")), safe_float(info.get("lotSz"))):
            return 0.0
    return value
