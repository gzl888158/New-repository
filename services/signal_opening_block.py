"""#467 信号漏斗侧的「账户级压测只封新增开仓」判定（纯函数，不 import core）。

调用方 `SignalProcessor._process_signal` 在算出 `is_close_sig` 之后、风控闸门之前调用
`reject_opening_block`：命中则经 `_push_dead_letter(layer="risk_gate",
reason_code="stress_gate_open_block")` 留回执——与既有拒单同一台账，不新增 layer 词表。

口径：
- 平仓/减仓（is_close_sig、reduce_only、close_position）一律穿透；
- 现货卖出穿透（现货不能开空，卖出＝管理既有库存）；
- 其余都按新增敞口计（含合约网格未打标记的阶梯卖出——那是歧义腿，不靠猜放宽）；
- 闸门自身异常 fail-open（与压测取数失败 skip 的口径一致）。
"""

from typing import Any, Dict, Optional

from loguru import logger


def install_opening_block_gate(processor, gate: Optional[Any]) -> None:
    """把一个 callable(strategy_name)->reason|None 挂到 SignalProcessor 上。"""
    processor._opening_block_gate = gate


def is_opening_signal(signal_dict: Dict[str, Any], is_close_sig: bool) -> bool:
    if is_close_sig:
        return False
    if bool(signal_dict.get("reduce_only")) or bool(signal_dict.get("close_position")):
        return False
    symbol = str(signal_dict.get("symbol", "") or "").upper()
    direction = str(signal_dict.get("direction", "") or "").lower()
    if direction in {"close", "reduce", "reduce_only"}:
        return False
    if "-SWAP" not in symbol and direction == "sell":
        return False
    return True


def reject_opening_block(
    processor, signal_dict: Dict[str, Any], is_close_sig: bool
) -> bool:
    """返回 True 表示该信号已被开仓封锁拒绝（调用方应 return）。"""
    gate = getattr(processor, "_opening_block_gate", None)
    if gate is None or not is_opening_signal(signal_dict, is_close_sig):
        return False
    strategy = str(
        signal_dict.get("strategy_name") or signal_dict.get("strategy") or ""
    )
    try:
        reason = gate(strategy)
    except Exception as exc:
        logger.debug(
            f"Opening-block gate failed for {strategy} (fail-open): "
            f"{type(exc).__name__}: {exc}"
        )
        return False
    if not reason:
        return False
    processor._push_dead_letter(
        signal_dict,
        f"stress_open_block:{reason}",
        layer="risk_gate",
        reason_code="stress_gate_open_block",
    )
    return True