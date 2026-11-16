"""挂单归属判定：区分本系统下单与同一账户上并存的第三方/手动单。

实盘 2026-11-16：账户在停止交易期间由用户手动下了 SOL-USDT-SWAP 限价单
（clOrdId 为空），而断连恢复的「撤掉所有旧挂单」不区分来源，会把用户的单一起
撤掉——以保护之名破坏用户交易。判定口径只认 execution.idempotency_prefix：
交易所侧已验证本系统到达成交的订单 14/14 均带 okxqt 前缀，外部单前缀为空或为
OKX 自动生成的 O{ordId}，因此按前缀过滤不会漏撤本系统自己的单。
"""
from typing import Any, Dict, Optional

DEFAULT_PREFIX = "okxqt"


def prefix_from_config(config: Optional[Dict[str, Any]]) -> str:
    """从配置读取本系统 clOrdId 前缀（缺失时回退到与实盘一致的安全默认值）。"""
    execution = (config or {}).get("execution") or {}
    return str(execution.get("idempotency_prefix") or DEFAULT_PREFIX).lower()


def is_own_order(cl_ord_id: Any, prefix: str) -> bool:
    """clOrdId 以本系统前缀开头才算本系统下单；空值与 OKX 生成的 O{ordId} 均不算。"""
    return bool(prefix) and str(cl_ord_id or "").lower().startswith(prefix)
