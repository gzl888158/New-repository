# -*- coding: utf-8 -*-
"""台账#388/#389/#390（第 86 轮）：L0 → 授权窗口 → 队列 → 消费 → 超时回武装 的接线判据。

覆盖运营者链路的第 2、4、5 步（第 3 步的仲裁切换在 `test_regime_focus_switch_r86.py`）：

    信号 ─其余闸门─▶ L0 判据 ┬─ 有效窗口 & proof_verified ─▶ 放行（rid 与审计同源）
                             ├─ 不在有效窗口（等待类 verdict）─▶ 持久队列 + 告警
                             ├─ verdict 否决（终态类）        ─▶ 归档 denied + 审计，不下单
                             └─ 窗口超时 ─▶ 停止消费 + 重新武装 L0（policy_expiry）

判据取向：等待与否决是两件事。`expired/not_started/no_window` 是「还没授权」⇒ 值得排队等；
`quota_*/out_of_scope/proof/key_set/risk_trip_active/boot_fail_closed/revoked` 是
「这次授权不覆盖你」⇒ 排队等下去也没有意义，当场归档。

本文件在接线落地前应当**全红**：今天 L0 拦截的信号只是进了一个内存死信列表
（`services/signal_processor.py:1687`，重启即丢、无消费方），既没有队列也没有窗口可走。
"""
import asyncio
import os
from datetime import datetime, timedelta

import pytest

from core.authorization_window import AuthorizationWindow
from core.deferred_signal_queue import DeferredSignalQueue
from core.risk_gate import RiskGate, RiskGateResult

RISK_GATE_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TOKEN = "unit-test-token-l0-chain"


class _Env:
    def __init__(self, token=TOKEN):
        self._token = token

    def get(self, key, default=None):
        return self._token if key == "KILLSWITCH_DISABLE_TOKEN" else default

    __call__ = get


class _Audit:
    def __init__(self):
        self.rows = []

    def __call__(self, action="", payload=None, result="", request_id="", source=""):
        self.rows.append({"action": action, "result": result, "request_id": request_id,
                          "payload": payload or {}, "source": source})

    def actions(self):
        return [r["action"] for r in self.rows]


class _KillSwitch:
    """只替 L0 本体：窗口侧只需要 `get_arm_class`，闸门侧只需要 `is_enabled`。"""

    def __init__(self, enabled=True, arm_class="operator"):
        self._enabled = enabled
        self._arm_class = arm_class
        self.enable_calls = []

    def is_enabled(self):
        return self._enabled

    def get_arm_class(self):
        return self._arm_class if self._enabled else "unknown"

    def get_reason(self):
        return "测试武装"

    def enable(self, reason="", by=""):
        self.enable_calls.append((reason, by))
        self._enabled = True
        self._arm_class = "policy_expiry" if by.startswith("authorization") else "risk_auto"


def _gate(kill_switch):
    """绕开完整构造：只装配 L0 分支需要的最小字段（其余闸门在链路里已判定为通过）。"""
    from collections import defaultdict

    gate = object.__new__(RiskGate)
    gate._kill_switch = kill_switch
    gate._total_checks = 0
    gate._total_rejections = 0
    gate._rejections_by_layer = defaultdict(int)
    gate._interception_stats = {}
    gate._interception_log = []
    gate._sqlite_storage = None
    gate._authorization_window = None
    gate._deferred_queue = None
    gate._authz_alert_sink = None
    gate._authz_audit_sink = None
    gate._authz_released = 0
    gate._authz_deferred_count = 0
    gate._authz_alert_at = {}
    gate._position_manager = None
    return gate


def _signal(symbol="SUI-USDT-SWAP", strategy="scalping", direction="short", sid="s-1"):
    return {"signal_id": sid, "symbol": symbol, "strategy_name": strategy,
            "signal_type": f"{strategy}_entry_mean_reversion", "direction": direction,
            "price": 0.6677, "confidence": 0.61}


def _l0_only(gate, sig, is_close=False):
    """只跑 L0 分支：链路里「其余闸门全过」的前件由测试直接给定。"""
    return gate._evaluate_l0_branch(sig, is_close=bool(is_close))


