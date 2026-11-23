# -*- coding: utf-8 -*-
r"""第 70 轮「市场分析 → 自适应策略」全链路只读体检探针（零写入）。

= 为什么需要这个探针 =
链路有七环（行情采集 → 因子 → 两套 regime 引擎 → 仲裁融合 → 门控/权重 → 下单 → 闭环反馈），
但每环的取证口径分散在日志考古里，没有任何一份读数是「整条链一次算清」的。
本探针把七环压成六组可复核计数：

  A 仲裁器落盘证据（conflicts.jsonl 全量按天 + 实盘窗内分布）
  B 分母是否可测（conflict 字段恒 True ⇒ 冲突率无法从磁盘计算）
  C 生产调用图普查（arbitrate / get_conflict_stats / get_arbiter_history / get_regime，
    谓词同时识别 `obj.name(` 与 `getattr(obj, "name"` 两种形态——#266 的假缺席教训）
  D 权威日志窗内计数（含轮转 zip，#238 合规）：仲裁冲突 WARNING 条数与每秒突发
  E 看板出口实测（只读 GET，带 token）：三个 regime 相关端点里仲裁字段命中情况
  F 配置面事实（arbiter 权重/阈值/冲突日志路径 + 主引擎六因子权重）

只读承诺：不写任何文件、不改任何状态、只发 GET 请求；判据全部由测量生成，
输出缺证据时打 MISSING 而不是 0（#245/#263 的诚实规则）。
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)

CONFLICT_LOG = os.path.join("data", "regime_arbiter", "conflicts.jsonl")
# 日志窗刻意有界（只扫/boot 前一日＋当日，明文与轮转 zip 都扫，#238）：
# logs/ 全量约 419MB 明文 + 82MB zip，为省实盘 IO 不做全历史计数，窗口须在输出里写明。
LOG_DIR = os.path.join(ROOT, "logs")
LOG_WINDOW_DAYS = int(os.environ.get("R70_LOG_WINDOW", "2"))
BOOT_AT = os.environ.get("R70_BOOT_AT", "2026-11-23 20:07:36")


def _out(msg: str = "") -> None:
    print(msg, flush=True)


def _ts(s):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(s)[:26], fmt)
        except ValueError:
            continue
    return None


# ───────────────────────────────────────────────────────────── A / B
def group_a_b(boot_dt: datetime):
    _out("=== [A] 仲裁器冲突落盘证据 ===")
    if not os.path.exists(CONFLICT_LOG):
        _out("  A MISSING：conflicts.jsonl 不存在（不得折叠成 0 条，#245）")
        return {}
    size = os.path.getsize(CONFLICT_LOG)
    mtime = datetime.fromtimestamp(os.path.getmtime(CONFLICT_LOG))
    _out(f"  A0 路径={os.path.abspath(CONFLICT_LOG)}")
    _out(f"  A0 size={size/1e6:.1f}MB mtime={mtime:%Y-%m-%d %H:%M:%S}")

    by_day = Counter()
    by_strategy = Counter()
    by_symbol = Counter()
    pairs = Counter()
    flips = Counter()          # resolved 与 main 不一致（＝检测器实质改写开仓门控依据）
    window_lines = 0
    window_per_sec = Counter()
    window_pairs = Counter()
    window_flips = 0
    conflict_false = 0          # B 组判据：文件里若出现 conflict=False 则分母可测
    first_ts = last_ts = None
    n = 0
    bad = 0
    with open(CONFLICT_LOG, "rb") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                e = json.loads(raw)
            except Exception:
                bad += 1
                continue
            n += 1
            ts = _ts(e.get("ts"))
            if ts is None:
                bad += 1
            else:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
                by_day[ts.strftime("%Y-%m-%d")] += 1
                if ts >= boot_dt:
                    window_lines += 1
                    window_per_sec[ts.strftime("%Y-%m-%d %H:%M:%S")] += 1
                    window_pairs[(e.get("main_regime"), e.get("detector_regime"))] += 1
                    if e.get("resolved") != e.get("main_regime"):
                        window_flips += 1
            by_strategy[e.get("strategy")] += 1
            by_symbol[str(e.get("symbol"))] += 1
            pairs[(e.get("main_regime"), e.get("detector_regime"))] += 1
            if e.get("conflict") is False:
                conflict_false += 1

    _out(f"  A1 总行数={n} 解析失败={bad} 首条={first_ts} 末条={last_ts}")
    days = sorted(by_day.items())
    _out(f"  A2 按天（近 7 天）={days[-7:]}")
    if len(days) >= 2:
        span_days = max(1, (datetime.strptime(days[-1][0], "%Y-%m-%d")
                            - datetime.strptime(days[0][0], "%Y-%m-%d")).days)
        _out(f"  A2 日均新增={n/span_days:.0f} 行/日 ⇒ 平均 {size/max(1,n):.0f} B/行 "
             f"≈ {size/1e6/max(1,span_days):.1f} MB/日")
    _out(f"  A3 strategy 分布={by_strategy.most_common(6)}")
    _out(f"  A4 symbol 分布={by_symbol.most_common(8)}")
    _out("  A5 main→detector 前 10 组合：")
    for k, v in pairs.most_common(10):
        _out(f"       {k[0]} → {k[1]}  {v}")
    _out(f"  A6 实盘窗（boot {BOOT_AT} 起）冲突行数={window_lines} "
         f"其中 resolved≠main（检测器实质改写）={window_flips}"
         f" 占比={100.0*window_flips/max(1,window_lines):.1f}%")
    _out("  A7 窗内 top 组合：" + "; ".join(f"{k[0]}→{k[1]}:{v}" for k, v in window_pairs.most_common(6)))
    burst = window_per_sec.most_common(5)
    _out(f"  A8 窗内同一秒最多冲突写入={burst[0][1] if burst else 'MISSING'} 次/秒 "
         f"（样例 {burst[:3]}）⇒ 门控/感知每次取 regime 都可能落一行")

    _out("")
    _out("=== [B] 分母是否可测（冲突率的判据前提） ===")
    _out(f"  B1 文件内 conflict=False 行数={conflict_false}")
    _out("  B2 判定：" + (
        "conflicts.jsonl 只记冲突 ⇒ 仲裁总次数在磁盘上不存在 ⇒「冲突率」无法从权威证据面计算，"
        "唯一分母是进程内 deque(maxlen=200)，重启即清零" if conflict_false == 0
        else "文件同时记非冲突 ⇒ 分母可测")
    )
    return {"window_lines": window_lines, "total": n}


# ───────────────────────────────────────────────────────────── C
def group_c():
    _out("")
    _out("=== [C] 生产调用图普查（谓词含 getattr 间接形态，#266） ===")
    names = ["arbitrate", "get_conflict_stats", "get_arbiter_history",
             "get_symbol_regime", "get_regime", "apply_symbol_freshness"]
    skip_root = {"backup", "tests", "docs", ".git", ".venv", "__pycache__", "logs", "data", "scripts"}
    direct = defaultdict(set)
    indirect = defaultdict(set)
    bare = defaultdict(set)
    defs = defaultdict(set)
    scanned = 0
    for dirpath, dirnames, filenames in os.walk("."):
        rel = os.path.relpath(dirpath, ".").replace("\\", "/")
        top = rel.split("/")[0]
        if top in skip_root:
            dirnames[:] = []
            continue
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            scanned += 1
            p = os.path.join(dirpath, fn).replace("\\", "/")
            try:
                text = open(p, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            for line_no, line in enumerate(text.split("\n"), 1):
                s = line.strip()
                if s.startswith("#") or s.startswith('*') or s.startswith('"""'):
                    continue
                for nm in names:
                    if re.search(rf"\bdef {nm}\b", line):
                        defs[nm].add(f"{p}:{line_no}")
                        continue
                    if re.search(rf"\.{nm}\(", line):
                        direct[nm].add(f"{p}:{line_no}")
                    elif re.search(rf'getattr\([^)]*["\']{nm}["\']', line):
                        indirect[nm].add(f"{p}:{line_no}")
                    elif re.search(rf"(?<![.\w]){nm}\s*\(", line):
                        # #279：原判据只认 `.name(` 与 `getattr(obj,"name")`，把同模块内的
                        # 裸调用整段算成 0 消费者（假缺席，#266/#245 同族）。裸命中可能是
                        # 定义文件自己的局部同名函数，因此单列一桶、不并入「跨模块消费」。
                        bare[nm].add(f"{p}:{line_no}")
    _out(f"  C0 扫描生产 .py 文件数={scanned}（排除 {'/'.join(sorted(skip_root))}）")
    for nm in names:
        d, i, b = sorted(direct[nm]), sorted(indirect[nm]), sorted(bare[nm])
        cross = len(d) + len(i)
        _out(f"  C {nm}: 定义 {len(defs[nm])} 处 {list(defs[nm])[:2]}｜直接调用 {len(d)} 处｜"
             f"getattr 间接 {len(i)} 处｜跨出口合计={cross}｜裸调用(同名风险) {len(b)} 处 {b[:3]}")
        for site in (d + i)[:8]:
            _out(f"        {site}")
        if cross == 0 and not b:
            _out(f"        MISSING 零消费者（谓词已含 .name / getattr / 裸调用三形态）")
    return scanned


