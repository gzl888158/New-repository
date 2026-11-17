"""#122：AGI 反思快照必须走带重试的原子写出口。

实盘证据（改前）：logs/error_2026-11-17.log 3 次、2026-11-16 1 次
`[WinError 5] 拒绝访问 'data/agi_orchestrator_state.json.tmp' -> 'data/agi_orchestrator_state.json'`，
全部落在 CPU 争用窗口（并发回归/看板读取目标文件），一次瞬时文件锁就丢掉整份学习态。
"""
import json
import os

import pytest
from loguru import logger

from orchestration.quant_agi_orchestrator import _lifecycle_reflection as lr
from utils.atomic_writer import atomic_write_json


@pytest.fixture
def logs():
    """收集 loguru 输出：loguru 不走 stdlib logging，caplog 抓不到。"""
    records = []

    def _sink(message):
        records.append((message.record["level"].name, str(message)))

    handler_id = logger.add(_sink, level="DEBUG")
    try:
        yield records
    finally:
        logger.remove(handler_id)


def _flaky_replace(fail_times: int):
    """返回一个 os.replace 替身：前 fail_times 次抛 PermissionError（模拟 Windows 瞬时文件锁）。"""
    calls = {"n": 0}
    real = os.replace

    def _fake(src, dst, *a, **kw):
        calls["n"] += 1
        if calls["n"] <= fail_times:
            raise PermissionError(5, "拒绝访问")
        return real(src, dst, *a, **kw)

    _fake.calls = calls
    return _fake


class _Host(lr.LifecycleReflectionMixin):
    """只带 _persist_state 读到的两个成员，避免构造 14k 行的编排器。"""

    def __init__(self, state_path: str):
        self.state_path = state_path

    def _serialize_learning_state(self):
        return {"cycle": 696, "attack_attribution": {"BTC-USDT-SWAP": 0.5}}


# ── helper 层：default 形参不得改变既有调用点语义 ─────────────────────────


def test_helper_serializes_non_json_types_only_when_default_given(tmp_path):
    path = str(tmp_path / "state.json")
    payload = {"ts": "2026-11-17T17:06:41", "obj": object()}

    assert atomic_write_json(path, payload) is False
    assert not os.path.exists(path), "无 default 时序列化失败必须整写放弃，不能留半份文件"

    assert atomic_write_json(path, payload, default=str) is True
    assert json.loads(open(path, encoding="utf-8").read())["ts"] == "2026-11-17T17:06:41"


def test_helper_retries_transient_replace_failure(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    monkeypatch.setattr(os, "replace", _flaky_replace(2))

    assert atomic_write_json(path, {"a": 1}) is True
    assert os.replace.calls["n"] == 3, "第 3 次才成功：必须真的重试而不是撞一次就放弃"


# ── 调用点层：AGI 快照必须复用同一个出口 ─────────────────────────────────


def test_agi_persist_survives_single_winerror(tmp_path, monkeypatch, logs):
    """改前必红：旧实现一次 WinError 5 就丢掉整份快照，且什么都不重试。"""
    path = tmp_path / "agi_orchestrator_state.json"
    monkeypatch.setattr(os, "replace", _flaky_replace(1))

    _Host(str(path))._persist_state({"cycle": 697, "pnl": -1.2})

    assert path.exists(), "瞬时文件锁不该造成学习态丢失"
    assert json.loads(path.read_text(encoding="utf-8"))["learning_state"]["cycle"] == 696
    assert not any("persist failed" in m for _, m in logs)


def test_agi_persist_keeps_previous_snapshot_and_alerts_when_exhausted(tmp_path, monkeypatch, logs):
    """重试仍用尽时：旧快照必须保持可读（不能被截断），并且必须留 ERROR 痕。"""
    path = tmp_path / "agi_orchestrator_state.json"
    path.write_text(json.dumps({"cycle": 1, "marker": "previous"}), encoding="utf-8")
    monkeypatch.setattr(os, "replace", _flaky_replace(99))

    _Host(str(path))._persist_state({"cycle": 2})

    assert json.loads(path.read_text(encoding="utf-8"))["marker"] == "previous"
    assert any(lv == "ERROR" and "persist failed" in m for lv, m in logs), "fail-closed 必须可见"


def test_agi_persist_leaves_no_stale_tmp_file(tmp_path, monkeypatch):
    """旧实现在失败路径上把 `*.json.tmp` 留在 data/ 里（实盘已见残留）。"""
    path = tmp_path / "agi_orchestrator_state.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(os, "replace", _flaky_replace(99))

    _Host(str(path))._persist_state({"cycle": 2})

    assert [p.name for p in tmp_path.iterdir()] == ["agi_orchestrator_state.json"]


def test_agi_persist_does_not_reimplement_atomic_write():
    """源码钉：这个调用点不得再自带 tmp+os.replace——重试只允许有一个事实源。"""
    import inspect

    src = inspect.getsource(lr.LifecycleReflectionMixin._persist_state)
    assert "os.replace" not in src and "temp_path" not in src
    assert "atomic_write_json(" in src and "default=str" in src
