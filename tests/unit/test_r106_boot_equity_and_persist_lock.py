"""r106：boot 权益取数全量离开循环（#477）＋审计链第二个写者卸载（#479）＋写者串行化（#481）。

预取证原件＝`docs/ops/_r106_pre_evidence.txt`；#477/#479 的实盘正证见
`docs/ops/_r105_load_and_window.txt` §三／§三-c；#481 的危害复现见
`docs/ops/_r106_persist_race_probe.py.txt`（载荷分歧 1 条 ⇒ 坏文件 8/12）。

三项各自的形状与边界（**不许越界**）：

- **#477**（`orchestration/scheduler/_config_builder.py:344`／`:792`）：两处 boot 权益取数
  坐在**同步** `_init_risk_controls`／`_init_risk_gate_and_positions` 里，由同步构造器
  `TradingScheduler.__init__` 在 async `main()` 中调用 ⇒ `blocking_rest_transitive` 的
  「async→同步 helper→REST」链路跨不过同步构造器，两把旧尺同时隐身。
  修法＝候选 A：`main()` 里再 `to_thread` 预取两次并注入，**REST 次数仍 3、三份快照仍独立、
  赋值顺序不变**。候选 B（三处共享一份快照）会改 ProfitOptimizer/RiskGate 的权益基准
  ⇒ **资金面，须签字**，本文件用 AST 钉死「三个注入值必须是三个不同变量」禁止它悄悄发生。
  未注入（`None`）的入口保持原就地取数路径；`{}` 哨兵＝预取过但失败 ⇒ **不就地重取**
  （#464／#471 同一纪律）。
- **#479**（`orchestration/scheduler/_decision_loops.py:717`）：`persist_audit_chain` 全仓
  三个调用点，r105 只卸载了 `:1088`。`:717` 每 300 s 在循环上写 5.5 MB（单线程实测 0.25 s），
  且**成功时无任何日志行**。修法＝`to_thread` ＋补一条与 `:1091` 同形的 debug（纯举证）。
  `:387`（shutdown）属 #480 已证的死站点，本轮不动。
- **#481**（`decision/intelligent_decision_engine.py:1320/1337`）：`open('w')+json.dump`
  **无锁**，而 r105 把 [1] 挪进工作线程后就有了「循环线程＋工作线程」两个可能的写者。
  本轮再卸载 [2] ⇒ 两个写者真并行。**必须先串行化再卸载**，否则是在扩大已存在的危害。
  盘上至今没坏是因为审计链自 11-27T15:23:13 起静止（L0 武装 ⇒ 无新决策 ⇒ 两份载荷恒等
  ⇒ 探针模式 A 的假安全）；链一旦恢复 append，模式 B 的 66.7% 坏文件率立刻可达。
  修法＝`threading.Lock` 包住 persist 全体（纯收紧：快照/路径/写法/cap/节拍全不变）。

门禁自身可证伪：AST 谓词沿用 `test_r97_blocking_reads_off_loop.py` 的站点表（本轮 +1 行 #479）；
行为用例用「记录 REST 调用次数／记录并发写者数」的桩，改前必红。
"""
from __future__ import annotations

import ast
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8-sig")


def _fn(tree: ast.Module, name: str, async_: bool = False):
    kind = ast.AsyncFunctionDef if async_ else ast.FunctionDef
    for node in ast.walk(tree):
        if isinstance(node, kind) and node.name == name:
            return node
    raise AssertionError(f"找不到函数 {name}")


# --------------------------------------------------------------------------
# #477：三次独立预取 + 注入，且不得共享快照
# --------------------------------------------------------------------------
def test_477_main_prefetches_three_snapshots_before_construct():
    tree = ast.parse(_src("main.py"))
    fn = _fn(tree, "main", async_=True)
    prefetch, construct = [], None
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "to_thread" and node.args:
            a0 = node.args[0]
            if isinstance(a0, ast.Name) and a0.id == "fetch_boot_account_info_blocking":
                prefetch.append(node.lineno)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "TradingScheduler":
            construct = node.lineno
    assert len(prefetch) == 3, \
        f"boot 权益必须预取三次（#471 一次 + #477 两次），实测 {len(prefetch)}"
    assert construct is not None
    assert max(prefetch) < construct, "三次预取都必须在构造之前（顺序即资金基准）"


