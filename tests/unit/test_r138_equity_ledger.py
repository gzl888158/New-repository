"""r138（E1）单一 Equity Ledger 红证测试。

判据（对照 r135 §2 E1 验收指标，W1–W2 双写期）：
1. `data/equity_ledger.json` schema `equity_ledger.v1`：{ts, revision, account_equity,
   engine_equity, peaks{account,effective,engine}, initial_capital, drawdowns{account,engine},
   tiers, writers, basis}；revision 单调递增；
2. 原子写（tmp+os.replace）：写后文件完整、无残留 tmp；写失败 best-effort 返回 False；
3. 读者：缺失/损坏/超龄（默认 >30s）返回 None（调用方回退旧源）；漂移 helper 口径 = |ledger−ref|/ref；
4. RiskManager `_export_risk_status` 每 tick 双写 ledger（旧 risk_status.json 保留不动）；
   ledger 写失败不影响 risk_status（fail-open）；
5. observe-only 适配器：allocator.get_equity 决策口径不变、新增观察方法；EquityMonitor
   get_equity_status 增 `ledger_observation` 键（缺失→fresh=False）；均不参与任何决策；
6. `equity_caliber_audit.py` 读 ledger：漂移 >0.5% → critical `equity_ledger_drift`；
   缺失 → warning；超龄（>60s）→ warning；ledger.account_equity 并入 currents 一致性集。
"""
import json
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from risk.equity_ledger import (
    EQUITY_LEDGER_PATH,
    SCHEMA,
    atomic_write_ledger,
    build_ledger_payload,
    ledger_drift_pct,
    read_ledger,
)

LEDGER_REL = os.path.join("data", "equity_ledger.json")


