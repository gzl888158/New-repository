# -*- coding: utf-8 -*-
"""#252：自适应「下发面」回执诚实化 ＋ 阈值放松「拒绝理由快照」落盘。

判据全部来自 11-23 实盘测量（`scripts/ops/_r54_adaptive_probe.py` C/E 节）：

* 当天「Adaptive strategy parameter applied」11 条里，`ema_trend` /
  `donchian_breakout` / `spot_grid` 恒为 `runtime_changed=False`，而
  `grid` / `scalping` 为 True。旧日志只有这一个布尔位，无法区分
  「实例没注册」「实例没有热更新 API」「实例根本没有这个参数」「本来就一致」，
  也读不到实例改前/改后的真实取值。
* 同一天「Signal-threshold relaxation skipped」12309 条，但
  `data/capital_utilization_state.json` 里的 `signal_threshold_adaptation`
  恒为 `len=0`。机制：`_check_capital_utilization` 每 30 s 整体重建
  `self._capital_utilization`，而 `_persist_utilization_state()` 发生在
  `_optimize_idle_cash_allocation()`（决策写入点）之前——快照结构性恒空。

本轮**只改可审计性，不改下发语义**：哪些策略能真正收到热更新、要不要给
缺 API 的策略补上（方向＝新增放宽可达），留给操作者决策。
"""

from types import SimpleNamespace
from unittest.mock import Mock

import json
import os

import pytest

from risk.adaptive_controller import AdaptiveController


def _controller(instances=None, *, strategies=("scalping",), current=0.35):
    controller = AdaptiveController.__new__(AdaptiveController)
    controller.config = {
        "strategies": {name: {"min_signal_quality": current} for name in strategies}
    }
    controller._locked_params = {}
    controller._initial_signal_quality = {name: current for name in strategies}
    controller._signal_quality_floor = {name: 0.10 for name in strategies}
    controller._signal_relaxation_min_samples = 3
    controller._capital_utilization = {}
    controller._target_utilization = 0.6
    controller._strategy_optimizer = SimpleNamespace(
        _strategy_instances=dict(instances or {})
    )
    controller._get_enabled_strategy_names = lambda: list(strategies)
    controller._signal_rejection_snapshot_provider = lambda: {
        "rejections": {
            "by_strategy_reason": {
                name: {"order_book_liquidity_insufficient": 9} for name in strategies
            }
        }
    }
    # 让记账落到内存＋tmp，不碰实盘 data/
    controller._tuning_ledger = []
    controller._tuning_cooldown = {}
    return controller


def _writable_ledger(controller, tmp_path):
    controller._tuning_ledger_path_cache = str(tmp_path / "adaptive_tuning_ledger.json")
    return controller


def _cooperative_instance(value):
    """grid / scalping / trend 的形状：有热更新 API，也有该属性。"""
    instance = SimpleNamespace(_min_signal_quality=value)
    instance.apply_param_update = Mock(
        side_effect=lambda params: setattr(
            instance, "_min_signal_quality", params["min_signal_quality"]
        )
    )
    return instance


def _no_api_instance(value):
    """ema_trend / donchian_breakout 的形状：读该属性，但没有热更新 API。"""
    return SimpleNamespace(_min_signal_quality=value)


def _ignoring_instance():
    """spot_grid 的形状：有热更新 API，但既无该属性也不认这个键。"""
    return SimpleNamespace(_grid_count_min=4, apply_param_update=Mock(return_value=[]))


# ── A. 下发回执必须说清「到底改到了谁」 ─────────────────────────────────

def test_dispatch_receipt_says_applied_when_instance_actually_moves(tmp_path):
    instance = _cooperative_instance(0.35)
    controller = _writable_ledger(_controller({"scalping": instance}), tmp_path)

    assert controller._apply_adaptive_signal_quality("scalping", 0.45, "engine") is True

    row = controller._tuning_ledger[-1]
    assert row["runtime"]["outcome"] == "applied"
    assert row["runtime"]["attr_before"] == pytest.approx(0.35)
    assert row["runtime"]["attr_after"] == pytest.approx(0.45)


def test_dispatch_receipt_distinguishes_unregistered_instance(tmp_path):
    controller = _writable_ledger(_controller({}), tmp_path)

    assert controller._apply_adaptive_signal_quality("scalping", 0.45, "engine") is True

    row = controller._tuning_ledger[-1]
    assert row["runtime"]["outcome"] == "no_instance"
    assert row["runtime"]["instance_found"] is False


