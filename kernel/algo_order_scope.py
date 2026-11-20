"""条件单/算法单的归属边界（#76 反查查出的第二个缺口）。

`#84`/`#87` 的自有判据是 `clOrdId` 前缀 `okxqt`，但**这个判据对算法单不成立**：
条件单走 `ConditionalOrderManager._gen_algo_cl_ord_id(symbol, side, order_type, price)`，
实测 2026-11-16 15:45 在管的 4 张引擎条件单 `clOrdId` 全为空串、
`algoClOrdId` 形如 `takeprofitETHUSDTSWAPshort173599` / `stoplossETHUSDTSWAPshort18283525`。
若照搬前缀判定，引擎自己的 TP/SL 会被当成外部单一律放过（少处置方向，不会误撤用户单，
但 51261 超限清理与手动平仓后的保护单清理会失效）。

故算法单自有判据 = **引擎生成前缀 ∪ okxqt 前缀 ∪ algoId 在本地登记里**：
  - `ALGO_OWN_PREFIXES` 取自 `_gen_algo_cl_ord_id` 的 order_type 实参（去分隔符后小写）；
  - 登记源同 `#87`：`ConditionalOrderManager._active_orders` 的键。
"""
from loguru import logger
from typing import Any, Callable, Dict, Iterable, List, Optional

from kernel.order_ownership import DEFAULT_PREFIX, prefix_from_config

# 生成器实参 stop_loss / take_profit / move_stop 经 isalnum 过滤后的前缀
ALGO_OWN_PREFIXES = ("stoploss", "takeprofit", "movestop")


def algo_client_id(algo: Dict[str, Any]) -> str:
    """算法单上的客户端标识（OKX 返回体里 algoClOrdId 与 clOrdId 都可能出现）。"""
    return str(algo.get("algoClOrdId") or algo.get("clOrdId") or "")


def is_own_algo_id(client_id: str, prefix: str = DEFAULT_PREFIX) -> bool:
    cid = (client_id or "").lower()
    if not cid:
        return False
    if prefix and cid.startswith(prefix):
        return True
    return any(cid.startswith(p) for p in ALGO_OWN_PREFIXES)


class ForeignAlgoScope:
    """把交易所枚举出来的算法单裁成「只留本系统下的」。

    判不动的一律当外部单放过：方向是少处置，绝不因归属不确定而撤用户的条件单。
    """

    def __init__(self, config: Any = None, own_ids_provider: Optional[Callable[[], Iterable[Any]]] = None,
                 prefix: Optional[str] = None):
        # prefix 优先：调用方只有 okx_client（无整份 config）时直接传它的前缀口径
        self.prefix = str(prefix or prefix_from_config(config)).lower()
        self.own_ids_provider = own_ids_provider
        self.skipped = 0
        self.skipped_ids: List[str] = []

    def own_only(self, algos: Any, quiet: bool = False) -> List[Dict[str, Any]]:
        items = list(algos or [])
        own_ids = self._own_ids()
        own = [a for a in items
               if is_own_algo_id(algo_client_id(a), self.prefix)
               or str(a.get("algoId") or "") in own_ids]
        self.skipped += len(items) - len(own)
        self.skipped_ids = [str(a.get("algoId") or algo_client_id(a) or "?")
                            for a in items if a not in own]
        if not quiet and len(items) != len(own):
            # quiet 给「每 15s 跑一次」的同步口用：重复计数由调用方按跃迁自报（#183 同一手法）
            logger.info(f"[algo-scope] 非本系统条件单不处置: 共 {len(items)} 张，"
                        f"自有 {len(own)} 张，跳过 {len(items) - len(own)} 张")
        return own

    def _own_ids(self) -> set:
        if self.own_ids_provider is None:
            return set()
        try:
            return {str(i) for i in self.own_ids_provider() or ()}
        except Exception as e:  # 登记不可用只退化成前缀判定，绝不因此撤单
            logger.warning(f"[algo-scope] 条件单登记不可用，退化为生成前缀判定: {e}")
            return set()


def own_algos(algos: Any, config: Any = None,
              own_ids_provider: Optional[Callable[[], Iterable[Any]]] = None,
              prefix: Optional[str] = None) -> List[Dict[str, Any]]:
    """调用点一行式包装：`algos = own_algos(await client.get_algo_orders(), self.config, ...)`。"""
    return ForeignAlgoScope(config, own_ids_provider, prefix).own_only(algos)
