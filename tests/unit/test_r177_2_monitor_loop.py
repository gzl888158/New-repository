# -*- coding: utf-8 -*-
"""r177.2 —— 账户级监控循环监督壳：任何单步异常/超时不得杀死 `_monitor_loop`。

事故（12-14，证据 `docs/ops/_r177_account_risk_deepdive.out`）：代理风暴期线程池
饥饿，`_monitor_loop` 内三处裸 `asyncio.wait_for(..., timeout=5s)`
（`_check_manual_controls` / `_check_alert_intervention` / `_export_risk_status`）
抛 TimeoutError 未捕获 → 整条账户级监控静默死亡 6h，
`risk_status.json` / `equity_ledger.json` 停更于 12:08:35.9。

锁定：
  A. 监督壳：迭代体任何未捕获异常（含 IO 超时）→ ERROR 日志 + 下一轮继续；
     仅 `CancelledError` 穿透（停机语义不变）。
  B. `_run_io_step`：三处 IO 步骤统一兜底——TimeoutError→WARNING 且立即返回
     （不等线程结束），其它异常→ERROR，均不得杀死循环。
  C. 心跳：导出每轮执行且跨轮持续（risk_status.last_update 即线上心跳）。
  D. 结构闸门：迭代体内不得再出现裸 `wait_for`，三处步骤必须走 `_run_io_step`。
"""
import ast
import asyncio
import json
import os
import time

import pytest

from risk.global_risk import GlobalRiskControl

RISK_SRC = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "risk", "global_risk.py"))


def _called_names(func_node):
    """收集 Calls 的函数名与全部属性引用（与 r116 源码门禁同一实现）。"""
    names = set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def _make_loop_obj():
    """绕过重型 __init__：只装 _monitor_loop 一轮迭代所需的最小状态。

    四个风控检查与三个 IO 通道全部替身化（绝不触盘/触网），计数即断言面。
    """
    obj = object.__new__(GlobalRiskControl)
    obj._equity_initialized = True          # 跳过权益初始化重试分支
    obj._external_pnl_exclusion_enabled = False  # 跳过框架外台账轮询
    obj._file_io_timeout = 0.05
    obj._monitor_interval = 0.02            # r177.2 新增：监督壳节拍（可测）
    obj.calls = {"account": 0, "position": 0, "losses": 0, "breakers": 0,
                 "manual": 0, "alert": 0, "export": 0}

    async def _account():
        obj.calls["account"] += 1

    async def _position():
        obj.calls["position"] += 1

    async def _losses():
        obj.calls["losses"] += 1

    async def _breakers():
        obj.calls["breakers"] += 1

    def _manual():
        obj.calls["manual"] += 1

    def _alert():
        obj.calls["alert"] += 1

    def _export():
        obj.calls["export"] += 1

    obj._check_account_risk = _account
    obj._check_position_risk = _position
    obj._check_consecutive_losses = _losses
    obj._check_circuit_breakers = _breakers
    obj._check_manual_controls = _manual
    obj._check_alert_intervention = _alert
    obj._export_risk_status = _export
    return obj


async def _run_for(obj, seconds):
    """跑循环固定时长后取消；返回"期间循环是否存活"。"""
    task = asyncio.create_task(obj._monitor_loop())
    await asyncio.sleep(seconds)
    alive = not task.done()
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001 —— 红证期任务会带原始异常结束
        pass
    return alive


# ── A/C. 监督壳 + 心跳 ─────────────────────────────────────────

