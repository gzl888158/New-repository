"""第38轮 #129 正解A：豁免时效按「持仓身份是否仍在交易所」判定，不按年龄。

改前（HEAD `90e0b2e`）本文件全部为**红**：`kernel.manual_override_liveness` 与
`orchestration.scheduler._override_liveness` 两个模块都不存在（实测 ModuleNotFoundError，
13 例 0 通过），豁免表发布点不做任何时效判据；#178 一例另有对 HEAD 的实测红证
（同一笔 30 天 1 小时的 naive 本地登记：HEAD 判「未过期」，改后判「过期」）。

四条红线（第 25 轮回退批 `0323fe8` 换来的，逐条钉住）：

1. 年龄永远不是放开保护的条件（结构性：判据接口里没有 `registered_at`）；
2. 问不到 ⇒ 一个 symbol 都不放开（fail-closed）；
3. 在场 ⇒ 立即恢复保护、计数清零；
4. 上膛前必须先走只读取证：`enabled=false` 时只出 `would_release` 回执，保护集合与今天
   逐 symbol 等价——这条是**能力**，永久保留（配置缺块也走这一侧）；第 50 轮在取证完成后
   把 shipped config 改成 `enabled=true`，见 `test_config_ships_armed_and_publish_point_is_wired`
   的 docstring 与 `test_r50_override_disposition_224.py`。

1–3 三条至今未变。
"""

import ast
import asyncio
import gc
import inspect
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from kernel.manual_override_liveness import OverrideLiveness, inst_ids_with_position
from kernel.manual_override_scope import protected_symbols, set_protected_symbols
from orchestration.scheduler._override_liveness import liveness_loop, tracker_for
from orchestration.scheduler._risk_gate_sync import RiskGateSyncMixin

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _row(inst_id, pos="1"):
    return {"instId": inst_id, "pos": str(pos), "posSide": "net", "instType": "SWAP"}


def _code_only(module) -> str:
    """取模块源码，剥掉模块 docstring、各定义 docstring 之外的注释行。

    #129 的红线是「判据不看年龄」，而模块 docstring 必须讲清这条历史的来历（里面
    必然出现 `registered_at` 这个词）。所以结构断言只查**代码**，不查解释文字。
    """
    src = inspect.getsource(module)
    tree = ast.parse(src)
    parts = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant) \
                and isinstance(node.value.value, str):
            continue
        parts.append(ast.get_source_segment(src, node) or "")
    lines = [ln for ln in "\n".join(parts).splitlines() if not ln.strip().startswith("#")]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────
# 判据本体
# ─────────────────────────────────────────────────────────────────────────
def test_absent_needs_consecutive_confirmation_before_release():
    """单次「查不到仓」不许放开——去抖（min_absent_hits=2，同 #126-b 口径）。"""
    t = OverrideLiveness(enabled=True, min_absent_hits=2)
    r1 = t.observe(positions=[], symbols={"XRP-USDT-SWAP"})
    assert r1["would_release"] == set() and t.released_symbols() == frozenset()
    r2 = t.observe(positions=[], symbols={"XRP-USDT-SWAP"})
    assert r2["would_release"] == {"XRP-USDT-SWAP"}
    assert t.released_symbols() == {"XRP-USDT-SWAP"}


def test_query_failure_never_releases_protection():
    """positions=None ⇒ cannot_ask ⇒ fail-closed：保护一个 symbol 都不放开。"""
    t = OverrideLiveness(enabled=True, min_absent_hits=1)
    receipt = None
    for _ in range(10):
        receipt = t.observe(positions=None, symbols={"XRP-USDT-SWAP", "ETH-USDT-SWAP"})
    assert receipt["cannot_ask"] is True
    assert receipt["cannot_ask_cycles"] == 10
    assert receipt["asked_cycles"] == 0
    assert t.released_symbols() == frozenset(), "问不到时放开保护＝#129 回退批的原缺陷方向"
    # 失败周期不许累计成缺席命中：min_hits=2 时恢复可查后仍需两次**连续**缺席才算数
    t2 = OverrideLiveness(enabled=True, min_absent_hits=2)
    for _ in range(5):
        t2.observe(positions=None, symbols={"XRP-USDT-SWAP"})
    assert t2.observe(positions=[], symbols={"XRP-USDT-SWAP"})["would_release"] == set()
    assert t2.observe(positions=[], symbols={"XRP-USDT-SWAP"})["would_release"] == {"XRP-USDT-SWAP"}


