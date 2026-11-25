#!/usr/bin/env python3
"""#161 只读取证：实盘 mgnRatio / liqPx 的真实量纲，以及 Position 模型缺字段。

无副作用：只调用 GET /api/v5/account/positions 与 GET /api/v5/account/account，
不写任何 DB / 文件。用于决定「恢复 REST 侧保证金率检查」是否会误报 CRITICAL。
"""
import os
import sys
from pathlib import Path

BASE = Path(r"E:/新建文件夹/okx_quant_trading")
os.chdir(str(BASE))
sys.path.insert(0, str(BASE))

env_path = BASE / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip())


def main():
    from configs.settings import load_config
    from core.okx_client import OKXClient
    from kernel.models import Position

    cfg = load_config()
    okx = cfg.get("okx", {}) if isinstance(cfg, dict) else {}
    print(f"=== #161 probe  is_testnet={okx.get('is_testnet')} ===")

    client = OKXClient(cfg)

    try:
        raws = client.get_positions() or []
    except Exception as exc:  # noqa: BLE001
        print(f"[1] get_positions FAILED: {exc!r}")
        raws = []
    print(f"[1] 交易所持仓行数={len(raws)}")
    for r in raws:
        print("    instId=%s posSide=%s mgnMode=%s pos=%s markPx=%s liqPx=%s "
              "mgnRatio=%s mmr=%s notionalUsd=%s margin=%s lever=%s" % (
                  r.get("instId"), r.get("posSide"), r.get("mgnMode"), r.get("pos"),
                  r.get("markPx"), r.get("liqPx"), r.get("mgnRatio"), r.get("mmr"),
                  r.get("notionalUsd"), r.get("margin"), r.get("lever")))

    try:
        info = client.get_account_info() or {}
        for d in (info.get("details") or []):
            print("[2] acct ccy=%s mgnRatio=%s totalEq=%s crossMarginRatio=%s isoEq=%s" % (
                d.get("ccy"), d.get("mgnRatio"), d.get("totalEq"),
                d.get("crossMarginRatio"), d.get("isoEq")))
    except Exception as exc:  # noqa: BLE001
        print(f"[2] get_account_info FAILED: {exc!r}")

    print("[3] kernel.models.Position 字段清单")
    try:
        import dataclasses
        fields = [f.name for f in dataclasses.fields(Position)]
    except TypeError:
        fields = sorted(getattr(Position, "__slots__", []) or [])
    print("    fields=%s" % fields)
    print("    annotations=%s" % sorted((getattr(Position, "__annotations__", {}) or {}).keys()))
    ann = getattr(Position, "__annotations__", {}) or {}
    for attr in ("liq_price", "liquidation_price", "margin_ratio", "mgn_ratio", "maintenance_margin_rate"):
        print("    declares %-25s = %s" % (attr, attr in ann))

    print("[4] 阈值对照：config risk_limits.margin_ratio_warning/critical")
    try:
        import yaml
        c = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8")) or {}

        def find(node, key, depth=0):
            if depth > 6:
                return None
            if isinstance(node, dict):
                if key in node:
                    return node[key]
                for v in node.values():
                    got = find(v, key, depth + 1)
                    if got is not None:
                        return got
            return None

        print("    warning=%s critical=%s" % (
            find(c, "margin_ratio_warning"), find(c, "margin_ratio_critical")))
    except Exception as exc:  # noqa: BLE001
        print(f"    config read FAILED: {exc!r}")

    print("[5] 量纲判定：若 mgnRatio 原值 >> 1（如 11.2/27.1），"
          "把它直接当分数与 critical=0.3 比较会恒真 → 每个持仓 CRITICAL。")


if __name__ == "__main__":
    main()
