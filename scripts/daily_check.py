"""每日自动化检查脚本

每天 09:00 由 Windows 任务计划程序触发，产出 data/reports/daily_check_YYYY-MM-DD.md。
检查范围：引擎健康 / 日志错误 / PnL 与持仓 / 策略信号与拒绝原因，
外加两个只读观测区块（第 5 资金费率套保、第 6 AGI 行情判断记分板）——
观测区块恒不计入健康判定与退出码，攒样本用；判定口径见各自函数 docstring。
设计原则：fail-soft（每个区块独立 try），最终产出可读报告；引擎宕机时退出码非 0。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
HEALTH_URL = "http://127.0.0.1:8080/api/health"
HTTP_TIMEOUT = 8

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _iter_log_lines(log_path: Path) -> Iterator[str]:
    """#238: 日志轮转后 .log 被压成 .log.zip，窗谓词必须同时读明文与 zip，否则跨轮转窗口静默漏读整段。"""
    if log_path.suffix == ".zip":
        with zipfile.ZipFile(log_path) as zf:
            for name in zf.namelist():
                with zf.open(name) as fh:
                    for raw in fh:
                        yield raw.decode("utf-8", errors="replace")
    else:
        with log_path.open(encoding="utf-8", errors="replace") as fh:
            yield from fh


