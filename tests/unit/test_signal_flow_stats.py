from core.signal_flow_stats import SignalFlowStats, get_signal_flow_stats
from kernel.signal_funnel import FUNNEL_STAGES, GATE_LAYERS


def test_signal_flow_stats_tracks_stages_and_rejections_by_dimension():
    stats = SignalFlowStats()
    stats.record("candidate", strategy="trend")
    stats.record("published", strategy="trend")
    stats.record(
        "signal_rejected",
        strategy="trend",
        layer="regime_gate",
        reason="range_regime",
    )
    stats.record("exchange_open_accepted", strategy="trend")

    snapshot = stats.snapshot()

    assert snapshot["totals"] == {
        "candidate": 1,
        "published": 1,
        "signal_rejected": 1,
        "exchange_open_accepted": 1,
    }
    assert snapshot["by_strategy"]["trend"]["published"] == 1
    assert snapshot["rejections"]["by_layer"]["regime_gate"] == 1
    assert snapshot["rejections"]["by_reason"]["range_regime"] == 1
    assert snapshot["rejections"]["by_strategy"]["trend"]["regime_gate"] == 1
    assert snapshot["rejections"]["by_strategy_reason"]["trend"]["range_regime"] == 1


def test_redis_publish_records_candidate_and_published():
    from data.redis_cache import RedisCache

    cache = RedisCache.__new__(RedisCache)
    cache._redis_available = True
    cache._signal_prefix = "signal:"

    class _Publisher:
        @staticmethod
        def publish(channel, message):
            return 1

    cache._redis = _Publisher()
    before = get_signal_flow_stats()["totals"].copy()

    assert cache.publish_signal({"strategy_name": "trend"}) is True

    after = get_signal_flow_stats()["totals"]
    assert after["candidate"] - before.get("candidate", 0) == 1
    assert after["published"] - before.get("published", 0) == 1


def test_redis_publish_records_serialization_failure():
    from data.redis_cache import RedisCache

    cache = RedisCache.__new__(RedisCache)
    cache._redis_available = True
    cache._signal_prefix = "signal:"
    before = get_signal_flow_stats()["totals"].copy()

    assert cache.publish_signal({"strategy_name": "trend", "bad": object()}) is False

    after = get_signal_flow_stats()["totals"]
    assert after["candidate"] - before.get("candidate", 0) == 1
    assert after["publish_failed"] - before.get("publish_failed", 0) == 1


def test_signal_processor_dead_letter_records_layer_and_reason():
    from services.signal_processor import SignalProcessor

    processor = SignalProcessor.__new__(SignalProcessor)
    processor._dead_letters = []
    processor._max_dead_letters = 10
    processor._event_bus = None
    before = get_signal_flow_stats()["totals"].get("signal_rejected", 0)

    processor._push_dead_letter(
        {"trace_id": "signal-1", "strategy_name": "trend"},
        "regime_gate:range regime blocks trend",
        layer="regime_gate",
        reason_code="range_bound",
    )

    snapshot = get_signal_flow_stats()
    assert snapshot["totals"]["signal_rejected"] - before == 1
    assert snapshot["rejections"]["by_strategy"]["trend"]["regime_gate"] >= 1


def test_strategy_filter_metric_records_source_rejection():
    from strategies.strategy_enterprise import EnterpriseStrategyMixin

    before = get_signal_flow_stats()["totals"].get("source_rejected", 0)

    EnterpriseStrategyMixin._record_signal_filter_metric(
        "trend_gate_rejected_total", {"reason": "min_confirmation"}
    )

    snapshot = get_signal_flow_stats()
    assert snapshot["totals"]["source_rejected"] - before == 1
    assert snapshot["rejections"]["by_layer"]["strategy_gate"] >= 1