def test_dispatch_receipt_distinguishes_instance_without_hot_update_api(tmp_path):
    """实盘 ema_trend / donchian_breakout 的真实形状（今天各 1–2 条被记成 runtime_changed=False）。"""
    instance = _no_api_instance(0.35)
    controller = _writable_ledger(_controller({"scalping": instance}), tmp_path)

    assert controller._apply_adaptive_signal_quality("scalping", 0.45, "engine") is True

    row = controller._tuning_ledger[-1]
    assert row["runtime"]["outcome"] == "no_hot_update_api"
    assert row["runtime"]["hot_update_api"] is False
    assert row["runtime"]["attr_after"] is None, "没改成功就不能报出改后值"
    assert instance._min_signal_quality == 0.35, "回执诚实化不得顺带改写实盘实例"


def test_dispatch_receipt_distinguishes_key_ignored_by_instance(tmp_path):
    """实盘 spot_grid 的真实形状：API 在、但这个键它不认。"""
    instance = _ignoring_instance()
    controller = _writable_ledger(_controller({"scalping": instance}), tmp_path)

    assert controller._apply_adaptive_signal_quality("scalping", 0.45, "engine") is True

    row = controller._tuning_ledger[-1]
    assert row["runtime"]["outcome"] == "key_ignored"
    assert row["runtime"]["attr_before"] is None
    assert row["runtime"]["attr_after"] is None


def test_dispatch_receipt_reports_apply_failure_and_keeps_going(tmp_path):
    """一个实例抛异常不得吞掉同批次其余策略的下发与回执。"""
    boom = SimpleNamespace(_min_signal_quality=0.35)
    boom.apply_param_update = Mock(side_effect=RuntimeError("instance exploded"))
    second = _cooperative_instance(0.35)
    controller = _controller({"scalping": boom, "trend": second}, strategies=("scalping", "trend"))
    _writable_ledger(controller, tmp_path)

    controller._apply_engine_signal_relaxation(-0.10)

    rows = {row["strategy"]: row for row in controller._tuning_ledger}
    assert rows["scalping"]["runtime"]["outcome"].startswith("apply_failed:")
    assert rows["trend"]["runtime"]["outcome"] == "applied", "同批次后续策略必须仍被下发"
    assert second._min_signal_quality == pytest.approx(0.45)


def test_dispatch_receipt_reports_already_in_sync(tmp_path):
    """config 落后、实例已一致：回执要能区分「重新同步」与「真的改动」。"""
    instance = _cooperative_instance(0.45)
    controller = _writable_ledger(_controller({"scalping": instance}, current=0.35), tmp_path)

    assert controller._apply_adaptive_signal_quality("scalping", 0.45, "engine") is True

    assert controller._tuning_ledger[-1]["runtime"]["outcome"] == "already_in_sync"


def test_dispatch_log_line_carries_receipt_fields(tmp_path):
    from loguru import logger

    buffer = []
    sink_id = logger.add(lambda message: buffer.append(str(message)), level="INFO")
    try:
        instance = _no_api_instance(0.35)
        controller = _controller({"scalping": instance})
        controller._tuning_ledger_path_cache = None
        controller._tuning_ledger = []
        controller._tuning_cooldown = {}
        controller._apply_adaptive_signal_quality("scalping", 0.45, "capital_utilization_engine")
    finally:
        logger.remove(sink_id)

    applied = [line for line in buffer if "Adaptive strategy parameter applied" in line]
    assert applied, "下发口日志不得消失"
    line = applied[-1]
    assert "dispatch=no_hot_update_api" in line
    assert "runtime_before=0.3500" in line
    assert "runtime_after=none" in line
    assert "runtime_changed=False" in line, "旧字段保留，历史 grep/探针不失效"


# ── B. 拒绝理由快照必须活过周期重建并真的落盘 ─────────────────────────

def test_rejection_decision_survives_utilization_dict_rebuild(tmp_path):
    controller = _controller()
    assert controller._signal_threshold_relaxation_is_safe("scalping") is False
    assert controller._capital_utilization["signal_threshold_adaptation"]["scalping"][
        "reason"
    ] == "non_relaxable_rejections_dominant", "既有消费口径不得改变"

    # 复刻 _check_capital_utilization 每 30 s 的整体重建
    controller._capital_utilization = {"utilization_rate": 0.0, "status": "low"}

    payload = _persist_and_reload(controller, tmp_path)
    decision = payload["signal_threshold_adaptation"]["scalping"]
    assert decision["reason"] == "non_relaxable_rejections_dominant"
    assert decision["non_relaxable_rejections"] == 9


