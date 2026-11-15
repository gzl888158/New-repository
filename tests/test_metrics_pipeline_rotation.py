# -*- coding: utf-8 -*-
"""metrics_pipeline.jsonl 轮转守卫（#68）

背景：_save_metrics 纯 append 无上限，实盘 16h 积到 389MB。
轮转实现在 utils/log_rotation.rotate_jsonl_log：超过 METRICS_LOG_MAX_BYTES
时整体改名 <path>.1，原 .1 覆盖；未超限/文件不存在/被占用（OSError）一律
不轮转且不抛错。
"""

import os

from utils.log_rotation import METRICS_LOG_MAX_BYTES, rotate_jsonl_log as _rotate_metrics_log


def _write(path, size_kb: int):
    with open(path, "w", encoding="utf-8") as f:
        f.write("x" * (size_kb * 1024))


def test_small_file_not_rotated(tmp_path):
    p = str(tmp_path / "metrics_pipeline.jsonl")
    _write(p, 1)
    assert _rotate_metrics_log(p, max_bytes=METRICS_LOG_MAX_BYTES) is False
    assert os.path.exists(p)
    assert not os.path.exists(p + ".1")


def test_oversize_file_rotates_to_dot1(tmp_path):
    p = str(tmp_path / "metrics_pipeline.jsonl")
    _write(p, 2)
    assert _rotate_metrics_log(p, max_bytes=1024) is True
    assert not os.path.exists(p)
    assert os.path.getsize(p + ".1") == 2 * 1024
    # 轮转后新写入应从空文件开始
    with open(p, "a", encoding="utf-8") as f:
        f.write("new")
    assert os.path.getsize(p) == 3


def test_existing_dot1_is_replaced(tmp_path):
    p = str(tmp_path / "metrics_pipeline.jsonl")
    with open(p + ".1", "w", encoding="utf-8") as f:
        f.write("old-gen")
    _write(p, 2)
    assert _rotate_metrics_log(p, max_bytes=1024) is True
    with open(p + ".1", "r", encoding="utf-8") as f:
        assert f.read() == "x" * (2 * 1024)


def test_missing_file_returns_false(tmp_path):
    p = str(tmp_path / "metrics_pipeline.jsonl")
    assert _rotate_metrics_log(p, max_bytes=1024) is False
