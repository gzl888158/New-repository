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
所以异步侧靠 `to_thread` 换线程，而不是靠换一个方法名。

**只有一个接缝名（第 99 轮改前红证换来的结论）**：异步侧写
`await asyncio.to_thread(self._on_network_success)`，与 `_on_network_failure`（同步／异步两侧
同名调用）同形，**不再**另立 `_on_network_success_async`。第一次交付正是另立了名字，代价当场兑现：
`tests/unit/test_okx_client_proxy_fallback.py:171` 的夹具用 `object.__new__(OKXClient)` ＋
`c._on_network_success = MagicMock()` 把「网络恢复」钉成**一个**可观察接缝，新名字绕开了桩、
走到真方法、去读夹具根本没设的 `_consecutive_net_fail` ⇒ AttributeError 被宽 `except` 吞成 `None`，
背书回归 2 failed（红证 docs/ops/_r99b_red_stub_seam.txt）。一个事件两个入口＝接缝分裂，
按名字打桩的测试只覆盖其中一个 ⇒ 本文件末尾把「不得再长出第二个入口名」也钉住。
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
        await asyncio.to_thread(c._on_network_success)   # 与 `_async_make_request_inner` 的写法同形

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
        await asyncio.gather(asyncio.to_thread(c._on_network_success), ticker())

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


def _to_thread_subtrees(fn: ast.AST) -> set:
    off = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "to_thread":
            off.update(id(sub) for sub in ast.walk(node))
    return off


def _success_sites(fn: ast.AST) -> list:
    """每个 `_on_network_success` 引用点 → (行号, 就地调用, 被 await, 被 to_thread 包住)。"""
    parents = {}
    for node in ast.walk(fn):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    off = _to_thread_subtrees(fn)
    sites = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and node.attr == "_on_network_success":
            call = parents.get(node)
            invoked = isinstance(call, ast.Call) and call.func is node
            awaited = invoked and isinstance(parents.get(call), ast.Await)
            sites.append({"line": node.lineno, "invoked": invoked,
                          "awaited": awaited, "offloaded": id(node) in off})
    return sites


def test_async_request_path_offloads_the_recovery_seam():
    tree = ast.parse((_REPO / "core/okx_client.py").read_text(encoding="utf-8-sig"))
    fn = _fn(tree, "_async_make_request_inner")
    assert fn is not None, "_async_make_request_inner 不在了＝站点表已过期"
    sites = _success_sites(fn)
    assert len(sites) >= 3, (
        f"异步请求路径只剩 {len(sites)} 个恢复接缝引用（改前三处：代理成功／直连 GET／直连 POST）"
        "＝站点表需同步更新，门禁不得静默空跑")
    on_loop = [s["line"] for s in sites if not s["offloaded"] or s["invoked"]]
    assert not on_loop, (
        f"#441 回归：`_async_make_request_inner` 第 {on_loop} 行仍在事件循环线程上直接跑恢复入口"
        f"（N+1 次同步撤单会冻住心跳与止损）")


def test_sync_request_path_stays_inline():
    tree = ast.parse((_REPO / "core/okx_client.py").read_text(encoding="utf-8-sig"))
    fn = _fn(tree, "_make_request")
    assert fn is not None
    assert isinstance(fn, ast.FunctionDef), "_make_request 被改成 async＝所有同步调用方全部报错"
    sites = _success_sites(fn)
    assert sites, "同步请求路径不再走恢复入口＝站点表已过期"
    for s in sites:
        assert s["invoked"] and not s["awaited"] and not s["offloaded"], (
            f"第 {s['line']} 行：同步请求路径的恢复入口被挪走了——`_make_request` 常跑在执行器线程里，"
            f"那里没有运行中的事件循环，改异步＝`no running event loop`（#166 同类现场）")


def test_the_recovery_seam_has_exactly_one_name():
    """第 99 轮 2 failed 的根因锁定：一个事件只允许一个入口名。

    按名字打桩的夹具（`test_okx_client_proxy_fallback.py:171`）只能覆盖它认识的那个名字；
    多长一个 `_on_network_success_async`，异步路径就从桩底下溜过去跑真方法。
    """
    tree = ast.parse((_REPO / "core/okx_client.py").read_text(encoding="utf-8-sig"))
    names = sorted({n.name for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and "_on_network_success" in n.name})
    assert names == ["_on_network_success"], (
        f"网络恢复出现了第 2 个入口名 {names}＝接缝分裂，按名字打桩的测试只覆盖其中一个；"
        f"异步侧请写 `await asyncio.to_thread(self._on_network_success)`")

