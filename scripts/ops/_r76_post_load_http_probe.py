"""第76轮 装载后只读 HTTP 取证：r71–r75 的可见性出口在实盘看板上的真实读数。

只发 GET，不带任何写侧请求；token 只报长度不回显。
判据纪律：每条路径单独归类 `ok / http_4xx / http_5xx / timeout / non_json / no_token`，
失败绝不折叠成「0 命中」或「空」（#263/#265/#290 家族）；`in_process.available=False`
是「看板进程读不到引擎内存」的正确形状，不得读成缺陷未修。
"""
import io
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BASE = "http://127.0.0.1:8080"
TIMEOUT = 25

PATHS = [
    "/api/regime_gate/arbiter",
    "/api/config/file_status",
    "/api/adaptive_tuning/audit",
    "/api/capital_utilization",
    "/api/intervention/status",
    "/api/health",
]

_out_lines = []


def out(msg=""):
    print(msg, flush=True)
    _out_lines.append(str(msg))


def read_token():
    for path in (os.path.join(ROOT, ".env"),):
        if not os.path.exists(path):
            continue
        with io.open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("DASHBOARD_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get("DASHBOARD_TOKEN", "")


def fetch(token, path):
    if not token:
        return "no_token", None
    req = urllib.request.Request(BASE + path)
    req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        kind = "http_4xx" if 400 <= e.code < 500 else "http_5xx"
        return f"{kind}:{e.code}", None
    except urllib.error.URLError as e:
        return f"unreachable:{type(e.reason).__name__}", None
    except Exception as e:
        return f"error:{type(e).__name__}", None
    try:
        return "ok", json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as e:
        return f"non_json:{type(e).__name__}", None


def dump(d, prefix="  "):
    for k in sorted(d):
        v = d[k]
        if isinstance(v, dict):
            out(f"{prefix}{k} = dict[{len(v)}]")
            dump(v, prefix + "  ")
        elif isinstance(v, list):
            out(f"{prefix}{k} = list[{len(v)}]")
            for i, item in enumerate(v):
                if isinstance(item, (dict, list)):
                    out(f"{prefix}  [{i}] {json.dumps(item, ensure_ascii=False)[:300]}")
                else:
                    # 判词整行输出，不截断——截断会让 gaps 的反向结论读不出形状
                    out(f"{prefix}  [{i}] {item}")
        else:
            out(f"{prefix}{k} = {json.dumps(v, ensure_ascii=False)[:300]}")


def main():
    token = read_token()
    out(f"# 第76轮 装载后只读 HTTP 取证 @ {datetime.now().isoformat(timespec='seconds')}")
    out(f"[SELF] token 可用={bool(token)} 长度={len(token)}（内容不回显） 基址={BASE}")
    if not token:
        out("!! no_token ⇒ 全部路径判词作废，不得记为「端点无数据」")
        return 1

    results = {}
    for p in PATHS:
        kind, data = fetch(token, p)
        results[p] = kind
        out("")
        out(f"==== {p} ⇒ {kind}")
        if kind != "ok" or not isinstance(data, dict):
            continue
        if p == "/api/regime_gate/arbiter":
            out("  -- #272 装载判据：fold.verdict / verdict.gaps 反向结论 --")
            for key in ("readonly", "pid", "source", "generated_at"):
                out(f"  {key} = {data.get(key)!r}")
            for key in ("fold", "verdict", "denominators", "boot_since_disk", "log",
                        "in_process", "in_process_history", "evidence_paths", "window"):
                blk = data.get(key)
                if isinstance(blk, dict):
                    out(f"  [{key}] dict[{len(blk)}]")
                    dump(blk, "    ")
                else:
                    out(f"  [{key}] = {blk!r}")
        elif p == "/api/config/file_status":
            out("  -- #318/B1 装载判据：四态 state --")
            dump(data, "  ")
        elif p == "/api/adaptive_tuning/audit":
            out("  -- #284 装载判据：sizing_config.shape --")
            for key in ("sizing_config", "pause_criterion", "verdict", "drawdown", "shape", "gaps"):
                blk = data.get(key)
                if isinstance(blk, dict):
                    out(f"  [{key}] dict[{len(blk)}]")
                    dump(blk, "    ")
                elif blk is not None:
                    out(f"  [{key}] = {json.dumps(blk, ensure_ascii=False)[:400]}")
            out(f"  [顶层键] {sorted(data.keys())}")
        elif p == "/api/intervention/status":
            out("  -- #286 装载判据：暂停状态逐字段（不折叠） --")
            dump(data, "  ")
        else:
            dump({k: v for k, v in data.items() if not isinstance(v, (list, dict))}, "  ")
            for k, v in data.items():
                if isinstance(v, dict):
                    out(f"  [{k}] dict[{len(v)}] 键={sorted(v.keys())}")

    ok = sum(1 for v in results.values() if v == "ok")
    out("")
    out(f"[SELF] 路径总数={len(PATHS)} ok={ok} 非ok={len(PATHS) - ok} 明细="
        + json.dumps(results, ensure_ascii=False))
    if ok == 0:
        out("!! 分母为 0 ⇒ 本轮 HTTP 判词作废", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
