"""StaleDataDetector 死实体清理回归测试。

背景：已成交/撤销的旧订单掉出同步窗口后永远不会再被 touch，原实现只标记
不移除，导致死实体无限滞留（实测 35 分钟累计 5.2 万次 stale 计数、101 个
死订单 ID），每周期刷告警且内存单调增长。修复：失联超过 max_tracked_age_sec
的实体从全部索引中清除。
"""
import time

from core.enterprise_sync import StaleDataDetector


def _detector(**overrides):
    cfg = {"stale_alert_threshold": 3, "max_tracked_age_sec": 3600.0}
    cfg.update(overrides)
    return StaleDataDetector(cfg)


def test_dead_entity_pruned_after_max_age():
    """失联超过 max_tracked_age_sec 的实体从全部索引移除，不再告警。"""
    d = _detector(max_tracked_age_sec=100.0)
    d.register_entity("dead-order-1", ttl_seconds=10.0)
    # 模拟该实体 200 秒未更新（超过 100s 清理阈值）
    d._timestamps["dead-order-1"] = time.time() - 200.0

    stale = d.check_stale()
    assert "dead-order-1" not in stale
    assert "dead-order-1" not in d._timestamps
    assert "dead-order-1" not in d._ttl_map
    assert "dead-order-1" not in d._stale_counts
    assert not d.is_invalidated("dead-order-1")
    # 再次检查也不会复活
    assert d.check_stale() == []
    assert d.get_alert_entities() == []


def test_recently_stale_entity_kept_and_alerted():
    """过期但未达清理阈值的实体保持原行为：计数累加 + 告警。"""
    d = _detector(max_tracked_age_sec=3600.0)
    d.register_entity("live-order-1", ttl_seconds=10.0)
    d._timestamps["live-order-1"] = time.time() - 30.0  # 过期 30s，远低于 1h 清理阈值

    for _ in range(3):
        stale = d.check_stale()
    assert "live-order-1" in stale
    assert "live-order-1" in d._timestamps
    assert "live-order-1" in d.get_alert_entities()


def test_touch_revives_entity_before_prune():
    """清理阈值内被 touch 的实体恢复正常，不被误清。"""
    d = _detector(max_tracked_age_sec=100.0)
    d.register_entity("order-x", ttl_seconds=10.0)
    d._timestamps["order-x"] = time.time() - 50.0  # 过期但未达 100s 阈值
    d.touch("order-x")

    assert d.check_stale() == []
    assert "order-x" in d._timestamps


def test_prune_clears_invalidated_flag():
    """死实体同时从 _invalidated 集合移除，避免失效标记泄漏。"""
    d = _detector(max_tracked_age_sec=100.0)
    d.register_entity("dead-order-2", ttl_seconds=10.0)
    d._timestamps["dead-order-2"] = time.time() - 50.0
    d.check_stale()  # 触发 invalidated 标记
    assert d.is_invalidated("dead-order-2")

    d._timestamps["dead-order-2"] = time.time() - 200.0
    d.check_stale()  # 达清理阈值
    assert not d.is_invalidated("dead-order-2")
    assert "dead-order-2" not in d._timestamps
