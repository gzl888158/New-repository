"""#164：`TradingSessionManager` 是一把自己造出来就自动上膛的枪。

生产接线现状（**只读取证结论**，本轮刻意不去改变它）：本类在实盘从未被构造——
`core/risk_monitor.py:212` `self._session_manager = None`、
`inject_dependencies(..., session_manager=None, ...)`（`_config_builder.py:743` 也没传），
所以 `core/risk_mitigation.py` 的 PAUSE_STRATEGY / PAUSE_ALL / DRAIN_POSITION 三类缓解
至今返回 `skipped:no_session_manager`。第 34 轮据此**刻意不接** `trigger_emergency`
（见 `risk_mitigation.py:25` 与 `test_mitigation_wiring_126b.py:186` 的 AST 守卫）。

但"没人接"不等于"接上就安全"。旧 `_drain_positions` 有三处与 #96/#115/#166 同族的形状：

1. `await self._order_executor._execute_order(...)`——直接调**私有**出口：绕开队列、绕开
   `handle_signal` 的 `_close_signal_guard` 去重、绕开 #124 的提交出口归属复核；而本函数
   在 `drain_timeout=300s` 内每 `drain_check_interval=5s` 重跑一轮 ⇒ 同一簿最多 60 次重复市价
   reduce-only。
2. 平仓量取自 `position_manager.get_all_positions()`（含框架外/手动仓），且
   `strategy_name="session_drain"` 不在 `ACCOUNT_RISK_STRATEGIES` 里 ⇒ 即便接了 #124 也失明。
3. `emergency_auto_drain` 默认 **True**：谁构造并 `start_session()`，回撤 30%／保证金率 85%／
   熔断任一命中就 `asyncio.create_task(_drain_positions())` 平掉整簿。

本轮把这把枪改成"必须显式表态才响"。**不动数量口径**（`PositionSnapshot.quantity` 的张/币歧义
属 #153/#136 同族，reduce-only 由 `_cap_close_qty_to_exchange` 夹到交易所实际剩余；改量属 #166-c）。
"""
import asyncio

import pytest
from loguru import logger

import kernel.manual_override_scope as mos
from core.trading_session import SessionState, TradingSessionManager
from kernel.manual_override_scope import ACCOUNT_RISK_STRATEGIES, is_unowned_risk_order

MANUAL = "SUI-USDT-SWAP"   # 手动开单仓（豁免表内）
OURS = "PEPE-USDT-SWAP"    # 框架内持仓（豁免表外）


@pytest.fixture(autouse=True)
def _clean_scope():
    mos.set_protected_symbols((MANUAL,))
    mos._notice_ts.clear()
    yield
    mos.set_protected_symbols(())
    mos._notice_ts.clear()


@pytest.fixture
def _logs():
    rows = []
    handler_id = logger.add(rows.append, level="DEBUG", format="{level} {message}")
    yield rows
    logger.remove(handler_id)


def _receipt(rows):
    hits = [r for r in rows if "Session drain receipt" in r]
    assert hits, f"没有排空回执: {[r[:60] for r in rows][-8:]}"
    return hits[-1]


class _Side:
    def __init__(self, value):
        self.value = value


class _Pos:
    def __init__(self, symbol, quantity=19.0, side="long", mark_price=1.0):
        self.symbol = symbol
        self.quantity = quantity
        self.side = _Side(side)
        self.mark_price = mark_price


class _PM:
    """首轮返回持仓、之后返回空 ⇒ 排空循环第二轮就 break，测试不必真等 5s/300s。"""

    def __init__(self, positions):
        self._positions = list(positions)
        self.calls = 0

    def get_all_positions(self):
        self.calls += 1
        return self._positions if self.calls == 1 else []


class _Executor:
    def __init__(self, accept=True):
        self.signals = []
        self.private_calls = []
        self._accept = accept

    async def handle_signal(self, signal):
        self.signals.append(signal)
        return self._accept

    async def _execute_order(self, order_data):   # 只有旧实现会走的私有出口
        self.private_calls.append(order_data)


class _PrivateOnlyExecutor:
    """有 `_execute_order` 但没有 `handle_signal`：旧实现照样下单，新实现必须 fail-closed。"""

    def __init__(self):
        self.private_calls = []

    async def _execute_order(self, order_data):
        self.private_calls.append(order_data)


def _mgr(tmp_path, positions, executor, **session_cfg):
    cfg = {"drain_check_interval": 0, "drain_timeout": 1}
    cfg.update(session_cfg)
    mgr = TradingSessionManager({"system": {"data_dir": str(tmp_path)}, "trading_session": cfg})
    mgr._state = SessionState.TRADING
    mgr.inject_dependencies(position_manager=_PM(positions), order_executor=executor)
    return mgr


# ── 1. 不再旁路闸门 ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_drain_never_touches_private_execute_order(tmp_path, _logs):
    """改前红：旧实现直接调私有 `_execute_order`，绕开队列/去重/#124 出口复核。"""
    ex = _Executor()
    await _mgr(tmp_path, [_Pos(OURS)], ex)._drain_positions()
    assert ex.private_calls == []
    assert [s["symbol"] for s in ex.signals] == [OURS]
    assert "dispatched=1" in _receipt(_logs)


