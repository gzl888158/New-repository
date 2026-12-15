"""条件单/风控的纯读取 REST 必须离开事件循环——2026-11-14 实盘抓到的传递型阻塞。

生产证据（kernel.loop_lag_monitor 当日 14 次全线程栈快照统计）：
    x 7  strategies/spot_grid_strategy.py:894  in _get_current_holdings   → get_spot_balance
    x 1  risk/_adaptive_health_monitor.py:310  in _check_position_consistency → get_positions_checked
主线程（事件循环所在线程）卡在同步 requests 读上，同一时刻下单、巡检、闸门协程全部冻结；
巡检拉取挂单因此在 13:50:16 与 13:54:01 两次超时 10s 并关闭交易闸门。

这些路径的共同形态是「async 函数 → 同类**同步** helper → 同步 REST」，规则 B 只抓直接调用，
看不见它，故新增规则 D（scripts/blocking_rest_transitive.py）。17 处纯读取已在调用点
await asyncio.to_thread(...) 卸载；本文件钉住两件事：helper 真的跑在非 loop 线程上，且结果语义
不变（该跳过的仍然跳过、该确认的仍然确认）。

故意留在循环上的写路径（cancel_conditional_order / _persist_algo_fill / _scan_position_age /
check_prelaunch_gate）见 scripts/blocking_rest_guard.py 文档与任务 #57，理由：它们同时改写
进程内共享状态表，挪进线程会与循环线程上的同字典遍历竞态。
"""
import asyncio
import atexit
import importlib.util
import inspect
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from core.conditional_order_manager import ConditionalOrderManager

_REPO = Path(__file__).resolve().parents[2]
_READ_HELPERS = (
    "_check_immediate_trigger~via", "_query_algo_state~via", "_find_exchange_position_qty~via",
    "allocate_staged_quantities~via", "_get_effective_capital~via", "_current_equity_source~via",
    "_fetch_funding_fee~via",
)


_ISOLATED_ORDERS_DIR = tempfile.mkdtemp(prefix="com_offloop_orders_")
atexit.register(shutil.rmtree, _ISOLATED_ORDERS_DIR, ignore_errors=True)


def _make_manager():
    cfg = {"conditional_order": {"sync_interval_sec": 15, "heartbeat_interval_sec": 15}}
    with patch("core.conditional_order_manager.ConditionalOrderManager._load_active_orders"):
        com = ConditionalOrderManager(cfg, Mock(), Mock())
    com._active_orders = {}
    # r179 批外：_orders_file 默认指向实盘 data/conditional_orders.json，隔离到临时文件防未来写路径落盘
    com._orders_file = os.path.join(_ISOLATED_ORDERS_DIR, "conditional_orders.json")
    return com


def _probe(result):
    """替换同步 helper：记录执行线程是否已离开事件循环，并返回给定结果。"""
    seen = []

    def probe(*args, **kwargs):
        seen.append(threading.get_ident())
        try:
            asyncio.get_running_loop()
            seen.append("ON_LOOP")
        except RuntimeError:
            seen.append("OFF_LOOP")
        return result

    return probe, seen


@pytest.mark.asyncio
async def test_place_stop_loss_checks_trigger_price_off_loop():
    """止损价是否会立即触发的行情查询不得卡住下单协程；判定为触发时仍须跳过挂单。"""
    com = _make_manager()
    probe, seen = _probe(True)
    com._check_immediate_trigger = probe

    assert await com.place_stop_loss("BTC-USDT", "long", 0.1, 105.0, 3,
                                     is_new_position=False) is None
    assert seen[1] == "OFF_LOOP", "行情查询落在事件循环线程，会把整条下单链一起卡住"
    assert seen[0] != threading.get_ident()
    com._okx_client.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_sl_validation_reads_exchange_state_off_loop():
    """裸仓确认依赖的条件单状态查询不得卡循环；查到 live 仍要标记 confirmed。"""
    com = _make_manager()
    com._active_orders = {"oid-1": {"symbol": "BTC-USDT", "side": "long", "type": "stop_loss"}}
    com._sl_confirm_delays = [0.0]
    probe, seen = _probe("live")
    com._query_algo_state = probe

    await com._validate_placement_async("BTC-USDT", "oid-1", "stop_loss")
    assert seen[1] == "OFF_LOOP"
    assert com._active_orders["oid-1"]["validation_state"] == "confirmed"


@pytest.mark.asyncio
async def test_position_consistency_reads_positions_off_loop():
    """健康监控的持仓一致性校验是当日实盘抓到的第二个阻塞栈（get_positions_checked）。"""
    from risk._adaptive_health_monitor import AdaptiveHealthMonitorMixin

    host = object.__new__(AdaptiveHealthMonitorMixin)
    seen = []

    def checked_query():
        seen.append(threading.get_ident())
        try:
            asyncio.get_running_loop()
            seen.append("ON_LOOP")
        except RuntimeError:
            seen.append("OFF_LOOP")
        return []          # 空仓 + DB 无 open 记录 → 正常收尾

    host.okx_client = Mock()
    host.okx_client.get_positions_checked = checked_query
    host.sqlite_storage = Mock()
    host.sqlite_storage.get_trade_records_by_status.return_value = []

    await host._check_position_consistency()
    assert seen[1] == "OFF_LOOP", "持仓查询落在事件循环线程，巡检/闸门协程会被一起冻住"


def test_read_helpers_are_gone_from_transitive_report():
    """规则 D 回归钉：纯读取传递路径必须为 0（写路径遗留由基线相等性用例单独看守）。"""
    sys.path.insert(0, str(_REPO / "scripts"))
    spec = importlib.util.spec_from_file_location("blocking_rest_transitive",
                                                  _REPO / "scripts" / "blocking_rest_transitive.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    guard_spec = importlib.util.spec_from_file_location("blocking_rest_guard",
                                                        _REPO / "scripts" / "blocking_rest_guard.py")
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)

    found = mod.scan(_REPO, guard.collect_sync_io_methods(_REPO))
    bad = [k for k in found if k.endswith(_READ_HELPERS)]
    assert not bad, f"纯读取 helper 又回到事件循环上：{bad}"


def test_helpers_stay_sync_so_their_sync_callers_keep_working():
    """卸载发生在调用点，helper 本身仍是同步函数——同步调用方（含非 asyncio 路径）不受影响。"""
    com = _make_manager()
    for name in ("_check_immediate_trigger", "_query_algo_state", "_find_exchange_position_qty"):
        assert not inspect.iscoroutinefunction(getattr(com, name)), name
