"""r140（E3）：nano 分层预算显式优先级 resolver ＋ allocation_decision 日志。

背景（r135 §2 E3）：`_risk_monitor._compute_unified_position_size` 里动态资金占比是
两段静默覆盖——先取组合分配器（AdaptiveController.get_allocation），聚焦模式再无条件
覆写。r135 §6 判据 #5：allocation 决策可解释（静默覆盖 → 100% decision 日志）。

本批验收：
  ① allocation_decision 日志覆盖 100% 的 evaluate_open（含全部拒绝路径）；
  ② capital_focus_* 拒绝可由 decision JSONL 与 funnel by_layer/by_reason 逐笔互证
     （read-only 审计脚本）；高价 BTC 门（high_value_symbol_low_equity）独立登记为
     third-layer budget，不与 nano 档混用口径；
  ③ config 漂移=0：config.yaml `focus_strategy` 注释与值一致（当前值 spot_grid，
     注释仍写 auto——git blame：值 11-25 由 87c814dfc 改为 spot_grid，注释停在 11-11）；
  ④ 行为等价性：命名 resolver 与旧两段式实现逐值等价（同输入同额度）。判定返回值
     (allowed, reason) 不变——日志为纯审计旁路。
"""
from __future__ import annotations

import ast
import json
import pathlib

import pytest

from core.capital_adaptive_allocator import CapitalAdaptiveAllocator

REPO = pathlib.Path(__file__).resolve().parents[2]


def _alloc(tmp_path, equity=719.0, **overrides):
    """focused_allocation 配置夹具。equity=719 > 500 → 非专一模式（日志允许路径）。"""
    cfg = {
        "focused_allocation": {
            "enabled": True,
            "nano_equity_threshold": 500.0,
            "focus_strategy": "spot_grid",
            "focus_symbol": "SUI",
            "strategy_priority": ["spot_grid", "scalping", "grid"],
            "symbol_priority": ["SUI", "ARB", "ETH"],
            "single_position": True,
            "focus_cache_ttl_sec": 60.0,
            "focus_switch_unproductive_sec": 0.0,
            "decision_log": str(tmp_path / "data" / "allocation_decisions.jsonl"),
            **overrides,
        },
        "trading": {"total_capital": equity},
    }
    return CapitalAdaptiveAllocator(cfg, account_manager=None)


