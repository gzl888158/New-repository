"""挂单保证金归属（r172）——把账户 `frozenBal` 里的挂单占用拆成「系统在挂」与「框架外手动」。

**Why 单独成模块**：`risk/margin_attribution.py` 只解释持仓保证金（trade_records open 行 +
P7-4 手动仓快照）。挂单不是持仓：它们不在 `trade_records` 里，却真实计入账户
`used_margin`（= max(frozenBal, eq-availBal)）。混用账户上只要有一笔 12U 手动限价单，
对账 delta 就恒为 −12U，`skipping offensive optimization` 全天生效——这就是 r171 M5：
利用率引擎的进攻档不是“策略不想用钱”，而是被一笔不归因的挂单永久关掉。

**口径**：
1. 只处理 SWAP 普通挂单；`reduceOnly=true`、`isTpLimit=true`、`tdMode=cash` 不占新保证金。
2. 保证金估算 = 剩余张数 → 币数 × 委托价 / 杠杆。OKX `/trade/orders-pending` 不返回
   `imr`/`notionalUsd`，只能按同一公式从订单字段重算；宁可不归因（unknown）也不猜。
3. 归属只看 `clOrdId` 前缀：本系统下单统一由 `IdempotencyMixin` 生成
   `{execution.idempotency_prefix}...`（默认 `okxqt`）；空 `clOrdId` 或其它前缀＝框架外。
4. 拿不到合约面值/价格/杠杆的订单计入 `unknown_count`，不进入任何桶——对账继续
   fail-closed，而不是用缺省值把差额抹平。

**边界**：net 模式下用户手动下的**平仓**限价单若未带 `reduceOnly`，会被按开仓估算而
多算外部保证金 → delta 变大 → 对账失败（fail-closed）。这是刻意选择：宁可继续不优化，
也不把真实占用误算成可释放额度。R1-1 子账户隔离后该口径只用于系统自身挂单。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, NamedTuple

from kernel.numeric import safe_float

DEFAULT_SYSTEM_PREFIX = "okxqt"


class PendingMarginSplit(NamedTuple):
    """挂单保证金按归属拆分。"""

    strategy_margin: float = 0.0   # clOrdId 命中系统前缀
    external_margin: float = 0.0   # 空/其它 clOrdId（手动或框架外）
    strategy_count: int = 0
    external_count: int = 0
    unknown_count: int = 0         # 面值/价格/杠杆缺失，未归因


def system_cl_ord_prefix(config: Any) -> str:
    """系统 clOrdId 前缀：与订单执行器同源（execution.idempotency_prefix）。"""
    execution = (config or {}).get("execution", {}) if isinstance(config, dict) else {}
    raw = execution.get("idempotency_prefix", DEFAULT_SYSTEM_PREFIX)
    return str(raw or "").strip().lower()


def is_system_cl_ord_id(cl_ord_id: Any, prefix: str) -> bool:
    """前缀判定（大小写不敏感）。空前缀视为“无系统标识”，一律判外部。"""
    value = str(cl_ord_id or "").strip().lower()
    return bool(prefix) and value.startswith(prefix)


def _order_margin(order: Dict[str, Any],
                  contracts_to_coins: Callable[[str, float], float]) -> float:
    """单笔挂单的保证金估算；无法可靠估算时抛 ValueError（由调用方计入 unknown）。"""
    symbol = str(order.get("instId") or "")
    if not symbol:
        raise ValueError("missing instId")
    remaining = safe_float(order.get("sz")) - safe_float(order.get("accFillSz"))
    if remaining <= 0:
        return 0.0
    price = (safe_float(order.get("px"))
             or safe_float(order.get("avgPx"))
             or safe_float(order.get("fillPx")))
    lever = safe_float(order.get("lever"))
    if price <= 0 or lever <= 0:
        raise ValueError("missing price/lever")
    coins = float(contracts_to_coins(symbol, remaining))
    if coins == 0:
        return 0.0
    return abs(coins) * price / lever


def classify_pending_order_margins(
    orders: Any,
    contracts_to_coins: Callable[[str, float], float],
    *,
    prefix: str = DEFAULT_SYSTEM_PREFIX,
) -> PendingMarginSplit:
    """把 `/trade/orders-pending` 的返回按系统/外部归属拆成保证金桶。

    `contracts_to_coins(symbol, contracts)` 由调用方注入（生产为 OKXClient 的同名方法 +
    合约面值），本函数不碰 REST、不写文件，可纯单测。
    """
    strategy_margin = 0.0
    external_margin = 0.0
    strategy_count = 0
    external_count = 0
    unknown_count = 0

    for order in orders or []:
        if not isinstance(order, dict):
            continue
        if str(order.get("reduceOnly", "")).lower() == "true":
            continue  # 平仓单不占新保证金
        if str(order.get("isTpLimit", "")).lower() == "true":
            continue  # 止盈限价单同样不占新保证金
        if str(order.get("tdMode", "")).lower() == "cash":
            continue  # 现货挂单冻结的是币/现金，不在 USDT 保证金口径里
        try:
            margin = _order_margin(order, contracts_to_coins)
        except (TypeError, ValueError, ArithmeticError):
            unknown_count += 1
            continue
        if margin <= 0:
            continue
        if is_system_cl_ord_id(order.get("clOrdId"), prefix):
            strategy_margin += margin
            strategy_count += 1
        else:
            external_margin += margin
            external_count += 1

    return PendingMarginSplit(
        strategy_margin=strategy_margin,
        external_margin=external_margin,
        strategy_count=strategy_count,
        external_count=external_count,
        unknown_count=unknown_count,
    )


def pending_margin_note(split: Any) -> str:
    """一条可证伪的日志摘要：几个外部单、几个系统单、几笔没算出来。"""
    if not isinstance(split, PendingMarginSplit):
        return "pending snapshot=unavailable"
    return (
        f"pending strategy={split.strategy_count} order(s)/{split.strategy_margin:.2f}U, "
        f"external={split.external_count} order(s)/{split.external_margin:.2f}U, "
        f"unknown={split.unknown_count}"
    )
