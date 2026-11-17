"""#129/#121 只读审计：手动豁免表里哪些条目此刻不指向任何真实持仓。

口径（严格）：
- 合约条目按 `instId` 对 `/api/v5/account/positions` 的**非零持仓**命中；
- 现货只有 `eqUsd >= 1` 才算「有仓」，灰尘尾（XRP 现值 1.8e-9 USDT 这种）不算；
- 交易所问不到 ⇒ 退出码 2，绝不把「问不到」报成「全部过期」或「全部命中」。

本工具不删条目、不改文件、不动任何单。是否清理白名单是人的决定（登记 #129）。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
MIN_SPOT_USD = 1.0


def _load_drift():
    spec = importlib.util.spec_from_file_location(
        "_drift_for_staleness", ROOT / "scripts" / "ops" / "exchange_drift_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_entries(path: Path) -> List[Dict[str, Any]]:
    """权威结构是 {"SYM-USDT-SWAP:side": {symbol, side, qty, registered_at, note}}。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: List[Dict[str, Any]] = []
    if isinstance(raw, dict):
        for key, val in raw.items():
            if isinstance(val, dict):
                e = dict(val)
                e["_key"] = key
                out.append(e)
    elif isinstance(raw, list):
        out = [dict(e, _key=str(e.get("symbol"))) for e in raw if isinstance(e, dict)]
    return out


def exchange_view(okx) -> Dict[str, Any]:
    """交易所权威持仓：合约非零 instId + 有量现货（eqUsd>=1）。"""
    pos = okx.get("/api/v5/account/positions")["data"]
    bal = okx.get("/api/v5/account/balance")["data"][0]
    swap: Dict[str, float] = {}
    for p in pos:
        qty = abs(float(p.get("pos") or 0))
        if qty > 0:
            swap[p["instId"]] = swap.get(p["instId"], 0.0) + qty
    spot: Dict[str, float] = {}
    for d in bal.get("details", []):
        usd = float(d.get("eqUsd") or 0)
        if usd >= MIN_SPOT_USD and d.get("ccy") != "USDT":
            spot[d["ccy"]] = usd
    return {"swap": swap, "spot": spot,
            "usdt_eq": float(bal.get("totalEq") or 0),
            "dust_ccy": sum(1 for d in bal.get("details", [])
                            if float(d.get("eq") or 0) > 0
                            and float(d.get("eqUsd") or 0) < MIN_SPOT_USD)}


def classify(entries: List[Dict[str, Any]], view: Dict[str, Any]) -> Tuple[List, List]:
    live, stale = [], []
    for e in entries:
        inst = e.get("symbol") or ""
        base = inst.split("-")[0]
        side = e.get("side") or ""
        hit_pos = inst in view["swap"]
        hit_spot = base in view["spot"]
        why = ""
        if hit_pos:
            why = f"合约持仓 {view['swap'][inst]}"
        elif hit_spot:
            why = f"现货 {view['spot'][base]:.2f} USD"
        if hit_pos or hit_spot:
            live.append((e, why, side))
        else:
            stale.append((e, side))
    return live, stale


def check(path: Optional[Path] = None, loader=None) -> Dict[str, Any]:
    wl = path or (ROOT / "data" / "manual_override_positions.json")
    report: Dict[str, Any] = {"whitelist": str(wl), "errors": [], "flags": []}
    if not wl.exists():
        report["errors"].append(f"白名单文件不存在: {wl}")
        report["flags"].append("CANNOT_ASK")
        return report
    entries = load_entries(wl)
    if not entries:
        report["errors"].append(f"白名单解析出 0 条（结构变了？{type(entries).__name__}）")
        report["flags"].append("CANNOT_ASK")
        return report
    report["entries"] = len(entries)
    try:
        drift = (loader or _load_drift)()
        view = exchange_view(drift.Okx(drift._load_settings()))
    except Exception as exc:
        report["errors"].append(f"交易所不可达: {type(exc).__name__}: {exc}")
        report["flags"].append("CANNOT_ASK")
        return report
    report["exchange"] = {"swap_positions": view["swap"], "material_spot": view["spot"],
                          "totalEq": view["usdt_eq"], "dust_ccy": view["dust_ccy"]}
    live, stale = classify(entries, view)
    report["live"] = [{"key": e["_key"], "qty": e.get("qty"), "registered_at": e.get("registered_at"),
                       "because": why} for e, why, _ in live]
    report["stale"] = [{"key": e["_key"], "qty": e.get("qty"),
                        "registered_at": e.get("registered_at"),
                        "note": (e.get("note") or "")[:40]} for e, _ in stale]
    keys: Dict[str, int] = {}
    for e in entries:
        keys[e["_key"]] = keys.get(e["_key"], 0) + 1
    if stale:
        report["flags"].append("STALE_EXEMPTION_ENTRY")
    blinded = [x["key"] for x in report["live"]
               if x["key"].split(":")[0] in view["swap"]]
    if blinded:
        report["blinding_entries"] = blinded
        report["flags"].append("EXEMPTION_ACTS_ON_LIVE_POSITION")
    return report


def render(r: Dict[str, Any]) -> str:
    if "CANNOT_ASK" in r["flags"]:
        return f"未能判定（{r['errors']}）——本结论不代表白名单干净，也不代表它过期。"
    ln = [f"手动豁免表 {r['entries']} 条 vs 交易所此刻："
          f"合约持仓 {len(r['exchange']['swap_positions'])} 个 "
          f"{sorted(r['exchange']['swap_positions'])}；"
          f"有量现货 {len(r['exchange']['material_spot'])} 种；"
          f"灰尘币 {r['exchange']['dust_ccy']} 种（不计）；totalEq={r['exchange']['totalEq']:.4f}"]
    ln.append(f"  仍指向真实持仓 {len(r['live'])} 条：")
    for x in r["live"]:
        ln.append(f"    {x['key']:28} 登记qty={x['qty']} 因为={x['because']} 登记于={x['registered_at']}")
    ln.append(f"  此刻不指向任何持仓（清理候选，本工具不删）{len(r['stale'])} 条：")
    for x in r["stale"]:
        ln.append(f"    {x['key']:28} 登记qty={x['qty']} 登记于={x['registered_at']} {x['note']}")
    ln.append(f"标记: {sorted(set(r['flags']))}")
    if r.get("blinding_entries"):
        ln.append(f"  这些条目正压在自己有合约持仓的标的上（#129 关心的失明面）："
                  f"{r['blinding_entries']}")
    return "\n".join(ln)


def main() -> int:
    ap = argparse.ArgumentParser(description="手动豁免表时效只读审计")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    r = check()
    print(json.dumps(r, ensure_ascii=False, indent=1) if args.json else render(r))
    if "CANNOT_ASK" in r["flags"]:
        return 2
    return 1 if "STALE_EXEMPTION_ENTRY" in r["flags"] else 0


if __name__ == "__main__":
    sys.exit(main())
