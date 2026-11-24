# -*- coding: utf-8 -*-
"""第77轮 #324：`publish_signal` 的 fail-closed 布尔被丢弃时，不得写幻影持仓状态。

危害（改前形态，代码级正证在 `strategies/_trend_base.py:357`/`:412`）：
`data/redis_cache.py::publish_signal` 的契约明写「返回 True 表示信号已成功发布/回调，
False 表示信号被丢弃」。但 `_publish_entry_signal` 把返回值当语句丢掉，随后**无条件**
`_position_state[symbol] = {..., "status": "open", "entry_time": now}`，还打上「开仓信号」
INFO。于是：
1. 本地账本记了一笔从未到达执行侧的开仓（幻影仓）；
2. `_trend_base.py:501` 的 `open_positions` 与子类 `_check_signals` 的
   `max_concurrent_positions`/`already_open` 门据此把幻影当真仓 ⇒ 真开仓被额度挡住；
3. 子类 `_manage_positions`（如 `strategies/bollinger_mean_reversion_strategy.py:154`）
   遍历 `_position_state`，对幻影仓发出平仓信号 ⇒ 引擎对一笔自己没开过的仓要求平仓；
   这笔信号之后才落到手动仓归属门（#124/#190/#96）上，也就是保护要靠下一环，
   而不是这一环；
4. `_position_state` 经 `_trend_base.py:604` 落盘 ⇒ 幻影跨重启存活。

本轮做的是**接线**，不是加严：`publish_signal` 早就返回成败，`strategies/grid_strategy/`
`_grid_order.py:446` 是唯一消费它的调用点，`_decision_core_adapter.py:44` 的语义就是
「只有真正发布成功才置 pending，被拒绝的层级等待下一 tick 重试」。这里把同一条已存在的
契约接到趋势基类的两个写点上，不新增任何阈值、不阻断任何本来能成的开仓。

范围诚实（#237 教训：只收口一处不能宣称家族闭合）：普查分母 = 与复杂度冻结同源的
494 个 production .py；`redis_cache.publish_signal` 调用点 **25** 处，改前 **24 丢弃 /
1 消费**，改后 **22 丢弃 / 3 消费**（本文件第 3 组用例把 22 处逐个登记成闭集，
双向棘轮：新增丢弃点 ⇒ 红，修掉一处却不摘牌 ⇒ 也红）。同名异实现
（`self.unified_layer.event_bus.publish_signal`）单列声明，不并入计数（#316）。
判据只在探针里有一份，本文件 import 它（#283/#309 常驻规则）。
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytest
from loguru import logger

from strategies._trend_base import TrendStrategyBase

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROBE_PATH = os.path.join(REPO, "scripts", "ops", "_r77_publish_discard_census_probe.py")
BASELINE_PATH = os.path.join(REPO, "scripts", "complexity_baseline.json")
TREND_BASE_REL = "strategies/_trend_base.py"

SYMBOL = "BTC-USDT-SWAP"


# ------------------------------------------------------------------
# 探针（判据唯一实现）
# ------------------------------------------------------------------

def _load_probe():
    spec = importlib.util.spec_from_file_location("_r77_publish_probe", PROBE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"#324 门禁无法加载探针: {PROBE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def probe():
    return _load_probe()


@pytest.fixture(scope="module")
def census(probe):
    """模块级只算一次：classify() 实测 0.5 s，但每个用例重算是另一种浪费。"""
    return probe.classify()


# ------------------------------------------------------------------
# 被测对象：只装配 _publish_*_signal 用到的状态，绕开重型 __init__
# ------------------------------------------------------------------

class _FakeRedis:
    def __init__(self, ok: bool) -> None:
        self.ok = ok
        self.calls: List[Dict[str, Any]] = []

    def publish_signal(self, payload: Dict[str, Any]) -> bool:
        self.calls.append(payload)
        return self.ok


class _ProbeStrategy(TrendStrategyBase):
    STRATEGY_KEY = "probe_trend"
    DISPLAY_NAME = "probe"
    ENTRY_SIGNAL_TYPE = "probe_entry"
    EXIT_SIGNAL_TYPE = "probe_exit"

    def __init__(self, ok: bool) -> None:
        self._strategy_name = "probe_trend"
        self.config = {"currencies": {}, "leverage_tiers": {}}
        self._leverage = 5
        self.redis_cache = _FakeRedis(ok)
        self.okx_client = None
        self._position_state: Dict[str, Dict[str, Any]] = {}
        self._last_signal_time: Dict[str, Any] = {}
        self._last_exit_time: Dict[str, float] = {}
        self.metrics: List[Any] = []

    # 抽象方法占位：本轮只测发布口，不驱动子类循环（`_check_signals`/`_manage_positions`
    # 是幻影状态的消费方，它们的行为由各自策略的既有用例覆盖）。
    async def _check_signals(self) -> None:
        raise NotImplementedError

    async def _manage_positions(self) -> None:
        raise NotImplementedError

    # 指标通道在本轮不是被测对象（`EnterpriseStrategyMixin._record_metric` 在
    # pipeline=None 时静默返回，断言它等于断言一个恒真谓词）⇒ 换成显式记录器。
    def _record_metric(self, name: str, value: float,
                       labels: Optional[Dict[str, str]] = None) -> None:
        self.metrics.append((name, value, labels or {}))


def _entry(s: _ProbeStrategy) -> None:
    s._publish_entry_signal(SYMBOL, "long", 50000.0, 0.01, 49000.0, 52000.0, 0.80)


def _exit(s: _ProbeStrategy) -> None:
    s._publish_exit_signal(SYMBOL, "long", 51000.0, 0.01, "take_profit")


def _metric_names(s: _ProbeStrategy) -> List[str]:
    return [m[0] for m in s.metrics]


def _logged(lines: List[str], needle: str) -> List[str]:
    return [ln for ln in lines if needle in ln]


@pytest.fixture
def log_lines():
    """抓 loguru：实盘 INFO 级下 debug 等于无痕（#63 家族），所以「必须现形」用 WARNING 判。"""
    buffer: List[str] = []
    sink_id = logger.add(lambda message: buffer.append(str(message)), level="INFO")
    try:
        yield buffer
    finally:
        logger.remove(sink_id)


