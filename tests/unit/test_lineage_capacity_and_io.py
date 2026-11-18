"""#133 lineage 容量 + 落盘 I/O 安全（改前必红反证）

三组断言：
1. 容量：24h 前向窗口在实测节奏下需 ≥288 条，200 条结构性不可成熟。
2. 原子性：落盘失败不得截断既有 lineage（裸 open("w") 会）。
3. 不阻塞：run_cycle 必须把 lineage 落盘挪出事件循环。
"""
import inspect
import json
import math
from collections import deque
from pathlib import Path

import pytest
import yaml

from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator

ROOT = Path(__file__).resolve().parents[2]

# 2026-11-18 实测：live lineage 相邻条目间隔中位 5.006 min（AGI loop_interval_seconds=300）
MEASURED_MIN_PER_ENTRY = 5.006
REQUIRED_ENTRIES_24H = math.ceil(24 * 60 / MEASURED_MIN_PER_ENTRY)  # 288


def _production_max_entries() -> int:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    return int(cfg["agi_orchestrator"]["decision_lineage"]["max_entries"])


def _orch(tmp_path, max_entries):
    return QuantAGIOrchestrator(config={"agi_orchestrator": {"decision_lineage": {
        "enabled": True, "max_entries": max_entries,
        "path": str(tmp_path / "lineage.json"),
    }}})


def _report(cycle):
    return {
        "decision_id": f"agi-dec-{cycle}", "cycle": cycle,
        "timestamp": "2026-11-18T09:00:00", "status": "ok",
        "decision": {"rationale": ["r"]},
        "reflection": {"health_grade": "A", "decision_quality": 0.5},
        "perception": {"equity": 100.0, "market_regime": {"regime": "trend_bullish"}},
        "actions": [], "diagnosis": {"alerts": []},
    }


# ---------- 1. 容量：24h 窗口结构性可成熟 ----------

def test_24h_horizon_requires_288_entries():
    """记分板 DEFAULT_HORIZONS_H 含 24；实测节奏下 24h 需 288 条。"""
    assert REQUIRED_ENTRIES_24H == 288
    src = (ROOT / "scripts" / "ops" / "agi_judgment_scoreboard.py").read_text(encoding="utf-8")
    assert "DEFAULT_HORIZONS_H = (1, 6, 24)" in src


def test_production_retention_covers_24h():
    """改前必红：config.yaml 的 max_entries=200 < 288。"""
    assert _production_max_entries() >= REQUIRED_ENTRIES_24H


def test_200_entries_cannot_mature_24h():
    """反证包络：200 条 × 5.006min = 16.69h，永远够不到 24h。"""
    span_h = (200 - 1) * MEASURED_MIN_PER_ENTRY / 60
    assert span_h == pytest.approx(16.60, abs=0.05)
    assert span_h < 24


def test_production_retention_leaves_margin_over_24h():
    """400 条 ≈ 33.25h，对 24h 留 ≥9h 余量（掉周期/重启不致窗口失效）。"""
    n = _production_max_entries()
    span_h = (n - 1) * MEASURED_MIN_PER_ENTRY / 60
    assert span_h >= 24
    assert span_h - 24 >= 9


def test_deque_eviction_keeps_24h_of_history(tmp_path):
    """行为证明：按生产容量灌满 2 倍条目后，最旧一条仍在 24h 内。"""
    n = _production_max_entries()
    orch = _orch(tmp_path, n)
    for i in range(n * 2):
        orch._append_decision_lineage(_report(i))
    assert len(orch._decision_lineage) == n
    span_h = (len(orch._decision_lineage) - 1) * MEASURED_MIN_PER_ENTRY / 60
    assert span_h >= 24


def test_schema_default_matches_production_retention():
    """缺 key 时的兜底默认不得低于生产口径，否则无 config 部署会退回 200。"""
    orch = QuantAGIOrchestrator(config={"agi_orchestrator": {"decision_lineage": {"enabled": True}}})
    assert orch._lineage_max_entries >= REQUIRED_ENTRIES_24H


