"""依赖方向守卫（P0-4）
=======================
背景：`core` 包同时承载基础设施与编排层（scheduler/AGI），导致
`core -> risk/execution` 与 `risk/execution -> core` 形成包级双向依赖。
彻底解耦需要把编排层迁出 core（或把共享底层模块下沉到 kernel），属多轮重构；
在此之前先用本脚本**冻结反向依赖**：risk/execution 对 core 的 import 只允许减少，
新增即失败。

  A. 扫描 core/risk/execution 三个包的跨包 import 边；
  B. 反向边（risk->core、execution->core、execution->risk）与基线逐 key 比对：
     新 key 或次数增加 → 失败；减少视为解耦进展，允许。
  C. `--update` 刷新基线；`--report` 打印当前矩阵。

用法：
  python scripts/dependency_guard.py            # 检查
  python scripts/dependency_guard.py --update   # 刷新基线
  python scripts/dependency_guard.py --report   # 打印依赖矩阵
"""
import argparse
import ast
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

PACKAGES = ("core", "risk", "execution")
# 反向依赖：key 为 "<src> -> <dst>::<imported module>"
REVERSE_PAIRS = {("risk", "core"), ("execution", "core"), ("execution", "risk")}
BASELINE_NAME = "dependency_baseline.json"
BASELINE_VERSION = 1


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def scan_edges(root: Path):
    """返回 {(src, dst, module): count}。"""
    edges: Counter = Counter()
    for pkg in PACKAGES:
        base = root / pkg
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                modules = []
                if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    modules.append(node.module)
                elif isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                for mod in modules:
                    dst = mod.split(".")[0]
                    if dst in PACKAGES and dst != pkg:
                        edges[(pkg, dst, mod)] += 1
    return edges


def reverse_view(edges) -> dict:
    view = {}
    for (src, dst, mod), count in edges.items():
        if (src, dst) in REVERSE_PAIRS:
            view[f"{src} -> {dst}::{mod}"] = count
    return dict(sorted(view.items()))


def baseline_path(root: Path) -> Path:
    return Path(__file__).resolve().parent / BASELINE_NAME


def evaluate(current: dict, baseline: dict):
    allowed = baseline.get("reverse_edges", {})
    problems = []
    for key, count in current.items():
        if key not in allowed:
            problems.append(f"新增反向依赖 {key} x{count}")
        elif count > allowed[key]:
            problems.append(f"反向依赖增加 {key}: {allowed[key]} -> {count}")
    return problems


def check(root: Path):
    path = baseline_path(root)
    if not path.exists():
        raise FileNotFoundError(
            f"依赖基线缺失: {path}；请先执行 python scripts/dependency_guard.py --update"
        )
    baseline = json.loads(path.read_text(encoding="utf-8"))
    current = reverse_view(scan_edges(root))
    return evaluate(current, baseline), current, baseline


def update(root: Path) -> dict:
    current = reverse_view(scan_edges(root))
    snapshot = {
        "version": BASELINE_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "reverse_edges": current,
    }
    baseline_path(root).write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return snapshot


def report(root: Path) -> None:
    edges = scan_edges(root)
    pairs = Counter()
    for (src, dst, _mod), count in edges.items():
        pairs[(src, dst)] += count
    print("跨包依赖矩阵（次数）：")
    for (src, dst), count in sorted(pairs.items()):
        flag = " [反向]" if (src, dst) in REVERSE_PAIRS else ""
        print(f"  {src:10s} -> {dst:10s} {count:4d}{flag}")
    print(f"  反向边合计: {sum(reverse_view(edges).values())}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="依赖方向守卫（冻结反向依赖）")
    parser.add_argument("--update", action="store_true", help="刷新基线")
    parser.add_argument("--report", action="store_true", help="打印依赖矩阵")
    args = parser.parse_args(argv)
    root = _repo_root()
    if args.report:
        report(root)
        return 0
    if args.update:
        snap = update(root)
        print(f"基线已刷新: {baseline_path(root)}")
        print(f"  反向边 key={len(snap['reverse_edges'])} 次数={sum(snap['reverse_edges'].values())}")
        return 0
    try:
        problems, current, baseline = check(root)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not problems:
        print(f"[dependency-guard] PASS 反向边={sum(current.values())} "
              f"(基线 {sum(baseline.get('reverse_edges', {}).values())})")
        return 0
    print("[dependency-guard] FAIL 检测到新增/加重的反向依赖：", file=sys.stderr)
    for problem in problems:
        print("  " + problem, file=sys.stderr)
    print("  → 反向依赖应改为依赖 core.interfaces 协议或下沉共享模块；"
          "如确有必要请执行 --update 并说明理由", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
