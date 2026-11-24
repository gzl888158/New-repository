# -*- coding: utf-8 -*-
"""第77轮 #323 普查探针：`RedisCache.publish_signal` 的每条失败记账是否都「有名有姓」。

为什么需要常驻判据（不是本轮临时读数）：`publish_signal` 的契约是 fail-closed，它把丢弃原因
写进 `kernel/signal_funnel` 的计数（磁盘 `signal_flow_stats.json`），第 76 轮实测
`publish_failed = 3 / candidate 1456 = 0.2060%`——比率能读，**逐笔不能归主**：哪一笔信号、
哪个标的、哪条 trace_id 被吞了，权威日志里零痕迹。启动期「发布早于 `set_signal_callback`」
的窗口正是靠这条无声出口吞掉开仓信号的。判据常驻后，任何新增的「记账但不吭声」的失败分支
都会连带变红，而不是等下一次复盘才发现。

判据本体（两处第一版写错并已更正，写在这里免得下次再踩）：
- 「每条 `return False` 都要出声」不只是空洞分母，而且是**越权判据**：`publish_signal` 的
  4 条 return 里只有 1 条退字面量 False，另外 3 条退 `published` 变量；按 return 判就会把
  「发布成功」也算成需要出声的失败出口。真正的不变量是**「记了 publish_failed 的账 ⇒ 必须出声」**，
  所以分母取 `record_signal_flow_event("publish_failed", ...)` 的调用点。
- 语句块遍历必须包含 `Try.handlers[i].body`：只走 body/orelse/finalbody 会漏掉整个 except 体，
  于是 except 里的记账与 logger 都查不到，读数会同时把「已出声」误报成「无声」（假阳性）
  和把「无声」读成「已出声」（假阴性）——同一遍扫描里两个方向的错。

诚实口径（每条带分母，#309/#327）：
- 判据只在本文件实现一份，门禁 import 它（#283/#309：同一判据两处实现必然漂移）；
- `read_error` / `parse_error` 必须为 None、`func_found` 必须为真、`unresolved_stage_args`
  必须为空（`denominator_complete`），否则「0 条无声出口」不可读作「没有无声出口」；
- 正证 `falsifiable_demo()` 合成「记账不出声」与「记账且出声」两份源码，判据必须一抓一放；
- 失败原因词表与「无声出口」清单都是闭集双向棘轮：新增未登记＝红，登记了却不再产生＝红；
- `DECLARED_EMIT_HELPERS` 是声明不是猜测：`helper_audit()` 验证该方法在本文件里有定义
  （且只定义一次）、其函数体里真有 logger 调用，否则声明过期＝红。
"""
from __future__ import annotations

import ast
import os
from typing import Any, Dict, List, Optional

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
#: 判据对象。默认且唯一的生产取值 = 工作树的 `data/redis_cache.py`。
#: `OKQUANT_R77_323_TARGET` 只服务于「改前重放取证」：把 HEAD 版源码写到临时文件后指过去，
#: 让同一份判据在真改前形态上跑一遍（#322 重放脚本同一手法，不动工作树＝不动实盘加载源）。
#: 环境变量不参与任何生产判词，默认分支与本轮结论一致。
TARGET = os.environ.get("OKQUANT_R77_323_TARGET") or os.path.join(REPO, "data", "redis_cache.py")

#: 目标函数（fail-closed 契约的持有者）。
TARGET_FUNC = "publish_signal"
#: 「这条出口在账本上记了一次丢弃」的动词。
RECORDER = "record_signal_flow_event"
#: `record_signal_flow_event` 第一实参里认定「这是失败记账」的阶段。
FAILURE_STAGE = "publish_failed"
#: 允许登记为「出声出口」的辅助方法名——限定登记而不是任意函数名，避免把任何私有调用
#: 都当成告警（#316 的声明口径）。声明了就必须成立：`helper_audit()` 会验证该方法在本
#: 文件里有定义（且只定义一次）、其函数体里真有 logger 调用；否则声明过期＝红。
DECLARED_EMIT_HELPERS = ("_note_signal_drop",)
#: 第 76 轮实测的失败原因闭集：新增原因必须先登记并配一条正证，摘牌同理。
FAILURE_REASONS_R77 = frozenset({
    "redis_unavailable_no_callback",
    "serialization_error",
    "redis_and_callback_failed",
})


def _rel(path: str) -> str:
    """仓内文件用相对名（取证要能读），跨盘临时文件退回绝对名而不是抛（#324 同款坑）。"""
    try:
        return os.path.relpath(path, REPO).replace("\\", "/")
    except ValueError:
        return os.path.abspath(path).replace("\\", "/")


