# -*- coding: utf-8 -*-
r"""第 73 轮 #257/#259 写点普查 + #251/#258 写入者存活判定 + #282 双写主取证（只读）。

= 这块在查什么 =
`ParameterWriteGateway` 的 docstring 自称「参数写入单一入口」，而 #251/#252/#258/#259
四轮把 `min_signal_quality` 的调参账本接上之后，账本仍只有 50 行、`written_at` 恒 null。
本轮不猜原因，先把**所有能改动在跑策略配置与在跑分配比例的位置**一次数清楚：
谁走网关、谁走 `hot_reload_config`、谁直接下笔，以及每类写点**有没有落进某个账本**。

= 五个谓词（每个都带分母与正例，#303）=
P1 静态写点普查：作用域 = `scripts/complexity_freeze.py::collect_production_files()`
   （与复杂度冻结**同一份口径**，#262 的教训——两个分母不同的普查会互相把对方说成假缺席）。
   分母 = 文件数 / 行数 / AST 节点数 / 解析失败数（必须显式列出，静默跳过的文件＝视野漏洞）。
   自证 = 同一段源码里内置 1 个正例（每类各一处，必须全部命中）与 1 个反例
   （只读访问 + 注释里出现同样字面量，必须 0 命中）；任一不符 ⇒ 本探针结论作废。
P2 写入者存活：`data/adaptive_tuning_ledger.json` 的 `written_at` 是**事件门控**指纹
   （只有真发生调参决策才落盘），不能当存活信号；存活信号用 60 s 心跳写点
   `_decision_loops.py:524-628`（`health_check_interval_seconds` 默认 60）落盘的
   `data/strategy_manager/state.json` 的 mtime age。⇒ 判据是
   「心跳 age < 2×interval」＝写侧进程活着，与「账本有没有新行」两件事必须分开读（#290 同形）。
P3 生命周期审计行的写主归因：`data/strategy_manager/audit.jsonl` 里今日 5 对
   pause+exit(`trend`) 用**内容签名**归因而不用窗口相关性（#289 第 6 项教训：
   「落在回归窗内」既不能证明也不能证伪）：
     签名 = reason 逐字符等于 `core/_agent_learning.py:348/232` 模板喂进
            count=50 / wins=0 / pnl=-50.0 时的输出，且 strategy == "trend"；
     反证 = 这些时刻在实盘日志里**没有** `AUDIT [pause]`/`AUDIT [exit]` 行
            （`kernel/strategy_audit.py:84` 每次落盘必打一条 INFO，写主一定留下配对行）。
   两条同时成立 ⇒ 写主是「写审计 JSONL 但不写实盘日志」的进程＝测试会话
   （日志目录被 `tests/conftest.py` #196/#208 搬到 %TEMP%，而
   `StrategyAuditLogger` 的默认路径 `data/strategy_manager/audit.jsonl` 是 CWD 相对量、
   既不经 `data_dir` 也不可注入 ⇒ state-guard 双重全盲：不是 `.json`、也不在 `data/` 顶层）。
   关键前提：**哈希链只证连续性、不证写主身份**——`load_from_file()` 让每个新进程都从
   磁盘末条续上 `_prev_hash` 并把 `_entry_counter` 设成已有条数，所以第二个写主插入的行
   天然接链；`verify()` 返回 `valid=True` 不能读成「只有一个写主」。行内也没有 `pid`
   字段可分（#210/#288 同族：日志面缺进程身份 ⇒ 归因只能靠内容签名）。

= P4 第二写门的实盘计数（#259 的分子到底是不是 0）
静态普查只说「有 5 个调用点」，不说「今天到底跑了没有」。计数谓词的字面量全部**取自源码**
（`core/strategy_manager.py:1169/1185/1217/1228`、`_decision_loops.py:336`、
`risk/_adaptive_tuning_closed_loop.py` 的 Confirm/Rollback、`risk/adaptive_controller.py`
的 `Auto-tune `），不凭记忆编——首版我凭印象写了 `action`/`ts` 两个 JSON 键，
真实键名是 `event_type`/`timestamp`，于是「今日 0 行」是解析器造成的假缺席。
三层自证：①逐 sink 打印扫描行数（三个 sink 各有分工，只扫一个文件得到的 0 可能是
「这个 sink 不承载该类行」）；②今日正例对照 `AUDIT [prelaunch_allow`（#297）；
③历史正例对照——扫过去日的明文**与轮转 zip**（#238），因为「字面量从未在任何一天出现过」
与「今天没发生」是两回事，前者说明这条判据根本不可证伪。

= P5 同一份 config.yaml 有几个独立写主（#282 的分子）
三条判据同时成立：①本函数体（**不**含嵌套函数）里有指向 `config.yaml` 的字符串字面量；
②同一函数体里有落盘调用（`open(w/a)` / `shutil.copy*` / `yaml.dump` / `os.replace`）；
③该落盘调用的**目标**解析回①——直接写、经形参默认值、经 `x = "config.yaml"` 赋值、
或经 `with open(x,"w") as f` 的句柄别名。
①②而无③就是本轮抓到的真实假阳性：`start.py::main` 的预检字典里写着
`"config.yaml": "配置文件"`，落盘的却是 `startup_status.json`。**探针给的假写主比漏掉的
写主更危险**——它会让人去修一条不存在的旁路。同理 register_routes 这类外层函数会把
内嵌路由的同一个落盘动作再数一遍（8 行里 2 行是祖先重复）⇒ 只认同名函数自己的语句。
口径边界：路径从别的函数传进来的写主看不见（谓词只认同函数体字面量），所以这一档是
「同函数体字面量可证的写主」，不是「所有写主」（#245 的假干净形态）。三向自证见 `self_proof()`。

= 本轮在探针自己身上抓到的九个 bug（都足以伪造结论，逐条记在这里）
1) `ast.walk` 是广度优先：用它维护包围栈 ⇒ sanctioned/bypass 全归错函数（首跑 20 条直写
   全标成 `visit`）。改用 `_walk_with_stack` 显式 DFS。
2) 接收者不解析：`summary["strategies"][name] = …`（进化器汇总）、`snapshot["strategies"]`
   （一致性基线）、`results["checks"]["strategies"]`（巡检报告）被数成配置写点，
   16 条里 6 条是函数内新建字典。⇒ `_receiver_class` 四档分桶，四档都要有正例。
3) 不看被调函数签名：`hot_reload_config(...)` 省略 `trigger_validation` 被读成「没校验」。
   调用点未写某 kwarg ≠ 该开关关闭，必须回落到 callee 默认值。
4) 一条语句多层下标：`self.config["strategies"][n]["enabled"] = …` 报成 3 个写点（实测 39/24）。
5) 日志前缀带 ANSI 转义码（`logs/main_stderr_*`）⇒ `line.startswith(date)` 恒 0，
   「没有配对 AUDIT 行」这条反证会被解析器格式误读成证据。⇒ `_strip_ansi`。
6) `_call_name` 只取最末属性名，用它匹配 `shutil.copy2` 恒不命中 ⇒ P5 谓词写进去却永远返回空。
   合取谓词的正例必须**同时验「命中」与「不多命中」**，否则坏谓词与好谓词输出一样。
另有两处 JSON 键名靠猜（`ledger` 容器键、`event_type`/`timestamp`），都是 #266/#303 的
「键名猜错＝假缺席」在探针自身重演。
7) 行数口径与门禁不一致：首跑 `lines=250,263` 而 `complexity_freeze` 同一文件集报 249,844，
   差 419＝`text.count("\n")+1` 给每个以换行结尾的文件凭空 +1。分母对不上时**先怀疑自己的
   计数方法**，不要先解释成「口径差异存在所以没关系」——台账要同时引用两个数就必须同源。
   改 `len(text.splitlines())` 后与门禁逐字节相等。

= 刻意不做 =
零生产代码改动、零写盘、零阈值/判定/下单语义改动；探针只读。修哪一类要等设计批（#282）。
"""
from __future__ import annotations

