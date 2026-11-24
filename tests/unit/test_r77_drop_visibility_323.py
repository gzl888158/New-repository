# -*- coding: utf-8 -*-
"""第77轮 #323：`publish_signal` 记了「publish_failed」的账，日志必须点名是哪一笔信号。

危害（改前形态，静态正证 `docs/ops/_r77_323_pre_fix_census.txt`）：
`data/redis_cache.py::publish_signal` 把每次丢弃都按原因写进 `kernel/signal_funnel` 计数
（磁盘 `data/signal_flow_stats.json`），第 76 轮实测 `publish_failed = 3 / candidate 1456
= 0.2060%`。比率能读，**逐笔不能归主**——哪个标的、哪条 trace_id、哪次开仓被吞了，权威日志
里零痕迹。启动期「发布早于 `services/signal_processor.py:348` 的回调注册」这个窗口正是靠
`redis_unavailable_no_callback` 这条无声出口吞掉开仓信号的：`_invoke_signal_callback:90`
在 `if not self._signal_callback:` 上直接 `return False`，一声不吭。实测普查（判据在
`scripts/ops/_r77_drop_visibility_probe.py`，本文件 import 它）：

    失败记账点 total=3  loud=1  silent=2
      line=413 redis_unavailable_no_callback  loud=False   ← 启动期窗口本体
      line=424 serialization_error            loud=True    ← 有 error 行但不点名标的
      line=440 redis_and_callback_failed      loud=False   ← Redis 抖动期整段无痕

本轮做的是**接线，不是加严**（零阈值改动、零拦截改动、零动单语义改动）：
`publish_signal` 的返回值契约一字未动（`test_drop_return_contract_unchanged` 与既有
`test_data_persistence.py::test_invoke_signal_callback_no_callback` 一起把「不得改成抛异常
或多发一次」钉住），只是让每条已经在账本上记过的丢弃在日志里也现形，并把「注册前已经吞了
几笔」在回调注册那一刻报出来。出声辅助方法 `_note_signal_drop` 只读不控流：结构性反证
`test_note_helper_is_bare_statement_never_controls_flow` 判它不得出现在任何条件/return 里。

分母与自证（#303/#309/#316/#327 常驻规则）：
- 判据只在探针里有一份，本文件不重实现；
- 探针分母自证：`read_error`/`parse_error` 为空、`func_found` 为真、
  `unresolved_stage_args` 为空，否则「无声 = 0」不可读作「没有无声出口」；
- 出声节流的可折叠恒等式 `emitted + suppressed == total` 逐原因成立；
- 落盘计数在本进程被内存沙箱接管（`funnel_sandbox`），且沙箱自己带拦截分母——
  实盘 `data/signal_flow_stats.json` 有引擎这个第二写主，mtime 不能当「我没写」的证据（#265），
  所以正证用「拦截到的事件条数」而不是磁盘变化；
- 原因词表与无声出口清单都是闭集双向棘轮：新增未登记＝红，正式修掉却不摘牌＝也红。
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import os
import warnings
from typing import Any, Dict, List, Optional

import pytest
from loguru import logger

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROBE_PATH = os.path.join(REPO, "scripts", "ops", "_r77_drop_visibility_probe.py")

SYMBOL = "BTC-USDT-SWAP"
TRACE_ID = "trace-r77-323"

NO_CB = "redis_unavailable_no_callback"
SER = "serialization_error"
REDIS_CB = "redis_and_callback_failed"


def _load_probe():
    spec = importlib.util.spec_from_file_location("_r77_drop_probe", PROBE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"#323 门禁无法加载探针: {PROBE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def probe():
    return _load_probe()


@pytest.fixture(scope="module")
def census(probe):
    return probe.analyse()


# ------------------------------------------------------------------
# 沙箱：账本计数不得在实盘盘上累加（#301/#211 同一课）
# ------------------------------------------------------------------

@pytest.fixture(autouse=True)
def funnel_sandbox(monkeypatch):
    """把 `record_signal_flow_event` 换成纯内存实现，并记录拦截到的逐笔事件。

    `publish_signal` 在函数体内 `from kernel.signal_flow_stats import ...`，所以按调用时刻
    patch 模块属性有效；shim 与实现模块两处都 patch，否则将来导入路径一换沙箱就静默失效。
    拦截计数是本用例的**分母自证**：若生产代码不再调用记账动词，`events` 会是空表，
    「零落盘」就退化成空洞读数（#303）。
    """
    import kernel.signal_flow_stats as shim
    import kernel.signal_funnel as funnel

    captured: List[Dict[str, Any]] = []
    mem = funnel.SignalFlowStats(persist_path=None)

    def _rec(stage: str, strategy: str = "", layer: str = "", reason: str = "") -> None:
        captured.append({"stage": stage, "strategy": strategy,
                         "layer": layer, "reason": reason})
        mem.record(stage, strategy=strategy, layer=layer, reason=reason)

    monkeypatch.setattr(shim, "record_signal_flow_event", _rec, raising=False)
    monkeypatch.setattr(funnel, "record_signal_flow_event", _rec, raising=False)
    yield {"events": captured, "stats": mem}


# ------------------------------------------------------------------
# 被测对象：Redis 关闭 ⇒ 走「无回调即丢弃」这条真实降级链
# ------------------------------------------------------------------

def _cache():
    from data.redis_cache import RedisCache
    return RedisCache({"redis": {"enabled": False, "host": "127.0.0.1",
                                 "port": 6379, "db": 0}})


def _signal(symbol: str = SYMBOL, trace_id: str = TRACE_ID) -> Dict[str, Any]:
    return {
        "type": "entry",
        "strategy": "probe_trend",
        "data": {"symbol": symbol, "direction": "long", "price": 50000.0,
                 "quantity": 0.01, "trace_id": trace_id},
    }


@pytest.fixture
def log_lines():
    """抓 loguru：实盘 INFO 级下 debug 等于无痕（#63 家族），所以「必须现形」按 INFO 及以上判。"""
    buffer: List[str] = []
    sink_id = logger.add(lambda message: buffer.append(str(message)), level="INFO")
    try:
        yield buffer
    finally:
        logger.remove(sink_id)


