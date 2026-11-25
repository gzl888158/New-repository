"""只读探针：按生产同一条代码路径跑 get_position_distribution，看现货并入后的真实输出。"""
import sys

sys.path.insert(0, ".")

from dashboard.engine import DashboardEngine  # noqa: E402

engine = DashboardEngine({"dashboard": {"db_path": "data/trading.db"}})
result = engine.get_position_distribution(force_refresh=True)
s = result["summary"]
print("POSITIONS_ROWS=%d" % len(result["positions"]))
for p in result["positions"]:
    print("  ROW %s type=%s side=%s margin=%s notional=%s risk=%s/%s" % (
        p["symbol"], p["inst_type"], p["side"], p["margin"], p["notional"],
        p["risk_score"], p["risk_level"]))
print("SUMMARY total=%s margin=%s notional=%s spot_n=%s spot_usd=%s conc=%s avg_lev=%s danger=%s" % (
    s.get("total_positions"), s.get("total_margin"), s.get("total_notional"),
    s.get("spot_positions"), s.get("spot_notional"), s.get("concentration_ratio"),
    s.get("avg_leverage"), s.get("danger_positions")))
print("BY_SYMBOL=%s" % {k: v["count"] for k, v in (result["distribution"].get("by_symbol") or {}).items()})
print("BY_LEVERAGE=%s" % list((result["distribution"].get("by_leverage") or {}).keys()))

# 注入一笔真实体量的现货底仓，确认路径可渲染（不落任何写）
from dashboard.engine import _SPOT_MIN_NOTIONAL_USD  # noqa: E402,F401
fake = {"totalEq": "100.0", "details": [
    {"ccy": "USDT", "cashBal": "60.0", "eqUsd": "60.0"},
    {"ccy": "BTC", "cashBal": "0.0002", "eqUsd": "19.8"},
    {"ccy": "TRX", "cashBal": "0.0000000329", "eqUsd": "0.0000000103"},
]}
rows = DashboardEngine._spot_positions_from_balance(fake, 100.0)
print("INJECTED_SPOT_ROWS=%s %s" % (len(rows), rows))
