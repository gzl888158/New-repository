"""重启前自检：白名单登记能否被实盘口径命中 + auto_close 现值 + start.py 存活判定分支。"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from configs.settings import load_config  # noqa: E402
from kernel.position_scope import position_key  # noqa: E402

cfg = load_config()
exe = cfg.get("execution", {}) if isinstance(cfg, dict) else {}
print("orphan_position_auto_close =", exe.get("orphan_position_auto_close"))
print("orphan_stop_loss_enabled   =", exe.get("orphan_stop_loss_enabled"))
print("orphan_stop_loss_failure_auto_close =", exe.get("orphan_stop_loss_failure_auto_close"))

raw = json.loads((ROOT / "data" / "manual_override_positions.json").read_text(encoding="utf-8"))
keys = set()
for key, val in raw.items():
    e = val if isinstance(val, dict) else {}
    keys.add(position_key(e.get("symbol") or key.split(":")[0],
                          e.get("side") or key.rsplit(":", 1)[-1],
                          e.get("qty", 0)))
live_key = position_key("AZTEC-USDT-SWAP", "net", 527.0)
print(f"live_query_key={live_key} hit_in_whitelist={live_key in keys} entries={len(raw)}")
print("override_symbols_has_AZTEC =", any("AZTEC" in k for k in keys))
