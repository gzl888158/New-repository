# -*- coding: utf-8 -*-
r"""一键导出「信号→闸门→委托→L0」举证（只读，不改任何状态）。

= 为什么要它 =
链路指令第 4 步要求「所有切换、放行、下单、拒绝全部可导出举证」。实况是举证分在
三处：漏斗行在 `logs/trading_*.log`、委托终态在 `data/orders.db`、L0/授权决策在
`data/control_audit.jsonl`。逐信号写审计要动 `signal_processor` 热路径（#401，须签字），
本文件先把「导出」这一步做成一条命令，不动任何判据。

= 只读纪律 =
DB 一律 `file:...?mode=ro`；输出只写到 `--out`（默认 `docs/ops/evidence_<date>.json`），
不碰 `data/`；`utils.status_file` 在 pytest 下返回 None，故测试不会读到实盘文件。

= 用法 =
    ./.venv/Scripts/python.exe scripts/export_evidence.py
    ./.venv/Scripts/python.exe scripts/export_evidence.py --since 12:27:50 --until 13:30:00
    ./.venv/Scripts/python.exe scripts/export_evidence.py --date 2026-11-25 --out /tmp/e.json
"""
from __future__ import annotations

import argparse
import collections
import datetime as _dt
import glob
import json
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_RE_FUNNEL = re.compile(
    r"(?P<t>\d\d:\d\d:\d\d)\.\d+.*?\[FUNNEL\] (?P<kind>pass|reject)"
    r"(?: symbol=(?P<symbol>\S+))?(?: strategy=(?P<strategy>\S+))?"
    r"(?: direction=(?P<direction>\S+))?(?: gate=(?P<gate>\S+))?(?: reason=(?P<reason>\S+))?"
)
_RE_GATE = re.compile(
    r"(?P<t>\d\d:\d\d:\d\d)\.\d+.*trading gate (?P<state>OPENED|CLOSED)(?:: (?P<reason>\S+))?"
)
_RE_STALE = re.compile(r"Price stale|Ignoring stale ticker")


def _epoch_of(day: str, hms: str) -> float:
    return _dt.datetime.strptime(f"{day} {hms}", "%Y-%m-%d %H:%M:%S").timestamp()


def _read_lines(paths):
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    yield path, line
        except OSError:
            continue


def funnel(log_paths, since, until):
    """漏斗逐层计数：每一层拒了多少、因为什么、放行多少。"""
    rejects = collections.Counter()
    by_strategy = collections.Counter()
    passes = 0
    events = []
    for _path, line in _read_lines(log_paths):
        m = _RE_FUNNEL.search(line)
        if not m:
            continue
        t = m.group("t")
        if not (since <= t <= until):
            continue
        if m.group("kind") == "pass":
            passes += 1
            events.append({"t": t, "kind": "pass", "symbol": m.group("symbol"),
                           "strategy": m.group("strategy"), "direction": m.group("direction")})
        else:
            key = f"{m.group('gate')}/{m.group('reason')}"
            rejects[key] += 1
            by_strategy[m.group("strategy") or "?"] += 1
    return {"reject_total": sum(rejects.values()), "pass_total": passes,
            "by_gate_reason": dict(rejects.most_common()),
            "by_strategy": dict(by_strategy.most_common()), "events": events}


def gate(log_paths, since, until, day=""):
    """交易闸门开关事件，并按关因统计累计停单秒数（CLOSED→下一次 OPENED）。"""
    events = []
    for _path, line in _read_lines(log_paths):
        m = _RE_GATE.search(line)
        if m and since <= m.group("t") <= until:
            events.append({"t": m.group("t"), "state": m.group("state"),
                           "reason": m.group("reason") or ""})
    closed_by_reason = collections.Counter()
    seconds_by_reason = collections.Counter()
    pending = None
    for ev in events:
        if ev["state"] == "CLOSED" and pending is None:
            pending = ev
            closed_by_reason[ev["reason"] or "?"] += 1
        elif ev["state"] == "OPENED" and pending is not None:
            try:
                delta = _epoch_of(day, ev["t"]) - _epoch_of(day, pending["t"])
            except ValueError:
                delta = 0.0
            seconds_by_reason[pending["reason"] or "?"] += round(max(0.0, delta), 1)
            pending = None
    if pending is not None:
        seconds_by_reason[pending["reason"] or "?"] = None  # 窗口结束时仍关着，秒数未知
    return {"events": events, "close_count": sum(closed_by_reason.values()),
            "closed_by_reason": dict(closed_by_reason),
            "closed_seconds_by_reason": dict(seconds_by_reason)}


