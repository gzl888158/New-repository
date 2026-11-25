"""#386 —— 「谁解除了 L0」的 request_id 必须从 HTTP 一路落到磁盘（第 85 轮）

#367/#375 把磁盘侧解除变成了「必须有运营者令牌才能写出的凭证」，但链路中间断了一截：
`dashboard/risk_routes.py:282` 生成 `rid`，控制指令里带 `request_id=rid`，
`orchestration/scheduler/_monitoring.py:452` 用 `verify_disable_proof(disable_proof, request_id)`
核验通过（⇒ `data/control_audit.jsonl` 那行有 rid），然后 `:460` 调用
`risk_gate.disable_kill_switch(reason, by, receipt, actor)` —— **rid 在这里被丢掉**，
`core/kill_switch.py:disable()` 只能自己 `uuid.uuid4()` 另造一个。
结果：状态文件里的 `authorization.request_id` 与控制审计行的 `request_id` 是两个值，
「同一次解除」只能靠时间戳近似对齐（而 #362 实测本机时钟 skew = 11,730 ms）。

本测试钉三件事，全是归因面，不动任何判定：
1. `KillSwitch.disable(request_id=...)` 必须原样落盘（底层能力，改前即成立，作为基线桩）；
2. `RiskGate.disable_kill_switch` 必须接受并转发 `request_id`（改前 TypeError）；
3. 控制通道处理器必须把 `payload["request_id"]` 传下去（改前源码里没有）。
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.kill_switch import KillSwitch  # noqa: E402
from utils.operator_authorization import (  # noqa: E402
    ENV_TOKEN_KEY, RECEIPT_APPLIED_PROOF, verify_disable_block,
)

TOKEN = "unit-test-token-not-a-real-secret-0000"


def _switch(tmp_path, name="kill_switch_state.json"):
    return KillSwitch(state_file=str(tmp_path / name), env_getter=lambda k: TOKEN if k == ENV_TOKEN_KEY else None)


def _arm(ks):
    ks.enable(reason="unit: arm", by="unit")
    assert ks.is_enabled() is True


def test_disable_honors_given_request_id(tmp_path):
    """底层桩：给了 rid 就不该另造一个。"""
    ks = _switch(tmp_path)
    _arm(ks)
    ok = ks.disable(reason="unit: release", by="unit:r85", receipt=RECEIPT_APPLIED_PROOF,
                    actor={"actor_ip": "127.0.0.1", "actor_ua": "pytest",
                           "actor_receipt": RECEIPT_APPLIED_PROOF},
                    request_id="fixed-rid-386")
    assert ok is True
    data = json.load(open(ks._state_file, encoding="utf-8"))
    assert data["enabled"] is False
    assert data["authorization"]["request_id"] == "fixed-rid-386"
    assert verify_disable_block(data["authorization"], lambda k: TOKEN if k == ENV_TOKEN_KEY else None) == ""


def test_risk_gate_forwards_request_id(tmp_path):
    """中间层必须接得住 rid（改前：TypeError: unexpected keyword 'request_id'）。"""
    from core.risk_gate import RiskGate

    rg = object.__new__(RiskGate)
    rg._kill_switch = _switch(tmp_path, "gate_state.json")
    _arm(rg._kill_switch)
    ok = rg.disable_kill_switch(reason="unit", by="unit:r85", receipt=RECEIPT_APPLIED_PROOF,
                                actor={"actor_ip": "127.0.0.1", "actor_ua": "pytest",
                                       "actor_receipt": RECEIPT_APPLIED_PROOF},
                                request_id="forwarded-rid-386")
    assert ok is True
    data = json.load(open(rg._kill_switch._state_file, encoding="utf-8"))
    assert data["authorization"]["request_id"] == "forwarded-rid-386"


def test_control_channel_handler_passes_payload_request_id():
    """处理器不得自己造 rid：磁盘块与 control_audit 行必须共用同一个 id 才算同一次解除。"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src = open(os.path.join(root, "orchestration", "scheduler", "_monitoring.py"),
               encoding="utf-8").read()
    anchor = "def _handle_kill_switch_toggle(self, payload) -> str:"
    assert anchor in src, "锚点失效：控制通道 kill_switch 处理器改名/搬家，本判据需重定位"
    body = src[src.index(anchor):src.index("def _handle_capital_utilization_reset")]
    assert 'request_id=payload.get("request_id"' in body, \
        "#386：rid 在控制通道被丢弃 ⇒ 磁盘块与审计行只能靠时间戳近似对齐"


def test_dashboard_in_process_toggle_forwards_rid():
    """看板同进程直改的那一路也必须用同一个 rid（与 `send_command` 同 id）。"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src = open(os.path.join(root, "dashboard", "risk_routes.py"), encoding="utf-8").read()
    seg = src[src.index("def toggle_kill_switch"):]
    seg = seg[:seg.index("# 单一控制命令通道")]
    assert "request_id=rid" in seg, "#386：同进程解除路径丢弃 rid"


def test_no_new_identity_source_in_handler():
    """同一条判据的反面：处理器不得就地 uuid4() 造一个「看起来像」的 id 冒充归因。"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src = open(os.path.join(root, "orchestration", "scheduler", "_monitoring.py"),
               encoding="utf-8").read()
    body = src[src.index("def _handle_kill_switch_toggle"):src.index("def _handle_capital_utilization_reset")]
    assert "uuid.uuid4()" not in body


def test_missing_request_id_still_attributable(tmp_path):
    """旧指令没有 rid 时：仍然落一个可用值，但不得伪称它与审计行同源——
    判据是「磁盘块里能看出它是自造的」（前缀 self:），便于事后区分链路完整度。"""
    ks = _switch(tmp_path, "nostate.json")
    _arm(ks)
    ok = ks.disable(reason="unit", by="unit:r85", receipt=RECEIPT_APPLIED_PROOF,
                    actor={"actor_ip": "127.0.0.1", "actor_ua": "pytest",
                           "actor_receipt": RECEIPT_APPLIED_PROOF})
    assert ok is True
    data = json.load(open(ks._state_file, encoding="utf-8"))
    rid = data["authorization"]["request_id"]
    assert rid, "rid 为空 ⇒ 事后无从索引"
    assert rid.startswith("self:"), f"自造 rid 必须与转 rid 可区分，实际 {rid}"
