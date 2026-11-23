# -*- coding: utf-8 -*-
r"""#148 生产告警投递通道体检（只读；不写任何文件、不发任何外部请求）。

= 为什么需要它 =
第 52 轮的窗读数给出了一个不可能的组合：**日志里 198 条 CRITICAL，投递账本 0 字节**。
`risk_events.jsonl` / `notification_log.jsonl` 都是 0 B，`alerts_outbox.jsonl` 停在 11-18 18:26，
`alerts_failed/` 自 10-27 起再无文件——「告警去哪了」此前没有任何一份账本能回答。
本探针把三件事固定成可复跑读数：

1. **通道事实**：providers 里哪些通道真的被采纳（顶层凭证非空 + `notification.channels.*.enabled`），
   凭证只看**长度**，永不打印值（`.env` 是实盘密钥）。
2. **回执账本**：`data/alert_delivery.jsonl` 的行数、投递结论分布（词表封闭 ⇒ 词表外即缺陷）、
   来源分布（alert_manager / log_bridge）、写入方 pid 分布（#210：多进程写同一本账必须可归属）。
3. **CRITICAL 对账**：窗内日志 CRITICAL 行数 vs 桥回执条数 ⇒ 桥是否真的在跑、去重比是多少。

= 用法 =
    ./.venv/Scripts/python.exe -X utf8 scripts/ops/_r53_delivery_probe.py            # 只看账本与通道
    ./.venv/Scripts/python.exe -X utf8 scripts/ops/_r53_delivery_probe.py --lo 2026-11-23T01:00:00 --hi 2026-11-23T01:59:59
"""
from __future__ import annotations

import argparse
import collections
import glob
import io
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")