def _load_token() -> str:
    """与 dashboard.context.get_auth_token 同源：env DASHBOARD_TOKEN 优先，否则 config.dashboard.token。"""
    import os
    tok = os.getenv("DASHBOARD_TOKEN")
    if tok:
        return tok
    try:
        import yaml  # type: ignore
        cfg = yaml.safe_load((REPO_ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
        return (cfg.get("dashboard", {}) or {}).get("token", "") or ""
    except Exception:
        return ""


def _http_get(url: str) -> Optional[Dict[str, Any]]:
    req = urllib.request.Request(url)
    if _AUTH_TOKEN:
        req.add_header("Authorization", f"Bearer {_AUTH_TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


_AUTH_TOKEN = _load_token()


def section_health() -> Dict[str, Any]:
    """引擎健康：health 接口 + 心跳文件。"""
    out: Dict[str, Any] = {"ok": False, "lines": []}
    health = _http_get(HEALTH_URL)
    if health is None:
        out["lines"].append("❌ /api/health 不可达（引擎可能宕机）")
        return out
    out["lines"].append(f"status={health.get('status')}  trading_engine={health.get('trading_engine')}  "
                        f"watchdog_phase={health.get('watchdog_phase')}  "
                        f"heartbeat_age={health.get('heartbeat_age_seconds')}s  "
                        f"restart_count={health.get('restart_count')}")
    hb = _read_json(REPO_ROOT / "data" / "heartbeat.json")
    if hb:
        out["lines"].append(f"心跳 PID={hb.get('pid')}  uptime={hb.get('uptime_seconds')}s  "
                            f"threads={hb.get('thread_count')}  status={hb.get('status')}")
    out["ok"] = health.get("status") == "ok" and health.get("trading_engine") == "healthy"
    return out


def section_logs(since: datetime) -> Dict[str, Any]:
    """扫描最近 24h 日志，聚合 ERROR/CRITICAL 与 Traceback。"""
    out: Dict[str, Any] = {"ok": True, "lines": [], "error_groups": Counter(), "tracebacks": 0}
    since_str = since.strftime("%Y-%m-%d %H:%M:%S")
    log_dir = REPO_ROOT / "logs"
    files = sorted(log_dir.glob("trading_*.log*"))[-2:]  # #238: 今天+昨天，含 .zip 轮转文件
    cur_ts = ""
    for fp in files:
        try:
            for line in _iter_log_lines(fp):
                m = TS_RE.match(line)
                if m:
                    cur_ts = m.group(1)
                if cur_ts < since_str:
                    continue
                if "Traceback (most recent call last)" in line:
                    out["tracebacks"] += 1
                if " | ERROR" in line or " | CRITICAL" in line:
                    parts = line.split("|")
                    key = parts[3].strip()[:75] if len(parts) > 3 else line[:75]
                    out["error_groups"][key] += 1
        except Exception:
            continue
    total = sum(out["error_groups"].values())
    out["lines"].append(f"最近 24h：ERROR/CRITICAL 共 {total} 条，Traceback {out['tracebacks']} 个区块")
    for key, cnt in out["error_groups"].most_common(8):
        out["lines"].append(f"  {cnt:4d}  {key}")
    out["ok"] = out["tracebacks"] == 0
    return out


def section_pnl(since: datetime) -> Dict[str, Any]:
    """最近 24h 已实现 PnL + 最新权益 + 当前持仓。"""
    out: Dict[str, Any] = {"ok": True, "lines": []}
    db = REPO_ROOT / "data" / "trading.db"
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT strategy_name, COUNT(*) as n, "
            "SUM(COALESCE(pnl,0)) AS pnl, SUM(COALESCE(fees,0)) AS fees "
            "FROM trade_records WHERE close_time >= ? AND status='closed' "
            "GROUP BY strategy_name ORDER BY pnl DESC",
            (since.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        rows = cur.fetchall()
        total_pnl = sum((r["pnl"] or 0) for r in rows)
        total_fees = sum((r["fees"] or 0) for r in rows)
        total_trades = sum((r["n"] or 0) for r in rows)
        out["lines"].append(f"最近 24h 成交 {total_trades} 笔，已实现 PnL {total_pnl:+.4f} U，手续费 {total_fees:.4f} U")
        for r in rows:
            out["lines"].append(f"  {r['strategy_name'] or '-':24s}  笔数={r['n']:3d}  "
                                f"PnL={r['pnl'] or 0:+.4f} U  手续费={r['fees'] or 0:.4f} U")
        cur.execute("SELECT total_equity, available_balance, used_margin, unrealized_pnl, margin_rate "
                    "FROM account_history ORDER BY timestamp DESC LIMIT 1")
        eq = cur.fetchone()
        if eq:
            out["lines"].append(f"最新权益 {eq['total_equity']:.4f} U  可用 {eq['available_balance']:.4f} U  "
                                f"保证金 {eq['used_margin']:.4f} U  未实现 PnL {eq['unrealized_pnl']:+.4f} U  "
                                f"保证金率 {eq['margin_rate']}")
        conn.close()
    except Exception as e:
        out["lines"].append(f"❌ 交易库查询失败：{e}")
        out["ok"] = False

    # 持仓从 position_history 取各 symbol+side 最新快照（避免依赖需鉴权的 /api/positions）
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT ph.symbol, ph.side, ph.quantity, ph.avg_cost, ph.mark_price, "
            "ph.unrealized_pnl, ph.margin, ph.leverage, ph.timestamp "
            "FROM position_history ph "
            "INNER JOIN (SELECT symbol, side, MAX(timestamp) AS mt FROM position_history GROUP BY symbol, side) m "
            "ON ph.symbol=m.symbol AND ph.side=m.side AND ph.timestamp=m.mt "
            "WHERE ABS(COALESCE(ph.quantity,0)) > 0 "
            "AND ph.timestamp > datetime('now', 'localtime', '-5 minutes')"
        )
        pos_rows = cur.fetchall()
        conn.close()
        out["lines"].append(f"当前持仓 {len(pos_rows)} 个（来源：position_history 最新快照）")
        for p in pos_rows:
            out["lines"].append(f"  {p['symbol']:20s} {p['side']:5s}  "
                                f"数量={p['quantity']}  未实现PnL={p['unrealized_pnl'] or 0:+.4f} U  "
                                f"杠杆={p['leverage']}x  快照={p['timestamp']}")
    except Exception as e:
        out["lines"].append(f"⚠ position_history 查询失败：{e}")
    return out


def section_strategies(since: datetime) -> Dict[str, Any]:
    """策略状态 + 各策略 filter_stats（拒绝原因）+ 24h 成交笔数。"""
    out: Dict[str, Any] = {"ok": True, "lines": []}
    state_dir = REPO_ROOT / "data" / "strategy_state"
    state_files = sorted(state_dir.glob("*.json")) if state_dir.is_dir() else []
    out["lines"].append(f"策略状态文件 {len(state_files)} 个（来源：data/strategy_state/*.json）")
    for fp in state_files:
        st = _read_json(fp)
        if not st:
            continue
        fs = st.get("_filter_stats") or {}
        if not fs:
            continue
        name = fp.stem
        top = sorted(fs.items(), key=lambda kv: kv[1], reverse=True)[:5]
        out["lines"].append(f"[{name}] filter_stats 共 {sum(fs.values())} 次拒绝")
        for reason, cnt in top:
            out["lines"].append(f"    {cnt:4d}  {reason}")

    db = REPO_ROOT / "data" / "trading.db"
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT strategy_name, COUNT(*) AS n FROM trade_records "
            "WHERE close_time >= ? GROUP BY strategy_name ORDER BY n DESC",
            (since.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        rows = cur.fetchall()
        conn.close()
        out["lines"].append("最近 24h 各策略成交笔数：" + "，".join(
            f"{r['strategy_name'] or '-'}={r['n']}" for r in rows) or "（无）")
    except Exception:
        pass
    return out


FUNDING_PROBE_SYMBOLS = ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "XRP-USDT-SWAP", "SOL-USDT-SWAP")


def section_funding_carry() -> Dict[str, Any]:
    """现货长持资金费率套保的日频只读观测：攒费率样本，不参与任何下单判定。

    用子进程跑 ops CLI，是为了让本脚本继续只依赖标准库——把交易所客户端引进来，
    一个观测区块就把整个日报拖进「导入失败=没有日报」的风险里。
    零现货时计划体是空的，所以带上试算标的：日频样本记的是**费率环境何时转正**，
    不是我们有没有仓（CLI 会把试算标的单独标注，不会被读成持仓）。
    区块恒 ok=True：费率环境差不影响引擎健康，不该改动退出码。
    """
    out: Dict[str, Any] = {"ok": True, "lines": []}
    script = REPO_ROOT / "scripts" / "ops" / "spot_funding_arb_plan.py"
    cmd = [sys.executable, str(script), "--symbols", *FUNDING_PROBE_SYMBOLS]
    # 子进程的 stdout 是管道不是控制台，Windows 下默认按 GBK 编码中文 → 按 UTF-8 读会全花
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=240)
    except Exception as exc:
        out["lines"].append(f"⚠ 套保观测未执行：{type(exc).__name__}: {exc}")
        return out
    if proc.returncode != 0:
        out["lines"].append(f"⚠ 套保观测退出码 {proc.returncode}"
                            f"（2=代理/交易所不可达）：{(proc.stderr or '').strip()[-200:]}")
        return out
    out["lines"].extend((proc.stdout or "").splitlines())
    return out


def section_agi_scoreboard() -> Dict[str, Any]:
    """AGI 行情判断记分板的日频只读观测：把判断序列对着真实行情打分，不参与任何下单判定。

    同样是子进程跑 ops CLI（标准库依赖 + 交易所客户端隔离，见 section_funding_carry）。
    这里默认**让它落工件**：日频跑一次就是每天攒一条 history，攒够样本才谈得上趋势。

    区块恒 ok=True，不进 sections 计数——当前基线判定就是 zero_variance（#131），
    把它计入退出码会让 09:00 的日报天天红，真正的健康异常反倒被淹掉。
    等记分板跑出 beats_baseline 再考虑升级成门禁。
    但 rc=2（问不到）必须在正文里说成「问不到」，不能留白让人误读成「没问题」。
    """
    out: Dict[str, Any] = {"ok": True, "lines": []}
    script = REPO_ROOT / "scripts" / "ops" / "agi_judgment_scoreboard.py"
    cmd = [sys.executable, str(script)]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=240)
    except Exception as exc:
        out["lines"].append(f"⚠ 判断记分板未执行：{type(exc).__name__}: {exc}")
        return out
    if proc.returncode == 2:
        out["lines"].append("⚠ 判断记分板未取到数据（行情/lineage 不可达），"
                            "**不得**据此认为判断质量没问题："
                            f"{(proc.stderr or '').strip()[-200:]}")
        return out
    lines = (proc.stdout or "").splitlines()
    if proc.returncode == 1:
        lines = [f"⚠ {ln}" if ln.startswith("  判定：") else ln for ln in lines]
    out["lines"].extend(lines)
    return out


def build_report() -> str:
    now = datetime.now()
    since = now - timedelta(hours=24)
    lines: List[str] = []
    lines.append(f"# OKX 量化交易系统 每日检查报告")
    lines.append(f"")
    lines.append(f"- 生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"- 检查窗口：最近 24 小时（自 {since.strftime('%Y-%m-%d %H:%M:%S')}）")
    lines.append("")

    health = section_health()
    lines.append("## 1. 引擎健康")
    lines.extend(health["lines"])
    lines.append("")

    logs = section_logs(since)
    lines.append("## 2. 日志错误统计（24h）")
    lines.extend(logs["lines"])
    lines.append("")

    pnl = section_pnl(since)
    lines.append("## 3. PnL 与持仓（24h）")
    lines.extend(pnl["lines"])
    lines.append("")

    strat = section_strategies(since)
    lines.append("## 4. 策略信号与拒绝原因（24h）")
    lines.extend(strat["lines"])
    lines.append("")

    carry = section_funding_carry()
    lines.append("## 5. 现货长持资金费率套保观测（只读，不计入健康判定）")
    lines.extend(carry["lines"])
    lines.append("")

    agi = section_agi_scoreboard()
    lines.append("## 6. AGI 行情判断记分板（只读，不计入健康判定）")
    lines.extend(agi["lines"])
    lines.append("")

    sections = {"引擎健康": health["ok"], "日志错误": logs["ok"],
                "PnL持仓": pnl["ok"], "策略信号": strat["ok"]}
    failed = [k for k, v in sections.items() if not v]
    lines.append("## 7. 结论")
    if failed:
        lines.append(f"⚠ 异常区块：{', '.join(failed)}")
    else:
        lines.append("✅ 全部检查项正常")
    lines.append("")
    return "\n".join(lines), failed


def main() -> int:
    report, failed = build_report()
    out_dir = REPO_ROOT / "data" / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"daily_check_{datetime.now().strftime('%Y-%m-%d')}.md"
    out_path.write_text(report, encoding="utf-8")
    print(f"[daily_check] report -> {out_path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
