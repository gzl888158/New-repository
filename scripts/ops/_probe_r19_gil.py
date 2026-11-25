"""第十九轮只读基准：#60 恢复前提实测——GIL 下 to_thread 到底能不能救事件循环。

config.yaml:1473-1474 断言「纯 Python CPU 密集，线程受 GIL 制约无效；批次边界插
asyncio.sleep(0) 也无效」。前半句在理论上过强：CPython 每 sys.getswitchinterval()
（默认 5ms）让出 GIL，线程应能拿到时间片。本工具用实测检验，不靠断言。

四种执行方式跑同一批回测，同时用心跳协程量事件循环滞后：
  sync          直接在协程里顺序跑（＝现状病灶）
  thread_batch  整批塞进一个 to_thread（批内顺序，批间让出）
  thread_each   每次回测各自 to_thread，顺序 await（每次之间让出）
  process       ProcessPoolExecutor（独立 GIL，真并行）

不发 REST、不读 data/、不写 data/、不写 trading.db、不下单不撤单。
合成 K 线（ seeded ）， BelowNormal 优先级。草稿，永不提交。
"""
from __future__ import annotations

import asyncio
import math
import os
import random
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from loguru import logger                                   # noqa: E402
logger.remove()
logger.add(sys.stderr, level="WARNING")                     # 千次回测的 INFO 会淹没测量输出

BARS = 720          # 30 天 × 1H，对齐生产 parameter_optimization.backtest_days/bar
N_EVALS = 1000      # 生产量级（config.yaml:1466「上千次回测」）。40 次仅 0.3s，欠功率。


def _lower_priority() -> str:
    try:
        import psutil
        p = psutil.Process()
        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        return f"BelowNormal(pid={p.pid})"
    except Exception as e:
        return f"优先级未降（{type(e).__name__}）——结果仅供参考"


def make_candles(n: int = BARS):
    """合成 K 线：正弦+噪声制造真实均线交叉，避免零交易把热循环跑便宜了。"""
    rng = random.Random(20261118)
    t0 = datetime(2026, 10, 19, tzinfo=timezone.utc)
    out = []
    px = 1800.0
    for i in range(n):
        drift = 60.0 * math.sin(i / 37.0) + 18.0 * math.sin(i / 11.0)
        px = 1800.0 + drift + rng.uniform(-9.0, 9.0)
        o = px + rng.uniform(-3.0, 3.0)
        c = px + rng.uniform(-3.0, 3.0)
        h = max(o, c) + rng.uniform(0.5, 7.0)
        lo = min(o, c) - rng.uniform(0.5, 7.0)
        out.append({"timestamp": t0 + timedelta(hours=i),
                    "open": o, "high": h, "low": lo, "close": c,
                    "volume": rng.uniform(100, 900)})
    return out


CANDLES = make_candles()


def batch(n: int = N_EVALS) -> float:
    """顺序跑 n 次回测，返回最后一个 sharpe（模块级，供进程池 pickle）。"""
    from backtest.backtest_engine import BacktestEngine
    eng = BacktestEngine({})
    last = 0.0
    for k in range(n):
        fast = 3 + (k % 9)
        slow = 15 + (k % 13)
        res = eng.run_with_candles(CANDLES, "ETH-USDT-SWAP", "trend",
                                   initial_capital=100.0, leverage=6,
                                   fast_period=fast, slow_period=slow)
        s = res.summary()
        last = float(s.get("sharpe_ratio", 0.0) or 0.0)
    return last


def one(k: int) -> float:
    from backtest.backtest_engine import BacktestEngine
    eng = BacktestEngine({})
    res = eng.run_with_candles(CANDLES, "ETH-USDT-SWAP", "trend",
                               initial_capital=100.0, leverage=6,
                               fast_period=3 + (k % 9), slow_period=15 + (k % 13))
    return float(res.summary().get("sharpe_ratio", 0.0) or 0.0)


