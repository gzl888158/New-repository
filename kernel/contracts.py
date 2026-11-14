"""统一合约面值换算入口（P0-5）。

系统内唯一的「币数 ↔ 合约张数」换算与 lot 取整实现：
- 交易流水/持仓分析口径统一为「币数」；OKX 持仓与下单口径为「张数」；
- ctVal（合约面值，张→币 乘数）换算一律走本模块，禁止各模块内联乘除 ctVal。

各 client（OKXClient / LocalOKXClient）负责获取并缓存 instrument 元数据，
换算数学统一委托本模块，保证流水、持仓、风控、归因口径一致。
"""
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "parse_face_value",
    "coins_to_contracts",
    "contracts_to_coins",
    "round_to_lot",
    "lot_decimals",
    "is_spot_inst",
    "notional_from_contracts",
    "PSEUDO_SOURCES",
]

# 对账/回填写入 trade_records.strategy_name 的伪来源标签：它们不是交易决策，既不计入系统级
# 换手预算，也不是可暂停/可热更新的策略。定义放在 kernel 层——decision（换手预算）与 core
# （智能体学习）两侧都要用，任何一方引用另一方都会造成 core<->decision 循环依赖。
PSEUDO_SOURCES: Tuple[str, ...] = ("bill_backfill", "sync")


def is_spot_inst(symbol: Any) -> bool:
    """是否现货 instId（ETH-USDT 现货；ETH-USDT-SWAP 永续、BTC-USD-260327 交割都不是）。

    现货与合约的量纲不同：现货 minSz/下单量单位是币，且 `/api/v5/account/positions`
    里根本没有现货条目（现货是余额不是持仓）；任何按 instId 做规格校验或持仓裁剪的地方
    都必须先分清这两类，否则会拿合约口径去卡现货。
    """
    text = str(symbol or "")
    return text.endswith(("-USDT", "-USD", "-USDC"))


def lot_decimals(lot_sz: Any, default: int = 3) -> int:
    """lotSz 对应的小数位数（下单数量精度）。

    必须兼容科学计数：OKX 现货 ETH-USDT lotSz=0.000001、BTC-USDT=0.00000001，
    `str(float(0.000001))` 得到 `'1e-06'`，按 `split('.')` 数位数会取不到小数点而返回 0，
    于是 `round(0.05, 0) == 0.0`——现货网格/马丁的开仓与止盈止损数量被静默归零，
    仓位既下不去也平不掉（2026-11-13 实盘 ETH-USDT 每轮止损都在此空转）。
    """
    try:
        lot = Decimal(str(lot_sz).strip())
    except (ArithmeticError, InvalidOperation, ValueError, TypeError):
        return default
    if lot <= 0:
        # lotSz 缺失/为 0 属异常元数据，退回默认精度而不是按 0 位小数把数量抹成整数
        return default
    decimals = -int(lot.as_tuple().exponent)
    return max(0, min(12, decimals))


def parse_face_value(info: Optional[Dict[str, Any]]) -> float:
    """从 instrument 元数据安全解析 ctVal；缺失/非法时返回 1.0（现货口径）。"""
    if not info:
        return 1.0
    try:
        ct_val = float(info.get("ctVal") or "1")
    except (TypeError, ValueError):
        return 1.0
    return ct_val if ct_val > 0 else 1.0


def coins_to_contracts(coin_qty: float, ct_val: float) -> float:
    """币数 → 合约张数。ct_val <= 0 时原值兜底（fail-open 交由交易所校验）。"""
    if ct_val <= 0:
        return coin_qty
    return coin_qty / ct_val


def contracts_to_coins(contract_qty: float, ct_val: float) -> float:
    """合约张数 → 币数。ct_val <= 0 时原值兜底。"""
    if ct_val <= 0:
        return contract_qty
    return contract_qty * ct_val


def round_to_lot(quantity: float, lot_sz: float, round_up: bool = False,
                 min_one_lot: bool = False) -> float:
    """按 lotSz 取整数量（合约张数）。

    round_up=False（开仓）：向下取整到 lot 倍数；min_one_lot=True 时
    0 < quantity < lot 保底 1 lot（R71 口径，避免小账户 Kelly 量被静默丢弃）。
    round_up=True（减仓/平仓）：向上取整到 lot 倍数，避免残留小于 1 lot 的仓位。
    lot_sz <= 0 时原值返回（fail-open）。
    """
    if lot_sz <= 0:
        return quantity
    d_qty = Decimal(str(quantity))
    d_lot = Decimal(str(lot_sz))
    if round_up:
        rounded = (d_qty / d_lot).quantize(Decimal("1"), rounding=ROUND_UP) * d_lot
    else:
        rounded = (d_qty / d_lot).quantize(Decimal("1"), rounding=ROUND_DOWN) * d_lot
        if min_one_lot and rounded == 0 and quantity > 0:
            rounded = d_lot
    return float(rounded)


def notional_from_contracts(price: float, contract_qty: float, ct_val: float) -> float:
    """名义价值（USD）= 价格 × 合约张数 × ctVal。"""
    return price * contract_qty * ct_val
