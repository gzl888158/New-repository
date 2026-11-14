"""现货余额查询必须在事件循环之外执行——实盘抓到的 loop 阻塞点。

生产证据（2026-11-14 13:36:40，kernel.loop_lag_monitor 首次上线即抓到的栈）：
    --- thread MainThread#42736 ---
        strategies/spot_grid_strategy.py:894 in _get_current_holdings
        core/okx_client.py:1958 in get_spot_balance
        ... requests/adapters.py:486 in send → urllib3 → http.client._read_status → ssl.read
主线程（即事件循环所在线程）正卡在一次同步 requests HTTP 读上，同一时刻下单/巡检/闸门协程
全部冻结。spot_martingale_strategy 里同类查询（1010/1043 行）早已用 asyncio.to_thread 下放到
线程池，唯独这两个 helper 是漏网的同步调用。本组用例锁死口径：helper 必须是协程函数，且
真正执行 HTTP 的那一行必须跑在非 loop 线程里。
"""
import asyncio
import inspect
import threading
from unittest.mock import MagicMock

import pytest

from strategies.spot_grid_strategy import SpotGridStrategy
from strategies.spot_martingale_strategy import SpotMartingaleStrategy


def _blocking_client(record):
    """伪造会在 HTTP 上阻塞的客户端，顺带记录它被调用时所在的线程。"""
    def get_spot_balance(currency):
        record.append(threading.get_ident())
        try:
            asyncio.get_running_loop()
            record.append("ON_LOOP")
        except RuntimeError:
            record.append("OFF_LOOP")
        return {"available": "1.5", "total": "1.5"}

    client = MagicMock()
    client.get_spot_balance = get_spot_balance
    return client


def _host(cls):
    host = object.__new__(cls)
    record = []
    host.okx_client = _blocking_client(record)
    return host, record


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [SpotGridStrategy, SpotMartingaleStrategy])
async def test_holdings_helper_is_a_coroutine_function(cls):
    host, _ = _host(cls)
    assert inspect.iscoroutinefunction(host._get_current_holdings), \
        f"{cls.__name__}._get_current_holdings 仍是同步函数，调用它会把事件循环卡住"
    assert inspect.iscoroutinefunction(host._get_available_usdt_balance), \
        f"{cls.__name__}._get_available_usdt_balance 仍是同步函数，调用它会把事件循环卡住"


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [SpotGridStrategy, SpotMartingaleStrategy])
async def test_spot_queries_run_off_the_event_loop(cls):
    host, record = _host(cls)
    loop_thread = threading.get_ident()

    assert await host._get_available_usdt_balance() == 1.5
    assert await host._get_current_holdings("BTC-USDT") == 1.5

    assert record[1] == record[3] == "OFF_LOOP", \
        "同步 REST 落在了事件循环线程上，会把下单/巡检/闸门协程一起卡住"
    assert record[0] != loop_thread and record[2] != loop_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [SpotGridStrategy, SpotMartingaleStrategy])
async def test_spot_query_failure_is_still_swallowed_off_loop(cls):
    """下放到线程池后，异常路径的兜底语义不能变（原先返回 0，绝不向上抛）。"""
    host = object.__new__(cls)

    def boom(currency):
        raise RuntimeError("network down")

    client = MagicMock()
    client.get_spot_balance = boom
    host.okx_client = client

    assert await host._get_available_usdt_balance() == 0
    assert await host._get_current_holdings("BTC-USDT") in (0, None)