def test_presence_restores_protection_immediately():
    """交易所重新出现该 instId 持仓 ⇒ 立刻回到保护集合、计数清零。"""
    t = OverrideLiveness(enabled=True, min_absent_hits=2)
    t.observe(positions=[], symbols={"SOL-USDT-SWAP"})
    t.observe(positions=[], symbols={"SOL-USDT-SWAP"})
    assert t.released_symbols() == {"SOL-USDT-SWAP"}
    r = t.observe(positions=[_row("SOL-USDT-SWAP", "0.74")], symbols={"SOL-USDT-SWAP"})
    assert t.released_symbols() == frozenset()
    assert r["present"] == {"SOL-USDT-SWAP"}
    # 再来一次缺席只算第 1 次，不许立刻又放开
    assert t.observe(positions=[], symbols={"SOL-USDT-SWAP"})["would_release"] == set()


def test_side_and_qty_are_not_part_of_the_judgment():
    """在场性只看 instId 有无非零持仓：方向、数量都不参与（豁免粒度＝symbol）。

    判据若比豁免面更严（按 side/qty 匹配），会在「用户仍持有该 symbol 另一方向」时
    误放开保护——与 #166-c 的误放开同型。
    """
    assert inst_ids_with_position([{"instId": "XRP-USDT-SWAP", "pos": "-0.01",
                                    "posSide": "short"}]) == {"XRP-USDT-SWAP"}
    assert inst_ids_with_position([{"instId": "XRP-USDT-SWAP", "pos": 0}]) == frozenset()
    assert inst_ids_with_position([{"instId": "XRP-USDT-SWAP", "pos": "0.0"}]) == frozenset()
    for unknown in ({"instId": "BAD-ROW"}, {"instId": "BAD-ROW", "pos": None},
                    {"instId": "BAD-ROW", "pos": ""}, {"instId": "BAD-ROW", "pos": "N/A"}):
        assert inst_ids_with_position([unknown]) == {"BAD-ROW"}, \
            "pos 读不出数值＝这份数据没告诉我们仓位 ⇒ 当作在场（fail-closed：宁可多保护）"
    assert inst_ids_with_position(None) == frozenset()
    assert inst_ids_with_position(["not-a-dict", {"instId": ""}]) == frozenset()


def test_disabled_arms_nothing_but_still_reports_would_release():
    """默认不上膛：判据照算、would_release 照报，released 恒空（保护集合等价）。"""
    t = OverrideLiveness(enabled=False, min_absent_hits=1)
    r = t.observe(positions=[], symbols={"API3-USDT-SWAP", "XRP-USDT-SWAP"})
    assert r["would_release"] == {"API3-USDT-SWAP", "XRP-USDT-SWAP"}
    assert r["released"] == set()
    assert t.released_symbols() == frozenset()
    assert t.would_release_symbols() == {"API3-USDT-SWAP", "XRP-USDT-SWAP"}
    # 回执必须真的留在实例上：这是「不上膛也能取证」的那半条链
    snap = t.last_receipt()
    assert snap["asked_cycles"] == 1 and snap["enabled"] is False
    assert sorted(snap["universe"]) == ["API3-USDT-SWAP", "XRP-USDT-SWAP"]


def test_truncated_response_is_cannot_ask_not_evidence_of_absence():
    """单页上限 100 行命中 ⇒ 这份数据证明不了任何 instId「无仓」。"""
    t = OverrideLiveness(enabled=True, min_absent_hits=1)
    rows = [_row(f"C{i}-USDT-SWAP") for i in range(100)]
    r = t.observe(positions=rows, symbols={"NOTINROWS-USDT-SWAP"})
    assert r["cannot_ask"] is True and "截断" in r["reason"]
    assert t.released_symbols() == frozenset()
    # 未截断时同一 symbol 缺席就是证据（别把门禁做成永不生效）
    assert t.observe(positions=[_row("C0-USDT-SWAP")],
                    symbols={"NOTINROWS-USDT-SWAP"})["would_release"] == {"NOTINROWS-USDT-SWAP"}


