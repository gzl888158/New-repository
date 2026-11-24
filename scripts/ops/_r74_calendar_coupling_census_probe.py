# -*- coding: utf-8 -*-
"""第74轮 #311 普查（只读）：tests/unit 全域「写死日历时间 × 驱动路由」耦合面。

常驻门禁＝`tests/unit/test_r74_calendar_coupling_gate_311.py`，它 import 本文件的
`analyse()` 作为唯一实现（两处各写一份判据必然漂移，#283 同族）。

机制（第 73 轮 14:19 全量回归的首跑红＝同族实证）：看板路由把窗/年龄对齐到挂钟
（`core/arbiter_audit.py:138`、`core/adaptive_audit.py:777` 都是 `moment = now or datetime.now()`），
而 `dashboard/regime_arbiter_routes.py:121`、`dashboard/adaptive_audit_routes.py:121` 两个
只读口调用时都**不传** `now=`。于是夹具里写死的日历时间戳只有在「那一刻起 window/stale
阈值之内」才为绿，跨过去就必红——或者更糟：结论静默翻转（`docs/ops/_r74_route_clock_proof.txt`）。

判据（三条都自带分母，#303/#309）：
1. 分母：扫描文件数、解析失败数、真正驱动路由的 test 函数数。
2. 正例自证：合成样本必须命中且仅命中预期正例，负例不得命中——**挂钟派生的
   `os.utime` 是关键反例**（那正是 #311 的修法形状，判红＝把修复本身判成缺陷）。
3. 命中＝某 test 函数驱动路由（`client.get("/…")`，含经由同文件 helper 的一跳），
   且其同文件调用闭包（≤2 跳）或函数体内把时间锚点**钉到固定瞬间**：
   写死日历 `datetime(2026,…)`/`date(2026,…)`、引用模块级日历常量，
   或 `os.utime(path, (<字面 epoch>, …))`。
   「钉到固定瞬间」而不是「出现 os.utime」——`_state(..., anchor=_now())` 里
   `os.utime(p, (anchor.timestamp(), …))` 的年龄恒等于 age_seconds，与挂钟同速。
   口径收窄已量化披露：全域旧的字面判据与新判据命中数同为 3（都来自 test_258），
   修复后新判据 0 命中——见 `[SCOPE]` 行。
"""
import ast
import glob
import os
import sys

ROUTE_METHODS = {"get", "post", "put", "delete", "patch"}
TIME_FUNCS = {"datetime", "date"}
MAX_HOPS = 2

SYNTHETIC = '''
import os
from datetime import datetime
NOW = datetime(2026, 1, 2, 3, 4, 5)

def _now():
    return datetime.now()

def _state(tmp_path):
    p = tmp_path / "s.json"
    os.utime(p, (NOW.timestamp(), NOW.timestamp()))
    return str(p)

def _state_fresh(tmp_path):
    a = _now()
    p = tmp_path / "f.json"
    os.utime(p, (a.timestamp(), a.timestamp() - 5))   # 挂钟相对＝#311 的修法，不得判红
    return str(p)

def _boot(tmp_path):
    _state(tmp_path)
    return app.test_client()

def _boot_fresh(tmp_path):
    _state_fresh(tmp_path)
    return app.test_client()

def test_synth_pinned_mtime(tmp_path):
    path = _state(tmp_path)          # 一跳：夹具把 mtime 钉到日历常量 ⇒ 正例
    client = app.test_client()
    assert client.get("/api/x/audit").status_code == 200
    assert path

def test_synth_second_hop(tmp_path):
    client = _boot(tmp_path)         # 两跳：经由 helper ⇒ 也算正例
    assert client.get("/api/x/audit").status_code == 200

def test_synth_module_const(tmp_path):
    client = app.test_client()
    assert client.get("/api/x/audit").status_code == 200
    assert NOW                       # 直接引用模块级日历常量 ⇒ 正例

def test_synth_epoch_literal(tmp_path):
    p = tmp_path / "e.json"
    os.utime(p, (1764000000.0, 1764000000.0))   # 字面 epoch＝写死瞬间 ⇒ 正例
    client = app.test_client()
    assert client.get("/api/x/audit").status_code == 200

def test_synth_inline_calendar(tmp_path):
    moment = datetime(2026, 11, 24, 12, 0, 0)   # 第 73 轮红案原形：内联日历锚点 ⇒ 正例
    client = app.test_client()
    assert client.get("/api/x/audit", params={"moment": moment.isoformat()}).status_code == 200

def test_synth_wallclock_utime(tmp_path):
    client = _boot_fresh(tmp_path)   # 关键反例：mtime 由挂钟派生 ⇒ 负例
    assert client.get("/api/x/audit").status_code == 200
    assert _state_fresh(tmp_path)

def test_synth_clean(tmp_path):
    client = app.test_client()
    assert client.get("/api/x/audit").status_code == 200

def test_synth_clock_relative():
    assert datetime.now().year > 2000    # 挂钟派生 ⇒ 负例
'''

