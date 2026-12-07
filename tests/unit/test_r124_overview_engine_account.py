"""r124 综合概览：引擎权益口径展示字段（data/risk_status.json 只读快照）。

判据：
1. 新鲜快照：engine_equity/engine_peak_equity/current_equity 逐项透出并按 2 位小数
   四舍五入；external_pnl_exclusion 现为 dict（realized_since_boot/foreign_unrealized_pnl），
   同时兼容旧标量口径；drawdown_basis 现为 dict（engine_denominator），同样兼容旧文本；
2. 过期快照（last_update 早于阈值）：不得把旧值当现状（#486/#491 陈旧种子教训）——
   数值一律 None、is_paused=None，fresh=False；
3. 文件缺失/损坏/缺 last_update：返回空 dict 或 fresh=False，不抛异常、不造 0；
4. 非数值字段 → None（0 是合法数值，不得当缺失）。
"""

import json
from datetime import datetime, timedelta

from dashboard.engine import DashboardEngine


def _write_status(tmp_path, payload):
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "risk_status.json").write_text(
        json.dumps(payload), encoding="utf-8")


def _iso(seconds_ago):
    return (datetime.now() - timedelta(seconds=seconds_ago)).isoformat()


def test_fresh_snapshot_passthrough(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_status(tmp_path, {
        "last_update": _iso(5),
        "engine_equity": 609.1797924789877,
        "engine_peak_equity": 612.5,
        "current_equity": 774.28,
        "is_paused": False,
        "pause_reason": None,
        "drawdown_basis": {"engine_denominator": "effective_peak"},
        "external_pnl_exclusion": {
            "enabled": True,
            "realized_since_boot": 22.608733,
            "foreign_unrealized_pnl": -0.10752,
            "ringfenced_equity": 0.0,
        },
    })
    got = DashboardEngine._read_engine_account_display()
    assert got["fresh"] is True
    assert got["engine_equity"] == 609.18
    assert got["engine_peak_equity"] == 612.5
    assert got["current_equity"] == 774.28
    assert got["external_realized"] == 22.61
    assert got["foreign_unrealized"] == -0.11
    assert got["is_paused"] is False
    assert got["pause_reason"] == ""
    assert got["drawdown_basis"] == "effective_peak"


def test_scalar_exclusion_schema_compat(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_status(tmp_path, {
        "last_update": _iso(5),
        "engine_equity": 609.18,
        "external_pnl_exclusion": 159.123456,
        "drawdown_basis": "engine_peak",
    })
    got = DashboardEngine._read_engine_account_display()
    assert got["fresh"] is True
    assert got["external_realized"] == 159.12
    assert got["foreign_unrealized"] is None
    assert got["drawdown_basis"] == "engine_peak"


def test_stale_snapshot_yields_none_not_old_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_status(tmp_path, {
        "last_update": _iso(3600),
        "engine_equity": 609.18,
        "engine_peak_equity": 612.5,
        "current_equity": 774.28,
        "is_paused": True,
        "external_pnl_exclusion": {"realized_since_boot": 22.61},
    })
    got = DashboardEngine._read_engine_account_display()
    assert got["fresh"] is False
    assert got["engine_equity"] is None
    assert got["engine_peak_equity"] is None
    assert got["current_equity"] is None
    assert got["external_realized"] is None
    assert got["is_paused"] is None


def test_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert DashboardEngine._read_engine_account_display() == {}


def test_corrupt_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "risk_status.json").write_text("{not json", encoding="utf-8")
    assert DashboardEngine._read_engine_account_display() == {}


def test_missing_timestamp_is_not_fresh(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_status(tmp_path, {"engine_equity": 609.18, "is_paused": False})
    got = DashboardEngine._read_engine_account_display()
    assert got["fresh"] is False
    assert got["engine_equity"] is None


def test_non_numeric_fields_are_none_zero_kept(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_status(tmp_path, {
        "last_update": _iso(1),
        "engine_equity": "NaN-ish",
        "engine_peak_equity": None,
        "current_equity": 0,
        "is_paused": True,
    })
    got = DashboardEngine._read_engine_account_display()
    assert got["fresh"] is True
    assert got["engine_equity"] is None
    assert got["engine_peak_equity"] is None
    assert got["current_equity"] == 0.0
    assert got["is_paused"] is True