def test_malformed_rows_are_cannot_ask():
    """回包结构变了（非 dict / 无 instId）⇒ 不作任何放开依据。

    判「无仓」的前提是「这份数据能对上 instId」；结构一旦变化，缺席就只是「我们对不上号」，
    拿它摘护盾＝把接口变更读成「仓没了」（#129 回退批的同型失效）。
    """
    t = OverrideLiveness(enabled=True, min_absent_hits=1)
    for bad in (["not-a-dict"], [{"pos": "1"}]):
        r = t.observe(positions=bad, symbols={"XRP-USDT-SWAP"})
        assert r["cannot_ask"] is True and "结构" in r["reason"], bad
    assert t.released_symbols() == frozenset()


def test_age_never_enters_the_judgment():
    """#129 回退批红线：判据不得读 registered_at——结构性，而不是「选择不看」。"""
    import kernel.manual_override_liveness as mod
    assert "registered_at" not in _code_only(mod), "年龄重新进入判据＝回退 0323fe8"

    old = (datetime.now() - timedelta(days=1826)).isoformat()      # 登记 5 年
    fresh = (datetime.now() - timedelta(minutes=1)).isoformat()    # 登记 1 分钟
    for stamp in (old, fresh):
        # 同一条判据、只有时间戳不同 ⇒ 在场都保留保护
        t = OverrideLiveness(enabled=True, min_absent_hits=2)
        t.observe(positions=[_row("XRP-USDT-SWAP")], symbols={"XRP-USDT-SWAP"})
        assert t.released_symbols() == frozenset(), stamp
        # ⇒ 连续确认缺席都判失效（与年龄无关）
        t.observe(positions=[], symbols={"XRP-USDT-SWAP"})
        t.observe(positions=[], symbols={"XRP-USDT-SWAP"})
        assert t.released_symbols() == {"XRP-USDT-SWAP"}, stamp


def test_liveness_from_config_defaults_to_disarmed():
    from kernel.manual_override_liveness import liveness_from_config
    for cfg in (None, {}, {"risk_monitor": {}}, {"risk_monitor": {"manual_override_liveness": {}}}):
        t = liveness_from_config(cfg)
        assert t.enabled is False and t.min_hits >= 2, cfg
    t = liveness_from_config({"risk_monitor": {"manual_override_liveness": {
        "enabled": True, "min_absent_hits": 3, "log_interval_sec": 120}}})
    assert (t.enabled, t.min_hits, t.log_interval_sec) == (True, 3, 120.0)


# ─────────────────────────────────────────────────────────────────────────
# 生产接线（豁免表发布点 + 定期查询循环）
# ─────────────────────────────────────────────────────────────────────────
class _FakeClient:
    def __init__(self, positions):
        self.positions = positions
        self.calls = []
        self.call_threads = []

    def get_positions_checked(self):
        self.calls.append(len(self.calls))
        self.call_threads.append(threading.get_ident())
        return self.positions


class _FakeExecutor:
    def __init__(self, symbols):
        self.symbols = set(symbols)

    def get_manual_override_symbols(self):
        return set(self.symbols)


class _Gate:
    def __init__(self):
        self.seen = []

    def set_manual_override_symbols(self, s):
        self.seen.append(set(s))


class _Host(RiskGateSyncMixin):
    """只取 mixin 的发布点 + 新模块的循环，其余依赖用桩件（不碰真实交易所、不写 data/）。"""

    def __init__(self, *, symbols, positions, config=None):
        self.order_executor = _FakeExecutor(symbols)
        self.okx_client = _FakeClient(positions)
        self.config = config or {}
        self.risk_gate = _Gate()
        self.global_risk = _Gate()
        self._tasks = {}

    def _register_task(self, name, coro):
        # 与 TaskInfraMixin._register_task 同形：无运行中的事件循环时 asyncio 抛 RuntimeError
        task = asyncio.create_task(coro)
        self._tasks[name] = task
        return task


@pytest.fixture(autouse=True)
def _clean_protected_symbols():
    set_protected_symbols(set())
    yield
    set_protected_symbols(set())