SELF_PROOF_EXPECT = [
    "test_synth_epoch_literal",
    "test_synth_inline_calendar",
    "test_synth_module_const",
    "test_synth_pinned_mtime",
    "test_synth_second_hop",
]


def _callee_names(node):
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            name = getattr(n.func, "id", None) or getattr(n.func, "attr", None)
            if name:
                out.add(name)
    return out


def _fixed_calendar_calls(node):
    hits = []
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        base = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        if base in TIME_FUNCS and n.args:
            if all(isinstance(a, ast.Constant) and isinstance(a.value, int) for a in n.args[:3]):
                hits.append(n.lineno)
    return hits


def _drives_route(fn):
    """本函数或同文件一跳 helper 里对 `client.<verb>("/…")` 的调用行号。"""
    hits = []
    for n in ast.walk(fn):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if not (isinstance(f, ast.Attribute) and f.attr in ROUTE_METHODS):
            continue
        nm = getattr(f.value, "id", "") or getattr(f.value, "attr", "")
        first = n.args[0] if n.args else None
        path_like = (
            isinstance(first, ast.Constant) and isinstance(first.value, str)
            and first.value.startswith("/")
        )
        if path_like or nm.endswith("client"):
            hits.append(n.lineno)
    return hits


def _utime_epoch_literal(fn):
    """`os.utime(p, (1764000000, …))` 把年龄钉到字面 epoch＝与写死日历同形。

    传变量/表达式（如 `anchor.timestamp()`）不算命中：那是挂钟相对，正是 #311 的修法形状，
    把它判红等于把修复本身判成缺陷（本轮首版就犯了这个错，靠 test_258 修复后仍红才发现）。
    """
    for n in ast.walk(fn):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "utime"):
            continue
        for arg in n.args[1:2]:
            elems = arg.elts if isinstance(arg, (ast.Tuple, ast.List)) else [arg]
            if any(isinstance(e, ast.Constant) and isinstance(e.value, (int, float)) for e in elems):
                return True
    return False


