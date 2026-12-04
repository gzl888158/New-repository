"""复杂度冻结门禁（#5）
======================
背景：生产代码已达 271 文件 / 约 23 万 LOC / 160+ 个超百行函数（最大 1509 行），
复杂度与实际启用的能力严重倒挂。本脚本不重构存量（风险不可控），而是**锁死恶化**：

三条冻结基线（对比 scripts/complexity_baseline.json）：
  A. 总 LOC 净增长为 0——新功能应通过拆分新文件/删减冗余腾挪空间；
  B. 存量文件行数不得增加（删减允许）——阻止继续往 scheduler/order_executor
     等巨型文件里堆逻辑，倒逼新逻辑落到新模块；
  C. 超长函数（≥ func_soft_limit 行）：存量冻结长度不得增加，新函数不得达到
     软上限——阻止新增"巨石函数"。
  D.（#262）口径自检：顶层含 .py 的目录必须显式归类为生产/非生产，登记表不得
     指向不存在的目录——否则整包静默出局，"总量没涨"可能只是搬出了视野。
     #294：只有"存在但未登记"（unclassified）算违规（它才真能量代码）；
     "登记但不存在"（phantom）不缩水量，降为提示，否则部分树永远无法重锚。

任何增长必须显式执行 `python scripts/complexity_freeze.py --update` 刷新基线，
基线 diff 即审计痕迹（汇报时须说明净增行数与理由）。

用法：
  python scripts/complexity_freeze.py            # 检查（违规则退出码 1）
  python scripts/complexity_freeze.py --update   # 重新生成基线
  python scripts/complexity_freeze.py --report   # 打印 Top 大文件/长函数报告

零第三方依赖（仅 ast/os/json），tests/unit/test_complexity_freeze.py 覆盖。
"""
import argparse
import ast
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

# 生产包目录（tests/scripts/examples/alembic/backups 不计入生产口径）
# #262：dashboard（38 文件 / 16,083 LOC）与 visualize（4 文件）原不在口径内，
# dashboard_api.py 拆成 34 个模块后「总量看起来没涨」正是这个视野漏洞的产物。
PRODUCTION_DIRS = [
    "analysis", "app", "backtest", "configs", "core", "dashboard", "data",
    "decision", "eval", "execution", "kernel", "live", "monitoring",
    "orchestration", "review", "risk", "sandbox", "services", "strategies",
    "utils", "visualize",
]
# 非生产目录必须显式登记：新增顶层包若两边都没列，scope_audit() 会把它判为漏洞
NON_PRODUCTION_DIRS = ["alembic", "examples", "scripts", "tests", "tools", "qbot"]
# 根目录生产入口（下划线前缀的临时探查脚本自动排除）
ROOT_ENTRY_GLOB = "*.py"
ROOT_ENTRY_EXCLUDE_PREFIX = "_"
# 根目录一次性验证脚本已归档至 tools/archive/
ROOT_ENTRY_EXCLUDE_FILES: set[str] = set()

FUNC_SOFT_LIMIT = 150       # 新函数达到此行数即违规；存量仅冻结
BASELINE_NAME = "complexity_baseline.json"
BASELINE_VERSION = 1


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _is_root_entry(path: Path) -> bool:
    return (path.is_file()
            and path.suffix == ".py"
            and path.name not in ROOT_ENTRY_EXCLUDE_FILES
            and not path.name.startswith(ROOT_ENTRY_EXCLUDE_PREFIX))