def test_publish_point_subtracts_only_released_symbols():
    host = _Host(symbols={"XRP-USDT-SWAP", "API3-USDT-SWAP"}, positions=[])
    # 从未 observe 过 ⇒ 与今天逐 symbol 等价（回退批语义，#129 正解A 不得改变默认行为）
    host._sync_manual_override_to_risk_gate()
    assert protected_symbols() == {"XRP-USDT-SWAP", "API3-USDT-SWAP"}
    # 判据器已判失效但未上膛 ⇒ 照样一个都不放开
    tracker_for(host).observe(positions=[], symbols=host._manual_override_symbols())
    tracker_for(host).observe(positions=[], symbols=host._manual_override_symbols())
    host._sync_manual_override_to_risk_gate()
    assert protected_symbols() == {"XRP-USDT-SWAP", "API3-USDT-SWAP"}
    # 上膛 + 连续确认缺席 ⇒ 只摘掉失效那个，仍在场的保留
    armed = _Host(symbols={"XRP-USDT-SWAP", "API3-USDT-SWAP"},
                  positions=[_row("XRP-USDT-SWAP")],
                  config={"risk_monitor": {"manual_override_liveness": {"enabled": True,
                                                                        "min_absent_hits": 1}}})
    tracker_for(armed).observe(positions=[_row("XRP-USDT-SWAP")],
                               symbols=armed._manual_override_symbols())
    armed._sync_manual_override_to_risk_gate()
    assert protected_symbols() == {"XRP-USDT-SWAP"}
    assert armed.risk_gate.seen[-1] == {"XRP-USDT-SWAP"}, "risk_gate 须拿到同一个过滤后集合"
    assert armed.global_risk.seen[-1] == {"XRP-USDT-SWAP"}
    # 发布点必须拿同一个判据器实例，否则计数永远对不上（每次新建＝永不累计到 min_hits）
    assert tracker_for(armed) is armed._override_liveness_tracker


def test_liveness_loop_offloads_rest_and_is_fail_closed():
    """循环必须存在、必须把 REST 放线程里（#56/#69/#140 红线）、问不到时不得改保护。"""
    host = _Host(symbols={"SOL-USDT-SWAP"}, positions=None,
                 config={"risk_monitor": {"manual_override_liveness": {"interval_sec": 0.01}}})
    host._sync_manual_override_to_risk_gate()          # 先把保护集合立起来
    assert protected_symbols() == {"SOL-USDT-SWAP"}
    main_ident = threading.get_ident()

    async def run():
        task = asyncio.ensure_future(liveness_loop(host, interval=0.01))
        await asyncio.sleep(0.15)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert host.okx_client.calls, "#129 循环没有真问过交易所"
    assert all(ident != main_ident for ident in host.okx_client.call_threads), \
        "REST 落在事件循环线程上＝本仓明令禁止的停摆缺陷族"
    assert protected_symbols() == {"SOL-USDT-SWAP"}, "问不到 ⇒ 保护不得变化"
    assert len(host.risk_gate.seen) == 1, "cannot_ask 那轮不该重发布（判据没进展就别动闸，只有立闸那次）"


def test_liveness_task_registers_idempotently_from_publish_point():
    """循环靠发布点自挂：有环则挂一次且只挂一次；无环不得把调用方拖炸。"""
    host = _Host(symbols={"SOL-USDT-SWAP"}, positions=[_row("OTHER")],
                 config={"risk_monitor": {"manual_override_liveness": {"interval_sec": 5}}})

    async def boot_and_twice():
        host._sync_manual_override_to_risk_gate()
        host._sync_manual_override_to_risk_gate()
        await asyncio.sleep(0)
        return dict(host._tasks)

    tasks = asyncio.run(boot_and_twice())
    assert list(tasks) == ["manual_override_liveness"], tasks
    assert tasks["manual_override_liveness"].get_coro().__name__ == "liveness_loop"
    tasks["manual_override_liveness"].cancel()

    # 没有运行中的事件循环（同步调用方/线程池）：静默跳过、下轮再试，且照常发布全量保护
    plain = _Host(symbols={"SOL-USDT-SWAP"}, positions=[])
    plain._sync_manual_override_to_risk_gate()
    assert plain._tasks == {} and getattr(plain, "_override_liveness_task", None) is None
    assert protected_symbols() == {"SOL-USDT-SWAP"}, "挂不上循环也必须照常发布全量保护（fail-closed）"


def test_sync_publish_leaks_no_unawaited_coroutine():
    """装配期（`_config_builder.py:395`）没有运行中的循环：挂不上就必须 close 掉协程对象。

    否则每次开机留一条 `RuntimeWarning: coroutine 'liveness_loop' was never awaited`，
    而且留的是一个永远不会被执行的协程——接线失败的痕迹应当是日志，不是警告噪声。
    """
    import warnings
    plain = _Host(symbols={"SOL-USDT-SWAP"}, positions=[])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        plain._sync_manual_override_to_risk_gate()
        gc.collect()
    assert not [w for w in caught if "never awaited" in str(w.message)], \
        [str(w.message) for w in caught]
    assert plain._tasks == {} and protected_symbols() == {"SOL-USDT-SWAP"}