def analyse(src, utime_any=False):
    """返回 (路由驱动 test 数, 时钟钉死定义数, 命中 [(test 名, 路由行, 钉死源)])。

    `utime_any=True` 复刻本轮首版的粗判据（出现 `os.utime` 即算钉死），只用于
    `[SCOPE]` 行的口径收窄披露，不参与门禁判定。
    """
    tree = ast.parse(src)
    funcs = {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    mod_const = {}
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and _fixed_calendar_calls(n.value):
                    mod_const[t.id] = n.lineno

    pinned = dict(mod_const)
    for name, fn in funcs.items():
        coarse = any(
            isinstance(x, ast.Attribute) and x.attr == "utime" for x in ast.walk(fn)
        ) if utime_any else _utime_epoch_literal(fn)
        if _fixed_calendar_calls(fn) or (_names_read(fn) & set(mod_const)) or coarse:
            pinned.setdefault(name, fn.lineno)

    def closure(name, depth=0, seen=None):
        seen = seen or set()
        if depth > MAX_HOPS or name in seen or name not in funcs:
            return set()
        seen.add(name)
        out = set()
        for cn in _callee_names(funcs[name]):
            if cn in pinned:
                out.add(cn)
            out |= closure(cn, depth + 1, seen)
        return out

    drivers = 0
    offenders = []
    for name, fn in funcs.items():
        if not name.startswith("test"):
            continue
        routes = list(_drives_route(fn))
        for cn in _callee_names(fn):
            if cn in funcs:
                routes += _drives_route(funcs[cn])
        if not routes:
            continue
        drivers += 1
        bad = closure(name)
        if name in pinned:
            # 用例自己就把锚点钉死（内联 `datetime(2026,…)`／字面 epoch）＝第 73 轮那个
            # 只在 12:00–13:00 为绿的红案的原始形状，必须命中，不能只抓经由 helper 的。
            bad.add(name)
        bad |= {k for k in _names_read(fn) if k in mod_const}
        if bad:
            offenders.append((name, sorted(set(routes))[:3], sorted(bad)))
    return drivers, len(pinned), offenders


def _names_read(fn):
    return {
        n.id
        for n in ast.walk(fn)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }


def scan(pattern="tests/unit/*.py", utime_any=False):
    """返回 (文件数, 解析失败数, 路由驱动 test 数, 命中 [(文件, test, 路由行, 钉死源)])。"""
    files = sorted(glob.glob(pattern))
    total_drivers = 0
    parse_fail = 0
    hits = []
    for path in files:
        try:
            with open(path, encoding="utf-8-sig", errors="replace") as fh:
                src = fh.read()
        except OSError:
            parse_fail += 1
            continue
        try:
            drivers, _pinned, offenders = analyse(src, utime_any=utime_any)
        except SyntaxError:
            parse_fail += 1
            continue
        total_drivers += drivers
        hits.extend((path,) + o for o in offenders)
    return len(files), parse_fail, total_drivers, hits


def self_proof():
    """谓词必须自证：正例必命中、负例必不命中（#303「判据必须带自己的分母」）。"""
    names = _offender_names(SYNTHETIC)
    coupled_ok = coupled_collector_calls(COUPLED_SYNTHETIC, COUPLED_SYNTHETIC_NAMES) == COUPLED_SYNTHETIC_EXPECT
    return names, (sorted(names) == sorted(SELF_PROOF_EXPECT) and coupled_ok)


def _offender_names(src):
    return [o[0] for o in analyse(src)[2]]


# 生产侧谓词：只读口模块内对「挂钟聚合器」省略 now= 的调用。
# 必须整体 ast.walk 而不是按函数体下钻——路由处理函数嵌在 `register_routes` 里、
# 调用又嵌在 `try:` 里，自己写的递归下钻会漏掉 Try/If/For 分支而静默返回空（本轮实测踩到）。
COUPLED_SYNTHETIC_NAMES = {"collect_demo_audit"}
COUPLED_SYNTHETIC = '''
def register_routes(app):
    @app.route('/api/demo/audit', methods=['GET'])
    def get_demo_audit():
        try:
            a = collect_demo_audit(path=p)          # 正例：省略 now= ⇒ 挂钟对齐
            b = collect_demo_audit(path=p, now=None)  # 反例：显式 now=（哪怕是 None）
            c = other(p)
            return a, b, c
        except Exception:
            return collect_demo_audit(p)            # 正例：兜底分支里的调用同样算
'''
COUPLED_SYNTHETIC_EXPECT = {("collect_demo_audit", 6), ("collect_demo_audit", 11)}


def coupled_collector_calls(src, collectors):
    """返回该模块内所有对 `collectors` 省略 `now=` 的 (聚合器名, 行号)。"""
    hits = set()
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name in collectors and not any(kw.arg == "now" for kw in node.keywords):
            hits.add((name, node.lineno))
    return hits


def coupled_routes(repo_root, collectors, pattern="dashboard/*_routes.py"):
    """全域扫描：哪些生产只读模块把窗/年龄交给了挂钟。返回 {(文件, 聚合器)}。"""
    out = set()
    files = sorted(
        os.path.relpath(p, repo_root).replace(os.sep, "/")
        for p in glob.glob(os.path.join(repo_root, pattern))
    )
    if not files:
        raise RuntimeError(f"扫描面为空：{pattern} —— 判据不可信，宁可报错不可静默")
    for rel in files:
        with open(os.path.join(repo_root, rel), encoding="utf-8-sig", errors="replace") as fh:
            src = fh.read()
        for name, _lineno in coupled_collector_calls(src, collectors):
            out.add((rel, name))
    return out, len(files)



def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    names, ok = self_proof()
    coupled_hits = coupled_collector_calls(COUPLED_SYNTHETIC, COUPLED_SYNTHETIC_NAMES)
    print("[SELF-PROOF] 路由侧谓词：正负例通过=%s（合成命中=%s 期望=%s）"
          % (coupled_hits == COUPLED_SYNTHETIC_EXPECT, sorted(coupled_hits),
             sorted(COUPLED_SYNTHETIC_EXPECT)))
    print("[SELF-PROOF] 用例侧谓词：合成命中=%s 期望=%s 通过=%s" % (names, SELF_PROOF_EXPECT, ok))
    n_files, parse_fail, drivers, hits = scan()
    print("[DENOMINATOR] files=%d parse_fail=%d 路由驱动 test 函数=%d 命中 test 函数=%d 命中文件=%d"
          % (n_files, parse_fail, drivers, len(hits), len({h[0] for h in hits})))
    for path, test, routes, pinned in hits:
        print("[HIT] %s :: %s route_lines=%s clock_pinned=%s"
              % (os.path.relpath(path, "."), test, routes, pinned))
    _f2, _p2, _d2, hits_coarse = scan(utime_any=True)
    print("[SCOPE] 判据收窄披露：字面判据（出现 os.utime 即算）命中=%d → 机理判据（钉到固定瞬间才算）命中=%d"
          % (len(hits_coarse), len(hits)))
    if hits_coarse and not hits:
        print("[SCOPE] 收窄后无命中：逐条核对 = %s" % sorted({h[1] for h in hits_coarse}))
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    collectors = {name for (_f, name) in (
        ("dashboard/adaptive_audit_routes.py", "collect_adaptive_audit"),
        ("dashboard/regime_arbiter_routes.py", "collect_arbiter_audit"),
    )}
    coupled, n_route_files = coupled_routes(root, collectors)
    print("[PRODUCTION] dashboard 只读模块=%d 省略 now= 的挂钟接线点=%s"
          % (n_route_files, sorted(coupled)))
    if not ok or coupled_hits != COUPLED_SYNTHETIC_EXPECT:
        print("[FAIL] 谓词未通过正负例自证 ⇒ 本次 0 命中不可信")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
