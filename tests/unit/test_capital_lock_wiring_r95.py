"""台账 #422（第 95 轮）：执行器的资金锁定接线必须落到真正持有该 API 的对象。

历史缺陷（00:05 注资后首次真实出单才暴露）：
  execution/order_executor/_executor.py        self._capital_manager.lock_funds(...)
  execution/order_executor/_capital_checks.py  self._capital_manager.unlock_funds(...)
  execution/order_executor/_order_tracking.py  self._capital_manager.convert_locked_to_used(...)
注入对象是 core.capital_manager.CapitalManager，它**没有**这三个方法——它们属于
CapitalManager.capital_pool（CapitalPoolController）。于是每笔锁资金都抛
AttributeError 并被降级成一行 DEBUG，_order_locked_amounts 恒空
⇒ reconcile_locked_capital() 恒早退 ⇒ 整套 P0-2 锁定资金机制从未在实盘运行。

这些用例把契约钉住：
  1) 解析层：真正的持有者是 capital_pool；
  2) 账本层：订单已在交易所挂出，账本必须记账（池侧拒锁/解析失败都不能让账本失明），
     并记录 pool_locked 以保证加解锁对称、池侧永不转负；
  3) 可见性：接线失败只能 WARNING（节流），不得再回落到 DEBUG；
  4) 对账：池侧有锁定即应对账，不再被空账本挡住；
  5) 源码门禁：执行器目录内禁止再直接写 self._capital_manager.lock_funds( 这类调用。
"""

import asyncio
import pathlib
import re

import pytest

from core.capital_manager import CapitalManager, CapitalPoolController, CapitalPoolType
from execution.order_executor._capital_checks import CapitalChecksMixin


# ───────────────────────────────────────────── 夹具

class _ManagerLikeRealShape:
    """复刻 CapitalManager 的真实形状：锁资金 API 只在 capital_pool 上。"""

    def __init__(self, total_capital=100.0):
        self.capital_pool = CapitalPoolController({"trading": {"total_capital": total_capital}})


class _BrokenManager:
    """既没有 lock_funds，也没有 capital_pool（接线彻底失败的极端形态）。"""


class _RaisingPool:
    def __init__(self):
        self.calls = []

    def lock_funds(self, symbol, amount, pool_type=CapitalPoolType.BASE):
        self.calls.append(("lock", symbol, amount))
        raise RuntimeError("boom-lock")

    def unlock_funds(self, *a, **k):
        raise RuntimeError("boom-unlock")

    def convert_locked_to_used(self, *a, **k):
        raise RuntimeError("boom-convert")


class _Client:
    def __init__(self, open_orders=None, raises=False):
        self._open_orders = open_orders or []
        self._raises = raises

    def get_open_orders(self):
        if self._raises:
            raise TimeoutError("exchange down")
        return self._open_orders


class _Shim(CapitalChecksMixin):
    """最小执行器替身：只提供 CapitalChecksMixin 依赖的属性。"""

    def __init__(self, capital_manager, open_orders=None, raises=False):
        self._capital_manager = capital_manager
        self._order_locked_amounts = {}
        self._active_orders = {}
        self.okx_client = _Client(open_orders, raises)
        self._exchange_api_timeout = 5.0


# ───────────────────────────────────────────── 事实锚点

def test_capital_manager_itself_has_no_lock_api():
    """事实锚点：CapitalManager 不持有 lock/unlock/convert，持有者是 capital_pool。"""
    for name in ("lock_funds", "unlock_funds", "convert_locked_to_used"):
        assert not hasattr(CapitalManager, name), f"CapitalManager 竟然有 {name}，本用例契约需重审"
    for name in ("lock_funds", "unlock_funds", "convert_locked_to_used", "reconcile_locked_capital"):
        assert hasattr(CapitalPoolController, name), f"CapitalPoolController 缺失 {name}"


def test_lock_api_resolves_to_capital_pool():
    ex = _Shim(_ManagerLikeRealShape())
    api = ex._capital_lock_api()
    assert api is ex._capital_manager.capital_pool


def test_lock_api_is_none_when_owner_unresolvable():
    ex = _Shim(_BrokenManager())
    assert ex._capital_lock_api() is None


