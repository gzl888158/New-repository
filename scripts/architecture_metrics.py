"""架构耦合指标门禁（P2-3）
============================
背景：复杂度冻结门禁（complexity_freeze）只约束"文件行数 / 单函数长度"，
dependency_guard 只冻结 core/risk/execution 三个包的反向边。两者都无法阻止
**包级耦合继续腐化**——例如新包开始依赖十几个包，或两个包重新形成双向环。

本脚本以"包"为节点统计三个指标，并与基线比对：

  A. 环（cycles）：存在 a->b 且 b->a 的包对。新出现的环直接失败；环消失是进展。
  B. fan-out：每个包直接依赖的其它包集合。新增依赖方向（包 A 新依赖包 B）失败，
     减少允许——阻止"上帝包"继续扩散。
  C. fan-in：被多少包依赖（仅统计与报告，不设门禁）。底层共享包（kernel/utils）
     被广泛依赖是正常的，fan-in 增长本身不代表腐化；报告用于识别隐式 hub。

口径：
  - 节点 = PRODUCTION_DIRS 下含 .py 的顶层包（复用 complexity_freeze 的生产口径）；
  - 根目录一次性入口脚本（main.py 等）不作为节点，避免编排噪声；
  - 只统计跨包 import 边，包内 import 不计。

用法：
  python scripts/architecture_metrics.py            # 检查（违规退出码 1）
  python scripts/architecture_metrics.py --update   # 刷新基线（留痕）
  python scripts/architecture_metrics.py --report   # 打印 fan-in/out 矩阵
"""
import argparse
import ast
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Set, Tuple

BASELINE_NAME = "architecture_baseline.json"
BASELINE_VERSION = 1
_SELF_SCRIPT = Path(__file__).resolve()


def _repo_root() -> Path:
    return _SELF_SCRIPT.parent.parent