def test_477_three_injections_are_distinct_variables():
    """禁止候选 B 悄悄发生：三个注入值必须是三个不同变量（共享快照＝资金面，须签字）。"""
    tree = ast.parse(_src("main.py"))
    fn = _fn(tree, "main", async_=True)
    call = next(n for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "TradingScheduler")
    kw = {k.arg: k.value for k in call.keywords}
    for name in ("boot_account_info", "risk_controls_account_info", "risk_gate_account_info"):
        assert name in kw, f"TradingScheduler 必须接收 {name}（#477）"
    ids = []
    for name in ("boot_account_info", "risk_controls_account_info", "risk_gate_account_info"):
        v = kw[name]
        # 允许 `x or {}` 哨兵包装，但底层必须是各自独立的 Name
        base = v.values[0] if isinstance(v, ast.BoolOp) else v
        assert isinstance(base, ast.Name), f"{name} 必须是独立变量，实测 {ast.dump(base)[:80]}"
        ids.append(base.id)
    assert len(set(ids)) == 3, f"三份快照不得共享同一个变量（候选 B 须签字）：{ids}"


def test_477_scheduler_init_accepts_and_forwards_both():
    tree = ast.parse(_src("orchestration/scheduler/_scheduler.py"))
    init = _fn(tree, "__init__")
    args = [a.arg for a in init.args.args]
    for name in ("risk_controls_account_info", "risk_gate_account_info"):
        assert name in args, f"TradingScheduler.__init__ 必须能接收 {name}（#477）"
    src = ast.get_source_segment(_src("orchestration/scheduler/_scheduler.py"), init)
    assert "_init_risk_controls(risk_controls_account_info" in src.replace("\n", " ") \
        or "account_info=risk_controls_account_info" in src, \
        "_init_risk_controls 必须收到注入值（#477）"
    assert "account_info=risk_gate_account_info" in src, \
        "_init_risk_gate_and_positions 必须收到注入值（#477）"


def test_477_capital_assignment_order_unchanged():
    """资金基准顺序：total_capital → ProfitOptimizer → RiskGate，不得因卸载而重排。"""
    tree = ast.parse(_src("orchestration/scheduler/_scheduler.py"))
    init = _fn(tree, "__init__")
    order = {}
    for node in ast.walk(init):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("_init_accounting_and_alerting", "_init_risk_controls",
                                       "_init_risk_gate_and_positions"):
            order.setdefault(node.func.attr, node.lineno)
    assert len(order) == 3, f"三个装配阶段都必须还在：{order}"
    assert order["_init_accounting_and_alerting"] < order["_init_risk_controls"] \
        < order["_init_risk_gate_and_positions"], f"资金基准顺序被重排：{order}"


@pytest.mark.parametrize("site", ["_init_risk_controls", "_init_risk_gate_and_positions"])
def test_477_init_delegates_to_resolver_and_has_no_inline_fetch(site):
    """两个装配方法都必须把「注入 or 就地取数」交给统一 resolver，自己不再直接发 REST。

    未注入入口（live/runner、scripts/*）的原路径由 resolver 承担（另有行为用例钉）。
    """
    rel = "orchestration/scheduler/_config_builder.py"
    tree = ast.parse(_src(rel))
    fn = _fn(tree, site)
    assert "account_info" in [a.arg for a in fn.args.args], f"{site} 必须能接收注入值（#477）"
    resolvers = [n for n in ast.walk(fn)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id == "resolve_boot_account_info"]
    assert resolvers, f"{site} 必须走统一 resolver（#477：哨兵纪律只允许有一处实现）"
    a0 = resolvers[0].args[0] if resolvers[0].args else None
    assert isinstance(a0, ast.Name) and a0.id == "account_info", \
        f"{site} 必须把注入参数原样交给 resolver"
    inline = [n for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "get_account_info"]
    assert not inline, \
        f"{site} 里还有 {len(inline)} 处就地 get_account_info（注入后不得再发 REST，#477）"


