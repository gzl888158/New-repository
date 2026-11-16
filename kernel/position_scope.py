"""持仓方向/持仓键的 posMode 归一（#81）。

**Why**：手动开单白名单与幽灵持仓判定都用 `{symbol}:{side}` 当键，side 直接取自 OKX 的
`posSide`。净仓模式下 OKX 返回 `posSide="net"`，只有 `OKXClient._is_net_mode()` 查询成功时
才会按 `pos` 符号把它重写成 long/short；而 `_is_net_mode()` 在查询失败时回退成
`long_short_mode` **并且把回退值缓存死**，此后 `posSide` 永远留着 "net"：

  - 历史登记的 `SYMBOL:long` 与实查的 `SYMBOL:net` 失配 → 白名单事实上为空，而
    `orphan_position_auto_close=true`，后果是把用户手动开的仓市价平掉；
  - DB open 记录键 `SYMBOL:long` 同样失配 → 真实持仓被判 ghost_close 写坏账本。

**How to apply**：所有拼持仓键的地方都走 `position_key()`，不要手写 f-string。登记侧与
查询侧共用同一函数，方向口径永远一致；`posSide` 缺方向语义时按数量符号还原并告警一次。
"""
from loguru import logger
from typing import Any

LONG_SIDES = ("long", "buy")
SHORT_SIDES = ("short", "sell")

_warned: set = set()


def _to_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def normalize_side(side: Any, quantity: Any = 0.0, symbol: str = "") -> str:
    """把持仓方向归一成 long/short。

    `posSide="net"`（或空）本身不带方向语义，按数量符号还原：净模式下 pos 带符号。
    """
    text = str(side or "").strip().lower()
    if text in LONG_SIDES:
        return "long"
    if text in SHORT_SIDES:
        return "short"
    derived = "short" if _to_float(quantity) < 0 else "long"
    if (symbol, text) not in _warned:
        _warned.add((symbol, text))
        logger.warning(
            f"[position-scope] {symbol or '<unknown>'} 持仓方向 '{text or '<empty>'}' 无方向语义，"
            f"已按数量符号归一为 '{derived}'——net_mode 持仓归一化未生效"
            "（/account/config 查询失败回退），白名单/幽灵键可能与历史登记错位"
        )
    return derived


def position_key(symbol: Any, side: Any, quantity: Any = 0.0) -> str:
    """持仓归属键：`{symbol}:{long|short}`，与 posMode 无关。"""
    inst = str(symbol or "")
    return f"{inst}:{normalize_side(side, quantity, inst)}"
