"""#133 前置测量：lineage 落盘耗时（只读实盘文件，只写临时目录）。

用户批准 A（200→400）的前置条件是「先量落盘耗时，别重演 2.3s 冻结那族」。
本探针不碰 data/ 任何文件：读实盘 lineage 用 read-only，写全部落 tempfile。
自身降到 BelowNormal，避免测量本身饿住实盘事件循环（#52 教训）。
"""
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    import psutil
    psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    PRIO = "BelowNormal"
except Exception as exc:
    PRIO = f"unset({exc})"

LIVE = ROOT / "data" / "agi_decision_lineage.json"
N = 15


def bench(fn, n=N):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000.0)
    return {
        "median_ms": round(statistics.median(ts), 2),
        "p95_ms": round(sorted(ts)[int(0.95 * (len(ts) - 1))], 2),
        "max_ms": round(max(ts), 2),
        "min_ms": round(min(ts), 2),
    }


def main():
    raw = LIVE.read_bytes()
    entries = json.loads(raw.decode("utf-8"))
    print(f"priority={PRIO}")
    print(f"live_file_bytes={len(raw)} entries={len(entries)} "
          f"bytes_per_entry={len(raw) / max(1, len(entries)):.1f}")
    sizes = sorted(len(json.dumps(e, ensure_ascii=False, default=str)) for e in entries)
    print(f"entry_compact_bytes min={sizes[0]} median={sizes[len(sizes)//2]} max={sizes[-1]}")

    tmp = Path(tempfile.mkdtemp(prefix="qoder_lineage_bench_"))
    print(f"tmpdir={tmp}")

    # 400 条＝把实盘 200 条复制一份（形状/字段完全真实，只是 cycle 递增）
    doubled = []
    for i in range(2):
        for e in entries:
            c = dict(e)
            c["cycle"] = (e.get("cycle") or 0) + i * 100000
            doubled.append(c)

    results = {}

    def _rewrite(path, data, indent):
        # flush+close 必须落在计时区内，否则测到的是缓冲写入而非真实落盘
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent, default=str)

    def _append(path, line):
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)

    for label, data in (("200", entries), ("400", doubled)):
        p = tmp / f"lineage_{label}.json"
        results[f"rewrite_indent2_{label}"] = bench(lambda: _rewrite(p, data, 2))
        results[f"rewrite_compact_{label}"] = bench(lambda: _rewrite(p, data, None))
        results[f"bytes_indent2_{label}"] = len(
            json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8"))
        results[f"bytes_compact_{label}"] = len(
            json.dumps(data, ensure_ascii=False, indent=None, default=str).encode("utf-8"))

    # append-only JSONL：只写一条（#65 的根治形态）
    jl = tmp / "lineage.jsonl"
    one = json.dumps(entries[-1], ensure_ascii=False, default=str) + "\n"
    results["append_jsonl_one_entry"] = bench(lambda: _append(jl, one))

    # 原子写（#89/#122 形态）：tmp + os.replace，注意默认 indent=2
    from utils.atomic_writer import atomic_write_json
    ap = tmp / "atomic.json"
    results["atomic_indent2_200"] = bench(
        lambda: atomic_write_json(str(ap), entries, default=str))
    results["atomic_compact_200"] = bench(
        lambda: atomic_write_json(str(ap), entries, indent=None, default=str))
    results["atomic_compact_400"] = bench(
        lambda: atomic_write_json(str(ap), doubled, indent=None, default=str))

    # 读回耗时（启动期 _load_decision_lineage 走 json.load 整份）
    results["load_indent2_200"] = bench(lambda: json.loads(raw.decode("utf-8")))
    big = json.dumps(doubled, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    results["load_indent2_400"] = bench(lambda: json.loads(big.decode("utf-8")))

    for k, v in results.items():
        print(f"{k}: {v}")

    for f in tmp.iterdir():
        f.unlink()
    tmp.rmdir()
    print("cleanup=ok (no data/ writes)")


if __name__ == "__main__":
    main()