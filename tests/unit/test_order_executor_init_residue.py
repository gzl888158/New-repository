"""风控前拒绝分支必须把 orders 表的 INIT 行落成终态——dirty_orders 关闸的残留来源（任务 #50）。

实盘证据（2026-11-14）：一天 45 条 INIT 残留，每条都要等巡检 heal_init_residue 约 10 分钟后
才 init -> rejected；期间 dirty_orders 会把交易闸门关掉。逐条对齐事件ID后，残留来自「只改内存
队列状态、没写库」的拒绝分支，典型的一条：

    13:53:43 create INIT: evt-mwfzpptl-00068 XRP-USDT-SWAP
    13:53:58 Duplicate open position blocked: ... skipping new scalping order
    14:03:49 init residue -> rejected            ← 中间 10 分钟库里一直是 INIT

本文件先钉住最热的三条分支（最小名义价值、重复持仓、反向持仓），确保它们与 _prelude 的拒绝分支
一样：队列、生命周期、持久化三处同时到终态。整类路径由 scripts/init_residue_guard.py 静态看守，
文末元门禁让「新写一条只改队列的拒绝分支」当场红。
"""
import importlib.util
import json
from pathlib import Path

import pytest

from execution.order_executor import OrderExecutor, OrderStatus
from execution.order_persistence import OrderStore, PersistedOrderStatus
from kernel.order_state_machine import OrderStateMachine

_REPO = Path(__file__).resolve().parents[2]


class _Queue:
    def __init__(self):
        self.updated = []

    async def update_order_status(self, order_id, status):
        self.updated.append((order_id, status))


class _Lifecycle:
    """按真实状态机裁决迁移：非法迁移不落下状态，只记到 rejected 里（同 #53 的用例替身）。"""

    def __init__(self):
        self.updated = []
        self.rejected = []
        self._status = OrderStatus.QUEUED.value
        self._sm = OrderStateMachine()

    async def update_status(self, order_id, status, *args, **kwargs):
        self.updated.append((order_id, status))
        target = status.value if isinstance(status, OrderStatus) else str(status)
        if not self._sm.can_reach(self._status, target):
            self.rejected.append((order_id, self._status, target))
            return
        self._status = target

    @property
    def final_status(self):
        return self._status


TRACE = "evt-residue-0001"


def _fields(**over):
    base = {
        "symbol": "XRP-USDT-SWAP", "direction": "short", "price": 0.99, "quantity": 30.0,
        "leverage": 5, "strategy_name": "scalping", "signal_type": "scalping_entry",
        "order_id": "order-1", "is_close_signal": False,
    }
    base.update(over)
    return base


