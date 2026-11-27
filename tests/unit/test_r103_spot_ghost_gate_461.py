"""#461／#459 改前必红：现货平仓腿的「有没有仓」不能只问衍生品端点。

实盘 2026-11-27 取证（原件 `docs/ops/_r102b_load_and_window.txt` §4，入库 `5ae7b4b`）：
  `P10 ghost position skip: ETH-USDT …` 全天 118 条（ETH-USDT 115，首现 00:06:47，
  r102 装载窗 13:44:32 之后仍 9 条），`data/orders.db` 今日 ETH-USDT sell `rejected`
  115 条且 `exchange_order_id` 全 NULL＝交易所从未受理；同一时刻交易所
  `/api/v5/account/balance` 给 **ETH cashBal=0.0276424548**（≈48.1 USDT 真金），
  而 `/api/v5/account/positions` 只回 2 行且全是 `-SWAP`。

根因＝`_check_close_ghost_position` 用 `get_positions_checked`（只打衍生品端点）当唯一凭证，
于是**任何**现货交易对天然「无持仓」；止盈（`spot_grid_strategy.py:1090`）与软件止损
（`:1098`）共用同一条 close ⇒ 引擎活着也出不去。修法＝现货腿改问现金余额
（`kernel/spot_holdings.fetch_spot_holdings`，与 `_ghost_cleanup.py:94` 同一把尺），
读不到＝无法核验 ⇒ **保持原 skip 且不清本地账**；SWAP 腿判据一字不动。

同批 #459＝清理调用写的是 `sqlite_storage.delete_open_record(symbol, pos_side)`，
而 `data/sqlite_storage.py` 没有这个方法（真实 API 是 `:609 close_open_record(symbol,
strategy_name=None, exit_reason='ghost_close')`，且第二位会把 pos_side 绑进 strategy_name）
⇒ 今日 123/123 次清理全部抛异常，并被 `except Exception` 降级成 DEBUG、异常类型丢失
（判词只有 `: <str(e)>`，日志里 `AttributeError` 一词 0 次）。
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from execution.order_executor._executor import OrderExecutor

SYMBOL = "ETH-USDT"
SWAP = "SUI-USDT-SWAP"
QTY = 0.027642


class _Storage:
    """只记账，不碰磁盘：记录清理调用落到哪个方法、哪些参数。"""

    def __init__(self):
        self.calls = []

    def close_open_record(self, symbol, strategy_name=None, exit_reason="ghost_close"):
        self.calls.append(("close_open_record", symbol, strategy_name, exit_reason))
        return True

    def __getattr__(self, name):
        # 真实 SQLiteStorage 没有 delete_open_record；这里让误用立刻显形而不是静默 AttributeError
        raise AssertionError(f"sqlite_storage.{name} 不存在（真实 API 是 close_open_record）")


class _Client:
    """只实现 `fetch_spot_holdings` 用到的那一个方法，其余一律不给。"""

    def __init__(self, cash_eth="0.0276424548", fail=False):
        self._cash = cash_eth
        self._fail = fail
        self.thread = None

    def get_account_info(self):
        self.thread = threading.get_ident()
        if self._fail:
            raise RuntimeError("HTTPConnectionPool: read timeout")
        return {"details": [{"ccy": "ETH", "cashBal": self._cash, "availBal": self._cash}]}


class _Fake:
    """把 `_check_close_ghost_position` 需要的最小鸭子面拼出来（不构造真执行器）。"""

    def __init__(self, positions, cash_eth="0.0276424548", balance_fail=False):
        self.okx_client = _Client(cash_eth, balance_fail)
        self.sqlite_storage = _Storage()
        self._stats_lock = threading.Lock()
        self._execution_stats = {}
        self._positions = positions
        self.rejected = []
        self.query_thread = None

    def _get_positions_checked(self):
        self.query_thread = threading.get_ident()
        return self._positions

    async def _reject_order_async(self, order_id, order_data, status="failed"):
        self.rejected.append((order_id, status))


# 现货尺与清账本身（#461／#459 的新方法）用真件，不 mock：它们唯一的依赖就是
# okx_client.get_account_info 与 sqlite_storage。改前那一版没有这些方法，此时鸭子面保持缺位，
# 让断言落在「门有没有放行／账清没清掉」而不是导入炸。
for _name in ("spot_leg_holding", "close_ghost_open_record"):
    if hasattr(OrderExecutor, _name):
        setattr(_Fake, _name, getattr(OrderExecutor, _name))


def _run(fake, symbol=SYMBOL, pos_side="", side="sell", signal_type="spot_grid_take_profit"):
    async def main():
        loop_thread = threading.get_ident()
        rejected, _ps, _sd = await OrderExecutor._check_close_ghost_position(
            fake, {}, symbol, pos_side, side, "spot_grid", signal_type, "o-1"
        )
        return loop_thread, rejected

    return asyncio.run(main())


# 衍生品端点的真实形状：里面永远没有现货行（交易所实测＝只回 SWAP 两行）
_DERIV_ONLY = [{"instId": "XRP-USDT-SWAP", "pos": "-0.32", "posSide": "net"}]


def test_spot_close_with_real_cash_balance_is_not_a_ghost():
    """#461 判据：衍生品端点看不见现货，但现金余额看得见 ⇒ 不得 skip、不得拒单。"""
    fake = _Fake(_DERIV_ONLY)
    _loop, rejected = _run(fake)
    assert fake.query_thread is not None, "持仓查询没发生，测试失去判别力"
    assert rejected is False, (
        "现货持币 0.0276424548 ETH 仍被 ghost 门挡死＝实盘今日 115 笔 51169 式本地拒单的机制")
    assert fake._execution_stats.get("ghost_close_skipped", 0) == 0
    assert fake.rejected == []


