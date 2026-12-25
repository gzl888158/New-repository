"""r203: 把 XRP 外部超额平仓的 quantity_overclaim 隔离定性为「外部超额除外」。

事实链（只读 REST + 账本核验，见 docs/ops/_r203_xrp_external_excess_reclaim.out）：
  1. 2026-12-25 15:31:02 场地出现手动单 ord=4217170026744754177（clOrdId 为空，非 okxqt），
     buy limit 14.84 张 @0.8146、lever 20 ⇒ 1484 币，把 XRP 净仓从 7 币抬到 1491 币；
     引擎台账 `_open_positions` 仍只有 7 币。
  2. 引擎 contract_risk 把杠杆 20x→5x 后，单品种保证金占比 99.34% → 触发 25% 上限，
     市价 reduceOnly 卖出 11.16 张（=1116 币，ord=4217171994141765633）。
  3. 台账 open record 只剩 7 币 ⇒ 1116 > 7 是**真实超领**，`_apply_new_fill` 隔离正确
     （data/fill_ledger_runtime.py:306-312），该笔 -1.0238 gross / 0.4540 fee 无法归属到任何在册 record。

处置口径（对齐 r256 外部仓除外）：
  - 不在 trades / trade_records / ledger_trade_links 写入任何金额；
  - 把 ledger_quarantine 的证据行 resolved=1、resolution_code=EXTERNAL_EXCESS_REDUCE；
  - 把 authoritative_fill_ledger 该 claim 由 quarantined 改判 excluded_external
    （沿用 r254 引入 'reversed' 的同类先例），留 quarantine_reason=external_excess_reduce。

用法：
    python scripts/ops/r203_resolve_xrp_external_excess.py            # 只读预检
    python scripts/ops/r203_resolve_xrp_external_excess.py --apply    # 执行（写 quarantine 证据行）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "trading.db"
EVIDENCE_REF = "docs/ops/_r203_xrp_external_excess_reclaim.out"
ACTOR = "scripts/ops/r203_resolve_xrp_external_excess.py"
SYMBOL = "XRP-USDT-SWAP"
CLAIM_KEY = "okx_fill:4217171994141765633:979596982"
QKEY = CLAIM_KEY + ":quantity_overclaim"
ORD_REDUCE = "4217171994141765633"
ORD_MANUAL_BUY = "4217170026744754177"
ORD_RECLAIM = "4217212218221768706"
RECORD_ID = "4217045700896862209"
LEDGER_QTY = 7.0
CLAIM_COINS = 1116.0
CLAIM_CONTRACTS = 11.16
GROSS = -1.0237859154929807
FEE = 0.4540446
RES_CODE = "EXTERNAL_EXCESS_REDUCE"
UNTOUCHED = ("trades", "trade_records", "ledger_trade_links", "trade_lifecycle_snapshots")


def _rows(c: sqlite3.Connection, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    return [dict(r) for r in c.execute(sql, params).fetchall()]


def read_state(c: sqlite3.Connection) -> Dict[str, Any]:
    c.row_factory = sqlite3.Row
    return {
        "claim": (_rows(c, "select * from authoritative_fill_ledger where claim_key=?",
                         (CLAIM_KEY,)) or [None])[0],
        "quarantine": (_rows(c, "select * from ledger_quarantine where quarantine_key=?",
                             (QKEY,)) or [None])[0],
        "record": (_rows(c, "select id,status,quantity,pnl,fees,exit_reason from trade_records "
                            "where id=?", (RECORD_ID,)) or [None])[0],
        "trade": (_rows(c, "select trade_id,pnl_usdt,fees,quantity from trades where "
                           "trade_id=? order by rowid desc limit 1", (RECORD_ID,)) or [None])[0],
        "unresolved": c.execute(
            "select count(*) from ledger_quarantine where resolved=0").fetchone()[0],
        "status_counts": {r["status"]: r["n"] for r in _rows(
            c, "select status,count(*) n from authoritative_fill_ledger group by status")},
    }


def fingerprints(c: sqlite3.Connection) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for t in UNTOUCHED:
        h = hashlib.sha256()
        for r in _rows(c, f'select rowid as __rowid,* from "{t}" order by rowid'):
            h.update(json.dumps(r, ensure_ascii=False, sort_keys=True,
                                default=str, separators=(",", ":")).encode())
            h.update(b"\n")
        out[t] = h.hexdigest()
    return out


def baseline_problems(s: Dict[str, Any]) -> List[str]:
    cl, q, rec = s["claim"], s["quarantine"], s["record"]
    if not cl or not q:
        return ["missing claim/quarantine row"]
    checks = [
        (cl["symbol"] == SYMBOL and cl["ord_id"] == ORD_REDUCE and cl["trade_id"] == "979596982",
         "claim identity"),
        (cl["status"] == "quarantined" and cl["quarantine_reason"] == "quantity_overclaim",
         "claim quarantined baseline"),
        (abs(float(cl["coin_qty"]) - CLAIM_COINS) < 1e-9
         and abs(float(cl["contracts"]) - CLAIM_CONTRACTS) < 1e-9,
         "claim coin/contract split"),
        (abs(float(cl["gross_pnl"]) - GROSS) < 1e-9 and abs(float(cl["fee"]) - FEE) < 1e-9,
         "claim amounts"),
        (cl["applied_trade_id"] == "" and cl["trade_record_id"] == "", "claim unattributed"),
        (q["resolved"] == 0 and q["reason"] == "quantity_overclaim"
         and q["claim_key"] == CLAIM_KEY and q["symbol"] == SYMBOL, "quarantine row baseline"),
        (rec is not None and abs(float(rec["quantity"]) - LEDGER_QTY) < 1e-9,
         "ledger-known record quantity"),
    ]
    return [name for ok, name in checks if not ok]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="r203 XRP 外部超额平仓定性")
    ap.add_argument("--apply", action="store_true", help="写入 quarantine 证据行")
    args = ap.parse_args(argv)

    raw = (ROOT / EVIDENCE_REF).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    c = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        before = read_state(c)
        fp_before = fingerprints(c)
    finally:
        c.close()
    bad = baseline_problems(before)
    if bad and before["claim"] and before["claim"]["status"] == "excluded_external":
        print("already_resolved")
        return 0
    if bad:
        print("BASELINE_REFUSED:", ", ".join(bad))
        return 2

    external_coins = CLAIM_COINS - LEDGER_QTY
    evidence = {
        "schema": "r203_external_excess_exclusion.v1",
        "evidence_ref": EVIDENCE_REF,
        "evidence_sha256": sha,
        "no_amounts_written": True,
        "symbol": SYMBOL,
        "claim_key": CLAIM_KEY,
        "ord_id": ORD_REDUCE,
        "trade_id": "979596982",
        "claim_coins": CLAIM_COINS,
        "claim_contracts": CLAIM_CONTRACTS,
        "ct_val_coins_per_contract": 100,
        "ledger_known_coins": LEDGER_QTY,
        "external_excess_coins": external_coins,
        "gross_pnl_not_booked": GROSS,
        "fee_not_booked": FEE,
        "manual_buy_ord_id": ORD_MANUAL_BUY,
        "manual_buy_clordid": "",
        "reclaim_ord_id": ORD_RECLAIM,
        "unit_mismatch_hypothesis": "refuted: coin_qty=1116 == 11.16 contracts x ctVal 100",
        "resolution": "external operator fill inflated venue net; engine reduce of the "
                      "excess cannot be attributed to any in-ledger record; amounts stay "
                      "out of trades/trade_records",
    }
    report = {"status": "ready_for_apply" if not args.apply else "", "changed": False,
              "evidence_sha256": sha, "evidence": evidence,
              "baseline": {"claim_status": before["claim"]["status"],
                           "unresolved": before["unresolved"],
                           "status_counts": before["status_counts"],
                           "record_quantity": before["record"]["quantity"]}}
    if not args.apply:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0

    now = time.time()
    c = sqlite3.connect(str(DB), timeout=20)
    try:
        c.row_factory = sqlite3.Row
        with c:
            # 口径同 AuthoritativeFillLedger.resolve_quarantine：无 code + 无证据不得清除。
            cur = c.execute(
                "update ledger_quarantine set resolved=1,resolved_at=?,resolution_code=?,"
                "resolution_ref=?,resolved_by=?,evidence_json=? "
                "where quarantine_key=? and resolved=0",
                (now, RES_CODE, EVIDENCE_REF, ACTOR,
                 json.dumps(evidence, ensure_ascii=False, sort_keys=True), QKEY))
            if cur.rowcount != 1:
                raise RuntimeError(f"quarantine resolve rowcount={cur.rowcount}")
            cur = c.execute(
                "update authoritative_fill_ledger set status='excluded_external',"
                "quarantine_reason='external_excess_reduce',updated_at=? "
                "where claim_key=? and status='quarantined'", (now, CLAIM_KEY))
            if cur.rowcount != 1:
                raise RuntimeError(f"claim relabel rowcount={cur.rowcount}")
        after = read_state(c)
        fp_after = fingerprints(c)
    finally:
        c.close()

    problems = []
    if after["claim"]["status"] != "excluded_external":
        problems.append("claim status not excluded_external")
    if after["quarantine"]["resolved"] != 1 or after["quarantine"]["resolution_code"] != RES_CODE:
        problems.append("quarantine not resolved with code")
    if after["unresolved"] != 0:
        problems.append(f"unresolved={after['unresolved']}")
    for t in UNTOUCHED:
        if fp_before[t] != fp_after[t]:
            problems.append(f"unrelated table changed: {t}")
    if problems:
        print("POST_VERIFY_FAILED:", ", ".join(problems))
        return 4
    report.update({"status": "resolved", "changed": True,
                   "after": {"unresolved": after["unresolved"],
                             "status_counts": after["status_counts"],
                             "record_quantity": after["record"]["quantity"],
                             "record_pnl": after["record"]["pnl"]}})
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