def test_clamp_still_bounds_retention():
    """放宽容量不得放开 clamp 上下界（10..2000）。"""
    assert _orch(Path("."), 1)._lineage_max_entries == 10
    assert _orch(Path("."), 99999)._lineage_max_entries == 2000


# ---------- 2. 原子性：失败不得截断既有 lineage ----------

def test_failed_save_leaves_previous_lineage_intact(tmp_path, monkeypatch):
    """改前必红：裸 open(path,"w") 先截断，写入中途失败 ⇒ 整份历史丢失。"""
    path = tmp_path / "lineage.json"
    orch = _orch(tmp_path, 50)
    for i in range(3):
        orch._append_decision_lineage(_report(i))
    before = json.loads(path.read_text(encoding="utf-8"))
    assert len(before) == 3

    def half_write(data, f, **kw):
        f.write('[{"partial":')
        raise OSError("simulated disk full")

    monkeypatch.setattr(json, "dump", half_write)
    orch._append_decision_lineage(_report(99))

    after = json.loads(path.read_text(encoding="utf-8"))
    assert after == before


def test_failed_save_leaves_no_tmp_residue(tmp_path, monkeypatch):
    path = tmp_path / "lineage.json"
    orch = _orch(tmp_path, 50)
    orch._append_decision_lineage(_report(0))

    def boom(data, f, **kw):
        raise OSError("simulated disk full")

    monkeypatch.setattr(json, "dump", boom)
    orch._append_decision_lineage(_report(1))
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_failure_is_warning_not_debug(tmp_path, monkeypatch):
    """失败必须可见（#63 同一课）：debug 级吞掉等于静默丢历史。"""
    from loguru import logger

    orch = _orch(tmp_path, 50)
    orch._append_decision_lineage(_report(0))
    records = []
    sink_id = logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        def boom(data, f, **kw):
            raise OSError("simulated disk full")

        monkeypatch.setattr(json, "dump", boom)
        orch._append_decision_lineage(_report(1))
    finally:
        logger.remove(sink_id)
    assert any("lineage" in r["message"].lower() for r in records)


def test_save_preserves_format_and_content(tmp_path):
    """包络反证：换原子出口不得改变产物格式（indent=2 / 非 ASCII 直写 / default=str）。"""
    path = tmp_path / "lineage.json"
    orch = _orch(tmp_path, 50)
    rep = _report(0)
    rep["decision"]["rationale"] = ["降杠杆：健康骤降"]
    rep["perception"]["equity"] = object()  # 不可序列化 ⇒ 靠 default=str 兜底
    orch._append_decision_lineage(rep)

    text = path.read_text(encoding="utf-8")
    assert "降杠杆：健康骤降" in text
    assert "\\u" not in text
    assert '\n  {' in text or '\n  "' in text
    data = json.loads(text)
    assert isinstance(data, list) and len(data) == 1
    assert data[0]["cycle"] == 0


def test_load_roundtrips_saved_lineage(tmp_path):
    path = tmp_path / "lineage.json"
    orch = _orch(tmp_path, 50)
    for i in range(5):
        orch._append_decision_lineage(_report(i))
    fresh = _orch(tmp_path, 50)
    assert [d["cycle"] for d in fresh._decision_lineage] == [0, 1, 2, 3, 4]


# ---------- 3. 不阻塞事件循环 ----------

def test_run_cycle_offloads_lineage_write():
    """改前必红：run_cycle 同步调用 _append_decision_lineage ⇒ 整份重写压在事件循环上。

    源码级钉子（非行为证明）：co_names 对格式不敏感，源码串对意图敏感。
    """
    fn = QuantAGIOrchestrator.run_cycle
    assert "to_thread" in fn.__code__.co_names
    src = inspect.getsource(fn)
    assert "asyncio.to_thread(self._append_decision_lineage" in src


def test_append_stays_sync_for_direct_callers(tmp_path):
    """offload 只能在调用点做；方法本身改 async 会让既有同步调用点静默失效。"""
    orch = _orch(tmp_path, 50)
    assert not inspect.iscoroutinefunction(orch._append_decision_lineage)
    assert not inspect.iscoroutinefunction(orch._save_decision_lineage)
    orch._append_decision_lineage(_report(0))
    assert len(orch._decision_lineage) == 1