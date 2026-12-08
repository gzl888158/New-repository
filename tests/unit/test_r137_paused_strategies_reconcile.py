"""r137（E2）#523 暂停策略集对账脚本红证测试（只读、只告警）。

判据：
1. AGI paused 与 manager 全 running 一致时 → 无 finding；
2. AGI 记暂停、manager running → critical `agi_paused_but_running`（幽灵暂停集）；
3. AGI 含 manager 未登记策略 → warning `agi_paused_unknown_strategy`；
4. manager 已停（paused/stopped/...）但 AGI 未记 → warning `manager_stopped_not_in_agi`；
5. 状态文件缺失 → warning `state_missing`，exit 0（不误报 critical）；
6. 存在 critical → exit 1（告警面），任何路径都不写文件。
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_module():
    path = ROOT / "scripts" / "ops" / "paused_strategies_reconcile.py"
    spec = importlib.util.spec_from_file_location("paused_strategies_reconcile", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["paused_strategies_reconcile"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_consistent_sets_no_findings():
    mod = _load_module()
    findings = mod.reconcile(
        ["ema_trend"],
        {"ema_trend": "paused", "grid": "running", "scalping": "running"},
    )
    assert findings == []


def test_agi_paused_but_running_is_critical():
    mod = _load_module()
    findings = mod.reconcile(
        ["ema_trend"],
        {"ema_trend": "running", "grid": "running"},
    )
    assert len(findings) == 1
    assert findings[0]["code"] == "agi_paused_but_running"
    assert findings[0]["severity"] == "critical"


def test_agi_paused_unknown_strategy_warns():
    mod = _load_module()
    findings = mod.reconcile(["ghost"], {"grid": "running"})
    assert [f["code"] for f in findings] == ["agi_paused_unknown_strategy"]
    assert findings[0]["severity"] == "warning"


def test_manager_stopped_not_in_agi_warns():
    mod = _load_module()
    findings = mod.reconcile([], {"grid": "stopped", "scalping": "running"})
    assert [f["code"] for f in findings] == ["manager_stopped_not_in_agi"]
    assert findings[0]["severity"] == "warning"


def test_main_missing_state_files_warns_exit0(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    monkeypatch.setattr(mod, "AGI_STATE", tmp_path / "nope_agi.json")
    monkeypatch.setattr(mod, "MANAGER_STATE", tmp_path / "nope_sm.json")
    rc = mod.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "state_missing" in out


def test_main_critical_mismatch_exits_1_and_json_shape(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    agi = tmp_path / "agi.json"
    sm = tmp_path / "sm.json"
    agi.write_text(json.dumps({"paused_strategies": ["ema_trend"]}), encoding="utf-8")
    sm.write_text(json.dumps({"lifecycle_states": {"ema_trend": "running"}}), encoding="utf-8")
    monkeypatch.setattr(mod, "AGI_STATE", agi)
    monkeypatch.setattr(mod, "MANAGER_STATE", sm)
    rc = mod.main(["--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["findings"][0]["code"] == "agi_paused_but_running"
    assert payload["agi_paused"] == ["ema_trend"]
    assert payload["lifecycle_states"] == {"ema_trend": "running"}
