"""#439＋#440：看板单侧失联既不能瞎掉取证，也不能被误判成整栈 down。

实盘事实链（docs/ops/daily_report_2026-11-27.md §七）：09:07:01 看门狗还看到 `port_8080:true`，
09:09:02 变 `false` 而 **`pid_alive:true`、heartbeat age 6.8 s**＝引擎侧全绿；09:11:02 却判
「stack down」并拉起 `start.py pid=74644`，09:13:38 报 recovery FAILED，09:17:02 再拉一次
（pid 16644），09:19:39 又 FAILED。引擎 pid 90064 全程没重启（uptime 一路涨到 1623 s）。
后果＝3 条假 CRITICAL＋自愈额度（3 次/小时）被空跑掉 2 次，真出事时额度已没了。

而那次看板到底怎么死的**永远查不到**：`start.py` 用 `stdout=stderr=DEVNULL` 拉起它，
`logs/error_2026-11-27.log` 里 `component="dashboard"` 0 条（只有引擎 pid 写过），
Windows 应用日志 09:05–09:12 也没有任何 python 相关的 1000/1001 事件＝不是原生崩溃。

**边界**：引擎侧的存活判据（心跳新鲜 ∧ pid 活）**逐字不变**——本轮只做拆分与新增，
不做任何放宽；`healthy` 仍然等于两栏之与，所以旧的「整栈全死」路径行为完全一致。
"""
from __future__ import annotations

import ast
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO / "scripts" / "ops") not in sys.path:
    sys.path.insert(0, str(_REPO / "scripts" / "ops"))


def _snap(**over):
    base = {"heartbeat_age": 5.0, "pid": 90064, "pid_alive": True, "port_8080": True,
            "engine_ok": True, "dashboard_ok": True, "healthy": True}
    out = dict(base)
    out.update(over)
    if "healthy" not in over:
        out["healthy"] = out["engine_ok"] and out["dashboard_ok"]
    return out


# ── #440 决策面 ─────────────────────────────────────────────────────────────
def test_dashboard_only_outage_does_not_take_down_the_engine():
    """只有 8080 掉：必须单独处置看板，绝不走 start.py（那会把健康引擎清掉）。"""
    import external_watchdog as wd

    plan = wd.decide({"anomaly_streak": 1, "start_history": [], "dashboard_start_history": []},
                     _snap(port_8080=False, dashboard_ok=False), time.time())
    assert plan["action"] == "dashboard_restart", (
        f"#440 回归：引擎全绿、只有看板掉了，却判成 {plan['action']}——这正是 09:11/09:17 两次空跑 start.py 的判据")


def test_engine_outage_still_starts_the_whole_stack():
    """引擎死、看板活：原「连续两次异常→整栈拉起」链一步不退。"""
    import external_watchdog as wd

    snap = _snap(pid_alive=False, heartbeat_age=600.0, engine_ok=False)
    now = time.time()
    first = wd.decide({"anomaly_streak": 0, "start_history": []}, snap, now)
    second = wd.decide({"anomaly_streak": 1, "start_history": []}, snap, now)
    assert (first["action"], second["action"]) == ("suspect", "start")


def test_dashboard_restart_consumes_its_own_budget_only():
    """看板自愈不得占用引擎的 3 次/小时额度，也不能被引擎额度反向放行。"""
    import external_watchdog as wd

    now = time.time()
    snap = _snap(port_8080=False, dashboard_ok=False)
    plan = wd.decide({"anomaly_streak": 0, "start_history": [now - 30],
                      "dashboard_start_history": []}, snap, now)
    assert plan["action"] == "dashboard_restart", "引擎额度里有记录，就把看板自愈一起限频了"

    capped = wd.decide({"anomaly_streak": 0, "start_history": [],
                        "dashboard_start_history": [now - 60, now - 120, now - 180]}, snap, now)
    assert capped["action"] == "dashboard_rate_limited", "看板自愈没有自己的限频闸＝可以每 2 分钟 spawn 一次"
    assert capped["streak"] == 0, "看板故障不该累加引擎异常计数（累加后下次引擎抖动会提前拉起整栈）"