def test_477_resolve_helper_no_refetch_on_injected():
    from orchestration.scheduler._boot_equity import resolve_boot_account_info

    calls = []
    client = SimpleNamespace(get_account_info=lambda: calls.append(1) or {"totalEq": "179"})
    got = resolve_boot_account_info({"totalEq": "181.72"}, client, site="risk_controls")
    assert got == {"totalEq": "181.72"}
    assert calls == [], "注入后不得就地重取 REST（#477）"


def test_477_resolve_helper_empty_sentinel_does_not_refetch():
    from orchestration.scheduler._boot_equity import resolve_boot_account_info

    calls = []
    client = SimpleNamespace(get_account_info=lambda: calls.append(1) or {"totalEq": "179"})
    assert resolve_boot_account_info({}, client, site="risk_gate") is None
    assert calls == [], "{} 哨兵＝预取过但失败，不得就地重取（#464/#471 同一纪律）"


def test_477_resolve_helper_uninjected_keeps_original_path():
    from orchestration.scheduler._boot_equity import resolve_boot_account_info

    calls = []
    client = SimpleNamespace(get_account_info=lambda: calls.append(1) or {"totalEq": "179"})
    got = resolve_boot_account_info(None, client, site="risk_controls")
    assert got == {"totalEq": "179"}
    assert len(calls) == 1, "未注入的入口（live/runner、scripts/*）必须保持原路径"


# --------------------------------------------------------------------------
# #479：第二个写者离开循环 + 成功也要留一行
# --------------------------------------------------------------------------
def test_479_decision_engine_persist_is_offloaded():
    rel = "orchestration/scheduler/_decision_loops.py"
    tree = ast.parse(_src(rel))
    fn = _fn(tree, "_decision_engine_loop", async_=True)
    off = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("to_thread", "run_in_executor"):
            off.update(id(s) for s in ast.walk(node))
            if node.args:
                a0 = node.args[0]
                if isinstance(a0, ast.Attribute) and a0.attr == "persist_audit_chain":
                    off.add(id(a0))
    direct = [n for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "persist_audit_chain" and id(n) not in off]
    assert not direct, \
        f"_decision_engine_loop 里还有 {len(direct)} 处 persist_audit_chain 坐在循环上（#479）"


def test_479_persist_success_leaves_a_log_line():
    """:717 成功时原本零日志 ⇒ 无法从日志面数它执行了几次（举证面缺口）。"""
    rel = "orchestration/scheduler/_decision_loops.py"
    tree = ast.parse(_src(rel))
    fn = _fn(tree, "_decision_engine_loop", async_=True)
    texts = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "debug" and node.args:
            a0 = node.args[0]
            if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                texts.append(a0.value)
            elif isinstance(a0, ast.JoinedStr):
                texts.append("".join(v.value for v in a0.values
                                     if isinstance(v, ast.Constant)))
    assert any("Audit chain persisted" in t for t in texts), \
        "_decision_engine_loop 的 persist 成功后必须留一行 debug（与 :1091 同形，#479）"


def test_479_cadence_and_counter_semantics_unchanged():
    """卸载不得把活儿卸掉：60 s 节拍与 persist_counter>=5 的判据必须原样保留。"""
    src = _src("orchestration/scheduler/_decision_loops.py")
    tree = ast.parse(src)
    fn = _fn(tree, "_decision_engine_loop", async_=True)
    seg = ast.get_source_segment(src, fn)
    assert "persist_counter >= 5" in seg, "每 5 次循环落盘一次的判据不得改（#479）"
    assert "persist_counter = 0" in seg, "落盘后计数归零的语义不得改（#479）"


# --------------------------------------------------------------------------
# #481：两个写者必须串行化（卸载 :717 的前置条件）
# --------------------------------------------------------------------------
class _Holder:
    """只带 persist 需要的属性；写盘转发到**真实的**类方法（调用时解析 ⇒ monkeypatch 生效）。"""

    def __init__(self, path, chain):
        self._audit_persist_path = str(path)
        self._last_audit_hash = "0" * 16
        self._audit_chain = chain
        self._audit_persist_lock = threading.Lock()

    def _write_audit_json(self, data):
        from decision.intelligent_decision_engine import IntelligentDecisionEngine as IDE

        return IDE._write_audit_json(self, data)


def _entries(n):
    return [SimpleNamespace(to_dict=lambda i=i: {"decision_id": f"d{i}", "payload": "x" * 200})
            for i in range(n)]


