"""r136（E5）peak_repair 提案生成（只读交易面）：输出签字用提案 JSON。

背景：四峰并存（peak 759.347/effective 21.3298/engine_peak 461.2169/initial 21.5341），
引擎回撤按 461.22 分母 ≈95% ⇒ 每次 boot 重发 max_drawdown 暂停（死螺旋，r135 §1）。
历史峰值只经签字的 peak_repair 下移（r132 §4）；本脚本按基准 A（max(当前权益, 初始资本)）
生成提案，基准 B（流调整峰值）只作看板/归因展示口径。

读：data/risk_status.json（峰值族/当前权益/初始资本）、data/equity_monitor_state.json
    （外部流窗口）、data/trading.db::equity_curve（流调整峰值重建）。
写：仅提案 JSON（默认 docs/ops/peak_repair_proposal_YYYYMMDD.json）；
    不写 data/、不调交易所 API、不动任何交易状态。

用法：
  .venv/Scripts/python.exe scripts/ops/peak_repair_proposal.py            # 默认输出
  .venv/Scripts/python.exe scripts/ops/peak_repair_proposal.py --out <path>

签字流程（操作者）：
  1. 审阅提案 JSON 的 values/superseded/note；
  2. 把提案文件原样复制为 data/peak_repair.json（不动任何数字）；
  3. 追加签名块："signature": {"signed_by": "<签署人>", "signed_at": "<ISO 时间>"}；
  4. 下次签字启动时 boot 校验 proposal_sha256 并消费，归档＋journal＋risk_status.repair_id。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from risk.peak_repair import build_proposal  # noqa: E402

BASIS_A = "A_max_current_initial"
EVIDENCE = "docs/ops/_r132_flow_peak_reconcile.md"


def _f(v, default: float = 0.0) -> float:
    try:
        out = float(v)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _load_json(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_ts(s):
    s = str(s).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return datetime.fromisoformat(s)


def compute_flow_adjusted(equity_rows, flows) -> dict:
    """流调整口径（仅展示，r132 §3）：adjusted_t = equity_t − 截至 t 的累计净流。

    equity_rows: [(timestamp, total_equity)]；flows: [{timestamp, amount}]（签名为正入金/负出金）。
    返回 {peak, peak_ts, peak_raw_equity, current_adjusted, net_flow, anchor, flows_count, flows_digest}。
    """
    norm = sorted(({"timestamp": str(f["timestamp"]), "amount": float(f["amount"])}
                   for f in flows), key=lambda f: _parse_ts(f["timestamp"]))
    if not norm:
        return {"peak": 0.0, "peak_ts": "", "peak_raw_equity": 0.0, "current_adjusted": 0.0,
                "net_flow": 0.0, "anchor": "", "flows_count": 0, "flows_digest": ""}
    anchor = _parse_ts(norm[0]["timestamp"])
    net_total = sum(f["amount"] for f in norm)
    digest = hashlib.sha256(json.dumps(norm, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=False).encode("utf-8")).hexdigest()
    rows = sorted(((_parse_ts(ts), float(eq)) for ts, eq in equity_rows), key=lambda r: r[0])

    fi, net = 0, 0.0
    best = -math.inf
    best_ts, best_raw, last_eq = None, 0.0, 0.0
    for ts, eq in rows:
        if ts < anchor:
            last_eq = eq
            continue
        while fi < len(norm) and _parse_ts(norm[fi]["timestamp"]) <= ts:
            net += norm[fi]["amount"]
            fi += 1
        adj = eq - net
        if adj > best:
            best, best_ts, best_raw = adj, ts, eq
        last_eq = eq
    return {
        "peak": round(best, 4),
        "peak_ts": best_ts.isoformat() if best_ts else "",
        "peak_raw_equity": round(best_raw, 4),
        "current_adjusted": round(last_eq - net_total, 4),
        "net_flow": round(net_total, 4),
        "anchor": norm[0]["timestamp"],
        "flows_count": len(norm),
        "flows_digest": digest,
    }


def _equity_curve_rows() -> list:
    conn = sqlite3.connect(f"file:{ROOT / 'data' / 'trading.db'}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        cur.execute("SELECT timestamp, total_equity FROM equity_curve ORDER BY timestamp")
        return [(r[0], r[1]) for r in cur.fetchall()]
    finally:
        conn.close()


def build() -> dict:
    risk = _load_json(ROOT / "data" / "risk_status.json")
    monitor = _load_json(ROOT / "data" / "equity_monitor_state.json")
    current = _f(risk.get("current_equity"))
    initial = _f(risk.get("initial_capital"))
    if current <= 0 or initial <= 0:
        raise SystemExit(f"risk_status 缺有效 current_equity/initial_capital: {current}/{initial}")
    target = round(max(current, initial), 4)
    superseded = {k: round(_f(risk.get(k)), 4)
                  for k in ("peak_equity", "effective_peak", "engine_peak_equity")}
    flow_adjusted = compute_flow_adjusted(
        _equity_curve_rows(), monitor.get("recent_external_flows") or [])
    values = {"peak_equity": target, "effective_peak": target, "engine_peak_equity": target}
    note = (
        f"2026-12-08 signed repair r136 (basis A=max(current,initial)): historical peaks "
        f"(909.50/882.30/{superseded['peak_equity']:.2f}/{superseded['engine_peak_equity']:.2f}) "
        f"predate flow separation (11-22) and mix external principal/manual PnL; "
        f"engine-attributed equity is above initial capital; flow-adjusted peak "
        f"{flow_adjusted['peak']:.2f} kept display-only; evidence {EVIDENCE} + _r135_b4_risk_treasury.md"
    )
    return build_proposal(
        basis=BASIS_A,
        values=values,
        superseded=superseded,
        note=note,
        evidence=EVIDENCE,
        inputs={
            "current_equity": round(current, 4),
            "initial_capital": round(initial, 4),
            "equity_monitor_last_known": round(_f(monitor.get("last_known_equity")), 4),
            "current_equity_sources": {
                "risk_status": round(current, 4),
                "equity_monitor": round(_f(monitor.get("last_known_equity")), 4),
            },
        },
        flow_adjusted=flow_adjusted,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成签字用 peak_repair 提案（只读交易面）")
    parser.add_argument("--out", default="", help="输出路径（默认 docs/ops/peak_repair_proposal_YYYYMMDD.json）")
    args = parser.parse_args(argv)

    proposal = build()
    out = Path(args.out) if args.out else (
        ROOT / "docs" / "ops" / f"peak_repair_proposal_{datetime.now():%Y%m%d}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")

    fa = proposal["flow_adjusted"]
    print(f"[proposal] {out}")
    print(f"  basis={proposal['basis']} values={proposal['values']}")
    print(f"  superseded={proposal['superseded']}")
    print(f"  flow_adjusted(display-only): peak={fa['peak']}@{fa['peak_ts']} "
          f"current_adj={fa['current_adjusted']} net_flow={fa['net_flow']} "
          f"flows={fa['flows_count']}")
    print(f"  proposal_sha256={proposal['proposal_sha256']}")
    print("  签字 = 原样复制为 data/peak_repair.json，仅追加 signature{signed_by,signed_at} 块；"
          "boot 校验 hash 后消费并归档。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
