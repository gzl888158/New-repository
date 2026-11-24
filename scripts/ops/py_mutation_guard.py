# -*- coding: utf-8 -*-
"""回归背书完整性守卫（#236，第 71 轮）。

= 为什么要它 =
第 52 轮实证：23:39:13 启动全量回归，23:39:23 又保存了一次 `risk/global_risk.py`
（只是 docstring 修订），结果背书 `2 failed, 6529 passed`。两个红都同源：
test_complexity_freeze 读磁盘基线（+1 LOC 未更新），test_reduce_units_202 用
inspect.getsource 读到与已编译代码对象不同的源码。**背书测的不是它声称的那份代码。**

= 判据（不是劝导）=
回归一旦启动，任何 `.py` 与 `scripts/complexity_baseline.json` 的保存都使该份背书作废。
本脚本把这个判据变成机器可读：`stamp` 在启动前记录起点，`check` 在收尾时列出起点之后
被改过的文件。有改动 ⇒ 退出码 1 ⇒ 调用方（run_regression_lowprio.ps1）不得背书通过。

用法：
    python scripts/ops/py_mutation_guard.py stamp --marker <path>
    python scripts/ops/py_mutation_guard.py check --marker <path> [--quiet-ok]

只读自身：不改任何生产代码、不写 data/。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


def _root() -> Path:
    """测试可用 QODER_MUTATION_ROOT 指向合成树，绝不去戳实仓库的文件时间戳。"""
    env = os.environ.get("QODER_MUTATION_ROOT")
    return Path(env) if env else Path(__file__).resolve().parents[2]


EXCLUDE_DIR_NAMES = {
    ".venv", "__pycache__", ".git", ".pytest_cache", ".mypy_cache", "node_modules",
    "backups", "backup", "logs", "archive", "static", "templates", "redis",
    "reports", "config_versions",
}


def _tracked_or_local_py() -> list[Path]:
    """仓库内全部参与回归语义的 .py（git 追踪文件优先，未追踪的同义文件也一并盯住）。"""
    root = _root()
    paths: list[Path] = []
    try:
        res = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(_root()), timeout=60,
        )
        if res.returncode == 0 and res.stdout:
            for rel in (x for x in res.stdout.split("\0") if x):
                p = root / rel
                if p.exists():
                    paths.append(p)
    except Exception:
        pass
    if not paths:  # FAIL-LOUD 兜底：git 不可用时改走文件系统遍历
        print("[py-mutation-guard] WARN git ls-files 不可用，改用目录遍历（口径可能偏宽）",
              file=sys.stderr)
        for p in root.rglob("*.py"):
            if EXCLUDE_DIR_NAMES & set(p.parts):
                continue
            paths.append(p)
    baseline = root / "scripts" / "complexity_baseline.json"
    if baseline.exists() and baseline not in paths:
        paths.append(baseline)
    return sorted(set(paths))


def _commit() -> str:
    try:
        res = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True,
                             encoding="utf-8", errors="replace",
                             cwd=str(_root()), timeout=30)
        return res.stdout.strip() if res.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


def stamp(marker: Path) -> int:
    files = _tracked_or_local_py()
    payload = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "start_epoch": time.time(),
        "commit": _commit(),
        "file_count": len(files),
    }
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    print("[py-mutation-guard] STAMP %s files=%d commit=%s"
          % (payload["started_at"], len(files), payload["commit"]))
    return 0


def check(marker: Path, quiet_ok: bool = False) -> int:
    if not marker.exists():
        print("[py-mutation-guard] FAIL-LOUD 标记缺失 %s ⇒ 本次回归没有起点，背书不可用"
              % marker, file=sys.stderr)
        return 2
    payload = json.loads(marker.read_text(encoding="utf-8"))
    start = float(payload.get("start_epoch") or 0.0)
    if start <= 0:
        print("[py-mutation-guard] FAIL-LOUD 标记没有 start_epoch ⇒ 背书不可用", file=sys.stderr)
        return 2
    mutated = []
    for p in _tracked_or_local_py():
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if mt > start:
            mutated.append((p, mt))
    if mutated:
        print("[py-mutation-guard] MUTATED-AFTER-START 启动后又保存了 %d 个文件 ⇒ "
              "本份背书测的不是它声称的那份代码，必须复跑（#236）" % len(mutated),
              file=sys.stderr)
        for path, mt in sorted(mutated, key=lambda x: -x[1])[:40]:
            print("  %s  mtime=%s" % (path.relative_to(_root()).as_posix(),
                                      datetime.fromtimestamp(mt).strftime("%H:%M:%S")),
                  file=sys.stderr)
        return 1
    if not quiet_ok:
        print("[py-mutation-guard] CLEAN 启动后零 .py/基线保存（起点 %s commit=%s）"
              % (payload.get("started_at"), payload.get("commit")))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回归背书完整性守卫（#236）")
    ap.add_argument("mode", choices=["stamp", "check"])
    ap.add_argument("--marker", required=True)
    ap.add_argument("--quiet-ok", action="store_true")
    args = ap.parse_args(argv)
    # #223：判词是中文，编码必须自己证明而不是相信调用方传的 -X utf8——
    # 拼成 `-X utf-8` 时解释器静默忽略该选项，坏门禁会伪装成有结论的门禁。
    if not getattr(sys.flags, "utf8_mode", 0):
        print("[py-mutation-guard] FAIL-LOUD 子进程未处于 UTF-8 模式（-X utf8 被拼错或被忽略），"
              "中文判词不可信 ⇒ 本次守卫不作结论", file=sys.stderr)
        return 5
    marker = Path(args.marker)
    if not marker.is_absolute():
        marker = _root() / marker
    if args.mode == "stamp":
        return stamp(marker)
    return check(marker, args.quiet_ok)


if __name__ == "__main__":
    sys.exit(main())