def collect_production_files(root: Path) -> List[Path]:
    """枚举全部生产 Python 文件（排序保证结果稳定）。"""
    files: List[Path] = []
    for dirname in PRODUCTION_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" not in path.parts:
                files.append(path)
    for path in root.glob(ROOT_ENTRY_GLOB):
        if _is_root_entry(path):
            files.append(path)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def scope_audit(root: Path) -> dict:
    """检查冻结口径自身的完整性，返回 fail-loud 清单（#262/#222 同族：门禁静默漏算）。

    - unclassified：顶层目录含 .py 却既不在生产也不在非生产登记表内 ⇒ 整包静默出局；
    - phantom：登记表指向不存在的目录 ⇒ 目录改名/删除后口径静默缩水；
    - empty_prod：登记为生产但没有任何 .py 的目录（提示，不算违规）。
    """
    top = {}
    for entry in root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        n = sum(1 for p in entry.rglob("*.py") if "__pycache__" not in p.parts)
        if n:
            top[entry.name] = n
    unclassified = sorted(
        f"{name}/ ({n} 文件) 既不在 PRODUCTION_DIRS 也不在 NON_PRODUCTION_DIRS"
        for name, n in top.items()
        if name not in PRODUCTION_DIRS and name not in NON_PRODUCTION_DIRS)
    phantom = sorted(
        f"{name} 在登记表内但目录不存在或没有任何 .py（口径静默缩水）"
        for name in PRODUCTION_DIRS + NON_PRODUCTION_DIRS if not (root / name).is_dir())
    empty_prod = sorted(
        f"{name}/ 存在但 0 个 .py"
        for name in PRODUCTION_DIRS
        if (root / name).is_dir() and name not in top)
    return {"unclassified": unclassified, "phantom": phantom, "empty_prod": empty_prod,
            "top_level": dict(sorted(top.items()))}


