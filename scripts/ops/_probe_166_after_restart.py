"""第 35 轮观察窗取证（只读探针，不提交）：重启后核对 49.5 的六条预言。"""
import io
import json
import os
import re
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TODAY = "2026-11-19"
LOG = os.path.join(ROOT, "logs", f"trading_{TODAY}.log")
BOOT = sys.argv[1] if len(sys.argv) > 1 else "21:12:25"   # 起栈时刻 HH:MM:SS
boot_ts = time.mktime(time.strptime(f"{TODAY} {BOOT}", "%Y-%m-%d %H:%M:%S"))


def line_no(pattern):
    """返回自起栈后第一条匹配行的 loguru 行号（module:func:LINE）。"""
    rx = re.compile(pattern)
    hits = []
    with io.open(LOG, encoding="utf-8", errors="replace") as fh:
        started = False
        for raw in fh:
            if raw.startswith(f"{TODAY} {BOOT}"):
                started = True
            if not started:
                continue
            m = rx.search(raw)
            if m:
                hits.append((raw[:23], m.group(1)))
    return hits


print(f"起栈基线 {TODAY} {BOOT}  现在 {time.strftime('%F %T')}  窗口 {(time.time()-boot_ts)/60:.1f} 分钟")

print("\n[预言1] 代码加载行号指纹")
for lbl, pat in [
    ("set_loop_intervals(期望 163)", r"_task_infra:set_loop_intervals:(\d+)"),
    ("_contract_risk_scan_loop(期望 325)", r"_signal_pipeline:_contract_risk_scan_loop:(\d+)"),
    ("_bind_cpu_cores(对照 66)", r"_task_infra:_bind_cpu_cores:(\d+)"),
    ("_setup_signal_routing(对照 29)", r"_task_infra:_setup_signal_routing:(\d+)"),
]:
    got = line_no(pat)
    print(f"   {lbl}: {got[-1] if got else 'NO HIT'}  (共 {len(got)} 条)")

print("\n[预言2] #117 豁免表可见性 + #126-b 接线指纹")
for lbl, pat in [
    ("豁免表生效", r"manual_override.*?(\d+)\s*条生效"),
    ("mitigation policy", r"#126-b mitigation policy:(.{0,120})"),
    ("依赖注入指纹", r"mitigation wiring.*(global_risk[^|]*)"),
]:
    got = line_no(pat)
    print(f"   {lbl}: {got[-1] if got else 'NO HIT'}")

print("\n[预言3] 紧急全平链（应全为 NO HIT）")
for lbl, pat in [
    ("EMERGENCY CLOSE ALL", r"(EMERGENCY CLOSE ALL)"),
    ("close_all receipt", r"(Emergency close_all receipt:[^\n]{0,120})"),
    ("L5 跳过手动仓", r"(L5 紧急全平 close_all 已跳过 \S+)"),
    ("缩仓30% 跳过", r"(合约风险缩仓30% 已跳过 \S+)"),
]:
    got = line_no(pat)
    print(f"   {lbl}: {got[-1][1] if got else 'NO HIT'}")

print("\n[预言4] 授权与熔断状态文件")
p = os.path.join(ROOT, "data", "kill_switch_state.json")
st = os.stat(p)
d = json.load(io.open(p, encoding="utf-8"))
print(f"   kill_switch: {st.st_size}B mtime={time.strftime('%F %T', time.localtime(st.st_mtime))} enabled={d.get('enabled')}")
gs = os.path.join(ROOT, "data", "risk_gate_status.json")
g = json.load(io.open(gs, encoding="utf-8"))
print(f"   risk_gate: l5={g.get('l5')} l4_paused={g.get('l4', {}).get('trading_paused')} last_update={g.get('last_update')}")

print("\n[预言5] orders.db 起栈后新增")
c = sqlite3.connect(f"file:{os.path.join(ROOT,'data','orders.db')}?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("select * from orders where create_time>=? order by create_time", (boot_ts,)).fetchall()
print(f"   新增 {len(rows)} 笔")
for r in rows[-12:]:
    dd = dict(r)
    print(f"   {time.strftime('%T', time.localtime(dd['create_time']))} {dd.get('symbol')} {dd.get('side')} "
          f"{dd.get('status')} reason={dd.get('reject_reason')} order_id={dd.get('order_id')} strat={dd.get('strategy_name')}")
tot = c.execute("select count(*) from orders").fetchone()[0]
print(f"   orders 总行数 {tot}")
c.close()

print("\n[预言6] 风险账本 / 权益 / 心跳")
ev = os.path.join(ROOT, "data", "risk_events.jsonl")
n = sum(1 for _ in io.open(ev, encoding="utf-8"))
print(f"   risk_events 行数 {n}（改前 40）  mtime={time.strftime('%T', time.localtime(os.path.getmtime(ev)))}")
rs = json.load(io.open(os.path.join(ROOT, "data", "risk_status.json"), encoding="utf-8"))
print(f"   equity={rs['current_equity']:.4f} is_paused={rs['is_paused']}")
hb = os.path.join(ROOT, "data", "heartbeat.json")
if os.path.exists(hb):
    h = json.load(io.open(hb, encoding="utf-8"))
    print(f"   heartbeat mtime age={time.time()-os.path.getmtime(hb):.1f}s keys={list(h)[:6]}")

print("\n[ERROR/CRITICAL 面] 起栈后新出现的日志族")
fams = {}
with io.open(LOG, encoding="utf-8", errors="replace") as fh:
    started = False
    for raw in fh:
        if raw.startswith(f"{TODAY} {BOOT}"):
            started = True
        if not started or not raw.startswith(TODAY):
            continue
        if "| ERROR" in raw or "| CRITICAL" in raw:
            lvl = "CRIT" if "| CRITICAL" in raw else "ERR "
            m = re.search(r"\| ([\w\.]+):([a-zA-Z_]+):(\d+) -", raw)
            key = f"{m.group(1)}:{m.group(2)}" if m else raw[24:80]
            fams.setdefault((lvl, key), 0)
            fams[(lvl, key)] += 1
for (lvl, key), cnt in sorted(fams.items(), key=lambda kv: -kv[1])[:15]:
    print(f"   {lvl} x{cnt:<4} {key}")
if not fams:
    print("   （无）")
