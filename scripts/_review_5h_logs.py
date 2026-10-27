"""查两笔亏损单的开仓决策与止损执行日志"""
import re

with open("logs/trading_2026-10-11.log", "r", encoding="utf-8", errors="ignore") as f:
    lines11 = f.readlines()
try:
    with open("logs/main_stderr_20261010.log", "r", encoding="utf-8", errors="ignore") as f:
        lines10 = f.readlines()
except FileNotFoundError:
    lines10 = []

# 关注三个时间窗
windows = [
    ("20:25-20:35 开仓#1", [l for l in lines10 if "2026-10-10 20:2" in l or "2026-10-10 20:3" in l]),
    ("04:05-04:40 止损#1+开仓#2", [l for l in lines11 if "2026-10-11 04:0" in l or "2026-10-11 04:3" in l or "2026-10-11 04:4" in l]),
    ("09:20-09:45 止损#2+开仓#3", [l for l in lines11 if "2026-10-11 09:2" in l or "2026-10-11 09:3" in l or "2026-10-11 09:4" in l]),
]

pat = re.compile(
    r"Grid trend|direction=|stop_loss|止损|place_order.*ARB|signal_quality|quality=|EMA|ema\[|"
    r"grid.*signal|开仓|rebound|martingale|加仓|cooldown|冷却", re.I)

for title, win in windows:
    print("=" * 75)
    print(title)
    print("=" * 75)
    hits = [l for l in win if pat.search(l)]
    # 排除纯 place_order body 噪音，保留决策行
    seen = 0
    for h in hits:
        if seen >= 22:
            break
        print(h.rstrip()[:220])
        seen += 1
    print()