def _loud(lines: List[str], reason: str) -> List[str]:
    return [ln for ln in lines if "publish_failed" in ln and f"reason={reason}" in ln]


@pytest.fixture
def owned_loop():
    """自带事件循环并在退出时还原「当前循环」这个进程级状态（#302 的常驻课）。

    `_invoke_signal_callback` 读的是 `asyncio.get_event_loop()`——环境态而不是契约。本 venv
    3.12.4 实测：同一进程内只要先跑过一次 `asyncio.run(...)`（tests/unit 里 64 个文件这么写），
    之后 `get_event_loop()` 就抛 `RuntimeError: There is no current event loop in thread
    'MainThread'`，于是发布走 except 出口返回 False。第77轮全量回归的那一笔红就是这么来的
    （单跑绿、定点两文件复现红，证据 `docs/ops/_r77_323_session_red_repro.txt`）。
    判据不许随测试顺序变化 ⇒ 用例自己造循环、自己收尾、把原状还原回去（还原 = 与进来时一致，
    本模块因此既不读环境态，也不给后面的模块留新环境态）。
    """
    prev: Optional[asyncio.AbstractEventLoop]
    with warnings.catch_warnings():
        # 读原状用 get_event_loop()，它在新进程里会顺手建一个循环并抛弃用告警；
        # 告警不当噪声计数用（背书分母 48 条不含它），也不用它冒充「原本没有循环」。
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            prev = asyncio.get_event_loop()
        except Exception:
            prev = None
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        yield loop
    finally:
        loop.close()
        asyncio.set_event_loop(prev)


# ------------------------------------------------------------------
# 1. 启动期窗口（line=413）：无回调丢弃必须点名
# ------------------------------------------------------------------

