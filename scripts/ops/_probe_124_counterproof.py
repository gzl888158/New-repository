"""#124 反证：HEAD 版与当前版的提交出口（`OrderExecutor._prelude`）在同一个场景里对跑。

场景取自 2026-11-17 17:20 实盘：MMT-USDT-SWAP 已登记手动开单白名单，
17:20:42.565 出队的 risk_l3 减仓单仍在 17:20:52.775 提交成交（261 张→235 张）。
旧出口不问归属 → 单照发；新出口把单丢弃并记 cancelled/rejected。
只把 HEAD 的函数体取到临时命名空间执行，不改动仓库文件；本脚本自身也不提交。
"""
import ast
import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
from typing import Any, Dict

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

import kernel.manual_override_scope as mos  # noqa: E402
from execution.order_executor._executor import OrderExecutor  # noqa: E402
from execution.order_lifecycle_manager import OrderPhase, OrderStatus  # noqa: E402
from loguru import logger  # noqa: E402

MANUAL = "MMT-USDT-SWAP"


def _head_prelude():
    """从 git HEAD 取 `_prelude` 函数体，注入到当前命名空间（只依赖 self 与已导入符号）。"""
    src = subprocess.run(["git", "show", "HEAD:execution/order_executor/_executor.py"],
                         cwd=REPO, capture_output=True, check=True).stdout.decode("utf-8")
    tree = ast.parse(src)
    seg = None
    for cls in ast.walk(tree):
        if isinstance(cls, ast.ClassDef) and cls.name == "OrderExecutor":
            for node in cls.body:
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "_prelude":
                    seg = ast.get_source_segment(src, node)
    if not seg:
        raise SystemExit("HEAD 里找不到 OrderExecutor._prelude，反证无法进行")
    ns = {"asyncio": asyncio, "logger": logger, "OrderStatus": OrderStatus, "OrderPhase": OrderPhase,
          "Dict": Dict, "Any": Any}
    exec(compile(textwrap.dedent(seg), "<head>", "exec"), ns)
    return ns["_prelude"]


class _Bucket:
    async def acquire(self):
        return True


class _Lifecycle:
    def __init__(self):
        self.statuses = []

    async def create_order(self, _od):
        return True

    async def update_status(self, _id, status, _phase=None):
        self.statuses.append(status)


class _Queue:
    def __init__(self):
        self.statuses = []

    async def update_order_status(self, _id, status):
        self.statuses.append(status)

    async def increment_order_attempts(self, *_a, **_k):
        return 1

    async def get_order(self, *_a, **_k):
        return None


class _Host:
    """只提供 `_prelude` 在归属判据之前需要的协作者；place_order 记一次即视为「单子发出去了」。"""

    def __init__(self):
        self._token_bucket = _Bucket()
        self._lifecycle_manager = _Lifecycle()
        self._order_queue = _Queue()
        self.rejected = []
        self.submitted = []

    def _persist_order_init(self, _od):
        return None

    def _persist_order_rejected(self, od):
        self.rejected.append(od.get("strategy_name", ""))

    def _is_symbol_blocked(self, _symbol, _strategy):
        return False

    async def _cap_close_qty_to_exchange(self, _symbol, _pos_side, qty):
        return qty

    async def _circuit_breaker_is_open(self):
        return True


def _signal():
    return {
        "signal_type": "reduce_position", "symbol": MANUAL, "direction": "sell", "pos_side": "long",
        "reduce_only": True, "reduce_ratio": 0.5, "price": 0.1136, "quantity": 26.0, "leverage": 10,
        "strategy_name": "risk_l3", "reason": "距强平9.00%，减仓50%", "order_id": "ORD00000003",
        "leverage_ratio": 1.0, "trade_mode": "cross", "timestamp": "2026-11-17T17:20:42",
    }


async def _run(prelude):
    mos.set_protected_symbols(())
    mos._notice_ts.clear()
    host = _Host()
    mos.set_protected_symbols({MANUAL})  # 17:20:42.460 白名单登记完成
    try:
        fields = await prelude(host, _signal())
    except Exception as e:  # HEAD 版会继续往下跑校验链，这里只关心有没有被归属判据丢弃
        print(f"  （旧出口在归属之后的环节退出: {type(e).__name__}: {e}）")
        fields = "RAISED"
    dropped = host.rejected == ["risk_l3"]
    return dropped, fields is None or fields == "RAISED"


def main():
    head = _head_prelude()
    head_dropped, _ = asyncio.run(_run(head))
    cur_dropped, _ = asyncio.run(_run(OrderExecutor._prelude))
    print(f"HEAD(提交出口不问归属): 已登记白名单仍被丢弃 = {head_dropped}（丢弃=False 即单子会继续走向 place_order）")
    print(f"当前(提交出口重问归属): 被丢弃 = {cur_dropped}")
    ok = (not head_dropped) and cur_dropped
    print("结论:", "COUNTER-PROOF OK" if ok else "反证不成立，修复未被这条场景证明")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
