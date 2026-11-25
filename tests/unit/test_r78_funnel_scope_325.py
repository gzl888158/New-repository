"""第 78 轮 台账#325 常驻门禁：漏斗快照的口径必须诚实。

改前红证（`docs/ops/_r78_pre_fix_red.txt`）钉住三件事：
  1. `snapshot()["scope"]` 印的是 `current_process`，而 `__init__` 只要给了 persist_path
     就 `_load()` 回放历史计数（kernel/signal_funnel.py:83-84,87）——字段在说谎。
     实盘实证见 `docs/ops/_r77_323_live_window_proof.txt` §3：进程上线 2h32m 应持 ≈465，
     盘上是 30,800（66×）。
  2. 一个**只读过**的进程退出时会把「它启动那一刻回放到的旧存量」整份盖回盘上
     （`atexit.register(self.flush)` + `_flush_locked` 无条件 `os.replace`），
     即 last-writer-wins 会吃掉别的进程在这之后写的增量——这是真丢数，不是读数难看。
  3. 盘上没有任何「本进程窗口」量，所以「存量」和「速率」在磁盘上无法区分
     （第 77 轮我自己就把存量比当成了窗速率）。

判据全部走模块导出的谓词/常量，不在测试里重写第二把尺（常驻规则）。
"""

import os
from typing import Any, Dict, List

import pytest

import kernel.signal_funnel as funnel


@pytest.fixture(autouse=True)
def _isolate_module_singleton():
    """本文件的用例只测局部实例，绝不碰生产单例 `_stats` 的盘（#301 同一课）。

    分母自证：用例结束后 `_stats._persist_path` 仍是生产值且盘未被本轮改动。
    """
    prod = funnel._stats
    yield
    assert funnel._stats is prod, "生产单例被换掉了，后面的读数就不可信"


def _fresh(tmp_path, name="stats.json") -> Dict[str, Any]:
    return funnel.SignalFlowStats(persist_path=str(tmp_path / name))


# ------------------------------------------------------------------
# 1. scope 字段诚实化
# ------------------------------------------------------------------

def test_scope_literal_is_the_declared_one_not_current_process(tmp_path):
    """落盘实例的 scope 必须等于模块自己声明的口径常量，且不得再宣称「本进程」。"""
    stats = _fresh(tmp_path)
    stats.record("candidate", strategy="trend")
    snap = stats.snapshot()

    for name in ("SCOPE_LABEL_REPLAYED", "SCOPE_LABEL_PROCESS"):
        assert name in vars(funnel), (
            f"没有导出 {name} ⇒ scope 是写死的字面量，判据无尺可量（#313 常驻规则）"
        )
    assert snap["scope"] == funnel.SCOPE_LABEL_REPLAYED, (
        f"scope 与模块声明不一致: got={snap['scope']!r} want={funnel.SCOPE_LABEL_REPLAYED!r}"
    )
    assert snap["scope"] != "current_process", (
        "带 persist_path 的实例会 `_load()` 回放历史计数，再印 current_process 就是假字段"
    )


def test_memory_only_instance_is_the_only_current_process_scope(tmp_path):
    """persist_path=None 才是真的本进程口径；两种口径必须可区分，不能共用一个词。"""
    mem = funnel.SignalFlowStats(persist_path=None)
    mem.record("candidate", strategy="trend")
    disk = _fresh(tmp_path)
    disk.record("candidate", strategy="trend")

    scopes = {"mem": mem.snapshot()["scope"], "disk": disk.snapshot()["scope"]}
    assert scopes["mem"] != scopes["disk"], f"两种口径共用同一个词，读数无法归因: {scopes}"
    assert scopes["mem"] == funnel.SCOPE_LABEL_PROCESS, (
        f"内存实例口径应为 {funnel.SCOPE_LABEL_PROCESS!r}, got {scopes['mem']!r}"
    )


