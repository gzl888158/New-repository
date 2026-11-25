"""保护性登记（用户 2026-11-16 下令）：把停摆期外部开的 AZTEC 多单写进 manual_override 白名单，
使重启对账不走 orphan_position_auto_close 市价平仓分支。只改这一个 JSON，原子写、改后回读校验。
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from kernel.position_scope import position_key  # noqa: E402

SYMBOL = "AZTEC-USDT-SWAP"
POS_SIDE = "net"      # 交易所 posSide 原样
POS_QTY = 527.0       # 交易所 pos 原样（带符号）
TARGET = ROOT / "data" / "manual_override_positions.json"


def main() -> int:
    key = position_key(SYMBOL, POS_SIDE, POS_QTY)
    entry = {
        "symbol": SYMBOL,
        "side": key.rsplit(":", 1)[-1],
        "qty": POS_QTY,
        "strategy": "manual_override",
        "registered_at": datetime.now().isoformat(),
        "note": "2026-11-16 停摆期外部开仓（6 笔外部成交、clOrdId 为空），"
                "实盘重启前按用户指令登记白名单，禁止本系统平仓/减仓",
    }
    before = json.loads(TARGET.read_text(encoding="utf-8")) if TARGET.exists() else {}
    if key in before:
        print(f"已存在，跳过写入: {key}")
        return 0
    after = dict(before)
    after[key] = entry
    tmp = str(TARGET) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(after, f, indent=2, ensure_ascii=False)
    os.replace(tmp, TARGET)

    check = json.loads(TARGET.read_text(encoding="utf-8"))
    ok = key in check and check[key]["qty"] == POS_QTY
    print(f"key={key} 原有={len(before)} 现有={len(check)} 回读校验={'OK' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