import ast
import collections
import importlib.util
import io
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# `scripts` 不是包（无 __init__.py），按文件路径加载；#289 的窗与时间戳口径复用同一套工具
_kit_spec = importlib.util.spec_from_file_location(
    "_r73_window_kit",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe_window_kit.py"))
_kit = importlib.util.module_from_spec(_kit_spec)
_kit_spec.loader.exec_module(_kit)
age_seconds, file_evidence, parse_ts, utcnow_naive = (
    _kit.age_seconds, _kit.file_evidence, _kit.parse_ts, _kit.utcnow_naive)

# ── P1 静态写点普查 ─────────────────────────────────────────────────
# 「权威出口」＝改动配置的同时必然留下账本的那几个函数体（#251 落的 `_record_tuning`、
# #258 落的读侧、#259 说要闭合的第二写门本身）。其余位置的直写＝旁路。
SANCTIONED = {
    "hot_reload_config", "rollback_config", "_record_tuning",
    "_evaluate_pending_tunings", "_apply_adaptive_signal_quality",
    "_persist_tuning_ledger", "write", "rollback",
}
# 只有落在**活对象**上的写才算写点；本地新建的字典、函数参数、看不懂的接收者各自单列，
# 既不当写点计数，也绝不静默丢弃（unresolved/param 必须逐条列出来人工判）。
LIVE_RECEIVER = {"live_config"}


def _dump(node) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - 3.8 兜底
        return ""


def _walk_with_stack(tree):
    """深度优先遍历并维护**当前包围函数栈**（栈项带函数节点，取接收者绑定时要用）。

    `ast.walk` 是广度优先——用它维护的 stack 会把邻居函数的名字当成包围者，
    sanctioned/bypass 归因全错（本轮首跑实测 20 条直写全标成 `visit`/
    `get_utilization_oscillation_status`）。判据自身的归因错了，结论就不能引用。
    """
    out = []

    def visit(node, stack):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = getattr(node, "name", "?")
            stack = stack + [(name, isinstance(node, ast.ClassDef), node)]
        out.append((node, stack))
        for child in ast.iter_child_nodes(node):
            visit(child, stack)

    visit(tree, [])
    return out


def _enclosing(stack):
    """最近的非类包围节点名＋节点本体（类体的接收者归属不了函数，按 `<module>` 报）。"""
    for name, is_cls, node in reversed(stack):
        if not is_cls:
            return name, node
    return "<module>", None


def _subscript_chain(node):
    """返回 (接收者文本, 由内到外的下标键列表)。`self.config["strategies"][n]` → ("self.config", ["n","strategies"])。"""
    keys = []
    cur = node
    while isinstance(cur, ast.Subscript):
        keys.append(_dump(cur.slice).strip("'\""))
        cur = cur.value
    return _dump(cur), keys


def _dict_like(value_node) -> bool:
    if isinstance(value_node, (ast.Dict, ast.DictComp)):
        return True
    return isinstance(value_node, ast.Call) and _call_name(value_node) in {
        "dict", "copy", "deepcopy", "get", "setdefault", "fromkeys"}


_LIVE_HINT = re.compile(r"config|\[.strategies.\]|_dynamic_allocations|get_strategy_config")


def _name_bindings(func_node):
    """函数内对裸名的赋值分成三类：活配置别名 / 本地新建字典 / 参数。

    顺序不能反：`strategy_cfg = self.config["strategies"].get(name, {})` 右边既是 `.get(...)`
    又引用 config——它是**活配置的别名**，写它就等于写配置；把它连同 `summary = {}`
    一起算成本地累加器，就会把真写点判没（安全普查里假阴性比假阳性更危险）。
    """
    live, local, params = set(), set(), set()
    if func_node is None:
        return live, local, params
    args = func_node.args
    groups = [list(args.args), list(args.kwonlyargs), list(getattr(args, "posonlyargs", []) or []),
              ([args.vararg] if args.vararg else []), ([args.kwarg] if args.kwarg else [])]
    for group in groups:
        for a in group:
            params.add(a.arg)
    for sub in ast.walk(func_node):
        if isinstance(sub, ast.Assign) and len(sub.targets) == 1:
            tgt, val = sub.targets[0], sub.value
        elif isinstance(sub, (ast.AnnAssign, ast.NamedExpr)):
            tgt, val = sub.target, sub.value
        else:
            continue
        if not isinstance(tgt, ast.Name) or val is None:
            continue
        text = _dump(val)
        if _LIVE_HINT.search(text):
            live.add(tgt.id)
        elif _dict_like(val):
            local.add(tgt.id)
    return live, local, params


def _receiver_class(recv: str, func_node) -> str:
    """把接收者分成「活配置 / 活实例状态 / 本地累加器 / 参数 / 未定」——本轮普查的核心分界。

    首跑把 `summary["strategies"][name] = …`（进化器汇总）、`snapshot["strategies"] = …`
    （一致性守卫基线）、`results["checks"]["strategies"] = …`（巡检报告）全数成了配置写点，
    16 条里有 6 条是这种**函数内新建的字典**。接收者不解析，写点普查的分子就是编的。
    """
    if recv.endswith(".config") or recv in ("config", "self.config"):
        return "live_config"
    bare = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", recv)
    live, local, params = _name_bindings(func_node)
    if bare:
        if recv in live:
            return "live_config"
        if recv in local:
            return "local_accumulator"
    if "config" in recv.split(".") or "settings" in recv.split("."):
        return "live_config"
    if bare and recv in params:
        return "param_receiver"
    if recv.startswith("self."):
        return "live_instance_attr"
    return "unresolved_receiver"


def _strategies_write_receivers(node) -> list:
    """`…["strategies"]…` 出现在**被赋值目标**里（Store 语境）时，返回接收者表达式列表。

    返回接收者而不是布尔，是因为「谁的 strategies」决定这条算不算配置写点（见 `_receiver_class`）。
    """
    targets = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, ast.AugAssign):
        targets = [node.target]
    out = []
    for t in targets:
        for sub in ast.walk(t):
            if isinstance(sub, ast.Subscript) and "strategies" in _subscript_chain(sub)[1]:
                recv = _subscript_chain(sub)[0]
                # 一条语句里 `self.config["strategies"][n]["enabled"]` 有三层下标，
                # 每层的键链都含 "strategies" ⇒ 不去重就会把一处写点报成三条（本轮实测 39/24）。
                if recv not in out:
                    out.append(recv)
    return out


def _strategies_update_receivers(node) -> list:
    """`…["strategies"][name].update(...)` / .setdefault / .pop —— 函数式改写同一个字典。"""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return []
    if node.func.attr not in {"update", "setdefault", "pop"}:
        return []
    base = _dump(node.func.value)
    if re.search(r"\[['\"]strategies['\"]\]", base) is None:
        return []
    cur = node.func.value
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    return [_dump(cur)]


def _call_name(node) -> str:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        if isinstance(node.func, ast.Name):
            return node.func.id
    return ""


def _call_dotted(node) -> str:
    """`shutil.copy2(...)` → `"shutil.copy2"`；`open(...)` → `"open"`。

    `_call_name` 只取最末属性名，用它匹配 `shutil.copy2` 会恒不命中
    （本轮第 5 个自修 bug：谓词写了却永远返回空，正例才能暴露——没有正例
    的谓词与写坏的谓词在输出上完全一样，#289 第 8 项）。
    """
    if not isinstance(node, ast.Call):
        return ""
    cur, parts = node.func, []
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    parts.append(cur.id if isinstance(cur, ast.Name) else "?")
    return ".".join(reversed(parts))


def _iter_own_nodes(func_node):
    """只遍历本函数体，不钻进嵌套的 def/class/lambda。

    首跑（同函数体合取版）实测 `dashboard/ops_data_routes.py::register_routes` 和
    `dashboard/system_routes.py::register_routes` 各自把自己内嵌的路由处理函数又数了
    一遍——8 行里有 2 行是祖先重复。写主数的是**落盘动作**，动作只有一个。
    """
    def visit(node):
        yield node
        if node is not func_node and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            yield from visit(child)

    yield from visit(func_node)


def _is_cfg_literal(text: str) -> bool:
    return isinstance(text, str) and text.replace("./", "").endswith("config.yaml")


def _norm_path(expr: str) -> str:
    return (expr or "").strip().strip("'\"")


# 目标在末位实参的落盘调用（copy/replace 的第二个参数才是被改写的文件）
_CFG_MOVE_CALLS = {"shutil.copy2", "shutil.copyfile", "shutil.copy", "shutil.move",
                   "os.replace", "os.rename"}
# 目标是被别名接住的句柄（yaml.dump(obj, f) 的 f）
_CFG_DUMP_CALLS = {"yaml.dump", "yaml.safe_dump"}
_CFG_WRITE_MODES = {"w", "a", "w+", "a+"}


def _config_yaml_writers(func_node) -> list:
    """#282 的核心问题：同一份 `config.yaml` 有几个独立写主。

    判据三条同时成立，缺任一条都会误报：
      1) 本函数体（不含嵌套函数）里出现指向 config.yaml 的字符串字面量；
      2) 同一函数体里有落盘调用（`open(w/a)` / `shutil.copy*` / `yaml.dump` / `os.replace`）；
      3) 该落盘调用的**目标**解析回第 1 条那个字面量（直接写、经形参默认值、经
         `x = "config.yaml"` 赋值、或经 `with open(x,"w") as f` 的句柄别名）。
    第 3 条是本轮第 8 个自修 bug：只讲「同函数体」不讲「同目标」时，`start.py::main`
    因为环境预检字典里写了 `"config.yaml": "配置文件"`、又在别处写
    `startup_status.json` 而被数成 config 写主——**探针给出的假写主比漏掉的写主更危险，
    它会让人去修一个不存在的旁路**。
    """
    literals, names, aliases, writes = set(), set(), {}, []
    args = func_node.args
    pos = list(args.posonlyargs or []) + list(args.args)
    if args.defaults:
        for a, d in zip(pos[len(pos) - len(args.defaults):], args.defaults):
            if isinstance(d, ast.Constant) and _is_cfg_literal(d.value):
                names.add(a.arg)
    for a, d in zip(args.kwonlyargs, args.kw_defaults):
        if d is not None and isinstance(d, ast.Constant) and _is_cfg_literal(d.value):
            names.add(a.arg)
    for n in _iter_own_nodes(func_node):
        if isinstance(n, ast.Constant) and _is_cfg_literal(n.value):
            literals.add(n.value)
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            tgts = list(n.targets) if isinstance(n, ast.Assign) else [n.target]
            val = n.value
            if isinstance(val, ast.Constant) and _is_cfg_literal(val.value):
                for t in tgts:
                    if isinstance(t, ast.Name):
                        names.add(t.id)
        elif isinstance(n, ast.withitem):
            ctx = n.context_expr
            if isinstance(ctx, ast.Call) and _call_dotted(ctx) == "open" \
                    and _open_mode(ctx) in _CFG_WRITE_MODES \
                    and isinstance(n.optional_vars, ast.Name):
                aliases[n.optional_vars.id] = (_dump(ctx.args[0]) if ctx.args else "")
        elif isinstance(n, ast.Call):
            dn = _call_dotted(n)
            if dn == "open" and _open_mode(n) in _CFG_WRITE_MODES:
                writes.append((n.lineno, dn, _dump(n.args[0]) if n.args else ""))
            elif dn in _CFG_MOVE_CALLS:
                writes.append((n.lineno, dn, _dump(n.args[-1]) if n.args else ""))
            elif dn in _CFG_DUMP_CALLS:
                writes.append((n.lineno, dn, _dump(n.args[1]) if len(n.args) > 1 else ""))

    def resolves(expr, depth=0):
        tn = _norm_path(expr)
        if not tn or depth > 3:
            return False
        if tn in names:
            return True
        for lit in literals:
            if tn == lit or tn.endswith(lit) or lit in tn:
                return True
        if expr in aliases:
            return resolves(aliases[expr], depth + 1)
        return False

    hit = [(ln, dn, tp) for (ln, dn, tp) in writes if resolves(tp)]
    if not (literals and hit):
        return []
    hl = sorted(set(hit))
    any_rel = any(not os.path.isabs(v) for v in literals)
    return [f"literal={sorted(literals)[0]} "
            f"{'含CWD相对量' if any_rel else '全为绝对/拼接后'} "
            f"target={hl[0][1]}←'{_norm_path(hl[0][2])}'@{hl[0][0]} "
            f"cfg_writes={len(hl)}/{len(set(writes))} names={len(names)}"]


