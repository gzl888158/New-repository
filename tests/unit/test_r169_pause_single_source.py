"""r169 / R1-3：暂停状态必须只有一个看板读源（risk_gate_status.json）。

背景（2026-12-12 实盘）：`risk_status.is_paused=True`（EXTREME，manual reset required）
与 `risk_gate_status.trading_paused=False` 同时存在；dashboard 的干预面板分别读两个文件，
运营者会看到互相矛盾的暂停态。修法：主进程导出时把全局熔断并入 risk_gate_status，
dashboard 只读该文件的 `global` / `trading_paused`。

本文件在修前应为红：`build_risk_gate_export` / `kernel.pause_state` 尚不存在。
"""
from datetime import datetime

from orchestration.scheduler._monitoring import build_risk_gate_export
from kernel.pause_state import derive_pause_state


GLOBAL_PAUSED = {
    "is_paused": True,
    "pause_reason": "EXTREME Circuit breaker: rapid_drawdown (manual reset required)",
    "pause_owner": "engine:other_reason",
    "resume_receipt_if_requested": "rejected:pause_not_operator_resumable",
    "pause_time": "2026-12-12T02:42:17",
}


def _gate(l4_paused=False, l5=False, top=False):
    return {
        "L4_daily": {"trading_paused": bool(l4_paused)},
        "L5_emergency": {"emergency_triggered": bool(l5)},
        "trading_paused": bool(top),
    }


def test_global_breaker_is_exported_and_unions_trading_paused():
    out = build_risk_gate_export(_gate(), GLOBAL_PAUSED, now=datetime(2026, 12, 12, 15, 30))
    assert out["global"]["is_paused"] is True
    assert out["global"]["pause_reason"].startswith("EXTREME Circuit breaker")
    assert out["global"]["reset_required"] is True
    assert out["trading_paused"] is True, "全局熔断暂停必须并入单源导出的 trading_paused"
    assert out["pause_source"] == "global"
    assert out["last_update"] == "2026-12-12T15:30:00"


def test_global_idle_keeps_l4_pause_visible():
    out = build_risk_gate_export(_gate(l4_paused=True), {"is_paused": False})
    assert out["global"]["is_paused"] is False
    assert out["global"]["reset_required"] is False
    assert out["trading_paused"] is True
    assert out["pause_source"] == "l4"


def test_no_pause_reports_none_source():
    out = build_risk_gate_export(_gate(), {"is_paused": False})
    assert out["trading_paused"] is False
    assert out["pause_source"] == "none"


def test_empty_global_status_is_fail_safe_not_crash():
    out = build_risk_gate_export(_gate(), None)
    assert out["global"]["is_paused"] is False
    assert out["trading_paused"] is False


def test_derive_pause_state_reads_gate_file_only():
    gate = {
        "global": {"is_paused": True, "pause_reason": "EXTREME Circuit breaker: rapid_drawdown"},
        "l4": {"trading_paused": False},
        "l5": {"emergency_triggered": False},
        "trading_paused": True,
    }
    state = derive_pause_state(gate)
    assert state["global_paused"] is True
    assert state["l4_paused"] is False
    assert state["l5_triggered"] is False
    assert state["effective_paused"] is True
    assert state["source"] == "global"
    assert state["global"]["pause_reason"].startswith("EXTREME")


def test_derive_pause_state_handles_missing_file_as_unknown():
    state = derive_pause_state(None)
    assert state["effective_paused"] is False
    assert state["source"] == "missing"