def _long_functions(source: str, rel: str, soft_limit: int) -> Dict[str, int]:
    """提取达到软上限的函数（同文件同名取最大跨度，key 不绑行号以防漂移误报）。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    found: Dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            if length >= soft_limit:
                key = f"{rel}::{node.name}"
                if length > found.get(key, 0):
                    found[key] = length
    return found


def scan(root: Path, soft_limit: int = FUNC_SOFT_LIMIT) -> dict:
    """扫描生产代码，返回快照（JSON 安全）。"""
    files = collect_production_files(root)
    file_locs: Dict[str, int] = {}
    functions: Dict[str, int] = {}
    total = 0
    for path in files:
        rel = path.relative_to(root).as_posix()
        source = path.read_text(encoding="utf-8")
        loc = len(source.splitlines())
        file_locs[rel] = loc
        total += loc
        functions.update(_long_functions(source, rel, soft_limit))
    return {
        "version": BASELINE_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "func_soft_limit": soft_limit,
        "file_count": len(files),
        "total_loc": total,
        "files": dict(sorted(file_locs.items())),
        "functions": dict(sorted(functions.items())),
    }


def evaluate(snapshot: dict, baseline: dict) -> Tuple[List[str], List[str]]:
    """对比快照与基线，返回 (违规说明, 允许的提示)；违规为空=通过冻结门禁。"""
    violations: List[str] = []
    infos: List[str] = []
    soft_limit = int(baseline.get("func_soft_limit", FUNC_SOFT_LIMIT))

    # 规则 A：总 LOC 净冻结
    base_total = int(baseline.get("total_loc", 0))
    cur_total = int(snapshot.get("total_loc", 0))
    if cur_total > base_total:
        violations.append(
            f"[A] 生产总 LOC 净增长 {cur_total - base_total:+d} "
            f"({base_total} -> {cur_total})；冻结要求净增长<=0，"
            f"新功能请拆分新文件或删减冗余腾挪，确认接受后执行 "
            f"python scripts/complexity_freeze.py --update 显式刷新基线")

    # 规则 B：存量文件不得变长（新文件由规则 A 的总量预算约束，单列提示）
    base_files = baseline.get("files", {})
    cur_files = snapshot.get("files", {})
    grown = [(rel, base_files[rel], loc)
             for rel, loc in cur_files.items()
             if rel in base_files and loc > base_files[rel]]
    for rel, old, new in sorted(grown, key=lambda x: -(x[2] - x[1])):
        violations.append(
            f"[B] 文件膨胀 {rel}: {old} -> {new} 行 (+{new - old})；"
            f"存量文件已冻结，请把新逻辑放到新模块")
    new_files = sorted(set(cur_files) - set(base_files))
    if new_files and cur_total <= base_total:
        # 新文件但总量未超：允许（靠删减腾挪），仅提示
        infos.append(f"新文件（总量未超，允许）: {', '.join(new_files)}")

    # 规则 C：超长函数冻结 + 新函数软上限
    base_funcs = baseline.get("functions", {})
    cur_funcs = snapshot.get("functions", {})
    grown_funcs = [(k, base_funcs[k], v)
                   for k, v in cur_funcs.items()
                   if k in base_funcs and v > base_funcs[k]]
    for key, old, new in sorted(grown_funcs, key=lambda x: -(x[2] - x[1])):
        violations.append(
            f"[C] 超长函数继续增长 {key}: {old} -> {new} 行；请先拆分而非加长")
    new_long = sorted((k, v) for k, v in cur_funcs.items() if k not in base_funcs)
    for key, length in new_long:
        violations.append(
            f"[C] 新函数过长 {key}: {length} 行 >= 软上限 {soft_limit}；"
            f"请拆分为小函数（重命名存量函数等同新函数）")
    return violations, infos


def baseline_path(root: Path) -> Path:
    return Path(__file__).resolve().parent / BASELINE_NAME


def check(root: Path) -> Tuple[List[str], List[str], dict, dict]:
    """加载基线并评估；基线缺失抛 FileNotFoundError。"""
    path = baseline_path(root)
    if not path.exists():
        raise FileNotFoundError(
            f"复杂度基线缺失: {path}；请先执行 "
            f"python scripts/complexity_freeze.py --update")
    baseline = json.loads(path.read_text(encoding="utf-8"))
    snapshot = scan(root, int(baseline.get("func_soft_limit", FUNC_SOFT_LIMIT)))
    violations, infos = evaluate(snapshot, baseline)
    scope = scope_audit(root)
    # #294：只有 unclassified 能藏代码（存在但未登记）。phantom＝登记目录不存在，
    # 里面本来就没有 .py ⇒ 不缩水量，降级为提示；否则任何部分树都无法重锚，元门禁失去可执行性。
    violations += [f"[D] 口径漏洞 {item}" for item in scope["unclassified"]]
    infos += [f"口径提示 {item}" for item in scope["phantom"] + scope["empty_prod"]]
    return violations, infos, snapshot, baseline


def update(root: Path) -> dict:
    scope = scope_audit(root)
    # #294：拒绝条件只保留 unclassified（存在但未登记＝真能藏代码）。
    # phantom＝登记目录不在，里面本来就没有 .py，重锚不会掩盖任何量；把它当漏洞
    # 会让任何部分树（单测 fixture、子集检出）永远无法建基线，元门禁失去可执行性。
    holes = scope["unclassified"]
    if holes:
        raise RuntimeError(
            "拒绝重锚：冻结口径本身有漏洞，先把目录归类再 --update\n  " + "\n  ".join(holes))
    snapshot = scan(root)
    baseline_path(root).write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return snapshot


def report(root: Path) -> str:
    snapshot = scan(root)
    lines = [
        f"生产文件数: {snapshot['file_count']}",
        f"生产总 LOC: {snapshot['total_loc']}",
        f"超长函数(>={snapshot['func_soft_limit']}行): {len(snapshot['functions'])} 个",
        "",
        "Top 15 大文件:",
    ]
    for rel, loc in sorted(snapshot["files"].items(), key=lambda x: -x[1])[:15]:
        lines.append(f"  {loc:6d}  {rel}")
    lines.append("")
    lines.append("Top 10 超长函数:")
    for key, length in sorted(snapshot["functions"].items(), key=lambda x: -x[1])[:10]:
        lines.append(f"  {length:5d}  {key}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生产代码复杂度冻结门禁")
    parser.add_argument("--update", action="store_true", help="重新生成冻结基线")
    parser.add_argument("--report", action="store_true", help="打印现状报告")
    args = parser.parse_args(argv)

    root = _repo_root()
    if args.report:
        print(report(root))
        return 0
    if args.update:
        snap = update(root)
        print(f"基线已刷新: {baseline_path(root)}")
        print(f"  文件数={snap['file_count']} 总LOC={snap['total_loc']} "
              f"超长函数={len(snap['functions'])}")
        return 0

    try:
        violations, infos, snapshot, baseline = check(root)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    for info in infos:
        print(f"[complexity-freeze][info] {info}")
    if not violations:
        print(f"[complexity-freeze] PASS  文件={snapshot['file_count']} "
              f"LOC={snapshot['total_loc']} (基线 {baseline['total_loc']})")
        return 0
    print("[complexity-freeze] FAIL 复杂度冻结门禁检测到以下问题：", file=sys.stderr)
    for v in violations:
        print("  " + v, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