def test_rejection_stats_count_every_blocked_relaxation(tmp_path):
    controller = _controller()
    for _ in range(7):
        controller._signal_threshold_relaxation_is_safe("scalping")

    payload = _persist_and_reload(controller, tmp_path)
    stats = payload["signal_threshold_adaptation_stats"]
    assert stats["evaluated"] == 7
    assert stats["blocked"] == 7
    assert stats["allowed"] == 0
    assert stats["by_reason"]["non_relaxable_rejections_dominant"] == 7
    assert stats["pid"] == os.getpid()


def test_snapshot_distinguishes_never_evaluated_from_empty(tmp_path):
    controller = _controller()

    payload = _persist_and_reload(controller, tmp_path)
    snapshot = payload["signal_threshold_adaptation"]
    assert snapshot.get("_state") == "never_evaluated", (
        "空快照必须自带「未评估」证据，否则与「决策被周期重建抹掉」不可区分（#252 的原始症状）"
    )


def test_decision_recorded_after_the_check_persist_still_lands(tmp_path):
    """复刻真实时序：check 内落盘 → optimize 才产生决策 → 下一轮重建字典。

    改前这条链的结果是磁盘上永远 len=0；本轮补的「决策计数变化即补一次落盘」
    必须让这条决策真的出现在文件里。
    """
    controller = _controller()
    writes = []
    previous = os.getcwd()
    (tmp_path / "data").mkdir(exist_ok=True)

    def _counting_persist():
        writes.append(1)
        return AdaptiveController._persist_utilization_state(controller)

    controller._persist_utilization_state = _counting_persist
    os.chdir(tmp_path)
    try:
        # 1) 本轮 persist 发生在决策之前（_check_capital_utilization 尾部）
        controller._persist_utilization_state_if_decisions_changed()
        assert (
            writes == []
        ), "没有新决策就不该多写一次盘（实盘链跑在 BELOW_NORMAL，#52/#141）"

        # 2) _optimize_idle_cash_allocation 里才评估出「拒绝放松」
        assert controller._signal_threshold_relaxation_is_safe("scalping") is False

        # 3) 循环尾部的补写必须把它落盘
        controller._persist_utilization_state_if_decisions_changed()
        assert len(writes) == 1

        with open(
            os.path.join("data", "capital_utilization_state.json"), encoding="utf-8"
        ) as fh:
            payload = json.load(fh)

        assert (
            payload["signal_threshold_adaptation"]["scalping"]["reason"]
            == "non_relaxable_rejections_dominant"
        )
        assert payload["signal_threshold_adaptation_stats"]["evaluated"] == 1

        # 4) 幂等：同一批决策不重复写盘
        writes.clear()
        controller._persist_utilization_state_if_decisions_changed()
        assert writes == []
    finally:
        os.chdir(previous)


def test_state_write_failure_is_visible_not_debug_swallowed(tmp_path):
    """落盘失败在改前是 logger.debug——实盘日志级别下等于无痕（#63 家族）。"""
    from loguru import logger

    controller = _controller()
    controller._capital_utilization = object()  # 没有 .get ⇒ 组装 state 时必抛 AttributeError
    buffer = []
    sink_id = logger.add(lambda message: buffer.append(str(message)), level="INFO")
    previous = os.getcwd()
    try:
        os.chdir(tmp_path)
        controller._persist_utilization_state()
    finally:
        logger.remove(sink_id)
        os.chdir(previous)

    failures = [line for line in buffer if "Persist utilization state error" in line]
    assert failures, "写盘异常必须至少到 INFO，否则账本丢了没人知道"
    assert "AttributeError" in failures[-1], (
        "空消息异常＝不可归因（#63/#157/#169 同一课）"
    )


def _persist_and_reload(controller, tmp_path):
    """把快照落到 tmp 的 data/ 下再读回，绝不碰实盘目录。"""
    (tmp_path / "data").mkdir(exist_ok=True)
    previous = os.getcwd()
    os.chdir(tmp_path)
    try:
        controller._persist_utilization_state()
        with open(os.path.join("data", "capital_utilization_state.json"), encoding="utf-8") as fh:
            return json.load(fh)
    finally:
        os.chdir(previous)
