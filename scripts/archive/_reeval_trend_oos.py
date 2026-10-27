"""trend 策略样本外信号重放（#9 sandbox 重评）。

背景：trend 实盘 +3.97U 全部来自 2026-08（106 笔中 8-21 单日 36 笔 +5.12），
样本仅 7 个交易日/1 个趋势日，无法证明 edge 稳定。本脚本直接重放**生产
TrendStrategy._detect_trend**（非简化模型），在真实 OKX 15m/1H/4H K 线上
逐时点产出信号，测量信号后 4h/16h/48h 的 forward return：
  - IN  窗口 2026-08-15~08-31：实盘已交易窗口，校准重放保真度
  - OOS 窗口 2026-09-01~10-11：禁用后纯样本外，回答 edge 是否仍在
成本两档：taker 往返 0.10%、maker 往返 0.04%（#3 post-only 改造后口径）。

用法: .venv\\Scripts\\python.exe scripts\\_reeval_trend_oos.py
"""
import asyncio
import os
import pickle
import sys
import tempfile
from datetime import datetime

import numpy as np
import yaml

try:
    from loguru import logger as _logger
    _logger.remove()  # 重放时静默 _detect_trend 的海量 DEBUG 日志
except Exception:
    pass

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from backtest.backtest_engine import BacktestEngine
from strategies.trend_strategy import TrendStrategy

SYMBOLS = ["DOGE-USDT-SWAP", "SOL-USDT-SWAP", "SUI-USDT-SWAP",
           "NEAR-USDT-SWAP", "LINK-USDT-SWAP"]  # 覆盖 8 月 87/106 笔实盘
PERIODS = ["15m", "1H", "4H"]
DAYS = 75
STEP = 4            # 15m × 4 = 1h 采样步长（趋势均持16h，不会漏信号）
COOLDOWN = 16       # 同标的同方向 16 根 15m(4h) 内去重
HORIZONS = {"4h": 16, "16h": 64, "48h": 192}
COST_TAKER = 0.0010   # taker 往返 0.05%×2
COST_MAKER = 0.0004   # maker 往返 0.02%×2
CACHE_DIR = os.path.join(tempfile.gettempdir(), "okx_reeval_cache")

IN_START = datetime(2026, 8, 15)
IN_END = datetime(2026, 9, 1)
OOS_END = datetime(2026, 10, 11)