# ------------------------------------------------------------------
# 1. 开仓：发布失败 ⇒ 不留幻影
# ------------------------------------------------------------------

def test_entry_publish_failure_writes_no_phantom_position(capsys):
    s = _ProbeStrategy(ok=False)
    _entry(s)
    assert s._position_state == {}, (
        f"发布失败仍写了本地持仓 ⇒ 幻影仓（#324）: {s._position_state}"
    )


def test_entry_publish_failure_does_not_restamp_signal_time():
    s = _ProbeStrategy(ok=False)
    _entry(s)
    assert s._last_signal_time == {}, "未发布的开仓不该推进信号时钟（冷却/节流判据的分母会变）"


def test_entry_publish_failure_is_loud_and_honest(caplog, log_lines):
    s = _ProbeStrategy(ok=False)
    _entry(s)
    failures = _logged(log_lines, "发布失败")
    assert failures, "发布失败静默＝下游只能靠猜（#63/#105 同一课）"
    assert SYMBOL in failures[-1], f"失败回执必须点名标的: {failures[-1]}"
    assert "publish_failed" in failures[-1], (
        "判词必须带机器可读的成败标记，运营者才不用读散文（#298 判据面同一课）"
    )
    assert not _logged(log_lines, "开仓信号"), (
        "发布失败时不得再打印成功形态的「开仓信号」行"
    )


def test_entry_publish_failure_records_dropped_metric():
    s = _ProbeStrategy(ok=False)
    _entry(s)
    assert "strategy_signal_publish_dropped_total" in _metric_names(s), (
        "丢弃量必须有自己的计数；把 generated 计数改窄会同时改掉既有口径的含义"
    )
    assert "strategy_signal_generated_total" in _metric_names(s), (
        "信号确实生成了，只是没发出去 ⇒ generated 口径不得被本轮改动偷换（#316 分母不同不可混读）"
    )


def test_entry_publish_failure_still_attempts_the_publish():
    """本轮只接线本地状态，不新增任何阻断：发布动作照旧发生（「接线而不是加严」）。"""
    s = _ProbeStrategy(ok=False)
    _entry(s)
    assert len(s.redis_cache.calls) == 1
    assert s.redis_cache.calls[0]["data"]["symbol"] == SYMBOL


def test_entry_publish_success_behaves_exactly_as_before():
    s = _ProbeStrategy(ok=True)
    before = datetime.now()
    _entry(s)
    pos = s._position_state.get(SYMBOL) or {}
    assert pos.get("status") == "open"
    assert pos.get("direction") == "long"
    assert s._last_signal_time.get(SYMBOL) is not None
    assert s._last_signal_time[SYMBOL] >= before
    assert "strategy_signal_generated_total" in _metric_names(s)
    assert "strategy_signal_publish_dropped_total" not in _metric_names(s)


# ------------------------------------------------------------------
# 2. 平仓：发布失败 ⇒ 不许把仓「平掉」，保留重试资格
# ------------------------------------------------------------------