class TestSupervisorSurvival:
    async def test_loop_beats_across_iterations(self):
        """循环多轮持续，导出心跳跨轮累积（旧实现 sleep(5) 单轮即止 → 红）。"""
        obj = _make_loop_obj()
        alive = await _run_for(obj, 0.45)
        assert alive, "监控循环不应自行结束"
        assert obj.calls["export"] >= 2, f"导出心跳未持续（export={obj.calls['export']}）"
        assert obj.calls["account"] >= 2, f"账户检查未多轮执行（account={obj.calls['account']}）"

    async def test_alert_intervention_timeout_does_not_kill_loop(self):
        """事故复现：alert 通道超过 5s 时限（此处 0.3s vs 0.05s）→ 循环必须存活。"""
        obj = _make_loop_obj()
        state = {"n": 0}

        def _slow_alert():
            state["n"] += 1
            if state["n"] == 1:
                time.sleep(0.30)  # 远超 0.05s 超时（红证期即在此杀死旧循环）
            obj.calls["alert"] += 1

        obj._check_alert_intervention = _slow_alert
        alive = await _run_for(obj, 0.6)
        assert alive, "alert_intervention 超时后循环必须存活（旧实现被 TimeoutError 杀死）"
        assert obj.calls["export"] >= 1, "超时后的下一轮仍须导出（心跳恢复）"

    async def test_account_check_exception_does_not_kill_loop(self):
        """主检查抛异常（已有兜底，回归锁定）→ 循环存活且心跳继续。"""
        obj = _make_loop_obj()

        async def _boom():
            raise RuntimeError("check blown")

        obj._check_account_risk = _boom
        alive = await _run_for(obj, 0.3)
        assert alive
        assert obj.calls["export"] >= 1

    async def test_cancelled_task_propagates(self):
        """停机语义不变：CancelledError 必须穿透监督壳。"""
        obj = _make_loop_obj()
        task = asyncio.create_task(obj._monitor_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# ── B. IO 步骤统一兜底 ────────────────────────────────────────

class TestIoStepGuard:
    async def test_io_step_swallows_exception(self):
        obj = _make_loop_obj()

        def _broken():
            raise ValueError("disk gone")

        await obj._run_io_step("broken_step", _broken)  # 不得抛出

    async def test_io_step_times_out_without_raising(self):
        """超时应立即返回（线程仍在跑但不阻塞循环），且耗时接近 timeout 而非线程时长。"""
        obj = _make_loop_obj()
        obj._file_io_timeout = 0.05

        def _slow():
            time.sleep(0.30)

        started = time.monotonic()
        await obj._run_io_step("slow_step", _slow)
        assert time.monotonic() - started < 0.25, "超时兜底应立即返回，不得等线程结束"


# ── D. 结构闸门 ──────────────────────────────────────────────

class TestStructuralGate:
    def test_iteration_has_no_bare_wait_for(self):
        src = open(RISK_SRC, encoding="utf-8").read()
        tree = ast.parse(src)
        funcs = {n.name: n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert "_monitor_iteration" in funcs, "r177.2 迭代体缺失"
        loop_names = _called_names(funcs["_monitor_loop"])
        assert "_monitor_iteration" in loop_names, "监督壳未接迭代体"
        it_names = _called_names(funcs["_monitor_iteration"])
        assert "_run_io_step" in it_names, "三处 IO 步骤未走统一兜底"
        assert "wait_for" not in it_names, "迭代体内不得再出现裸 wait_for（r177.2 回归）"

    def test_three_io_steps_are_guarded(self):
        src = open(RISK_SRC, encoding="utf-8").read()
        for name in ("_check_manual_controls", "_check_alert_intervention",
                     "_export_risk_status"):
            assert f'self._run_io_step("{name}"' in src, f"{name} 未接 _run_io_step"


# ── E. 心跳看门狗（scheduler 侧，独立于监控循环） ──────────────

from orchestration.scheduler._monitoring import MonitoringMixin  # noqa: E402


class _StubAlert:
    def __init__(self):
        self.calls = []

    async def send_alert(self, alert_type, message, severity="INFO",
                         symbol="", metadata=None):
        self.calls.append({"type": alert_type, "severity": severity})


class TestRiskStatusWatchdog:
    """12-14 事故的第二道防线：即使循环再次死亡，停更 120s 必须被看见。"""

    def _write_status(self, tmp_path, pid):
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        p = data_dir / "risk_status.json"
        p.write_text(json.dumps({"writer": {"pid": pid}}), encoding="utf-8")
        return p

    def _obj(self):
        obj = object.__new__(MonitoringMixin)
        obj.alert_manager = _StubAlert()
        return obj

    async def test_fresh_heartbeat_no_alert(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._write_status(tmp_path, os.getpid())
        obj = self._obj()
        await obj._risk_status_staleness_check()
        assert obj.alert_manager.calls == []

    async def test_stale_own_writer_alerts_once_within_window(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        p = self._write_status(tmp_path, os.getpid())
        old = time.time() - 3600
        os.utime(p, (old, old))
        obj = self._obj()
        await obj._risk_status_staleness_check()
        assert obj.alert_manager.calls, "停更 3600s 必须告警"
        assert obj.alert_manager.calls[0]["severity"] == "CRITICAL"
        await obj._risk_status_staleness_check()
        assert len(obj.alert_manager.calls) == 1, "600s 限频内不得重复告警"

    async def test_stale_other_writer_ignored(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        p = self._write_status(tmp_path, os.getpid() + 1)
        old = time.time() - 3600
        os.utime(p, (old, old))
        obj = self._obj()
        await obj._risk_status_staleness_check()
        assert obj.alert_manager.calls == [], "非本进程写主（上一进程残留）不得告警"
