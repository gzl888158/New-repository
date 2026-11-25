"""第 52 轮观察窗内 CRITICAL/ERROR 的归因分组（只读，明文+zip 一起扫，见 #238）。

用法：python scripts/ops/_r52_window_levels.py [--boot ...] [--cutoff ...]

为什么要单独一档：`_verify_r52_window.py` 只给级别计数，而 #232/#149 的判据是
「CRITICAL 通道被 routine 噪声占据」——必须把 CRITICAL/ERROR 按**去数字后的消息骨架**
分组，才知道 198 条 CRITICAL 里有几条是同一句话在刷。
"""
from __future__ import annotations

import argparse
import collections
import datetime
import re
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _verify_r52_window import read_window  # noqa: E402  复用同一套轮转安全的读法

NUM = re.compile(r"\d+(\.\d+)?")
HEX = re.compile(r"[0-9a-f]{8,}")


def skeleton(line: str) -> str:
    parts = line.split(" | ")
    msg = " | ".join(parts[2:]) if len(parts) >= 3 else line.strip()
    msg = HEX.sub("<id>", NUM.sub("<n>", msg))
    return re.sub(r"\s+", " ", msg)[:110]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--boot", default="2026-11-21T23:59:01")
    ap.add_argument("--cutoff", default="2026-11-22T00:30:00")
    args = ap.parse_args()
    lines, per_source = read_window(args.boot[:19], args.cutoff[:19])
    print(f"窗口 [{args.boot[:19]}] → [{args.cutoff[:19]}] 读取 "
          f"{datetime.datetime.now():%H:%M:%S}  行数 {len(lines)}  来源 {per_source}")
    for level in ("CRITICAL", "ERROR"):
        rows = [l for l in lines if l.split(" | ")[1].strip() == level if " | " in l]
        groups: dict[str, list[str]] = collections.defaultdict(list)
        for l in rows:
            groups[skeleton(l)].append(l)
        print(f"\n== {level} {len(rows)} 行 / {len(groups)} 种骨架 ==")
        for sk, g in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            ts = [x[:19] for x in g]
            print(f"  {len(g):>5}  首次 {min(ts)}  末次 {max(ts)}")
            print(f"        {sk}")
            print(f"        e.g. {g[-1].strip()[:150]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