# ══════════════════════════════════════════════════════════════════
# 第 75 轮 B1 常驻谓词：config 路径量 + 原子门写主
# ══════════════════════════════════════════════════════════════════
#: 被当作路径使用的 config 相关字面量。精确匹配，不做子串——否则
#: `fname.startswith("config_")` 之类的文件名判据会被误算成定位方式。
CFG_NAME_LITERALS = {"config.yaml", "./config_versions", "config_versions"}
#: 权威定位的三个入口：只有从这三个函数拿到的路径才算「同一把尺」。
CONFIG_AUTHORITY_CALLS = {"_resolve_config_path", "config_yaml_path", "config_versions_dir"}
#: B1 之后落盘 config 的唯一两个出口。
ATOMIC_CFG_CALLS = {"atomic_write_yaml", "atomic_copy"}
#: 本探针自己：字面量出现在谓词定义与夹具源码里，不是生产站点（#313 自匹配）。
_SELF_REL = "scripts/ops/_r73_writer_census_probe.py"


def _parent_map(tree):
    par = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            par[child] = node
    return par


def _cfg_literal_bucket(node, parent) -> tuple:
    """一个字面量出现在**什么位置**，决定它是不是一条路径量。

    `{"config_versions": x}` 与 `resp["config_versions"]` 是键名，不是定位方式；
    把它们数成 CWD 相对站点会让门禁去修一个不存在的路径——#309 第 8 项的镜像：
    假阳性把人往错的方向修，比假阴性更难自纠。所以这里只承认三种路径位置，
    其余一律进 `prose` 桶并**照样报数**（不做静默丢弃）。
    """
    if parent is None:
        return "prose", "orphan"
    if isinstance(parent, ast.Dict):
        return "prose", ("dict-key" if any(k is node for k in parent.keys) else "dict-value")
    if isinstance(parent, ast.Subscript):
        return "prose", "subscript-key"
    if isinstance(parent, ast.arguments):
        return "path", "arg-default"
    if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node:
        return "path", "assign-value"
    if isinstance(parent, ast.Return):
        return "path", "return"
    if isinstance(parent, ast.Call):
        dn = _call_dotted(parent)
        if dn in CONFIG_AUTHORITY_CALLS:
            return "authority", dn
        return "path", f"call:{dn}"
    return "prose", type(parent).__name__


def config_path_sites(rel: str, text: str) -> tuple:
    """一份源码 → (路径量站点, 权威站点, 散文站点)。生产普查与自证同一个函数体。"""
    tree = ast.parse(text)
    par = _parent_map(tree)
    buckets = {"path": [], "authority": [], "prose": []}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and node.value in CFG_NAME_LITERALS):
            continue
        bucket, detail = _cfg_literal_bucket(node, par.get(node))
        buckets[bucket].append({"file": rel, "line": node.lineno,
                                "literal": node.value, "context": detail})
    return buckets["path"], buckets["authority"], buckets["prose"]


def config_path_census() -> tuple:
    """(offenders, denominators)：未走权威定位的 config 路径量（自己加载生产清单）。

    首版这里写的是 `return config_path_census_in({})` —— 空清单进去，`files_scanned=0`、
    `offenders=[]` 出来，**与「全部已收口」在磁盘上同形**（#303 的空谓词家族，本轮自己的探针
    再犯一次）。常驻门禁走的是 `config_path_census_in(texts)`（清单与分母同源），所以门禁
    没被骗到；但 CLI 读数是假的，故必须让默认入口自己带上分母并自证。
    """
    sources = {}
    for path in collect_production_files():
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        if rel == _SELF_REL:
            continue
        try:
            with io.open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
                sources[rel] = fh.read()
        except OSError:
            continue
    return config_path_census_in(sources)


def config_path_census_in(sources: dict, allowed: Optional[dict] = None) -> tuple:
    """`sources` = {rel: text}。拆出来是为了让常驻门禁能用**同一份**清单跑分母。"""
    allowed = allowed if allowed is not None else {
        "configs/settings.py": "authority definition",
        "dashboard/context.py": "fallback for the authority itself being unimportable",
    }
    path_hits, authority_hits, prose_hits, offenders = [], [], [], []
    files = 0
    for rel in sorted(sources):
        if rel == _SELF_REL:
            continue
        files += 1
        p, a, s = config_path_sites(rel, sources[rel])
        path_hits += p
        authority_hits += a
        prose_hits += s
        offenders += [h for h in p if rel not in allowed]
    den = {"files_scanned": files, "path_sites": len(path_hits),
           "authority_sites": len(authority_hits), "prose_sites": len(prose_hits),
           "allowed_files": sorted(allowed), "offenders": len(offenders)}
    return offenders, den


def _atomic_writers_in_tree(tree, rel: str) -> set:
    """函数体里**同时**具备「权威定位」与「原子落盘」两个调用的站点。

    缺一不可：只有原子调用意味着路径还是 CWD 相对量（写到别处照样坏半份）；
    只有权威调用意味着根本没走原子门（崩溃留 0 字节）。
    """
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # 只看本函数自己的语句：`register_routes` 会把内嵌路由的同一个落盘动作再数
        # 一遍（探针第 7 轮 bug 5 的同形），写主数的是**落盘动作所在的函数**。
        calls = {_call_dotted(c).rsplit(".", 1)[-1] for c in _iter_own_nodes(node)
                 if isinstance(c, ast.Call)}
        if calls & ATOMIC_CFG_CALLS and calls & CONFIG_AUTHORITY_CALLS:
            out.add((rel, node.name))
    return out


def atomic_config_writers(sources: Optional[dict] = None) -> set:
    """config.yaml 的原子上门写主闭合集（B1 的正证面）。"""
    out = set()
    if sources is None:
        for path in collect_production_files():
            rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
            if rel == _SELF_REL:
                continue
            try:
                with io.open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
                    out |= _atomic_writers_in_tree(ast.parse(fh.read()), rel)
            except (OSError, SyntaxError):
                continue
        return out
    for rel, text in sources.items():
        if rel == _SELF_REL:
            continue
        out |= _atomic_writers_in_tree(ast.parse(text), rel)
    return out


_ATOMIC_POSITIVE_SRC = '''
import os
from configs import settings as _settings
from utils.atomic_writer import atomic_write_yaml, atomic_copy


def persist_config(config_path=None):
    target = os.path.abspath(config_path or _settings.config_yaml_path())
    return atomic_write_yaml(target, {}, allow_unicode=True, sort_keys=False)


def rollback_config(version=None, config_path=None):
    target = os.path.abspath(config_path or _settings.config_yaml_path())
    return atomic_copy(_settings.config_versions_dir(target) + "/" + version, target)


def authority_without_atomic():
    # 只满足「同一把尺」，落盘仍是截断式 open(w) ⇒ 不算上门写主
    with open(_settings.config_yaml_path(), "w") as f:
        f.write("{}")


def atomic_without_authority():
    # 只满足原子门，路径仍是 CWD 相对量 ⇒ 写去了别处，照样坏
    return atomic_write_yaml("elsewhere.yaml", {})
'''

_ATOMIC_NEGATIVE_SRC = '''
import os


def bookkeeping(payload):
    return {"config_versions": payload, "note": "config.yaml"}


def joins_for_display(rows):
    return os.path.join("config_versions", "x.yaml") if False else rows
'''

_PATH_ONLY_SRC = '''
def cli_reader():
    config_path = "config.yaml"
    return config_path


def raw_writer(path="config.yaml"):
    with open(path, "w") as fh:
        fh.write("x")
    return {"config_versions": 0}
'''


def atomic_self_proof() -> dict:
    """两条新谓词各自的可证伪性自证（#297/#309：分母与正反例都要报出来）。"""
    fixtures = {"fixture/atomic_positive.py": _ATOMIC_POSITIVE_SRC,
                "fixture/atomic_negative.py": _ATOMIC_NEGATIVE_SRC,
                "fixture/path_only.py": _PATH_ONLY_SRC}
    got = atomic_config_writers(fixtures)
    expected = {("fixture/atomic_positive.py", "persist_config"),
                ("fixture/atomic_positive.py", "rollback_config")}
    path_total = {"path": 0, "authority": 0, "prose": 0}
    prose_as_path = []
    for rel, text in fixtures.items():
        p, a, s = config_path_sites(rel, text)
        path_total["path"] += len(p)
        path_total["authority"] += len(a)
        path_total["prose"] += len(s)
        prose_as_path += [(h["file"], h["line"], h["context"]) for h in p
                          if "dict" in h["context"] or "subscript" in h["context"]]
    return {
        "fixture_files": len(fixtures),
        "positive_hits": len(got & expected),
        "positive_expected": len(expected),
        "negative_false_positives": len(got - expected),
        "atomic_predicates": sorted(ATOMIC_CFG_CALLS),
        "path_sites_in_fixtures": path_total["path"],
        "prose_sites_in_fixtures": path_total["prose"],
        "prose_counted_as_path": prose_as_path,
    }


