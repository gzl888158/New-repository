"""挂单归属判定：区分本系统下单与同一账户上并存的第三方/手动单。

实盘 2026-11-16：账户在停止交易期间由用户手动下了 SOL-USDT-SWAP 限价单
（clOrdId 为空），而断连恢复的「撤掉所有旧挂单」不区分来源，会把用户的单一起
撤掉——以保护之名破坏用户交易。判定口径只认 execution.idempotency_prefix：
交易所侧已验证本系统到达成交的订单 14/14 均带 okxqt 前缀，外部单前缀为空或为
OKX 自动生成的 O{ordId}，因此按前缀过滤不会漏撤本系统自己的单。
"""
from loguru import logger
from typing import Any, Dict, Optional

DEFAULT_PREFIX = "okxqt"


def prefix_from_config(config: Optional[Dict[str, Any]]) -> str:
    """从配置读取本系统 clOrdId 前缀（缺失时回退到与实盘一致的安全默认值）。"""
    execution = (config or {}).get("execution") or {}
    return str(execution.get("idempotency_prefix") or DEFAULT_PREFIX).lower()


def is_own_order(cl_ord_id: Any, prefix: str) -> bool:
    """clOrdId 以本系统前缀开头才算本系统下单；空值与 OKX 生成的 O{ordId} 均不算。"""
    return bool(prefix) and str(cl_ord_id or "").lower().startswith(prefix)


class ForeignOrderScope:
    """撤单/改单组件的归属边界：从交易所挂单里只挑出本系统的单。

    实盘 2026-11-16 13:49:43 挂单时效管理器把用户挂了 12.6 小时的 SOL 手动单
    （clOrdId 空、保证金占权益 24.8%）判为 CRITICAL 超时撤掉并暂停该方向 30 分钟，
    与断连恢复撤单是同一类无归属判定的越权。跳过时只在「有/无外部单」翻转时留痕一次，
    避免 30s 一轮的扫描刷日志。
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.prefix = prefix_from_config(config)
        self.skipped = 0
        self._notice_active = False

    def own_only(self, orders: Any) -> list:
        """返回属于本系统的挂单；非本系统单计数并首次/末次留痕。"""
        own, foreign = [], []
        for od in orders or []:
            key = od.get("clOrdId", od.get("cl_ord_id", ""))
            (own if is_own_order(key, self.prefix) else foreign).append(od)
        self.skipped += len(foreign)
        if bool(foreign) != self._notice_active:
            self._notice_active = bool(foreign)
            if foreign:
                logger.info(
                    f"[order-scope] 非本系统挂单不处置（前缀 {self.prefix}）: "
                    f"{[(o.get('instId'), o.get('ordId'), o.get('clOrdId')) for o in foreign[:10]]}"
                )
            else:
                logger.info("[order-scope] 非本系统挂单已全部离场，恢复正常处理")
        return own
