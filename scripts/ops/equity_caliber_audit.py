"""r135 权益口径审计（只读）：权益/峰值/暂停账本的多源一致性体检。

背景（#502/#524 族）：同一时刻的「权益」在不同组件各有读数——风控快照
`data/risk_status.json`、EquityMonitor `data/equity_monitor_state.json`、AGI 感知
`data/agi_orchestrator_state.json::perception.equity`、历史库 `trading.db::account_history`。
峰值族更是四值并存（peak/effective/engine_peak/initial）。本脚本只读全部来源、输出
一张口径表与一致性 findings，不写任何文件、不调交易所 API——是 B4「单一 Equity
Ledger」落地前的基线与落地后的漂移监控工具（设计见 `docs/ops/_r135_b4_risk_treasury.md`）。

用途：
  .venv/Scripts/python.exe scripts/ops/equity_caliber_audit.py           # 文本报告
  .venv/Scripts/python.exe scripts/ops/equity_caliber_audit.py --json    # JSON
退出码：0=无 critical；1=存在 critical finding（仍为只读，不影响任何交易面）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]

CURRENT_TOLERANCE = 0.005   # 当前权益多源分歧容忍 0.5%
STALE_PEAK_RATIO = 5.0      # 峰值 > 当前权益 ×5 视为陈旧峰值族（死螺旋判据）
LEDGER_STALE_S = 60.0       # r138（E1）：ledger 超过 60s 未更新 → stale warning


def _f(v: Any, default: float = 0.0) -> float:
    try:
        out = float(v)
        return out if out == out and abs(out) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def collect_account_history_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """rows: [{"total_equity": float, "timestamp": str}]（无需预排序）。"""
    stats: Dict[str, Any] = {"n": len(rows), "max": 0.0, "max_ts": "", "latest": 0.0,
                             "latest_ts": "", "ts_formats": []}
    if not rows:
        return stats
    parsed = []
    for r in rows:
        ts = str(r.get("timestamp") or "")
        parsed.append((ts, _f(r.get("total_equity"))))
    parsed.sort(key=lambda p: p[0])
    stats["latest_ts"], stats["latest"] = parsed[-1]
    top = max(parsed, key=lambda p: p[1])
    stats["max_ts"], stats["max"] = top
    formats = sorted({"iso_t" if "T" in ts else "space" for ts, _ in parsed})
    stats["ts_formats"] = formats
    return stats


def build_report(risk_status: Dict[str, Any], equity_monitor: Dict[str, Any],
                 agi_state: Dict[str, Any],
                 account_history: List[Dict[str, Any]],
                 ledger: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    perception = agi_state.get("perception") or {}
    eq_status = perception.get("equity_status") or {}
    hist = collect_account_history_stats(account_history)

    calibers: List[Dict[str, Any]] = [
        {"source": "risk_status", "field": "current_equity", "value": _f(risk_status.get("current_equity"))},
        {"source": "risk_status", "field": "engine_equity", "value": _f(risk_status.get("engine_equity"))},
        {"source": "risk_status", "field": "peak_equity", "value": _f(risk_status.get("peak_equity"))},
        {"source": "risk_status", "field": "effective_peak", "value": _f(risk_status.get("effective_peak"))},
        {"source": "risk_status", "field": "engine_peak_equity", "value": _f(risk_status.get("engine_peak_equity"))},
        {"source": "risk_status", "field": "initial_capital", "value": _f(risk_status.get("initial_capital"))},
        {"source": "equity_monitor", "field": "peak_equity", "value": _f(equity_monitor.get("peak_equity"))},
        {"source": "equity_monitor", "field": "last_known_equity", "value": _f(equity_monitor.get("last_known_equity"))},
        {"source": "agi", "field": "equity", "value": _f(perception.get("equity"))},
        {"source": "agi", "field": "equity_status.peak_equity", "value": _f(eq_status.get("peak_equity"))},
        {"source": "account_history", "field": "max", "value": hist["max"]},
        {"source": "account_history", "field": "latest", "value": hist["latest"]},
    ]

    ledger_view: Dict[str, Any] = {"present": bool(isinstance(ledger, dict) and ledger)}
    if ledger_view["present"]:
        ledger_view.update({
            "account_equity": _f(ledger.get("account_equity")),
            "engine_equity": _f(ledger.get("engine_equity")),
            "ts": ledger.get("ts"),
            "revision": ledger.get("revision"),
        })
        calibers.append({"source": "ledger", "field": "account_equity",
                         "value": ledger_view["account_equity"]})
        calibers.append({"source": "ledger", "field": "engine_equity",
                         "value": ledger_view["engine_equity"]})

    # engine_equity 按设计即与账户口径不同（外部资金流排除后的引擎基准），
    # 只作为 caliber 陈列，不参与「当前权益一致性」判定。
    currents = {
        "risk_status.current_equity": _f(risk_status.get("current_equity")),
        "equity_monitor.last_known_equity": _f(equity_monitor.get("last_known_equity")),
        "agi.equity": _f(perception.get("equity")),
        "account_history.latest": hist["latest"],
    }
    if ledger_view["present"]:
        currents["ledger.account_equity"] = ledger_view["account_equity"]
    currents = {k: v for k, v in currents.items() if v > 0}

    return {
        "schema": "equity_caliber_audit.v1",
        "calibers": calibers,
        "currents": currents,
        "account_history": hist,
        "ledger": ledger_view,
        "pause": {
            "is_paused": bool(risk_status.get("is_paused")),
            "pause_reason": risk_status.get("pause_reason"),
            "pause_owner": risk_status.get("pause_owner"),
            "pause_time": risk_status.get("pause_time"),
            "resume_receipt_if_requested": risk_status.get("resume_receipt_if_requested"),
        },
        "last_update": risk_status.get("last_update"),
    }


def audit_findings(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    currents = {k: v for k, v in (report.get("currents") or {}).items() if v > 0}
    if len(currents) >= 2:
        lo = min(currents.values())
        hi = max(currents.values())
        spread = (hi - lo) / lo if lo > 0 else 0.0
        if spread > CURRENT_TOLERANCE:
            findings.append({
                "code": "current_equity_divergence", "severity": "critical",
                "detail": f"当前权益多源分歧 {spread:.2%} > {CURRENT_TOLERANCE:.1%}: "
                          f"{ {k: round(v, 4) for k, v in currents.items()} }",
            })

    pause = report.get("pause") or {}
    current = currents.get("risk_status.current_equity") \
        or (max(currents.values()) if currents else 0.0)
    stale_peaks = {}
    for c in report.get("calibers") or []:
        if c["field"] in ("peak_equity", "effective_peak", "engine_peak_equity") \
                and c["source"] == "risk_status" and c["value"] > 0 \
                and current > 0 and c["value"] > current * STALE_PEAK_RATIO:
            stale_peaks[c["field"]] = round(c["value"], 2)
    if stale_peaks and pause.get("is_paused"):
        findings.append({
            "code": "stale_peak_blocks_resume", "severity": "critical",
            "detail": f"陈旧峰值族 {stale_peaks} 相对当前 {current:.2f} 超 {STALE_PEAK_RATIO:g}×，"
                      f"暂停 owner={pause.get('pause_owner')}——每 boot 将按该分母重新触发回撤暂停，"
                      f"恢复须先走 peak_repair 签字流程（B4 设计 §5）",
        })

    if pause.get("is_paused") and not pause.get("pause_time"):
        findings.append({
            "code": "pause_time_missing", "severity": "warning",
            "detail": f"is_paused=true 但 pause_time=null（owner={pause.get('pause_owner')}）——"
                      f"部分处置路径未落暂停时刻，暂停账本不完整",
        })

    hist = report.get("account_history") or {}
    if len(hist.get("ts_formats") or []) > 1:
        findings.append({
            "code": "account_history_ts_mixed", "severity": "warning",
            "detail": f"account_history 时间戳混用格式 {hist['ts_formats']}（{hist['n']} 行）——"
                      f"时间窗查询/排序须先归一",
        })

    # r138（E1）：单一 Equity Ledger 漂移监控——双写期读方全部 observe-only，
    # 本组 findings 是「旧源 vs ledger」一致性的唯一告警出口。
    ledger = report.get("ledger") or {}
    risk_current = _f((report.get("currents") or {}).get("risk_status.current_equity"))
    if ledger.get("present"):
        led_eq = _f(ledger.get("account_equity"))
        if risk_current > 0 and led_eq > 0:
            drift = abs(led_eq - risk_current) / risk_current
            if drift > CURRENT_TOLERANCE:
                findings.append({
                    "code": "equity_ledger_drift", "severity": "critical",
                    "detail": f"ledger 双写漂移 {drift:.2%} > {CURRENT_TOLERANCE:.1%}："
                              f"ledger.account_equity={led_eq:.4f} vs "
                              f"risk_status.current_equity={risk_current:.4f}（rev={ledger.get('revision')}）",
                })
        age = None
        try:
            age = (datetime.now() - datetime.fromisoformat(str(ledger.get("ts")))).total_seconds()
        except (ValueError, TypeError):
            age = None
        if age is None or age > LEDGER_STALE_S:
            findings.append({
                "code": "equity_ledger_stale", "severity": "warning",
                "detail": f"ledger 超龄（age={age if age is None else round(age, 1)}s > "
                          f"{LEDGER_STALE_S:g}s，ts={ledger.get('ts')}）——写方 tick 中断或未装载",
            })
    elif risk_current > 0:
        findings.append({
            "code": "equity_ledger_missing", "severity": "warning",
            "detail": "risk_status 有当前权益但 data/equity_ledger.json 缺失——"
                      "E1 双写未装载（装载后每 5s tick 应产出一行）",
        })
    return findings


def _collect_live() -> tuple:
    risk = _load_json(ROOT / "data" / "risk_status.json")
    monitor = _load_json(ROOT / "data" / "equity_monitor_state.json")
    agi = _load_json(ROOT / "data" / "agi_orchestrator_state.json")
    ledger = _load_json(ROOT / "data" / "equity_ledger.json")
    rows: List[Dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{ROOT / 'data' / 'trading.db'}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute("SELECT total_equity, timestamp FROM account_history "
                    "ORDER BY id DESC LIMIT 50000")
        rows = [{"total_equity": r[0], "timestamp": r[1]} for r in cur.fetchall()]
        conn.close()
    except sqlite3.Error as e:
        print(f"account_history read failed: {e}", file=sys.stderr)
    return risk, monitor, agi, rows, ledger


def _print_text(report: Dict[str, Any], findings: List[Dict[str, Any]]) -> None:
    print("[calibers]")
    for c in report["calibers"]:
        print(f"  {c['source']:>16}.{c['field']:<28} = {c['value']:.4f}")
    hist = report["account_history"]
    print(f"\n[account_history] n={hist['n']} max={hist['max']:.2f}@{hist['max_ts']} "
          f"latest={hist['latest']:.2f}@{hist['latest_ts']} formats={hist['ts_formats']}")
    pause = report["pause"]
    print(f"\n[pause] is_paused={pause['is_paused']} owner={pause['pause_owner']} "
          f"reason={pause['pause_reason']!r} pause_time={pause['pause_time']} "
          f"resume={pause['resume_receipt_if_requested']}")
    led = report.get("ledger") or {}
    if led.get("present"):
        print(f"\n[ledger] account={led.get('account_equity'):.4f} "
              f"engine={led.get('engine_equity'):.4f} rev={led.get('revision')} ts={led.get('ts')}")
    else:
        print("\n[ledger] absent（E1 双写未装载或尚未 tick）")
    print(f"\n[findings] n={len(findings)}")
    for f in findings:
        print(f"  [{f['severity']:>8}] {f['code']}: {f['detail']}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="权益口径审计（只读）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    risk, monitor, agi, rows, ledger = _collect_live()
    report = build_report(risk, monitor, agi, rows, ledger=ledger)
    findings = audit_findings(report)
    if args.json:
        print(json.dumps({"report": report, "findings": findings},
                         ensure_ascii=False, indent=2))
    else:
        _print_text(report, findings)
    return 1 if any(f["severity"] == "critical" for f in findings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