def _scan_source(text: str, rel: str) -> tuple:
    """一份源码 → (hits, nodes, parse_error)。生产普查与自证走**同一个函数体**，
    否则自证只是在验另一条路径（#222/#294 同形）。"""
    hits = []
    nodes = 0
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return hits, 0, f"SyntaxError line {exc.lineno}: {exc.msg}"
    for node, stack in _walk_with_stack(tree):
        nodes += 1
        enc, enc_fn = _enclosing(stack)
        enc_cls = next((n for n, is_cls, _ in reversed(stack) if is_cls), "<module>")

        def add(cat, note="", recv="", rc=""):
            hits.append({"file": rel, "line": getattr(node, "lineno", 0),
                         "category": cat, "enclosing": enc, "owner_class": enc_cls,
                         "recv": recv, "recv_class": rc, "note": note})

        for rcv in _strategies_write_receivers(node):
            rc = _receiver_class(rcv, enc_fn)
            add("strategies_direct_write",
                ("sanctioned" if enc in SANCTIONED else "bypass") if rc in LIVE_RECEIVER
                else f"excluded:{rc}", rcv, rc)
        for rcv in _strategies_update_receivers(node):
            rc = _receiver_class(rcv, enc_fn)
            add("strategies_update_call",
                ("sanctioned" if enc in SANCTIONED else "bypass") if rc in LIVE_RECEIVER
                else f"excluded:{rc}", rcv, rc)
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            tgt_node = node.targets[0] if isinstance(node, ast.Assign) else node.target
            t_recv = _subscript_chain(tgt_node)[0] if isinstance(tgt_node, ast.Subscript) \
                else _dump(tgt_node)
            if "_dynamic_allocations" in t_recv:
                # 「谁的 _dynamic_allocations」由 owner_class 给出：控制器那份是权威，
                # ContributionAnalyzer 那份是 setter 注入的镜像——两者都是活实例状态。
                rc = _receiver_class(t_recv, enc_fn)
                add("dynamic_allocations_write",
                    ("sanctioned" if enc in SANCTIONED else "bypass") if rc in LIVE_RECEIVER
                    or rc == "live_instance_attr" else f"excluded:{rc}", t_recv, rc)
        if isinstance(node, ast.Call):
            nm = _call_name(node)
            if nm == "hot_reload_config":
                add("hot_reload_config_call", _kw_note(node, "hot_reload_config"))
            elif nm == "rollback_config":
                # rollback_config 自己的签名里没有 reason/trigger_validation，
                # 有意义的是「回到哪个版本」＋它内部转成 trigger_validation=False 的正门调用
                tv = _dump(node.args[1]) if len(node.args) > 1 else "?"
                add("rollback_config_call", f"target_version={tv}", _dump(node.func)[:40])
            elif nm in {"_record_tuning", "record_execution_quality_tuning",
                        "_track_signal_relaxation_experiment"}:
                add("tuning_ledger_booking_call", nm)
            elif nm == "setattr":
                add("setattr_on_instance", _dump(node)[:80])
            elif nm == "persist_config_yaml":
                add("config_yaml_persist_call", nm)
            elif nm in {"_save_state", "persist_state"}:
                add("state_persist_call", nm)
            elif nm == "get_strategy_audit_logger":
                add("lifecycle_audit_singleton", nm)
            elif nm == "open" and not isinstance(node.func, ast.Attribute):
                mode = _open_mode(node)
                if mode in {"w", "a", "w+", "a+"} and _literal_in_data(node):
                    add("file_write_in_data", mode)
    # config.yaml 的独立写主（#282 主证据）：按**函数**去重，一个函数一条，
    # 而不是按语句——否则同一函数里 read+dump 会被数成两个写主。
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for note in _config_yaml_writers(node):
                hits.append({"file": rel, "line": node.lineno,
                             "category": "config_yaml_writer", "enclosing": node.name,
                             "owner_class": "<fn>", "recv": "config.yaml",
                             "recv_class": "disk", "note": note})
    return hits, nodes, ""


def classify(tree_changed_files=None):
    """返回 (hits, denominators)。hits 每条 = dict(file,line,category,enclosing,note)。"""
    hits = []
    files = collect_production_files()
    den = {"files": len(files), "lines": 0, "nodes": 0, "parse_errors": [],
           "bom_files": [], "read_errors": []}
    for path in files:
        rel = os.path.relpath(path, ROOT).replace("\\", "/")
        try:
            raw = io.open(path, "rb").read()
        except OSError as exc:
            den["read_errors"].append(f"{rel}: {type(exc).__name__}")
            continue
        if raw.startswith(b"\xef\xbb\xbf"):
            # 带 BOM 的 .py：Python 导入器能吃（import 时按 utf-8-sig），但任何
            # `read_text(encoding="utf-8")` + `ast.parse` 的工具都会 SyntaxError。
            # 本轮首跑就是它把 1,208 行的网格主模块整份挡在视野外（#306）。
            den["bom_files"].append(rel)
        text = raw.decode("utf-8-sig", errors="replace")
        # 必须与 `complexity_freeze` 同一行数口径：`count("\n")+1` 会给每个以换行
        # 结尾的文件凭空 +1（本轮首跑 250,263 vs 门禁 249,844，差 419＝缺尾换行的文件数）。
        den["lines"] += len(text.splitlines())
        file_hits, nodes, err = _scan_source(text, rel)
        den["nodes"] += nodes
        if err:
            den["parse_errors"].append(f"{rel}: {err}")
        hits.extend(file_hits)
    return hits, den


_DEFAULTS_CACHE = {}


def _kw_defaults(func_name: str) -> Dict[str, str]:
    """被调函数的形参默认值——「调用点没写」≠「关闭」，这是 #263 的同一条课用到自己身上。

    首跑把 `rollback_config`/`_apply_learned_params` 标成 `trigger_validation=MISSING`，
    读起来像旁路了验证门；实际 `hot_reload_config(..., trigger_validation: bool = True)`
    （core/strategy_manager.py:1162）默认就是**开**的。默认值现从源码里解析，
    解析不到就报错，不写死一张会腐烂的表。
    """
    if func_name in _DEFAULTS_CACHE:
        return _DEFAULTS_CACHE[func_name]
    path = os.path.join(ROOT, "core", "strategy_manager.py")
    tree = ast.parse(io.open(path, encoding="utf-8-sig").read())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            args = node.args
            names = list(getattr(args, "posonlyargs", []) or []) + list(args.args)
            defs = args.defaults
            start = len(names) - len(defs)
            out = {nm.arg: _dump(dv) for nm, dv in zip(names[start:], defs)}
            for nm, dv in zip(args.kwonlyargs, args.kw_defaults):
                if dv is not None:
                    out[nm.arg] = _dump(dv)
            _DEFAULTS_CACHE[func_name] = out
            return out
    raise RuntimeError(f"core/strategy_manager.py 里找不到 {func_name}() 的定义，"
                       f"默认值判据失效（#263：缺失不能折叠成 False）")


def _kw_note(node, func_name: str = "hot_reload_config") -> str:
    kw = {k.arg for k in node.keywords}
    defaults = _kw_defaults(func_name)
    parts = []
    for want in ("reason", "trigger_validation"):
        if want in kw:
            parts.append(f"{want}=y")
        elif want in defaults:
            parts.append(f"{want}=absent(默认{defaults[want]})")
        else:
            parts.append(f"{want}=n/a(该签名无此形参)")
    return ",".join(parts)


def _open_mode(node) -> str:
    if len(node.args) >= 2:
        return _dump(node.args[1]).strip("'\"")
    for k in node.keywords:
        if k.arg == "mode":
            return _dump(k.value).strip("'\"")
    return ""


def _literal_in_data(node) -> bool:
    """首参是字面量且指向 `data/`——相对字面量正是 #242/#264/#269 反复出事的形态。"""
    if not node.args:
        return False
    lit = _dump(node.args[0]).strip("'\"f")
    return lit.replace("\\", "/").lower().startswith(("./data/", "data/"))


