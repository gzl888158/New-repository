# -*- coding: utf-8 -*-
"""第77轮 #324 普查探针：谁调用 `redis_cache.publish_signal(...)`，以及谁丢弃它的返回值。

为什么需要常驻判据（不是本轮临时读数）：`publish_signal` 的契约是 fail-closed——
`data/redis_cache.py::publish_signal` 文档字符串明写「返回 True 表示信号已成功发布/回调，
False 表示信号被丢弃」。False 时下游既没有订单也没有回执，但调用方若把返回值当语句丢掉，
就会接着写「已开仓」的本地状态（幻影 `_position_state`），下一轮 `_manage_positions` 据此
对一笔从未存在的仓位发平仓信号。这个危害不靠注释守住，靠一个会随代码一起变红的门禁守。

判据实现只在本文件里有一份，门禁（`tests/unit/test_r77_publish_fail_closed_324.py`）import
它，不复制（#283/#309 常驻规则：同一个判据两处实现必然漂移）。

诚实口径（每条都带分母，#309「谓词必须用自己的分母自证」）：
- `files_scanned` 是与 `scripts/complexity_baseline.json` 同源的 production .py 全集；
- `parse_errors` / `read_errors` 必须是 `[]`，否则「0 命中」不可读作「没有写点」；
- `bom_files` 里的文件必须真的被解析（#306：BOM 让文件在分母里隐身）；
- 非 `redis_cache` 接收者的同名方法（如 `event_bus.publish_signal`）单列一桶并声明，
  不静默合并也不静默排除（#316：多源字面量的计数不可归主）。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
from typing import Any, Dict, List, Optional, Tuple

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BASELINE = os.path.join(REPO, "scripts", "complexity_baseline.json")

#: 目标方法名（`RedisCache.publish_signal`）。
TARGET_METHOD = "publish_signal"
#: 判据认定的接收者末段：`self.redis_cache` / `redis_cache`。
TARGET_RECEIVERS = ("redis_cache",)
#: 同名但不是本判据目标的方法（不同实现、不同契约），单列声明，不并入计数（#316）。
DECLARED_NON_TARGETS = ("event_bus",)


def production_py_files() -> List[str]:
    """分母与复杂度冻结同源（#262/#309）：直接复用 r73 探针的口径，不自己走目录树。

    自己走一遍会把 root 下 `_` 前缀脚本算进来（实测 503 vs 冻结 494），分母对不上时
    「25 个调用点」这种读数就没人能复核。导入失败必须炸，不能退化成第二套文件列表。
    """
    spec = importlib.util.spec_from_file_location(
        "_r77_scope", os.path.join(REPO, "scripts", "ops", "_r73_writer_census_probe.py"))
    if spec is None or spec.loader is None:
        raise RuntimeError("#324 分母自检失败：无法加载 _r73_writer_census_probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    files = [os.path.abspath(p).replace("\\", "/") for p in mod.collect_production_files()]
    if not files:
        raise RuntimeError("#324 分母自检失败：collect_production_files() 返回空——"
                           "分母为零的普查不能宣布任何结论")
    if any(os.path.abspath(__file__).replace("\\", "/") == f for f in files):
        raise RuntimeError("#313 自匹配：普查探针把自己算进了分母")
    return sorted(set(files))


def _receiver_path(node: ast.AST) -> str:
    """把 `self.redis_cache.publish_signal` 的点链压成 `self.redis_cache` 便于分类。"""
    parts: List[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _enclosing_function(tree: ast.AST, lineno: int) -> Optional[str]:
    """最内层宿主函数：取所有包住该行的函数里 lineno 最大的那个。"""
    best: Optional[Tuple[int, str]] = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            if node.lineno <= lineno <= end:
                if best is None or node.lineno > best[0]:
                    best = (node.lineno, node.name)
    return best[1] if best else None


def _rel(path: str) -> str:
    """仓内文件用相对名（登记册要能读），跨盘临时文件退回绝对名而不是抛。"""
    try:
        return os.path.relpath(path, REPO).replace("\\", "/")
    except ValueError:
        return os.path.abspath(path).replace("\\", "/")


def classify(files: Optional[List[str]] = None) -> Dict[str, Any]:
    """扫出 publish_signal 调用点，按「接收者」和「返回值是否被丢弃」分四桶。"""
    files = production_py_files() if files is None else files
    targets: List[Dict[str, Any]] = []
    others: List[Dict[str, Any]] = []
    parse_errors: List[str] = []
    read_errors: List[str] = []
    bom_files: List[str] = []
    bom_parsed: List[str] = []

    for path in files:
        rel = _rel(path)
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except Exception as e:  # pragma: no cover - 读不到就是分母不完整
            read_errors.append(f"{rel}: {type(e).__name__}")
            continue
        text = raw.decode("utf-8-sig")
        is_bom = raw.startswith(b"\xef\xbb\xbf")
        if is_bom:
            bom_files.append(rel)
        if TARGET_METHOD + "(" not in text and not is_bom:
            continue
        try:
            tree = ast.parse(text, filename=rel)
        except Exception as e:
            parse_errors.append(f"{rel}: {type(e).__name__}: {e}")
            continue
        if is_bom:
            # #306：预筛「文本里没有方法名」会让 BOM 文件在分母里隐身，所以 BOM 文件
            # 无条件走一次真解析，命中/未命中都可复核。
            bom_parsed.append(rel)
        # Expr 语句＝返回值被丢弃；其余（赋值/条件/return/布尔运算…）＝被消费。
        discarded_ids = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                discarded_ids.add(id(node.value))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != TARGET_METHOD:
                continue
            recv = _receiver_path(node.func.value)
            row = {
                "file": rel,
                "line": node.lineno,
                "function": _enclosing_function(tree, node.lineno),
                "receiver": recv,
                "discarded": id(node) in discarded_ids,
            }
            if recv.split(".")[-1] in TARGET_RECEIVERS:
                targets.append(row)
            else:
                others.append(row)

    targets.sort(key=lambda r: (r["file"], r["line"]))
    others.sort(key=lambda r: (r["file"], r["line"]))
    return {
        "files_scanned": len(files),
        "read_errors": read_errors,
        "parse_errors": parse_errors,
        "bom_files": bom_files,
        "bom_parsed": bom_parsed,
        "target_sites": targets,
        "target_total": len(targets),
        "target_discarded": [r for r in targets if r["discarded"]],
        "target_discarded_total": sum(1 for r in targets if r["discarded"]),
        "target_consumed": [r for r in targets if not r["discarded"]],
        "target_consumed_total": sum(1 for r in targets if not r["discarded"]),
        "same_name_other_receiver": others,
        "same_name_other_receiver_total": len(others),
    }


def registry_keys(result: Dict[str, Any], *, discarded_only: bool = True) -> set:
    """把命中压成 (文件, 宿主函数) 闭集键；行号会变所以不登记行号。"""
    rows = result["target_discarded"] if discarded_only else result["target_sites"]
    return {(r["file"], r["function"]) for r in rows}


def main() -> int:
    import io
    import sys

    # 取证写入方必须自带 UTF-8：runner 的 stdout 在中文 Windows 上是 cp936（运维陷阱），
    # 直接把中文判词写给它会乱码或抛 UnicodeEncodeError。
    out = sys.stdout
    if hasattr(out, "buffer"):
        out = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
    res = classify()
    baseline = {}
    if os.path.exists(BASELINE):
        try:
            with open(BASELINE, "r", encoding="utf-8") as fh:
                baseline = json.load(fh)
        except Exception as e:  # pragma: no cover
            baseline = {"error": f"{type(e).__name__}: {e}"}
    print(f"[DENOM] files_scanned={res['files_scanned']} "
          f"read_errors={len(res['read_errors'])} parse_errors={len(res['parse_errors'])} "
          f"bom_files={len(res['bom_files'])} bom_parsed={len(res['bom_parsed'])}", file=out)
    print(f"[BASELINE] {json.dumps({k: baseline.get(k) for k in ('file_count', 'total_loc')}, ensure_ascii=False)}",
          file=out)
    print(f"[TARGET] redis_cache.{TARGET_METHOD} 调用点 total={res['target_total']} "
          f"丢弃返回值={res['target_discarded_total']} 消费={res['target_consumed_total']}", file=out)
    for row in res["target_discarded"]:
        print(f"  DISCARD {row['file']}:{row['line']} func={row['function']}", file=out)
    for row in res["target_consumed"]:
        print(f"  CONSUMED {row['file']}:{row['line']} func={row['function']}", file=out)
    print(f"[NON-TARGET] 同名异实现 total={res['same_name_other_receiver_total']} "
          f"(声明的非目标: {', '.join(DECLARED_NON_TARGETS) or '-'})", file=out)
    for row in res["same_name_other_receiver"]:
        print(f"  NON-TARGET {row['file']}:{row['line']} receiver={row['receiver']}", file=out)
    if res["read_errors"]:
        print(f"[ERR] read: {res['read_errors']}", file=out)
    if res["parse_errors"]:
        print(f"[ERR] parse: {res['parse_errors']}", file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