# ══════════════════════════════════════════════════════════════════
# 1. 无窗口：等待 ⇒ 入队 + 告警，且 L0 仍然挡住（绝不因「有队列」而放行）
# ══════════════════════════════════════════════════════════════════
def test_l0_without_window_defers_the_signal(tmp_path):
    audit, ks = _Audit(), _KillSwitch()
    gate = _gate(ks)
    win = AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"), env_getter=_Env(),
                              audit=audit, kill_switch=ks)
    queue = DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"), audit=audit)
    gate.set_authorization_chain(window=win, queue=queue, alerts=audit)

    res = _l0_only(gate, _signal())
    assert res.passed is False
    assert res.blocked_layer.value == "L0_kill_switch"
    assert res.deferred is True
    assert res.authorization["verdict"] in ("no_window", "expired", "not_started")
    assert queue.pending_count() == 1
    assert "signal_deferred" in audit.actions()


def test_deferred_entry_keeps_the_rid_for_later_binding(tmp_path):
    audit = _Audit()
    ks = _KillSwitch()
    gate = _gate(ks)
    win = AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"), env_getter=_Env(),
                              audit=audit, kill_switch=ks)
    queue = DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"), audit=audit)
    gate.set_authorization_chain(window=win, queue=queue, alerts=audit)
    _l0_only(gate, _signal())
    entry = next(iter(queue._index.values()))
    assert entry["request_id"] == audit.rows[-1]["request_id"]      # #386 同源
    assert entry["verdict"] in ("no_window", "expired", "not_started")


def test_deferral_still_alerts_even_with_no_channel(tmp_path):
    """链路第 2 步要求「告警」：投递通道为 0（#340）时也必须留下可查的告警痕迹。"""
    audit = _Audit()
    gate = _gate(_KillSwitch())
    fired = []
    gate.set_authorization_chain(
        window=AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"),
                                   env_getter=_Env(), audit=audit),
        queue=DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"), audit=audit),
        alerts=lambda **kw: fired.append(kw))
    _l0_only(gate, _signal())
    assert fired and fired[0]["severity"] in ("ERROR", "CRITICAL")
    assert fired[0]["alert_type"] == "signal_deferred_waiting_authorization"


def test_queue_write_failure_does_not_execute_anything(tmp_path):
    """判据 1：落不了盘就不算排队——不能因为「排不上」而反过来放行。"""
    audit = _Audit()
    gate = _gate(_KillSwitch())
    bad_queue = DeferredSignalQueue(path=os.path.join(str(tmp_path), "dir"), audit=audit)
    os.makedirs(bad_queue.resolved_path(), exist_ok=True)
    gate.set_authorization_chain(
        window=AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"),
                                   env_getter=_Env(), audit=audit),
        queue=bad_queue, alerts=audit)
    res = _l0_only(gate, _signal())
    assert res.passed is False and res.deferred is False
    assert bad_queue.pending_count() == 0


# ══════════════════════════════════════════════════════════════════
# 2. 有效窗口：L0 让位，但把 window_id / rid 交出去，供下游与审计同源
# ══════════════════════════════════════════════════════════════════
def test_valid_window_releases_l0_and_stamps_the_grant(tmp_path):
    audit = _Audit()
    ks = _KillSwitch()
    win = AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"), env_getter=_Env(),
                              audit=audit, kill_switch=ks)
    out = win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    gate = _gate(ks)
    gate.set_authorization_chain(window=win,
                                 queue=DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"),
                                                           audit=audit),
                                 alerts=audit)
    res = _l0_only(gate, _signal())
    assert res.passed is True
    assert res.authorization["window_id"] == out["window_id"]
    assert res.authorization["request_id"] == out["request_id"]      # #386
    assert res.authorization["verdict"] == ""
    assert ks.is_enabled() is True          # 窗口期间 L0 仍是武装的——没人再需要「解除」


def test_window_denial_archives_instead_of_queueing(tmp_path):
    """终态否决（额度用完）⇒ 审计 + 归档，不入队：等下去也不会轮到。"""
    audit = _Audit()
    ks = _KillSwitch()
    win = AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"), env_getter=_Env(),
                              audit=audit, kill_switch=ks)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"],
              max_orders=1, max_notional_usdt=99)
    win.consume(window_id=win._read()["window_id"], orders=1, notional_usdt=1.0)
    queue = DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"), audit=audit)
    gate = _gate(ks)
    gate.set_authorization_chain(window=win, queue=queue, alerts=audit)

    res = _l0_only(gate, _signal())
    assert res.passed is False and res.deferred is False
    assert res.authorization["verdict"] == "quota_orders"
    assert queue.pending_count() == 0
    assert "signal_archived" in audit.actions()


