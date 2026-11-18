"""#134 只读诊断：现货持仓名义被当作保证金对账，资金利用率子系统永久 fail-closed。

实证链（2026-11-18）：11-17 23:41:25 spot_grid 买入 SUI-USDT 12.62 @0.72（名义 9.0864 U），
18 秒后 23:41:43 出现首条 `Capital utilization reconciliation failed`；11-18 00:00:10→09:33:15
共 995 条，其中 432 条是 used=0.0 / ledger=9.0864 / delta=+9.0864。

机制：`risk/margin_attribution.py` 只按 `filled_price` 判在管，不区分 instType。现货不占
交易所保证金，但其名义进了 `strategy_used_margin`；账户侧 used_margin 取 USDT 明细
eq/availBal/frozenBal + positions API（只返回衍生品）⇒ 0。tolerance=max(5, 0, 0.909)=5
< 9.0864 ⇒ 恒失败。这是 #111 的镜像（#111 是外部仓保证金无人认领）。

**本工具不改任何口径、不写任何文件、不下单不撤单。**「剔除现货后」一栏是试算，仅供决策：
直接剔除会解除一个永久 fail-closed，让进攻性优化恢复；而当前 utilization_rate=used/equity
在现货部署下恒为 0，解除后闲置资金加仓会把它当成空仓。故修复必须同时让现货部署计入资金
占用，否则是安全性削弱。结论：口径变更须用户签字，本工具只负责把证据固化成可复现命令。

用法：
    python scripts/ops/margin_attribution_check.py            # 实盘只读 REST + 只读账本
    python scripts/ops/margin_attribution_check.py --offline  # 只用 data/*.json 快照
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from kernel.numeric import safe_float                      # noqa: E402
from kernel.spot_holdings import (                          # noqa: E402
    extract_spot_holdings, is_spot_symbol, spot_base_currency,
)
from risk.margin_attribution import split_margin_attribution  # noqa: E402

DATA = REPO / "data"


def _load_ops(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, str(REPO / "scripts" / "ops" / filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read_open_records(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """只读打开账本（mode=ro），取 status='open' 全量。绝不写。"""
    path = Path(db_path or DATA / "trading.db")
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(
            "SELECT * FROM trade_records WHERE status='open'")]
    finally:
        con.close()


def account_side(account_info: Any, positions: Any) -> Dict[str, float]:
    """复刻 `_fetch_account_margin_snapshot` 的交易所侧算式（不含 account_manager 回退）。

    注意 total_equity 取的是 **USDT 明细 eq**，不是账户 totalEq——现货市值不在里面。
    两个都返回，便于看清「权益被低估」与「保证金为 0」是同一口径的两面。
    """
    usdt_eq = available = frozen = 0.0
    details = account_info.get("details") if isinstance(account_info, dict) else None
    for d in details or []:
        if isinstance(d, dict) and d.get("ccy") == "USDT":
            usdt_eq = safe_float(d.get("eq"))
            available = safe_float(d.get("availBal"))
            frozen = safe_float(d.get("frozenBal"))
            break
    account_total_eq = safe_float(
        account_info.get("totalEq") if isinstance(account_info, dict) else 0)
    if usdt_eq <= 0:
        usdt_eq = account_total_eq

    positions_margin = 0.0
    for pos in positions or []:
        if not isinstance(pos, dict) or safe_float(pos.get("pos")) == 0:
            continue
        margin, imr = pos.get("margin", ""), pos.get("imr", "")
        lever, notional = safe_float(pos.get("lever"), 1.0), safe_float(pos.get("notionalUsd"))
        if margin not in ("", None):
            m = safe_float(margin)
        elif imr not in ("", None):
            m = safe_float(imr)
        elif lever > 0 and notional > 0:
            m = notional / lever
        else:
            m = 0.0
        positions_margin += m

    used = max(frozen, max(0.0, usdt_eq - available))
    if positions_margin > used:
        used = positions_margin
    return {
        "usdt_eq": usdt_eq, "available": available, "frozen": frozen,
        "account_total_eq": account_total_eq,
        "positions_margin": positions_margin, "used_margin": used,
    }


def spot_deployment(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """在管现货记录的名义部署（按 symbol 与按策略），以及余额覆盖核验。"""
    by_symbol: Dict[str, float] = {}
    by_strategy: Dict[str, float] = {}
    rows = []
    for rec in records:
        if not rec.get("filled_price") or not is_spot_symbol(rec.get("symbol")):
            continue
        notional = safe_float(rec.get("margin"))
        if notional <= 0:
            notional = safe_float(rec.get("quantity")) * safe_float(rec.get("filled_price"))
        sym = str(rec.get("symbol"))
        strat = rec.get("strategy_name") or rec.get("strategy") or "unknown"
        by_symbol[sym] = by_symbol.get(sym, 0.0) + notional
        by_strategy[strat] = by_strategy.get(strat, 0.0) + notional
        rows.append({"symbol": sym, "strategy": strat, "quantity": safe_float(rec.get("quantity")),
                     "notional": notional, "base": spot_base_currency(sym)})
    return {"by_symbol": by_symbol, "by_strategy": by_strategy, "rows": rows,
            "total": sum(by_symbol.values())}


def diagnose(records: List[Dict[str, Any]], account_info: Any, positions: Any) -> Dict[str, Any]:
    acct = account_side(account_info, positions)
    used = acct["used_margin"]
    live = split_margin_attribution(records, used)
    spot = spot_deployment(records)
    non_spot = [r for r in records if not is_spot_symbol(r.get("symbol"))]
    whatif = split_margin_attribution(non_spot, used)
    holdings = extract_spot_holdings(account_info)
    coverage = []
    for row in spot["rows"]:
        base = row["base"]
        if base is None or base not in holdings:
            coverage.append({**row, "cashBal": None, "covered": None})
        else:
            cash = holdings[base]
            coverage.append({**row, "cashBal": cash,
                             "covered": cash >= row["quantity"] * 0.99})
    return {
        "account": acct,
        "open_rows": len(records),
        "live": live._asdict(),
        "spot": spot,
        "spot_coverage": coverage,
        "whatif_excluding_spot": whatif._asdict(),
        "holdings_queryable": bool(holdings) or isinstance(account_info, dict),
    }


def render(rep: Dict[str, Any]) -> str:
    a, live, spot = rep["account"], rep["live"], rep["spot"]
    wi = rep["whatif_excluding_spot"]
    out = ["#134 保证金归属只读诊断（现货名义 vs 交易所保证金）",
           f"  账户侧：USDT eq={a['usdt_eq']:.4f} availBal={a['available']:.4f} "
           f"frozenBal={a['frozen']:.4f} positions_margin={a['positions_margin']:.4f} "
           f"⇒ used_margin={a['used_margin']:.4f}",
           f"          账户 totalEq={a['account_total_eq']:.4f}"
           f"（现货市值 {a['account_total_eq'] - a['usdt_eq']:+.4f} 不在 USDT eq 里）",
           f"  账本 open 行 {rep['open_rows']} 条",
           f"  生产口径：strategy_used={live['strategy_used_margin']:.4f} "
           f"external={live['framework_external_margin']:.4f} delta={live['delta']:+.4f} "
           f"ok={live['ok']}  by_strategy={live['strategy_usage']}"]
    if spot["rows"]:
        out.append(f"  其中现货部署 {spot['total']:.4f} U（不占交易所保证金）：")
        for c in rep["spot_coverage"]:
            cash = "问不到" if c["cashBal"] is None else f"{c['cashBal']:.6f}"
            mark = {True: "余额覆盖", False: "余额不足", None: "无法核验"}[c["covered"]]
            out.append(f"    - {c['symbol']:<16} {c['strategy']:<12} qty={c['quantity']:<10g} "
                       f"名义={c['notional']:.4f} cashBal={cash} ⇒ {mark}")
    else:
        out.append("  其中现货部署 0 U（无在管现货 open 行）")
    out.append(f"  [试算·未接线] 剔除现货后：strategy_used={wi['strategy_used_margin']:.4f} "
               f"delta={wi['delta']:+.4f} ok={wi['ok']}")
    if not live["ok"] and spot["total"] > 0 and wi["ok"]:
        out.append("  判定：**现货名义误计入保证金** ⇒ 对账恒失败（fail-closed，进攻性优化全跳过）。")
        out.append("        剔除现货即可通过，但 utilization_rate=used/equity 在现货部署下恒为 0，")
        out.append("        直接解除会让闲置资金加仓把已部署的现货当空仓 ⇒ 须同时改资金占用口径。")
        out.append("        口径变更属活体行为变更，待用户签字；本工具不改任何生产代码。")
    elif not live["ok"]:
        out.append("  判定：对账失败，但**不是**现货口径可解释的（剔除现货后仍失败）⇒ 另有缺口，须单独取证。")
    else:
        out.append("  判定：对账通过（当前无现货误计问题）。")
    return "\n".join(out)


def _offline_inputs() -> Dict[str, Any]:
    """无网络时退回 data/*.json 快照；快照缺失＝问不到，不得渲染成通过。"""
    state = json.loads((DATA / "capital_utilization_state.json").read_text(encoding="utf-8"))
    pos = json.loads((DATA / "position_state.json").read_text(encoding="utf-8"))
    risk = pos.get("account_risk") or {}
    used = safe_float(state.get("total_used"))
    avail = safe_float(state.get("total_available"))
    eq = safe_float(risk.get("total_equity"), safe_float(state.get("total_equity")))
    account_info = {"totalEq": eq, "details": [
        {"ccy": "USDT", "eq": avail, "availBal": avail, "frozenBal": 0.0}]}
    return {"account_info": account_info, "positions": [],
            "note": f"离线快照 capital_utilization_state@{state.get('timestamp')} "
                    f"used={used}（现货 cashBal 问不到）"}


def _unwrap_account(envelope: Any) -> Optional[Dict[str, Any]]:
    """OKX 把账户对象放在 data[0]。把信封当账户用会读出一排 0——那是假数据，不是空仓。

    取不到可用账户对象一律返回 None（＝问不到），调用方必须退出而不得渲染结论。
    """
    if not isinstance(envelope, dict) or str(envelope.get("code", "0")) != "0":
        return None
    data = envelope.get("data")
    acct = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if acct is None:
        return None
    if not (acct.get("details") or safe_float(acct.get("totalEq")) > 0):
        return None
    return acct


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="#134 只读保证金归属诊断")
    ap.add_argument("--offline", action="store_true", help="只用 data/*.json 快照，不发 REST")
    ap.add_argument("--db", default=None, help="账本路径（默认 data/trading.db，只读）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args(argv)

    records = read_open_records(args.db)
    if args.offline:
        src = _offline_inputs()
        account_info, positions, note = src["account_info"], src["positions"], src["note"]
    else:
        edc = _load_ops("exchange_drift_check.py", "edc_margin_check")
        okx = edc.Okx(edc._load_settings())
        account_info = _unwrap_account(okx.get("/api/v5/account/balance", auth=True))
        if account_info is None:
            print("❌ 账户余额问不到（REST 失败/信封为空）——不等于没有问题，不渲染结论")
            return 2
        pos_env = okx.get("/api/v5/account/positions", auth=True)
        positions = pos_env.get("data") if isinstance(pos_env, dict) else pos_env
        note = "实盘只读 REST /account/balance + /account/positions"

    rep = diagnose(records, account_info, positions if isinstance(positions, list) else [])
    rep["source"] = note
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"来源：{note}")
        print(render(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())