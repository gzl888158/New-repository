"""验证重启后状态：grid 加载、冻结、孤儿仓位、同步"""
import re

with open("logs/trading_2026-10-10.log", "r", encoding="utf-8", errors="ignore") as f:
    lines = f.readlines()

recent = lines[-4000:]
print(f"total lines scanned: {len(recent)}\n")

pats = {
    "grid加载": re.compile(r"grid.*(load|register|enabl|disabl)", re.I),
    "冻结": re.compile(r"FreezePolicy|触发冻结|解除冻结|缩量试探"),
    "孤儿仓位": re.compile(r"orphan|孤儿", re.I),
    "仓位对账": re.compile(r"Position reconciliation|reconcile_positions"),
    "MAGIC/BAT": re.compile(r"MAGIC|BAT-USDT"),
    "开单信号": re.compile(r"signal.*generated|开仓|place.*order|下单", re.I),
}

for name, pat in pats.items():
    hits = [l for l in recent if pat.search(l)]
    print(f"=== {name}: {len(hits)} 条 ===")
    for h in hits[-8:]:
        print("  " + h.rstrip()[:210])
    print()