async def heartbeat(stop: asyncio.Event, lags: list):
    """50Hz 心跳：量 sleep(0.02) 的实际耗时超出量＝事件循环被饿的程度。"""
    while not stop.is_set():
        t0 = time.perf_counter()
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.02)
        except asyncio.TimeoutError:
            pass
        lags.append(max(0.0, time.perf_counter() - t0 - 0.02))


def stats(lags: list) -> dict:
    if not lags:
        return {"n": 0}
    s = sorted(lags)
    return {"n": len(s), "max_ms": s[-1] * 1000,
            "mean_ms": statistics.mean(s) * 1000,
            "p95_ms": s[min(len(s) - 1, int(len(s) * 0.95))] * 1000,
            "over_500ms": sum(1 for x in s if x >= 0.5),
            "over_2s": sum(1 for x in s if x >= 2.0)}


async def run_mode(name: str, work) -> dict:
    stop = asyncio.Event()
    lags: list = []
    hb = asyncio.create_task(heartbeat(stop, lags))
    await asyncio.sleep(0.3)          # 让心跳先建立基线
    base = list(lags)
    lags.clear()
    t0 = time.perf_counter()
    err = ""
    try:
        await work()
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    wall = time.perf_counter() - t0
    stop.set()
    await hb
    st = stats(lags)
    st.update({"mode": name, "wall_s": round(wall, 3), "error": err,
               "baseline_max_ms": round(max(base) * 1000, 3) if base else 0.0})
    return st


async def main() -> int:
    print("=== #60 恢复前提实测：GIL 下四种执行方式的事件循环滞后 ===")
    print("优先级:", _lower_priority())
    print(f"switchinterval={sys.getswitchinterval()*1000:.1f}ms  bars={BARS}  n_evals={N_EVALS}")
    print(f"CPU 核数={os.cpu_count()}")

    # 预热：首次 import 会拉 numpy/yaml/strategies 全链，把它算进「单次回测」是假数据
    t0 = time.perf_counter()
    one(0)
    import_cost = time.perf_counter() - t0
    t0 = time.perf_counter()
    for k in range(20):
        one(k)
    per_eval = (time.perf_counter() - t0) / 20
    print(f"首次 import 成本={import_cost:.4f}s（不计入回测）")
    print(f"真实单次回测={per_eval*1000:.2f}ms ⇒ 每模式 {N_EVALS} 次约 {per_eval*N_EVALS:.1f}s")

    rows = []

    async def w_sync():
        batch()
    rows.append(await run_mode("sync(现状病灶)", w_sync))

    async def w_thread_batch():
        await asyncio.to_thread(batch)
    rows.append(await run_mode("thread_batch", w_thread_batch))

    async def w_thread_each():
        for k in range(N_EVALS):
            await asyncio.to_thread(one, k)
    rows.append(await run_mode("thread_each", w_thread_each))

    async def w_process():
        loop = asyncio.get_running_loop()
        with ProcessPoolExecutor(max_workers=1) as ex:
            await loop.run_in_executor(ex, batch, N_EVALS)
    rows.append(await run_mode("process(独立GIL)", w_process))

    print("\n%-20s %9s %10s %10s %10s %8s %7s %s" % (
        "模式", "wall_s", "max_ms", "mean_ms", "p95_ms", ">=500ms", ">=2s", "error"))
    for r in rows:
        print("%-20s %9.3f %10.2f %10.2f %10.2f %8d %7d %s" % (
            r["mode"], r["wall_s"], r.get("max_ms", 0), r.get("mean_ms", 0),
            r.get("p95_ms", 0), r.get("over_500ms", 0), r.get("over_2s", 0), r["error"]))
        print("    心跳样本 n=%d  空载基线 max=%.3fms" % (r.get("n", 0), r["baseline_max_ms"]))

    print("\n判读：max_ms 是事件循环单次被饿的最长时间。sync 若达秒级＝复现病灶；")
    print("      thread_* 若降到几十 ms＝GIL 时间片有效，配置注释「线程无效」被证伪；")
    print("      thread_* 若仍秒级＝注释成立，必须独立进程。process 为对照上界。")
    print("cleanup=ok (合成K线，未发REST，未读/写 data/，未写 trading.db，未动单)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))