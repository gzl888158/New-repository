"""实盘状态守护（tests/conftest.py::_guard_production_state）的行为契约。

2026-11-14 事故复盘：全量回归会话结束时，守护把会话开始时快照的 data/heartbeat.json
原样回写，心跳 last_update 倒退 366 秒，watchdog 读到即判 "Heartbeat expired ... age=366s
> 60s" → "Force restarting due to heartbeat failure (attempt 2/10)"，凭空强杀重启了一次
真金实盘（logs/watchdog_2026-11-14.log:599-647；同期 logs/ops_watchdog.log 在 15:25:00 仍
记录 heartbeat_age=5.9s、pid 存活、8080 在听、healthy=true——进程根本没卡，是文件被回滚了）。

守护本身并非无用：2026-11-12 它防住了 risk_status.json 被测试写成 equity=96.5/
initial_capital=44、下次重启按脏基线误判回撤的问题。所以规则按"实盘在不在跑"分两种模式，
本文件把两种模式的边界全部钉死。
"""

import json
import os
import warnings
from datetime import datetime, timedelta

import pytest

from tests.conftest import (
    _NEVER_TOUCH,
    _guard_end,
    _guard_start,
    _heartbeat_state,
    _live_stack_active,
    _plan_guard,
    _snapshot_state_dir,
)