def _seed_open(s: _ProbeStrategy) -> Dict[str, Any]:
    state = {
        "direction": "long",
        "entry_price": 50000.0,
        "current_quantity": 0.01,
        "status": "open",
        "entry_time": datetime(2026, 11, 24, 8, 10, 56),
        "trace_id": "trace-r77-324",
    }
    s._position_state[SYMBOL] = state
    return state


def test_exit_publish_failure_keeps_position_for_retry():
    s = _ProbeStrategy(ok=False)
    _seed_open(s)
    _exit(s)
    assert s._position_state.get(SYMBOL) is not None, (
        "平仓信号没发出去却删了本地状态 ⇒ 仓在本地消失、在交易所还在（#53 幻影 filled 同族）"
    )
    assert s._position_state[SYMBOL]["trace_id"] == "trace-r77-324", (
        "重试必须沿用同一 trace_id，否则开→平链路断（P2 全链路 traceID 的承诺）"
    )


def test_exit_publish_failure_does_not_start_cooldown():
    s = _ProbeStrategy(ok=False)
    _seed_open(s)
    _exit(s)
    assert SYMBOL not in s._last_exit_time, (
        "未发生的平仓不得推进退出冷却时钟（#192 时间退出时钟被回拨同一族）"
    )
    assert SYMBOL not in s._last_signal_time


def test_exit_publish_failure_is_loud(log_lines):
    s = _ProbeStrategy(ok=False)
    _seed_open(s)
    _exit(s)
    failures = _logged(log_lines, "发布失败")
    assert failures, "平仓发布失败静默＝这笔仓在策略视角凭空消失"
    assert SYMBOL in failures[-1]
    assert "publish_failed" in failures[-1]
    assert not _logged(log_lines, "平仓信号"), "失败时不得打印成功形态的「平仓信号」行"


def test_exit_publish_success_pops_state_and_stamps():
    s = _ProbeStrategy(ok=True)
    _seed_open(s)
    _exit(s)
    assert SYMBOL not in s._position_state
    assert SYMBOL in s._last_exit_time
    assert SYMBOL in s._last_signal_time


# ------------------------------------------------------------------
# 3. 范围常驻：25 个调用点的读数必须是机器判的，且双向棘轮
# ------------------------------------------------------------------

def test_census_denominator_self_proves(census, probe):
    with open(BASELINE_PATH, "r", encoding="utf-8") as fh:
        baseline = json.load(fh)
    assert census["files_scanned"] == baseline["file_count"], (
        f"分母必须与冻结口径同源: 探针 {census['files_scanned']} vs "
        f"complexity_baseline {baseline['file_count']}（#262/#309）"
    )
    assert census["read_errors"] == [] and census["parse_errors"] == [], (
        f"读不到/解析失败＝分母不完整，此时任何「0 命中」都不可读作「没有写点」: "
        f"{census['read_errors']} {census['parse_errors']}"
    )
    assert sorted(census["bom_files"]) == sorted(census["bom_parsed"]), (
        f"BOM 文件必须真被解析过，否则它在分母里隐身（#306）: {census['bom_files']}"
    )


def test_trend_base_no_longer_discards_the_bool(census, probe):
    rows = [r for r in census["target_sites"] if r["file"] == TREND_BASE_REL]
    funcs = {r["function"] for r in rows}
    assert funcs == {"_publish_entry_signal", "_publish_exit_signal"}, (
        f"被测的两个写点必须都还在普查面里（判据没瞎）: {funcs}"
    )
    discarded = {r["function"] for r in rows if r["discarded"]}
    assert discarded == set(), (
        f"#324 的正解是 0 个丢弃点，复发即红；实际: {sorted(discarded)}"
    )
    consumed = {r["function"] for r in rows if not r["discarded"]}
    assert consumed == {"_publish_entry_signal", "_publish_exit_signal"}, (
        f"两处都必须是「消费返回值」形态: {sorted(consumed)}"
    )