@pytest.mark.asyncio
async def test_drain_without_handle_signal_is_fail_closed(tmp_path, _logs):
    """改前红：没有正规入口时旧实现仍会打私有出口；现在宁可不动手并留痕。"""
    ex = _PrivateOnlyExecutor()
    await _mgr(tmp_path, [_Pos(OURS)], ex)._drain_positions()
    assert ex.private_calls == []
    assert "failed=1" in _receipt(_logs)


@pytest.mark.asyncio
async def test_drain_signal_carries_reduce_only_and_pos_side(tmp_path):
    """改前红：旧 close_signal 没有 pos_side/confidence/reduce_only 的完整形态 ⇒ 去重键退化、出口复核拿不到方向。"""
    ex = _Executor()
    await _mgr(tmp_path, [_Pos(OURS, side="short")], ex)._drain_positions()
    assert len(ex.signals) == 1
    sig = ex.signals[0]
    assert sig["reduce_only"] is True
    assert sig["pos_side"] == "short"
    assert sig["strategy_name"] == "session_drain"
    assert sig["direction"] == "buy"          # 空头排空＝买入平
    assert sig["confidence"] == 1.0


# ── 2. 归属门禁 ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_drain_skips_manual_override_symbol(tmp_path, _logs):
    """改前红：豁免表内的手动仓会被市价平掉（#96/#115 的同型事故）。"""
    ex = _Executor()
    await _mgr(tmp_path, [_Pos(MANUAL), _Pos(OURS)], ex)._drain_positions()
    assert [s["symbol"] for s in ex.signals] == [OURS]
    assert "skipped_protected=1" in _receipt(_logs)


@pytest.mark.asyncio
async def test_drain_protects_everything_when_all_whitelisted(tmp_path, _logs):
    """改前红：整簿都在豁免表时旧实现仍然全平；现在 dispatched=0（且不谎报）。"""
    ex = _Executor()
    await _mgr(tmp_path, [_Pos(MANUAL), _Pos(MANUAL, side="short")], ex)._drain_positions()
    assert ex.signals == [] and ex.private_calls == []
    assert "dispatched=0 skipped_protected=2" in _receipt(_logs)


def test_session_drain_is_covered_by_submit_exit_recheck():
    """改前红：`session_drain` 不在 ACCOUNT_RISK_STRATEGIES ⇒ #124 提交出口复核对这条排空链失明。"""
    assert "session_drain" in ACCOUNT_RISK_STRATEGIES
    assert is_unowned_risk_order("session_drain", MANUAL) is True


# ── 3. 默认不动手 ───────────────────────────────────────────────

def test_emergency_auto_drain_defaults_off(tmp_path):
    """改前红：默认 True＝谁构造并 start_session，回撤/保证金率/熔断任一命中就平掉整簿。"""
    mgr = TradingSessionManager({"system": {"data_dir": str(tmp_path)}})
    assert mgr._emergency_auto_drain is False


@pytest.mark.asyncio
async def test_trigger_emergency_does_not_drain_by_default(tmp_path):
    """改前红：`trigger_emergency` 会 create_task 排空整簿；现在只停策略，不动钱。"""
    ex = _Executor()
    mgr = _mgr(tmp_path, [_Pos(OURS)], ex)
    assert await mgr.trigger_emergency("unit test drawdown") is True
    await asyncio.sleep(0.05)
    assert ex.signals == [] and ex.private_calls == []
    assert mgr._state is SessionState.EMERGENCY


@pytest.mark.asyncio
async def test_explicit_opt_in_still_drains(tmp_path, _logs):
    """反向控制：默认关≠做不成。显式 emergency_auto_drain=true 时排空链必须照旧工作。"""
    ex = _Executor()
    mgr = _mgr(tmp_path, [_Pos(OURS)], ex, emergency_auto_drain=True)
    await mgr.trigger_emergency("unit test, opted in")
    await asyncio.sleep(0.05)
    assert [s["symbol"] for s in ex.signals] == [OURS]


# ── 4. 对照组：没把排空做成恒不动作 ─────────────────────────────

@pytest.mark.asyncio
async def test_empty_book_drain_completes_state_machine(tmp_path, _logs):
    """改前改后都绿（对照）：空簿时走完状态机、回执如实记 0。"""
    ex = _Executor()
    mgr = _mgr(tmp_path, [], ex)
    await mgr._drain_positions()
    assert ex.signals == [] and ex.private_calls == []
    assert "dispatched=0 skipped_protected=0" in _receipt(_logs)
    assert mgr._state is SessionState.POST_MARKET


@pytest.mark.asyncio
async def test_receipt_counts_dedup_rejection(tmp_path, _logs):
    """改前红：handle_signal 返回 False（去重/闸门）时不得记成已派发。"""
    ex = _Executor(accept=False)
    await _mgr(tmp_path, [_Pos(OURS)], ex)._drain_positions()
    receipt = _receipt(_logs)
    assert "dispatched=0" in receipt and "rejected=1" in receipt