def test_no_callback_drop_names_the_signal_in_log(log_lines):
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    assert c.publish_signal(_signal()) is False
    hits = _loud(log_lines, NO_CB)
    assert hits, (
        "#323 的判据：账本记了一次 publish_failed，日志就必须有对应的一行；"
        f"实测 INFO+ 行数={len(log_lines)}"
    )
    line = hits[-1]
    assert SYMBOL in line, f"丢弃行必须点名标的，否则运营者无法归主: {line}"
    assert TRACE_ID in line, f"丢弃行必须带 trace_id 才能接上开→平链路: {line}"


def test_drop_return_contract_unchanged(log_lines):
    """接线而不是加严：返回值语义一字未动（False＝丢弃），调用方判据不受影响。"""
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    assert c.publish_signal(_signal()) is False
    assert c._signal_callback is None


def test_success_path_still_true_and_not_reported_as_drop(log_lines, owned_loop):
    """有回调时不得冒出一条 publish_failed——否则本轮把「限频告警」做成噪声源（#232 同族）。

    这一笔改前只在「环境恰好有个可用循环」时才绿：第77轮全量回归 1 failed / 7100 passed 的
    那一条红就是它（定点复现 1 failed / 41 passed，机制见 `owned_loop` 文档）。现在按实盘
    的真实分支驱动——在**运行中的循环里**发布，走 `loop.is_running()` ⇒ `create_task` 那条，
    而不是靠 `run_until_complete` 兜底分支蒙过分母；回调真正跑过用 `seen` 自证。
    """
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    seen: List[Any] = []

    async def _cb(payload):
        seen.append(payload)

    c.set_signal_callback(_cb)

    async def _drive():
        ok = c.publish_signal(_signal())
        await asyncio.sleep(0)   # create_task 投出去的回调要一次让度才真执行
        return ok

    assert owned_loop.run_until_complete(_drive()) is True
    assert not _loud(log_lines, NO_CB), f"成功路径不得记丢弃: {log_lines}"
    assert not _loud(log_lines, REDIS_CB)
    assert len(seen) == 1, "回调没被真正调用过，则上面那条 True 是空头承诺"


def test_callback_loop_failure_is_booked_under_the_no_callback_reason(log_lines, monkeypatch):
    """标签歧义登记（#316 同族）：`redis_unavailable_no_callback` 一个字面量盖两条机制。

    `_invoke_signal_callback` 有两条 False 出口——`if not self._signal_callback`（启动期窗口
    本体）和 `except Exception`（循环故障，另有一条 `Signal callback error` ERROR 行）——
    两条都按同一个 reason 记账。判据不在此处改词表（改词表要连 `kernel/signal_funnel` 的
    账本名一起动，属 #287 那类行为批），此处只把「异常出口也会伪装成无回调」钉成常驻读数，
    并正证实盘那 108 笔的归主要靠 ERROR 行计数而不是 reason 名。
    """
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0

    async def _cb(payload):
        pass

    c.set_signal_callback(_cb)

    def _no_loop():
        raise RuntimeError("There is no current event loop in thread 'MainThread'.")

    monkeypatch.setattr(asyncio, "get_event_loop", _no_loop)
    assert c.publish_signal(_signal()) is False
    assert _loud(log_lines, NO_CB), (
        f"循环故障也被记成「无回调」——本轮读实盘 108 笔时必须知道这条同名出口存在: {log_lines}"
    )
    assert [ln for ln in log_lines if "Signal callback error" in ln], (
        "异常出口另外必有一条 ERROR 行，否则实盘上两条机制就彻底无法区分（分母自证）"
    )


# ------------------------------------------------------------------
# 2. 出声节流的可折叠恒等式
# ------------------------------------------------------------------

