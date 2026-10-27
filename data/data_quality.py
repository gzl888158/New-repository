"""数据质量自检（P0-5）：K 线缺口 / 价格异常 / 数据新鲜度，输出 JSON 安全。"""
from datetime import datetime, timezone
from typing import Dict, Optional

import pandas as pd
def check_kline_gaps(timestamps, timeframe_minutes: int, max_gap_ratio: float = 0.05) -> Dict:
    ts = pd.to_datetime(pd.Series(list(timestamps)), utc=True).sort_values()
    if ts.empty: return {"bars": 0, "missing": 0, "gap_ratio": 0.0, "ok": False}
    expected = int((ts.iloc[-1] - ts.iloc[0]).total_seconds() // (timeframe_minutes * 60)) + 1
    missing = max(0, expected - len(ts)); ratio = missing / expected
    return {"bars": int(len(ts)), "missing": missing, "gap_ratio": round(ratio, 6), "ok": ratio <= max_gap_ratio}

def check_price_outliers(closes, z_threshold: float = 6.0) -> Dict:
    s = pd.to_numeric(pd.Series(list(closes)), errors="coerce").dropna()
    if len(s) < 10 or float(s.std()) == 0: return {"count": 0, "ok": True}
    count = int((((s - s.mean()) / s.std()).abs() > z_threshold).sum())
    return {"count": count, "ok": count == 0}

def check_freshness(latest_ts, max_age_minutes: int = 30, now: Optional[datetime] = None) -> Dict:
    latest = pd.to_datetime(latest_ts, utc=True).to_pydatetime()
    age = ((now or datetime.now(timezone.utc)) - latest).total_seconds() / 60.0
    return {"age_minutes": round(age, 2), "ok": age <= max_age_minutes}

def summarize(timestamps, closes, latest_ts=None, timeframe_minutes: int = 1, max_age_minutes: int = 30) -> Dict:
    out = {"kline": check_kline_gaps(timestamps, timeframe_minutes), "prices": check_price_outliers(closes)}
    if latest_ts is not None: out["freshness"] = check_freshness(latest_ts, max_age_minutes)
    out["ok"] = all(v.get("ok", True) for v in out.values() if isinstance(v, dict))
    return out