def collect_production_files():
    """与复杂度冻结同一口径（#262）；导入失败必须炸，不能退化成自己那套文件列表。"""
    path = os.path.join(ROOT, "scripts", "complexity_freeze.py")
    spec = importlib.util.spec_from_file_location("_r73_scope", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    files = mod.collect_production_files(mod.Path(ROOT))
    if not files:
        raise RuntimeError("#262 口径自检失败：collect_production_files() 返回空——"
                           "分母为零的普查不能宣布任何结论")
    return files


POSITIVE_SRC = '''
def hot_reload_config(name, updates):
    self.config["strategies"][name].update(updates)
    self.config["strategies"][name]["leverage"] = 2.0
    self._dynamic_allocations["grid"] = 0.4
    self._dynamic_allocations = {}
    mgr.rollback_config(name)
    mgr.hot_reload_config(name, {"leverage": 2.0})
    setattr(instance, "leverage", 3)
    self._record_tuning("grid", "leverage", 2.0)
    persist_config_yaml()
    self._save_state()
    with open("data/x.json", "w") as f:
        f.write("{}")
    get_strategy_audit_logger()

def some_other_owner(sym):
    # 不在 SANCTIONED 名单里 ⇒ 同一处写法必须判成 bypass（旁路/权威不能只验一边）
    self.config["strategies"][sym] = {}
    self._dynamic_allocations[sym] = 0.1

def alias_write(sym):
    # 别名指向活配置 ⇒ 仍是写点（假阴性在安全普查里比假阳性危险）
    strategy_cfg = self.config["strategies"].get(sym, {})
    strategy_cfg["min_signal_quality"] = 0.8

def report_builder(sym):
    # 函数内新建的字典 ⇒ 不是写点；把它数成写点是本轮首跑的假阳性来源
    summary = {}
    summary["strategies"][sym] = {"best_fitness": 1}

def health_status(sym):
    # 活实例状态（`self._health_status`）⇒ 是内存写点，但**不是**配置写点，第三档
    self._health_status["strategies"][sym] = {"enabled": True}

def param_owner(cfg, sym):
    # 接收者是形参，本探针无法在文件内判定 ⇒ 必须显式列成 param_receiver 而不是丢掉
    cfg["strategies"][sym] = {}

def persist_config_yaml(path="config.yaml"):
    # config.yaml 字面量 + 同函数体落盘调用 ⇒ config_yaml_writer（#282 的独立写主形态）
    raw = {"strategies": {}}
    with open(path, "w") as f:
        yaml.dump(raw, f)

def rollback_config(version_filename=None, config_path="config.yaml"):
    # 字面量只在形参默认值里、写调用走 shutil ⇒ 仍必须命中（第三写主就是这个形状）
    shutil.copy2("./config_versions/v1.yaml", config_path)

def write_via_absolute_path():
    # 绝对路径 ⇒ 同一谓词但 CWD 相对量标记必须翻转，否则「含CWD相对量」这半句是恒真的装饰
    with open("/srv/app/config.yaml", "w") as f:
        f.write("x")

def config_via_replace(dst):
    # 字面量在源、写在目标：os.replace(src, "config.yaml") 也是改这份文件
    os.replace("./config_versions/v2.yaml", "config.yaml")

def dump_via_alias(path="config.yaml"):
    # 目标不是实参而是 `with open(...) as f` 的句柄别名 ⇒ 谓词必须跟着别名回到 config
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"strategies": {}}, f)

def outer_of_nested(sym):
    # 嵌套函数才是写主：外层必须**不**计数，否则一个落盘动作数出两个写主
    def inner_writer(p="config.yaml"):
        with open(p, "w") as fh:
            fh.write("x")
    return inner_writer
'''

NEGATIVE_SRC = '''
# 注释里写 cfg["strategies"]["grid"] = 1 不算写点
def read_only():
    v = cfg["strategies"]["grid"]["leverage"]
    d = self._dynamic_allocations.get("grid")
    with open("data/x.json") as f:
        raw = f.read()

def startup_status_writer():
    # 真实误报样本（start.py:299/402）：函数里**提到** config.yaml（预检清单），
    # 但落盘的是另一个工件 startup_status.json ⇒ 同函数体 ≠ 同目标，必须不计数
    checks = {"config.yaml": "配置文件", "main.py": "主程序"}
    for path, name in checks.items():
        if not os.path.exists(path):
            log(f"missing {name}")
    with open(os.path.join(BASE_DIR, "data", "startup_status.json"), "w") as f:
        json.dump({"phase": "precheck"}, f)

def load_config_only(path="config.yaml"):
    # 只有字面量、没有落盘调用 ⇒ 把只读加载算成写主就是给分子掺水
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)

def log_writer():
    # 只有落盘、没有 config.yaml 字面量 ⇒ 不是 config 写主
    with open("data/logs/x.log", "a") as f:
        f.write("x")

def config_snapshot_read():
    # 读路径拼出来的字符串里含 config.yaml，但本函数不写盘
    return io.open(os.path.join(ROOT, "config.yaml")).read()
'''

REQUIRED_CATEGORIES = {
    "strategies_direct_write", "strategies_update_call", "dynamic_allocations_write",
    "hot_reload_config_call", "rollback_config_call", "setattr_on_instance",
    "tuning_ledger_booking_call", "config_yaml_persist_call", "state_persist_call",
    "file_write_in_data", "lifecycle_audit_singleton", "config_yaml_writer",
}
# 接收者分档必须**四档都被正例触发**：少任何一档，就意味着某一类写点在真实普查里
# 会被静默算进或算出（本轮首跑就是 local_accumulator 这一档没人验，16 条里 6 条假阳性）。
REQUIRED_RECEIVERS = {
    "live_config", "local_accumulator", "param_receiver", "live_instance_attr",
}


def self_proof():
    """正例必须全命中、反例必须零命中；否则本探针的结论作废（#303）。

    另外必须两侧都验：sanctioned/bypass 的归因是本轮结论的核心词，只验一边等于
    没验（首轮首跑就是靠这条发现 `ast.walk` 把包围函数报错的）。
    接收者分档同理：活配置/别名/本地字典/形参四档都得被正例真正触发过一次。
    """
    pos, pos_den = _hits_for(POSITIVE_SRC, "positive")
    neg, neg_den = _hits_for(NEGATIVE_SRC, "negative")
    pos_cats = {h["category"] for h in pos}
    neg_cats = {h["category"] for h in neg}
    notes = {h["note"] for h in pos if h["note"] in ("sanctioned", "bypass")}
    live_pos = [h for h in pos if h["note"] in ("sanctioned", "bypass")]
    live_neg = [h for h in neg if h["note"] in ("sanctioned", "bypass")]
    rcs = {h["recv_class"] for h in pos if h["category"] in (
        "strategies_direct_write", "strategies_update_call", "dynamic_allocations_write")}
    missed = sorted(REQUIRED_CATEGORIES - pos_cats)
    false_pos = sorted({h["category"] for h in live_neg})
    missing_notes = sorted({"sanctioned", "bypass"} - notes)
    missing_recv = sorted(REQUIRED_RECEIVERS - rcs)
    # `config_yaml_writer` 是合取谓词，必须**三个方向**都验：两条判据齐全→命中、
    # 只有字面量（只读加载）→不命中、只有落盘（写日志）→不命中。
    # 类别出现在 pos_cats 里只能证明「有命中」，证明不了「不多命中」——
    # 合取谓词的假阳性恰好会把只读函数说成写主，那正是 #282 要数的分子。
    cfg_pos = {h["enclosing"] for h in pos if h["category"] == "config_yaml_writer"}
    cfg_neg = {h["enclosing"] for h in neg if h["category"] == "config_yaml_writer"}
    cfg_expected = {"persist_config_yaml", "rollback_config",
                    "write_via_absolute_path", "config_via_replace",
                    "dump_via_alias", "inner_writer"}
    cfg_notes = [h["note"] for h in pos if h["category"] == "config_yaml_writer"]
    rel_flags = sum("含CWD相对量" in n for n in cfg_notes)
    abs_flags = sum("全为绝对/拼接后" in n for n in cfg_notes)
    # 嵌套屏障：外层 `outer_of_nested` 与内层 `inner_writer` 只有一个落盘动作，
    # 只能计内层一次（真实普查里 register_routes 就是这么把路由函数数了两遍的）。
    cfg_ok = (cfg_pos == cfg_expected and not cfg_neg and rel_flags == 5 and abs_flags == 1
              and "outer_of_nested" not in cfg_pos)
    return {"positive_categories": len(pos_cats), "required": len(REQUIRED_CATEGORIES),
            "missed": missed, "negative_false_positives": false_pos,
            "attribution_notes": sorted(notes), "missing_notes": missing_notes,
            "receiver_classes": sorted(rcs), "missing_receivers": missing_recv,
            "cfg_positive_functions": sorted(cfg_pos), "cfg_negative_functions": sorted(cfg_neg),
            "cfg_rel_flagged": rel_flags, "cfg_abs_flagged": abs_flags, "cfg_predicate_ok": cfg_ok,
            "live_positive_hits": len(live_pos),
            "positive_hits": len(pos), "negative_hits": len(neg),
            "valid": (not missed and not false_pos and not missing_notes
                      and not missing_recv and cfg_ok),
            "den": [pos_den, neg_den]}


def _hits_for(src, label):
    hits, nodes, err = _scan_source(src, f"<{label}>")
    den = {"lines": len(src.splitlines()), "nodes": nodes,
           "parse_errors": [f"{label}: {err}"] if err else []}
    return hits, den


# ── P2 写入者存活 ───────────────────────────────────────────────────
def writer_liveness():
    out = {}
    ledger_p = os.path.join(ROOT, "data", "adaptive_tuning_ledger.json")
    state_p = os.path.join(ROOT, "data", "strategy_manager", "state.json")
    out["ledger"] = file_evidence(ledger_p)
    out["state"] = file_evidence(state_p)
    try:
        led = json.loads(io.open(ledger_p, encoding="utf-8-sig").read())
        # 生产 schema 的行容器键是 `ledger`（写侧 risk/_adaptive_tuning_closed_loop.py:104，
        # 读侧 core/adaptive_audit.py:215）。首跑我猜 `rows`/`entries` ⇒ 报出 0 行，
        # 而磁盘实有 50 行——这正是 #266/#303 的「键名猜错＝假缺席」在探针自己身上。
        rows = led.get("ledger")
        out["ledger_container_keys_present"] = sorted(led.keys())
        out["ledger_rows"] = None if not isinstance(rows, list) else len(rows)
        out["ledger_written_at"] = led.get("written_at", "KEY_ABSENT")
        out["ledger_retention"] = led.get("retention", "KEY_ABSENT")
        out["ledger_dropped_rows"] = led.get("dropped_rows", "KEY_ABSENT")
        out["ledger_pids"] = sorted({str(r.get("pid")) for r in rows or []})[:6]
        out["ledger_last_row_ts"] = max((r.get("ts") or 0 for r in rows or []), default=None)
        out["ledger_row_sources"] = dict(
            collections.Counter(str(r.get("source")) for r in rows or []))
    except Exception as exc:  # noqa: BLE001
        out["ledger_error"] = f"{type(exc).__name__}: {exc}"
    interval = _health_interval()
    age = age_seconds(now=utcnow_naive(), created=os.path.getmtime(state_p)) \
        if os.path.exists(state_p) else None
    out["state_heartbeat_interval_seconds"] = interval
    out["state_mtime_age_seconds"] = None if age is None else round(age, 1)
    out["engine_writer_alive"] = (interval is not None and age is not None
                                  and age < 2 * interval)
    return out


def _health_interval():
    """`health_check_interval_seconds` 实盘读到的值；config.yaml 里查不到就用代码默认 60。"""
    for pat in (os.path.join(ROOT, "config.yaml"),):
        if not os.path.exists(pat):
            continue
        for line in io.open(pat, encoding="utf-8", errors="replace"):
            m = re.search(r"health_check_interval_seconds:\s*(\d+)", line)
            if m:
                return int(m.group(1))
    return 60


# ── P4 写点实盘计数（第二写门今天到底跑没跑）───────────────────────
LIVE_FINGERPRINTS = {
    "hot_reload_success": "config hot-reloaded",
    "hot_reload_cooldown_reject": "hot-reload rejected by cooldown",
    "hot_reload_not_registered": "not registered for hot-reload",
    "hot_reload_failed": "hot-reload failed",
    "learned_params_via_guard": "Applied learned params via guard",
    "closed_loop_confirm": "[CLOSED-LOOP] Confirm",
    "closed_loop_rollback": "[CLOSED-LOOP] Rollback",
    "auto_tune_skip": "Auto-tune ",
    # P5 的五个 config.yaml 写主各自的「本次真落盘」回执行（字面量逐条取自源码，
    # 行号写在注释里——#289 第 7 项：日志字面量不能凭记忆编）
    "cfgw_optimizer_persist_config": "Optimizations persisted to",      # strategy_optimizer.py:1023
    "cfgw_optimizer_rollback": "Config rolled back to",                 # strategy_optimizer.py:1089
    "cfgw_manager_persist_yaml": "Strategy configs persisted to",       # strategy_manager.py:1362
    "cfgw_dashboard_toggle": "toggled to enabled=",                      # ops_data_routes.py:354
    "cfgw_dashboard_update_route": "Config updated: ",                  # system_routes.py:230
    "cfgw_dashboard_update_reject": "Config update rejected (not in whitelist)",  # system_routes.py:210
}
# 与别处同形的字面量：命中数不能直接归因给本写主，必须单列声明（#244 的「分母自证」同族）。
AMBIGUOUS_LITERALS = {
    "cfgw_dashboard_update_route": "core/portfolio_optimizer.py:1633/1640 也打 "
                                   "`Config updated: …` ⇒ 命中数含歧义，只作可达性佐证",
    # 第 74 轮 B0 常驻门禁新捕（`tests/unit/test_r74_census_predicate_gate_309.py`）：
    # 字面量出现在多份生产源码 ⇒ 计数不能归给单一路径。常驻化之前这两条没人守，
    # 于是 r73 那句「今日 0」其实连「数的是哪条路径」都没定义。
    "hot_reload_success": "core/strategy_loader.py:1455 也打 `… config hot-reloaded`（无 reason=），"
                          "`core/strategy_manager.py:1217` 的那条带 `(reason=…)` ⇒ 本计数含加载器"
                          "触发的重载，不等于 `hot_reload_config()` 走了一次；逐路径归因须另加谓词",
    "auto_tune_skip": "`Auto-tune ` 前缀同时覆盖跳过行（`risk/adaptive_controller.py:1041/1045`、"
                      "`risk/_adaptive_tuning_closed_loop.py:386/392`）**与真实改动行**"
                      "（`adaptive_controller.py:1063/1077/1088/1097/1103` 的 `min_signal_quality … -> …`）"
                      "⇒ 本键实为「Auto-tune 活动总数」，不得读作「跳过次数」，更不得与 #248 的"
                      "「闭环零样本确认」互证（两个不同分母）",
}
# 正例对照：一个**今天必然存在**的签名，用来证明「扫描本身有效」。
# 没有它，0 命中就分不清「没发生」与「没扫到」（#297 的教训，本轮第二次同形应用）。
POSITIVE_CONTROL = "AUDIT [prelaunch_allow"
# 同一天的实盘日志有**三个 sink**（`data/logs/system_*`＝loguru 权威、`logs/trading_*`＝
# 交易 logger、`logs/main_stderr_*`＝stdout 兜底）。只扫一个文件得到的 0，可能是「这个
# sink 不承载该类行」而不是「事件没发生」⇒ 判据必须跨 sink 同时给数，且逐文件列出扫描行数。
SINK_GLOBS = ("data/logs/system_{iso}.log", "logs/trading_{iso}.log", "logs/main_stderr_{compact}.log",
              "logs/error_{iso}.log", "logs/dashboard*{compact}*.log")
# 历史对照：字面量本身是否在**过去**的窗里出现过。今天的 0 只能读作「未发生」，
# 前提是这条字面量确实会被该代码路径打出（#297 的第二个形态：0 命中 + 历史正例）。
HIST_SINK_GLOBS = ("logs/trading_2026-*.log", "data/logs/system_2026-*.log.zip")


def _history_files(today_iso):
    """历史对照窗的分母：到底扫了哪几天、几个文件。

    「历史 0 正例」只有在说明保留窗宽度时才可读——3 天窗的 0 与 30 天窗的 0
    是两回事（#303 的「判据必须带分母自证」）。
    """
    import glob as _glob
    files, dates = [], set()
    for pat in HIST_SINK_GLOBS:
        for path in sorted(_glob.glob(os.path.join(ROOT, pat))):
            if os.path.basename(path).startswith(f"system_{today_iso}"):
                continue
            files.append(path)
            m = re.search(r"(20\d{2}-?\d{2}-?\d{2})", os.path.basename(path))
            if m:
                dates.add(m.group(1).replace("-", ""))
    return files, sorted(dates)


def _iter_history_lines(today_iso):
    """历史 sink 逐行迭代：明文日志 + 轮转 zip（#238：轮转使只扫明文静默漏读整段）。"""
    import zipfile
    for path in _history_files(today_iso)[0]:
        if path.endswith(".zip"):
            try:
                with zipfile.ZipFile(path) as zf:
                    for nm in zf.namelist():
                        with zf.open(nm) as raw:
                            for blob in raw:
                                yield blob.decode("utf-8", "replace")
            except (OSError, zipfile.BadZipFile):
                continue
        else:
            with io.open(path, encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    yield line


def match_fingerprints(line):
    """一行日志命中哪些写主指纹——纯函数、零 I/O，供常驻门禁用合成行做正例。

    为什么必须能被单独调用：实盘窗里「今日 0 命中」有两种成因（事件没发生 / 探针根本
    认不出这行），只有把每条字面量都用合成行真打中一次，0 才可读作前者（#297 第三种形态）。
    """
    return {k for k, pat in LIVE_FINGERPRINTS.items() if pat in line}


def live_event_counts(today_iso, boot_iso):
    compact = today_iso.replace("-", "")
    sinks = []
    for pat in SINK_GLOBS:
        p = os.path.join(ROOT, pat.format(iso=today_iso, compact=compact))
        if os.path.exists(p) and os.path.getsize(p) > 0:
            sinks.append(p)
    counts = {k: {"all_day": 0, "since_boot": 0} for k in LIVE_FINGERPRINTS}
    counts["__positive_control__"] = {"all_day": 0, "since_boot": 0}
    reason_mix = collections.Counter()
    scanned = 0
    per_sink = {}
    for path in sinks:
        hit_here = 0
        with io.open(path, encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                scanned += 1
                hit_here += 1
                line = _strip_ansi(raw)
                stamp = line[:19]
                after_boot = bool(stamp) and stamp >= boot_iso
                for key in match_fingerprints(line):
                    counts[key]["all_day"] += 1
                    if after_boot:
                        counts[key]["since_boot"] += 1
                    m = re.search(r"reason=([^)\s][^)]*)\)", line)
                    if m:
                        reason_mix[m.group(1)] += 1
                if POSITIVE_CONTROL in line:
                    counts["__positive_control__"]["all_day"] += 1
                    if after_boot:
                        counts["__positive_control__"]["since_boot"] += 1
        per_sink[path] = hit_here
    ctrl = counts["__positive_control__"]["all_day"]
    # 历史正例：每条字面量在过去窗里的命中数。全为 0 ⇒ 该字面量不可达/词汇是我编的，
    # 今日 0 只能读作「探针不认」，不能读作「事件未发生」。
    hist = {k: 0 for k in LIVE_FINGERPRINTS}
    hist_lines = 0
    hist_files, hist_dates = _history_files(today_iso)
    for line in _iter_history_lines(today_iso):
        hist_lines += 1
        for key in match_fingerprints(line):
            hist[key] += 1
    unverifiable = [k for k in LIVE_FINGERPRINTS if hist[k] == 0 and k != "auto_tune_skip"]
    return {"sinks": sinks, "per_sink_lines": per_sink, "exists": bool(sinks),
            "size_bytes": sum(os.path.getsize(p) for p in sinks),
            "scanned": scanned, "boot_iso": boot_iso, "counts": counts,
            "positive_control_hits": ctrl, "reason_mix": dict(reason_mix),
            "history_lines_scanned": hist_lines, "history_control_hits": hist,
            "history_files": len(hist_files), "history_dates": hist_dates,
            "vocab_unverifiable": unverifiable,
            "scan_valid": ctrl > 0,
            "note": ("正例对照命中 ⇒ 0 命中可读作「事件未发生」" if ctrl > 0 else
                     "正例对照 0 命中 ⇒ 扫描器/文件本身不可信，全部 0 作废")}


def _boot_stamp(today_iso):
    """装载时刻：优先读 `docs/ops/_last_boot_fingerprint.txt` 之类产物，读不到就退回
    引擎自身在 boot 后 60 s 内必打的 P12 状态行时刻。判读时必须显式说明来源。"""
    for cand in ("docs/ops/_last_boot_fingerprint.txt", "data/last_boot.txt"):
        p = os.path.join(ROOT, cand)
        if os.path.exists(p):
            txt = io.open(p, encoding="utf-8-sig", errors="replace").read()
            m = re.search(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})", txt)
            if m and m.group(1)[:10] == today_iso:
                return m.group(1).replace(" ", "T"), cand
    log = os.path.join(ROOT, "data", "logs", f"system_{today_iso}.log")
    if os.path.exists(log):
        with io.open(log, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                if "P12: State loaded" in line:
                    return line[:19], "P12: State loaded（今日引擎首条状态装载行）"
    return f"{today_iso}T00:00:00", "兜底：当日 00:00:00（未定位到 boot 时刻，since_boot 不可用）"


# ── P3 生命周期审计写主归因 ────────────────────────────────────────
FIXTURE_PAUSE = "胜率极低 0.0% (50笔, 总PnL=-50.00)"
FIXTURE_EXIT = "累计亏损 -50.00 USDT, 胜率 0.0%, 50 笔交易 — 负期望策略永久退出"
AUDIT_JSONL = os.path.join(ROOT, "data", "strategy_manager", "audit.jsonl")


def attribution(today_iso):
    rows = []
    unparsed = skipped_non_json = 0
    for line in io.open(AUDIT_JSONL, encoding="utf-8-sig", errors="replace"):
        line = line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            skipped_non_json += 1
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            unparsed += 1
            continue
    den = {"rows_total": len(rows), "rows_unparsed": unparsed,
           "rows_not_json_object": skipped_non_json}
    todays = [r for r in rows if str(r.get("datetime", "")).startswith(today_iso)]
    matched = [r for r in todays
               if r.get("reason") in (FIXTURE_PAUSE, FIXTURE_EXIT)
               and r.get("strategy") == "trend"]
    # 签名没命中时，必须能看见「今日 trend 行实际长什么样」，否则 0 命中会被读成不存在
    trend_today_reasons = dict(collections.Counter(
        str(r.get("reason"))[:60] for r in todays if r.get("strategy") == "trend"))
    ids = [r.get("event_id") for r in rows]
    dups = {k: v for k, v in collections.Counter(ids).items() if v > 1}
    prev, breaks = None, 0
    for r in rows:
        if prev is not None and r.get("hash_prev") != prev:
            breaks += 1
        prev = r.get("hash_current")
    # 「链连续」≠「同一写主」：`load_from_file()`(:140-161) 让每个新进程从磁盘末条续接
    # counter 与 prev_hash，所以跨进程追加照样严丝合缝 ⇒ 哈希链只证**连续性**，不证**身份**。
    # 今日若既有实盘进程的行、又有无配对日志的行，而链仍 0 断裂，就正面证明
    # 「防篡改校验 valid」不能用作「只有一个写主」的证据（#282 设计的前提判据）。
    todays_sorted = sorted(todays, key=lambda r: str(r.get("datetime")))
    today_breaks = sum(
        1 for a, b in zip(todays_sorted, todays_sorted[1:])
        if b.get("hash_prev") != a.get("hash_current"))
    identity_fields = sorted({k for r in rows[-40:] for k in r})
    logs = _log_evidence(today_iso)
    audit_ts = sorted({ts for f in logs["files"] for ts in f.get("audit_line_ts") or []})
    paired = [t for t in audit_ts if t in {str(r.get("datetime"))[:19] for r in matched}]
    return {
        "denominators": den,
        "today_rows": len(todays),
        "today_by_event": dict(collections.Counter(r.get("event_type") for r in todays)),
        "fixture_signed_rows": len(matched),
        "fixture_signed_timestamps": sorted(str(r.get("datetime"))[:19] for r in matched),
        "non_fixture_today_rows": [
            (str(r.get("datetime"))[:19], r.get("event_type"), r.get("strategy"))
            for r in todays if r not in matched][:8],
        "duplicate_event_ids": len(dups),
        "hash_chain_breaks": breaks,
        "today_chain_breaks": today_breaks,
        "row_fields": identity_fields,
        "row_has_pid": "pid" in identity_fields,
        "trend_today_reasons": trend_today_reasons,
        "live_audit_line_ts_today": audit_ts,
        "fixture_rows_with_paired_live_log_line": len(paired),
        "logs": logs,
        "conclusion": "",
    }


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(line: str) -> str:
    """`logs/main_stderr_*` 每行带 loguru 颜色码，前缀其实是 ESC 而不是日期。
    不剥码就判「今日 0 行」⇒ 反证会被解析器格式误读成证据（#289 第 1 项同形）。"""
    return _ANSI_RE.sub("", line)


def _log_evidence(today_iso):
    """配对行判据：`strategy_audit.py:84` 每次落盘必打一条 `AUDIT [event] strategy=… reason=…`，
    写主一定留痕。候选必须**枚举实存**（#245 的「不存在的文件名 ⇒ 0 命中＝假干净」）。"""
    import glob as _glob
    compact = today_iso.replace("-", "")
    cand = sorted(set(
        [os.path.join(ROOT, "data", "logs", f"system_{today_iso}.log")]
        + _glob.glob(os.path.join(ROOT, "logs", f"*{today_iso}*.log"))
        + _glob.glob(os.path.join(ROOT, "logs", f"*{compact}*.log"))
        + _glob.glob(os.path.join(ROOT, "data", "logs", f"*{today_iso}*.log"))))
    out = []
    for path in cand:
        ev = file_evidence(path)
        if not ev.get("exists"):
            out.append({"path": path, "exists": False, "lines_scanned": 0,
                        "audit_info_lines": None})
            continue
        first = last = None
        pairs = today_prefixed = scanned = 0
        audit_ts = []
        with io.open(path, encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                scanned += 1
                line = _strip_ansi(raw)
                if first is None:
                    ts = parse_ts(line[:32])
                    if ts:
                        first = ts.isoformat(sep=" ", timespec="seconds")
                if line.startswith(today_iso):
                    today_prefixed += 1
                    if "AUDIT [" in line:
                        pairs += 1
                        last = line[:19]
                        audit_ts.append(line[:19])
        out.append({"path": path, "exists": True, "size_bytes": ev["size_bytes"],
                    "lines_scanned": scanned, "first_parsed_ts": first,
                    "today_lines": today_prefixed, "audit_info_lines": pairs,
                    "audit_line_ts": audit_ts[:40],
                    "last_audit_line_ts": (last or "")[:19]})
    # 自证：一个候选都没扫到行 ⇒ 「实盘日志里没有配对行」这条反证不成立
    scanned_any = sum(o.get("lines_scanned") or 0 for o in out)
    return {"files": out, "candidates": len(cand), "lines_scanned": scanned_any,
            "refutation_valid": scanned_any > 0,
            "note": "扫描 0 行时，反证（无配对行⇒非实盘进程所写）一律作废（#245/#289）"}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    today = time.strftime("%Y-%m-%d")
    print(f"# 第 73 轮 写点普查（只读） {time.strftime('%Y-%m-%d %H:%M:%S')}")
    sp = self_proof()
    print(f"\n[P1-self-proof] 正例命中类别 {sp['positive_categories']}/{sp['required']}，"
          f"正例行数 {sp['positive_hits']}（活对象 {sp['live_positive_hits']} 行）；"
          f"反例误报 {len(sp['negative_false_positives'])} 类 "
          f"{sp['negative_false_positives']}；归因词命中 {sp['attribution_notes']} "
          f"(缺 {sp['missing_notes']})；接收者分档 {sp['receiver_classes']} "
          f"(缺 {sp['missing_receivers']})；扫描器结论有效 = {sp['valid']}")
    print(f"[P1-self-proof] config.yaml 合取谓词：正例函数 {sp['cfg_positive_functions']}，"
          f"反例误判 {sp['cfg_negative_functions']}，"
          f"CWD 相对标记 {sp['cfg_rel_flagged']} / 绝对标记 {sp['cfg_abs_flagged']} "
          f"⇒ 谓词有效 = {sp['cfg_predicate_ok']}")
    if sp["missed"]:
        print(f"  VOID 未命中类别: {sp['missed']}")
    if sp["missing_receivers"]:
        print(f"  VOID 未被正例触发的接收者分档: {sp['missing_receivers']}")
    if not sp["cfg_predicate_ok"]:
        print("  VOID config.yaml 写主谓词未通过三向验证 ⇒ #282 的分子不得引用")
    if not sp["valid"]:
        print("  ⇒ 本探针分类器不可信，以下计数一律不得引用（#303）")
    hits, den = classify()
    print(f"\n[P1-denominators] files={den['files']} lines={den['lines']:,} "
          f"ast_nodes={den['nodes']:,} parse_errors={len(den['parse_errors'])}"
          f"{' → ' + '; '.join(den['parse_errors'][:5]) if den['parse_errors'] else ''}")
    print(f"  带 BOM 的生产文件={len(den['bom_files'])} {den['bom_files']}"
          f"；读失败={len(den['read_errors'])} {den['read_errors'][:3]}"
          f"（BOM 文件在本探针已按 utf-8-sig 计入；任何按 utf-8 读的生产门禁会整份漏掉它们）")
    by = collections.Counter(h["category"] for h in hits)
    print(f"[P1-hits] 合计 {len(hits)} 条，按类别：")
    for cat, n in by.most_common():
        print(f"  {cat:32s} {n}")
    for cat in ("strategies_direct_write", "strategies_update_call",
                "dynamic_allocations_write"):
        rows = [x for x in hits if x["category"] == cat]
        live = [x for x in rows if not str(x["note"]).startswith("excluded:")]
        drop = [x for x in rows if str(x["note"]).startswith("excluded:")]
        rc_by = collections.Counter(str(x["note"]).split(":", 1)[1] for x in drop)
        print(f"\n[P1:{cat}] 命中 {len(rows)} 条 ⇒ **活对象写点 {len(live)} 条**、"
              f"排除 {len(drop)} 条 {dict(rc_by)}")
        for h in live:
            print(f"  {h['note']:10s} {h['recv']:34s} {h['file']}:{h['line']} "
                  f"in {h['owner_class']}.{h['enclosing']}")
        for h in drop:
            print(f"  {h['note']:22s} {h['recv']:34s} {h['file']}:{h['line']} "
                  f"in {h['owner_class']}.{h['enclosing']}")
    print("\n[P1:hot_reload_config_call] 调用点与参数完备性：")
    for h in [x for x in hits if x["category"] == "hot_reload_config_call"]:
        print(f"  {h['note']:26s} {h['file']}:{h['line']} in {h['enclosing']}")
    print("\n[P1:state_persist_call] 逐类归并（条数多，按文件计数）：")
    sp_by_file = collections.Counter(
        h["file"] for h in hits if h["category"] == "state_persist_call")
    print(f"  {len(sp_by_file)} 个文件、{sum(sp_by_file.values())} 个调用点")
    for cat in ("config_yaml_persist_call", "lifecycle_audit_singleton",
                "file_write_in_data", "tuning_ledger_booking_call",
                "rollback_config_call", "setattr_on_instance"):
        rows = [h for h in hits if h["category"] == cat]
        print(f"\n[P1:{cat}] {len(rows)} 条：")
        for h in rows:
            print(f"  {h['note'][:30]:30s} {h['file']}:{h['line']} in {h['enclosing']}")
    # #282 的分子：几个**独立**的 config.yaml 写主（谓词三向自证见 [P1-self-proof]）
    cfg_rows = [h for h in hits if h["category"] == "config_yaml_writer"]
    print(f"\n[P1:config_yaml_writer] {len(cfg_rows)} 个函数体同时具备"
          f"「config.yaml 字面量 + 落盘调用」⇒ 独立写主候选：")
    for h in cfg_rows:
        print(f"  {h['note']:56s} {h['file']}:{h['line']} in {h['owner_class']}.{h['enclosing']}")

    print("\n[B1 路径权威化 + 原子门普查]")
    _off, _bden = config_path_census()
    print(f"  config 路径量：扫描 files={_bden['files_scanned']} 路径量={_bden['path_sites']} "
          f"权威定位={_bden['authority_sites']} 散文（非路径量）={_bden['prose_sites']} "
          f"登记理由={_bden['allowed_files']}")
    print(f"  未走权威定位的残留 offenders={_bden['offenders']}"
          + (f" ⇒ {sorted({h['file'] for h in _off})}" if _off else "（0＝B1 已收口）"))
    _asp = atomic_self_proof()
    _asp_valid = (_asp["fixture_files"] == 3
                  and _asp["positive_hits"] == _asp["positive_expected"] > 0
                  and not _asp["negative_false_positives"]
                  and not _asp["prose_counted_as_path"])
    print(f"  谓词自证：夹具文件={_asp['fixture_files']} 正例命中={_asp['positive_hits']}"
          f"/期望 {_asp['positive_expected']} 反例误报={_asp['negative_false_positives']} "
          f"散文被当路径量={_asp['prose_counted_as_path']} ⇒ 有效={_asp_valid}")
    _aw = sorted(atomic_config_writers())
    print(f"  原子门写主闭合集 {len(_aw)} 个（合取：同函数体内既有权威定位又有原子落盘）：")
    for rel, fn in _aw:
        print(f"    {rel}::{fn}")

    print("\n[P2 写入者存活]")
    for k, v in writer_liveness().items():
        print(f"  {k}: {v}")

    print("\n[P4 第二写门的实盘事件计数]")
    boot_iso, boot_src = _boot_stamp(today)
    lv = live_event_counts(today, boot_iso)
    print(f"  boot 判据来源={boot_src} ⇒ since_boot 窗起点 {boot_iso}")
    print(f"  sink 枚举（实存才列，#245）={lv.get('per_sink_lines')}")
    print(f"  扫描 {lv.get('scanned', 0)} 行；正例对照「{POSITIVE_CONTROL}」命中 "
          f"{lv.get('positive_control_hits', 0)} 条 ⇒ 扫描有效 = {lv.get('scan_valid')}")
    for k, v in (lv.get("counts") or {}).items():
        hist = (lv.get("history_control_hits") or {}).get(k, "-")
        amb = AMBIGUOUS_LITERALS.get(k)
        print(f"  {k:32s} all_day={v['all_day']:5d} since_boot={v['since_boot']:5d} 历史正例={hist}"
              + (f"\n{'':6s}⚠ 歧义（该计数不可归给单一路径）：{amb}" if amb else ""))
    print(f"  历史窗扫描 {lv.get('history_lines_scanned', 0)} 行、"
          f"{lv.get('history_files', 0)} 个文件、覆盖日期 {lv.get('history_dates')}"
          f"（含轮转 zip，#238）⇒ 「历史 0 正例」只能读作「保留窗内未见」")
    if lv.get("vocab_unverifiable"):
        print(f"  ⚠ 历史 0 正例的字面量（不可证伪，今日 0 不得读作未发生）: {lv['vocab_unverifiable']}")
    print(f"  reason 分布={lv.get('reason_mix')}")
    if not lv.get("scan_valid"):
        print("  ⇒ 正例对照未命中：以上 0 一律作废，不得读成「事件没发生」（#297 同形）")
    cfgw = {k: v for k, v in (lv.get("counts") or {}).items() if k.startswith("cfgw_")}
    print(f"\n[P5 五个 config.yaml 写主的实盘回执行（同一批 sink，{lv.get('scanned', 0)} 行）]")
    for k, v in cfgw.items():
        hist = (lv.get("history_control_hits") or {}).get(k, "-")
        amb = AMBIGUOUS_LITERALS.get(k)
        print(f"  {k:32s} all_day={v['all_day']:5d} since_boot={v['since_boot']:5d} "
              f"历史正例={hist}{'  ⚠歧义: ' + amb if amb else ''}")
    print("  写主归属前提：`dashboard_api.py` 进程在跑，但 `dashboard_api.py` 里没有 "
          "`logger.add` ⇒ 看板侧行落在哪个 sink 未证；"
          "看板两个写主的 0 只能读作「本窗未见」，不能读作「未发生」（#297 第三形态）")

    print("\n[P3 生命周期审计写主归因]")
    at = attribution(today)
    print(f"  denominators={at['denominators']}")
    print(f"  today_rows={at['today_rows']} by_event={at['today_by_event']}")
    print(f"  fixture_signed_rows={at['fixture_signed_rows']} @{at['fixture_signed_timestamps']}")
    print(f"  今日 trend 行的 reason 分布（签名 0 命中时靠这行判断是不是猜错签名）= "
          f"{at['trend_today_reasons']}")
    print(f"  非签名的今日行 = {at['non_fixture_today_rows']}")
    print(f"  全量历史：duplicate_event_id={at['duplicate_event_ids']} 行、"
          f"哈希链断裂={at['hash_chain_breaks']} 处（并发追加才会断链，顺序重启会无缝续链）")
    print(f"  今日行自身链续接断裂={at['today_chain_breaks']} 处；行内进程身份字段='pid' "
          f"存在={at['row_has_pid']}；行字段集={at['row_fields']}")
    print(f"  ⇒ 链连续 + 无身份字段 ⇒「verify() valid」只能证连续，不能证只有一个写主（#282 前提）")
    logs = at["logs"]
    print(f"  实盘日志候选={logs['candidates']} 个、扫描={logs['lines_scanned']} 行 ⇒ "
          f"反证有效={logs['refutation_valid']}")
    for lg in logs["files"]:
        print(f"    {os.path.relpath(lg['path'], ROOT).replace(chr(92), '/')} "
              f"exists={lg['exists']} scanned={lg.get('lines_scanned')} "
              f"today={lg.get('today_lines')} AUDIT={lg.get('audit_info_lines')} "
              f"ts={lg.get('audit_line_ts')}")
    print(f"  签名行中有实盘配对日志行的={at['fixture_rows_with_paired_live_log_line']} 条")
    two_sided = (at["fixture_signed_rows"] >= 2 and logs["refutation_valid"]
                 and at["fixture_rows_with_paired_live_log_line"] == 0)
    print(f"  结论：{'测试会话写入（内容签名命中 + 实盘日志无配对行，两路同时成立）' if two_sided else '不可归因（任一 predicates 未成立）'}")
    print("\n[口径声明] 作用域=complexity_freeze.collect_production_files()（#262 同一分母）；"
          "本探针只读，未写任何 data/ 文件；tests/ 与 scripts/ 不在生产口径内，故不计。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