def test_risk_auto_trip_is_never_covered_by_a_window(tmp_path):
    audit = _Audit()
    ks = _KillSwitch(arm_class="risk_auto")
    win = AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"), env_getter=_Env(),
                              audit=audit, kill_switch=ks)
    win.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"],
              allow_all_symbols=True, allow_all_strategies=True)
    gate = _gate(ks)
    gate.set_authorization_chain(window=win,
                                 queue=DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"),
                                                           audit=audit), alerts=audit)
    res = _l0_only(gate, _signal())
    assert res.passed is False
    assert res.authorization["verdict"] == "risk_trip_active"


def test_close_signals_never_touch_the_window(tmp_path):
    """降风险路径（平仓/止损/止盈）不受 L0 与窗口影响——这条纪律不能因为新功能而动摇。"""
    audit = _Audit()
    ks = _KillSwitch()
    gate = _gate(ks)
    gate.set_authorization_chain(
        window=AuthorizationWindow(path=os.path.join(str(tmp_path), "w.json"),
                                   env_getter=_Env(), audit=audit, kill_switch=ks),
        queue=DeferredSignalQueue(path=os.path.join(str(tmp_path), "q.jsonl"), audit=audit),
        alerts=audit)
    res = _l0_only(gate, _signal(), is_close=True)
    assert res.passed is True
    assert res.authorization == {}
    assert gate._deferred_queue.pending_count() == 0


def test_l0_disarmed_needs_no_window_at_all(tmp_path):
    ks = _KillSwitch(enabled=False)
    gate = _gate(ks)
    res = _l0_only(gate, _signal())
    assert res.passed is True and res.authorization == {} and res.deferred is False


# ══════════════════════════════════════════════════════════════════
# 3. 调度侧：窗口内消费队列；超时立刻停止消费并重新武装 L0
# ══════════════════════════════════════════════════════════════════
class _ChainHost:
    """最小宿主：只挂 AuthorizationChainMixin 需要的接口。"""

    def __init__(self, tmp_path, ks=None, interval_s=5.0):
        from orchestration.scheduler._authorization_chain import AuthorizationChainMixin
        # 混入宿主：本类在前，测试自己的 `_dispatch_deferred_signal` 覆写才生效，
        # 其余链路方法（tick / 回武装 / 消费）全部走 Mixin 的真实实现。
        self.__class__ = type("Host", (self.__class__, AuthorizationChainMixin), {})
        self.audit = _Audit()
        self.kill_switch = ks or _KillSwitch()
        self.window = AuthorizationWindow(
            path=os.path.join(str(tmp_path), "w.json"), env_getter=_Env(),
            audit=self.audit, kill_switch=self.kill_switch)
        self.queue = DeferredSignalQueue(
            path=os.path.join(str(tmp_path), "q.jsonl"), audit=self.audit, max_age_s=60.0)
        # 注入用命名空间属性（Mixin 只认这两个名字，避免与调度器里的泛名相撞）
        self._authz_window = self.window
        self._authz_queue = self.queue
        self.dispatched = []
        self.alerts = []
        self._authz_last_active = None
        self._authz_refresh_default = interval_s
        self.risk_gate = _gate(self.kill_switch)
        self.risk_gate.set_authorization_chain(window=self.window, queue=self.queue,
                                               alerts=lambda **kw: self.alerts.append(kw))

    async def _dispatch_deferred_signal(self, entry):
        self.dispatched.append(entry["entry_id"])
        return True

    def _authz_now(self):
        return datetime.now()


def test_window_opens_then_queued_signals_are_consumed(tmp_path):
    host = _ChainHost(tmp_path)
    # 先在没有窗口时挡两次（走真实闸门 → 入队）
    for i in range(2):
        host.risk_gate._evaluate_l0_branch(_signal(sid=f"s{i}"), is_close=False)
    assert host.queue.pending_count() == 2
    assert host.dispatched == []

    host.window.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    asyncio.run(host._authorization_chain_tick())
    assert len(host.dispatched) == 2
    assert host.queue.pending_count() == 0
    assert host.kill_switch.is_enabled() is True     # 消费不等于解除 L0