# ------------------------------------------------------------------
# 2. 存量 / 本窗可分：since_boot 与回放起点
# ------------------------------------------------------------------

def test_since_boot_splits_stock_from_window_rate(tmp_path):
    """跨重启回放后，快照必须同时给出累积存量与本进程增量（第 77 轮那条误判的根治）。"""
    first = _fresh(tmp_path)
    for _ in range(3):
        first.record("candidate", strategy="trend")
    first.flush()
    assert first.snapshot()["totals"]["candidate"] == 3, "前置条件：第一次落盘应有 3"

    second = _fresh(tmp_path)                      # 启动回放 → 存量 3
    second.record("candidate", strategy="trend")   # 本进程只贡献 1
    snap = second.snapshot()

    assert snap["totals"]["candidate"] == 4, f"存量应跨重启累积: {snap['totals']}"
    assert "since_boot" in snap, "没有 since_boot ⇒ 盘上只有存量，速率无从算起"
    assert snap["since_boot"]["candidate"] == 1, (
        f"本窗增量算错: {snap['since_boot']}（totals 是 4，回放起点是 3）"
    )
    assert snap["replayed_from_disk"] is True, "明明回放了却报 False ⇒ 归因会被读反"
    fresh = funnel.SignalFlowStats(persist_path=str(tmp_path / "brand_new.json"))
    assert fresh.snapshot()["replayed_from_disk"] is False, (
        "首次启动没有可回放的盘，replayed 必须是 False（否则「回放」成了恒真判据）"
    )


def test_snapshot_exposes_writer_identity_and_flush_denominator(tmp_path):
    """mtime 停更只能证明「自上次落盘以来 < 阈值笔」，所以阈值本身必须落在盘上可读。"""
    stats = _fresh(tmp_path)
    stats.record("candidate", strategy="trend")
    snap = stats.snapshot()

    for key in ("persist_path", "writer_pid", "flush_threshold"):
        assert key in snap, f"缺 {key} ⇒ 读盘方无法判断这条读数是谁写的、多久才会再写"
    assert snap["writer_pid"] == os.getpid(), "写主 pid 不是本进程 ⇒ 身份串用（#302 同族）"
    assert snap["flush_threshold"] == funnel._FLUSH_EVERY, (
        f"落盘阈值分母应与实现同源: {snap['flush_threshold']} != {funnel._FLUSH_EVERY}"
    )


# ------------------------------------------------------------------
# 3. 只读进程不得吃掉别的进程的增量（真丢数）
# ------------------------------------------------------------------

def test_reader_process_flush_does_not_clobber_newer_data(tmp_path):
    """引擎写了 10 笔，一个只读过的进程退出时把它盖回 5 笔 —— 这就是 last-writer-wins 的代价。

    正证形式：让 reader 在 writer 第二次落盘之后再 `flush()`（`atexit` 走的就是这条路），
    然后重开实例读盘。修前红＝回到 5；修后绿＝仍是 10。
    """
    writer = _fresh(tmp_path)
    for _ in range(5):
        writer.record("candidate", strategy="trend")
    writer.flush()

    reader = _fresh(tmp_path)              # 回放到 5，此后自己一笔没记
    for _ in range(5):
        writer.record("candidate", strategy="trend")
    writer.flush()                          # 盘上现在是 10
    assert _disk_totals(tmp_path)["candidate"] == 10, "前置条件：writer 第二次落盘应为 10"

    reader.flush()                          # 只读进程的退出钩子
    after = _disk_totals(tmp_path)
    assert after["candidate"] == 10, (
        f"只读进程把盘盖回旧存量，丢了 {10 - after['candidate']} 笔增量: {after}"
    )

    reopened = _fresh(tmp_path)
    assert reopened.snapshot()["totals"]["candidate"] == 10, "重开读数与盘不一致"


def _disk_totals(tmp_path) -> Dict[str, int]:
    import json

    with open(tmp_path / "stats.json", encoding="utf-8") as f:
        return json.load(f)["totals"]


