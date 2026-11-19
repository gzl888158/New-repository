"""P7-4 不得接管「已登记为手动开单」的持仓（#116 D5）。

实盘反证（2026-11-17，第八轮取证）：用户 13:10:57 手动开 XRP-USDT-SWAP 多单后，
P7-4 每 60s 的对账循环都把它当「框架外持仓」处理——`trade_records` 里补 `strategy_name="sync"`
的 open 行（13:11:32 那条），`orphan stop loss placed` 当天 32 次、条件单清理 33 次全打在同一只
手动仓上，最终演变成 #115 的越权市价平仓。执行侧的 `_submit_orphan_stop_order` 已有豁免判据，
但那只挡「动手那一瞬」；**落库**与**每轮 REST** 在本轮之前无人拦。

同时钉住一条容易做反的边界：豁免的是**处置动作**，不是**记账**。账本里遗留的 sync 行在交易所
确实没有对应持仓时仍须被 `ghost_close` 收掉，否则脏 open 行会一直毒化资金归属与对账。
"""
import asyncio
import inspect
from types import SimpleNamespace

import pytest

from kernel.manual_override_scope import set_protected_symbols
from risk import _adaptive_health_monitor as health_module
from risk import p7_4_adoption
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin
from risk.p7_4_adoption import plan_unmanaged_adoption, read_managed_symbols

MANUAL = "XRP-USDT-SWAP"
OWN = "ETH-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_registry():
    set_protected_symbols(set())
    p7_4_adoption._notice_ts.clear()
    yield
    set_protected_symbols(set())
    p7_4_adoption._notice_ts.clear()


def _pos(symbol, side="long", qty=1.54):
    return SimpleNamespace(symbol=symbol, side=side, quantity=qty, avg_cost=0.95,
                           leverage=5, margin=29.6)


def _key(pos):
    return f"{pos.symbol}:{pos.side}"


class _Client:
    def __init__(self, positions):
        self._positions = positions
        self.contracts_calls = []

    def get_positions(self):
        return list(self._positions)

    def _parse_position(self, data):
        return data

    def contracts_to_coins(self, symbol, qty):
        self.contracts_calls.append(symbol)
        return 154.0


class _Storage:
    def __init__(self, open_records):
        self.open_records = list(open_records)
        self.saved = []
        self.updates = []

    def get_trade_records_by_status(self, status, limit=100):
        return list(self.open_records) if status == "open" else []

    def save_trade_record(self, record):
        self.saved.append(record)
        return True

    def update_trade_record(self, record_id, updates):
        self.updates.append((record_id, updates))
        return True


class _Host(AdaptiveOrphanPositionMixin, health_module.AdaptiveHealthMonitorMixin):
    """只跑 P7-4 对账：不注册循环、不碰真交易所。`_place_orphan_stop_loss` 在本类里被
    实例属性覆盖成记录器，用来数「给谁挂了保护单」。"""

    def __init__(self, positions, open_records, managed=...):
        self.okx_client = _Client(positions)
        self.sqlite_storage = _Storage(open_records)
        self.config = {"execution": {"orphan_stop_loss_enabled": True}}
        self.stop_calls = []
        if managed is not ...:
            # 提供器存在 = 模拟执行器侧；不提供 = 复刻实盘 AdaptiveController（#120）
            self._get_managed_position_symbols = lambda: set(managed)

    async def _place_orphan_stop_loss(self, pos, position_token="", position_created_at=None):
        self.stop_calls.append(pos.symbol)


def _sync_row(symbol, side="long", row_id="sync-row-1"):
    return {"id": row_id, "symbol": symbol, "side": side, "strategy_name": "sync",
            "quantity": 154.0, "create_time": "2026-11-17T13:11:32"}


def _run(host):
    asyncio.run(host._check_position_consistency())


# ── 判据本体（纯函数） ──────────────────────────────────────

def test_manual_position_excluded_from_both_branches():
    """手动仓既不能进 to_sync（造行），也不能进 stop_recheck（挂保护单）。"""
    manual, own = _pos(MANUAL), _pos(OWN)
    okx = {_key(manual): manual, _key(own): own}
    db = {_key(own): _sync_row(OWN)}
    plan = plan_unmanaged_adoption(okx, db, managed_symbols=set(), protected={MANUAL})
    assert plan.skipped_manual == [_key(manual)]
    assert plan.to_sync == []
    assert plan.stop_recheck == [_key(own)]


