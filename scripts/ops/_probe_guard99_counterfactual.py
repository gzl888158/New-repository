"""改前必红探针：#99（守护快照被单元用例串用 → data/*.json 整目录清空）。

用法：.venv/Scripts/python.exe scripts/ops/_probe_guard99_counterfactual.py
把两处新机制还原成 2026-11-17 09:17 之前的形态：
  1) _guard_start 复用模块级共享快照字典（target.clear()）；
  2) _plan_guard 没有"空快照 / 批次上限"这道删除闸。
然后直接调用相关用例（不走 pytest，避免会话级守护插手），统计哪些用例变红。
红 = 这条断言正是新机制在保护的性质。探针只动临时目录，绝不碰 data/。
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tests.conftest as cf  # noqa: E402
import tests.unit.test_state_guard as ts  # noqa: E402

_REAL_PLAN_GUARD = cf._plan_guard
_REAL_TMP = tempfile.mkdtemp(prefix="guard99_")
_LEGACY_SNAPSHOT = {}  # 旧实现：模块级共享字典，所有 _guard_start 调用共用


def legacy_plan_guard(snapshot, current, mtimes, *, live, live_owned=frozenset()):
    """旧实现：删除判据没有任何止损，快照里没有 ⇒ 删。"""
    plan = _REAL_PLAN_GUARD(snapshot, current, mtimes, live=live, live_owned=live_owned)
    suppressed = [p for p, c in plan["dirty"].items() if c == "delete_suppressed"]
    for path in suppressed:
        del plan["dirty"][path]
        plan["delete"].append(path)
    plan.pop("snapshot_lost", None)
    return plan


def legacy_guard_start(data_dir=cf._DATA_DIR, snapshot=None, sample_interval=0.0,
                       owned=None, tmp_dir=None):
    """旧实现：target 复用模块级字典，第二场会话一句话就把第一场的快照换掉。"""
    target = _LEGACY_SNAPSHOT if snapshot is None else snapshot
    age, stamp = cf._heartbeat_state(data_dir)
    target.clear()
    target.update(cf._snapshot_state_dir(data_dir))
    return {
        "data_dir": data_dir,
        "live_at_start": age is not None and 0 <= age <= cf._HEARTBEAT_LIVE_WINDOW,
        "stamp_at_start": stamp,
        "live_owned": set(owned) if owned else set(),
        "sampler": None,
        "snapshot": target,
        "tmp_dir": "",
        "journal": "",
        "mirror_dir": "",
        "recovered": [],
        "orphan_held": [],
    }


# 用例在 conftest 与本模块各自绑定了一次名字，两处都要换掉才会真正走到旧实现
cf._plan_guard = legacy_plan_guard
cf._guard_start = legacy_guard_start
ts._guard_start = legacy_guard_start

TARGETS = [
    ("shared-snapshot", ts.test_two_sessions_do_not_share_one_snapshot),
    ("shared-snapshot", ts.test_legacy_shared_snapshot_would_have_wiped_the_state_dir),
    ("delete-rail", ts.test_empty_snapshot_suppresses_the_whole_delete_batch),
    ("delete-rail", ts.test_delete_batch_beyond_the_cap_is_suppressed),
    ("delete-rail", ts.test_litter_within_the_cap_is_still_cleaned),
    ("mode-B", ts.test_test_created_state_file_is_deleted_when_stack_is_down),
    ("mode-B", ts.test_polluted_state_is_restored_when_stack_is_down),
]

red = green = 0
for group, fn in TARGETS:
    kwargs = {}
    params = fn.__code__.co_varnames[: fn.__code__.co_argcount]
    if "tmp_path" in params:
        kwargs["tmp_path"] = Path(tempfile.mkdtemp(prefix="guard99_case_", dir=_REAL_TMP))
    if "state_dir" in params:
        root = Path(tempfile.mkdtemp(prefix="guard99_case_", dir=_REAL_TMP)) / "data"
        root.mkdir()
        kwargs["state_dir"] = str(root)
    if "monkeypatch" in params:
        kwargs["monkeypatch"] = pytest.MonkeyPatch()
    try:
        fn(**kwargs)
    except BaseException as exc:  # pytest 的 Failed 派生自 BaseException，必须一起接住
        red += 1
        detail = (str(exc).splitlines() or [type(exc).__name__])[0][:150]
        print("[RED]   %-14s %s -> %s: %s" % (group, fn.__name__, type(exc).__name__, detail))
    else:
        green += 1
        print("[GREEN-WITHOUT-GUARD] %-14s %s" % (group, fn.__name__))

print("\nlegacy run: red=%d green=%d / total=%d" % (red, green, len(TARGETS)))
sys.exit(0)