def test_window_expiry_stops_consumption_and_rearms_l0_once(tmp_path):
    host = _ChainHost(tmp_path)
    host.window.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    host.queue.push(_signal(sid="after-expiry"), verdict="no_window")
    asyncio.run(host._authorization_chain_tick())
    assert len(host.dispatched) == 1

    # 时间走到窗口之外：同一 tick 里必须停止消费 + 重新武装 + 只武装一次
    path = host.window._resolved_path()
    import json
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    raw["expires_at"] = (datetime.now() - timedelta(seconds=1)).isoformat()
    raw["proof"] = "sha256:" + "0" * 32      # 端点改了 ⇒ proof 也对不上：等价于「窗口不再是那张件」
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(raw, fh)
    host.dispatched.clear()
    asyncio.run(host._authorization_chain_tick())
    assert host.dispatched == []
    assert host.kill_switch.enable_calls, "窗口超时必须回武装 L0"
    reason, by = host.kill_switch.enable_calls[0]
    assert "authorization_window_expired" in reason
    assert by.startswith("authorization_window")
    assert "authorization_window_lapsed" in host.audit.actions()

    # 第二次 tick 不再重复武装（否则每 5 s 刷一次 CRITICAL 历史）
    n_before = len(host.kill_switch.enable_calls)
    asyncio.run(host._authorization_chain_tick())
    assert len(host.kill_switch.enable_calls) == n_before


def test_expired_entries_are_never_dispatched(tmp_path):
    host = _ChainHost(tmp_path)
    old = host.queue.push(_signal(sid="old"), verdict="no_window",
                          now=__import__("time").time() - 300)
    fresh = host.queue.push(_signal(sid="fresh"), verdict="no_window")
    host.window.issue(expires_in_s=600, symbols=["SUI-USDT-SWAP"], strategies=["scalping"])
    asyncio.run(host._authorization_chain_tick())
    assert host.dispatched == [fresh]
    assert host.queue._index[old]["state"] == "expired"
    assert host.queue.stats()["expired"] >= 1


def test_chain_wiring_is_registered_on_the_gate_and_idempotent(tmp_path):
    host = _ChainHost(tmp_path)
    assert host.risk_gate._authorization_window is host.window
    assert host.risk_gate._deferred_queue is host.queue
    host.risk_gate.set_authorization_chain(window=host.window, queue=host.queue)
    assert host.risk_gate._authorization_window is host.window


def test_risk_gate_without_chain_is_unchanged(tmp_path):
    """没接线（老配置、测试、离线工具）时行为必须与今天逐字相同：挡住、不排队。"""
    gate = _gate(_KillSwitch())
    res = _l0_only(gate, _signal())
    assert res.passed is False and res.deferred is False and res.authorization == {}


def test_riskgate_result_fields_are_backward_compatible():
    """新增字段全部带默认值，且 to_dict 里可见——看板与审计不能看不见窗口结论。"""
    r = RiskGateResult(passed=False, action=None, blocked_layer=None)
    assert r.deferred is False and r.authorization == {}
    d = r.to_dict()
    assert "deferred" in d and "authorization" in d


# ══════════════════════════════════════════════════════════════════
# 4. 运营者出口：看板路由 + CLI + 成功路径举证（源级门禁，#144 同族教训）
# ══════════════════════════════════════════════════════════════════
RISK_ROUTES = os.path.join(RISK_GATE_REPO_ROOT, "dashboard", "risk_routes.py")
AUTHZ_ROUTES = os.path.join(RISK_GATE_REPO_ROOT, "dashboard", "authorization_routes.py")
CLI_PATH = os.path.join(RISK_GATE_REPO_ROOT, "scripts", "ops", "issue_authorization_window.py")


