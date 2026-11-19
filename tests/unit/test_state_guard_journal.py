"""跨会话快照日志（#97）的行为契约：会话被中途杀死时，脏 data/*.json 由下一场会话恢复。

2026-11-16 17:50–18:12 分片回归里，多个会话在 3% 处被截断（rc=127）：pytest-timeout 的
thread 方法杀会话时 fixture teardown 不跑，`_guard_end` 的回写随之消失，内存快照随进程一起
没了。结果 `data/agi_orchestrator_state.json` 停留在测试写的 cycle=706/equity=1000.0（并丢
4 个真实键），另有 4 个状态文件与快照 DIFF，只能人工从 backup/ 逐个比对后恢复——而"人工
比对"正是 2026-11-12 那次脏基线事故最需要的东西。

修法不是 atexit：TerminateProcess / SIGKILL 同样不跑 atexit。改成会话开始时把快照镜像到
临时目录并留日志，由下一场会话在**判定实盘未运行**后恢复；实盘在跑时一律不写 data/，与
内存路径同一口径（宁可留脏，也不把实盘刚落盘的停机/锁盈/止损状态倒退到别人会话的开始时刻）。
"""

import json
import os
import subprocess
import sys
import time
import warnings
from datetime import datetime, timedelta

import pytest

from tests.conftest import (
    _NEVER_TOUCH,
    _journal_path,
    _journal_read,
    _journals,
    _pid_alive,
    _recover_orphan_journals,
    _session_key,
    _guard_end,
    _guard_start,
)


def _write(path: str, payload) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return path


def _read(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _heartbeat(age_seconds: float, pid: int = 424242) -> dict:
    return {
        "pid": pid,
        "start_time": (datetime.now() - timedelta(hours=1)).isoformat(),
        "last_update": (datetime.now() - timedelta(seconds=age_seconds)).isoformat(),
        "uptime_seconds": 3600.0,
        "status": "running",
    }


@pytest.fixture
def env(tmp_path):
    """隔离的 data/ + 独立的镜像根目录，绝不碰系统临时目录。"""
    data_dir = str(tmp_path / "data")
    os.makedirs(data_dir)
    _write(os.path.join(data_dir, "heartbeat.json"), _heartbeat(3600))  # 实盘没在跑
    _write(os.path.join(data_dir, "risk_status.json"),
           {"current_equity": 101.16, "effective_peak": 101.16, "initial_capital": 100})
    return {"data": data_dir, "tmp": str(tmp_path / "mirror")}


def _dead_pid() -> int:
    """一个肯定不存在的 pid（Windows 上 os.kill 报 WinError 87，判为已消失）。"""
    return 2_000_000


def _make_orphan(env, name="risk_status.json", payload=None, pid=None, age=60.0,
                 dest=None, key="pid99_t1", blob=None):
    """伪造一场"被杀死的会话"留下的日志与镜像。"""
    mirror = os.path.join(env["tmp"], key)
    os.makedirs(mirror, exist_ok=True)
    if blob is None:
        data = payload if payload is not None else {"current_equity": 100.0, "initial_capital": 100}
        blob = json.dumps(data).encode("utf-8")
    with open(os.path.join(mirror, name), "wb") as fh:
        fh.write(blob)
    path = _journal_path(env["tmp"], key)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({
            "pid": pid if pid is not None else _dead_pid(),
            "started_at": (datetime.now() - timedelta(seconds=age)).isoformat(),
            "live": False,
            "ended": False,
            "files": [{"dest": dest or os.path.join(env["data"], name), "name": name}],
        }, fh)
    return path


# ── 本体：会话被杀死后，下一场会话负责恢复 ──────────────────────────────────

def test_killed_session_state_is_restored_by_the_next_session(env):
    journal = _make_orphan(env)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        started = _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    assert started["recovered"] == ["risk_status.json"]
    assert _read(os.path.join(env["data"], "risk_status.json")) == {
        "current_equity": 100.0, "initial_capital": 100}
    assert not os.path.exists(journal), "恢复完的孤儿日志必须撤掉，否则下一场会重复回写"
    assert not os.path.isdir(os.path.join(env["tmp"], "pid99_t1"))


def test_recovery_happens_before_the_snapshot_is_taken(env):
    """先恢复再快照：本场会话的"原始状态"必须是被还原后的那一版，否则脏值会一路留到收口。"""
    _make_orphan(env)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        started = _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    snap_blob = started["snapshot"][os.path.join(env["data"], "risk_status.json")][0]
    assert json.loads(snap_blob.decode("utf-8"))["current_equity"] == 100.0
    _guard_end(started)
    assert _read(os.path.join(env["data"], "risk_status.json"))["current_equity"] == 100.0


def test_recovered_files_are_surfaced_as_a_warning(env):
    _make_orphan(env)
    with pytest.warns(RuntimeWarning, match=r"state-guard.*risk_status\.json"):
        _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])


