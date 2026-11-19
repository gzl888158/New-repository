"""实盘状态守护（tests/conftest.py::_guard_production_state）的行为契约。

2026-11-14 事故复盘：全量回归会话结束时，守护把会话开始时快照的 data/heartbeat.json
原样回写，心跳 last_update 倒退 366 秒，watchdog 读到即判 "Heartbeat expired ... age=366s
> 60s" → "Force restarting due to heartbeat failure (attempt 2/10)"，凭空强杀重启了一次
真金实盘（logs/watchdog_2026-11-14.log:599-647；同期 logs/ops_watchdog.log 在 15:25:00 仍
记录 heartbeat_age=5.9s、pid 存活、8080 在听、healthy=true——进程根本没卡，是文件被回滚了）。

守护本身并非无用：2026-11-12 它防住了 risk_status.json 被测试写成 equity=96.5/
initial_capital=44、下次重启按脏基线误判回撤的问题。所以规则按"实盘在不在跑"分两种模式，
本文件把两种模式的边界全部钉死。

2026-11-17 又翻了一次车，方向相反：守护自己把 data/*.json 全删了（快照字典被单元用例串用
→ 真会话的快照被 clear → 41 个实盘状态文件判成"测试新建"）。所以除了模式边界，本文件还
钉死两条隔离与止损约束：每场调用的快照互不共享，删除依据不成立时整批取消清理。
"""

import json
import os
import time
import warnings
from datetime import datetime, timedelta

import pytest

from tests.conftest import (
    _MAX_TEST_DELETES,
    _NEVER_TOUCH,
    _guard_end,
    _guard_start,
    _heartbeat_state,
    _live_stack_active,
    _LiveWriteSampler,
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

    必须是函数而不是模块常量——全量回归里模块在收集期就 import，而会话级守护和后续
    用例会把时间吃掉，常量到用例里可能已经陈旧几百秒。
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


def test_live_runtime_state_files_are_never_touch(state_dir):
    """#123：实盘运行态文件（低频周期覆写）进 _NEVER_TOUCH，不再误报 polluted_not_restored。

    这些文件 boot 后即被实盘覆写、非跨 boot 有意义状态，快照/回写它们只会造成告警疲劳。
    而 risk_status/kill_switch 是事件驱动持久状态，必须继续快照（见上一测试断言）。
    """
    live_runtime = {
        "monitor_status.json",
        "enterprise_sync_state.json",
        "startup_status.json",
        "metrics_latest.json",
    }
    assert live_runtime <= _NEVER_TOUCH
    assert "risk_status.json" not in _NEVER_TOUCH
    assert "kill_switch_state.json" not in _NEVER_TOUCH


def test_guard_never_restores_or_deletes_heartbeat_even_if_test_clobbered_it(state_dir):
    """实盘在跑、且测试中途把心跳写成旧值时：守护既不回写也不删除，心跳只剩测试写的那份。

    旧实现正是把快照里的 heartbeat.json 回写，才让 last_update 倒退并触发 watchdog 强杀。
    """
    _seed(state_dir, live_hb())
    hb_path = os.path.join(state_dir, "heartbeat.json")
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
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
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
    _write(risk, {"current_equity": 96.5, "effective_peak": 96.5, "initial_capital": 44})
    _write(os.path.join(state_dir, "test_created.json"), {"junk": True})

    plan = _guard_end(started)

    assert not plan["restore"] and not plan["utime"] and not plan["delete"]
    assert _read(risk)["initial_capital"] == 44, "不回写，脏值就原样留着"
    assert os.path.exists(os.path.join(state_dir, "test_created.json")), "不删除，可能是实盘首次落盘"
    assert plan["dirty"][risk] == "polluted_not_restored"
    assert plan["dirty"][os.path.join(state_dir, "test_created.json")] == "created_not_removed"


def test_live_owned_file_is_skipped_without_noise(state_dir):
    """采样判定为持续落盘的文件：污染会被实盘下一轮自己刷掉，不该进 dirty 刷屏。"""
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0, owned={risk})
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
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
    os.remove(kill)

    plan = _guard_end(started)

    assert not os.path.exists(kill)
    assert kill not in plan["restore"]
    assert plan["dirty"][kill] == "deleted_not_restored"


def test_new_file_created_while_live_is_not_deleted(state_dir):
    """会话期间新出现的文件可能是实盘第一次落盘，不能当成测试垃圾删掉。"""
    _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
    fresh = os.path.join(state_dir, "profit_lock_state.json")
    _write(fresh, {"locked": [{"symbol": "BTC-USDT-SWAP", "usdt": 3.21}]})

    plan = _guard_end(started)

    assert os.path.exists(fresh)
    assert fresh not in plan["delete"]
    assert plan["dirty"][fresh] == "created_not_removed"


