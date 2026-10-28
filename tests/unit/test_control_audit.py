"""控制面命令审计层（2-4）单元测试。"""
import json
import os
import time

from core.control_audit import append_control_audit, is_duplicate_request


def test_append_control_audit_writes_jsonl(tmp_path):
    audit_path = str(tmp_path / "control_audit.jsonl")
    append_control_audit(
        "risk_gate_reset", {"reason": "manual", "request_id": "req-1"},
        "applied", request_id="req-1", audit_path=audit_path,
    )
    assert os.path.exists(audit_path)
    with open(audit_path, "r", encoding="utf-8") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["action"] == "risk_gate_reset"
    assert rec["request_id"] == "req-1"
    assert rec["result"] == "applied"
    assert rec["payload"]["reason"] == "manual"


def test_append_control_audit_is_silent_on_unwritable_path(tmp_path):
    # 指向一个目录而非文件，open 会失败 → 静默返回（绝不影响主流程）
    append_control_audit("kill_switch_toggle", {}, "applied", audit_path=str(tmp_path))
    # 不抛异常即通过


def test_is_duplicate_request_semantics():
    assert is_duplicate_request(None, {}) is False
    assert is_duplicate_request("new-id", {}) is False

    seen = {"req-1": time.time()}
    assert is_duplicate_request("req-1", seen) is True

    # 过期（>300s）后不再视为重复
    seen_expired = {"req-2": time.time() - 400.0}
    assert is_duplicate_request("req-2", seen_expired) is False
