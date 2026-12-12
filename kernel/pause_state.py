"""看板暂停态的唯一推导入口（r169/R1-3）。

`data/risk_gate_status.json` 是主进程每轮导出的只读快照；全局熔断（EXTREME/
回撤/日亏等）与 L4/L5 都在同一份文件里。dashboard 不再从 `risk_status.json`
另算一次 `is_paused`，否则两个文件的时间差/字段缺失会把「已锁停」显示成「可交易」
（2026-12-12 02:42–15:00 的实盘口径分叉）。
"""

from typing import Any, Dict, Optional


def derive_pause_state(gate_status: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从 risk_gate_status 快照推导暂停态；缺文件/缺块返回 unknown，不伪造未暂停。

    返回键固定：
    - global_paused / l4_paused / l5_triggered：三个来源的原始布尔
    - effective_paused：任一来源为真（与导出侧的顶层 `trading_paused` 同口径）
    - source：global / l4 / l5 / gate / none / missing
    - global：全局块原文（供看板显示 pause_reason/owner/reset_required）
    """
    if gate_status is None:
        return {
            "global_paused": False, "l4_paused": False, "l5_triggered": False,
            "effective_paused": False, "source": "missing", "global": {},
        }

    gate_status = gate_status or {}
    global_block = gate_status.get("global") or {}
    l4_block = gate_status.get("l4") or {}
    l5_block = gate_status.get("l5") or {}
    global_paused = bool(global_block.get("is_paused"))
    l4_paused = bool(l4_block.get("trading_paused"))
    l5_triggered = bool(l5_block.get("emergency_triggered"))
    effective_paused = (bool(gate_status.get("trading_paused"))
                        or global_paused or l4_paused or l5_triggered)

    if global_paused:
        source = "global"
    elif l4_paused:
        source = "l4"
    elif l5_triggered:
        source = "l5"
    elif effective_paused:
        source = "gate"
    else:
        source = "none"

    return {
        "global_paused": global_paused,
        "l4_paused": l4_paused,
        "l5_triggered": l5_triggered,
        "effective_paused": effective_paused,
        "source": source,
        "global": global_block,
    }