def test_emitted_plus_suppressed_equals_total(log_lines):
    c = _cache()
    c._DROP_LOG_INTERVAL = 3600.0  # 一个不会走完的窗：只有边沿那一条出声
    for i in range(5):
        assert c.publish_signal(_signal(trace_id=f"{TRACE_ID}-{i}")) is False
    stats = c.signal_drop_stats()
    row = stats[NO_CB]
    assert row["total"] == 5, f"5 笔丢弃必须全记上: {row}"
    assert row["emitted"] + row["suppressed"] == row["total"], (
        f"恒等式不成立则「窗内已抑制」是空头承诺: {row}"
    )
    assert row["emitted"] == 1, f"同一个原因在一个窗内只应有一条: {row}"
    assert len(_loud(log_lines, NO_CB)) == 1, (
        f"日志条数必须等于 emitted，否则计数与真实输出脱钩: {row} / {len(_loud(log_lines, NO_CB))}"
    )


def test_first_drop_is_loud_even_with_a_fresh_window(log_lines):
    """边沿触发：首笔必出声。若只按时间窗判，进程启动后第一条正好落在「刚记过」的假象里就永久无痕。"""
    c = _cache()
    c._DROP_LOG_INTERVAL = 3600.0
    assert c.publish_signal(_signal()) is False
    assert _loud(log_lines, NO_CB), "首笔丢弃静默＝启动期窗口整段无痕（#323 本体）"


def test_unsuppressed_interval_emits_every_drop(log_lines):
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    for i in range(3):
        c.publish_signal(_signal(trace_id=f"{TRACE_ID}-{i}"))
    row = c.signal_drop_stats()[NO_CB]
    assert row["total"] == 3 and row["emitted"] == 3 and row["suppressed"] == 0, (
        f"限频为 0 时逐笔必须逐笔出: {row}"
    )
    assert len(_loud(log_lines, NO_CB)) == 3


def test_each_reason_counts_separately(log_lines):
    """#316 的口径纪律：不同原因的计数不能互相代表，词表必须逐原因分列。

    两条出口分属不同分支（无回调在 Redis 关闭时、序列化在 Redis 开启时），
    所以用两个实例，而不是把 `_redis_available` 中途改来改去冒充同一条链。
    """
    a = _cache()
    a._DROP_LOG_INTERVAL = 0.0
    a.publish_signal(_signal())
    b = _cache_redis_up()
    b.publish_signal({"type": "entry", "data": {"symbol": SYMBOL, "bad": object()}})
    assert a.signal_drop_stats()[NO_CB]["total"] == 1, a.signal_drop_stats()
    assert SER not in a.signal_drop_stats(), f"无回调那条链不得记成序列化原因: {a.signal_drop_stats()}"
    assert b.signal_drop_stats()[SER]["total"] == 1, b.signal_drop_stats()
    assert NO_CB not in b.signal_drop_stats(), f"序列化那条链不得记成无回调原因: {b.signal_drop_stats()}"
    assert len(_loud(log_lines, NO_CB)) == 1 and len(_loud(log_lines, SER)) == 1


# ------------------------------------------------------------------
# 3. 另两条失败出口：serialization_error / redis_and_callback_failed
# ------------------------------------------------------------------

def _cache_redis_up():
    """序列化分支排在 Redis 可用性判断之后（`publish_signal:411`），所以只有可用时才走得到
    `json.dumps`——把标置上才测得到 serialization_error，否则会被第一条降级分支截走（本轮实测踩过）。"""
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    c._redis_available = True
    c._redis = object()  # 序列化成功之前不会被触碰
    return c


def test_serialization_failure_names_the_signal_and_keeps_the_old_error(log_lines):
    c = _cache_redis_up()
    before = len([ln for ln in log_lines if "Signal serialization failed" in ln])
    assert c.publish_signal({"type": "entry",
                             "data": {"symbol": SYMBOL, "bad": object()}}) is False
    hits = _loud(log_lines, SER)
    assert hits, f"序列化失败必须点名标的（原有 error 行不含 symbol）: {log_lines}"
    assert SYMBOL in hits[-1]
    assert len([ln for ln in log_lines if "Signal serialization failed" in ln]) > before, (
        "本轮只做加法：原有的 error 行不得被替换掉（少了它异常文本就没了）"
    )