def stale(log_paths, since, until):
    n = 0
    for _path, line in _read_lines(log_paths):
        m = re.match(r"\S+ (?P<t>\d\d:\d\d:\d\d)", line)
        if m and since <= m.group("t") <= until and _RE_STALE.search(line):
            n += 1
    return n


def orders(db_path, day, since, until):
    """委托终态：按 status 计数，并列出窗口内每一笔的死因。"""
    out = {"available": os.path.exists(db_path), "by_status": {}, "rows": []}
    if not out["available"]:
        return out
    lo = _epoch_of(day, since)
    hi = _epoch_of(day, until)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for status, cnt in con.execute(
            "select status, count(*) from orders where create_time between ? and ? group by status",
            (lo, hi),
        ):
            out["by_status"][status] = cnt
        for ts, sym, side, status, strat, qty, px, rej in con.execute(
            "select create_time, symbol, side, status, strategy, quantity, price, reject_reason"
            " from orders where create_time between ? and ? order by create_time",
            (lo, hi),
        ):
            out["rows"].append({
                "t": _dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S"),
                "symbol": sym, "side": side, "status": status, "strategy": strat,
                "notional": round((qty or 0) * (px or 0), 4), "reject_reason": rej,
            })
    finally:
        con.close()
    return out


def jsonl_rows(path, since, until):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            ts = row.get("ts")
            if isinstance(ts, (int, float)):
                t = _dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
                if since <= t <= until:
                    row["t"] = t
                    rows.append(row)
    return rows


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_proof():
    """读侧装载证明（`utils.boot_fingerprint.read_boot_fingerprint`，只读比对 HEAD/工作树）。

    注意：干净停栈时 `data/boot_fingerprint.json` **不会**带 `stop_inflight_*` 字段
    （`utils/stop_inflight_census.py:159` 对 `inflight_count==0` 刻意静默）。普查的正证是
    `stop_inflight.json` 本身，别把「指纹里没有该字段」读成普查没跑，也别反过来把它当普查证据。
    """
    try:
        from utils.boot_fingerprint import read_boot_fingerprint

        fp = read_boot_fingerprint()
        return {k: fp.get(k) for k in ("commit", "current_commit", "matches_head", "tree_clean",
                                       "tree_digest", "tree_now_digest", "tree_matches_boot",
                                       "dirty_count", "dirty_py", "config_dirty", "load_proof_complete",
                                       "gaps", "state")}
    except Exception as exc:  # 举证面不得影响任何交易面（#288 纪律）
        return {"error": f"{type(exc).__name__}: {exc}"}


def build(date, since, until, root=ROOT):
    day = date
    logs = sorted(glob.glob(os.path.join(root, "logs", f"trading_{day}.log")))
    data = os.path.join(root, "data")
    boot = _load_json(os.path.join(data, "boot_fingerprint.json")) or {}
    census = _load_json(os.path.join(data, "stop_inflight.json")) or {}
    audit = jsonl_rows(os.path.join(data, "control_audit.jsonl"), since, until)
    return {
        "meta": {
            "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "date": day, "window": [since, until], "log_files": [os.path.basename(p) for p in logs],
            "git_head": _git_head(root), "read_only": True,
            "directive_note": "链路指令第 4 步举证导出；未改动任何闸门/阈值/超时",
        },
        "boot_fingerprint": boot,
        "load_proof": load_proof(),
        "stop_inflight_census": census,
        "funnel": funnel(logs, since, until),
        "trading_gate": gate(logs, since, until, day),
        "stale_ticker_lines": stale(logs, since, until),
        "orders": orders(os.path.join(data, "orders.db"), day, since, until),
        "control_audit": {"count": len(audit), "by_action": dict(collections.Counter(
            r.get("action", "?") for r in audit)), "rows": audit},
    }


def _git_head(root):
    try:
        with os.popen(f'git -C "{root}" rev-parse --short HEAD 2>nul') as fh:
            return fh.read().strip()
    except OSError:
        return ""


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出信号链路举证（只读）")
    ap.add_argument("--date", default=_dt.date.today().isoformat())
    ap.add_argument("--since", default="00:00:00")
    ap.add_argument("--until", default="23:59:59")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    dossier = build(args.date, args.since, args.until)
    out = args.out or os.path.join(ROOT, "docs", "ops", f"evidence_{args.date}.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(dossier, fh, ensure_ascii=False, indent=2, sort_keys=False)
    f = dossier["funnel"]
    print(f"举证已导出 → {out}")
    print(f"  漏斗：拒 {f['reject_total']} / 放行 {f['pass_total']}"
          f"；闸门关 {dossier['trading_gate']['close_count']} 次"
          f"；陈旧价行 {dossier['stale_ticker_lines']}")
    print(f"  委托：{dossier['orders']['by_status']}；审计行 {dossier['control_audit']['count']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
