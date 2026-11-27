"""r105：把「循环上的同步活儿」按站点卸载一批（#464／#465／#466／#468／#471）。

预取证原件＝`docs/ops/_stall_attr_20261127_tables.txt`（归因表＋可复现脚本
`docs/ops/_stall_attr_query.py.txt`），r104 装载窗基线＝`docs/ops/_r104_load_and_window.txt` §5.4。

五项各自的形状与边界（**不许越界**）：

- **#464**（`execution/order_executor/_capital_checks.py:241/:339`）：机理已被取证纠正——
  `core/okx_client.py:2054 get_account_info` **永不抛出**（except→return None），所以
  `_signal_handling.py:120` 的 except 是死代码（今日该 DEBUG 串 0 命中，而 DEBUG 确实入库 117,446 条）；
  真入口是**返回值就是 None** → 两个 helper 的 `if account_info is None:` 就地无退避重取，
  把刚失败的那次 REST 在事件循环上再打一遍且零日志（今日 `get account info` 失败 53 条，14 时 42 条）。
  修法＝**不再就地重取**，拿不到账户就用 base 阈值。方向核验：两个 helper 的动态分支只会**放松**
  阈值（min_margin 按权益降到 base*0.1…0.7；ratio 只会 <= base），所以回 base ＝**更严＝纯收紧**，
  不需要签字；正常路径（account_info 有值）一字不动。
- **#465**（`orchestration/scheduler/_decision_loops.py:1088`）：300 s 循环里裸调
  `persist_audit_chain()`（`open('w')`＋`json.dump(indent=2)`，盘上 5,485,221 B／3,687 条，
  上限 10,000）。离线量过纯 CPU ≈0.18 s/tick、满 cap ≈0.49 s ⇒ 修法是 `to_thread`，零语义变化。
- **#466**（`core/strategy_manager.py:488 get_positions`）：**不能**把 `check_prelaunch_gate`
  整个 `to_thread`——`scripts/blocking_rest_guard.py` 头部把「这 8 处故意留循环」写死了
  （既发 REST 又改写 `_active_orders`／成交账本／告警节流表等共享字典，挪线程会与循环上的遍历并发）。
  可行形状＝只把**只读取数**挪出循环（async 侧预取 equity/positions 注入），写共享状态的部分仍在循环上。
- **#468**（`core/data_cleaner.py:1167-1171`）：`async def _maybe_vacuum` 里
  `sqlite3.connect／PRAGMA journal_mode=WAL／cursor.execute("VACUUM")／conn.close()` 全同步，
  实测四次 1.75–2.46 s 只回收 156–240 KB（0.18–0.27%）；且 `conn.close()` 不在 finally ⇒ 抛异常即漏连接。
  主账本走 SQLAlchemy（`data/sqlite_storage.py:217/225` timeout=30 s／busy_timeout=30000）⇒ 卸载后
  写侧等待而非报错；`_last_vacuum_time` 与 stats 语义保持不变（失败不置位＝下个 T4 重试）。
- **#471**（原 `orchestration/scheduler/_config_builder.py:271-283`）：boot 权益同步用
  `future.result(timeout=10)` **在循环线程上阻塞等 REST**（注释「带超时保护」只防挂死、不防占循环；
  而且 `with ThreadPoolExecutor` 退出时还会等 worker ⇒ 那个 10 s 连挂死都防不住）。
  今日 3/3 次 boot 各命中一次（13:44:35／15:15:20／18:32:03）。修法＝取数与赋值拆开、
  整段取数挪到新模块 `_boot_equity.py` 并由 `main()` `await asyncio.to_thread(...)` 调用，
  **保持「先设好 total_capital 再构造依赖它的组件」**；
  改成后台任务延后赋值＝动资金基准，须签字，本文件不允许。

门禁自身可证伪：AST 谓词沿用 `test_r97_blocking_reads_off_loop.py` 的站点表（本批新增 4 行；
#464 是删掉就地重取、不是卸载，故不入表），行为用例用「记录线程 ident／记录 REST 调用次数」的桩，改前必红。
"""
from __future__ import annotations