DELIVERY_VOCAB = ("delivered:", "failed_all_channels", "no_channel_configured", "logged_only")
_SECRET_KEYS = ("ALERT_WEBHOOK", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")


def _force_utf8_streams() -> None:
    # #223：判词必须可被机器解码，诊断 CLI 自己定编码，不继承 cp936 控制台
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")


def _stat_line(path: str) -> str:
    try:
        st = os.stat(path)
        return f"{st.st_size}B mtime={datetime.fromtimestamp(st.st_mtime).isoformat(timespec='seconds')}"
    except OSError:
        return "缺失"


def _engine_pid() -> int | None:
    """心跳里的引擎 pid = 唯一「生产写入方」。测试进程写的行一律点名，不看名字看 pid。"""
    try:
        with io.open(os.path.join(DATA, "heartbeat.json"), encoding="utf-8") as fh:
            return int(json.load(fh).get("pid") or 0) or None
    except Exception:
        return None


def report_channels() -> None:
    print("== 1. 投递通道事实（只看长度，不打印任何密钥值）==")
    try:
        from dotenv import dotenv_values
        env = dotenv_values(os.path.join(ROOT, ".env")) or {}
    except Exception as exc:  # dotenv 不可用时退回进程环境
        env = {k: os.getenv(k, "") for k in _SECRET_KEYS}
    for key in _SECRET_KEYS:
        val = (env.get(key) or "")
        print(f"  .env {key}: present={key in env} len={len(val)}")

    sys_path_inserted = False
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
        sys_path_inserted = True
    try:
        from configs.settings import load_config
        cfg = load_config()
        monitoring = cfg.get("monitoring") or {}
        notif = cfg.get("notifications") or {}
        channels = ((cfg.get("notification") or {}).get("channels") or {})
        telegram = cfg.get("telegram") or {}
        webhook = str(monitoring.get("alert_webhook") or "")
        providers = notif.get("providers") or []
        print(f"  notifications.enabled={notif.get('enabled')} level={notif.get('level')} "
              f"providers={providers}")
        print(f"  resolved alert_webhook 长度={len(webhook)} 以 ${{ 开头(未展开占位符)={webhook.startswith('${{')}")
        print(f"  resolved telegram.bot_token 长度={len(str(telegram.get('bot_token') or ''))} "
              f"chat_id 长度={len(str(telegram.get('chat_id') or ''))}")
        print("  notification.channels.enabled: " + ", ".join(
            f"{k}={v.get('enabled') if isinstance(v, dict) else '?'}" for k, v in channels.items()))

        # 按 AlertManager 的采纳判据复算「一条告警会尝试哪些通道」
        attempted = []
        if "webhook" in providers and webhook:
            attempted.append("webhook")
        if ("telegram" in providers and telegram.get("bot_token")
                and telegram.get("chat_id")):
            attempted.append("telegram")
        for p in providers:
            if p in ("email", "dingtalk", "feishu"):
                entry = channels.get(p) or {}
                if (entry or {}).get("enabled", True):
                    attempted.append(p)
        verdict = ",".join(attempted) if attempted else "no_channel_configured"
        print(f"  ⇒ 一条告警实际会尝试的通道 = [{verdict}]")
    except Exception as exc:
        print(f"  FAIL 读配置失败: {type(exc).__name__}: {exc}")
    finally:
        if sys_path_inserted and sys.path and sys.path[0] == ROOT:
            sys.path.pop(0)


def report_receipts() -> None:
    print("\n== 2. 投递回执账本 data/alert_delivery.jsonl ==")
    path = os.path.join(DATA, "alert_delivery.jsonl")
    print(f"  {path}  {_stat_line(path)}")
    if not os.path.exists(path):
        print("  （文件不存在 ⇒ 生产侧还没有写过一行回执）")
    else:
        rows = []
        with io.open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    rows.append(None)
        good = [r for r in rows if isinstance(r, dict)]
        print(f"  行数={len(rows)} 可解析={len(good)} 不可解析={len(rows) - len(good)}")
        dv = collections.Counter(str(r.get("delivery")) for r in good)
        print("  投递结论分布（词表=" + "|".join(DELIVERY_VOCAB) + "）")
        for k, n in dv.most_common():
            in_vocab = any(k.startswith(v) for v in DELIVERY_VOCAB)
            print(f"    {'OK  ' if in_vocab else '词表外! '}{k} = {n}")
        print("  来源分布: " + str(collections.Counter(str(r.get("origin")) for r in good).most_common()))
        eng = _engine_pid()
        by_pid = collections.defaultdict(list)
        for r in good:
            by_pid[r.get("pid")].append(r)
        stats = {}
        for pid, rs in by_pid.items():
            stamps = [t for t in (_row_dt(r) for r in rs) if t]
            first, last = (min(stamps), max(stamps)) if stamps else (None, None)
            try:
                import psutil
                alive = psutil.pid_exists(int(pid)) if pid else False
            except Exception:
                alive = None
            stats[pid] = dict(
                n=len(rs), first=first, last=last, alive=alive,
                bridge=sum(1 for r in rs if r.get("origin") == "log_bridge"),
                forge=sum(1 for r in rs if str(r.get("alert_type", "")).startswith("TEST")),
                span=(last - first).total_seconds() if first and last else 0.0)
        # 「代」＝装了桥的进程 ⇒ 只有引擎会装桥，所以每个有桥行的 pid 就是一次栈启动的引擎。
        # 没有桥行的 pid 若其首行落在某一代引擎的活动区间内，就是那一代的看板/ops 进程，而不是测试。
        gens = sorted((s for s in stats.values() if s["bridge"]),
                      key=lambda s: s["first"] or datetime.min)
        print(f"  写入方 pid 归属（当前心跳引擎 pid={eng}；按桥行数分出的引擎代际 = {len(gens)}）：")
        for pid, s in sorted(stats.items(), key=lambda x: -x[1]["n"])[:10]:
            kind = "未归属（须人工核对，不可断言伪造）"
            cand = [g for g in gens if g["first"] and g["last"] and s["first"]
                    and (g["first"] - timedelta(seconds=120)) <= s["first"] <= (g["last"] + timedelta(seconds=120))]
            if cand:
                # 相邻两代的活动区间会重叠（15:09 与 15:21），所以取「首行时刻最接近」的那一代，
                # 并在有多个候选时明说区间重叠——不假装能唯一配对。
                g = min(cand, key=lambda g: abs((g["first"] - s["first"]).total_seconds()))
                kind = (f"与引擎代 pid={g['first'].strftime('%H:%M')} 那代同期"
                        f"{'（候选代际区间重叠，配对不唯一）' if len(cand) > 1 else ''}"
                        " ⇒ 看板/ops 进程（设计上无桥）")
            if pid == eng:
                kind = "当前生产引擎"
            elif s["bridge"]:
                kind = f"生产引擎（某一代，自己装的桥）"
            elif s["forge"] and s["span"] < 60:
                kind = "测试伪造（TEST_* 签名 + 单秒突发）"
            print(f"    pid={pid} n={s['n']} 桥={s['bridge']} TEST签名={s['forge']} "
                  f"首={s['first'].strftime('%m-%dT%H:%M:%S') if s['first'] else '?'} "
                  f"末={s['last'].strftime('%m-%dT%H:%M:%S') if s['last'] else '?'} "
                  f"跨度={s['span'] / 60:.0f}min 存活={s['alive']} ⇒ {kind}")
        forge_rows = sum(s["forge"] for s in stats.values())
        eng_rows = sum(s["n"] for s in stats.values() if s["bridge"] or s["alive"])
        print(f"  ⇒ 生产进程所写 = {eng_rows} 行 / 测试签名 = {forge_rows} 行 / "
              f"账本合计 = {len(good)} 行（判据是归属，不是行数增长＝#148 自己要求的口径）")
        sev = collections.Counter(str(r.get("severity")) for r in good)
        print("  级别分布: " + str(sev.most_common()))
        print("  最后 3 行:")
        for r in good[-3:]:
            print(f"    {r.get('ts')} pid={r.get('pid')} {r.get('severity')} "
                  f"{r.get('alert_type')} delivery={r.get('delivery')} "
                  f"channels={r.get('channels')} msg={str(r.get('message'))[:70]!r}")

    print("\n  fallback 账本 data/alerts_failed/（按写入方归属，不按名字猜）")
    engine_pid = _engine_pid()
    for f in sorted(glob.glob(os.path.join(DATA, "alerts_failed", "*.jsonl")))[-5:]:
        kinds = collections.Counter()
        attr = collections.Counter()
        n = 0
        with io.open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                n += 1
                try:
                    rec = json.loads(line)
                except ValueError:
                    kinds["UNPARSEABLE"] += 1
                    attr["不可解析"] += 1
                    continue
                kinds[str(rec.get("alert_type", "?"))] += 1
                pid = rec.get("pid")
                if pid is None:
                    attr["无 pid 归属(改前代码写)"] += 1
                elif engine_pid and pid == engine_pid:
                    attr["生产引擎进程"] += 1
                else:
                    attr[f"非引擎进程 pid={pid}"] += 1
        forge = sum(v for k, v in attr.items() if k.startswith("非引擎进程"))
        unattr = sum(v for k, v in attr.items() if k.startswith("无 pid"))
        verdict = ("内容证明伪造" if any(k.startswith("TEST_") or k == "CPU_HIGH" for k in kinds)
                   else "内容未证明伪造")
        flag = (f"非引擎进程={forge} 不可归属={unattr} {verdict}")
        print(f"    {os.path.basename(f)} 行数={n} [{flag}] "
              f"归属={attr.most_common(3)} top={kinds.most_common(3)}")
    print("    口径：pid 判据只对改后代码有效；改前行无 pid ⇒ 只能说「不可归属」，不能断言伪造。")
    print("    TEST_* / CPU_HIGH+『CPU 92% 持续 3 分钟』是测试夹具签名 ⇒ 这类行内容即可判伪造。")
    print(f"    （对照：心跳里的引擎 pid = {engine_pid}。别的 pid 不等于测试——栈每重启一代就换一个"
          "引擎/看板 pid，旧代的行仍留在同一本 append-only 账里；判伪造要靠 TEST_* 签名与单秒突发，"
          "不能靠「不是当前 pid」）")

    print(f"\n  ops 侧 outbox data/alerts_outbox.jsonl  {_stat_line(os.path.join(DATA, 'alerts_outbox.jsonl'))}")
    for name in ("notification_log.jsonl", "risk_events.jsonl"):
        print(f"  {name:28s} {_stat_line(os.path.join(DATA, name))}")


def _ts_of(line: str) -> datetime | None:
    """loguru 用空格分隔（`2026-11-23 01:58:09.544`），账本用 ISO `T`——窗谓词必须两者都吃，
    否则 `_ts_of` 恒 None ⇒ CRITICAL 恒 0，是「过严谓词把漏读报成干净」（#238 的同族第二个坑）。"""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2}(?:\.\d+)?)", line)
    if not m:
        return None
    try:
        return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
    except ValueError:
        return None