def test_redis_publish_failure_without_callback_is_loud(log_lines):
    """line=440：Redis 抖动 → 降级回调 → 也没有回调 ⇒ 这笔信号凭空消失，改前完全无痕。"""
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    c._redis_available = True
    c._redis = object()  # 没有 publish ⇒ 抛 AttributeError ⇒ 走 except 分支
    assert c.publish_signal(_signal()) is False
    hits = _loud(log_lines, REDIS_CB)
    assert hits, (
        f"Redis 与回调双失败必须出声（#323 普查里这条 silent）: {[ln for ln in log_lines if 'publish' in ln or 'Redis' in ln]}"
    )
    assert SYMBOL in hits[-1] and TRACE_ID in hits[-1]


def test_sandbox_intercepts_the_booked_events(funnel_sandbox):
    """分母自证：沙箱必须真拦到记账事件，否则「零落盘」是空洞读数而不是隔离证明（#303）。"""
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    c.publish_signal(_signal())
    stages = [e["stage"] for e in funnel_sandbox["events"]]
    assert "candidate" in stages, (
        f"生产代码若停止调用 record_signal_flow_event，本用例必须变红而不是静默通过: {stages}"
    )
    assert "publish_failed" in stages or any(
        e["reason"] == NO_CB for e in funnel_sandbox["events"]), (
        f"失败账本条目必须存在（否则本轮判据的分子为零）: {stages}"
    )


# ------------------------------------------------------------------
# 4. 注册那一刻：把「注册前吞了几笔」报出来
# ------------------------------------------------------------------

def test_registration_reports_pre_registration_drops(log_lines):
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    for i in range(2):
        c.publish_signal(_signal(trace_id=f"{TRACE_ID}-{i}"))

    async def _cb(payload):
        pass

    c.set_signal_callback(_cb)
    reports = [ln for ln in log_lines if "回调" in ln and "注册前" in ln]
    assert reports, (
        "启动期窗口的危害必须能在注册那一刻被读出，否则运营者只能看到 0.2060% 的比率（#298 同一课）"
    )
    assert "2" in reports[-1], f"回执要给出被吞掉的笔数: {reports[-1]}"


def test_registration_with_no_prior_drop_stays_quiet(log_lines):
    c = _cache()

    async def _cb(payload):
        pass

    c.set_signal_callback(_cb)
    assert not [ln for ln in log_lines if "注册前" in ln], (
        "没有吞过信号却报「注册前丢弃」＝伪造危害（#63/#105 反向同一课）"
    )


def test_registration_report_is_edge_triggered(log_lines):
    """第二次注册不得重复播报，否则每次热注册都会翻出一条已经处理过的历史。"""
    c = _cache()
    c._DROP_LOG_INTERVAL = 0.0
    c.publish_signal(_signal())

    async def _cb(payload):
        pass

    c.set_signal_callback(_cb)
    first = len([ln for ln in log_lines if "注册前" in ln])
    c.set_signal_callback(_cb)
    assert len([ln for ln in log_lines if "注册前" in ln]) == first, (
        f"重复注册又播了一次: {first} -> {len([ln for ln in log_lines if '注册前' in ln])}"
    )


# ------------------------------------------------------------------
# 5. 只读出口
# ------------------------------------------------------------------

def test_signal_drop_stats_is_read_only_and_folds(log_lines):
    c = _cache()
    c._DROP_LOG_INTERVAL = 3600.0
    c.publish_signal(_signal())
    stats = c.signal_drop_stats()
    assert isinstance(stats, dict) and NO_CB in stats
    stats[NO_CB]["total"] = 999  # 消费方拿到的必须是副本
    assert c.signal_drop_stats()[NO_CB]["total"] == 1, (
        "只读出口若返回内部引用，看板一次读取就能改掉丢弃计数（#294 同族的「读即写」）"
    )


# ------------------------------------------------------------------
# 6. 出声旁路不得改变返回契约（骨架构造正证）
# ------------------------------------------------------------------

