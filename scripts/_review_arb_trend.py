"""确认：ARB趋势判定 + 止损后cooldown + 当前实时持仓"""
import re

with open("logs/trading_2026-10-11.log", "r", encoding="utf-8", errors="ignore") as f:
    lines = f.readlines()

print("=== 1. ARB P32 趋势判定（全日） ===")
for l in lines:
    if "Grid trend ARB-USDT-SWAP" in l:
        print("  " + l.rstrip()[:200])

print("\n=== 2. 09:27 止损后 cooldown 相关 ===")
win = [l for l in lines if "2026-10-11 09:2" in l or "2026-10-11 09:3" in l]
pat = re.compile(r"cooldown|冷却|post_exit|recently.*stop|stop_loss.*cooldown", re.I)
for l in win:
    if pat.search(l):
        print("  " + l.rstrip()[:200])

print("\n=== 3. ARB 加仓层/马丁记录（09:27后） ===")
for l in win:
    if "ARB" in l and re.search(r"layer|martingale|加仓|grid_level|add.?on", l, re.I):
        print("  " + l.rstrip()[:200])

print("\n=== 4. 无止损裸仓位告警统计 ===")
naked = [l for l in lines if "without stop loss" in l]
print(f"  'Active positions without stop loss order' 告警: {len(naked)} 次")
for l in naked[-5:]:
    print("  " + l.rstrip()[:200])

print("\n=== 5. API 超时统计 ===")
timeouts = [l for l in lines if re.search(r"timeout|Max retries", l)]
arb_to = [l for l in timeouts if "ARB" in l]
print(f"  全日 API 超时: {len(timeouts)} 次, 其中 ARB: {len(arb_to)} 次")
