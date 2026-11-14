"""异步阻塞守卫（#6）
=====================
背景：生产代码里存在大量「async 函数内直接调用同步 okx_client 方法」的存量模式，
这些调用会卡住事件循环，已多次引发 order_persistence 5s 超时、对账延迟等故障。
逐点修复边际递减，本脚本改为**冻结存量、阻断新增**：

  A. 自动从 core/okx_client.py 推导「敏感方法」：公开、非 async、且（直接或经一层
     私有辅助）调用 _make_request 的方法；
  B. 扫描生产目录，收集 async 函数内对这些方法的**直接**调用（已 await 的调用、
     同步函数内的调用、非 okx_client 接收者的调用都不算）；
  C. 与 scripts/blocking_rest_baseline.json 对比：新出现或次数增加即失败；
  D. 传递型（async → 同类同步 helper → 同步 REST）由 blocking_rest_transitive 检测，
     key 带 ~via 后缀并入同一基线——2026-11-14 实盘 loop_lag_monitor 抓到的首个阻塞点
     正是这条 B 看不见的路径，当时本守卫报 PASS。

任何新增必须显式执行 --update 刷新基线，基线 diff 即审计痕迹。

规则 D 遗留 8 处的处置口径（2026-11-14）：纯读取路径（get_ticker / get_algo_orders /
get_positions / get_instrument_info / get_account_info / get_all_bills_paginated）已全部
改为调用点 await asyncio.to_thread(...)，17 处，逐行净 0。剩下的 cancel_conditional_order、
_persist_algo_fill、_scan_position_age、check_prelaunch_gate 故意留在循环上：它们既发 REST
又改写 _active_orders / 成交账本 / 告警节流表 / 审计门禁等进程内共享状态。把它们挪进线程
会与事件循环线程上的同字典遍历（has_active_conditional_orders、cancel_all_conditional_orders
等）并发，最坏情况触发 "dictionary changed size during iteration" ——挂单状态表是资金安全
的核心结构，宁可在这些路径上多等一个往返，也不引入竞态。真要根治需先给这几处加显式串行化
（单线程 executor 或 asyncio.Lock 保护的 async 版本），属独立工单，见任务 #57。

用法：
  python scripts/blocking_rest_guard.py            # 检查（违规则退出码 1）
  python scripts/blocking_rest_guard.py --update   # 重新生成基线
"""
import argparse
import ast
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Set

# 与 complexity_freeze.py 保持一致的生产口径
PRODUCTION_DIRS = [
    "analysis", "app", "backtest", "configs", "core", "data", "decision", "eval",
    "execution", "kernel", "live", "market_data", "monitoring", "review", "risk",
    "sandbox", "services", "strategies", "utils",
]
ROOT_ENTRY_GLOB = "*.py"
ROOT_ENTRY_EXCLUDE_PREFIX = "_"

OKX_CLIENT_REL = "core/okx_client.py"
BASELINE_NAME = "blocking_rest_baseline.json"
BASELINE_VERSION = 1
_TRANSITIVE = None
# 同步 HTTP 入口：命中即视为该方法会阻塞
REQUEST_CALLS = {
    "_make_request", "_async_make_request", "_request_with_retry",
    "_send_request", "_request",
}
# 视为 okx_client 接收者的属性名
RECEIVER_NAMES = {"okx_client", "_okx_client"}


def _transitive():
    """惰性加载规则 D 检测器：tests 用 importlib 按路径载入本脚本，sys.path 里没有 scripts/。"""
    global _TRANSITIVE
    if _TRANSITIVE is None:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import blocking_rest_transitive
        _TRANSITIVE = blocking_rest_transitive
    return _TRANSITIVE


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def collect_production_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirname in PRODUCTION_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" not in path.parts:
                files.append(path)
    for path in root.glob(ROOT_ENTRY_GLOB):
        if (path.is_file() and path.suffix == ".py"
                and not path.name.startswith(ROOT_ENTRY_EXCLUDE_PREFIX)):
            files.append(path)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def collect_sync_io_methods(root: Path) -> Set[str]:
    """okx_client 中会发起同步 HTTP 的公开方法名。"""
    source = (root / OKX_CLIENT_REL).read_text(encoding="utf-8-sig")
    tree = ast.parse(source)
    methods: Dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods[item.name] = item

    memo: Dict[str, bool] = {}

    def calls_request(name: str, seen: frozenset) -> bool:
        if name in memo:
            return memo[name]
        node = methods.get(name)
        if node is None or isinstance(node, ast.AsyncFunctionDef) or name in seen:
            return False
        seen = seen | {name}
        result = False
        for sub in ast.walk(node):
            if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)):
                continue
            callee = sub.func.attr
            if callee in REQUEST_CALLS or callee in methods and calls_request(callee, seen):
                result = True
                break
        memo[name] = result
        return result

    return {
        name for name, node in methods.items()
        if not name.startswith("_")
        and isinstance(node, ast.FunctionDef)
        and calls_request(name, frozenset())
    }