import ast
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------
# #464：拿不到账户信息时不得就地重取 REST（纯收紧）
# --------------------------------------------------------------------------
class _RecordingClient:
    """记录 get_account_info 被调了几次；本批要求 0 次。"""

    def __init__(self, info=None):
        self.calls = 0
        self._info = info

    def get_account_info(self):
        self.calls += 1
        return self._info


def _capital_self(client):
    return SimpleNamespace(
        config={"trading": {"min_margin_per_trade": 0.3, "min_profit_cost_ratio": 2.5}},
        okx_client=client,
    )


def _equity_info(equity: float):
    return {"totalEq": str(equity), "details": [{"ccy": "USDT", "eq": str(equity)}]}


def test_464_min_margin_no_inline_refetch_when_account_none():
    from execution.order_executor._capital_checks import CapitalChecksMixin

    client = _RecordingClient(_equity_info(179.0))
    got = CapitalChecksMixin._get_effective_min_margin(_capital_self(client), account_info=None)
    assert client.calls == 0, "account_info=None 时不得在循环上就地重取 REST（#464）"
    assert got == pytest.approx(0.3), "拿不到账户＝回 base（更严），不得放松"


def test_464_profit_ratio_no_inline_refetch_when_account_none():
    from execution.order_executor._capital_checks import CapitalChecksMixin

    client = _RecordingClient(_equity_info(179.0))
    got = CapitalChecksMixin._get_effective_profit_cost_ratio(
        _capital_self(client), "grid", account_info=None
    )
    assert client.calls == 0, "account_info=None 时不得就地重取 REST（#464）"
    assert got == pytest.approx(2.5)


def test_464_normal_path_dynamic_tier_unchanged():
    """正常路径（账户信息有值）必须一字不动：权益 179 落 >=100 档 ⇒ min_margin=0.1。"""
    from execution.order_executor._capital_checks import CapitalChecksMixin

    client = _RecordingClient(None)
    holder = _capital_self(client)
    assert CapitalChecksMixin._get_effective_min_margin(
        holder, account_info=_equity_info(179.0)
    ) == pytest.approx(0.1)
    assert CapitalChecksMixin._get_effective_profit_cost_ratio(
        holder, "grid", account_info=_equity_info(179.0)
    ) == pytest.approx(2.5)
    assert client.calls == 0


def test_464_source_has_no_inline_refetch():
    """源码门禁走 AST（grep 会被注释里的方法名反噬成假红）。"""
    from execution.order_executor import _capital_checks as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8-sig"))
    for name in ("_get_effective_min_margin", "_get_effective_profit_cost_ratio"):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "get_account_info":
                pytest.fail(f"{name} 内仍有就地 get_account_info 调用（#464）")


# --------------------------------------------------------------------------
# #466：只把只读取数挪出循环；门禁本体仍留在循环线程上
# --------------------------------------------------------------------------
class _NoRestClient:
    def get_positions(self):
        raise AssertionError("压测取数不得在门禁本体里就地发 REST（#466）")


class _StubStressEngine:
    def __init__(self):
        self.seen = None

    def run_all_tests(self, capital, positions):
        self.seen = (capital, positions)
        return {
            "summary": {"overall_score": 0.86, "overall_rating": "good",
                        "failed": 1, "max_drawdown_all_scenarios": 0.522},
            "results": [], "recommendations": [],
        }