def test_legacy_killed_session_left_the_state_polluted(env):
    """改前必红的证据：旧守护只把快照放在内存里，会话被杀就什么都剩不下。

    复刻旧实现的口径就是"临时目录里没有任何日志/镜像"（旧代码根本不落这两样），脏值只能
    原地留着等下一次重启按 risk_status/agi_orchestrator_state 的测试基线误判回撤。
    """
    risk = os.path.join(env["data"], "risk_status.json")
    _write(risk, {"current_equity": 96.5, "initial_capital": 44})  # 测试污染 + teardown 没跑

    assert _recover_orphan_journals(env["tmp"], env["data"]) == ([], [])  # 无日志=无恢复
    assert _read(risk) == {"current_equity": 96.5, "initial_capital": 44}

    # 同一场景交给新实现：镜像在，就能恢复
    _make_orphan(env)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    assert _read(risk) == {"current_equity": 100.0, "initial_capital": 100}


# ── 口径边界：实盘在跑 / 会话还活着 / 日志过期 / 路径不合法 ──────────────────

def test_live_stack_suppresses_the_orphan_restore(env):
    """实盘在跑：一律不写 data/，只把孤儿日志报出来留痕——与内存路径同一口径。"""
    _write(os.path.join(env["data"], "heartbeat.json"), _heartbeat(1))
    _make_orphan(env)
    journal = _journal_path(env["tmp"], "pid99_t1")
    with pytest.warns(RuntimeWarning, match=r"state-guard"):
        started = _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    assert started["recovered"] == []
    assert started["orphan_held"] == [journal]
    assert _read(os.path.join(env["data"], "risk_status.json"))["initial_capital"] == 100
    assert os.path.isfile(os.path.join(env["tmp"], "pid99_t1", "risk_status.json")), "留痕不删数据"


def test_running_owner_journal_is_left_completely_alone(env):
    """属主进程还活着（并行分片）：既不恢复也不删除它的镜像与日志。"""
    _make_orphan(env, pid=os.getpid())
    before = _read(os.path.join(env["data"], "risk_status.json"))
    restored, held = _recover_orphan_journals(env["tmp"], env["data"])
    assert restored == [] and held == []
    assert _read(os.path.join(env["data"], "risk_status.json")) == before
    assert os.path.isfile(os.path.join(env["tmp"], "pid99_t1", "risk_status.json"))


def test_stale_journal_past_ttl_is_not_treated_as_restorable(env):
    """超过一天的孤儿日志：内容早已被实盘/后续会话刷掉，回写只会倒退，只清不留用。"""
    _make_orphan(env, age=90000.0)
    before = _read(os.path.join(env["data"], "risk_status.json"))
    restored, held = _recover_orphan_journals(env["tmp"], env["data"])
    assert restored == []
    assert _read(os.path.join(env["data"], "risk_status.json")) == before
    assert not os.path.isdir(os.path.join(env["tmp"], "pid99_t1"))


def test_journal_pointing_outside_the_data_dir_is_untouched(env):
    """日志里混着别的目录的路径：整份不动，绝不误删别人的恢复数据，也不按它落盘。"""
    other = os.path.abspath(os.path.join(env["tmp"], "elsewhere", "risk_status.json"))
    _make_orphan(env, dest=other)
    restored, held = _recover_orphan_journals(env["tmp"], env["data"])
    assert restored == []
    assert os.path.isfile(os.path.join(env["tmp"], "pid99_t1", "risk_status.json"))
    assert os.path.isfile(_journal_path(env["tmp"], "pid99_t1"))