def test_restart_mid_session_is_flagged_not_replayed(state_dir):
    """会话期间实盘重启过：新进程的 state 比快照新，任何回写都是覆盖真实状态。"""
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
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
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
    _write(os.path.join(state_dir, "test_created.json"), {"junk": True})

    with pytest.warns(RuntimeWarning, match=r"state-guard.*test_created\.json"):
        _guard_end(started)


def test_no_warning_when_live_stack_owns_every_changed_file(state_dir):
    """没有需要人工过目的东西就不该告警，否则回归日志会被噪声淹没。"""
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0, owned={risk})
    _write(risk, {"current_equity": 100.5, "effective_peak": 101.16, "initial_capital": 100})

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _guard_end(started)


# ── 归属采样：整场会话的 mtime 变化次数才是可靠的归属信号 ────────────────────

def test_sampler_attributes_repeatedly_rewritten_file(state_dir):
    """实盘按自己的周期反复落盘：会话里被改过 >=2 次的文件判归实盘。"""
    risk = _seed(state_dir, live_hb())
    sampler = _LiveWriteSampler(state_dir, interval=0.05).start()
    try:
        for _ in range(6):
            _write(risk, {"current_equity": 101.16, "effective_peak": 101.16,
                          "initial_capital": 100})
            time.sleep(0.07)
    finally:
        owned = sampler.stop()
    assert risk in owned, "心跳 10s / 风控几十秒的持续落盘必须被认出来"


def test_sampler_leaves_single_write_unattributed(state_dir):
    """测试污染一般只写一次；写一次的文件仍要留在 dirty 清单里等人过目。"""
    kill = os.path.join(state_dir, "kill_switch_state.json")
    _seed(state_dir, live_hb())
    sampler = _LiveWriteSampler(state_dir, interval=0.05).start()
    try:
        _write(kill, {"armed": True})
        time.sleep(0.35)
    finally:
        owned = sampler.stop()
    assert kill not in owned


def test_guard_end_uses_the_sampler_to_clear_slow_live_writes(state_dir):
    """端到端：守护自带的采样线程能把慢周期实盘落盘文件从 dirty 里摘掉，于是不告警。

    旧实现只在会话开始后的 12s 里观察，几十秒一次的风控/监控/审计链全被判成污染，
    15:53 那次全量回归的告警清单里 18 个文件大半是这种误报。
    """
    risk = _seed(state_dir, live_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.05)
    assert started["sampler"] is not None
    for _ in range(6):
        _write(risk, {"current_equity": 101.16, "effective_peak": 101.16,
                      "initial_capital": 100})
        time.sleep(0.07)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        plan = _guard_end(started)

    assert plan["skip"][risk] == "live_owned"
    assert not plan["dirty"]


# ── 模式 B：实盘未跑 → 沿用 2026-11-12 的保护 ───────────────────────────────

def test_polluted_state_is_restored_when_stack_is_down(state_dir):
    """实盘不在跑时，测试污染会留到下次重启毒化基线，必须回写。"""
    risk = _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.05)
    assert started["live_at_start"] is False
    assert started["sampler"] is None, "实盘没跑就不必整场采样归属"
    _write(risk, {"current_equity": 96.5, "effective_peak": 96.5, "initial_capital": 44})

    plan = _guard_end(started)

    assert _read(risk)["initial_capital"] == 100, "脏基线必须被还原"
    assert plan["restore"] and risk in plan["restore"]


def test_test_created_state_file_is_deleted_when_stack_is_down(state_dir):
    _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
    junk = os.path.join(state_dir, "risk_budget_state.json")
    _write(junk, {"from_test": True})

    plan = _guard_end(started)

    assert not os.path.exists(junk)
    assert junk in plan["delete"]


def test_deleted_by_test_state_file_is_restored_when_stack_is_down(state_dir):
    kill = os.path.join(state_dir, "kill_switch_state.json")
    _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, snapshot={}, sample_interval=0.0)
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


# ── 2026-11-17 09:17 自伤事故：快照串用把 data/ 整个清空 ─────────────────────
#
# 一个单元用例调用 _guard_start(data_dir=<tmp>) 时没传 snapshot，而旧实现的快照是模块级
# 共享字典：那句 target.clear() 把真会话对实盘 data/ 的快照换成了 tmp 路径。会话结束时
# 实盘没在跑（模式 B），41 个 data/*.json 全部"不在快照里"→ 判成测试新建 → 全删，
# 只能再从 backup/pre_regression_20261116_1750 恢复一遍。