# ------------------------------------------------------------------
# 4. 台账#333：发布三段（candidate/published/publish_failed）的策略归属
# ------------------------------------------------------------------

LIVE_PAYLOAD_KEYS: List[str] = [
    "trace_id", "symbol", "signal_type", "price", "quantity", "weight", "level",
    "source", "reason", "timestamp", "strategy_id", "metadata",
]


def test_strategy_key_resolution_covers_the_live_payload(tmp_path):
    """实盘载荷带的是 `strategy_id`（orchestration/scheduler/_signal_pipeline.py:466-479），

    而 `publish_signal` 原先只认 `strategy_name` / `strategy` ⇒ 三段发布计数永远进不了
    `by_strategy`（实盘读数见 `docs/ops/_r78_blackout_incident.txt` 附带的普查：
    candidate 32,479 / published 32,365 / publish_failed 108 三个阶段的归属率均为 **0.0%**，
    而 received/source_rejected/signal_rejected 等为 100.0%）。
    词表同源的证据：`core/signal_generator.py:1410` 就是 `strategy_name = signal.strategy_id or …`。
    """
    from data.redis_cache import resolve_signal_strategy

    named = {"strategy_name": "trend", "strategy_id": "ignored"}
    legacy = {"strategy": "grid"}
    live = {"strategy_id": "scalping"}
    empty: Dict[str, Any] = {}

    assert resolve_signal_strategy(named) == "trend"
    assert resolve_signal_strategy(legacy) == "grid"
    assert resolve_signal_strategy(live) == "scalping", (
        "实盘真实载荷的形状解析不出策略名 ⇒ 台账#333 的 0.0% 归属率就是这么来的"
    )
    assert resolve_signal_strategy(empty) == "", "三键皆无必须退化成空串（不得编一个假名字）"

    # 键序即判据：strategy_name 优先，不能被 strategy_id 抢走（防止同名不同源被混计）
    assert resolve_signal_strategy({"strategy_name": "a", "strategy_id": "b"}) == "a"


def test_publish_candidate_event_carries_strategy(tmp_path, monkeypatch):
    """端到端：用实盘载荷形状走一次 publish_signal，`by_strategy` 必须出现该策略。"""
    events: List[Dict[str, Any]] = []
    mem = funnel.SignalFlowStats(persist_path=None)
    import kernel.signal_flow_stats as shim

    def _rec(stage: str, strategy: str = "", layer: str = "", reason: str = "") -> None:
        events.append({"stage": stage, "strategy": strategy, "reason": reason})
        mem.record(stage, strategy=strategy, layer=layer, reason=reason)

    monkeypatch.setattr(shim, "record_signal_flow_event", _rec, raising=False)
    monkeypatch.setattr(funnel, "record_signal_flow_event", _rec, raising=False)

    from data.redis_cache import RedisCache

    cache = RedisCache({"redis": {"enabled": False, "host": "127.0.0.1",
                                  "port": 6379, "db": 0}})
    cache._DROP_LOG_INTERVAL = 0.0
    payload = {k: None for k in LIVE_PAYLOAD_KEYS}
    payload.update({"symbol": "XRP-USDT-SWAP", "strategy_id": "trend",
                    "trace_id": "t-r78", "signal_type": "entry"})
    cache.publish_signal(dict(payload))

    assert events, "一个事件都没记 ⇒ 本用例的分母塌成 0（常驻规则：分母喂空即红）"
    assert [e["stage"] for e in events][0] == "candidate", f"首条应为 candidate: {events}"
    assert all(e["strategy"] == "trend" for e in events), (
        f"发布三段仍无策略归属（台账#333 未修）: {events}"
    )
    assert mem.snapshot()["by_strategy"].get("trend", {}).get("candidate") == 1, (
        f"by_strategy 没有出现 trend: {mem.snapshot()['by_strategy']}"
    )
