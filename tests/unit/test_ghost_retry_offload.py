"""#140 改前必红：ghost_close 二次确认的 REST 查询不得压在事件循环线程上。

实盘 2026-11-18 栈证据（loop_lag_monitor 的 dump_stacks，145/165 条停摆带栈）：
  63 次阻塞在 okx_client.py:1184 _make_request，其中 **37 次（59%）**入口链为
  _reconciliation_loop:58 → _reconcile_positions:159 → _ghost_cleanup.py:52
  → _capital_checks.py:26 _get_positions_checked（裸同步调用）。
  同文件 :29 的 get_orders 已经用 await asyncio.to_thread，:94 的 fetch_spot_holdings 也是，
  只有 :52 漏了 ⇒ 一行修复，与既有模式一致，不动任何 fail-closed 分支。

判别力要点：断言的是**执行查询的线程 ident ≠ 事件循环线程 ident**，
而不是耗时阈值——耗时法在快机器上会假绿（#60 首轮红只有 1.14× 余量的教训）。
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from execution.order_executor._ghost_cleanup import GhostCleanupMixin


class _Client:
    def get_orders(self):
        return []

    def _parse_position(self, raw):
        return raw


class _Storage:
    def get_trade_records_by_status(self, status):
        return [{"id": "r1", "symbol": "ETH-USDT-SWAP", "side": "long", "quantity": 0.009}]


class _Exec(GhostCleanupMixin):
    def __init__(self, retry_result):
        self.okx_client = _Client()
        self.sqlite_storage = _Storage()
        self._active_orders = {}
        self._retry_result = retry_result
        self.query_thread = None
        self.backfilled = None

    def _get_positions_checked(self):
        self.query_thread = threading.get_ident()
        return self._retry_result

    async def _close_ghosts_with_bill_backfill(self, groups):
        self.backfilled = dict(groups)


def _run(retry_result):
    async def main():
        loop_thread = threading.get_ident()
        ex = _Exec(retry_result)
        await ex._cleanup_ghost_positions([], set())
        return loop_thread, ex
    return asyncio.run(main())


def test_ghost_retry_query_runs_off_the_event_loop():
    loop_thread, ex = _run(None)
    assert ex.query_thread is not None, "二次确认查询根本没被调用，测试失去判别力"
    assert ex.query_thread != loop_thread, (
        f"ghost_close 二次确认 REST 跑在事件循环线程上（ident={ex.query_thread}），"
        f"实盘今日 37 次停摆阻塞在此")


def test_retry_failure_still_defers_ghost_close():
    """fail-closed 不得被修复破坏：重试查询失败 ⇒ 本轮不判 ghost_close。"""
    _, ex = _run(None)
    assert ex.backfilled == {}


def test_retry_recovery_still_skips_ghost_close():
    """重试查到了该持仓 ⇒ 撤销 ghost 判定（原有二次确认语义保持不变）。"""
    pos = SimpleNamespace(symbol="ETH-USDT-SWAP", side="long", quantity=0.009)
    _, ex = _run([pos])
    assert ex.backfilled == {}