def _receiver_names(call: ast.Call) -> List[str]:
    names: List[str] = []
    node = call.func.value
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        names.append(node.id)
    return names


def scan_source(source: str, rel: str, sensitive: Set[str]) -> List[str]:
    """返回该文件中的违规 key 列表（file::function::method）。"""
    tree = ast.parse(source)
    awaited = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await)}
    found: List[str] = []

    def walk(node: ast.AST, stack: List[ast.AST]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.AsyncFunctionDef, ast.FunctionDef)):
                walk(child, stack + [child])
                continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr in sensitive and id(child) not in awaited
                    and stack and isinstance(stack[-1], ast.AsyncFunctionDef)):
                if any(name in RECEIVER_NAMES for name in _receiver_names(child)):
                    found.append(f"{rel}::{stack[-1].name}::{child.func.attr}")
            walk(child, stack)

    walk(tree, [])
    return found


def scan(root: Path, sensitive: Set[str]) -> Dict[str, int]:
    current: Dict[str, int] = {}
    for path in collect_production_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8-sig")
            keys = scan_source(source, rel, sensitive) + _transitive().scan_source(source, rel, sensitive)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for key in keys:
            current[key] = current.get(key, 0) + 1
    return dict(sorted(current.items()))


def baseline_path(root: Path) -> Path:
    return Path(__file__).resolve().parent / BASELINE_NAME


def evaluate(current: Dict[str, int], baseline: dict) -> List[str]:
    allowed = baseline.get("violations", {})
    problems: List[str] = []
    for key, count in current.items():
        if key not in allowed:
            problems.append(f"新增阻塞调用 {key} x{count}")
        elif count > allowed[key]:
            problems.append(f"阻塞调用增加 {key}: {allowed[key]} -> {count}")
    return problems


def check(root: Path) -> tuple:
    path = baseline_path(root)
    if not path.exists():
        raise FileNotFoundError(
            f"阻塞基线缺失: {path}；请先执行 python scripts/blocking_rest_guard.py --update"
        )
    baseline = json.loads(path.read_text(encoding="utf-8"))
    sensitive = collect_sync_io_methods(root)
    current = scan(root, sensitive)
    return evaluate(current, baseline), current, baseline, sensitive


def update(root: Path) -> dict:
    sensitive = collect_sync_io_methods(root)
    current = scan(root, sensitive)
    snapshot = {
        "version": BASELINE_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "sensitive_methods": sorted(sensitive),
        "violations": current,
    }
    baseline_path(root).write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return snapshot


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="异步阻塞守卫：冻结存量、阻断新增")
    parser.add_argument("--update", action="store_true", help="重新生成基线")
    args = parser.parse_args(argv)

    root = _repo_root()
    if args.update:
        snap = update(root)
        print(f"基线已刷新: {baseline_path(root)}")
        print(f"  敏感方法={len(snap['sensitive_methods'])} 存量违规={sum(snap['violations'].values())}")
        return 0

    try:
        problems, current, baseline, sensitive = check(root)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not problems:
        print(f"[blocking-rest-guard] PASS 存量={sum(current.values())} "
              f"(基线 {sum(baseline.get('violations', {}).values())}) 敏感方法={len(sensitive)}")
        return 0
    print("[blocking-rest-guard] FAIL 检测到新增阻塞式 REST 调用：", file=sys.stderr)
    for problem in problems:
        print("  " + problem, file=sys.stderr)
    print("  → 请改用 okx_client 的 *_async 方法，或显式执行 "
          "python scripts/blocking_rest_guard.py --update 刷新基线", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