def _rows(alloc):
    path = pathlib.Path(alloc._decision_log_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ─────────────────────────────────────────────────────────────
# ① decision 日志 100% 覆盖 evaluate_open
# ─────────────────────────────────────────────────────────────

def test_every_evaluate_open_writes_one_decision(tmp_path):
    alloc = _alloc(tmp_path)  # equity 719 → 非专一模式
    assert alloc.evaluate_open("SUI-USDT-SWAP", "spot_grid", 0) == (True, "")

    rows = _rows(alloc)
    assert len(rows) == 1
    r = rows[0]
    assert r["schema"] == "allocation_decision.v1"
    assert r["symbol"] == "SUI-USDT-SWAP"
    assert r["strategy"] == "spot_grid"
    assert r["allowed"] is True
    assert r["reason"] == "allow"
    assert r["mode"] == "off"
    assert r["layer"] == "off"
    assert r["allocation"] is None
    assert r["open_position_count"] == 0
    assert r["ts"]


def test_decision_log_covers_all_rejection_paths(tmp_path):
    """全部 return 分支逐条落日志：拒绝理由码与返回元组一一对应。"""
    alloc = _alloc(tmp_path, equity=300.0)  # 专一模式

    assert alloc.evaluate_open("SUI-USDT-SWAP", "spot_grid", 0) == (True, "")
    assert alloc.evaluate_open("ETH-USDT-SWAP", "spot_grid", 0) == (False, "symbol_not_focused")
    assert alloc.evaluate_open("SUI-USDT-SWAP", "scalping", 0) == (False, "strategy_not_focused")
    assert alloc.evaluate_open("SUI-USDT-SWAP", "spot_grid", 1) == (False, "single_position_limit")

    alloc.get_focused_strategy = lambda: ""
    assert alloc.evaluate_open("SUI-USDT-SWAP", "spot_grid", 0) == (False, "no_eligible_strategy")

    alloc.get_focused_strategy = lambda: "spot_grid"
    alloc.get_focused_symbol = lambda: ""
    assert alloc.evaluate_open("ARB-USDT-SWAP", "spot_grid", 0) == (False, "no_eligible_symbol")

    alloc._focus_breaker.try_bypass = lambda: True  # 饥饿旁路：放行也必落日志
    assert alloc.evaluate_open("ARB-USDT-SWAP", "spot_grid", 0) == (True, "")

    rows = _rows(alloc)
    assert len(rows) == 7
    assert [r["reason"] for r in rows] == [
        "allow", "symbol_not_focused", "strategy_not_focused",
        "single_position_limit", "no_eligible_strategy", "no_eligible_symbol", "allow",
    ]
    assert all(r["mode"] == "focused" for r in rows)
    # 聚焦策略放行 → 额度 1.0；非聚焦策略拒绝 → 额度 0.0
    assert rows[0]["allocation"] == pytest.approx(1.0)
    assert rows[2]["allocation"] == pytest.approx(0.0)


def test_decision_log_failopen_on_unwritable_path(tmp_path):
    """日志路径不可写必须 fail-open：判定返回值不受影响。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    alloc = _alloc(tmp_path, decision_log=str(blocker / "x.jsonl"))
    assert alloc.evaluate_open("SUI-USDT-SWAP", "spot_grid", 0) == (True, "")


def test_decision_log_records_trace_id(tmp_path):
    """trace_id 透传进决策记录——与死信/拒单事件逐笔互证的关联键。"""
    alloc = _alloc(tmp_path)
    alloc.evaluate_open("SUI-USDT-SWAP", "spot_grid", 0, trace_id="tr-abc-123")
    rows = _rows(alloc)
    assert rows[0]["trace_id"] == "tr-abc-123"


# ─────────────────────────────────────────────────────────────
# ④ 命名 resolver：优先级 focused > tier > portfolio，行为等价
# ─────────────────────────────────────────────────────────────

def _monitor(ca=None, ac=None):
    from orchestration.scheduler._risk_monitor import RiskMonitorMixin

    m = object.__new__(RiskMonitorMixin)
    if ca is not None:
        m.capital_adaptive_allocator = ca
    if ac is not None:
        m.adaptive_controller = ac
    return m


class _Ca:
    def __init__(self, focused, value=1.0, raise_mode=False, raise_value=False):
        self._focused = focused
        self._value = value
        self._raise_mode = raise_mode
        self._raise_value = raise_value
        self.calls = 0

    def is_focused_mode(self):
        if self._raise_mode:
            raise RuntimeError("allocator down")
        return self._focused

    def get_strategy_allocation(self, name):
        self.calls += 1
        if self._raise_value:
            raise RuntimeError("alloc down")
        return self._value


class _Ac:
    def __init__(self, value=0.25, raise_it=False):
        self._value = value
        self._raise_it = raise_it
        self.calls = 0

    def get_allocation(self, name, symbol=None):
        self.calls += 1
        if self._raise_it:
            raise RuntimeError("controller down")
        return self._value


def test_resolver_focused_beats_portfolio(tmp_path):
    """聚焦层生效时直接胜出：组合分配器不再被调用（删除静默覆盖的实质）。"""
    ac = _Ac(raise_it=True)  # 若仍被调用会抛错
    m = _monitor(ca=_Ca(focused=True, value=1.0), ac=ac)
    res = m.resolve_dynamic_allocation("spot_grid", symbol="SUI-USDT-SWAP")
    assert res.layer == "focused_allocation"
    assert res.reason == "focused_strategy"
    assert res.allocation == pytest.approx(1.0)
    assert ac.calls == 0


def test_resolver_non_focused_strategy_gets_zero():
    m = _monitor(ca=_Ca(focused=True, value=0.0), ac=_Ac())
    res = m.resolve_dynamic_allocation("scalping", symbol="SUI-USDT-SWAP")
    assert res.layer == "focused_allocation"
    assert res.reason == "focused_non_strategy"
    assert res.allocation == pytest.approx(0.0)


def test_resolver_uses_portfolio_when_not_focused():
    m = _monitor(ca=_Ca(focused=False), ac=_Ac(value=0.37))
    res = m.resolve_dynamic_allocation("grid", symbol="ETH-USDT-SWAP")
    assert res.layer == "portfolio_allocator"
    assert res.reason == "portfolio_dynamic"
    assert res.allocation == pytest.approx(0.37)


def test_resolver_tier_budget_default_when_no_ratio_source():
    """两层均无占比来源 → tier_budget（allocation=None，档位 position_limit 下游裁剪）。"""
    res = _monitor().resolve_dynamic_allocation("grid", symbol="ETH-USDT-SWAP")
    assert res.layer == "tier_budget"
    assert res.reason == "tier_position_limit_default"
    assert res.allocation is None


def test_resolver_failopen_on_component_errors():
    """组件异常按旧语义降级：聚焦层炸 → 回组合层；组合层炸 → tier 默认。"""
    m = _monitor(ca=_Ca(focused=True, raise_mode=True), ac=_Ac(value=0.2))
    res = m.resolve_dynamic_allocation("grid", symbol="ETH")
    assert res.layer == "portfolio_allocator" and res.allocation == pytest.approx(0.2)

    m2 = _monitor(ca=_Ca(focused=True, value=1.0, raise_value=True), ac=_Ac(value=0.33))
    res2 = m2.resolve_dynamic_allocation("grid", symbol="ETH")
    assert res2.layer == "portfolio_allocator" and res2.allocation == pytest.approx(0.33)

    m3 = _monitor(ca=_Ca(focused=False), ac=_Ac(raise_it=True))
    res3 = m3.resolve_dynamic_allocation("grid", symbol="ETH")
    assert res3.layer == "tier_budget" and res3.allocation is None


def test_behavior_equivalence_with_legacy_override():
    """④ 行为等价矩阵：同输入下 resolver 与旧两段式实现逐值等价。"""
    def legacy(ac, ca, strategy, symbol):
        dynamic = None
        try:
            if ac is not None and hasattr(ac, "get_allocation"):
                dynamic = ac.get_allocation(strategy, symbol=symbol)
        except Exception:
            dynamic = None
        try:
            if ca is not None and ca.is_focused_mode():
                dynamic = ca.get_strategy_allocation(strategy)
        except Exception:
            pass
        return dynamic

    cases = [
        (None, None, "grid"),
        (_Ac(0.31), None, "grid"),
        (None, _Ca(True, 1.0), "spot_grid"),
        (None, _Ca(True, 0.0), "scalping"),
        (_Ac(0.31), _Ca(True, 1.0), "spot_grid"),
        (_Ac(0.31), _Ca(False), "grid"),
        (_Ac(raise_it=True), _Ca(True, 1.0), "spot_grid"),
        (_Ac(raise_it=True), _Ca(False), "grid"),
        (None, _Ca(True, raise_value=True), "spot_grid"),
        (None, _Ca(True, raise_mode=True), "spot_grid"),
        (_Ac(0.44), _Ca(True, raise_mode=True), "grid"),
        (_Ac(None), _Ca(False), "grid"),
    ]
    for ac, ca, strategy in cases:
        # 每次用独立桩：legacy 侧会计数/抛错，resolver 侧同样独立
        ac1 = ac if not isinstance(ac, _Ac) else _Ac(ac._value, ac._raise_it)
        ca1 = ca if not isinstance(ca, _Ca) else _Ca(ca._focused, ca._value, ca._raise_mode, ca._raise_value)
        ac2 = ac if not isinstance(ac, _Ac) else _Ac(ac._value, ac._raise_it)
        ca2 = ca if not isinstance(ca, _Ca) else _Ca(ca._focused, ca._value, ca._raise_mode, ca._raise_value)
        expected = legacy(ac1, ca1, strategy, "ETH-USDT-SWAP")
        got = _monitor(ca=ca2, ac=ac2).resolve_dynamic_allocation(strategy, symbol="ETH-USDT-SWAP")
        assert got.allocation == expected, (ac, ca, strategy)


def test_resolver_layer_precedence_declared():
    """优先级显式声明（focused > tier > portfolio），resolver 只返回其子集。"""
    from orchestration.scheduler import _risk_monitor as rm

    assert rm.ALLOCATION_LAYER_PRECEDENCE == (
        "focused_allocation", "tier_budget", "portfolio_allocator")
    res = _monitor(ca=_Ca(focused=True, value=1.0)).resolve_dynamic_allocation("spot_grid")
    assert res.layer in rm.ALLOCATION_LAYER_PRECEDENCE


def test_unified_sizing_uses_named_resolver_ast():
    """源门禁（AST，非 grep）：仓位计算只经 resolve_dynamic_allocation，不再直连两源。"""
    tree = ast.parse((REPO / "orchestration/scheduler/_risk_monitor.py").read_text(encoding="utf-8"))

    def func(name):
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        raise AssertionError(f"function {name} not found")

    def call_attrs(node):
        return {c.func.attr for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}

    fn = func("_compute_unified_position_size")
    assert "resolve_dynamic_allocation" in call_attrs(fn)
    assert not {"get_allocation", "get_strategy_allocation"} & call_attrs(fn)

    resolver = func("resolve_dynamic_allocation")
    assert {"is_focused_mode", "get_strategy_allocation", "get_allocation"} <= call_attrs(resolver)


# ─────────────────────────────────────────────────────────────
# ③ config 漂移=0
# ─────────────────────────────────────────────────────────────

def test_focus_strategy_comment_matches_value():
    """config.yaml focused_allocation 块内，注释必须提到当前 focus_strategy 值。

    现状漂移：值 spot_grid（2026-11-25 87c814dfc），注释仍写 auto（2026-11-11）。
    修正方向=注释对齐值（spot_grid 锁定语义；auto 轮换能力保留但未启用），零行为改动。
    """
    lines = (REPO / "config.yaml").read_text(encoding="utf-8").splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip() == "focused_allocation:")
    end = next(i for i in range(start + 1, len(lines))
               if lines[i] and not lines[i].startswith((" ", "#")))
    value, comments = None, []
    for line in lines[start + 1:end]:
        s = line.strip()
        if s.startswith("#"):
            comments.append(s)
        elif s.startswith("focus_strategy:"):
            value = s.split(":", 1)[1].strip().strip("\"'")
    assert value, "focused_allocation.focus_strategy 缺失"
    assert any(value in c for c in comments), (
        f"config 漂移未修：focus_strategy={value}，注释均未提及该值: {comments}")


# ─────────────────────────────────────────────────────────────
# ② 逐笔互证审计脚本 + 高价门独立登记
# ─────────────────────────────────────────────────────────────

def _load_audit():
    import importlib.util
    path = REPO / "scripts/ops/allocation_decision_audit.py"
    spec = importlib.util.spec_from_file_location("allocation_decision_audit", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_stats(path, by_layer, by_reason):
    path.write_text(json.dumps({
        "rejections": {"by_layer": by_layer, "by_reason": by_reason},
    }), encoding="utf-8")


def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_allocation_audit_verify_matches(tmp_path):
    """JSONL 拒绝计数与 funnel by_layer/by_reason 增量一致 → rc 0（逐笔互证）。"""
    audit = _load_audit()
    jsonl = tmp_path / "d.jsonl"
    _write_jsonl(jsonl, [
        {"schema": "allocation_decision.v1", "allowed": True, "reason": "allow",
         "trace_id": "t1"},
        {"schema": "allocation_decision.v1", "allowed": False, "reason": "strategy_not_focused",
         "trace_id": "t2"},
        {"schema": "allocation_decision.v1", "allowed": False, "reason": "strategy_not_focused",
         "trace_id": "t3"},
        {"schema": "allocation_decision.v1", "allowed": False, "reason": "symbol_not_focused",
         "trace_id": "t4"},
    ])
    base = tmp_path / "base.json"
    base.write_text(json.dumps({
        "schema": "allocation_audit_baseline.v1",
        "rejections": {"by_layer": {"capital_allocation": 10},
                       "by_reason": {"capital_focus_strategy_not_focused": 5}},
    }), encoding="utf-8")
    now = tmp_path / "stats.json"
    _write_stats(now, {"capital_allocation": 13},
                 {"capital_focus_strategy_not_focused": 7,
                  "capital_focus_symbol_not_focused": 1})

    rc = audit.verify(jsonl_path=str(jsonl), stats_path=str(now), baseline_path=str(base))
    assert rc == 0


def test_allocation_audit_flags_mismatch(tmp_path):
    audit = _load_audit()
    jsonl = tmp_path / "d.jsonl"
    _write_jsonl(jsonl, [
        {"schema": "allocation_decision.v1", "allowed": False, "reason": "strategy_not_focused"},
    ])
    base = tmp_path / "base.json"
    base.write_text(json.dumps({
        "schema": "allocation_audit_baseline.v1",
        "rejections": {"by_layer": {"capital_allocation": 0}, "by_reason": {}},
    }), encoding="utf-8")
    now = tmp_path / "stats.json"
    _write_stats(now, {"capital_allocation": 5}, {"capital_focus_strategy_not_focused": 3})

    rc = audit.verify(jsonl_path=str(jsonl), stats_path=str(now), baseline_path=str(base))
    assert rc == 1


def test_allocation_audit_missing_baseline_fails_honest(tmp_path):
    """基线缺失必须 rc=2（不得把「没读到盘」伪造成零基线放行）。"""
    audit = _load_audit()
    jsonl = tmp_path / "d.jsonl"
    _write_jsonl(jsonl, [{"schema": "allocation_decision.v1", "allowed": True,
                          "reason": "allow"}])
    stats = tmp_path / "stats.json"
    _write_stats(stats, {"capital_allocation": 0}, {})
    assert audit.verify(jsonl_path=str(jsonl), stats_path=str(stats),
                        baseline_path=str(tmp_path / "missing.json")) == 2
    assert audit.verify(jsonl_path=str(jsonl), stats_path=str(tmp_path / "nope.json"),
                        baseline_path=str(tmp_path / "missing.json")) == 2


def test_high_value_gate_registered_as_independent_layer():
    """高价 BTC 门独立登记：文档写明 10,197 计数口径，且明确不混入 nano/capital 层。"""
    doc = REPO / "docs/ops/_r140_e3_allocation_resolver.md"
    text = doc.read_text(encoding="utf-8")
    assert "high_value_symbol_low_equity" in text
    assert "10,197" in text
    audit = _load_audit()
    assert audit.REASON_LAYER_HINT.get("high_value_symbol_low_equity") == "high_value_gate"