def test_unreadable_or_half_written_journal_is_ignored(env):
    """半截/损坏日志不能被当成有效快照（日志本身用 .tmp + replace 写，这里是复核读取侧）。"""
    mirror = os.path.join(env["tmp"], "pid99_t1")
    os.makedirs(mirror, exist_ok=True)
    with open(_journal_path(env["tmp"], "pid99_t1"), "w", encoding="utf-8") as fh:
        fh.write('{"files": [{"dest": ')  # 截断
    before = _read(os.path.join(env["data"], "risk_status.json"))
    assert _recover_orphan_journals(env["tmp"], env["data"]) == ([], [])
    assert _read(os.path.join(env["data"], "risk_status.json")) == before


def test_heartbeat_is_never_mirrored(env):
    """存活通道只属于实盘：镜像里连出现都不该出现。

    #123 后 _NEVER_TOUCH 扩到实盘运行态文件（monitor_status 等），此断言只钉心跳，
    完整集合由 test_state_guard.test_live_runtime_state_files_are_never_touch 钉住。
    """
    started = _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    names = {item["name"] for item in _journal_read(started["journal"])["files"]}
    assert "heartbeat.json" in _NEVER_TOUCH
    assert "heartbeat.json" not in names
    _guard_end(started)


# ── 正常收口：日志与镜像必须跟着会话一起退役 ────────────────────────────────

def test_normal_end_retires_the_journal_and_mirror(env):
    started = _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    assert os.path.isfile(started["journal"])
    assert os.path.isdir(started["mirror_dir"])
    _guard_end(started)
    assert not os.path.exists(started["journal"])
    assert not os.path.isdir(started["mirror_dir"])
    assert _journals(env["tmp"]) == []


def test_end_marks_journal_ended_then_next_start_only_cleans(env):
    """teardown 跑过（ended=True）的日志不该再被当成可恢复快照。"""
    started = _guard_start(data_dir=env["data"], sample_interval=0.0, tmp_dir=env["tmp"])
    _guard_end(started)
    assert _recover_orphan_journals(env["tmp"], env["data"]) == ([], [])


def test_orphan_restore_is_ignored_when_content_already_matches(env):
    """内容已经是快照那一版（实盘自己刷回来了）：不重复写盘，避免无谓的 mtime 前进。"""
    path = os.path.join(env["data"], "risk_status.json")
    with open(path, "rb") as fh:
        current = fh.read()
    mtime_ns = os.stat(path).st_mtime_ns
    _make_orphan(env, blob=current)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # 没有恢复项就不该告警
        assert _recover_orphan_journals(env["tmp"], env["data"]) == ([], [])
    assert os.stat(path).st_mtime_ns == mtime_ns
    assert _read(path)["initial_capital"] == 100


def test_session_key_is_unique_per_process_and_time():
    """并行分片各自一份日志/镜像目录：共用一个日志文件会互相覆盖恢复数据。"""
    keys = {_session_key()}
    time.sleep(0.01)
    keys.add(_session_key())
    assert len(keys) == 2
    assert all(k.startswith("pid%d_" % os.getpid()) for k in keys)


def test_pid_alive_semantics_on_this_platform():
    """日志属主判活是"要不要恢复"的唯一依据，这里钉死两个方向都不可含糊的情形。

    Windows 上 os.kill(pid, 0) 对不存在的 pid 抛 WinError 87（不是 ProcessLookupError），
    判活只能靠"报错即已消失"；os.kill(0, 0) 在本平台不报错，必须显式把 pid<=0 排除掉，
    否则一份 pid=0 的坏日志会被当成"会话还在"，恢复机会就此永久丢失。
    """
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(_dead_pid()) is False
    assert _pid_alive(0) is False
    assert _pid_alive(-1) is False
    assert _pid_alive(None) is False
    assert _pid_alive("not-a-pid") is False
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert _pid_alive(child.pid) is True
    finally:
        child.kill()
        child.wait(timeout=10)