def _call_name(node: ast.Call) -> str:
    """把 `self._note_signal_drop(...)` / `logger.warning(...)` 压成点链。"""
    parts: List[str] = []
    cur: ast.AST = node.func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _is_recorder(node: ast.Call) -> bool:
    return _call_name(node) == RECORDER


def _is_logger_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _call_name(node).startswith("logger.")


def _is_loud(node: ast.AST) -> bool:
    """出声＝直接 logger 调用，或调用登记过的出声辅助方法。

    `record_signal_flow_event` **不算**出声——「账本有数、日志无痕」正是 #323 的缺陷形态。
    """
    if not isinstance(node, ast.Call):
        return False
    if _is_logger_call(node):
        return True
    return _call_name(node).split(".")[-1] in DECLARED_EMIT_HELPERS


def _string_leaves(node: ast.AST) -> List[str]:
    """取字面量，或三元/布尔表达式两侧的字面量（源码里 stage 与 reason 就是三元写法）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _string_leaves(node.body) + _string_leaves(node.orelse)
    if isinstance(node, ast.BoolOp):
        out: List[str] = []
        for value in node.values:
            out.extend(_string_leaves(value))
        return out
    return []


def _paired_failure_reason(node: ast.Call) -> Optional[str]:
    """失败阶段与 reason 都写成三元时，取**同一侧**的 reason。

    `record_signal_flow_event("published" if published else "publish_failed",
     reason="callback" if published else "redis_unavailable_no_callback")`：
    成功侧 reason 与失败侧 reason 不能混为一谈，所以按三元分支配对，而不是两侧都收。
    """
    if not node.args:
        return None
    stage_arg = node.args[0]
    reason_arg: Optional[ast.AST] = None
    for kw in node.keywords:
        if kw.arg == "reason":
            reason_arg = kw.value
    if reason_arg is None:
        return None
    if isinstance(stage_arg, ast.IfExp) and isinstance(reason_arg, ast.IfExp):
        for s_arm, r_arm in ((stage_arg.body, reason_arg.body),
                             (stage_arg.orelse, reason_arg.orelse)):
            if isinstance(s_arm, ast.Constant) and s_arm.value == FAILURE_STAGE:
                leaves = _string_leaves(r_arm)
                return leaves[0] if leaves else None
        return None
    if FAILURE_STAGE in _string_leaves(stage_arg):
        leaves = _string_leaves(reason_arg)
        return leaves[0] if leaves else None
    return None


def _stage_leaves(node: ast.Call) -> List[str]:
    return _string_leaves(node.args[0]) if node.args else []


def _stmt_lists(body: List[ast.stmt]) -> List[List[ast.stmt]]:
    """递归收集所有语句块：函数体、if/else、try/except/else/finally、with、循环、match。

    `Try.handlers[i].body` 必须一起收——本探针第一版只收 body/orelse/finalbody，
    整个 except 体不在分母里，判词与真实代码无关。
    """
    out: List[List[ast.stmt]] = [body]
    stack: List[ast.stmt] = list(body)
    while stack:
        stmt = stack.pop()
        children: List[List[ast.stmt]] = []
        for field in ("body", "orelse", "finalbody"):
            sub = getattr(stmt, field, None)
            if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt):
                children.append(sub)
        handlers = getattr(stmt, "handlers", None)
        if isinstance(handlers, list):
            for h in handlers:
                if isinstance(h.body, list) and h.body and isinstance(h.body[0], ast.stmt):
                    children.append(h.body)
        cases = getattr(stmt, "cases", None)
        if isinstance(cases, list):
            for c in cases:
                if isinstance(c.body, list) and c.body and isinstance(c.body[0], ast.stmt):
                    children.append(c.body)
        for sub in children:
            out.append(sub)
            stack.extend(sub)
    return out


def _block_of_expr(blocks: List[List[ast.stmt]], target: ast.AST) -> Optional[List[ast.stmt]]:
    """target（一个表达式节点）所在的块。

    第三版踩的坑：块里的元素是**语句**不是表达式，`child is target` 对
    `Expr(value=Call(...))` 永远不成立 ⇒ 所有记账都定位失败 ⇒ 全部读成「无声」。
    那样判据在改前会「恰好正确」（因为 2/3 确实无声），改后加出声也仍是无声
    ＝一条永不转绿的判据，比空洞谓词更隐蔽。所以必须按「语句 walk 得到 target」定位，
    并取子孙最少的那条语句，它的块才是最内层块。
    """
    best: Optional[List[ast.stmt]] = None
    best_size = None
    for block in blocks:
        for stmt in block:
            if not any(node is target for node in ast.walk(stmt)):
                continue
            size = sum(1 for _ in ast.walk(stmt))
            if best_size is None or size < best_size:
                best_size, best = size, block
    return best


def _block_is_loud(block: Optional[List[ast.stmt]]) -> bool:
    if not block:
        return False
    return any(_is_loud(child) for stmt in block for child in ast.walk(stmt))


def analyse(path: str = TARGET) -> Dict[str, Any]:
    """抽 publish_signal 的失败记账点，逐个判「记了 publish_failed 的账有没有出声」。"""
    res: Dict[str, Any] = {
        "path": _rel(path),
        "read_error": None,
        "parse_error": None,
        "func_found": False,
        "failure_bookings": [],
        "failure_booked_total": 0,
        "silent_bookings": [],
        "loud_bookings": [],
        "failure_reasons": set(),
        "non_failure_stages": set(),
        "unresolved_stage_args": [],
        "denominator_complete": False,
        "return_total": 0,
        "return_const_false_total": 0,
        "line_of_def": None,
    }
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except Exception as e:  # pragma: no cover - 读不到就没有结论
        res["read_error"] = f"{type(e).__name__}: {e}"
        res["denominator_complete"] = False
        return res
    try:
        tree = ast.parse(raw.decode("utf-8-sig"), filename=res["path"])
    except Exception as e:
        res["parse_error"] = f"{type(e).__name__}: {e}"
        return res

    fn: Optional[ast.AST] = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == TARGET_FUNC:
            fn = node
            break
    if fn is None:
        return res
    res["func_found"] = True
    res["line_of_def"] = fn.lineno
    blocks = _stmt_lists(fn.body)

    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
    res["return_total"] = len(returns)
    res["return_const_false_total"] = sum(
        1 for n in returns if isinstance(n.value, ast.Constant) and n.value.value is False)

    for node in ast.walk(fn):
        if not isinstance(node, ast.Call) or not _is_recorder(node):
            continue
        stages = _stage_leaves(node)
        if FAILURE_STAGE in stages:
            reason = _paired_failure_reason(node)
            if isinstance(reason, str):
                res["failure_reasons"].add(reason)
            loud = _block_is_loud(_block_of_expr(blocks, node))
            row = {"line": node.lineno, "reason": reason, "loud": loud, "stages": stages}
            res["failure_bookings"].append(row)
            (res["loud_bookings"] if loud else res["silent_bookings"]).append(row)
        else:
            if stages:
                res["non_failure_stages"].update(stages)
            else:
                # 阶段实参不是可读字面量（变量/表达式）⇒ 分母有洞，必须现形而不是跳过。
                res["unresolved_stage_args"].append({"line": node.lineno})
    res["failure_booked_total"] = len(res["failure_bookings"])
    # 分母自证：只要有簿记动词的阶段实参判不出来，本轮「无声=0」就不可读作「没有无声出口」。
    res["denominator_complete"] = (
        res["read_error"] is None and res["parse_error"] is None
        and res["func_found"] and not res["unresolved_stage_args"])
    return res


def silent_booking_keys(res: Dict[str, Any]) -> set:
    """「记账但不出声」的闭集，按 (文件, 该次记账的失败原因) 折叠。

    用原因而不是行号做键：行号会随任何上方改动漂移，拿行号做棘轮等于把门禁做成
    每次都要重锚的摆设（#293/#132 同族）。reason 判不出来时保留 None 并显式标注，
    而不是伪造一个可排序的字符串——None 混排由调用方 `sorted_keys()` 统一处理。
    """
    return {(res["path"], row["reason"]) for row in res["silent_bookings"]}


def sorted_keys(keys) -> List[List[str]]:
    """棘轮键的可打印排序：None 与 str 混排会 TypeError（判据自己崩掉＝最坏的空洞谓词）。"""
    return sorted([[str(a), str(b)] for a, b in keys])


def reason_registry(res: Dict[str, Any]) -> set:
    """实测到的失败原因闭集（用于双向棘轮）。"""
    return set(res["failure_reasons"])


def helper_audit(path: str = TARGET) -> Dict[str, Any]:
    """`DECLARED_EMIT_HELPERS` 的声明必须成立：每个名字在本文件里定义恰好一次且体内有 logger。

    出声辅助方法一旦被删/改名，`_is_loud` 会把「其实已出声」的记账读成无声（假阳性），
    反过来如果它被改成不出声，本轮判据会静默失效——两个方向都要判。
    """
    out: Dict[str, Any] = {"helpers": {}, "undeclared": [], "duplicate_defs": []}
    try:
        with open(path, "rb") as fh:
            tree = ast.parse(fh.read().decode("utf-8-sig"), filename=_rel(path))
    except Exception as e:
        out["read_error"] = f"{type(e).__name__}: {e}"
        return out
    for name in DECLARED_EMIT_HELPERS:
        defs = [n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
        info: Dict[str, Any] = {"defined": len(defs), "loud": False, "lines": [d.lineno for d in defs]}
        if len(defs) > 1:
            out["duplicate_defs"].append(name)
        for d in defs:
            if any(_is_logger_call(c) for c in ast.walk(d) if isinstance(c, ast.Call)):
                info["loud"] = True
                break
        out["helpers"][name] = info
        if not defs:
            out["undeclared"].append(name)
    return out


def falsifiable_demo(tmp_dir: str) -> Dict[str, Any]:
    """正证：合成一份「记账不出声」与一份「记账且出声」的源码，判据必须一抓一放。

    没有这一条，「无声出口 = 0」无法区分「真的没有」与「判据瞎了」（#303/#309）。
    """
    # 合成源码必须复刻**生产里的真实调用形态**：`publish_signal` 在函数体内
    # `from kernel.signal_flow_stats import record_signal_flow_event` 后裸调，
    # 所以判据按裸名匹配；写成 `self.record_signal_flow_event(...)` 会让分母塌成 0
    # 而看起来像「抓不到」，那是合成样本的错，不是判据的错（第 77 轮实测踩过）。
    silent_src = (
        "from loguru import logger\n"
        "def record_signal_flow_event(stage, strategy=\"\", layer=\"\", reason=\"\"):\n"
        "    pass\n"
        "class C:\n"
        "    def publish_signal(self, payload):\n"
        "        if not self.cb:\n"
        "            record_signal_flow_event(\"publish_failed\", reason=\"no_callback\")\n"
        "            return False\n"
        "        return True\n"
    )
    loud_src = (
        "from loguru import logger\n"
        "def record_signal_flow_event(stage, strategy=\"\", layer=\"\", reason=\"\"):\n"
        "    pass\n"
        "class C:\n"
        "    def publish_signal(self, payload):\n"
        "        if not self.cb:\n"
        "            record_signal_flow_event(\"publish_failed\", reason=\"no_callback\")\n"
        "            logger.warning(f\"publish_failed reason=no_callback {payload}\")\n"
        "            return False\n"
        "        return True\n"
    )
    paths = {}
    for tag, src in (("silent", silent_src), ("loud", loud_src)):
        p = os.path.join(str(tmp_dir), f"synthetic_drop_{tag}.py")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(src)
        paths[tag] = p
    s_res, l_res = analyse(paths["silent"]), analyse(paths["loud"])
    return {
        "silent": s_res,
        "loud": l_res,
        "caught_one": (len(s_res["silent_bookings"]) == 1
                       and s_res["failure_reasons"] == {"no_callback"}),
        "released_one": (len(l_res["silent_bookings"]) == 0
                         and len(l_res["loud_bookings"]) == 1),
        "denominators": {"silent_booked": s_res["failure_booked_total"],
                         "loud_booked": l_res["failure_booked_total"]},
    }


def main() -> int:
    # 取证管道是 cp936，中文判词必须自带 UTF-8 包装（runner 的 stdout 陷阱）。
    import io
    import sys
    if getattr(sys.stdout, "encoding", "").lower().replace("-", "") != "utf8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                      errors="replace", line_buffering=True)
    res = analyse()
    print(f"[TARGET] {res['path']}::{TARGET_FUNC} line={res['line_of_def']}")
    print(f"[DENOM] read_error={res['read_error']} parse_error={res['parse_error']} "
          f"func_found={res['func_found']} unresolved_stage_args="
          f"{len(res['unresolved_stage_args'])} "
          f"denominator_complete={res['denominator_complete']}")
    print(f"[BOOKING] 失败记账点 total={res['failure_booked_total']} "
          f"loud={len(res['loud_bookings'])} silent={len(res['silent_bookings'])}")
    for row in res["failure_bookings"]:
        print(f"  line={row['line']} reason={row['reason']} loud={row['loud']}")
    print(f"[REASONS] {sorted(res['failure_reasons'])}")
    print(f"[NON-FAILURE-STAGES] {sorted(res['non_failure_stages'])}")
    print(f"[RATCHET] silent_keys={sorted_keys(silent_booking_keys(res))}")
    print(f"[REGISTERED-REASONS] {sorted(FAILURE_REASONS_R77)}")
    ha = helper_audit()
    print(f"[HELPERS] {ha['helpers']} undeclared={ha['undeclared']} "
          f"duplicate={ha['duplicate_defs']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