#: 第 77 轮 #324 收口时实测的「丢弃 publish_signal 返回值」闭集（22 处）。
#: 双向棘轮：**新增**丢弃点 ⇒ 红（必须显式登记，说明为什么这里可以先不接）；
#: **修掉**一处却不摘牌 ⇒ 也红（#293/#132 同族：闭集不登记等于开放集）。
#: 这些是本轮刻意未动的余量：本轮只修 `_trend_base.py` 一条链（开/平两处），
#: 其余每一处都得单独判一次「失败后该不该回滚本地状态」，不能一把改完。
DISCARD_REGISTRY_R77 = {
    ("orchestration/scheduler/_signal_pipeline.py", "_on_strategy_signal"),
    ("strategies/arbitrage/_positions.py", "_close_position"),
    ("strategies/arbitrage/_positions.py", "_close_hedge_position"),
    ("strategies/arbitrage/_positions.py", "_close_correlation_position"),
    ("strategies/arbitrage/_signals.py", "_generate_arbitrage_signal"),
    ("strategies/arbitrage/_signals.py", "_generate_basis_signal"),
    ("strategies/arbitrage/_signals.py", "_place_hedge_position"),
    ("strategies/arbitrage/_signals.py", "_emergency_close_main"),
    ("strategies/arbitrage/_signals.py", "_generate_correlation_signal"),
    ("strategies/arbitrage/_signals.py", "_batch_execute_order"),
    ("strategies/grid_strategy/_stop_loss.py", "_trigger_stop_loss"),
    ("strategies/grid_strategy/_stop_loss.py", "_execute_pending_order"),
    ("strategies/grid_strategy/_trend_mode.py", "_switch_to_trend_mode"),
    ("strategies/scalping/_entry.py", "_generate_signal"),
    ("strategies/scalping/_positions.py", "_close_partial"),
    ("strategies/scalping/_reporting.py", "_close_position"),
    ("strategies/trend/_entry.py", "_generate_trend_signal"),
    ("strategies/trend/_positions.py", "_add_position"),
    ("strategies/trend/_positions.py", "_close_partial"),
}


def test_discard_registry_is_a_closed_set_two_way(census, probe):
    measured = probe.registry_keys(census)
    assert measured == DISCARD_REGISTRY_R77, (
        "丢弃点集合发生变化：新增 ⇒ 未登记（红）；修掉 ⇒ 必须在此正式摘牌（红）。"
        f"\n  新增: {sorted(measured - DISCARD_REGISTRY_R77)}"
        f"\n  已消失: {sorted(DISCARD_REGISTRY_R77 - measured)}"
    )
    assert len(measured) == 19, (
        f"棘轮键按 (文件, 宿主函数) 折叠，同一函数多处调用合为一键；"
        f"实测 {len(measured)} 键 / {census['target_discarded_total']} 行 ⇒ 若行数与键数"
        f"同时变化而这里没动，说明登记册与实际脱钩"
    )


def test_total_call_site_arithmetic_is_measured(census):
    """改前 24 丢弃 + 1 消费 = 25；改后 22 丢弃 + 3 消费 = 25。总数守恒才说明没漏判类型。"""
    assert census["target_total"] == 25, f"调用点总数变了，登记册与结论都要重测: {census['target_total']}"
    assert (census["target_discarded_total"] + census["target_consumed_total"]
            == census["target_total"])


def test_same_name_other_receiver_is_declared_not_merged(census):
    """`event_bus.publish_signal` 是另一个实现、另一份契约，并入计数会让读数不可归主（#316）。"""
    measured = {(r["file"], r["receiver"]) for r in census["same_name_other_receiver"]}
    assert measured == {("orchestration/scheduler/_signal_pipeline.py",
                         "self.unified_layer.event_bus")}, (
        f"同名异实现清单变化必须显式登记（新增/消失都要重新判定它是不是目标）: {sorted(measured)}"
    )


def test_predicate_is_falsifiable_not_hollow(tmp_path, probe):
    """空洞谓词反证（#303/#309）：把已知的一丢弃/一消费写进临时文件，判据必须分开数出来。"""
    src = (
        "class X:\n"
        "    def open_pos(self):\n"
        "        self.redis_cache.publish_signal({\"type\": \"signal\"})\n"
        "\n"
        "    def close_pos(self):\n"
        "        if self.redis_cache.publish_signal({\"type\": \"signal\"}):\n"
        "            return True\n"
        "        return False\n"
        "\n"
        "    def other_bus(self):\n"
        "        self.unified_layer.event_bus.publish_signal({\"type\": \"signal\"})\n"
    )
    p = tmp_path / "synthetic_publish.py"
    p.write_text(src, encoding="utf-8")
    res = probe.classify([str(p)])
    assert res["files_scanned"] == 1
    assert res["target_total"] == 2, f"目标方法只该数到 redis_cache 的两处: {res['target_total']}"
    assert res["target_discarded_total"] == 1 and res["target_consumed_total"] == 1, (
        f"丢弃/消费必须能分开: {res['target_discarded']} / {res['target_consumed']}"
    )
    assert probe.registry_keys(res) == {(probe._rel(str(p)), "open_pos")}, (
        "丢弃点登记键必须是 (文件, 宿主函数)；消费形态不得混进来"
    )
    assert [r["receiver"] for r in res["same_name_other_receiver"]] == [
        "self.unified_layer.event_bus"
    ], "非目标接收者必须进声明桶，而不是静默消失"