def test_probe_reports_two_columns_and_keeps_healthy_as_the_and(monkeypatch):
    import external_watchdog as wd

    monkeypatch.setattr(wd, "_read_heartbeat", lambda: {
        "pid": 1234, "last_update": wd.datetime.now().isoformat()})
    monkeypatch.setattr(wd, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(wd, "_port_open", lambda *a, **k: False)
    snap = wd.probe()
    assert snap["engine_ok"] is True and snap["dashboard_ok"] is False
    assert snap["healthy"] is False, "healthy 必须仍是两栏之与（不得借拆分放宽存活判据）"

    monkeypatch.setattr(wd, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(wd, "_port_open", lambda *a, **k: True)
    snap2 = wd.probe()
    assert snap2["engine_ok"] is False and snap2["dashboard_ok"] is True
    assert snap2["healthy"] is False, "引擎死、端口活必须判 down（拆分后仍不许漏判）"


def test_decision_table_self_test_covers_both_directions():
    import external_watchdog as wd

    assert wd.self_test() == 0, "决策表自检变红＝拉起链的判据被改动而没同步自检"


def test_dashboard_only_action_does_not_call_start_py(monkeypatch, tmp_path):
    """处置面：`dashboard_restart` 只能 spawn 看板，绝不能碰 start.py。"""
    import external_watchdog as wd

    spawned = []
    monkeypatch.setattr(wd, "STATE_FILE", tmp_path / "watchdog_state.json")
    monkeypatch.setattr(wd, "STATE_DIR", tmp_path)
    monkeypatch.setattr(wd, "_load_state", lambda: {"anomaly_streak": 0, "start_history": [],
                                                   "dashboard_start_history": [], "last_result": {}})
    monkeypatch.setattr(wd, "probe", lambda: _snap(port_8080=False, dashboard_ok=False))

    class _P:
        pid = 4242

    def _fake_spawn(script, tag):
        spawned.append(script)
        return _P()

    monkeypatch.setattr(wd, "_spawn", _fake_spawn)
    monkeypatch.setattr(wd, "push_alert", lambda *a, **k: None)
    monkeypatch.setattr(wd, "DASHBOARD_READY_SECONDS", 1)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    rc = wd.run()
    assert spawned == [wd.DASHBOARD_SCRIPT], f"拉起脚本清单被越界：{spawned}"
    assert wd.START_SCRIPT not in spawned
    assert rc in (0, 1)


# ── #439 取证面 ─────────────────────────────────────────────────────────────
def _popens_with_devnull(tree: ast.Module) -> list:
    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not (
                isinstance(node.func, ast.Attribute) and node.func.attr == "Popen"):
            continue
        for kw in node.keywords:
            if kw.arg in ("stdout", "stderr"):
                src = ast.unparse(kw.value)
                if "DEVNULL" in src and "_child_io" not in src and "_io" not in src:
                    bad.append((kw.arg, node.lineno, src))
    return bad


@pytest.mark.parametrize("rel", ["start.py", "scripts/ops/external_watchdog.py"])
def test_launcher_captures_child_stderr_instead_of_devnull(rel):
    """#439：子进程句柄不得再是 DEVNULL——否则下一次看板死亡仍然无迹可查。"""
    tree = ast.parse((_REPO / rel).read_text(encoding="utf-8-sig"))
    bad = _popens_with_devnull(tree)
    assert not bad, f"{rel} 仍把子进程输出丢进 DEVNULL：{bad}"


def test_child_io_falls_back_to_devnull_never_raises(tmp_path, monkeypatch):
    """取证面不得反过来阻断启动链：文件打不开时必须退回 DEVNULL 而不是抛异常。"""
    import subprocess

    import external_watchdog as wd

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(wd, "ROOT", tmp_path)
    monkeypatch.setattr(Path, "open", _boom)
    assert wd._child_io("probe_tag") is subprocess.DEVNULL


def test_start_py_child_io_helper_exists():
    tree = ast.parse((_REPO / "start.py").read_text(encoding="utf-8-sig"))
    names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert "_child_io" in names, "start.py 没有 stderr 落盘 helper＝#439 只修了一半"
