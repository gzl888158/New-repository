"""#167 只读探针：在真实 trading.db 上对比新旧波动率/VaR 口径（不写任何生产文件）。"""
import json
import math
import os
import statistics
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys
sys.path.insert(0, ROOT)

from dashboard.engine import DashboardEngine

eng = DashboardEngine({"dashboard": {"db_path": os.path.join(tempfile.gettempdir(), "probe_167.db")}})
eng._db_path = os.path.join(ROOT, "data", "trading.db")  # 只读

daily = eng._fetch_daily_series(30)
series, flows = daily["equities"], daily["flow_days"]
rets = DashboardEngine._flow_adjusted_daily_returns(series, flows)

print(f"日线点数={len(series)} 出入金日={sorted(flows)} 日收益样本={len(rets)}")
if len(series) > 1:
    print(f"首末权益={series[0][1]:.4f} -> {series[-1][1]:.4f}")
if len(rets) >= 2:
    new_daily_vol = statistics.stdev(rets)
    new_ann = new_daily_vol * math.sqrt(365)
    print(f"新口径 日波动={new_daily_vol:.6f} 年化={new_ann:.6f}（{new_ann * 100:.2f}%）")
    print(f"最大单日收益={max(rets, key=abs):.6f}")

curve = eng.get_equity_curve(days=30, force_refresh=True)
pts = curve.get("points", [])
print(f"分钟曲线点数={len(pts)} 首点键={sorted(pts[0].keys()) if pts else []}")
if pts:
    k = "e" if "e" in pts[0] else "equity"
    old_rets = [(pts[i][k] - pts[i - 1][k]) / pts[i - 1][k]
                for i in range(1, len(pts)) if pts[i - 1][k] > 0]
    if len(old_rets) > 1:
        old_ann = statistics.stdev(old_rets) * math.sqrt(365)
        print(f"旧口径 样本={len(old_rets)} 年化={old_ann:.4f}（{old_ann * 100:.2f}%）"
              f" 最大相邻收益={max(old_rets, key=abs):.6f}")
        tiny = [p for p in pts if p[k] < 1.0]
        print(f"曲线中权益<1 的点={len(tiny)} 个（stale/清零快照形状）")

eq = 0.0
try:
    with open(os.path.join(ROOT, "data", "risk_status.json"), encoding="utf-8") as f:
        eq = float(json.load(f).get("current_equity") or 0)
except Exception as exc:  # noqa: BLE001
    print(f"risk_status 读取失败: {exc}")
print(f"当前权益(risk_status)={eq:.4f}")

vol = globals().get("new_ann", 0.0)
oldvol = 0.0
if pts:
    k = "e" if "e" in pts[0] else "equity"
    old_rets = [(pts[i][k] - pts[i - 1][k]) / pts[i - 1][k]
                for i in range(1, len(pts)) if pts[i - 1][k] > 0]
    if len(old_rets) > 1:
        oldvol = statistics.stdev(old_rets) * math.sqrt(365)
for name, v in (("旧(分钟口径)", oldvol), ("新(日线口径)", vol)):
    if eq > 0 and v > 0:
        raw = eq * v * 1.645 / math.sqrt(365)
        print(f"{name}: VaR95 原值={raw:.4f} 截断后={min(eq, raw):.4f} "
              f"CVaR95 旧常数1.4={min(eq, raw * 1.4):.4f} 新1.254={min(eq, min(eq, raw) * 1.254):.4f}")
