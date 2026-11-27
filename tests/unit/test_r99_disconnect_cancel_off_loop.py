"""#441：断连恢复后的撤单扇出必须离开事件循环线程。

实盘证据（docs/ops/daily_report_2026-11-27.md §六）：09:21:37 那份 MainThread dump 的链条是
`spot_grid_strategy._check_position_pnl → get_ticker_async → _async_make_request_inner:1076
 → _on_network_success:506 → _cancel_all_orders_after_disconnect:529 → get_orders → _make_request:1211
 → ssl.py:read`。当时 `active_orders` 为 0，扇出只付了一次 `get_orders()` 就交出控制权（2.36 s）；
一旦网格有 N 张挂单，`get_orders()` ＋ N 次 `cancel_order()` 全是同步 REST，按 #431 实测分布
（中位 2.08 s／p90 6.58 s／max 32.42 s）单次「恢复后撤单」就能把循环冻住 N×2 s 量级——
被冻住的恰好是断连恢复后本该立刻生效的保护动作（心跳、止损、撤单本身都在同一个循环上）。

**两把旧尺为什么看不见**：`blocking_rest_guard` 只认 async 体内对 `okx_client.<同步 REST>` 的直调，
`blocking_rest_transitive`（规则 D）只展开一层 `self.`。本病灶在 `core/okx_client.py` 内部
隔了 `_on_network_success → _cancel_all_orders_after_disconnect → get_orders/cancel_order` **三层**，
接收者又全是 `self`，于是两处守卫均无命中。⇒ 本文件用运行时线程 ident 正证钉住这条链。

**修法的边界（不许越界）**：只把扇出的**执行位置**从循环线程挪到工作线程，撤单判据
（只撤 `okxqt` 前缀、跳过非本系统单、不碰 algo 条件单）、日志文案、`_disconnect_cancel_*`
两个标志的含义一字不改；同步调用方（`_make_request` 常在执行器线程里跑）必须继续就地撤单——
在没有运行中循环的线程里 `create_task` 会抛 `no running event loop`（#166 现场过同类错误），
所以入口按调用方分两个，而不是在同步方法里猜有没有循环。
"""
from __future__ import annotations

import ast
import asyncio
import threading
import time
from pathlib import Path
from typing import Optional

import pytest

_REPO = Path(__file__).resolve().parents[2]

OWN = "okxqtgridSUI01"
FOREIGN = "O1234567890123456789"


def _cfg() -> dict:
    return {
        "okx": {
            "api_key": "AKPlAcEhOlDeRkEyMaTeRiAl",
            "secret_key": "SKPlAcEhOlDeRqUqUqUqUq",
            "passphrase": "placeholder",
            "is_testnet": True,
            "proxy": "http://127.0.0.1:1",       # 桩化：本文件绝不发真请求
            "proxy_list": ["http://127.0.0.1:1"],
            "rest_url": "https://www.okx.com",
            "websocket_url": "wss://ws.okx.com:8443/ws/v5/public",
            "websocket_private_url": "wss://ws.okx.com:8443/ws/v5/private",
        },
        "trading": {"total_capital": 100.0},
    }


def _client(orders: Optional[list] = None, delay: float = 0.0):
    """构造真客户端但把两个出口（查挂单／撤单）换成桩，桩记录执行线程 ident。"""
    from core.okx_client import OKXClient

    c = OKXClient(_cfg())
    seen: dict = {"idents": [], "cancelled": [], "algo_calls": []}

    def get_orders(inst_type: str = "SWAP"):
        seen["idents"].append(threading.get_ident())
        if delay:
            time.sleep(delay)
        return list(orders if orders is not None else [])

    def cancel_order(symbol: str, order_id: str):
        seen["idents"].append(threading.get_ident())
        if delay:
            time.sleep(delay)
        seen["cancelled"].append((symbol, order_id))
        return {"code": "0"}

    def algo_spy(*a, **k):
        seen["algo_calls"].append("algo")
        return []

    c.get_orders = get_orders
    c.cancel_order = cancel_order
    c.get_algo_orders = algo_spy
    c.cancel_algo_order = algo_spy
    return c, seen


def _orders(n: int = 4) -> list:
    return [{"instId": "SUI-USDT", "ordId": f"700000000000{i}", "clOrdId": f"{OWN}{i}"}
            for i in range(n)] + [
                {"instId": "BTC-USDT", "ordId": "7999999999999", "clOrdId": FOREIGN}]


# --------------------------------------------------------------------------
# 运行时正证：扇出跑在工作线程，循环同时仍然可调度
# --------------------------------------------------------------------------
def test_disconnect_cancel_fan_out_runs_off_the_event_loop():
    c, seen = _client(_orders(4))
    c._disconnect_cancel_needed = True
    loop_ident = None

    async def main():
        nonlocal loop_ident
        loop_ident = threading.get_ident()
        await c._on_network_success_async()

    asyncio.run(main())
    assert seen["cancelled"], "撤单根本没发生＝测了个空分支"
    assert seen["idents"], "扇出一次 REST 都没发＝站点表已过期"
    assert loop_ident not in seen["idents"], (
        f"#441 回归：断连撤单仍在事件循环线程上跑（{len(seen['idents'])} 次同步 REST "
        f"全部 ident={threading.current_thread().name}）")


