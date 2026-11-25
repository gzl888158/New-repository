"""#97 反证探针（一次性，不提交）：把跨会话恢复摘掉，验证新用例确实会红。

做法与 #87/#96 同族——不动 git 工作树，只把 tests.conftest 的落盘三件套退化成
"旧实现"（快照只活在内存里、既不写日志也不写镜像），再直接调用用例函数本体。
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tests.conftest as cf  # noqa: E402
import tests.unit.test_state_guard_journal as tj  # noqa: E402

NAMES = [
    "test_killed_session_state_is_restored_by_the_next_session",
    "test_recovery_happens_before_the_snapshot_is_taken",
    "test_recovered_files_are_surfaced_as_a_warning",
    "test_legacy_killed_session_left_the_state_polluted",
    "test_live_stack_suppresses_the_orphan_restore",
    "test_running_owner_journal_is_left_completely_alone",
    "test_stale_journal_past_ttl_is_not_treated_as_restorable",
    "test_journal_pointing_outside_the_data_dir_is_untouched",
    "test_unreadable_or_half_written_journal_is_ignored",
    "test_heartbeat_is_never_mirrored",
    "test_normal_end_retires_the_journal_and_mirror",
    "test_end_marks_journal_ended_then_next_start_only_cleans",
    "test_orphan_restore_is_ignored_when_content_already_matches",
]

# 旧实现：日志与镜像都不落盘，跨会话恢复自然无从谈起
# （_guard_start 走的是 conftest 的模块级函数，两处绑定都要退化才算摘干净）
_legacy = lambda tmp_dir, data_dir: ([], [])
cf._journal_write = lambda *a, **k: None
cf._mirror_snapshot = lambda *a, **k: []
cf._recover_orphan_journals = _legacy
tj._recover_orphan_journals = _legacy

env_factory = tj.env.__wrapped__
red = green = 0
for name in NAMES:
    root = Path(tempfile.mkdtemp(prefix="guard97cf_"))
    try:
        env = env_factory(root)
        try:
            getattr(tj, name)(env)
        except BaseException as e:  # pytest 的 Failed 派生自 BaseException，必须一并算红
            red += 1
            print("[RED]  %-58s %s" % (name, type(e).__name__))
        else:
            green += 1
            print("[GREEN-WITHOUT-GUARD] %s" % name)
    finally:
        shutil.rmtree(root, ignore_errors=True)

print("no-guard run: red=%d green=%d / total=%d" % (red, green, len(NAMES)))
