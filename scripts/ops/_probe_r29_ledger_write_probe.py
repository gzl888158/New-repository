"""决定性实验：跑指定测试文件前后，data/ 下每个文件的字节增量与 JSONL 行增量。

只读快照，不写不回滚。测试写入＝会话内增长且能在定向跑窗口内复现（实盘自身写需要更长窗口才有量级
增长，故定向短跑的增长基本可归因于测试）。
"""
import glob
import json
import os
import subprocess
import sys
from datetime import datetime

EXTS = ("*.jsonl", "*.db", "*.json", "*.csv", "*.log")


def snapshot():
    snap = {}
    for pat in EXTS:
        for fp in glob.glob(os.path.join("data", pat)):
            try:
                st = os.stat(fp)
            except OSError:
                continue
            lines = None
            if fp.endswith(".jsonl"):
                with open(fp, "rb") as fh:
                    lines = sum(1 for b in fh if b.strip())
            snap[fp] = (st.st_size, st.st_mtime, lines)
    return snap


TARGETS = sys.argv[1:]
before = snapshot()
print("快照 %d 个文件，开始跑测试 %s" % (len(before), " ".join(TARGETS)))
t0 = datetime.now()
proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                       "--no-header", *TARGETS],
                      capture_output=True, text=True, encoding="utf-8", errors="replace")
tail = [l for l in (proc.stdout or "").splitlines() if "passed" in l or "failed" in l or "error" in l]
print("pytest: %s" % (" | ".join(tail[-3:]) if tail else "(no summary) rc=%s" % proc.returncode))
print("耗时 %.1fs" % (datetime.now() - t0).total_seconds())

after = snapshot()
print("\n%-52s %10s %8s %8s" % ("文件", "字节增量", "行增量", "mtime 变化"))
grown = 0
for fp, (sz, mt, ln) in after.items():
    osz, omt, _ = before.get(fp, (0, 0, None))
    dsz, dln = sz - osz, (ln - _ if ln is not None and _ is not None else 0)
    new = fp not in before
    if dsz or new:
        grown += 1
        print("%-52s %10d %8d %8s%s"
              % (os.path.basename(fp), dsz, dln,
                 "是" if mt != omt else "否", "  <== 新建" if new else ""))
if not grown:
    print("(全部零增长)")
