"""INIT 残留守卫：被拒订单必须在拒绝点落终态，否则 dirty_orders 会关交易闸门。

为什么需要：orders 表里一条 INIT 行代表「已受理、从未提交交易所」。只要它存在，巡检就会把它
计入 dirty_orders 并关闭交易闸门（任务 #38），实盘靠 heal_init_residue 在约 10 分钟后兜底
（init -> rejected）。也就是说每一次漏落终态 = 一次无谓的停摆。2026-11-14 一天 45 条残留，
栈与日志归因后确认：绝大多数来自「只改了内存队列状态、没写库」的拒绝分支。

同一 bug 类已经第三次复发（#38 巡检兜底、#53 平仓裁零伪 filled、#50 残留来源），逐点修复不再
够用了，故静态冻结：

  规则 A：async 函数里 `await _order_queue.update_order_status(<id>, "failed"|"cancelled")`
          之后，在「本块剩余语句 + 逐层父块后续语句」（最多前探 14 条）内必须出现落终态动作：
          _persist_order_rejected / _reject_order_async / _persist_order_terminal /
          _order_store.transition_status。
  规则 B：INIT 是故意留给重试的两条形状都不计违规——
          (a) 窗口内出现 _retry_order；
          (b) 拒绝动作本身就在重试驱动 _retry_order 内部。后者的 INIT 不能就地判死：
          重试意味着「提交过但失败/超时」，订单可能已被交易所受理（库里已是 PENDING，
          甚至已成交）。_persist_order_rejected 允许 PENDING → REJECTED，就地终态会把
          一条在途真单写成不存在；巡检 heal_init_residue 会先按 clOrdId 对齐交易所回执
          再判（见其文档），资金安全优先于残留收敛。2026-11-14 该路径零触发，收益为零、
          风险为正，故冻结为债而非修。
  规则 C："executed" / PENDING 之类非拒绝语义的状态更新不在本守卫射程内。

用法：
  python scripts/init_residue_guard.py            # 检查（违规则退出码 1）
  python scripts/init_residue_guard.py --update   # 重新生成基线
"""
import argparse
import ast
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["execution/order_executor"]
TERMINAL_MARKERS = ("_persist_order_rejected", "_persist_order_rejected_async",
                    "_reject_order_async",
                    "_persist_order_terminal", "_persist_order_terminal_async",
                    "transition_status")
RETRY_MARKERS = ("_retry_order",)
# 重试驱动本体：它的「重试耗尽」拒绝分支落在 PENDING 之上会覆盖交易所回执，见规则 B(b)。
RETRY_FUNCTIONS = {"_retry_order"}
REJECT_STATUSES = {"failed", "cancelled"}
BASELINE = ROOT / "scripts" / "init_residue_baseline.json"
PEEK = 14


def _status_literal(call: ast.Call) -> str:
    """取 update_order_status(order_id, <status>) 的第二个位置参数字面量。"""
    if len(call.args) < 2:
        for kw in call.keywords:
            if kw.arg == "status" and isinstance(kw.value, ast.Constant):
                return str(kw.value.value)
        return ""
    val = call.args[1]
    return str(val.value) if isinstance(val, ast.Constant) and isinstance(val.value, str) else ""


def _flat_tail(fn: ast.AsyncFunctionDef, target: ast.AST) -> List[ast.AST]:
    """从目标语句往后，逐层父块收集后续兄弟语句（含父块本身之后的语句），近似「接下来会执行什么」。"""
    parents = {id(c): p for p in ast.walk(fn) for c in ast.iter_child_nodes(p)}
    chain, node = [], target
    while node is not None and node is not fn:
        parent = parents.get(id(node))
        if parent is None:
            break
        sibs = list(ast.iter_child_nodes(parent))
        idx = sibs.index(node)
        chain.extend(sibs[idx + 1:])
        node = parent
    return chain


def _mentions(node: ast.AST, names) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr in names for n in ast.walk(node))


def scan_source(source: str, rel: str, *, allow_retry_driver: bool = True) -> List[str]:
    """扫描单文件。allow_retry_driver=False 可关掉规则 B(b)，用于自证守卫仍然咬得住。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        for call in ast.walk(fn):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "update_order_status"
                    and _status_literal(call) in REJECT_STATUSES):
                if allow_retry_driver and fn.name in RETRY_FUNCTIONS:
                    continue
                tail = _flat_tail(fn, call)[:PEEK]
                if any(_mentions(t, set(TERMINAL_MARKERS)) for t in tail):
                    continue
                if any(_mentions(t, set(RETRY_MARKERS)) for t in tail):
                    continue
                out.append(f"{rel}::{fn.name}::{call.lineno}")
    return sorted(out)


def scan(root: Path) -> dict:
    found: dict = {}
    for dirname in TARGETS:
        for path in sorted((root / dirname).glob("*.py")):
            rel = path.relative_to(root).as_posix()
            try:
                source = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            for key in scan_source(source, rel):
                found[key] = found.get(key, 0) + 1
    return dict(sorted(found.items()))


def check(root: Path) -> int:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))["violations"]
    current = scan(root)
    fresh = [k for k in current if k not in baseline]
    grown = [f"{k}: {current[k]} > {baseline.get(k)}" for k in current
             if k in baseline and current[k] > baseline[k]]
    if fresh or grown:
        print(f"[init-residue-guard] FAIL 新增={len(fresh)} 增多={len(grown)}")
        for item in fresh + grown:
            print(f"  {item}")
        print("  拒绝分支必须落终态：改用 await self._reject_order_async(order_id, order_data)")
        return 1
    gone = [k for k in baseline if k not in current]
    print(f"[init-residue-guard] PASS 违规={len(current)} (基线 {len(baseline)})")
    if gone:
        print(f"[init-residue-guard][info] 已修好但未从基线删除 {len(gone)} 项: {gone[:3]}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="INIT 残留静态守卫")
    parser.add_argument("--update", action="store_true", help="重新生成基线")
    args = parser.parse_args(argv)
    found = scan(ROOT)
    if args.update:
        BASELINE.write_text(json.dumps({
            "version": 1, "generated_at": datetime.now().isoformat(timespec="seconds"),
            "violations": found,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"基线已刷新: {BASELINE}  现存违规={len(found)}")
        return 0
    return check(ROOT)


if __name__ == "__main__":
    sys.exit(main())