def _stress_self(engine):
    def _boom():
        raise AssertionError("注入预取值后不得再就地取数（#466）")

    return SimpleNamespace(
        _stress_gate_enabled=True,
        _stress_test_engine=engine,
        _stress_gate_cache={"ts": 0.0, "result": None},
        _stress_gate_cache_ttl=300,
        _stress_gate_block_ratings=("poor", "critical"),
        _stress_gate_min_score=0.6,
        _okx_client=_NoRestClient(),
        _account_manager=None,
        _get_equity_for_stress_test=_boom,
        _get_positions_for_stress_test=_boom,
        _persist_stress_gate_result=lambda result, ts: None,
        config={"trading": {"total_capital": 50.0}},
    )


def test_466_run_stress_gate_accepts_prefetched_inputs():
    from core.strategy_manager import StrategyManager

    engine = _StubStressEngine()
    holder = _stress_self(engine)
    positions = [{"instId": "XRP-USDT-SWAP", "pos": "19.0"}]
    result = StrategyManager._run_stress_gate(
        holder, stress_inputs={"equity": 179.0, "positions": positions}
    )
    assert engine.seen == (179.0, positions)
    assert result["skipped"] is False
    assert result["rating"] == "good"
    assert result["blocked"] is False


def test_466_prefetch_is_off_loop_and_collector_is_sync():
    from core.strategy_stress_opening_gate import StressOpeningGateMixin

    assert not asyncio.iscoroutinefunction(StressOpeningGateMixin._collect_stress_gate_inputs)
    assert asyncio.iscoroutinefunction(StressOpeningGateMixin._prefetch_stress_gate_inputs)

    seen = {}

    class _Holder(StressOpeningGateMixin):
        _stress_gate_enabled = True
        _stress_test_engine = object()
        _stress_gate_cache = {"ts": 0.0, "result": None}
        _stress_gate_cache_ttl = 300

        def _collect_stress_gate_inputs(self):
            seen["thread"] = threading.get_ident()
            return {"equity": 179.0, "positions": []}

    async def _run():
        return await _Holder()._prefetch_stress_gate_inputs()

    got = asyncio.run(_run())
    assert got == {"equity": 179.0, "positions": []}
    assert seen["thread"] != threading.get_ident(), "只读取数必须离开循环线程（#466）"


def test_466_prefetch_skips_when_cache_fresh_or_disabled():
    """缓存命中／门禁未启用时不得新增 REST（今天这些路径本来就不取数）。"""
    import time as _t

    from core.strategy_stress_opening_gate import StressOpeningGateMixin

    calls = []

    class _Holder(StressOpeningGateMixin):
        _stress_gate_enabled = True
        _stress_test_engine = object()
        _stress_gate_cache = {"ts": _t.time(), "result": {"rating": "good"}}
        _stress_gate_cache_ttl = 300

        def _collect_stress_gate_inputs(self):
            calls.append(1)
            return {"equity": 1.0, "positions": []}

    async def _run():
        return await _Holder()._prefetch_stress_gate_inputs()

    assert asyncio.run(_run()) is None
    assert calls == []

    class _Disabled(_Holder):
        _stress_gate_enabled = False
        _stress_gate_cache = {"ts": 0.0, "result": None}

    async def _run2():
        return await _Disabled()._prefetch_stress_gate_inputs()

    assert asyncio.run(_run2()) is None
    assert calls == []


def test_466_gate_body_stays_on_loop():
    """blocking_rest_guard 的显式决策：check_prelaunch_gate 不得被整个 to_thread。"""
    from core import strategy_manager as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8-sig"))
    for host in ("start_strategy", "resume_strategy"):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == host)
        off_ids = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("to_thread", "run_in_executor"):
                off_ids.update(id(sub) for sub in ast.walk(node))
        hits = [n for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "check_prelaunch_gate"]
        assert hits, f"{host} 里找不到 check_prelaunch_gate 调用点"
        for hit in hits:
            assert id(hit) not in off_ids, \
                f"{host}: check_prelaunch_gate 被整个卸载＝违反守卫的「故意留循环」决策（#466）"


