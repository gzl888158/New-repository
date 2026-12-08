"""r135 权益口径审计（只读脚本）红证测试。

被测对象：scripts/ops/equity_caliber_audit.py
- 多源当前权益分歧 >0.5% → critical finding
- 一致快照 → 无 critical
- 峰值族陈旧（peak > current×5 且 is_paused）→ critical（阻塞恢复的死螺旋证据）
- 暂停缺 pause_time → warning
- account_history 时间戳混用格式 → warning
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_module():
    path = ROOT / "scripts" / "ops" / "equity_caliber_audit.py"
    spec = importlib.util.spec_from_file_location("equity_caliber_audit", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["equity_caliber_audit"] = mod
    spec.loader.exec_module(mod)
    return mod


def _risk(**over):
    base = {
        "current_equity": 21.97, "engine_equity": 21.19,
        "peak_equity": 759.35, "effective_peak": 21.33,
        "engine_peak_equity": 461.22, "initial_capital": 21.53,
        "is_paused": True, "pause_reason": "Max drawdown exceeded",
        "pause_owner": "engine:other_reason",
        "resume_receipt_if_requested": "rejected:pause_not_operator_resumable",
        "pause_time": None,
    }
    base.update(over)
    return base


def _monitor(**over):
    base = {"peak_equity": 22.06, "last_known_equity": 21.97}
    base.update(over)
    return base


def _agi(**over):
    base = {"perception": {"equity": 21.97, "equity_status": {"current_equity": 21.97,
                                                              "peak_equity": 22.06}}}
    base.update(over)
    return base


def _hist(rows=None):
    rows = rows or [
        {"total_equity": 21.97, "timestamp": "2026-12-08 14:57:38.083982"},
        {"total_equity": 909.50, "timestamp": "2026-12-06 22:37:14.960459"},
    ]
    return rows


def test_current_equity_divergence_is_critical():
    mod = _load_module()
    report = mod.build_report(
        _risk(current_equity=21.97), _monitor(last_known_equity=20.00),
        _agi(), _hist())
    findings = mod.audit_findings(report)
    codes = {f["code"]: f for f in findings}
    assert "current_equity_divergence" in codes
    assert codes["current_equity_divergence"]["severity"] == "critical"


def test_consistent_snapshot_has_no_critical():
    mod = _load_module()
    report = mod.build_report(_risk(is_paused=False, pause_reason=None,
                                    pause_time=None), _monitor(), _agi(), _hist())
    findings = mod.audit_findings(report)
    critical = [f for f in findings if f["severity"] == "critical"]
    assert critical == []


def test_stale_peak_stack_blocks_resume_when_paused():
    mod = _load_module()
    report = mod.build_report(_risk(), _monitor(), _agi(), _hist())
    findings = mod.audit_findings(report)
    codes = {f["code"]: f for f in findings}
    assert "stale_peak_blocks_resume" in codes
    assert codes["stale_peak_blocks_resume"]["severity"] == "critical"


def test_pause_time_missing_is_warning():
    mod = _load_module()
    report = mod.build_report(_risk(pause_time=None), _monitor(), _agi(), _hist())
    findings = mod.audit_findings(report)
    codes = {f["code"] for f in findings}
    assert "pause_time_missing" in codes


def test_mixed_account_history_timestamp_formats_flagged():
    mod = _load_module()
    hist = _hist() + [{"total_equity": 883.47, "timestamp": "2026-12-02T22:52:51.377585"}]
    report = mod.build_report(_risk(), _monitor(), _agi(), hist)
    findings = mod.audit_findings(report)
    codes = {f["code"] for f in findings}
    assert "account_history_ts_mixed" in codes


def test_report_lists_all_calibers():
    mod = _load_module()
    report = mod.build_report(_risk(), _monitor(), _agi(), _hist())
    fields = {(r["source"], r["field"]) for r in report["calibers"]}
    assert ("risk_status", "engine_peak_equity") in fields
    assert ("equity_monitor", "peak_equity") in fields
    assert ("agi", "equity") in fields
    assert ("account_history", "max") in fields