def _source(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def test_dashboard_exposes_a_window_exit_and_queue_read():
    """没有出口＝这条链路只能靠人改磁盘（#375 就是这么发生的）。"""
    src = _source(AUTHZ_ROUTES)
    assert "'/api/kill_switch/authorization_window'" in src
    assert "'/api/kill_switch/authorization_window/revoke'" in src
    assert "'/api/kill_switch/deferred_queue'" in src
    # 下发窗口必须与解除同枚令牌：走 authorize_toggle(False, …)，不许自己判令牌
    assert "authorize_toggle(False, supplied)" in src
    assert "confirm_token" in src
    assert "register_authorization_routes(app)" in _source(
        os.path.join(RISK_GATE_REPO_ROOT, "dashboard_api.py"))


def test_dashboard_toggle_success_path_is_auditable():
    """#367/#375 的补口：拒绝有行、成功没行，事后就答不出「谁解除了 L0」。"""
    src = _source(RISK_ROUTES)
    assert "applied:in_process" in src and "queued:control_channel" in src
    assert src.count("append_control_audit(") >= 2


def test_readonly_arm_class_adapter_does_not_construct_kill_switch():
    """看板的 GET 不许实例化 KillSwitch——它的 __init__ 会在凭证不可信时回写盘。"""
    for src in (_source(AUTHZ_ROUTES), _source(RISK_ROUTES)):
        assert "KillSwitch(" not in src
    assert "class _ReadOnlyArmClass" in _source(AUTHZ_ROUTES)


def test_window_routes_reject_without_token_and_report_state():
    """真跑一遍 Flask 出入口：无令牌必须 403＋落审计行，GET 必须返回词表内的结论。"""
    from flask import Flask

    import core.control_audit as ca
    from core.authorization_window import WINDOW_VERDICTS
    from dashboard.authorization_routes import register_routes

    rows = []
    monkey = pytest.MonkeyPatch()
    monkey.setattr(ca, "append_control_audit", lambda *a, **k: rows.append((a, k)))
    try:
        app = Flask("authz-route-test")
        register_routes(app)
        client = app.test_client()
        denied = client.post("/api/kill_switch/authorization_window", json={
            "confirm_token": "wrong-token-should-not-work", "expires_in_s": 60,
            "symbols": ["SUI-USDT-SWAP"], "strategies": ["scalping"]})
        assert denied.status_code == 403, denied.get_json()
        assert denied.get_json()["success"] is False
        assert rows and rows[0][0][2].startswith("denied:"), rows
        assert "KILLSWITCH_DISABLE_TOKEN" not in denied.get_data(as_text=True)

        st = client.get("/api/kill_switch/deferred_queue")
        assert st.status_code == 200 and st.get_json()["success"] is True
        win = client.get("/api/kill_switch/authorization_window")
        assert win.status_code == 200
        assert win.get_json()["verdict"] in WINDOW_VERDICTS
        revoked = client.post("/api/kill_switch/authorization_window/revoke",
                              json={"confirm_token": "wrong-token-should-not-work"})
        assert revoked.status_code == 403
    finally:
        monkey.undo()


def test_cli_never_prints_the_token(tmp_path):
    src = _source(CLI_PATH)
    assert "ENV_TOKEN_KEY" in src            # 只引用键名，值不进输出
    for frag in ("print(f\"{ENV_TOKEN_KEY}", "{token}", "print(token", "args.token"):
        assert frag not in src, frag
    assert "load_dotenv" in src and "--status" in src and "--revoke" in src


def test_cli_help_runs_without_touching_state():
    import subprocess
    import sys as _sys

    proc = subprocess.run([_sys.executable, CLI_PATH, "--help"], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=120,
                          cwd=RISK_GATE_REPO_ROOT)
    assert proc.returncode == 0, proc.stderr[-400:]
    for flag in ("--minutes", "--symbols", "--strategies", "--revoke", "--max-notional"):
        assert flag in proc.stdout, flag


def test_scheduler_registers_the_chain_loop():
    src = _source(os.path.join(RISK_GATE_REPO_ROOT, "orchestration", "scheduler", "_monitoring.py"))
    assert "wire_authorization_chain()" in src
    assert '"authorization_chain"' in src
    sched = _source(os.path.join(RISK_GATE_REPO_ROOT, "orchestration", "scheduler", "_scheduler.py"))
    assert "AuthorizationChainMixin" in sched


def test_processor_surfaces_the_deferral_verdict():
    """链路第 4 步要「可随时导出举证」：日志里必须读得到 verdict/entry_id/rid。"""
    src = _source(os.path.join(RISK_GATE_REPO_ROOT, "services", "signal_processor.py"))
    assert "[AUTHZ-CHAIN]" in src and "entry_id=" in src and "verdict=" in src
    assert '"deferred": deferred' in src