def load_klines(engine, symbol, bar, days):
    """拉取并缓存 K 线（dict 格式），二次运行免请求。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    fp = os.path.join(CACHE_DIR, f"{symbol}_{bar}_{days}d.pkl")
    if os.path.exists(fp):
        with open(fp, "rb") as f:
            return pickle.load(f)
    candles = engine.fetch_historical_klines(symbol, bar=bar, days=days)
    with open(fp, "wb") as f:
        pickle.dump(candles, f)
    return candles


def to_okx_arrays(candles):
    """dict K 线 → 生产策略消费的 OKX 数组格式 [ts_ms,o,h,l,c,v]（按时间升序）。"""
    arr = []
    for c in candles:
        ts_ms = int(c["timestamp"].timestamp() * 1000)
        arr.append([ts_ms, float(c["open"]), float(c["high"]), float(c["low"]),
                    float(c["close"]), float(c.get("volume", 0.0))])
    return sorted(arr, key=lambda k: k[0])


class FakeClient:
    """按当前游标时点返回历史切片的 OKX 客户端替身。"""

    def __init__(self, data):
        self._data = data            # {period: [[ts,...],...]}
        self._cursor_ts = 10**18

    def set_cursor(self, ts_ms):
        self._cursor_ts = ts_ms

    async def get_kline_async(self, symbol, period, limit=120):
        seq = self._data.get(period, [])
        # 二分定位游标
        idx = np.searchsorted([k[0] for k in seq], self._cursor_ts, side="right")
        return seq[max(0, idx - limit):idx]


async def replay_symbol(strategy, symbol, data_15m):
    """逐时点重放 _detect_trend，返回去重后信号列表。"""
    signals = []
    last_long_i = -10**9
    last_short_i = -10**9
    closes = [k[4] for k in data_15m]
    n = len(data_15m)
    for i in range(200, n - max(HORIZONS.values()), STEP):
        strategy._indicator_cache = {}   # 关键：每时点清空，强制按当前切片重算
        strategy.okx_client.set_cursor(data_15m[i][0])
        try:
            direction, conf = await strategy._detect_trend(symbol)
        except Exception:
            direction = None
        if direction not in ("long", "short"):
            continue
        if direction == "long" and i - last_long_i < COOLDOWN:
            continue
        if direction == "short" and i - last_short_i < COOLDOWN:
            continue
        if direction == "long":
            last_long_i = i
        else:
            last_short_i = i
        ts = datetime.fromtimestamp(data_15m[i][0] / 1000)
        signals.append({"i": i, "dir": direction, "conf": conf,
                        "close": closes[i], "ts": ts})
    return signals


def evaluate(signals, closes, label):
    """按窗口统计各 horizon 的信号 forward return。"""
    n_long = sum(1 for s in signals if s["dir"] == "long")
    n_short = len(signals) - n_long
    print(f"\n[{label}] 信号 {len(signals)} 个（多 {n_long} / 空 {n_short}）")
    for hname, h in HORIZONS.items():
        rows = []
        for s in signals:
            j = s["i"] + h
            if j >= len(closes):
                continue
            sign = 1.0 if s["dir"] == "long" else -1.0
            gross = sign * (closes[j] / s["close"] - 1.0)
            rows.append((gross, s["dir"]))
        if not rows:
            print(f"  {hname:>3s}: 无有效样本")
            continue
        n = len(rows)
        hit = sum(1 for g, _ in rows if g > 0) / n
        avg_gross = float(np.mean([g for g, _ in rows]))
        longs = [g for g, d in rows if d == "long"]
        shorts = [g for g, d in rows if d == "short"]
        l_txt = f"多{len(longs):2d}均{np.mean(longs):+.4%}" if longs else "多 0"
        s_txt = f"空{len(shorts):2d}均{np.mean(shorts):+.4%}" if shorts else "空 0"
        print(f"  {hname:>3s}: n={n:3d} 命中率={hit:5.1%} 均毛={avg_gross:+.4%} "
              f"净taker={avg_gross - COST_TAKER:+.4%} 净maker={avg_gross - COST_MAKER:+.4%} "
              f"| {l_txt} {s_txt}")


def main():
    with open(os.path.join(BASE, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    engine = BacktestEngine(cfg)
    client = FakeClient({})
    strategy = TrendStrategy(cfg, client, None)
    strategy.okx_client = client

    for symbol in SYMBOLS:
        data = {p: to_okx_arrays(load_klines(engine, symbol, p, DAYS)) for p in PERIODS}
        client._data = data
        data_15m = data["15m"]
        closes = [k[4] for k in data_15m]
        print("=" * 78)
        print(f"{symbol}  15m K线 {len(data_15m)} 根  "
              f"{datetime.fromtimestamp(data_15m[0][0]/1000):%Y-%m-%d} ~ "
              f"{datetime.fromtimestamp(data_15m[-1][0]/1000):%Y-%m-%d}")
        signals = asyncio.run(replay_symbol(strategy, symbol, data_15m))
        sig_in = [s for s in signals if IN_START <= s["ts"] < IN_END]
        sig_oos = [s for s in signals if IN_END <= s["ts"] <= OOS_END]
        evaluate(sig_in, closes, f"{symbol} 样本内 8/15-8/31")
        evaluate(sig_oos, closes, f"{symbol} 样本外 9/1-10/11")
    print("\n[DONE] trend 样本外重放完成")


if __name__ == "__main__":
    main()