def test_event_loop_keeps_responding_during_fan_out():
    """钱安全点：撤单期间心跳/止损这些同循环任务必须还能被调度。"""
    c, seen = _client(_orders(6), delay=0.15)      # 1 次查单 + 6 次撤单 ≈ 1.05 s
    c._disconnect_cancel_needed = True
    ticks = []

    async def ticker():
        for _ in range(40):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)

    async def main():
        await asyncio.gather(c._on_network_success_async(), ticker())

    started = time.monotonic()
    asyncio.run(main())
    fan_out_s = time.monotonic() - started
    assert fan_out_s >= 0.9, f"扇出桩没跑够时间（{fan_out_s:.2f}s）＝夹具失效"
    assert len(ticks) >= 15, (
        f"#441 回归：{fan_out_s:.2f}s 的扇出里循环只被调度了 {len(ticks)} 次＝线程被同步 REST 占死")


def test_sync_caller_still_cancels_inline():
    """同步路径（`_make_request` 常在执行器线程里跑）行为不得改变：就地撤、撤完即返回。"""
    c, seen = _client(_orders(3))
    c._disconnect_cancel_needed = True
    c._on_network_success()                       # 无运行中的循环
    assert len(seen["cancelled"]) == 3, "同步路径被改成了延迟撤单＝撤单时序发生变化"
    assert threading.get_ident() in seen["idents"], "同步调用方也被挪进线程池了"


# --------------------------------------------------------------------------
# 保护语义不得改变（这几条改前也必须绿）
# --------------------------------------------------------------------------
def test_only_own_prefixed_orders_are_cancelled():
    c, seen = _client(_orders(2))
    c._disconnect_cancel_needed = True
    c._on_network_success()
    assert [o[1] for o in seen["cancelled"]] == ["7000000000000", "7000000000001"]


def test_algo_conditional_orders_never_touched():
    c, seen = _client(_orders(2))
    c._disconnect_cancel_needed = True
    c._on_network_success()
    assert seen["algo_calls"] == [], "断连撤单动了 TP/SL 条件单＝破坏持仓保护体系"


def test_nothing_happens_when_cancel_not_needed():
    c, seen = _client(_orders(3))
    c._disconnect_cancel_needed = False
    c._on_network_success()
    assert seen["cancelled"] == [] and seen["idents"] == []


def test_in_flight_fan_out_does_not_drop_the_next_request():
    """一波扇出还在途时又恢复一次：旧写法先清 `_disconnect_cancel_needed` 再让扇出早退＝保护被丢。"""
    c, _seen = _client(_orders(1))
    c._disconnect_cancel_needed = True
    c._disconnect_cancel_in_progress = True
    c._on_network_success()
    assert c._disconnect_cancel_needed is True, (
        "#441-b 回归：在途撤单期间到达的第二次恢复被静默吞掉，这批挂单再也没人撤")


# --------------------------------------------------------------------------
# 结构性锁定：异步入口确实被 await，同步入口绝不被 await
# --------------------------------------------------------------------------
def _fn(tree: ast.Module, name: str) -> Optional[ast.AST]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _success_calls(fn: ast.AST) -> list:
    out = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("_on_network_success", "_on_network_success_async"):
            parent_await = None
            for cand in ast.walk(fn):
                if isinstance(cand, ast.Await) and cand.value is node:
                    parent_await = cand
            out.append((node.func.attr, node.lineno, parent_await is not None))
    return out


def test_async_request_path_awaits_the_offloading_entry():
    tree = ast.parse((_REPO / "core/okx_client.py").read_text(encoding="utf-8-sig"))
    fn = _fn(tree, "_async_make_request_inner")
    assert fn is not None, "_async_make_request_inner 不在了＝站点表已过期"
    calls = _success_calls(fn)
    assert calls, "异步请求路径不再走恢复入口，请先同步本表"
    sync_left = [(n, ln) for n, ln, awaited in calls if not awaited or n == "_on_network_success"]
    assert not sync_left, (
        f"#441 回归：`_async_make_request_inner` 第 {[l for _, l in sync_left]} 行仍在循环线程上"
        f"直接调恢复入口（N+1 次同步撤单会冻住心跳）")


def test_sync_request_path_is_not_awaited():
    tree = ast.parse((_REPO / "core/okx_client.py").read_text(encoding="utf-8-sig"))
    fn = _fn(tree, "_make_request")
    assert fn is not None
    assert isinstance(fn, ast.FunctionDef), "_make_request 被改成 async＝所有同步调用方全部报错"
    for name, lineno, awaited in _success_calls(fn):
        assert name == "_on_network_success" and not awaited, (
            f"第 {lineno} 行：同步请求路径被接成了异步入口（无运行中的循环会抛 no running event loop）")