def test_spot_cash_balance_query_runs_off_the_event_loop():
    """#140 纪律：新加的余额查询不得压在事件循环线程上（判 ident，不判耗时）。"""
    fake = _Fake(_DERIV_ONLY)
    loop_thread, _rejected = _run(fake)
    assert fake.okx_client.thread is not None, "余额根本没被查＝判据没被走到"
    assert fake.okx_client.thread != loop_thread, (
        f"现货余额 REST 跑在事件循环线程上（ident={fake.okx_client.thread}）")


def test_zero_cash_balance_is_still_a_ghost():
    """余额确实是 0 ＝真幻影：判据不得被放宽成「现货一律放行」。"""
    fake = _Fake(_DERIV_ONLY, cash_eth="0")
    _loop, rejected = _run(fake)
    assert rejected is True, "现金余额为 0 时 ghost 门必须照旧拦"
    assert fake._execution_stats["ghost_close_skipped"] == 1


def test_balance_query_failure_keeps_skip_and_touches_nothing():
    """读不到余额＝无法核验 ⇒ fail-closed 保持 skip，且**不清**本地账。"""
    fake = _Fake(_DERIV_ONLY, balance_fail=True)
    _loop, rejected = _run(fake)
    assert rejected is True, "余额查询失败必须保持原 skip 语义（不得放行平仓单）"
    assert fake.sqlite_storage.calls == [], "无法核验时不得关闭 open 记录"


def test_genuine_ghost_cleanup_uses_the_real_storage_api():
    """#459：真幻影必须把 open 记录关掉，且调用的是存在的 `close_open_record`。"""
    fake = _Fake(_DERIV_ONLY, cash_eth="0")
    _loop, rejected = _run(fake)
    assert rejected is True
    assert fake.sqlite_storage.calls == [(
        "close_open_record", SYMBOL, None, "ghost_close")], (
        f"清理调用没有正确落到 close_open_record：{fake.sqlite_storage.calls}")


def test_swap_leg_judgment_does_not_consult_spot_balance():
    """SWAP 腿判据一字不动：衍生品符号不得多打一次余额 REST。"""
    fake = _Fake(_DERIV_ONLY)
    _loop, rejected = _run(fake, symbol=SWAP, pos_side="long", side="sell")
    assert rejected is True, "swap 腿无持仓时 ghost 门必须照旧拦"
    assert fake.okx_client.thread is None, "swap 腿不该走现货余额尺"


def test_stop_loss_exemption_is_unchanged():
    """SL 豁免语义保持不变（原本就放行 reduce-only）。"""
    fake = _Fake(_DERIV_ONLY, cash_eth="0")
    _loop, rejected = _run(fake, pos_side="long", signal_type="stop_loss")
    assert rejected is False
    assert fake.sqlite_storage.calls == []


def test_positions_failure_path_is_unchanged():
    """持仓查询整体失败（None）时的既有分支不受影响。"""
    fake = _Fake(None)
    _loop, rejected = _run(fake, pos_side="long")
    assert rejected is False, "已知 pos_side 时原本就放行 reduce-only"
    _loop, rejected = _run(fake, pos_side="")
    assert rejected is True, "pos_side 未知时原本就拒单"


def test_executor_no_longer_calls_the_nonexistent_method():
    """源码门禁（按 AST，不看注释）：`delete_open_record` 这个不存在的方法不许再被调用。"""
    import ast

    path = Path(__file__).resolve().parents[2] / "execution" / "order_executor" / "_executor.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits = sorted({n.lineno for n in ast.walk(tree)
                   if isinstance(n, ast.Attribute) and n.attr == "delete_open_record"})
    assert not hits, (
        f"_executor.py:{hits} 仍在调 SQLiteStorage 没有的方法；"
        "真实 API 是 close_open_record(symbol, strategy_name=None, exit_reason='ghost_close')")