@pytest.fixture(autouse=True)
def _sandbox_cwd(tmp_path, monkeypatch):
    """`./data/*` 全落 tmp：ledger/risk_status 绝不碰实盘目录。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _payload(now=None, account=90.0, engine=88.0, peaks=None):
    return build_ledger_payload(
        account_equity=account,
        engine_equity=engine,
        peaks=peaks or {"account": 100.0, "effective": 100.0, "engine": 95.0},
        initial_capital=100.0,
        tiers={"tier1": 0.10, "tier2": 0.15, "tier3": 0.20, "triggered": 0},
        writer_pid=12345,
        repair_id=None,
        now=now,
    )


def _cfg():
    return {
        "trading": {"max_drawdown": 0.25, "daily_max_loss": 0.03, "hourly_max_loss": 0.025,
                    "weekly_max_loss": 0.06, "max_consecutive_losses": 5, "total_capital": 44},
        "risk": {"margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
                 "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
                 "circuit_breakers": {"btc_movement_threshold": 0.08, "btc_movement_window": 300,
                                      "liquidation_volume_threshold": 100, "liquidation_window": 300,
                                      "api_timeout": 30, "network_timeout": 30}},
        "sqlite": {"db_path": ":memory:"},
    }


def _gr():
    from risk.global_risk import GlobalRiskControl
    gr = GlobalRiskControl(_cfg(), MagicMock(), MagicMock())
    gr._equity_initialized = True
    gr._current_equity = 90.0
    gr._engine_equity = 88.0
    gr._peak_equity = 100.0
    gr._effective_peak = 100.0
    gr._engine_peak_equity = 95.0
    gr._initial_equity = 100.0
    gr._daily_start_equity = 100.0
    gr._hourly_start_equity = 100.0
    gr._weekly_start_equity = 100.0
    gr._force_liquidation = AsyncMock()
    gr._reduce_all_positions = AsyncMock()
    return gr


# ═══════════════════════════════════════════════════════════════
# 1. payload 结构与回撤口径
# ═══════════════════════════════════════════════════════════════

def test_payload_schema_and_fields():
    p = _payload()
    assert p["schema"] == SCHEMA == "equity_ledger.v1"
    assert p["account_equity"] == 90.0
    assert p["engine_equity"] == 88.0
    assert p["peaks"] == {"account": 100.0, "effective": 100.0, "engine": 95.0}
    assert p["initial_capital"] == 100.0
    assert p["tiers"]["tier1"] == 0.10
    assert p["writers"] == {"pid": 12345, "source": "risk_global"}
    assert isinstance(p["basis"], str) and p["basis"]
    assert p["repair_id"] is None
    assert datetime.fromisoformat(p["ts"])  # ts 可解析


def test_payload_drawdowns_computed():
    p = _payload()
    assert p["drawdowns"]["account"] == pytest.approx(0.10)          # (100-90)/100
    assert p["drawdowns"]["engine"] == pytest.approx(7.0 / 95.0)     # (95-88)/95
    p2 = _payload(account=100.0, engine=0.0,
                  peaks={"account": 0.0, "effective": 0.0, "engine": 0.0})
    assert p2["drawdowns"] == {"account": 0.0, "engine": 0.0}        # 分母 0 不炸


# ═══════════════════════════════════════════════════════════════
# 2. 原子写 / 读
# ═══════════════════════════════════════════════════════════════

def test_atomic_write_and_read_roundtrip():
    assert atomic_write_ledger(_payload()) is True
    assert os.path.exists(LEDGER_REL)
    on_disk = json.load(open(LEDGER_REL, encoding="utf-8"))
    assert on_disk["schema"] == SCHEMA
    led = read_ledger()
    assert led is not None and led["account_equity"] == 90.0
    # 无残留 tmp
    leftovers = [n for n in os.listdir("data") if n.endswith(".tmp")]
    assert leftovers == []


def test_atomic_write_revision_monotonic():
    atomic_write_ledger(_payload())
    r1 = json.load(open(LEDGER_REL, encoding="utf-8"))["revision"]
    atomic_write_ledger(_payload())
    r2 = json.load(open(LEDGER_REL, encoding="utf-8"))["revision"]
    assert (r1, r2) == (1, 2)


def test_read_missing_returns_none():
    assert read_ledger() is None


def test_read_corrupt_returns_none():
    with open(LEDGER_REL, "w", encoding="utf-8") as f:
        f.write("{not-json")
    assert read_ledger() is None


def test_read_stale_returns_none():
    atomic_write_ledger(_payload(now=datetime.now() - timedelta(seconds=120)))
    assert read_ledger(max_age_s=30.0) is None
    assert read_ledger(max_age_s=None) is not None   # 不设窗照样可读（审计口径）


def test_read_fresh_within_window():
    atomic_write_ledger(_payload())
    assert read_ledger(max_age_s=30.0) is not None


def test_ledger_drift_pct():
    led = {"account_equity": 90.0}
    assert ledger_drift_pct(led, 90.3) == pytest.approx(0.3 / 90.3, rel=1e-6)
    assert ledger_drift_pct(led, 90.0) == pytest.approx(0.0, abs=1e-12)
    assert ledger_drift_pct(led, 0.0) is None
    assert ledger_drift_pct(None, 90.0) is None
    assert ledger_drift_pct({"account_equity": 0}, 90.0) is None


# ═══════════════════════════════════════════════════════════════
# 3. RiskManager 双写（W1–W2 迁移期）
# ═══════════════════════════════════════════════════════════════

def test_export_risk_status_dual_writes_ledger():
    gr = _gr()
    gr._export_risk_status()
    assert os.path.exists("data/risk_status.json")
    rs = json.load(open("data/risk_status.json", encoding="utf-8"))
    assert rs["current_equity"] == 90.0          # 旧文件保留、口径不动
    led = json.load(open(LEDGER_REL, encoding="utf-8"))
    assert led["schema"] == SCHEMA
    assert led["account_equity"] == 90.0
    assert led["engine_equity"] == 88.0
    assert led["peaks"]["account"] == 100.0
    assert led["peaks"]["engine"] == 95.0
    assert led["drawdowns"]["account"] == pytest.approx(0.10)
    assert led["writers"]["source"] == "risk_global"
    assert led["writers"]["pid"] == os.getpid()
    assert led["revision"] >= 1


def test_export_risk_status_ledger_failure_is_fail_open(monkeypatch):
    import risk.equity_ledger as mod

    def _boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(mod, "atomic_write_ledger", _boom)
    gr = _gr()
    gr._export_risk_status()
    rs = json.load(open("data/risk_status.json", encoding="utf-8"))
    assert rs["current_equity"] == 90.0          # risk_status 不受 ledger 失败影响


# ═══════════════════════════════════════════════════════════════
# 4. observe-only 适配器（不参与决策）
# ═══════════════════════════════════════════════════════════════

def test_allocator_observation_observe_only(monkeypatch):
    from core.capital_adaptive_allocator import CapitalAdaptiveAllocator

    a = object.__new__(CapitalAdaptiveAllocator)
    a._account_manager = None
    a.config = {"trading": {"total_capital": 44}}
    atomic_write_ledger(_payload(account=90.0))
    obs = a.get_equity_ledger_observation()
    assert obs["fresh"] is True
    assert obs["decision_equity"] == pytest.approx(44.0)   # 决策口径不变
    assert obs["ledger_equity"] == pytest.approx(90.0)
    assert obs["drift_pct"] == pytest.approx(abs(90.0 - 44.0) / 44.0, rel=1e-6)
    assert a.get_equity() == pytest.approx(44.0)           # get_equity 行为未切换


def test_allocator_observation_no_ledger():
    from core.capital_adaptive_allocator import CapitalAdaptiveAllocator

    a = object.__new__(CapitalAdaptiveAllocator)
    a._account_manager = None
    a.config = {"trading": {"total_capital": 44}}
    obs = a.get_equity_ledger_observation()
    assert obs == {"fresh": False, "decision_equity": pytest.approx(44.0),
                   "ledger_equity": None, "drift_pct": None}


def test_equity_monitor_status_adds_ledger_observation():
    from core.equity_monitor import EquityMonitor

    m = EquityMonitor(None)
    m._last_known_equity = 90.0
    atomic_write_ledger(_payload(account=90.0))
    status = m.get_equity_status()
    assert status["current_equity"] == 90.0                # 既有键不变
    obs = status["ledger_observation"]
    assert obs["fresh"] is True
    assert obs["ledger_equity"] == 90.0
    assert obs["drift_pct"] == pytest.approx(0.0, abs=1e-12)
    os.remove(LEDGER_REL)
    obs2 = m.get_equity_status()["ledger_observation"]
    assert obs2["fresh"] is False and obs2["ledger_equity"] is None


# ═══════════════════════════════════════════════════════════════
# 5. 审计脚本：ledger 口径 + 漂移监控
# ═══════════════════════════════════════════════════════════════

def _audit(ledger=None, current=90.0):
    from scripts.ops.equity_caliber_audit import audit_findings, build_report

    report = build_report(
        {"current_equity": current, "is_paused": False},
        {}, {}, [], ledger=ledger,
    )
    return report, audit_findings(report)


def test_audit_ledger_drift_critical():
    led = _payload(account=91.0)
    report, findings = _audit(ledger=led, current=90.0)
    codes = {f["code"]: f["severity"] for f in findings}
    assert codes.get("equity_ledger_drift") == "critical"   # 1.11% > 0.5%
    assert report["ledger"]["present"] is True
    assert "ledger.account_equity" in report["currents"]    # 并入一致性集


def test_audit_ledger_missing_warning():
    report, findings = _audit(ledger=None, current=90.0)
    codes = {f["code"]: f["severity"] for f in findings}
    assert codes.get("equity_ledger_missing") == "warning"
    assert report["ledger"]["present"] is False


def test_audit_ledger_stale_warning():
    led = _payload(account=90.0, now=datetime.now() - timedelta(seconds=120))
    report, findings = _audit(ledger=led, current=90.0)
    codes = {f["code"]: f["severity"] for f in findings}
    assert codes.get("equity_ledger_stale") == "warning"
    assert "equity_ledger_drift" not in codes


def test_audit_consistent_ledger_clean():
    atomic_write_ledger(_payload(account=90.0))
    led = read_ledger(max_age_s=None)       # 落盘后 revision=1、ts 新鲜
    report, findings = _audit(ledger=led, current=90.0)
    codes = {f["code"] for f in findings}
    assert not {"equity_ledger_drift", "equity_ledger_missing",
                "equity_ledger_stale"} & codes
    assert report["ledger"]["account_equity"] == 90.0
    assert report["ledger"]["revision"] == 1