def test_empty_protection_keeps_historical_behaviour():
    """豁免集合为空时行为必须与修复前一致——这条挡住「顺手把对账整个关掉」的写法。"""
    manual = _pos(MANUAL)
    plan = plan_unmanaged_adoption({_key(manual): manual}, {}, managed_symbols=set(), protected=set())
    assert plan.to_sync == [_key(manual)]
    assert plan.skipped_manual == []


def test_managed_symbols_none_marks_guard_unavailable_but_still_syncs():
    """取不到在管集合时不猜测：行为不变（仍补行），但计划里必须留下「守卫不可用」的事实。"""
    own = _pos(OWN)
    plan = plan_unmanaged_adoption({_key(own): own}, {}, managed_symbols=None, protected=set())
    assert plan.managed_lookup_available is False
    assert plan.to_sync == [_key(own)]


def test_managed_symbols_skips_strategy_owned_positions():
    """在管集合可用时策略自管持仓不补行——这是 #120 要恢复的那半守卫的行为基线。"""
    own = _pos(OWN)
    plan = plan_unmanaged_adoption({_key(own): own}, {}, managed_symbols={OWN}, protected=set())
    assert plan.to_sync == []
    assert plan.skipped_managed == [_key(own)]
    assert plan.managed_lookup_available is True


def test_only_sync_rows_are_rechecked_for_stops():
    """保护单复查只针对 `strategy_name="sync"` 的占位行：策略自管行由自身止损链负责。"""
    pos = _pos(OWN)
    plan = plan_unmanaged_adoption({_key(pos): pos},
                                   {_key(pos): {"id": "x", "strategy_name": "grid"}},
                                   managed_symbols=set(), protected=set())
    assert plan.stop_recheck == []


def test_plan_is_deterministic_despite_set_ordering():
    """计划必须与 set 迭代顺序无关：乱序会让「每轮跳过同一只仓」变成随机行为。"""
    syms = [f"S{i}-USDT-SWAP" for i in range(6)]
    okx = {f"{s}:long": _pos(s) for s in syms}
    plans = [plan_unmanaged_adoption(okx, {}, managed_symbols=set(), protected=set())
             for _ in range(5)]
    assert len({tuple(p.to_sync) for p in plans}) == 1
    assert plans[0].to_sync == sorted(okx)


def test_symbol_falls_back_to_key_when_position_object_untyped():
    """解析器退化成 dict 时也必须认得 symbol：判据不能因为上游少个属性就漏掉豁免。"""
    plan = plan_unmanaged_adoption({f"{MANUAL}:long": {"instId": MANUAL}}, {},
                                   managed_symbols=None, protected={MANUAL})
    assert plan.skipped_manual == [f"{MANUAL}:long"]


# ── 接线：真豁免表 → 真对账循环 ──────────────────────────────

def test_no_sync_row_written_for_registered_manual_position():
    """改前必红：旧代码把用户手动开的仓写成 strategy_name="sync" 的 open 行。"""
    manual = _pos(MANUAL)
    set_protected_symbols({MANUAL})
    host = _Host([manual], [])
    _run(host)
    assert host.sqlite_storage.saved == [], "手动开单仓被写进账本 ⇒ 资金归属口径被框架接管"


def test_manual_position_still_gets_synced_when_not_registered():
    """未登记的框架外持仓照旧补行：本轮只收窄归属，不缩小对账覆盖面。"""
    manual = _pos(MANUAL)
    host = _Host([manual], [])
    _run(host)
    assert [r["symbol"] for r in host.sqlite_storage.saved] == [MANUAL]
    assert host.sqlite_storage.saved[0]["strategy_name"] == "sync"
    assert host.sqlite_storage.saved[0]["status"] == "open"


def test_no_orphan_stop_recheck_for_legacy_sync_row_of_manual_position():
    """改前必红：账本里已有的手动仓 sync 行，每轮都会白跑一组 REST 并试图补保护性止损。"""
    manual = _pos(MANUAL)
    set_protected_symbols({MANUAL})
    host = _Host([manual], [_sync_row(MANUAL)])
    _run(host)
    assert host.stop_calls == []


def test_orphan_stop_recheck_still_runs_for_framework_sync_rows():
    """非豁免的 sync 行仍须每轮复查保护性止损，否则本系统的孤儿仓会失去保护。"""
    manual = _pos(MANUAL)
    host = _Host([manual], [_sync_row(MANUAL)])
    _run(host)
    assert host.stop_calls == [MANUAL]