def test_481_persist_body_holds_the_lock():
    rel = "decision/intelligent_decision_engine.py"
    tree = ast.parse(_src(rel))
    fn = _fn(tree, "persist_audit_chain")
    withs = [n for n in ast.walk(fn) if isinstance(n, ast.With)]
    held = []
    for w in withs:
        for item in w.items:
            ctx = item.context_expr
            if isinstance(ctx, ast.Attribute) and ctx.attr == "_audit_persist_lock":
                held.append(w)
    assert held, "persist_audit_chain 必须持有 _audit_persist_lock（#481：两个写者无锁写同一文件）"
    w = held[0]
    calls = [n for n in ast.walk(w)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_write_audit_json"]
    assert calls, "锁必须覆盖真正的写盘调用，而不是只锁住快照构造（#481）"


def test_481_lock_is_initialized():
    rel = "decision/intelligent_decision_engine.py"
    tree = ast.parse(_src(rel))
    init = _fn(tree, "__init__")
    found = [n for n in ast.walk(init)
             if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Attribute) and t.attr == "_audit_persist_lock"
                     for t in n.targets)]
    assert found, "__init__ 必须初始化 _audit_persist_lock（#481）"


def test_481_concurrent_writers_are_serialized(tmp_path, monkeypatch):
    """行为红证：两个线程同时 persist，锁内并发数必须恒为 1。

    改前 persist_audit_chain 根本不碰这把锁 ⇒ max_concurrent=0 ⇒ 判红。
    """
    from decision import intelligent_decision_engine as mod

    holder = _Holder(tmp_path / "chain.json", _entries(40))
    orig = mod.IntelligentDecisionEngine._write_audit_json
    entered = threading.Event()

    def slow_write(self, data):
        entered.set()
        time.sleep(0.15)          # 把窗口拉开，让第二个写者有机会进来
        return orig(self, data)

    monkeypatch.setattr(mod.IntelligentDecisionEngine, "_write_audit_json", slow_write)

    class _Counting:
        def __init__(self):
            self._l = threading.Lock()
            self.cur = 0
            self.max = 0
            self.enters = 0

        def __enter__(self):
            self._l.acquire()
            self.cur += 1
            self.enters += 1
            self.max = max(self.max, self.cur)
            return self

        def __exit__(self, *exc):
            self.cur -= 1
            self._l.release()
            return False

    counting = _Counting()
    holder._audit_persist_lock = counting
    done = []

    def worker():
        done.append(mod.IntelligentDecisionEngine.persist_audit_chain(holder))

    ts = [threading.Thread(target=worker) for _ in range(2)]
    for t in ts:
        t.start()
    assert entered.wait(timeout=10), "写盘路径没被走到（探针失效，不是通过）"
    for t in ts:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in ts), "persist 死锁（锁不得覆盖会重入的路径）"
    assert counting.enters == 2, f"两个写者都必须经过这把锁，实测 {counting.enters}"
    assert counting.max == 1, f"锁内并发写者数必须恒为 1，实测 {counting.max}（#481）"
    assert done == [True, True]
    with open(holder._audit_persist_path, encoding="utf-8") as fh:
        got = json.load(fh)
    assert len(got["entries"]) == 40


def test_481_lock_does_not_change_payload(tmp_path):
    """纯收紧核验：单线程落盘的键集与条数一字不变（快照/路径/写法/cap 都不动）。"""
    from decision.intelligent_decision_engine import IntelligentDecisionEngine as IDE

    holder = _Holder(tmp_path / "single.json", _entries(7))
    assert IDE.persist_audit_chain(holder) is True
    with open(holder._audit_persist_path, encoding="utf-8") as fh:
        got = json.load(fh)
    assert set(got) == {"last_hash", "entries", "updated_at"}
    assert len(got["entries"]) == 7
    assert got["last_hash"] == "0" * 16


def test_481_empty_path_still_returns_false(tmp_path):
    """原口径保留：未设置落盘路径时返回 False，不得因为加锁而改判。"""
    from decision.intelligent_decision_engine import IntelligentDecisionEngine as IDE

    holder = _Holder(tmp_path / "unused.json", _entries(3))
    holder._audit_persist_path = ""
    assert IDE.persist_audit_chain(holder) is False