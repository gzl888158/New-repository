"""一次性诊断（不提交）：还原引擎 [REGIME_ACCURACY] 每条 validated 候选的真实 Δ。

结论（2026-11-18 第十六轮）：原假设「100% 与判据对不上」已被本脚本证伪。
真机制＝合取不成立时一路落到无条件兜底 `else: abs(Δ)<10%`，短窗口恒真。
纯只读：只打公共 K 线（auth=False），不碰交易路径、不写 data/。
"""
from __future__ import annotations

import importlib.util
import io
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ops"))

_spec = importlib.util.spec_from_file_location(
    "edc", str(REPO / "scripts" / "ops" / "exchange_drift_check.py"))
edc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(edc)

_spec2 = importlib.util.spec_from_file_location(
    "sb", str(REPO / "scripts" / "ops" / "agi_judgment_scoreboard.py"))
sb = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(sb)

SYMBOL = "BTC-USDT-SWAP"
WINDOW = 20          # regime_accuracy_window（周期数）
UPDATE_INTERVAL = 60  # _update_interval（秒）——名义值，引擎用它换算 age
CAP = WINDOW * 3      # max_predictions

FR_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+ \| INFO .*?\[REGIME\] (\w+) \| ")
ACC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+ \| INFO .*?"
    r"\[REGIME_ACCURACY\] Validated (\d+) predictions, accuracy=([\d.]+)% \((\d+)/(\d+)\)")


def parse(log_date: str) -> Tuple[List[Tuple[datetime, str]], List[dict]]:
    frames: List[Tuple[datetime, str]] = []
    checks: List[dict] = []
    fp = REPO / "logs" / f"trading_{log_date}.log"
    if fp.exists():
        lines = fp.open(encoding="utf-8", errors="ignore")
    else:
        import zipfile
        zp = REPO / "logs" / f"trading_{log_date}.log.zip"
        if not zp.exists():
            raise FileNotFoundError(f"{fp} 与 {zp} 都不存在（问不到，不等于没有）")
        lines = io.StringIO(zipfile.ZipFile(zp).read(zp.stem).decode("utf-8", "ignore"))
    with lines as f:
        for line in f:
            m = FR_RE.match(line)
            if m:
                frames.append((datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"), m.group(2)))
                continue
            a = ACC_RE.match(line)
            if a:
                checks.append({"ts": datetime.strptime(a.group(1), "%Y-%m-%d %H:%M:%S"),
                               "validated": int(a.group(2)), "acc": float(a.group(3)),
                               "correct": int(a.group(4)), "n": int(a.group(5))})
    return frames, checks


def fetch_5m(okx, t0: datetime, t1: datetime) -> List[Tuple[int, float]]:
    """5m K 线 [(open_ms, close)]，覆盖 [t0, t1]。after=向过去翻页。"""
    rows: Dict[int, float] = {}
    after = int(t1.timestamp() * 1000)
    stop = int(t0.timestamp() * 1000)
    for _ in range(40):
        q = f"/api/v5/market/history-candles?instId={SYMBOL}&bar=5m&limit=100&after={after}"
        data = okx.get(q, auth=False)
        if not isinstance(data, dict) or not (data.get("data") or []):
            break
        batch = data["data"]
        for r in batch:
            try:
                rows[int(r[0])] = float(r[4])
            except (TypeError, ValueError, IndexError):
                continue
        oldest = min(int(r[0]) for r in batch)
        if oldest >= after:
            break
        after = oldest
        if after <= stop:
            break
    return sorted(rows.items())


def close_at(candles: List[Tuple[int, float]], ts_ms: int) -> Optional[float]:
    """ts 时刻所在（或之前最近一根）5m K 线的 close。"""
    px = None
    for t, c in candles:
        if t <= ts_ms:
            px = c
        else:
            break
    return px


def classify(label: str, delta: float) -> Tuple[str, bool]:
    """照抄 _validate_regime_predictions 的判据链，返回 (命中分支, correct)。"""
    if label == "trend_bullish" and delta > 0.02:
        return "bullish>2%", True
    if label == "trend_bearish" and delta < -0.02:
        return "bearish<-2%", True
    if label == "range_bound" and abs(delta) < 0.03:
        return "range<3%", True
    if label == "breakout" and delta > 0.05:
        return "breakout>5%", True
    if label == "breakdown" and delta < -0.05:
        return "breakdown<-5%", True
    if label == "extreme_volatility":
        return "extreme>5%", abs(delta) > 0.05
    return "else<10%", abs(delta) < 0.10


def main(log_date: str) -> int:
    frames, checks = parse(log_date)
    if not checks:
        print(f"{log_date}: 无 [REGIME_ACCURACY] 记录")
        return 2
    print(f"{log_date}: [REGIME] 帧 {len(frames)} 条，[REGIME_ACCURACY] {len(checks)} 次")
    earliest = min(f[0] for f in frames)
    latest = max(c["ts"] for c in checks)
    lo = min(earliest, checks[0]["ts"] - timedelta(hours=2))
    okx = edc.Okx(edc._load_settings())
    candles = fetch_5m(okx, lo, latest)
    if not candles:
        print("❌ K 线取空（问不到，不等于没有候选）")
        return 2
    print(f"5m K 线 {len(candles)} 根：{datetime.fromtimestamp(candles[0][0]/1000)} → "
          f"{datetime.fromtimestamp(candles[-1][0]/1000)}")
    ts_ms = lambda d: int(d.timestamp() * 1000)

    tot = {"cand": 0, "bear": 0, "hit": 0}
    branch_tally: Dict[str, int] = {}
    for c in checks:
        if not (lo <= c["ts"] <= latest):
            continue
        idx = [i for i, (t, _) in enumerate(frames) if t < c["ts"]]
        if not idx:
            continue
        cand = frames[max(0, idx[-1] - CAP + 1): idx[-1] + 1]
        elig = []
        for t, lab in cand:
            age = (c["ts"] - t).total_seconds()
            if age / UPDATE_INTERVAL < WINDOW:
                continue
            p0 = close_at(candles, ts_ms(t))
            p1 = close_at(candles, ts_ms(c["ts"]))
            if not p0 or not p1:
                continue
            elig.append((t, lab, (p1 - p0) / p0))
        if not elig:
            continue
        hit = sum(1 for _, lab, d in elig if classify(lab, d)[1])
        deltas = [d for _, _, d in elig]
        by_lab: Dict[str, int] = {}
        for _, lab, d in elig:
            br, ok = classify(lab, d)
            by_lab[br] = by_lab.get(br, 0) + 1
            branch_tally[br] = branch_tally.get(br, 0) + 1
        tot["cand"] += len(elig)
        tot["hit"] += hit
        tot["bear"] += sum(1 for _, lab, d in elig if lab == "trend_bearish" and d < -0.02)
        mark = "✅" if len(elig) == c["validated"] else "≠"
        print(f"  {c['ts']:%H:%M:%S} 日志validated={c['validated']:3d} 我还原={len(elig):3d} {mark} "
              f"Δ∈[{min(deltas):+.4%},{max(deltas):+.4%}] 还原命中率={hit/len(elig):.2%} "
              f"日志acc={c['acc']:.2f}% 分支={by_lab}")
    print(f"\n合计：候选 {tot['cand']} 条，其中满足 trend_bearish 判据(Δ<−2%) 的 {tot['bear']} 条 "
          f"⇒ 按引擎自己的判据命中率上界 = "
          f"{(tot['hit']/tot['cand'] if tot['cand'] else 0):.2%}")
    print(f"分支分布：{branch_tally}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "2026-11-17"))