def test_skeleton_instance_still_returns_false_and_stays_loud(log_lines):
    """`RedisCache.__new__` 构造（不跑 `__init__`）也必须退 False 且出声，不得抛。

    本轮邻居批实测抓到的自身回归：`tests/unit/test_signal_flow_stats.py:55` 用
    `RedisCache.__new__(RedisCache)` 只塞 `_redis_available/_signal_prefix`，我新加的
    `with self._cache_lock` 在那个实例上是 `AttributeError`——于是「记账不出声」的修复
    把 `publish_signal` 的 fail-closed 返回值换成了异常，等于在实盘发布路径上加了一道
    拦截（#323 的承诺是「接线而不是加严」）。判据不是把邻居测试改掉迁就我的代码，
    而是让出声在结构上做不到改契约：锁与计数表都有类级默认槽，实例首次用到时在锁内补建。
    分母自证：本用例同时要求出声行出现——「不抛」若靠吞异常实现，这里就会红。
    """
    from data.redis_cache import RedisCache

    cache = RedisCache.__new__(RedisCache)
    cache._redis_available = True          # 有「redis」但没有发布能力 → 走序列化/发布分支
    cache._signal_prefix = "signal:"
    cache._DROP_LOG_INTERVAL = 0.0
    assert cache.publish_signal({"strategy_name": "trend", "bad": object()}) is False, (
        "骨架构造下返回值不是 False ⇒ 出声旁路改动了 publish_signal 的 fail-closed 契约"
    )
    assert _loud(log_lines, SER), (
        "旁路若靠吞异常保持返回值，#323 要的点名就没了（回到「账本有数、日志无痕」）: "
        f"INFO+ 行数={len(log_lines)}"
    )
    assert cache.signal_drop_stats()[SER]["total"] == 1, (
        "补建的计数必须落在实例上，不能写进类级共享字典（#302 串用同一课）"
    )
    other = RedisCache.__new__(RedisCache)
    assert other.signal_drop_stats() == {}, (
        f"另一个骨架实例读到了计数 ⇒ 状态挂在类上: {other.signal_drop_stats()}"
    )


# ------------------------------------------------------------------
# 7. 静态常驻：判据来自探针，本文件不重实现
# ------------------------------------------------------------------

def test_probe_denominator_self_proves(census):
    assert census["read_error"] is None and census["parse_error"] is None, (
        f"读不到/解析失败时任何「无声=0」都不可读作「没有无声出口」: {census}"
    )
    assert census["func_found"] is True, f"目标函数不存在则整条判据空洞: {census['path']}"
    assert census["denominator_complete"] is True, (
        f"阶段实参判不出来的记账点数={len(census['unresolved_stage_args'])}，"
        f"分母有洞 ⇒ 本轮判词不可成立: {census['unresolved_stage_args']}"
    )
    assert census["failure_booked_total"] == 3, (
        f"失败记账点分母变化必须重测（本轮结论建立在 3 条之上）: {census['failure_booked_total']}"
    )


#: 第 77 轮 #323 收口时的「记账但不出声」闭集：全部收口 ⇒ 空集。
#: 双向棘轮：新增无声出口 ⇒ 红；把它修掉却仍登记在册 ⇒ 也红（必须正式摘牌）。
#: 改前实测（`docs/ops/_r77_323_pre_fix_census.txt`）为
#: `{(data/redis_cache.py, redis_unavailable_no_callback), (data/redis_cache.py, redis_and_callback_failed)}`。
SILENT_REGISTRY_R77: set = set()


def test_silent_booking_registry_is_a_closed_set_two_way(census, probe):
    measured = probe.silent_booking_keys(census)
    assert measured == SILENT_REGISTRY_R77, (
        "无声出口集合发生变化：新增 ⇒ 未登记（红）；修掉 ⇒ 必须在此正式摘牌（红）。"
        f"\n  新增: {probe.sorted_keys(measured - SILENT_REGISTRY_R77)}"
        f"\n  已消失: {probe.sorted_keys(SILENT_REGISTRY_R77 - measured)}"
    )
    assert len(census["loud_bookings"]) + len(census["silent_bookings"]) \
        == census["failure_booked_total"], (
        f"出声/无声两桶必须折叠回分母: {len(census['loud_bookings'])} + "
        f"{len(census['silent_bookings'])} != {census['failure_booked_total']}"
    )