# --------------------------------------------------------------------------
# #468：VACUUM 离开循环线程，且异常也不漏连接
# --------------------------------------------------------------------------
class _FakeCursor:
    def __init__(self, rec):
        self._rec = rec

    def execute(self, sql):
        self._rec["sql"].append(sql)
        if sql == "VACUUM":
            self._rec["vacuum_thread"] = threading.get_ident()
            if self._rec.get("raise_on_vacuum"):
                raise RuntimeError("vacuum boom")
        return self


class _FakeConn:
    def __init__(self, rec):
        self._rec = rec
        self.closed = False

    def execute(self, sql):
        self._rec["sql"].append(sql)
        return self

    def cursor(self):
        return _FakeCursor(self._rec)

    def close(self):
        self.closed = True
        self._rec["closed"] = True


def _vacuum_self(tmp_path, rec):
    from core.data_cleaner import CleanupStats, CleanupTier, DataCleaner

    db = tmp_path / "trading.db"
    db.write_bytes(b"\0" * (11 * 1024 * 1024))
    holder = SimpleNamespace(
        _last_vacuum_time=0.0,
        _tier_intervals={CleanupTier.T4_DEEP: 24},
        _get_db_path=lambda: str(db),
        stats=CleanupStats(),
    )
    # 桩只替掉连接层，_vacuum_blocking 用真实实现（线程 ident 与 finally 才是被测语义）
    holder._vacuum_blocking = lambda path: DataCleaner._vacuum_blocking(holder, path)
    return holder, db


def test_468_vacuum_runs_off_loop(tmp_path, monkeypatch):
    from core import data_cleaner as mod

    rec = {"sql": [], "closed": False}
    holder, _db = _vacuum_self(tmp_path, rec)
    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: _FakeConn(rec))
    asyncio.run(mod.DataCleaner._maybe_vacuum(holder))
    assert "VACUUM" in rec["sql"]
    assert rec["vacuum_thread"] != threading.get_ident(), "VACUUM 必须离开循环线程（#468）"
    assert rec["closed"] is True
    assert holder._last_vacuum_time > 0


def test_468_connection_closed_even_when_vacuum_raises(tmp_path, monkeypatch):
    from core import data_cleaner as mod

    rec = {"sql": [], "closed": False, "raise_on_vacuum": True}
    holder, _db = _vacuum_self(tmp_path, rec)
    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: _FakeConn(rec))
    asyncio.run(mod.DataCleaner._maybe_vacuum(holder))
    assert rec["closed"] is True, "conn.close() 必须在 finally（#468）"
    assert holder._last_vacuum_time == 0.0, "失败不置位＝下个 T4 重试（语义不变）"
    assert holder.stats.errors, "异常必须留痕"


def test_468_vacuum_connection_declares_busy_timeout(tmp_path, monkeypatch):
    """卸载后 VACUUM 与写侧真并发：连接必须显式带 busy 等待。

    同库裸连接（`core/stop_loss_manager.py:98` 等）用 sqlite3 默认 5 s；VACUUM 侧若也吃默认值，
    撞上写侧就自己报错、下个 T4 再来一遍。主账本写侧是 30 s（`data/sqlite_storage.py:225`）。
    """
    from core import data_cleaner as mod

    rec = {"sql": [], "closed": False, "connect_kwargs": []}
    holder, _db = _vacuum_self(tmp_path, rec)

    def _connect(*a, **k):
        rec["connect_kwargs"].append(k)
        return _FakeConn(rec)

    monkeypatch.setattr(mod.sqlite3, "connect", _connect)
    asyncio.run(mod.DataCleaner._maybe_vacuum(holder))
    assert rec["connect_kwargs"], "VACUUM 必须真的建连接"
    for kw in rec["connect_kwargs"]:
        assert "timeout" in kw and float(kw["timeout"]) >= 5.0, \
            "VACUUM 连接必须显式声明 busy 等待（#468：卸载后与写侧并发）"