def _load_complexity_module():
    """复用 complexity_freeze.PRODUCTION_DIRS / collect_production_files（单一口径）。"""
    script = _SELF_SCRIPT.parent / "complexity_freeze.py"
    spec = importlib.util.spec_from_file_location("_complexity_freeze_for_arch", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _package_of(rel: str, packages: Iterable[str]) -> str:
    """文件相对路径 → 所属包（顶层目录名）；不在包内的返回空串。"""
    head = rel.split("/", 1)[0]
    return head if head in packages else ""


def collect_packages(root: Path) -> List[str]:
    """生产包 = PRODUCTION_DIRS 下真实存在且含 .py 的顶层目录。"""
    cf = _load_complexity_module()
    files = cf.collect_production_files(root)
    found: Set[str] = set()
    for path in files:
        rel = path.relative_to(root).as_posix()
        pkg = _package_of(rel, cf.PRODUCTION_DIRS)
        if pkg:
            found.add(pkg)
    return sorted(found)


def _imported_packages(source: str, self_pkg: str, known: Set[str]) -> Set[str]:
    """抽取单个文件中跨包 import 的目标包集合（包内自引用不计）。"""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    deps: Set[str] = set()
    for node in ast.walk(tree):
        modules: List[str] = []
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        for mod in modules:
            dst = mod.split(".", 1)[0]
            if dst in known and dst != self_pkg:
                deps.add(dst)
    return deps


def collect_edges(root: Path) -> Dict[str, Set[str]]:
    """返回 {包: 依赖包集合}（fan-out 邻接表）。"""
    cf = _load_complexity_module()
    packages = collect_packages(root)
    known = set(packages)
    edges: Dict[str, Set[str]] = {pkg: set() for pkg in packages}
    for path in cf.collect_production_files(root):
        rel = path.relative_to(root).as_posix()
        pkg = _package_of(rel, known)
        if not pkg:
            continue
        edges[pkg] |= _imported_packages(
            path.read_text(encoding="utf-8-sig", errors="replace"), pkg, known
        )
    return edges


def metrics(edges: Dict[str, Set[str]]) -> dict:
    """由邻接表导出 cycles / fan_out / fan_in（全部 JSON 安全）。"""
    fan_out = {pkg: sorted(deps) for pkg, deps in sorted(edges.items())}
    fan_in: Dict[str, List[str]] = {pkg: [] for pkg in edges}
    for src, deps in edges.items():
        for dst in deps:
            fan_in[dst].append(src)
    fan_in = {pkg: sorted(srcs) for pkg, srcs in sorted(fan_in.items())}
    cycles: List[str] = []
    seen: Set[Tuple[str, str]] = set()
    for src, deps in edges.items():
        for dst in deps:
            if src in edges.get(dst, set()):
                pair = tuple(sorted((src, dst)))
                if pair in seen:
                    continue
                seen.add(pair)
                cycles.append(f"{pair[0]} <-> {pair[1]}")
    return {
        "cycles": sorted(cycles),
        "fan_out": fan_out,
        "fan_in": fan_in,
    }


def evaluate(current: dict, baseline: dict) -> Tuple[List[str], List[str]]:
    """返回 (违规, 提示)。违规为空即通过。

    #292：基线漏登记的包（`complexity_freeze.PRODUCTION_DIRS` 扩面后被动进入扫描）
    与「本轮真新增的耦合」必须分开措辞。把首次可见的既有环说成「新增包级双向依赖环」
    ＝让门禁输出反向结论（与 #290 同族：读数的形状没问题，结论的归属错了）。
    两类都仍然红：扩面项要么把耦合修成单向，要么显式 --update 重锚并留痕。
    """
    violations: List[str] = []
    infos: List[str] = []

    base_out = baseline.get("fan_out", {})
    new_pkgs = sorted(set(current["fan_out"]) - set(base_out))
    if new_pkgs:
        # 一行只挂一个标签：这里若写 "[A]"/"[B]"，任何按标签取判词的谓词都会误命中（#289 同族）
        violations.append(
            f"[S] 口径扩面：{', '.join(new_pkgs)} 首次纳入扫描"
            f"（基线 {len(base_out)} 包 -> 现 {len(current['fan_out'])} 包）"
            f"⇒ 下列 A/B 条目的归属是既有耦合，非本轮新增"
        )

    base_cycles = set(baseline.get("cycles", []))
    for cycle in current["cycles"]:
        if cycle in base_cycles:
            continue
        left, _, right = cycle.partition(" <-> ")
        if new_pkgs and (left in new_pkgs or right in new_pkgs):
            violations.append(
                f"[A] 包级双向依赖环 {cycle}；因 {', '.join(new_pkgs)} 扩面才首次可见"
                f"＝既有耦合，须单独一轮改单向（共享逻辑下沉 kernel/，或按接口注入），"
                f"确认接受现状再 --update 冻结并留痕"
            )
        else:
            violations.append(
                f"[A] 新增包级双向依赖环 {cycle}；请改为单向依赖"
                f"（共享逻辑下沉 kernel/，或按接口注入）"
            )

    for pkg, deps in current["fan_out"].items():
        if pkg in new_pkgs:
            violations.append(
                f"[B] 包 {pkg} 首次纳入扫描：fan-out {len(deps)}"
                f"（{', '.join(deps)}）⇒ 无历史可比，须 --update 建立基线"
            )
            continue
        allowed = set(base_out.get(pkg, []))
        added = sorted(set(deps) - allowed)
        if added:
            violations.append(
                f"[B] 包 {pkg} 新增依赖 {', '.join(added)}"
                f"（fan-out {len(allowed)} -> {len(set(deps))}）；"
                f"确有必要请 --update 并说明理由"
            )

    # fan-in 仅报告：识别隐式 hub（被 >=8 个包依赖）
    hubs = sorted(
        ((pkg, len(srcs)) for pkg, srcs in current["fan_in"].items() if len(srcs) >= 8),
        key=lambda x: (-x[1], x[0]),
    )
    if hubs:
        infos.append("高 fan-in 包（>=8）: " + ", ".join(f"{p}({n})" for p, n in hubs))
    return violations, infos


def scope_delta(current: dict, baseline: dict) -> Tuple[List[str], List[str]]:
    """#292：重锚回执必须说清「口径变了多少包」，否则读者无法区分「冻结既有现实」与
    「批准新增耦合」。基线没有旧快照时（首次建基线）返回空对，不能伪造差集。
    """
    if not baseline.get("fan_out"):
        return [], []
    base_pkgs = set(baseline["fan_out"])
    cur_pkgs = set(current.get("fan_out", {}))
    return sorted(cur_pkgs - base_pkgs), sorted(base_pkgs - cur_pkgs)


def baseline_path(root: Path) -> Path:
    return _SELF_SCRIPT.parent / BASELINE_NAME


def scan(root: Path) -> dict:
    current = metrics(collect_edges(root))
    return {
        "version": BASELINE_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "cycles": current["cycles"],
        "fan_out": current["fan_out"],
        "fan_in": current["fan_in"],
    }


def check(root: Path) -> Tuple[List[str], List[str], dict, dict]:
    path = baseline_path(root)
    if not path.exists():
        raise FileNotFoundError(
            f"架构指标基线缺失: {path}；请先执行 "
            f"python scripts/architecture_metrics.py --update"
        )
    baseline = json.loads(path.read_text(encoding="utf-8"))
    snapshot = scan(root)
    violations, infos = evaluate(snapshot, baseline)
    return violations, infos, snapshot, baseline


def update(root: Path) -> dict:
    snapshot = scan(root)
    baseline_path(root).write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return snapshot


def previous_baseline(root: Path) -> dict:
    """#292：重锚前先把旧基线读出来，否则口径变更量当场不可知。"""
    path = baseline_path(root)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def report(root: Path) -> str:
    snap = scan(root)
    lines = [
        f"包数: {len(snap['fan_out'])}",
        f"环数: {len(snap['cycles'])}",
        "",
        "包级依赖矩阵（fan-out / fan-in）：",
    ]
    for pkg, deps in snap["fan_out"].items():
        lines.append(
            f"  {pkg:14s} out={len(deps):2d} in={len(snap['fan_in'].get(pkg, [])):2d}  "
            f"-> {', '.join(deps)}"
        )
    if snap["cycles"]:
        lines.append("")
        lines.append("环:")
        lines.extend(f"  {c}" for c in snap["cycles"])
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="架构耦合指标门禁（fan-in/out + 环）")
    parser.add_argument("--update", action="store_true", help="刷新基线")
    parser.add_argument("--report", action="store_true", help="打印依赖矩阵")
    args = parser.parse_args(argv)

    root = _repo_root()
    if args.report:
        print(report(root))
        return 0
    if args.update:
        prev = previous_baseline(root)          # 必须先读：update() 会覆盖同一份文件
        snap = update(root)
        print(f"基线已刷新: {baseline_path(root)}")
        print(f"  包数={len(snap['fan_out'])} 环数={len(snap['cycles'])}")
        added, removed = scope_delta(snap, prev)
        if added or removed:
            print(f"  [S] 口径变更 新纳入={', '.join(added) or '无'} "
                  f"移出={', '.join(removed) or '无'}（对比上一份基线）")
        if snap["cycles"]:
            print(f"  既有环（本次仅冻结现状，不等于批准）: {', '.join(snap['cycles'])}")
        return 0

    try:
        violations, infos, snapshot, baseline = check(root)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    for info in infos:
        print(f"[architecture-metrics][info] {info}")
    if not violations:
        print(f"[architecture-metrics] PASS 包={len(snapshot['fan_out'])} "
              f"环={len(snapshot['cycles'])} (基线 环={len(baseline.get('cycles', []))})")
        return 0
    print("[architecture-metrics] FAIL 检测到架构耦合恶化：", file=sys.stderr)
    for v in violations:
        print("  " + v, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
