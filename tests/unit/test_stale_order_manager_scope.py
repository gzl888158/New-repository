"""StaleOrderManager 归属边界 — 单元测试。

背景（2026-11-16 实盘）：陈旧挂单管理器每 30s 拉取账户**全部** SWAP 挂单按年龄分级
处置，且无 enabled 开关、无归属判定。启动同步把用户 12.6 小时前手动挂的
SOL-USDT-SWAP buy 1.31@65（clOrdId 空，保证金 28.38U＝权益 24.8%）补录为
exchange_orphan 后，管理器 5 秒内判其 CRITICAL 并撤销（交易所终态 accFillSz=0、
state=canceled，用户挂单意图被抹掉，且该标的方向被暂停 30 分钟）。

修复后：只处置带本系统 clOrdId 前缀（execution.idempotency_prefix）的挂单；
clOrdId 为空或为 OKX 生成的 O{ordId} 一律不碰，并计入 foreign_orders_skipped。
"""

import time

from execution.stale_order_manager import StaleOrderManager

_PREFIX = "okxqt"
# 12.6 小时前创建 —— 超过 CRITICAL 阈值 3600s，正是实盘那笔手动单的年龄量级
_STALE_MS = int((time.time() - 12.6 * 3600) * 1000)


class _FakeClient:
    """最小 OKXClient 替身：挂单来自交易所原生字段，撤单记录调用。"""

    def __init__(self, pending):
        self._pending = pending
        self.cancelled = []

    def get_orders(self, inst_type="SWAP"):
        return list(self._pending)

    def get_ticker(self, symbol):
        return {"bidPx": "100.0", "askPx": "100.2", "last": "100.1"}

    def cancel_order(self, symbol, order_id):
        self.cancelled.append((symbol, order_id))
        return {"sCode": "0", "data": [{"ordId": order_id, "sCode": "0"}]}


def _order(ord_id, cl_ord_id, symbol="SOL-USDT-SWAP", px="65"):
    return {
        "ordId": ord_id, "clOrdId": cl_ord_id, "instId": symbol,
        "side": "buy", "posSide": "net", "ordType": "limit",
        "px": px, "sz": "1.31", "accFillSz": "0", "state": "live",
        "reduceOnly": "false", "cTime": str(_STALE_MS),
    }


def _mgr(pending, prefix=_PREFIX):
    mgr = StaleOrderManager({"execution": {"idempotency_prefix": prefix}})
    client = _FakeClient(pending)
    mgr.set_dependencies(client, None)
    return mgr, client


async def test_manual_order_is_never_cancelled():
    # clOrdId 为空 = 用户在交易所/网页手动挂的单：即便 CRITICAL 年龄也不得撤销
    manual = _order("4102496163394719744", "")
    mgr, client = _mgr([manual])

    await mgr._scan_pending_orders()

    assert client.cancelled == []
    assert mgr.get_stats()["foreign_orders_skipped"] == 1
    # 「放弃」还会把该标的方向暂停 30 分钟，连带挡住本系统自己的 SOL 开仓
    assert mgr.get_stats()["direction_paused"] == {}
    assert mgr._stale_orders == {}


async def test_okx_tagged_order_is_never_cancelled():
    # OKX 自动生成的 O{ordId} 同样不是本系统单
    tagged = _order("4101190020868944896", "O4101190020868944896", symbol="BTC-USDT-SWAP")
    mgr, client = _mgr([tagged])

    await mgr._scan_pending_orders()

    assert client.cancelled == []


async def test_own_stale_order_still_cancelled():
    # 反向保护：本系统自己的超龄挂单仍须被处置，收紧作用域不得削弱既有能力
    own = _order("111", f"{_PREFIX}scalSOLSWA1794587221355scal")
    mgr, client = _mgr([own])

    await mgr._scan_pending_orders()

    assert client.cancelled == [("SOL-USDT-SWAP", "111")]
    assert mgr.get_stats()["foreign_orders_skipped"] == 0


async def test_foreign_and_own_mixed_only_own_handled():
    mixed = [
        _order("222", ""),
        _order("111", f"{_PREFIX}gridETH"),
        _order("333", "O333"),
    ]
    mgr, client = _mgr(mixed)

    await mgr._scan_pending_orders()

    assert client.cancelled == [("SOL-USDT-SWAP", "111")]
    assert mgr.get_stats()["foreign_orders_skipped"] == 2


async def test_prefix_follows_config_not_hardcoded():
    # 前缀改配置后，原 okxqt 单反而变成外部单，新前缀单才是本系统单
    cfg = {"execution": {"idempotency_prefix": "mydesk"}}
    mgr = StaleOrderManager(cfg)
    client = _FakeClient([_order("111", f"{_PREFIX}own"), _order("222", "mydesk001")])
    mgr.set_dependencies(client, None)

    await mgr._scan_pending_orders()

    assert client.cancelled == [("SOL-USDT-SWAP", "222")]


async def test_missing_create_time_still_fails_closed():
    # 既有兜底不得被作用域收紧破坏：本系统单缺 cTime 时不判陈旧
    own = _order("111", f"{_PREFIX}own")
    own["cTime"] = ""
    mgr, client = _mgr([own])

    await mgr._scan_pending_orders()

    assert client.cancelled == []