def test_468_small_db_still_skipped(tmp_path, monkeypatch):
    from core import data_cleaner as mod

    rec = {"sql": [], "closed": False}
    holder, db = _vacuum_self(tmp_path, rec)
    db.write_bytes(b"\0" * 1024)
    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: _FakeConn(rec))
    asyncio.run(mod.DataCleaner._maybe_vacuum(holder))
    assert rec["sql"] == []
    assert holder._last_vacuum_time > 0


# --------------------------------------------------------------------------
# #471：boot 权益同步整段离开循环，且资金基准仍在构造依赖组件之前定好
# --------------------------------------------------------------------------
def test_471_apply_boot_equity_sets_capital():
    from orchestration.scheduler._boot_equity import apply_boot_equity

    config = {"trading": {"total_capital": 50.0}}
    client = SimpleNamespace(
        _parse_account_info=lambda info: SimpleNamespace(total_equity=179.04),
        get_account_info=lambda: pytest.fail("apply 阶段不得再发 REST（#471）"),
    )
    apply_boot_equity(config, client, {"totalEq": "179.04"})
    assert config["trading"]["total_capital"] == pytest.approx(179.04)


def test_471_apply_boot_equity_noop_on_empty():
    from orchestration.scheduler._boot_equity import apply_boot_equity

    config = {"trading": {"total_capital": 50.0}}
    client = SimpleNamespace(
        _parse_account_info=lambda info: SimpleNamespace(total_equity=0.0),
        get_account_info=lambda: pytest.fail("apply 阶段不得再发 REST（#471）"),
    )
    apply_boot_equity(config, client, None)
    assert config["trading"]["total_capital"] == pytest.approx(50.0)
    apply_boot_equity(config, client, {})
    assert config["trading"]["total_capital"] == pytest.approx(50.0)


def test_471_blocking_fetch_closes_client_and_swallows_failure(monkeypatch):
    from orchestration.scheduler import _boot_equity as mod

    state = {"closed": 0}

    class _StubClient:
        def __init__(self, config):
            pass

        def get_account_info(self):
            state["thread"] = threading.get_ident()
            return {"totalEq": "179.04"}

        def close(self):
            state["closed"] += 1

    monkeypatch.setattr(mod, "OKXClient", _StubClient)
    got = mod.fetch_boot_account_info_blocking({})
    assert got == {"totalEq": "179.04"}
    assert state["closed"] == 1

    class _BoomClient(_StubClient):
        def get_account_info(self):
            raise RuntimeError("rest down")

    monkeypatch.setattr(mod, "OKXClient", _BoomClient)
    assert mod.fetch_boot_account_info_blocking({}) is None
    assert state["closed"] == 2


def test_471_main_prefetches_before_constructing_scheduler():
    """顺序即资金基准：预取必须在 TradingScheduler(config) 之前，且不得延后赋值。"""
    tree = ast.parse((_REPO / "main.py").read_text(encoding="utf-8-sig"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "main")
    prefetch_line = None
    construct_line = None
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "to_thread" and node.args:
            a0 = node.args[0]
            if isinstance(a0, ast.Name) and a0.id == "fetch_boot_account_info_blocking":
                prefetch_line = node.lineno
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "TradingScheduler":
            construct_line = node.lineno
    assert prefetch_line is not None, "main() 必须用 to_thread 预取 boot 权益（#471）"
    assert construct_line is not None
    assert prefetch_line < construct_line, \
        "total_capital 必须在构造依赖它的组件之前定好（延后赋值＝动资金基准，须签字）"


def test_471_scheduler_uses_injected_value_without_refetch():
    from orchestration.scheduler import _config_builder as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8-sig"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_init_accounting_and_alerting")
    args = [a.arg for a in fn.args.args]
    assert "boot_account_info" in args, "init 必须能接收预取结果（#471）"
    src = ast.get_source_segment(Path(mod.__file__).read_text(encoding="utf-8-sig"), fn)
    assert "apply_boot_equity" in src