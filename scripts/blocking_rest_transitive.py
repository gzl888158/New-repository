"""经同类同步 helper 传递的阻塞式 REST 检测（blocking_rest_guard 规则 D）。

为什么需要：主守卫只抓 async 函数里**直接**调用 okx_client 同步方法，留下一个致命盲区——
async → 同类同步 helper → 同步 REST。2026-11-14 13:36:40 实盘 loop_lag_monitor 上线后抓到的
第一个阻塞栈正是这条路径（当时主守卫报 PASS）：
    --- thread MainThread#42736 ---            ← 事件循环就坐在这个线程上
        strategies/spot_grid_strategy.py:894 in _get_current_holdings
        core/okx_client.py:1958 in get_spot_balance
        ... requests/adapters.py:486 in send → urllib3 → http.client._read_status → ssl.read
调用点（_trigger_grid_order 等 5 处）全是 async，helper 却是同步的；HTTP 往返期间下单、巡检、
闸门协程一起冻结。

口径：
- 按类建方法索引：某同步方法「阻塞」= 它直接调用敏感 REST，或经 self.<同类同步方法> 传递可达；
- 显式卸载白名单（asyncio.to_thread / run_in_executor / executor.submit 的首个函数实参）与
  await 表达式都不计——那是库内既有的正确写法，不能误伤；
- 输出 key 带 ~via 后缀，由主守卫并入同一份基线一起冻结、一起报新增。

局限：只解析类体内直接定义的方法，跨 Mixin 组合的 self 调用看不见；那部分残留靠
loop_lag_monitor 在运行时兜底。用法：python scripts/blocking_rest_transitive.py（有发现即退出 1）
"""
import argparse
import ast
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple

OFFLOAD_NAMES = {"to_thread", "run_in_executor", "submit"}
RECEIVER_NAMES = {"okx_client", "_okx_client"}
SELF_NAMES = {"self", "cls"}


def _receiver_names(call: ast.Call) -> List[str]:
    names: List[str] = []
    node = call.func.value
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        names.append(node.id)
    return names


def _is_client_call(call: ast.Call, sensitive: Set[str]) -> bool:
    """X.okx_client.<敏感同步方法>(...) 形式的直调。"""
    return (isinstance(call.func, ast.Attribute) and call.func.attr in sensitive
            and any(name in RECEIVER_NAMES for name in _receiver_names(call)))


def _self_name(call: ast.Call) -> str:
    """严格取 self.<method> 的方法名（self.a.b() 不算，避免把客户端方法当 helper）。"""
    func = call.func
    if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
            and func.value.id in SELF_NAMES):
        return func.attr
    return ""


def _exempt_ids(node: ast.AST) -> Set[int]:
    """已被 await 或被显式下放到线程池的调用节点 id。"""
    ids = {id(child.value) for child in ast.walk(node) if isinstance(child, ast.Await)}
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        name = getattr(child.func, "attr", None) or getattr(child.func, "id", None)
        if name in OFFLOAD_NAMES and len(child.args) > (1 if name == "run_in_executor" else 0):
            ids.add(id(child.args[0] if name != "run_in_executor" else child.args[1]))
    return ids


def _class_state(cls: ast.ClassDef, sensitive: Set[str]) -> Tuple[Set[str], Dict[str, ast.AST], Set[int]]:
    """返回（阻塞的同类同步方法名，方法索引，豁免调用 id 集合）。"""
    methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    sync_names = {k for k, v in methods.items() if isinstance(v, ast.FunctionDef)}
    exempt = _exempt_ids(cls)
    direct: Dict[str, bool] = {}
    edges: Dict[str, Set[str]] = {}
    for name, node in methods.items():
        calls = [c for c in ast.walk(node) if isinstance(c, ast.Call) and id(c) not in exempt]
        direct[name] = any(_is_client_call(c, sensitive) for c in calls)
        edges[name] = {t for t in (_self_name(c) for c in calls) if t in sync_names and t != name}
    blocking = {n for n in sync_names if direct[n]}
    for _ in range(len(methods) + 1):          # 不动点：沿同类同步 helper 逐层传递
        grown = {n for n in sync_names - blocking if edges[n] & blocking}
        if not grown:
            break
        blocking |= grown
    return blocking, methods, exempt


def scan_source(source: str, rel: str, sensitive: Set[str]) -> List[str]:
    """async 函数经由同类同步 helper 走到同步 REST 的调用点。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    keys: List[str] = []
    for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        blocking, methods, exempt = _class_state(cls, sensitive)
        if not blocking:
            continue
        for name, node in methods.items():
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call) or id(call) in exempt:
                    continue
                target = _self_name(call)
                if target in blocking:
                    keys.append(f"{rel}::{name}::{target}~via")
    return keys


def scan(root: Path, sensitive: Set[str]) -> Dict[str, int]:
    from blocking_rest_guard import collect_production_files  # 延迟导入：避免与主守卫互为循环
    current: Dict[str, int] = {}
    for path in collect_production_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for key in scan_source(source, rel, sensitive):
            current[key] = current.get(key, 0) + 1
    return dict(sorted(current.items()))


def main(argv=None) -> int:
    from blocking_rest_guard import _repo_root, collect_sync_io_methods
    parser = argparse.ArgumentParser(description="传递型阻塞 REST 检测（只报告，基线由主守卫持有）")
    parser.parse_args(argv)
    root = _repo_root()
    found = scan(root, collect_sync_io_methods(root))
    if not found:
        print("[blocking-rest-transitive] PASS 传递型阻塞调用=0")
        return 0
    print(f"[blocking-rest-transitive] 发现 {len(found)} 处 async→同步 helper→REST 阻塞路径：", file=sys.stderr)
    for key, count in found.items():
        print(f"  {key} x{count}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
