"""精确查 ARB 两笔止损触发 + 开仓 SL 设置"""
import re

with open("logs/trading_2026-10-11.log", "r", encoding="utf-8", errors="ignore") as f:
    lines = f.readlines()

# 1) 所有 ARB 相关的止损/止盈/信号关键行（全日）
pat = re.compile(
    r"ARB-USDT-SWAP.*(stop_loss|Stop loss|止损|triggered|TP|take.profit|Grid signal)|"
    r"(stop_loss|Stop loss|止损|triggered).*ARB-USDT-SWAP", re.I)
hits = [l for l in lines if pat.search(l)]
print(f"=== ARB 止损/信号关键行: {len(hits)} 条 ===")
for h in hits:
    print(h.rstrip()[:230])
