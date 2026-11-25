"""一次性运维脚本：把手动白名单里 AZTEC 的登记数量对齐交易所实际持仓（527→503）。

键不变（`{symbol}:{side}` 与数量无关），只改展示用的 qty 与 note，避免后续人误读。
栈停机状态下执行；写入前已在 backup/orphan_guard_20261116/ 留原始快照。
"""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
KEY = "AZTEC-USDT-SWAP:long"
NEW_QTY = float(sys.argv[1]) if len(sys.argv) > 1 else 503.0

path = ROOT / "data" / "manual_override_positions.json"
data = json.loads(path.read_text(encoding="utf-8"))
entry = data[KEY]
old_qty = entry.get("qty")
entry["qty"] = NEW_QTY
entry["note"] = (
    "2026-11-16 停摆期外部开仓（6 笔外部成交，clOrdId 为空）。"
    "本系统未下过此单：禁止平仓/减仓/撤改挂单，风险由操作者自担。"
    f"引擎 global_risk 亏损减仓曾误吃 24 张（{old_qty}->{NEW_QTY}），"
    "已按 #96 加归属豁免"
)
path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

readback = json.loads(path.read_text(encoding="utf-8"))
assert readback[KEY]["qty"] == NEW_QTY, readback[KEY]
assert len(readback) == len(data), (len(readback), len(data))
print(f"OK entries={len(readback)} key={KEY} qty {old_qty} -> {NEW_QTY}")
print("side =", readback[KEY]["side"], "| strategy =", readback[KEY].get("strategy"))
