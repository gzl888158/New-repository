"""core.control_channel 单元测试（2-4 第三步：单一控制命令 IPC 通道）。"""
import json
import os
import time

from core.control_audit import ControlCommandGate
from core.control_channel import CommandDispatcher, send_command


def _make(tmp_path):
    ch = str(tmp_path / "ch.jsonl")
    off = str(tmp_path / "off.json")
    aud = str(tmp_path / "audit.jsonl")
    gate = ControlCommandGate(audit_path=aud, expiry_seconds=300.0)
    return ch, off, gate


def _results(aud_path):
    out = []
    with open(aud_path, "r", encoding="utf-8") as f:
        for line in f:
            out.append(json.loads(line))
    return out


def test_roundtrip_applied(tmp_path):
    ch, off, gate = _make(tmp_path)
    aud = gate._audit_path
    seen = []
    rid = send_command("grid_reset", {"symbol": "ETH"}, channel_path=ch, source="t")
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d.register("grid_reset", lambda p: seen.append(p["symbol"]) or "applied:x")
    d.poll()
    assert seen == ["ETH"]
    recs = _results(aud)
    assert len(recs) == 1 and recs[0]["result"] == "applied:x"
    assert recs[0]["request_id"] == rid and recs[0]["source"] == "t"


def test_duplicate_request_id_skipped(tmp_path):
    ch, off, gate = _make(tmp_path)
    aud = gate._audit_path
    calls = []
    send_command("kill_switch_toggle", {"enable": True}, request_id="r1", channel_path=ch)
    send_command("kill_switch_toggle", {"enable": True}, request_id="r1", channel_path=ch)
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d.register("kill_switch_toggle", lambda p: calls.append(p) or "enabled")
    d.poll()
    assert len(calls) == 1
    results = [r["result"] for r in _results(aud)]
    assert results == ["enabled", "duplicate_skipped"]


def test_expired_command_not_executed(tmp_path):
    ch, off, gate = _make(tmp_path)
    aud = gate._audit_path
    calls = []
    old = {"ts": time.time() - 1000, "action": "risk_gate_reset",
           "request_id": "old-1", "source": "t", "payload": {}}
    with open(ch, "w", encoding="utf-8") as f:
        f.write(json.dumps(old) + "\n")
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off, expiry_seconds=300.0)
    d.register("risk_gate_reset", lambda p: calls.append(p) or "applied")
    d.poll()
    assert calls == []
    assert _results(aud)[0]["result"] == "expired"


def test_no_handler_and_malformed(tmp_path):
    ch, off, gate = _make(tmp_path)
    aud = gate._audit_path
    send_command("mystery", {}, channel_path=ch)
    with open(ch, "a", encoding="utf-8") as f:
        f.write("{not json\n")
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d.poll()
    results = [r["result"] for r in _results(aud)]
    assert results == ["no_handler", "malformed"]


def test_offset_persisted_across_instances(tmp_path):
    ch, off, gate = _make(tmp_path)
    calls = []
    send_command("grid_reset", {"symbol": "XRP"}, channel_path=ch)
    d1 = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d1.register("grid_reset", lambda p: calls.append(p) or "applied")
    d1.poll()
    # 第二个实例（模拟重启）：偏移从文件恢复，不重复消费；换独立 gate 排除幂等门掩盖
    gate2 = ControlCommandGate(audit_path=str(tmp_path / "audit2.jsonl"), expiry_seconds=300.0)
    d2 = CommandDispatcher(gate2, channel_path=ch, offset_path=off)
    d2.register("grid_reset", lambda p: calls.append(p) or "applied")
    d2.poll()
    assert len(calls) == 1


def test_missing_offset_consumes_fresh_drops_stale(tmp_path):
    ch, off, gate = _make(tmp_path)
    calls = []
    # 无偏移文件的首次启动：从头读，新鲜命令执行、陈旧命令被 ts 过期检查丢弃
    send_command("grid_reset", {"symbol": "SOL"}, channel_path=ch)
    stale = {"ts": time.time() - 1000, "action": "grid_reset",
             "request_id": "stale-1", "source": "t", "payload": {"symbol": "OLD"}}
    with open(ch, "a", encoding="utf-8") as f:
        f.write(json.dumps(stale) + "\n")
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d.register("grid_reset", lambda p: calls.append(p["symbol"]) or "applied")
    d.poll()
    assert calls == ["SOL"]


def test_handler_error_recorded_not_raised(tmp_path):
    ch, off, gate = _make(tmp_path)
    aud = gate._audit_path

    def boom(_p):
        raise RuntimeError("kaput")

    send_command("risk_gate_reset", {}, channel_path=ch)
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d.register("risk_gate_reset", boom)
    d.poll()  # 不抛出
    assert _results(aud)[0]["result"] == "error:kaput"


def test_truncated_channel_rereads_from_zero(tmp_path):
    ch, off, gate = _make(tmp_path)
    calls = []
    send_command("grid_reset", {"symbol": "A"}, channel_path=ch)
    d = CommandDispatcher(gate, channel_path=ch, offset_path=off)
    d.register("grid_reset", lambda p: calls.append(p["symbol"]) or "applied")
    d.poll()
    # 模拟文件被轮换截断（变小且偏移失效）
    os.remove(ch)
    send_command("grid_reset", {"symbol": "B"}, channel_path=ch)
    d.poll()
    assert calls == ["A", "B"]