def _write(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def _read(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _heartbeat(last_update: datetime, pid: int = 424242, status: str = "running") -> dict:
    return {
        "pid": pid,
        "start_time": (last_update - timedelta(minutes=30)).isoformat(),
        "last_update": last_update.isoformat(),
        "uptime_seconds": 1800.0,
        "thread_count": 40,
        "status": status,
    }


def live_hb(pid: int = 424242) -> dict:
    """实盘在跑：心跳就在这一秒写过。

    必须是函数而不是模块常量——全量回归里模块在收集期就 import，而会话级守护的
    观察窗口（12s）和后续用例会把时间吃掉，常量到用例里可能已经陈旧几百秒。
    """
    return _heartbeat(datetime.now(), pid=pid)


def stale_hb() -> dict:
    """实盘没在跑：心跳一小时没更新"""
    return _heartbeat(datetime.now() - timedelta(hours=1))


@pytest.fixture
def state_dir(tmp_path):
    """造一个隔离的 data/ 目录：一个心跳 + 一个风控状态 + 一个低频状态文件。"""
    root = tmp_path / "data"
    root.mkdir()
    return str(root)


def _seed(state_dir: str, heartbeat: dict) -> str:
    _write(os.path.join(state_dir, "heartbeat.json"), heartbeat)
    risk = os.path.join(state_dir, "risk_status.json")
    _write(risk, {"current_equity": 101.16, "effective_peak": 101.16, "initial_capital": 100})
    _write(os.path.join(state_dir, "kill_switch_state.json"), {"armed": False})
    return risk


# ── 事故本体：心跳文件永不被触碰 ────────────────────────────────────────────

def test_heartbeat_json_is_excluded_from_snapshot(state_dir):
    _seed(state_dir, live_hb())
    names = {os.path.basename(p) for p in _snapshot_state_dir(state_dir)}
    assert "heartbeat.json" not in names
    assert {"risk_status.json", "kill_switch_state.json"} <= names
    assert "heartbeat.json" in _NEVER_TOUCH


def test_guard_never_restores_or_deletes_heartbeat_even_if_test_clobbered_it(state_dir):
    """实盘在跑、且测试中途把心跳写成旧值时：守护既不回写也不删除，心跳只剩测试写的那份。

    旧实现正是把快照里的 heartbeat.json 回写，才让 last_update 倒退并触发 watchdog 强杀。
    """
    _seed(state_dir, live_hb())
    hb_path = os.path.join(state_dir, "heartbeat.json")
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    assert started["live_at_start"] is True

    stale = _heartbeat(datetime.now() - timedelta(seconds=366))
    _write(hb_path, stale)  # 模拟旧守护在会话结束时干的蠢事（此处当作测试污染）
    plan = _guard_end(started)

    assert os.path.exists(hb_path), "守护不得删除实盘的存活通道"
    assert _read(hb_path) == stale, "守护不得把心跳回写成会话开始时的旧值"
    assert plan["skip"][hb_path] == "never_touch"
    assert hb_path not in plan["restore"] and hb_path not in plan["delete"]


def test_heartbeat_age_and_stamp_are_read_from_the_live_file(state_dir):
    hb = live_hb()
    _seed(state_dir, hb)
    age, stamp = _heartbeat_state(state_dir)
    assert age is not None and age < 5
    assert stamp == (hb["pid"], hb["start_time"])
    assert _live_stack_active(state_dir) is True

    _write(os.path.join(state_dir, "heartbeat.json"), stale_hb())
    assert _live_stack_active(state_dir) is False

    _write(os.path.join(state_dir, "heartbeat.json"), _heartbeat(datetime.now(), status="stopped"))
    assert _live_stack_active(state_dir) is False

    os.remove(os.path.join(state_dir, "heartbeat.json"))
    assert _heartbeat_state(state_dir) == (None, None)
    assert _live_stack_active(state_dir) is False


# ── 模式 A：实盘在跑 → 对 data/ 零写入，只归类留痕 ──────────────────────────

def test_live_mode_writes_nothing_at_all(state_dir):
    """实盘在跑时 restore/utime/delete 必须全空——这是 15:25 非计划重启换来的硬约束。

    测试进程无法证明"这版内容是测试写的"还是"实盘刚写的"，所以一律不动：宁可留脏，
    也不要把 kill_switch_state / profit_lock_state / stop_loss_state 这类只在真事件落盘
    的文件倒退到会话开始那一刻。
    """
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    _write(risk, {"current_equity": 96.5, "effective_peak": 96.5, "initial_capital": 44})
    _write(os.path.join(state_dir, "test_created.json"), {"junk": True})

    plan = _guard_end(started)

    assert not plan["restore"] and not plan["utime"] and not plan["delete"]
    assert _read(risk)["initial_capital"] == 44, "不回写，脏值就原样留着"
    assert os.path.exists(os.path.join(state_dir, "test_created.json")), "不删除，可能是实盘首次落盘"
    assert plan["dirty"][risk] == "polluted_not_restored"
    assert plan["dirty"][os.path.join(state_dir, "test_created.json")] == "created_not_removed"


def test_live_owned_file_is_skipped_without_noise(state_dir):
    """观察窗口实测到的持续落盘文件：污染会被实盘下一轮自己刷掉，不该进 dirty 刷屏。"""
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    started["live_owned"] = {risk}  # 观察窗口的实测结论注入
    live_new = {"current_equity": 99.87, "effective_peak": 101.16, "initial_capital": 100}
    _write(risk, live_new)  # 实盘在快照之后写入的真实状态

    plan = _guard_end(started)

    assert _read(risk) == live_new, "回写会把实盘刚写入的风控状态倒退"
    assert plan["skip"][risk] == "live_owned"
    assert risk not in plan["dirty"]


def test_files_absent_while_live_are_not_recreated(state_dir):
    """实盘可能主动删掉某个状态文件；守护不得用快照把它复活。"""
    kill = os.path.join(state_dir, "kill_switch_state.json")
    _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    os.remove(kill)

    plan = _guard_end(started)

    assert not os.path.exists(kill)
    assert kill not in plan["restore"]
    assert plan["dirty"][kill] == "deleted_not_restored"


def test_new_file_created_while_live_is_not_deleted(state_dir):
    """会话期间新出现的文件可能是实盘第一次落盘，不能当成测试垃圾删掉。"""
    _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    fresh = os.path.join(state_dir, "profit_lock_state.json")
    _write(fresh, {"locked": [{"symbol": "BTC-USDT-SWAP", "usdt": 3.21}]})

    plan = _guard_end(started)

    assert os.path.exists(fresh)
    assert fresh not in plan["delete"]
    assert plan["dirty"][fresh] == "created_not_removed"


def test_restart_mid_session_is_flagged_not_replayed(state_dir):
    """会话期间实盘重启过：新进程的 state 比快照新，任何回写都是覆盖真实状态。"""
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    _write(risk, {"current_equity": 44.0, "effective_peak": 44.0, "initial_capital": 44})
    _write(os.path.join(state_dir, "heartbeat.json"),
           live_hb(pid=999999))  # pid 变了 = 重启过

    plan = _guard_end(started)

    assert _read(risk)["current_equity"] == 44.0
    assert plan["restarted"] is True
    assert not plan["restore"] and not plan["delete"]


def test_dirty_files_are_surfaced_as_a_warning_while_live(state_dir):
    """实盘模式下留下的脏文件必须告警留痕，而不是静默吞掉。"""
    _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    _write(os.path.join(state_dir, "test_created.json"), {"junk": True})

    with pytest.warns(RuntimeWarning, match=r"state-guard.*test_created\.json"):
        _guard_end(started)


def test_no_warning_when_live_stack_owns_every_changed_file(state_dir):
    """没有需要人工过目的东西就不该告警，否则回归日志会被噪声淹没。"""
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    started["live_owned"] = {risk}
    _write(risk, {"current_equity": 100.5, "effective_peak": 101.16, "initial_capital": 100})

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _guard_end(started)


# ── 模式 B：实盘未跑 → 沿用 2026-11-12 的保护 ───────────────────────────────

def test_polluted_state_is_restored_when_stack_is_down(state_dir):
    """实盘不在跑时，测试污染会留到下次重启毒化基线，必须回写。"""
    risk = _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    assert started["live_at_start"] is False
    _write(risk, {"current_equity": 96.5, "effective_peak": 96.5, "initial_capital": 44})

    plan = _guard_end(started)

    assert _read(risk)["initial_capital"] == 100, "脏基线必须被还原"
    assert plan["restore"] and risk in plan["restore"]


def test_test_created_state_file_is_deleted_when_stack_is_down(state_dir):
    _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    junk = os.path.join(state_dir, "risk_budget_state.json")
    _write(junk, {"from_test": True})

    plan = _guard_end(started)

    assert not os.path.exists(junk)
    assert junk in plan["delete"]


def test_deleted_by_test_state_file_is_restored_when_stack_is_down(state_dir):
    kill = os.path.join(state_dir, "kill_switch_state.json")
    _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, observe_seconds=0.0)
    os.remove(kill)

    _guard_end(started)

    assert os.path.exists(kill)
    assert _read(kill) == {"armed": False}


# ── 纯函数边界（_plan_guard 的全部跳过理由都要有名字）────────────────────────

def test_plan_guard_classifies_unchanged_files():
    blob = b'{"a": 1}'
    snapshot = {"/data/x.json": (blob, 1, 2)}
    plan = _plan_guard(snapshot, {"/data/x.json": blob}, {"/data/x.json": 2}, live=True)
    assert plan["skip"]["/data/x.json"] == "unchanged"
    assert not plan["restore"] and not plan["delete"] and not plan["utime"]
    assert not plan["dirty"]

    # 内容没变但 mtime 前进：实盘在跑时照样不动，实盘没跑才补时戳
    plan = _plan_guard(snapshot, {"/data/x.json": blob}, {"/data/x.json": 9}, live=True)
    assert not plan["utime"] and not plan["dirty"]
    plan = _plan_guard(snapshot, {"/data/x.json": blob}, {"/data/x.json": 9}, live=False)
    assert plan["utime"] == ["/data/x.json"], "只补时戳，不重写内容"


def test_plan_guard_mtimes_only_path_is_not_treated_as_new_file():
    """mtime 只存在于 mtimes 字典，不能把快照里的文件误判成测试新建而删除。"""
    blob = b'{"a": 1}'
    snapshot = {"/data/x.json": (blob, 1, 2)}
    plan = _plan_guard(snapshot, {"/data/x.json": blob}, {"/data/x.json": 2}, live=False)
    assert not plan["delete"] and not plan["restore"]


def test_legacy_algorithm_would_have_clobbered_the_heartbeat(state_dir):
    """改前必红的证据：复刻 2026-11-14 的旧实现，它确实会把心跳时间戳冻回过去。

    旧代码无条件快照 data/*.json（含 heartbeat.json）并在会话结束时原样回写、还原 mtime。
    事故里会话跑了 5558 个用例 / 374s，回写的就是会话开始时那份旧心跳。
    """
    frozen = _heartbeat(datetime.now() - timedelta(seconds=366))  # = 会话开始时的快照值
    _seed(state_dir, frozen)
    hb_path = os.path.join(state_dir, "heartbeat.json")
    snapshot = {}
    for name in os.listdir(state_dir):  # 旧实现的快照：glob data/*.json，无排除
        path = os.path.join(state_dir, name)
        with open(path, "rb") as fh:
            blob = fh.read()
        stat = os.stat(path)
        snapshot[path] = (blob, stat.st_atime_ns, stat.st_mtime_ns)

    # 会话期间实盘活得好好的，心跳一直按 10s 推进
    _write(hb_path, live_hb())
    assert _heartbeat_state(state_dir)[0] < 5

    for path, (blob, atime_ns, mtime_ns) in snapshot.items():  # 旧实现的回写
        with open(path, "wb") as fh:
            fh.write(blob)
        os.utime(path, ns=(atime_ns, mtime_ns))

    resurrected = _read(hb_path)
    age = (datetime.now() - datetime.fromisoformat(resurrected["last_update"])).total_seconds()
    assert age > 60, "旧实现把心跳冻在 6 分钟前 —— watchdog 的 60s 阈值必然判过期并强杀"
    # 同一场景交给新守护：心跳不进快照，也就永远不会被回写
    assert hb_path not in _snapshot_state_dir(state_dir)