# ───────────────────────────────────────────────────────────── D
def group_d(boot_dt: datetime):
    _out("")
    _out("=== [D] 权威日志窗内计数（有界窗：明文 + 轮转 zip，#238） ===")
    if not os.path.isdir(LOG_DIR):
        _out(f"  D MISSING 日志目录不存在 {LOG_DIR}")
        return
    pats = {
        "arbiter_conflict_warning": re.compile(r"\[RegimeArbiter\] conflict "),
        "arbiter_refused_fused": re.compile(r"RegimeArbiter refused fused regime"),
        "arbiter_main_failed": re.compile(r"main_engine\.get_regime failed"),
        "arbiter_log_write_failed": re.compile(r"conflict log write failed"),
        "regime_gate_reject": re.compile(r"\[RegimeGate\].*(reject|REFUSE|拒绝)", re.I),
        "regime_stale": re.compile(r"regime.{0,24}stale|data_stale", re.I),
    }
    dates = {(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
             for i in range(LOG_WINDOW_DAYS)} | {boot_dt.strftime("%Y-%m-%d")}
    # #279：轮转/采集器同时存在紧凑日期文件名（main_stderr_20261123.log），
    # 只匹配 ISO「YYYY-MM-DD」会把整天日志判成 0 条（假缺席）。
    date_keys = sorted(dates) + sorted(d.replace("-", "") for d in dates)
    counts = Counter()
    lines = 0
    scanned_files = []
    file_count = 0
    out_of_window = []

    def feed(text_stream):
        nonlocal lines
        for raw in text_stream:
            lines += 1
            for k, rx in pats.items():
                if rx.search(raw):
                    counts[k] += 1

    for fn in sorted(os.listdir(LOG_DIR)):
        p = os.path.join(LOG_DIR, fn)
        if not os.path.isfile(p):
            continue
        if not (fn.endswith(".log") or fn.endswith(".zip")):
            continue
        file_count += 1
        if not any(d in fn for d in date_keys):
            out_of_window.append(fn)
            continue
        if fn.endswith(".log"):
            scanned_files.append((fn, os.path.getsize(p), "plain"))
            with io.open(p, "r", encoding="utf-8", errors="replace") as fh:
                feed(fh)
        else:
            scanned_files.append((fn, os.path.getsize(p), "zip"))
            try:
                with zipfile.ZipFile(p) as z:
                    for inner in z.namelist():
                        with z.open(inner) as raw:
                            feed(io.TextIOWrapper(raw, encoding="utf-8", errors="replace"))
            except Exception as exc:
                _out(f"  D zip 读取失败 {fn}: {exc}")
    _out(f"  D0 窗口日期={date_keys} 文件数={len(scanned_files)} "
         f"（{'; '.join(f'{n}={sz/1e6:.1f}MB[{kind}]' for n, sz, kind in scanned_files) or 'MISSING'}）")
    _out(f"  D0b 目录内 .log/.zip 候选={file_count} 纳入窗内={len(scanned_files)} "
         f"窗外未扫={len(out_of_window)}（窗外≠不存在；候选=0 才说明日志目录空）{out_of_window[:6]}")
    _out(f"  D1 窗内扫描总行数={lines}（仅上述窗口，非全历史；全历史结论以 A 组落盘证据为准）")
    for k in pats:
        _out(f"  D {k}={counts.get(k, 'MISSING')}")
    _out("  D 判定：arbiter 冲突 WARNING 与 conflicts.jsonl 同源 ⇒ "
         "每次冲突付两倍开销（一行 WARNING + 一次同步 open-append）")


# ───────────────────────────────────────────────────────────── E
def group_e():
    _out("")
    _out("=== [E] 看板只读出口实测 ===")
    token = ""
    try:
        for line in open(".env", encoding="utf-8", errors="replace"):
            if line.startswith("DASHBOARD_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    if not token:
        token = os.environ.get("DASHBOARD_TOKEN", "")
    _out(f"  E0 token 可用={bool(token)}（长度 {len(token)}，不回显内容）")
    targets = [
        "/api/regime_gate/stats",
        "/api/perception/stats",
        "/api/learning/market_regime",
        "/api/top_level_agi/status",
        "/api/adaptive_tuning/audit",
    ]
    want = re.compile(r"conflict|arbiter|detector|regime", re.I)
    if not token:
        _out("  E MISSING 无 token ⇒ 跳过（不得记为 0 命中）")
        return
    import urllib.error
    import urllib.request
    for path in targets:
        try:
            req = urllib.request.Request("http://127.0.0.1:8080" + path)
            req.add_header("Authorization", "Bearer " + token)
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                _out(f"  E {path} -> HTTP {resp.status} 长度={len(body)} "
                     f"命中 arbiter/conflict/detector 键或值={len(want.findall(body))}")
                _out(f"      前 240 字：{body[:240]!r}")
        except urllib.error.HTTPError as exc:
            _out(f"  E {path} -> HTTP {exc.code}")
        except Exception as exc:
            _out(f"  E {path} -> ERR {type(exc).__name__}: {exc}")


# ───────────────────────────────────────────────────────────── F
def group_f():
    _out("")
    _out("=== [F] 配置面事实 ===")
    keys = ["regime_arbiter", "market_regime", "regime_gate", "market_regime_detector"]
    try:
        import yaml
        cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    except Exception as exc:
        _out(f"  F MISSING config.yaml 解析失败 {type(exc).__name__}: {exc}")
        return
    for k in keys:
        v = cfg.get(k) or {}
        _out(f"  F {k}:")
        if k == "regime_arbiter":
            for kk, vv in v.items():
                _out(f"      {kk} = {vv!r}")
            _out(f"      （未给出 ⇒ 冲突日志走默认相对路径 data/regime_arbiter/conflicts.jsonl，"
                 f"cwd 依赖＝#242/#264 同族；无 size/天数上限＝不轮转）")
        elif k == "market_regime":
            show = ["factor_weights", "extreme_vol_threshold", "funding_crush_threshold",
                    "liquidity_crisis_threshold", "vol_score_low_threshold",
                    "vol_score_high_threshold", "vol_score_high_threshold_overrides",
                    "funding_score_deadzone", "funding_score_saturation", "watched_symbols",
                    "stale_grace_seconds", "smoothing_alpha", "regime_hysteresis_margin",
                    "min_stable_updates", "regime_accuracy_validation", "regime_accuracy_window"]
            for kk in show:
                if kk in v:
                    _out(f"      {kk} = {v[kk]!r}")
        else:
            for kk, vv in list(v.items())[:14]:
                _out(f"      {kk} = {vv!r}")


def main() -> int:
    boot_dt = _ts(BOOT_AT.replace(" ", "T"))
    if boot_dt is None:
        _out(f"BAD BOOT_AT={BOOT_AT!r}")
        return 2
    _out(f"=== 第 70 轮 全链路体检 运行时刻={datetime.now():%Y-%m-%d %H:%M:%S} "
         f"实盘窗起点={BOOT_AT}（r66 boot）只读，未写入任何文件 ===")
    _out("")
    group_a_b(boot_dt)
    group_c()
    group_d(boot_dt)
    group_e()
    group_f()
    _out("")
    _out("探针结束：以上均为只读测量（open(...,'r')/zip 只读/HTTP GET），未调用任何写路径。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