# ───────────────────────────────────────────── 记账契约

def test_record_order_lock_populates_ledger_and_pool():
    ex = _Shim(_ManagerLikeRealShape())
    pool = ex._capital_manager.capital_pool
    assert ex._record_order_lock("SUI-USDT-SWAP", 6.0, "ord-1") is True
    entry = ex._order_locked_amounts["ord-1"]
    assert entry["amount"] == pytest.approx(6.0)
    assert entry["symbol"] == "SUI-USDT-SWAP"
    assert entry["pool_locked"] is True
    assert pool.get_pool(CapitalPoolType.BASE).locked_amount == pytest.approx(6.0)


def test_record_order_lock_survives_pool_refusal():
    """池侧额度不足 ≠ 交易所没挂单：账本仍须记账，但不得虚增池侧锁定。"""
    ex = _Shim(_ManagerLikeRealShape(total_capital=1.0))  # base 池仅 0.6，锁 6.0 必被拒
    pool = ex._capital_manager.capital_pool
    assert pool.get_pool(CapitalPoolType.BASE).available < 6.0
    assert ex._record_order_lock("SUI-USDT-SWAP", 6.0, "ord-2") is True
    assert ex._order_locked_amounts["ord-2"]["pool_locked"] is False
    assert pool.get_pool(CapitalPoolType.BASE).locked_amount == pytest.approx(0.0)


def test_record_order_lock_survives_unresolvable_owner():
    ex = _Shim(_BrokenManager())
    assert ex._record_order_lock("ETH-USDT-SWAP", 3.0, "ord-3") is True
    assert ex._order_locked_amounts["ord-3"] == {
        "amount": pytest.approx(3.0),
        "symbol": "ETH-USDT-SWAP",
        "pool_locked": False,
    }


def test_record_order_lock_ignores_nonpositive_amount():
    ex = _Shim(_ManagerLikeRealShape())
    assert ex._record_order_lock("SUI-USDT-SWAP", 0.0, "ord-4") is False
    assert ex._order_locked_amounts == {}


def test_fill_settlement_converts_locked_to_used_once():
    ex = _Shim(_ManagerLikeRealShape())
    pool = ex._capital_manager.capital_pool
    ex._record_order_lock("SUI-USDT-SWAP", 5.0, "ord-5")
    assert ex._settle_order_lock_on_fill("ord-5", "SUI-USDT-SWAP") is True
    base = pool.get_pool(CapitalPoolType.BASE)
    assert base.locked_amount == pytest.approx(0.0)
    assert base.used_amount == pytest.approx(5.0)
    assert "ord-5" not in ex._order_locked_amounts
    # 二次结算（重复成交回调）必须无害
    assert ex._settle_order_lock_on_fill("ord-5", "SUI-USDT-SWAP") is False
    assert base.used_amount == pytest.approx(5.0)


def test_fill_settlement_without_pool_lock_does_not_invent_usage():
    ex = _Shim(_ManagerLikeRealShape(total_capital=1.0))
    pool = ex._capital_manager.capital_pool
    ex._record_order_lock("SUI-USDT-SWAP", 5.0, "ord-6")  # pool_locked=False
    assert ex._settle_order_lock_on_fill("ord-6", "SUI-USDT-SWAP") is False
    assert pool.get_pool(CapitalPoolType.BASE).used_amount == pytest.approx(0.0)


def test_unlock_releases_only_pool_locked_entries():
    ex = _Shim(_ManagerLikeRealShape())
    pool = ex._capital_manager.capital_pool
    ex._record_order_lock("SUI-USDT-SWAP", 4.0, "ord-7")           # pool_locked=True
    ex._record_order_lock("SUI-USDT-SWAP", 9.0, "ord-8")           # 超额→False（60-4=56 可用，仍 True）
    assert ex._order_locked_amounts["ord-8"]["pool_locked"] is True
    ex._unlock_order_locked_funds("ord-7", "SUI-USDT-SWAP")
    assert pool.get_pool(CapitalPoolType.BASE).locked_amount == pytest.approx(9.0)
    assert "ord-7" not in ex._order_locked_amounts


