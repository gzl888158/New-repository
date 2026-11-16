"""#89：`atomic_write_json` 撞 WinError 5 时不得直接丢快照。

2026-11-16 15:15:18 `agi_orchestrator_state.json.tmp -> .json` 被并发读取方顶住，
一次改名失败 = 整份反思快照丢失（还留下一个孤儿 .tmp）。同一个出口还写着
`kill_switch` 状态与受限通道账本。
"""
import os
from unittest.mock import patch

import pytest

from utils import atomic_writer
from utils.atomic_writer import atomic_write_json


class _FlakyReplace:
    """前 fail_times 次改名被瞬时锁顶住，之后放行（Windows 读取方占用的形状）。"""

    def __init__(self, real, fail_times, exc=None):
        self.real = real
        self.fail_times = fail_times
        self.calls = 0
        self.exc = exc or PermissionError(13, "拒绝访问")

    def __call__(self, src, dst):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.exc
        return self.real(src, dst)


def test_happy_path_leaves_no_tmp(tmp_path):
    target = tmp_path / "state.json"
    assert atomic_write_json(str(target), {"cycle": 1}) is True
    assert target.read_text(encoding="utf-8").startswith("{")
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_transient_lock_is_retried_and_snapshot_survives(tmp_path):
    target = tmp_path / "state.json"
    flaky = _FlakyReplace(os.replace, fail_times=2)
    with patch.object(atomic_writer.os, "replace", flaky):
        assert atomic_write_json(str(target), {"cycle": 696}) is True

    assert flaky.calls == 3
    assert '"cycle": 696' in target.read_text(encoding="utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]  # 不留孤儿 .tmp


def test_persistent_lock_gives_up_after_bounded_retries(tmp_path):
    from loguru import logger
    target = tmp_path / "state.json"
    messages = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        flaky = _FlakyReplace(os.replace, fail_times=99)
        with patch.object(atomic_writer.os, "replace", flaky):
            assert atomic_write_json(str(target), {"cycle": 1}, retry_delay=0) is False
    finally:
        logger.remove(sink_id)

    assert flaky.calls == 3  # 有界：不无限重试
    assert not target.exists()
    assert [p.name for p in tmp_path.iterdir()] == []  # .tmp 已清理
    warning = [m for m in messages if "atomic_write_json failed" in m]
    assert warning and "PermissionError" in warning[0] and "拒绝访问" in warning[0]


def test_non_retryable_error_fails_fast_with_reason(tmp_path):
    from loguru import logger
    target = tmp_path / "state.json"
    messages = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        assert atomic_write_json(str(target), {"bad": object()}, retry_delay=0) is False
    finally:
        logger.remove(sink_id)

    assert not target.exists()
    assert [m for m in messages if "atomic_write_json failed" in m]
    assert "TypeError" in messages[-1]  # 序列化失败不会白等退避


def test_blocking_io_error_is_also_retryable(tmp_path):
    target = tmp_path / "state.json"
    flaky = _FlakyReplace(os.replace, fail_times=1, exc=BlockingIOError(11, "Resource temporarily unavailable"))
    with patch.object(atomic_writer.os, "replace", flaky):
        assert atomic_write_json(str(target), {"ok": True}, retry_delay=0) is True
    assert flaky.calls == 2


@pytest.mark.parametrize("retries,expected_calls", [(1, 1), (2, 2), (5, 5)])
def test_retry_count_is_honoured(tmp_path, retries, expected_calls):
    target = tmp_path / "state.json"
    flaky = _FlakyReplace(os.replace, fail_times=99)
    with patch.object(atomic_writer.os, "replace", flaky):
        assert atomic_write_json(str(target), {"x": 1}, retries=retries, retry_delay=0) is False
    assert flaky.calls == expected_calls