def test_failure_reason_registry_is_a_closed_set_two_way(census, probe):
    measured = probe.reason_registry(census)
    assert measured == probe.FAILURE_REASONS_R77, (
        f"失败原因词表必须与登记册同源（新增要配正证，消失要正式摘牌）："
        f"\n  新增: {sorted(measured - probe.FAILURE_REASONS_R77)}"
        f"\n  已消失: {sorted(probe.FAILURE_REASONS_R77 - measured)}"
    )
    assert measured == {NO_CB, SER, REDIS_CB}, (
        f"本文件的三个用例各自对应一条原因，对不上就说明用例与判据分叉: {sorted(measured)}"
    )


def test_emitted_helper_declaration_is_true(probe):
    """`DECLARED_EMIT_HELPERS` 是声明不是猜测：声明了就必须「定义了且真会出声」。"""
    ha = probe.helper_audit()
    assert ha["undeclared"] == [], f"登记为出声出口的辅助方法不存在（判据会把已出声读成无声）: {ha}"
    assert ha["duplicate_defs"] == [], f"同名重复定义会让「哪一份在跑」变成随机: {ha}"
    for name, info in ha["helpers"].items():
        assert info["defined"] == 1 and info["loud"] is True, (
            f"{name} 必须定义恰好一次且体内真有 logger 调用: {info}"
        )


def test_probe_is_falsifiable_not_hollow(tmp_path, probe):
    """正证：合成「记账不出声」与「记账且出声」两份源码，判据必须一抓一放（#303/#309）。"""
    demo = probe.falsifiable_demo(str(tmp_path))
    assert demo["caught_one"] is True, (
        f"判据抓不到合成的无声出口 ⇒ 它是空洞谓词，「无声=0」不可信: {demo['silent']}"
    )
    assert demo["released_one"] is True, (
        f"判据把已出声的记账也抓成无声 ⇒ 它会永远变红并被摘除: {demo['loud']}"
    )
    assert demo["denominators"] == {"silent_booked": 1, "loud_booked": 1}, (
        f"两份合成源码的记账分母必须都是 1，否则一抓一放不是同一口径: {demo['denominators']}"
    )


def test_note_helper_is_bare_statement_never_controls_flow():
    """结构性反证「接线不是加严」：`_note_signal_drop` 的调用点只能是独立语句，
    不得出现在 if 条件、return、赋值右侧——否则可见性改动就顺手改了控制流。

    判据必须是「最近的**语句**祖先」而不是「任何包含它的语句」：`ast.walk` 会把外层的
    If/Try 也交出来，按后者判会把三处合规的独立语句一起判红（本轮实测踩过）。
    """
    from data import redis_cache as rc
    with open(rc.__file__, "r", encoding="utf-8-sig") as fh:
        src = fh.read()
    tree = ast.parse(src)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "publish_signal"), None)
    assert fn is not None, "publish_signal 不存在则本用例形同虚设"

    parents: Dict[ast.AST, ast.AST] = {}
    for node in ast.walk(fn):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_note_signal_drop"]
    assert len(calls) == 3, (
        f"三条失败出口必须各有且仅有一处出声调用（本轮结论建立在 3 之上）: 实测 {len(calls)}"
    )
    bad = []
    for call in calls:
        node = parents.get(call)
        while node is not None and not isinstance(node, ast.stmt):
            node = parents.get(node)
        if not isinstance(node, ast.Expr):
            bad.append((call.lineno, type(node).__name__ if node else "orphan"))
    assert not bad, (
        f"可见性辅助不得改变控制流，实测这些调用点的最内层语句宿主不是独立表达式: {bad}"
    )