def _host(store, *, notional_reject=False, duplicate=False, opposite=False):
    """装配 _run_pretrade_checks 用到的协作者；上游各检查用替身直达目标分支。"""
    executor = object.__new__(OrderExecutor)
    executor._order_queue = _Queue()
    executor._lifecycle_manager = _Lifecycle()
    executor._order_store = store

    async def _resolve(*a, **k):
        return None, "short", 5

    async def _market(*a, **k):
        return None, "market", None, 0.99

    async def _notional(*a, **k):
        return notional_reject

    async def _margin(*a, **k):
        return None, [{"instId": "XRP-USDT-SWAP", "posSide": "short", "pos": "-30"}]

    async def _volatility(*a, **k):
        return False

    async def _concurrent_limit(*a, **k):
        return False

    executor._resolve_direction_and_leverage = _resolve
    executor._determine_market_data = _market
    executor._adjust_order_price = lambda *a, **k: (0.99, False)
    executor._validate_quantity_and_notional = _notional
    executor._normalize_direction_and_side = lambda *a, **k: ("sell", "short")
    executor._precheck_margin_and_positions = _margin
    executor._check_no_trade_volatility = _volatility
    executor._enforce_concurrent_limit = _concurrent_limit
    executor._check_duplicate_position = lambda *a, **k: (duplicate, opposite)
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    pytest.param({"notional_reject": True}, id="below_min_notional"),
    pytest.param({"duplicate": True}, id="duplicate_position"),
    pytest.param({"opposite": True}, id="opposite_position"),
])
async def test_pretrade_rejections_terminalize_persisted_order(tmp_path, kwargs):
    """风控前拒绝 = 从未提交交易所：队列 failed、生命周期 FAILED、持久化 REJECTED，三者缺一不可。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        store.create_order({"trace_id": TRACE, "symbol": "XRP-USDT-SWAP", "side": "sell"})
        executor = _host(store, **kwargs)

        assert await executor._run_pretrade_checks({"trace_id": TRACE, "symbol": "XRP-USDT-SWAP"},
                                                  _fields()) is None
        assert store.get(TRACE)["status"] == PersistedOrderStatus.REJECTED.value, (
            "库里仍是 INIT：巡检要等约 10 分钟兜底，期间 dirty_orders 会关闭交易闸门")
        assert ("order-1", "failed") in executor._order_queue.updated
        lifecycle = executor._lifecycle_manager
        assert lifecycle.rejected == [], f"非法状态迁移会留下非终态幽灵: {lifecycle.rejected}"
        assert lifecycle.final_status == OrderStatus.FAILED.value
    finally:
        store.close()


@pytest.mark.asyncio
async def test_pretrade_pass_keeps_order_open(tmp_path):
    """反向锚点：全部检查放行时不得被误标终态，否则真单丢失。"""
    store = OrderStore(str(tmp_path / "orders.db"))
    try:
        store.create_order({"trace_id": TRACE, "symbol": "XRP-USDT-SWAP", "side": "sell"})
        executor = _host(store)
        ctx = await executor._run_pretrade_checks({"trace_id": TRACE, "symbol": "XRP-USDT-SWAP"},
                                                 _fields())
        assert ctx is not None and ctx["pos_side"] == "short"
        assert store.get(TRACE)["status"] == PersistedOrderStatus.INIT.value
        assert executor._order_queue.updated == []
    finally:
        store.close()


# ── 静态守卫：整类拒绝分支的看守本体（#50）────────────────────
# 按路径加载，避免 scripts/ 进入包导入链（同 test_blocking_rest_guard.py）。
_GUARD = _REPO / "scripts" / "init_residue_guard.py"
_spec = importlib.util.spec_from_file_location("init_residue_guard", _GUARD)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

_REL = "execution/order_executor/_snippet.py"

# 今日 45 条残留的形状：只把内存队列标 failed，库里那条 INIT 原封不动。
QUEUE_ONLY = '''
class E:
    async def _prelude(self, order_id, order_data):
        if not self._check_min_notional(order_data):
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            return None
'''

# 修复后的形状：队列 + 生命周期 + 持久化一次到位。
TERMINALISED = '''
class E:
    async def _prelude(self, order_id, order_data):
        if not self._check_min_notional(order_data):
            await self._reject_order_async(order_id, order_data)
            return None
'''


def test_guard_bites_on_queue_only_rejection():
    """守卫不能是空转：漏落终态必须报，补上终态动作后必须归零。"""
    keys = guard.scan_source(QUEUE_ONLY, _REL)
    assert len(keys) == 1, f"只改队列的拒绝分支未被检出：{keys}"
    assert keys[0].startswith(f"{_REL}::_prelude::")


def test_guard_exempts_retry_driver_and_leaves_it_to_the_patrol():
    """规则 B(b)：_retry_order 的「重试耗尽」不许就地判死——提交过但超时的单子可能已被受理
    （库里已是 PENDING），而 PENDING → REJECTED 是合法迁移，写下去等于把在途真单判成不存在。
    豁免必须真的咬得住（关掉了能报出来），否则规则 A 会被悄悄架空。"""
    src = (_REPO / "execution" / "order_executor" / "_reconciliation.py").read_text(encoding="utf-8-sig")
    rel = "execution/order_executor/_reconciliation.py"
    assert guard.scan_source(src, rel) == []
    assert any("::_retry_order::" in k
               for k in guard.scan_source(src, rel, allow_retry_driver=False)), \
        "豁免失效或形状改变：规则 B(b) 现在什么都不挡，守卫可能是空转"


def test_guard_exempts_deliberate_retry_and_non_rejection():
    """INIT 留给重试是设计（规则 B）；"executed" 之类非拒绝语义不在射程（规则 C）。"""
    retry = QUEUE_ONLY.replace("            return None",
                               "            self._schedule(self._retry_order(order_id))\n"
                               "            return None")
    assert guard.scan_source(retry, _REL) == []
    assert guard.scan_source('''
class E:
    async def _prelude(self, order_id):
        await self._order_queue.update_order_status(order_id, "executed")
        return 1
''', _REL) == []


def test_live_repo_matches_committed_baseline():
    """生产目录不得新增只改队列的拒绝分支；基线已收敛为 0，任何新违规当场红。"""
    current = guard.scan(_REPO)
    baseline = json.loads(
        (_REPO / "scripts" / "init_residue_baseline.json").read_text(encoding="utf-8")
    )["violations"]
    assert current == baseline, (
        "INIT 残留守卫未通过：\n"
        + "\n".join(f"  {k}" for k in sorted(set(current) - set(baseline)))
        + "\n\n拒绝分支必须落终态：改用 await self._reject_order_async(order_id, order_data)；"
          "确需保留 INIT 请执行 python scripts/init_residue_guard.py --update 并说明理由"
    )
    assert guard.check(_REPO) == 0
