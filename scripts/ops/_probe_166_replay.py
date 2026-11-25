"""#166 生产形态回放（只读，临时探针，不提交）：用今天的真实豁免表 + 真实持仓簿跑 close_all 判定。

不触碰 data/ 写路径：只读 json，executor/okx_client 全部用假对象，_register_task 不建真任务。
"""
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from loguru import logger

import kernel.manual_override_scope as mos
from orchestration.scheduler._task_infra import TaskInfraMixin

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

rows = []
logger.remove()
logger.add(sys.stdout, level="DEBUG", format="{time:HH:mm:ss} {level} | {message}")
logger.add(rows.append, level="DEBUG", format="{level} {message}")

# 1) 真实豁免表 -> 真实发布路径（与 _reconciliation.get_manual_override_symbols 同口径）
wl = json.load(io.open(os.path.join(ROOT, "data", "manual_override_positions.json"), encoding="utf-8"))
symbols = set()
for key, val in (wl.items() if isinstance(wl, dict) else []):
    sym = val.get("symbol") if isinstance(val, dict) else None
    sym = sym or (key or "").split(":")[0]
    if sym:
        symbols.add(sym)
mos.set_protected_symbols(sorted(symbols))
print(f"豁免表条目 {len(wl)} 个 key -> {len(symbols)} 个 symbol")

# 2) 真实持仓簿 -> 交易所侧形状
state = json.load(io.open(os.path.join(ROOT, "data", "position_state.json"), encoding="utf-8"))
live = []
for key, pos in (state.get("positions") or {}).items():
    qty = float(pos.get("quantity") or 0)
    if qty <= 0:
        continue
    live.append({
        "instId": pos.get("symbol") or key.split(":")[0],
        "pos": qty,
        "posSide": key.split(":")[-1],
        "markPx": str(pos.get("mark_price") or 0),
    })
print(f"position_state 活跃持仓 {len(live)} 笔: " + ", ".join(f"{p['instId']} {p['posSide']} {p['pos']}" for p in live))


class _Pos:
    def __init__(self, raw):
        self.symbol = raw["instId"]
        self.quantity = float(raw["pos"])
        self.side = "short" if raw["posSide"] == "short" or self.quantity < 0 else "long"
        self.mark_price = float(raw.get("markPx") or 0) or 1.0
        self.leverage = 3


class _Client:
    def get_positions(self):
        return live

    def _parse_position(self, raw):
        return _Pos(raw)

    def contracts_to_coins(self, _s, qty):
        return qty


class _Executor:
    def __init__(self):
        self.signals = []

    async def handle_signal(self, sig):
        self.signals.append(sig)


import asyncio


async def _main():
    sch = object.__new__(TaskInfraMixin)
    sch.okx_client = _Client()
    sch.order_executor = _Executor()
    sch._tasks = {}
    print("\n--- 场景 A：L5 断网 300s 触发（有事件循环，模拟 11-10 13:46:49 那条线程）---")
    sch._emergency_close_all("网络断开 305秒")
    for t in list(sch._tasks.values()):
        await t
    print(f"实际派发平仓单 {len(sch.order_executor.signals)} 笔: "
          + ", ".join(f"{s['symbol']} {s['direction']} {s['quantity']}" for s in sch.order_executor.signals))

    print("\n--- 场景 B：假如豁免表为空（回到修复前语义，证明门禁是唯一起作用的部件）---")
    mos.set_protected_symbols(())
    mos._notice_ts.clear()
    sch2 = object.__new__(TaskInfraMixin)
    sch2.okx_client = _Client()
    sch2.order_executor = _Executor()
    sch2._tasks = {}
    sch2._emergency_close_all("网络断开 305秒")
    for t in list(sch2._tasks.values()):
        await t
    print(f"实际派发平仓单 {len(sch2.order_executor.signals)} 笔: "
          + ", ".join(f"{s['symbol']} {s['direction']} {s['quantity']}" for s in sch2.order_executor.signals))

    print("\n--- 场景 C：无事件循环的线程（11-10 13:46:49.427 那条 risk_gate 同步线程）---")
    mos.set_protected_symbols(sorted(symbols))
    import threading
    sch3 = object.__new__(TaskInfraMixin)
    sch3.okx_client = _Client()
    sch3.order_executor = _Executor()
    sch3._tasks = {}
    threading.Thread(target=lambda: sch3._emergency_close_all("网络断开 306秒")).start()
    await asyncio.sleep(0.3)
    print(f"实际派发平仓单 {len(sch3.order_executor.signals)} 笔")

    print("\n=== 回执原文 ===")
    for r in rows:
        if "receipt" in r or "NOT dispatched" in r or "manual-override-scope" in r:
            print("   " + r.strip()[:220])


asyncio.run(_main())
print("\n（本脚本只读 data/，未创建任何文件：临时目录未使用，cwd=" + os.getcwd() + "）")