def test_order_rejection_event_records_execution_layer():
    from execution.order_executor import OrderExecutor
    from core.unified_layer import EventType

    executor = OrderExecutor.__new__(OrderExecutor)
    executor._event_bus = None
    before = get_signal_flow_stats()["totals"].get("order_rejected", 0)

    executor._publish_event(EventType.ORDER_REJECTED, {
        "strategy_name": "grid",
        "layer": "trade_cost",
        "reason_code": "insufficient_volatility",
    })

    snapshot = get_signal_flow_stats()
    assert snapshot["totals"]["order_rejected"] - before == 1
    assert snapshot["rejections"]["by_layer"]["trade_cost"] >= 1


def test_persist_replay_accumulates_counts_across_instances(tmp_path):
    import atexit
    import json

    path = str(tmp_path / "stats.json")
    first = SignalFlowStats(persist_path=path)
    first.record("candidate", strategy="trend")
    first.record("signal_rejected", strategy="trend", layer="regime_gate", reason="range_regime")
    first.flush()
    atexit.unregister(first.flush)

    payload = json.loads((tmp_path / "stats.json").read_text(encoding="utf-8"))
    assert payload["totals"]["candidate"] == 1
    assert "updated_at" not in payload  # 运行态字段不落盘

    second = SignalFlowStats(persist_path=path)
    atexit.unregister(second.flush)
    snapshot = second.snapshot()
    assert snapshot["totals"]["candidate"] == 1
    assert snapshot["totals"]["signal_rejected"] == 1
    assert snapshot["rejections"]["by_layer"]["regime_gate"] == 1
    assert snapshot["rejections"]["by_strategy_reason"]["trend"]["range_regime"] == 1

    second.record("candidate", strategy="trend")
    assert second.snapshot()["totals"]["candidate"] == 2


def test_corrupt_persist_file_fails_open_and_recovers(tmp_path):
    import atexit
    import json

    path = tmp_path / "stats.json"
    path.write_text("{not valid json", encoding="utf-8")

    stats = SignalFlowStats(persist_path=str(path))
    atexit.unregister(stats.flush)
    assert stats.snapshot()["totals"] == {}

    stats.record("candidate", strategy="grid")
    stats.flush()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["totals"]["candidate"] == 1


def test_memory_only_instance_never_touches_disk():
    stats = SignalFlowStats()
    stats.record("candidate", strategy="trend")
    stats.flush()  # 无 persist_path：空操作且不抛异常
    assert stats._persist_path is None
    assert stats.snapshot()["totals"]["candidate"] == 1


def test_funnel_section_follows_declared_stage_order():
    stats = SignalFlowStats()
    stats.record("exchange_open_accepted")
    stats.record("candidate")
    stats.record("custom_probe")  # 未声明 stage 按字母序追加在声明段之后

    funnel = stats.snapshot()["funnel"]
    stages = [entry["stage"] for entry in funnel]
    assert stages[: len(FUNNEL_STAGES)] == list(FUNNEL_STAGES)
    assert stages[-1] == "custom_probe"
    counts = {entry["stage"]: entry["count"] for entry in funnel}
    assert counts["candidate"] == 1
    assert counts["exchange_open_accepted"] == 1
    assert counts["custom_probe"] == 1


def test_rejections_by_layer_follows_declared_gate_order():
    stats = SignalFlowStats()
    stats.record("signal_rejected", layer="risk_gate")
    stats.record("signal_rejected", layer="dedup")
    stats.record("signal_rejected", layer="unknown_layer_b")
    stats.record("signal_rejected", layer="unknown_layer_a")

    keys = list(stats.snapshot()["rejections"]["by_layer"])
    assert keys[0] == "dedup"  # GATE_LAYERS 声明序中 dedup 在 risk_gate 之前
    assert keys[1] == "risk_gate"
    assert keys[2:] == ["unknown_layer_a", "unknown_layer_b"]  # 未声明 layer 按字母序


def test_dirty_threshold_triggers_auto_flush(tmp_path):
    import atexit
    import json

    path = tmp_path / "stats.json"
    stats = SignalFlowStats(persist_path=str(path))
    atexit.unregister(stats.flush)
    stats._last_flush = -100.0  # 强制越过最小落盘间隔
    assert not path.exists()

    for _ in range(25):
        stats.record("candidate")

    assert path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["totals"]["candidate"] == 25
    assert stats._dirty == 0