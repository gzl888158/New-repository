"""挂单归属判定：区分本系统下单与同一账户上并存的第三方/手动单。

实盘 2026-11-16：停止交易期间用户手动挂的 SOL-USDT-SWAP 限价单（clOrdId 为空）被
「撤掉所有旧挂单」的断连恢复和挂单时效管理器一起撤掉——以保护之名破坏用户交易。

判定口径 = clOrdId 前缀 **或** ordId 在本系统下单登记里。只认前缀经实证不充分：
交易所近 1200 笔 SWAP 订单关联本地登记后有 34 笔前缀为空却确属本系统（33 笔 grid 的
post_only 挂单），只按前缀会把它们当外部单放养。登记取 OrderExecutor._active_orders：
下单成功才写入、终态即删除、persist_active_orders 打开时跨重启恢复，且策略层无一绕过
执行器直接下单，故它天然不含启动同步补录的外部单（那些只进 orders.db 的 exchange_orphan）。
"""
from loguru import logger
from typing import Any, Callable, Dict, Iterable, Optional
import re
import time

DEFAULT_PREFIX = "okxqt"


def build_own_clordid(config: Optional[Dict[str, Any]], symbol: str,
                      tag: str = "", strategy: str = "") -> str:
    """#190: 给"绕过执行器直接下单"的出口生成可归因 clOrdId。

    归属判据只看前缀，形状只影响可读性——但它必须只有一个口径，否则执行器的
    `_generate_idempotency_key` 与各旁路出口会各自漂移，出事时按前缀认领不到自己的单。
    OKX 硬约束：纯字母数字、≤32 位（连下划线都不允许）。
    """
    def _clean(value: Any, limit: int) -> str:
        return re.sub(r"[^a-zA-Z0-9]", "", str(value or ""))[:limit]

    # 与执行器同样先去掉计价货币，让旁路单的形状和正门单一致，便于肉眼归因
    base_symbol = str(symbol or "").replace("-USDT", "").replace("-USDC", "")
    body = (f"{_clean(strategy, 4) or 'sys'}{_clean(base_symbol, 6)}"
            f"{int(time.time() * 1000)}{_clean(tag, 4)}")
    return (prefix_from_config(config) + body)[:32]


def prefix_from_config(config: Optional[Dict[str, Any]]) -> str:
    """从配置读取本系统 clOrdId 前缀（缺失时回退到与实盘一致的安全默认值）。"""
    execution = (config or {}).get("execution") or {}
    return str(execution.get("idempotency_prefix") or DEFAULT_PREFIX).lower()


def is_own_order(cl_ord_id: Any, prefix: str) -> bool:
    """clOrdId 以本系统前缀开头才算本系统下单；空值与 OKX 生成的 O{ordId} 均不算。"""
    return bool(prefix) and str(cl_ord_id or "").lower().startswith(prefix)


class ForeignOrderScope:
    """撤单/改单组件的归属边界：从交易所挂单里只挑出本系统的单。

    实盘 2026-11-16 13:49:43 时效管理器把用户挂了 12.6 小时的 SOL 手动单判为 CRITICAL
    撤掉并暂停该方向 30 分钟，与断连恢复撤单同属无归属判定的越权。跳过时只在「有/无外部
    单」翻转时留痕一次，避免 30s 一轮的扫描刷日志。

    own_ids_provider 由调用方注入自有 ordId 读取回调，用于认领前缀为空但确属本系统的挂单；
    缺省或读取失败时退化为纯前缀判定——少处置，不误撤。
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        own_ids_provider: Optional[Callable[[], Iterable[str]]] = None,
    ):
        self.prefix = prefix_from_config(config)
        self.own_ids_provider = own_ids_provider
        self.skipped = 0
        self._notice_active = False

    def _own_ids(self) -> set:
        """读取自有下单登记；异常不外抛，退化为空集合（= 纯前缀判定）。"""
        if self.own_ids_provider is None:
            return set()
        try:
            return {str(i) for i in self.own_ids_provider() or ()}
        except Exception as e:
            logger.warning(f"[order-scope] 自有下单登记不可用，退化为纯前缀判定: {e}")
            return set()

    def own_only(self, orders: Any) -> list:
        """返回属于本系统的挂单；非本系统单计数并首次/末次留痕。"""
        own_ids = self._own_ids()
        own, foreign = [], []
        for od in orders or []:
            key = od.get("clOrdId", od.get("cl_ord_id", ""))
            if is_own_order(key, self.prefix) or str(od.get("ordId") or "") in own_ids:
                own.append(od)
            else:
                foreign.append(od)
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


def own_orders(orders: Any, config: Optional[Dict[str, Any]] = None,
               own_ids_provider: Optional[Callable[[], Iterable[str]]] = None) -> list:
    """调用点一行式包装：`pending = own_orders(client.get_orders(), self.config)`。

    交易所枚举出来的挂单里只留本系统下的；判据同 `ForeignOrderScope`。
    """
    return ForeignOrderScope(config, own_ids_provider).own_only(orders)
