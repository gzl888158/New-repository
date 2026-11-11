"""底层数值安全转换（P2-3）：供 kernel/utils 共享，避免 kernel 反向依赖 utils。"""
from typing import Any


def safe_float(value: Any, default: float = 0.0) -> float:
    """安全 float 转换：None/NaN/Inf/非法值回退 default。"""
    if value is None:
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return v