def test_config_ships_armed_and_publish_point_is_wired():
    """第50轮把 `enabled` 从 false 改成 true：绊线随之改向，但**其余每条钉子原样保留**。

    改这条断言的前提不是「想要它生效」，而是「只读证据已把判据验完」：
    2026-11-20 23:36:49 回执 `universe=24 would_release=24 present=0 cannot_ask=0 asked=98`
    ＋ 23:41:00 `position_state.positions=[]` ⇒ 24 条豁免全部指向交易所确认不存在的持仓。

    `enabled=false` 的能力（`test_disabled_arms_nothing_but_still_reports_would_release`）
    和「配置缺块走保守侧」（`test_liveness_from_config_defaults_to_disarmed`）都必须继续为绿：
    上膛是**这份 config 的决策**，不是把关档那条路拆掉。
    """
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    block = cfg["risk_monitor"]["manual_override_liveness"]
    assert block["enabled"] is True, "#224：关档时陈旧豁免永不放开 ⇒ 引擎自有仓无 SL/TP"
    assert block["min_absent_hits"] >= 2, "上膛不等于放松去抖：单次确认放开＝把接口漏返回读成「仓没了」"
    assert block["interval_sec"] >= 30, "低于 30s 问一次交易所＝给 5s 循环家族添负载"
    # 接线钉子：发布点必须真的过判据并把循环挂上（新模块不接线＝死代码）
    gate_src = open(os.path.join(ROOT, "orchestration", "scheduler", "_risk_gate_sync.py"),
                    encoding="utf-8").read()
    assert "published_symbols(self, symbols)" in gate_src
    assert "ensure_liveness_task(self)" in gate_src
    # 冻结存量不许被加长：`start()` 与 5s 循环都不该为这条判据改行
    sched_src = open(os.path.join(ROOT, "orchestration", "scheduler", "_scheduler.py"),
                     encoding="utf-8").read()
    assert "_manual_override_liveness_loop" not in sched_src


def test_bogus_interval_config_is_clamped_not_hammering():
    """配置写成 0.01 秒也问不出洪水：生效周期有下限。"""
    from orchestration.scheduler._override_liveness import MIN_LOOP_INTERVAL_SEC, loop_interval
    host = _Host(symbols=set(), positions=[],
                 config={"risk_monitor": {"manual_override_liveness": {"interval_sec": 0.01}}})
    assert loop_interval(host) == MIN_LOOP_INTERVAL_SEC >= 10.0
    assert loop_interval(_Host(symbols=set(), positions=[])) == 60.0  # 缺块走默认


# ─────────────────────────────────────────────────────────────────────────
# #178：naive 本地时间被按 UTC 解释 ⇒ 年龄少算一个时区差
# ─────────────────────────────────────────────────────────────────────────
def test_naive_local_timestamp_is_not_read_as_utc():
    """写入方是 naive 本地 datetime.now()（_reconciliation.py:360），判读方不能按 UTC 解释。

    实盘 32 条登记的 registered_at 全部是 naive 本地串（2026-11-20 08:4x 实测）。
    按 UTC 解释会把登记时刻推后 8 小时 ⇒ 30 天线实际要 30.33 天才报。
    """
    from kernel.manual_override_visibility import audit_stale_entries
    old = (datetime.now() - timedelta(days=30, hours=1)).isoformat()
    findings = audit_stale_entries({"MERL-USDT-SWAP:long": {"symbol": "MERL-USDT-SWAP",
                                                            "registered_at": old}})
    assert [f.code for f in findings] == ["stale_entries"], \
        "#178：naive 本地串按 UTC 解释，30 天线被推后 8 小时而漏报"
    # 反向控制：29 天 + 1 小时不得被判过期（别修成「一律过期」）
    fresh = (datetime.now() - timedelta(days=29, hours=1)).isoformat()
    assert audit_stale_entries({"MERL-USDT-SWAP:long": {"symbol": "MERL-USDT-SWAP",
                                                        "registered_at": fresh}}) == []
    # 带 tzinfo 的串照原样换算，不许再套一次本地偏移
    aware = (datetime.now(tz=timezone.utc) - timedelta(days=31)).isoformat()
    assert [f.code for f in audit_stale_entries(
        {"A-USDT-SWAP:long": {"symbol": "A-USDT-SWAP", "registered_at": aware}})] == \
        ["stale_entries"]
