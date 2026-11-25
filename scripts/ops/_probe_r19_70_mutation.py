"""#70 变异反证：逐个破坏修复要件，确认测试套件真能抓住（全程内存，不落盘）。

M1 撤掉引擎侧 idle 短路（还原改前 _detect_gaps）
M2 谓词忽略 REST 失败 streak（破坏 fail-closed）
M3 谓词忽略解析脏标记（破坏 fail-closed）
M4 谓词恒 True（把非空仓也当静默，吞掉真阳性）
M5 谓词忽略通道名（把轮询通道一起抑制＝关掉自愈，本轮自查出的真实缺陷）
"""
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

import psutil

psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)

from core.position_manager import PositionManager
from kernel.enterprise_sync import EnterpriseSyncEngine
import tests.unit.test_sync_idle_gap as T

ORIG_DETECT = '''
def _detect_gaps(self):
    with self._lock:
        for name, info in list(self._channels.items()):
            gap = self.recovery_manager.detect_gap(
                name, info["expected_interval"], info["last_sync"]
            )
            if gap:
                self._stats["total_gaps_detected"] += 1
'''

TESTS = [
    T.test_flat_event_channel_does_not_accumulate_gaps,
    T.test_nonflat_event_channel_still_detects_gap,
    T.test_handler_without_protocol_keeps_original_behavior,
    T.test_real_gap_not_evicted_by_idle_channel_flood,
    T.test_idle_flag_is_read_per_cycle_not_cached,
    T.test_idle_predicate_truth_table,
    T.test_polling_channel_never_suppressed_even_when_flat,
    T.test_rest_failure_keeps_detection_even_when_flat,
    T.test_real_manager_flat_and_fresh_suppresses_gap,
]


def run_all():
    failed = []
    for fn in TESTS:
        with tempfile.TemporaryDirectory() as d:
            try:
                if fn.__code__.co_argcount:
                    fn(pathlib.Path(d))
                else:
                    fn()
            except Exception as exc:
                failed.append((fn.__name__, type(exc).__name__))
    return failed


def mutant_detect():
    ns = {}
    exec(ORIG_DETECT, ns)
    return ns["_detect_gaps"]


MUTANTS = [
    ("M1 撤掉引擎侧 idle 短路", "_detect_gaps", mutant_detect(), EnterpriseSyncEngine),
    ("M2 谓词忽略 REST streak", "is_sync_idle",
     lambda self, channel: channel == "position_ws" and not self._positions and not self._data_stale,
     PositionManager),
    ("M3 谓词忽略解析脏标记", "is_sync_idle",
     lambda self, channel: channel == "position_ws" and not self._positions and self._sync_fail_streak == 0,
     PositionManager),
    ("M4 谓词恒 True", "is_sync_idle", lambda self, channel: True, PositionManager),
    ("M5 谓词忽略通道名（抑制轮询通道）", "is_sync_idle",
     lambda self, channel: not self._positions and self._sync_fail_streak == 0 and not self._data_stale,
     PositionManager),
]

print("=== 基线（未变异）===")
base = run_all()
print(f"  失败 {len(base)}/{len(TESTS)} {base}")
assert not base, "基线必须全绿，否则反证无意义"

caught = 0
for label, attr, repl, owner in MUTANTS:
    saved = getattr(owner, attr)
    setattr(owner, attr, repl)
    try:
        failed = run_all()
    finally:
        setattr(owner, attr, saved)
    ok = bool(failed)
    caught += ok
    print(f"=== {label} ===")
    print(f"  {'被抓' if ok else '漏网'}  失败 {len(failed)}/{len(TESTS)}")
    for name, kind in failed:
        print(f"    - {name} ({kind})")

print(f"\n变异反证: {caught}/{len(MUTANTS)} 被抓")
after = run_all()
print(f"还原后复跑: 失败 {len(after)}/{len(TESTS)}（须为 0，证明内存补丁已完全复原）")
sys.exit(0 if caught == len(MUTANTS) and not after else 1)