def _iter_lines(path: str):
    if path.endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                with zf.open(name) as fh:
                    for raw in fh:
                        yield raw.decode("utf-8", "replace")
    else:
        with io.open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                yield raw


_OWN_LOG_MODULES = ("monitoring.alert_manager", "monitoring.alert_delivery")


def _row_dt(row):
    """回执行的时间戳是 ISO `T`；解析失败必须返回 None，让窗读数说「读不到」而不是「没有」。"""
    try:
        return datetime.fromisoformat(str(row.get("ts")))
    except (TypeError, ValueError):
        return None


def report_window(lo: str, hi: str) -> int:
    """#238：日志每天 ≈00:23 压成 .zip ⇒ 窗谓词必须同时读明文与 zip，且按名字日期 >= 窗口日起算。

    权威日志是 `logs/trading_YYYY-MM-DD.log`（`main_stderr_*` 是同一事件的第二份拷贝，读两份会把
    每个数翻倍）。窗界按 datetime 比较，不做字符串比较——日志时间戳用空格、账本用 ISO `T`，
    字符串比较会因分隔符不同而整段漏读（本轮实测第一次读数就是这么得到「CRITICAL 0 条」的假干净）。
    
    #245：返回扫描命中行数（自证门禁），0 行表示窗谓词失效（glob 不匹配文件或时间戳解析全失败）。
    """
    print(f"\n== 3. 窗内 CRITICAL 与桥回执对账 [{lo} → {hi}] ==")
    lo_dt, hi_dt = datetime.fromisoformat(lo), datetime.fromisoformat(hi)
    crit_total = 0
    crit_own = 0                      # 出自投递面自身（AlertManager/桥）的行 ⇒ 防再入按设计跳过
    crit_samples = collections.Counter()
    installs = []                     # 装载证明：每次调度器装配都打印一条安装结论（含日期外的行）
    scanned = []
    total_lines_scanned = 0           # #245：扫描命中行数自证
    start_day = lo[:10]
    # 装载证明要看得见「昨天傍晚那一次重启」⇒ 扫描日界比窗口日界早一天（回执账本按 pid 归属时也靠它对齐代际）
    inst_day = (lo_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    for path in sorted(glob.glob(os.path.join(LOGS, "trading_*.log"))
                       + glob.glob(os.path.join(LOGS, "trading_*.log.zip"))):
        base = os.path.basename(path)
        m = re.search(r"trading_(\d{4}-\d{2}-\d{2})", base)
        if not m or m.group(1) < inst_day:
            continue
        n = 0
        in_window_file = m.group(1) >= start_day
        for raw in _iter_lines(path):
            line = raw.rstrip("\n")
            ts = _ts_of(line)
            if ts is None:
                continue
            if "CRITICAL 日志桥安装:" in line:
                installs.append((ts.strftime("%m-%d %H:%M:%S"), line.split("安装:", 1)[1].strip()[:22]))
            if not in_window_file or not (lo_dt <= ts <= hi_dt):
                continue
            n += 1
            if "| CRITICAL |" in line:
                crit_total += 1
                mod = re.search(r"\| ([\w\.]+):[\w]+:\d+ -", line)
                if mod and mod.group(1) in _OWN_LOG_MODULES:
                    crit_own += 1
                crit_samples[re.sub(r"\d+", "#", line.split("| CRITICAL |", 1)[1])[:70]] += 1
        if n:
            scanned.append((base, n))
            total_lines_scanned += n
    print(f"  来源分片: {scanned}")
    print(f"  扫描命中行数 = {total_lines_scanned}（#245 自证门禁：0 行 ⇒ 窗谓词失效）")
    print(f"  装载证明（扫描分片内全部装配时刻，不止窗内）共 {len(installs)} 次: {installs}")
    print(f"  窗内 CRITICAL 行数 = {crit_total}（其中出自投递面自身、按设计不进桥 = {crit_own}）")
    for sk, n in crit_samples.most_common(6):
        print(f"    {n:5d}  {sk!r}")

    path = os.path.join(DATA, "alert_delivery.jsonl")
    rows = []
    if os.path.exists(path):
        with io.open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass
    in_win = [r for r in rows if _row_dt(r) and lo_dt <= _row_dt(r) <= hi_dt]
    bridge = [r for r in in_win if r.get("origin") == "log_bridge"]
    engine = [r for r in in_win if r.get("pid") is not None and str(r.get("origin")) != "log_bridge"]
    print(f"  窗内回执 = {len(in_win)}（其中 log_bridge {len(bridge)} / alert_manager {len(engine)}）")
    print(f"  窗内回执按 pid: {collections.Counter(str(r.get('pid')) for r in in_win).most_common(6)}")
    if bridge:
        span = (_row_dt(max(bridge, key=_row_dt)) - _row_dt(min(bridge, key=_row_dt))).total_seconds()
        print(f"  桥首末条跨度 = {span:.0f}s；桥在窗内确实在写（骨架去重后 {len(bridge)} 条 / "
              f"CRITICAL {crit_total} 条 ⇒ 压缩比 {crit_total / max(len(bridge), 1):.1f}×）")
    elif crit_total - crit_own:
        print(f"  ⇒ 窗内有 {crit_total - crit_own} 条「应进桥」的 CRITICAL 而桥回执 0 条 "
              "⇒ 桥未安装或未在工作（#148 缺口 2 复活）")
    else:
        print("  窗内没有桥的投递对象（CRITICAL 全部出自投递面自身）⇒ 本窗不能证明桥在工作，"
              "需要另取一个含业务 CRITICAL 的窗")
    
    return total_lines_scanned


def main(argv=None) -> int:
    _force_utf8_streams()
    ap = argparse.ArgumentParser(description=__doc__)
    today = datetime.now().strftime("%Y-%m-%d")
    ap.add_argument("--lo", default=f"{today}T00:00:00", help="窗口起（ISO，含端点）")
    ap.add_argument("--hi", default=f"{today}T23:59:59", help="窗口止（ISO，含端点）")
    ap.add_argument("--skip-window", action="store_true", help="只做 1/2 节，不扫日志")
    args = ap.parse_args(argv)

    report_channels()
    report_receipts()
    if not args.skip_window:
        lines_scanned = report_window(args.lo, args.hi)
        # #245：扫描命中行数自证门禁——0 行表示窗谓词失效（glob 不匹配或时间戳解析全失败）
        if lines_scanned == 0:
            print(f"\n[FAIL] #245 自证门禁：扫描命中 0 行，窗谓词失效（glob 不匹配文件或时间戳解析全失败）",
                  file=sys.stderr)
            return 3
    print(f"\n[读取时刻 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 只读探针，未写入任何文件、未发起任何外部请求")
    return 0


if __name__ == "__main__":
    sys.exit(main())