def test_unlock_of_refunded_entry_never_drives_pool_negative():
    ex = _Shim(_BrokenManager())
    ex._record_order_lock("XRP-USDT-SWAP", 2.0, "ord-9")
    ex._unlock_order_locked_funds("ord-9", "XRP-USDT-SWAP")  # 无池：不得抛
    assert ex._order_locked_amounts == {}


# ───────────────────────────────────────────── 对账契约

def test_reconcile_runs_from_pool_state_when_ledger_empty():
    """重启后账本清空，但池侧仍记着锁定——仍须按交易所实际挂单纠偏。"""
    mgr = _ManagerLikeRealShape()
    pool = mgr.capital_pool
    pool.get_pool(CapitalPoolType.BASE).locked_amount = 9.0
    ex = _Shim(mgr, open_orders=[{"sz": "10", "px": "2", "lever": "5"}])  # 实际 4.0
    out = asyncio.run(ex.reconcile_locked_capital())
    assert out == {"base": pytest.approx(5.0)}
    assert pool.get_pool(CapitalPoolType.BASE).locked_amount == pytest.approx(4.0)


def test_reconcile_skipped_when_nothing_locked_anywhere():
    ex = _Shim(_ManagerLikeRealShape())
    ex.okx_client.get_open_orders = lambda: (_ for _ in ()).throw(AssertionError("不应调用交易所"))
    assert asyncio.run(ex.reconcile_locked_capital()) == {}


def test_reconcile_fail_open_on_exchange_error():
    mgr = _ManagerLikeRealShape()
    mgr.capital_pool.get_pool(CapitalPoolType.BASE).locked_amount = 3.0
    ex = _Shim(mgr, raises=True)
    assert asyncio.run(ex.reconcile_locked_capital()) == {}
    # 交易所查询失败不得把池侧锁定抹成 0（账实不符的另一种制造方式）
    assert mgr.capital_pool.get_pool(CapitalPoolType.BASE).locked_amount == pytest.approx(3.0)


# ───────────────────────────────────────────── 可见性契约

def test_wiring_failure_logs_warning_not_debug():
    from loguru import logger

    class _PoolMgr:
        capital_pool = _RaisingPool()

    records = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="WARNING", format="{message}")
    try:
        ex = _Shim(_PoolMgr())
        assert ex._record_order_lock("SUI-USDT-SWAP", 7.0, "ord-10") is True
        assert ex._order_locked_amounts["ord-10"]["pool_locked"] is False
    finally:
        logger.remove(sink_id)

    joined = "\n".join(records)
    assert "[CAPITAL_LOCK_WIRING]" in joined, f"接线失败未升级到 WARNING：{joined!r}"
    assert "boom-lock" in joined


def test_warning_is_throttled():
    from loguru import logger

    class _PoolMgr:
        capital_pool = _RaisingPool()

    hits = []
    sink_id = logger.add(lambda m: hits.append(str(m)), level="WARNING", format="{message}")
    try:
        ex = _Shim(_PoolMgr())
        for i in range(6):
            ex._record_order_lock("SUI-USDT-SWAP", 1.0, f"ord-t{i}")
    finally:
        logger.remove(sink_id)
    assert len([h for h in hits if "[CAPITAL_LOCK_WIRING]" in h]) <= 2


# ───────────────────────────────────────────── 源码门禁

_executor_dir = pathlib.Path("execution/order_executor")
_BAD_CALL = re.compile(r"self\._capital_manager\.(lock_funds|unlock_funds|convert_locked_to_used)\s*\(")


def test_source_gate_executor_never_calls_lock_api_on_manager():
    """#422 门禁：锁资金 API 只能通过 _capital_lock_api() 解析，禁止再打在 manager 上。"""
    offenders = []
    for path in sorted(_executor_dir.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _BAD_CALL.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, "执行器直接向 CapitalManager 调用锁资金 API（AttributeError 家族）：\n" + "\n".join(offenders)


def test_executor_lock_block_uses_helpers():
    src = (_executor_dir / "_executor.py").read_text(encoding="utf-8")
    assert "_record_order_lock(" in src
    tracking = (_executor_dir / "_order_tracking.py").read_text(encoding="utf-8")
    assert "_settle_order_lock_on_fill(" in tracking
