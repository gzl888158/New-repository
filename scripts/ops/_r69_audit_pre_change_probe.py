# -*- coding: utf-8 -*-
"""第 69 轮 #258 改前取证（**只读**，不写任何文件）。

三节：
  [A] 静态调用方普查：`get_tuning_status` / `get_tuning_closure` 在生产代码里有没有消费者。
  [B] 磁盘快照普查：两份权威快照里，#251/#252 的回执字段到底存不存在、覆盖率多少。
  [C] 看板接口普查：现有只读端点里能不能读到这些字段（带 token 才跑，无 token 自动跳过）。

用法：
    ./.venv/Scripts/python.exe -X utf8 scripts/ops/_r69_audit_pre_change_probe.py
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "data")
LEDGER = os.path.join(DATA, "adaptive_tuning_ledger.json")
STATE = os.path.join(DATA, "capital_utilization_state.json")

# 生产源码根：排除 tests/、docs/、backup/（#238：口径要写清楚，否则「零消费者」会被
# 测试引用数污染）
PROD_DIRS = (
    "core", "risk", "services", "orchestration", "strategy", "dashboard",
    "data", "utils", "analysis", "exchange", "monitoring", "scripts",
)
REACHED = {"applied", "already_in_sync", "unchanged"}


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def section_a():
    print("\n[A] 调参闭环 API 的生产消费者普查（排除 tests/docs/backup）")
    pattern = re.compile(r"\bget_tuning_status\b|\bget_tuning_closure\b")
    hits = []
    scanned = 0
    for base in PROD_DIRS:
        for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, base)):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".venv")]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                # #245 的坑：探针自己的文档串里也写着这两个名字，不自排除就会把注释行
                # 数成调用方 ⇒「零消费者」被读成「有消费者」（本轮第一次跑就是这么错的）。
                if os.path.abspath(path) == os.path.abspath(__file__):
                    continue
                scanned += 1
                try:
                    with open(path, encoding="utf-8") as fh:
                        for no, line in enumerate(fh, 1):
                            if pattern.search(line):
                                hits.append((os.path.relpath(path, ROOT), no, line.strip()[:110]))
                except (OSError, UnicodeDecodeError):
                    continue
    print(f"  A0 扫描 .py 文件数={scanned}（不含探针自身）")
    print(f"  A1 命中行数={len(hits)}")
    for rel, no, text in hits:
        print(f"      {rel}:{no}  {text}")
    definitions = [h for h in hits if re.match(r"def get_tuning_", h[2])]
    # 只有 `xxx.get_tuning_status(` 这种调用形态才算消费者；注释/文档串里的提及单独计数，
    # 否则「命中」与「被使用」又一次混在一个数里（#245 同族）。
    callers = [
        h for h in hits
        if not re.match(r"def get_tuning_", h[2])
        and re.search(r"[\w\)\]]\.(?:get_tuning_status|get_tuning_closure)\s*\(", h[2])
    ]
    mentions = [h for h in hits if h not in definitions and h not in callers]
    print(f"  A2 定义处={len(definitions)} 真实调用处={len(callers)} 仅提及（注释/文档）={len(mentions)}")
    for rel, no, text in callers:
        print(f"      调用方 → {rel}:{no}  {text}")
    print("  A3 判据：改前 A2 真实调用处必须 = 0（＝#258 成立）；接线后应 ≥1 且落在 dashboard/ 内")


def _file_stat(path):
    st = os.stat(path)
    return {
        "exists": True,
        "size_bytes": st.st_size,
        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "age_seconds": round(datetime.now().timestamp() - st.st_mtime, 1),
    }


def section_b():
    print("\n[B] 权威快照里的回执字段普查")
    for path, label in ((LEDGER, "调参账本"), (STATE, "资金利用率状态")):
        if not os.path.exists(path):
            print(f"  B{label}: 文件不存在 {path}")
            continue
        meta = _file_stat(path)
        print(f"  B{label} {os.path.basename(path)}: size={meta['size_bytes']} "
              f"mtime={meta['mtime']} age={meta['age_seconds']}s")
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            print(f"      读取失败: {type(exc).__name__}: {exc}")
            continue
        if "ledger" in payload:
            rows = payload.get("ledger") or []
            with_runtime = [r for r in rows if isinstance(r, dict) and r.get("runtime")]
            outcomes = {}
            reached = 0
            for r in with_runtime:
                oc = str((r.get("runtime") or {}).get("outcome"))
                outcomes[oc] = outcomes.get(oc, 0) + 1
                if oc in REACHED:
                    reached += 1
            print(f"      行数={len(rows)} 带 runtime 回执={len(with_runtime)} "
                  f"覆盖率={round(100.0 * len(with_runtime) / len(rows), 1) if rows else 'n/a'}% "
                  f"真到达实例={reached}")
            print(f"      outcome 分布={outcomes or '{}（改前＝无该字段）'}")
            print(f"      dropped_rows={payload.get('dropped_rows')} retention={payload.get('retention')} "
                  f"written_at={payload.get('written_at')}")
        else:
            keys = sorted(payload.keys()) if isinstance(payload, dict) else []
            print(f"      顶层键 {len(keys)} 个: {keys}")
            for probe in ("signal_threshold_adaptation", "signal_threshold_adaptation_stats"):
                val = payload.get(probe) if isinstance(payload, dict) else None
                if val is None:
                    print(f"      {probe}: <字段不存在（改前）>")
                else:
                    print(f"      {probe}: len={len(val)} 内容前 200 字={json.dumps(val, ensure_ascii=False)[:200]}")


def section_c():
    print("\n[C] 看板只读接口普查（需要 DASHBOARD_TOKEN，无 token/连不上则跳过）")
    try:
        sys.path.insert(0, ROOT)
        from dotenv import load_dotenv
        load_dotenv(os.path.join(ROOT, ".env"))
        token = os.getenv("DASHBOARD_TOKEN") or ""
    except Exception as exc:
        print(f"  C0 跳过：dotenv 不可用 {type(exc).__name__}: {exc}")
        return
    if not token:
        print("  C0 跳过：.env 里没有 DASHBOARD_TOKEN")
        return
    probes = (
        "/api/adaptive_tuning/audit",
        "/api/capital_utilization",
        "/api/rejections/stats",
        "/api/adaptive_factors",
    )
    fields = ("closure", "ledger", "signal_threshold_adaptation",
              "signal_threshold_adaptation_stats", "dispatch", "tuning")
    for path in probes:
        url = "http://127.0.0.1:8080" + path
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            print(f"  C{path} -> HTTP {exc.code}（端点不存在＝零出口）")
            continue
        except Exception as exc:
            print(f"  C{path} -> 连接失败 {type(exc).__name__}: {exc}")
            continue
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        keys = sorted(data.keys()) if isinstance(data, dict) else []
        present = [f for f in fields if isinstance(data, dict) and f in data]
        print(f"  C{path} -> 200 键数={len(keys)} 命中审计字段={present or '无'}")


if __name__ == "__main__":
    print(f"=== 第69轮 #258 改前取证  运行时刻={_now()}  只读，未写入任何文件 ===")
    section_a()
    section_b()
    section_c()
    print("\n探针结束：以上均为只读测量。")
