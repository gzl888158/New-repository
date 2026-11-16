"""StaleOrderManager 归属边界 — 单元测试。

背景（2026-11-16 实盘）：陈旧挂单管理器每 30s 拉取账户**全部** SWAP 挂单按年龄分级
处置，且无 enabled 开关、无归属判定。启动同步把用户 12.6 小时前手动挂的
SOL-USDT-SWAP buy 1.31@65（clOrdId 空，保证金 28.38U＝权益 24.8%）补录为
exchange_orphan 后，管理器 5 秒内判其 CRITICAL 并撤销（交易所终态 accFillSz=0、
state=canceled，用户挂单意图被抹掉，且该标的方向被暂停 30 分钟）。

修复后：只处置「clOrdId 带本系统前缀（execution.idempotency_prefix）」**或**
「ordId 在 OrderExecutor._active_orders 自有下单登记里」的挂单；两者都不满足
（用户手动单、OKX 生成的 O{ordId}）一律不碰，并计入 foreign_orders_skipped。

第二条判据的实盘依据：交易所近 1200 笔 SWAP 订单关联本地下单登记后，34 笔前缀为空
但确属本系统（33 笔 grid，多为 post_only 挂单）——只按前缀判定会把它们当外部单放养，
失去时效管理即反向缺陷。反向保护：登记只含本系统下单，用户手动单不在其中。
"""

import time

from execution.stale_order_manager import StaleOrderInfo, StaleOrderManager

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


class _FakeExecutor:
    """OrderExecutor 替身：只提供自有下单登记 _active_orders（键为交易所 ordId）。"""

    def __init__(self, own_ids=()):
        self._active_orders = {str(i): {"status": "pending"} for i in own_ids}


def _order(ord_id, cl_ord_id, symbol="SOL-USDT-SWAP", px="65"):
    return {
        "ordId": ord_id, "clOrdId": cl_ord_id, "instId": symbol,
        "side": "buy", "posSide": "net", "ordType": "limit",
        "px": px, "sz": "1.31", "accFillSz": "0", "state": "live",
        "reduceOnly": "false", "cTime": str(_STALE_MS),
    }


def _mgr(pending, prefix=_PREFIX, executor=None):
    mgr = StaleOrderManager({"execution": {"idempotency_prefix": prefix}})
    client = _FakeClient(pending)
    mgr.set_dependencies(client, executor)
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


async def test_blank_prefix_registered_in_executor_is_handled():
    """#87 核心：clOrdId 为空但 ordId 在自有下单登记里 = 本系统网格 post_only 挂单，
    必须继续受时效管理。只认前缀时它被当成外部单放养（实盘 34 笔）。"""
    registered = _order("555", "")  # 网格 post_only：交易所侧 clOrdId 为空
    mgr, client = _mgr([registered], executor=_FakeExecutor(["555"]))

    await mgr._scan_pending_orders()

    assert client.cancelled == [("SOL-USDT-SWAP", "555")]
    assert mgr.get_stats()["foreign_orders_skipped"] == 0


async def test_manual_blank_order_absent_from_registry_stays_untouched():
    """反向保护不得被放宽：登记里只有别的单时，用户手动单（空前缀、不在登记）仍不碰。"""
    manual = _order("4102496163394719744", "")
    own_registered = _order("555", "", symbol="ETH-USDT-SWAP")
    mgr, client = _mgr([manual, own_registered], executor=_FakeExecutor(["555"]))

    await mgr._scan_pending_orders()

    assert client.cancelled == [("ETH-USDT-SWAP", "555")]
    assert mgr.get_stats()["foreign_orders_skipped"] == 1


def test_scope_reads_registry_from_injected_executor():
    """归属边界的自有登记来自执行器 _active_orders（下单成功才写入，故不含外部单）。"""
    mgr, _ = _mgr([_order("555", "")], executor=_FakeExecutor(["555", "111"]))

    assert mgr._order_scope._own_ids() == {"555", "111"}


async def test_registry_read_failure_degrades_to_prefix_only():
    """登记读取抛错时不得中断时效扫描，只能退回纯前缀判定（少处置，不误撤）。"""
    mgr, client = _mgr([_order("555", ""), _order("111", f"{_PREFIX}own")])
    mgr._order_scope.own_ids_provider = lambda: (_ for _ in ()).throw(RuntimeError("boom"))

    await mgr._scan_pending_orders()

    assert client.cancelled == [("SOL-USDT-SWAP", "111")]


async def test_executor_without_registry_degrades_to_prefix_only():
    """执行器未注入/无 _active_orders 时退化为纯前缀判定（安全侧：少处置不误撤）。"""
    registered_looking = _order("555", "")
    own = _order("111", f"{_PREFIX}gridETH")
    mgr, client = _mgr([registered_looking, own], executor=object())

    await mgr._scan_pending_orders()

    assert client.cancelled == [("SOL-USDT-SWAP", "111")]
    assert mgr.get_stats()["foreign_orders_skipped"] == 1


async def test_reprice_verify_accepts_blank_prefix_registered_new_order():
    """重挂闭环：新单若走执行器但 clOrdId 为空，也须被确认（否则重挂次数上限被绕过）。"""
    new_order = _order("777", "", px="64.5")
    mgr, _ = _mgr([new_order], executor=_FakeExecutor(["777"]))
    old = StaleOrderInfo(
        order_id="111", symbol="SOL-USDT-SWAP", side="buy", pos_side="net",
        order_type="limit", price=65.0, quantity=1.31, create_time=_STALE_MS / 1000,
    )

    found = await mgr._verify_replaced_order(old, 64.5)

    assert found == "777"

