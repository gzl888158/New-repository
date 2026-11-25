# -*- coding: utf-8 -*-
"""r80 ③（台账#355/#356）：解除 KillSwitch 需要运营者授权，且每次尝试都要能归因。

= 实盘成因（11-25，取证不是推测）=
13:08:44.634661 `data/control_commands.jsonl` 落下 `action=kill_switch_toggle enable=false
reason=dashboard_web by=dashboard`，13:09:15.145698 `control_audit.jsonl result=disabled`，
引擎 13:14:25.357403 才自行回武装 ⇒ **L0 空窗 310.2 s**。唯一调用方
`static/dashboard_v2.html:2674 toggleKillSwitch`（`onclick` + `confirm` ⇒ 人的两次点击），
而告警面只有一条 **INFO**（`orchestration/scheduler/_agi_orchestrator.py:235`）＋
`no_channel_configured`。运营者现行令是「KillSwitch 不得由人解除」——本轮把它变成代码。

= 本文件的判据 =
* 武装（enable=true）永远放行：往安全方向走不该被授权面挡。
* 解除必须带运营者令牌（`.env KILLSWITCH_DISABLE_TOKEN`）；**令牌未设置＝一律拒绝**（令的
  默认态就是不许人解除）。
* 引擎执行点独立复验：看板出口拒了不等于通道里进不来；控制通道里只允许携带
  **绑定 request_id 的一次性证明**，令牌明文永不进磁盘、不进日志、不进 payload。
* 归因材料（来源 IP、UA、令牌指纹、回执）落进 `control_audit.jsonl`；`by=dashboard` 这种
  两个进程共用的名字不再单独构成结论。
* 解除事件从 INFO 升 CRITICAL（可见面）。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from utils.operator_authorization import (  # noqa: E402
    ENV_TOKEN_KEY,
    RECEIPT_APPLIED,
    RECEIPT_APPLIED_PROOF,
    RECEIPT_DENIED_ENV_UNSET,
    RECEIPT_DENIED_MISMATCH,
    RECEIPT_DENIED_NOT_SUPPLIED,
    RECEIPT_DENIED_PROOF_MISMATCH,
    RECEIPT_DENIED_PROOF_MISSING,
    RECEIPT_DENIED_PROOF_UNSET,
    RECEIPT_ENABLE_NOT_REQUIRED,
    TOGGLE_RECEIPTS,
    actor_fingerprint,
    actor_record,
    authorize_toggle,
    disable_proof,
    verify_disable_proof,
)

TOKEN = "unit-test-token-不会落盘"


def _env(mapping):
    return lambda k, *a: mapping.get(k, (a[0] if a else None))


# ---------------------------------------------------------------------------
# 谓词层
# ---------------------------------------------------------------------------
def test_receipt_vocabulary_is_closed():
    assert len(set(TOGGLE_RECEIPTS)) == 9, TOGGLE_RECEIPTS
    assert all(r.startswith(("applied:", "denied:", "not_required:")) for r in TOGGLE_RECEIPTS)


def test_enable_is_never_blocked_by_the_authorization_gate():
    """武装＝往安全方向走，即使没有令牌也必须放行（否则保护动作被授权面挡死）。"""
    assert authorize_toggle(True, None, env_getter=_env({})) == RECEIPT_ENABLE_NOT_REQUIRED
    assert authorize_toggle(True, TOKEN, env_getter=_env({ENV_TOKEN_KEY: TOKEN})) == RECEIPT_ENABLE_NOT_REQUIRED


def test_disable_is_denied_when_the_operator_token_is_unset():
    """现行令「不得由人解除」的默认态：env 里没有令牌 ⇒ 拒绝，不是放行。"""
    assert authorize_toggle(False, TOKEN, env_getter=_env({})) == RECEIPT_DENIED_ENV_UNSET
    assert authorize_toggle(False, None, env_getter=_env({})) == RECEIPT_DENIED_ENV_UNSET


def test_disable_needs_the_right_token_not_just_any_token():
    env = _env({ENV_TOKEN_KEY: TOKEN})
    assert authorize_toggle(False, None, env_getter=env) == RECEIPT_DENIED_NOT_SUPPLIED
    assert authorize_toggle(False, "猜的", env_getter=env) == RECEIPT_DENIED_MISMATCH
    assert authorize_toggle(False, TOKEN, env_getter=env) == RECEIPT_APPLIED


def test_proof_binds_to_request_id_and_never_carries_the_token():
    p1 = disable_proof(TOKEN, "req-1")
    p2 = disable_proof(TOKEN, "req-2")
    assert p1 and p2 and p1 != p2, "证明不绑定 request_id ⇒ 换个请求就能重放解除"
    assert TOKEN not in p1 and TOKEN not in actor_fingerprint(TOKEN)
    assert disable_proof(None, "req-1") == ""
    env = _env({ENV_TOKEN_KEY: TOKEN})
    assert verify_disable_proof(disable_proof(TOKEN, "req-1"), "req-1", env_getter=env) == RECEIPT_APPLIED_PROOF
    assert verify_disable_proof(disable_proof(TOKEN, "req-1"), "req-2", env_getter=env) == RECEIPT_DENIED_PROOF_MISMATCH
    assert verify_disable_proof(None, "req-1", env_getter=env) == RECEIPT_DENIED_PROOF_MISSING
    assert verify_disable_proof("x", "req-1", env_getter=_env({})) == RECEIPT_DENIED_PROOF_UNSET


def test_non_ascii_input_is_denied_not_raised():
    """`hmac.compare_digest` 对非 ASCII str 抛 TypeError ⇒ 拒绝路径不落审计行＝归因面丢失。

    这一条是本次改动中**由测试先撞出来**的：初版直接在授权面里抛异常，仪表盘拿到 500，
    `control_audit.jsonl` 一行不写——「谁 tried 解除」这个问句又变回无答案。
    """
    env = _env({ENV_TOKEN_KEY: TOKEN})
    assert authorize_toggle(False, "猜的-中文", env_getter=env) == RECEIPT_DENIED_MISMATCH
    assert verify_disable_proof("乱写-中文", "req-1", env_getter=env) == RECEIPT_DENIED_PROOF_MISMATCH
    assert actor_fingerprint("中文-令牌") != "none"


def test_actor_record_names_the_who_without_naming_the_secret():
    actor = actor_record("127.0.0.1", "Mozilla/5.0", RECEIPT_APPLIED, TOKEN)
    blob = json.dumps(actor, ensure_ascii=False)
    assert TOKEN not in blob, "归因材料里出现令牌明文＝把秘密写进审计账本"
    assert actor["actor_ip"] == "127.0.0.1"
    assert actor["actor_token_fp"] == actor_fingerprint(TOKEN)
    assert actor["actor_token_fp"].startswith("sha256:")
    assert actor_fingerprint(None) == "none"


# ---------------------------------------------------------------------------
# 引擎执行点：控制通道里也要独立复验
# ---------------------------------------------------------------------------
class _Gate:
    def __init__(self):
        self.enabled = []
        self.disabled = []

    def enable_kill_switch(self, reason="", by=""):
        self.enabled.append((reason, by))

    def disable_kill_switch(self, reason="", by="", receipt="", actor=None, request_id=""):
        # #367：授权回执必须沿调用链下推到状态层，所以桩子把它记下来。
        # #386：request_id 同样下推（磁盘块与 control_audit 必须同源），一并记录。
        self.disabled.append((reason, by, receipt, request_id))


def _toggle_handler(tmp_path, monkeypatch):
    from orchestration.scheduler._monitoring import MonitoringMixin

    class _Harness(MonitoringMixin):
        def __init__(self, gate):
            self.risk_gate = gate
            self._control_cmd_dispatcher = None
            self._control_command_gate = None

    monkeypatch.chdir(tmp_path)  # ControlCommandGate 的审计路径是 ./data/…
    gate = _Gate()
    h = _Harness(gate)
    d = h._control_dispatcher()
    return d._handlers["kill_switch_toggle"], gate


def test_engine_refuses_disable_without_a_verified_proof(tmp_path, monkeypatch):
    handler, gate = _toggle_handler(tmp_path, monkeypatch)
    monkeypatch.delenv(ENV_TOKEN_KEY, raising=False)
    receipt = handler({"enable": False, "reason": "dashboard_web", "by": "dashboard"})
    assert receipt == RECEIPT_DENIED_PROOF_UNSET, receipt
    assert gate.disabled == [], "#355 未修：引擎执行点没核验就把 L0 解除了"

    monkeypatch.setenv(ENV_TOKEN_KEY, TOKEN)
    wrong = handler({"enable": False, "request_id": "r-9", "disable_proof": "sha256:deadbeef"})
    assert wrong == RECEIPT_DENIED_PROOF_MISMATCH, wrong
    assert gate.disabled == []
    missing = handler({"enable": False, "request_id": "r-9"})
    assert missing == RECEIPT_DENIED_PROOF_MISSING, missing


def test_engine_applies_disable_only_with_the_matching_proof(tmp_path, monkeypatch):
    handler, gate = _toggle_handler(tmp_path, monkeypatch)
    monkeypatch.setenv(ENV_TOKEN_KEY, TOKEN)
    rid = "req-42"
    receipt = handler({"enable": False, "request_id": rid,
                       "disable_proof": disable_proof(TOKEN, rid),
                       "reason": "运营者下令解除", "by": "dashboard:sha256:abcd"})
    assert receipt == RECEIPT_APPLIED_PROOF, receipt
    assert len(gate.disabled) == 1 and gate.disabled[0][0] == "运营者下令解除"
    assert gate.disabled[0][2] == RECEIPT_APPLIED_PROOF, "#367：回执没下推到状态层"
    assert gate.disabled[0][3] == rid, "#386：rid 没下推 ⇒ 磁盘 authorization.request_id 与 control_audit 行不同源"


def test_engine_handler_survives_a_garbage_proof(tmp_path, monkeypatch):
    """控制通道里的乱填必须收到 `denied:*` 回执，不能靠 `_dispatch_line` 吞异常。"""
    handler, gate = _toggle_handler(tmp_path, monkeypatch)
    monkeypatch.setenv(ENV_TOKEN_KEY, TOKEN)
    for junk in ("乱写-中文", "sha256:", "0" * 200):
        receipt = handler({"enable": False, "request_id": "r-1", "disable_proof": junk})
        assert receipt == RECEIPT_DENIED_PROOF_MISMATCH, (junk, receipt)
    assert gate.disabled == []


def test_engine_enable_path_is_untouched(tmp_path, monkeypatch):
    handler, gate = _toggle_handler(tmp_path, monkeypatch)
    monkeypatch.delenv(ENV_TOKEN_KEY, raising=False)
    assert handler({"enable": True, "reason": "武装", "by": "risk_monitor:margin"}) == "enabled"
    assert gate.enabled == [("武装", "risk_monitor:margin")]


# ---------------------------------------------------------------------------
# 结构闸门：两个执行点都得在，且看板不能把令牌写进通道
# ---------------------------------------------------------------------------
def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_dashboard_exit_gates_disable_before_touching_the_engine():
    src = _src("dashboard/risk_routes.py")
    body = src[src.index("def toggle_kill_switch("):]
    gate_at = body.index("authorize_toggle(")
    audit_at = body.index("append_control_audit(")
    deny_at = body.index('}), 403')
    inproc_at = body.index("risk_gate.enable_kill_switch(")
    send_at = body.index("send_command(")
    assert gate_at < audit_at < deny_at < inproc_at < send_at, (
        "#355 授权面被挪到执行之后＝拒绝只是事后通知，L0 已经被解开了；"
        "审计行排在 403 之后＝拒绝本身不留痕")
    payload = body[body.index("payload = {"):body.index("# In-process toggle")]
    assert "confirm_token" not in payload, "令牌明文被写进控制通道（落盘即泄漏）"
    assert "disable_proof" in payload


def test_dashboard_ui_asks_for_the_token_and_shows_the_deny():
    """出口侧同样要闭环：不问令牌就解除＝13:09:15 那两次点击原样复现。"""
    html = _src("static/dashboard_v2.html")
    fn = html[html.index("async function toggleKillSwitch(btn)"):]
    fn = fn[:fn.index("\n}\n")]
    assert "confirm_token" in fn, "看板解除路径不收集运营者令牌 ⇒ 授权门永远 403，令变成按钮坏"
    assert "data.denied" in fn, "拒绝回执没回到操作者眼前"
    assert "KILLSWITCH_DISABLE_TOKEN" in fn, "解除提示必须说清令牌来自哪个键，否则只能靠猜"
    assert "console.log" not in fn and "alert(body" not in fn, "把请求体打进控制台＝令牌进浏览器日志"


def test_disable_event_is_now_visible_not_info_only():
    """#356：削弱安全的动作只留一行 INFO，等于在告警面上没发生过。"""
    src = _src("orchestration/scheduler/_agi_orchestrator.py")
    block = src[src.index('alert_type = "kill_switch_disabled"') - 400:
                src.index('alert_type = "kill_switch_disabled"') + 60]
    assert '"CRITICAL"' in block.split('alert_type = "kill_switch_disabled"')[0], block
    assert "severity = \"INFO\"" not in src[src.index("def _on_kill_switch_change"):
                                           src.index("def _on_kill_switch_change") + 2000]
    ks = _src("core/kill_switch.py")
    assert 'logger.info(f"✅ Global KillSwitch DISABLED' not in ks, "解除仍只打 INFO 日志"