def test_exemption_does_not_stop_ledger_bookkeeping():
    """豁免的是处置，不是记账：交易所侧确实没有的遗留 sync 行仍须 ghost_close。"""
    own = _pos(OWN)
    set_protected_symbols({MANUAL})
    host = _Host([own], [_sync_row(MANUAL)])
    _run(host)
    closed = [(rid, u["exit_reason"]) for rid, u in host.sqlite_storage.updates]
    assert closed == [("sync-row-1", "ghost_close")]


def test_registry_read_once_per_cycle_not_per_position(monkeypatch):
    """每轮只取一次豁免表快照：循环中途表变了不该出现「同一轮两套口径」。"""
    calls = []
    positions = [_pos(f"S{i}-USDT-SWAP") for i in range(3)]

    def _spy():
        calls.append(1)
        return set()

    monkeypatch.setattr("risk._adaptive_health_monitor.protected_symbols", _spy)
    host = _Host(positions, [])
    _run(host)
    _run(host)
    assert len(calls) == 2, f"豁免表应每轮读一次，实测 {len(calls)} 次"


def test_protection_comes_from_shared_kernel_table():
    """接线钉子：必须查进程级豁免表，而不是在本地重算一份（#117 的静默失效同族）。"""
    import inspect

    monitor_src = inspect.getsource(health_module)
    assert "from kernel.manual_override_scope import protected_symbols" in monitor_src
    assert "protected=protected_symbols()" in monitor_src, "对账循环没有把豁免表传给判据层"
    planner_src = inspect.getsource(p7_4_adoption)
    assert "is_protected_symbol" not in planner_src, "P7-4 用快照口径，不逐仓查限频判据"


def test_notice_is_throttled_not_per_cycle():
    """留痕要有，但不能每 60s 刷一条：同类提示 5 分钟内最多一条。"""
    manual = _pos(MANUAL)
    set_protected_symbols({MANUAL})
    for _ in range(4):
        plan_unmanaged_adoption({_key(manual): manual}, {}, managed_symbols=set(), protected={MANUAL})
    assert len(p7_4_adoption._notice_ts) == 1


def test_managed_guard_dead_notice_fires_only_when_rows_will_be_written():
    """死守卫的留痕只在该轮真会写行时出现：零持仓时不该制造噪声。"""
    own = _pos(OWN)
    plan_unmanaged_adoption({_key(own): own}, {}, managed_symbols=None, protected=set())
    assert "p7_4_managed_guard_dead" in p7_4_adoption._notice_ts
    p7_4_adoption._notice_ts.clear()
    plan_unmanaged_adoption({}, {}, managed_symbols=None, protected=set())
    assert p7_4_adoption._notice_ts == {}


def test_unhosted_controller_has_no_managed_symbols_provider():
    """#120 修复后：AdaptiveController 有了 provider，但未注入 PositionManager 时返回 None
    （守卫不可用语义保留——不猜、不静默，由 plan_unmanaged_adoption 限频告警）。"""
    from risk.adaptive_controller import AdaptiveController

    assert hasattr(AdaptiveController, "_get_managed_position_symbols")
    controller = AdaptiveController.__new__(AdaptiveController)
    controller._position_manager = None
    assert controller._get_managed_position_symbols() is None


# ── 在管集合读取器（#120 的可见性入口） ──────────────────────

def test_missing_provider_reads_none_not_empty_set():
    """取不到提供器必须是 `None`（守卫不可用），退化成空集合就等于假装守卫活着。"""
    assert read_managed_symbols(_Host([_pos(OWN)], [])) is None


def test_provider_exception_also_reads_none():
    """提供器抛异常同样算「取不到」：不能拿半截集合去判归属。"""
    def _boom():
        raise RuntimeError("lookup exploded")

    host = _Host([_pos(OWN)], [])
    host._get_managed_position_symbols = _boom
    assert read_managed_symbols(host) is None


def test_provider_result_is_normalized_to_strings():
    """在管集合口径统一成 str：归属比对不该被上游类型差异静默打断。"""
    host = _Host([_pos(OWN)], [], managed=[OWN])
    assert read_managed_symbols(host) == {OWN}


def test_loop_skips_duplicate_row_when_provider_present():
    """接线：提供器存在时循环真走「在管跳过」分支，不再补重复 open 行。"""
    host = _Host([_pos(OWN)], [], managed=[OWN])
    _run(host)
    assert host.sqlite_storage.saved == []


def test_managed_lookup_goes_through_the_adapter():
    """接线钉子：冻结文件里不得再手写一份 try/except 取在管集合（那正是静默失效的成因）。"""
    monitor_src = inspect.getsource(health_module)
    assert "managed_symbols=read_managed_symbols(self)" in monitor_src
    assert "_get_managed_position_symbols" not in monitor_src