def test_two_sessions_do_not_share_one_snapshot(tmp_path):
    """并发/嵌套的两次 _guard_start 各用各的快照——串用是这次清目录的唯一通路。"""
    dirs = {}
    for name in ("real", "unit"):
        dirs[name] = str(tmp_path / name)
        os.makedirs(dirs[name])
        _write(os.path.join(dirs[name], "risk_status.json"), {"initial_capital": 100})

    started = _guard_start(data_dir=dirs["real"], sample_interval=0.0)   # 真会话
    _guard_start(data_dir=dirs["unit"], sample_interval=0.0)             # 单元用例
    plan = _guard_end(started)

    victim = os.path.join(dirs["real"], "risk_status.json")
    assert not plan["delete"], "另一场会话的文件不许出现在本场清理清单里"
    assert os.path.exists(victim), "实盘状态文件不许因为别人的快照被删"
    assert plan["skip"][victim] == "unchanged"


def test_legacy_shared_snapshot_would_have_wiped_the_state_dir(tmp_path):
    """改前必红的证据：复刻旧的模块级共享快照，第二次 _guard_start 确实会清空第一个目录。"""
    global_state = {}  # 旧实现：_STATE_SNAPSHOT 是模块级字典，所有调用共用

    def legacy_start(data_dir):
        global_state.clear()
        global_state.update(_snapshot_state_dir(data_dir))
        return data_dir

    real = str(tmp_path / "real")
    unit = str(tmp_path / "unit")
    for d in (real, unit):
        os.makedirs(d)
        for name in ("risk_status.json", "kill_switch_state.json", "position_state.json"):
            _write(os.path.join(d, name), {"seed": name})

    legacy_start(real)                    # 真会话快照实盘 data/（3 个文件）
    legacy_start(unit)                    # 单元用例把同一份字典换成 tmp 路径
    snapshot = dict(global_state)
    current = {p: _read(p) for p in _snapshot_state_dir(real)}

    deleted = [p for p in current if p not in snapshot]   # 旧实现的删除判据
    assert len(deleted) == 3, "旧实现把真会话的 3 个文件全判成测试新建"
    for path in deleted:
        os.remove(path)
    assert not os.path.exists(os.path.join(real, "risk_status.json"))

    # 同一场景交给新守护：重新落一份同样的 3 个文件，两次调用互不影响，一个都不会少
    for name in ("risk_status.json", "kill_switch_state.json", "position_state.json"):
        _write(os.path.join(real, name), {"seed": name})
    started = _guard_start(data_dir=real, sample_interval=0.0)
    _guard_start(data_dir=unit, sample_interval=0.0)
    plan = _guard_end(started)
    assert not plan["delete"]
    assert len(_snapshot_state_dir(real)) == 3


def test_empty_snapshot_suppresses_the_whole_delete_batch(state_dir, monkeypatch):
    """快照丢了（空字典）时删除依据不成立：整批取消清理，只留痕，并且不许谎称实盘在跑。"""
    _seed(state_dir, stale_hb())
    monkeypatch.setattr("tests.conftest._MAX_TEST_DELETES", 10 ** 6)  # 只留"空快照"这一道闸
    for i in range(3):
        _write(os.path.join(state_dir, "junk_%d.json" % i), {"i": i})

    started = _guard_start(data_dir=state_dir, sample_interval=0.0)
    started["snapshot"].clear()  # 模拟快照在会话中途丢失/被换走
    with pytest.warns(RuntimeWarning, match=r"state-guard.*取消清理") as rec:
        plan = _guard_end(started)

    assert not plan["delete"] and plan["snapshot_lost"] is True
    assert len(_snapshot_state_dir(state_dir)) == 5, "一个都不许删"
    assert all(c == "delete_suppressed" for c in plan["dirty"].values())
    assert not any("实盘在运行" in str(w.message) for w in rec.list), "实盘没跑就不该这么报"


def test_delete_batch_beyond_the_cap_is_suppressed(state_dir):
    """删除数量超过 _MAX_TEST_DELETES：不是测试 litter，是快照对不上，整批不动。"""
    _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, sample_interval=0.0)
    junk = [os.path.join(state_dir, "junk_%d.json" % i) for i in range(_MAX_TEST_DELETES + 1)]
    for path in junk:
        _write(path, {"junk": path})

    plan = _guard_end(started)

    assert not plan["delete"] and plan["snapshot_lost"] is True
    assert all(os.path.exists(p) for p in junk), "宁可留一堆测试垃圾，也不误删实盘状态"


def test_litter_within_the_cap_is_still_cleaned(state_dir):
    """上限不能把正常的清理能力废掉：会话内新建的少量文件照旧删除。"""
    _seed(state_dir, stale_hb())
    started = _guard_start(data_dir=state_dir, sample_interval=0.0)
    junk = [os.path.join(state_dir, "junk_%d.json" % i) for i in range(_MAX_TEST_DELETES)]
    for path in junk:
        _write(path, {"junk": path})

    plan = _guard_end(started)

    assert "snapshot_lost" not in plan
    assert len(plan["delete"]) == _MAX_TEST_DELETES
    assert not any(os.path.exists(p) for p in junk)
    assert os.path.exists(os.path.join(state_dir, "risk_status.json"))

