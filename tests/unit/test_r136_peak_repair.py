"""r136（E5）签字 peak_repair 流程红证测试。

被测对象：risk/peak_repair.py（提案/校验/消费/归档）＋ risk/global_risk.py 的 boot 消费钩子。
判据（对照 r135 §2 E5 验收指标）：
1. 提案幂等：同输入（basis/values/superseded/note/evidence）同 hash，与 created_at 无关；
2. 未签字文件 boot 0 消费（隔离留证，峰值不动）；
3. 哈希不符（签字后被篡改）boot 0 消费；
4. 合法签字文件：应用值＝签字值、归档到 peak_repair_applied/、journal 审计行、源文件消失；
5. 同 repair_id 重放：journal 不重复、归档幂等（crash 窗口重入安全）；
6. 无文件：None，零副作用（零行为变化）；
7. _initialize_equity 在 engine_peak 恢复之后消费签字文件，repair_id 落 risk_status；
8. 无签字文件时 _initialize_equity 维持既有峰值行为（零行为变化）。
"""
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from risk import peak_repair as pr


VALUES_A = {"peak_equity": 21.9721, "effective_peak": 21.9721, "engine_peak_equity": 21.9721}
SUPERSEDED = {"peak_equity": 759.347, "effective_peak": 21.3298, "engine_peak_equity": 461.2169}
NOTE = "2026-12-08 signed repair r136 (basis A=max(current,initial)) test note"
EVIDENCE = "docs/ops/_r132_flow_peak_reconcile.md"


def _core(**over):
    core = {"basis": "A_max_current_initial", "values": dict(VALUES_A),
            "superseded": dict(SUPERSEDED), "note": NOTE, "evidence": EVIDENCE}
    core.update(over)
    return core


def _proposal(**over):
    return pr.build_proposal(**_core(**over))


def _signed(**over):
    payload = dict(_proposal(**over))
    payload["signature"] = {"signed_by": "operator", "signed_at": "2026-12-08T20:00:00"}
    return payload


def _paths(tmp_path):
    return {
        "path": tmp_path / "peak_repair.json",
        "archive_dir": tmp_path / "peak_repair_applied",
        "journal_path": tmp_path / "peak_repair_journal.jsonl",
    }


def _write(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class TestProposalHash:
    def test_proposal_idempotent_same_inputs_same_hash(self):
        p1 = pr.build_proposal(**_core(), now=datetime(2026, 12, 8, 1, 0, 0))
        p2 = pr.build_proposal(**_core(), now=datetime(2026, 12, 9, 2, 3, 4))
        assert p1["created_at"] != p2["created_at"]
        assert p1["proposal_sha256"] == p2["proposal_sha256"]
        assert len(p1["proposal_sha256"]) == 64

    def test_hash_detects_value_change(self):
        p1 = _proposal()
        changed = dict(VALUES_A, engine_peak_equity=244.52)
        p2 = _proposal(values=changed)
        assert p1["proposal_sha256"] != p2["proposal_sha256"]

    def test_hash_ignores_created_at_and_extra_annotation(self):
        p1 = pr.build_proposal(**_core(), now=datetime(2026, 12, 8, 1), inputs={"current_equity": 21.97})
        p2 = pr.build_proposal(**_core(), now=datetime(2026, 12, 8, 5))
        assert p1["proposal_sha256"] == p2["proposal_sha256"]


class TestApplySignedRepair:
    def test_missing_file_returns_none_and_zero_side_effects(self, tmp_path):
        paths = _paths(tmp_path)
        assert pr.apply_signed_repair(**paths) is None
        assert not paths["archive_dir"].exists()
        assert not paths["journal_path"].exists()

    def test_unsigned_proposal_not_consumed_and_quarantined(self, tmp_path):
        paths = _paths(tmp_path)
        _write(paths["path"], _proposal())  # 提案原件：无 signature 块
        assert pr.apply_signed_repair(**paths) is None
        assert not paths["archive_dir"].exists()
        assert not paths["journal_path"].exists()
        rejected = [p for p in tmp_path.iterdir() if "rejected" in p.name]
        assert rejected, "未签字文件必须隔离留证而不是静默删除"

    def test_hash_mismatch_after_signing_not_consumed(self, tmp_path):
        paths = _paths(tmp_path)
        payload = _signed()
        payload["values"]["engine_peak_equity"] = 244.52  # 签字后被篡改
        _write(paths["path"], payload)
        assert pr.apply_signed_repair(**paths) is None
        assert not paths["archive_dir"].exists()
        assert [p for p in tmp_path.iterdir() if "rejected" in p.name]

    def test_valid_signed_applied_archived_and_journaled(self, tmp_path):
        paths = _paths(tmp_path)
        payload = _signed()
        _write(paths["path"], payload)
        result = pr.apply_signed_repair(**paths, now=datetime(2026, 12, 8, 18, 0, 0), boot_pid=4242)
        assert result is not None
        expected_id = "pr-" + payload["proposal_sha256"][:12]
        assert result["repair_id"] == expected_id
        assert result["values"] == pytest.approx(VALUES_A)
        # 源文件被消费
        assert not paths["path"].exists()
        # 归档：含 applied 溯源块
        archived = json.loads((paths["archive_dir"] / f"peak_repair_{expected_id}.json")
                              .read_text(encoding="utf-8"))
        assert archived["applied"]["repair_id"] == expected_id
        assert archived["applied"]["boot_pid"] == 4242
        assert archived["applied"]["at"] == "2026-12-08T18:00:00"
        # journal：一行，字段齐全
        lines = paths["journal_path"].read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["repair_id"] == expected_id
        assert entry["values"] == pytest.approx(VALUES_A)
        assert entry["proposal_sha256"] == payload["proposal_sha256"]

    def test_replay_same_repair_id_is_idempotent(self, tmp_path):
        paths = _paths(tmp_path)
        payload = _signed()
        _write(paths["path"], payload)
        first = pr.apply_signed_repair(**paths)
        # 模拟「归档后、源文件删除前」崩溃窗口：同一签字文件再次出现
        _write(paths["path"], payload)
        second = pr.apply_signed_repair(**paths)
        assert first["repair_id"] == second["repair_id"]
        lines = paths["journal_path"].read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1, "同 repair_id 重放不得重复记账"
        assert (paths["archive_dir"] / f"peak_repair_{first['repair_id']}.json").exists()


# ---------------------------------------------------------------- boot 钩子

def _risk_cfg(tmp_path):
    return {
        "trading": {"max_drawdown": 0.12, "daily_max_loss": 0.03, "hourly_max_loss": 0.01,
                    "weekly_max_loss": 0.06, "max_consecutive_losses": 5,
                    "total_capital": 21.5341},
        "risk": {
            "margin_call_threshold": 0.8, "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5, "full_close_threshold": 0.8,
            "circuit_breakers": {
                "btc_movement_threshold": 0.05, "btc_movement_window": 300,
                "eth_movement_threshold": 0.05, "liquidation_volume_threshold": 1000000,
                "liquidation_window": 300, "api_timeout": 10,
                "network_timeout": 10, "cool_down_seconds": 300,
            },
        },
        "execution": {"exchange_api_timeout": 10.0},
        "sqlite": {"db_path": str(tmp_path / "trading.db")},
    }


class _StubOKX:
    def get_account_info(self):
        return {"data": [{"totalEq": "21.9721"}]}

    def _parse_account_info(self, info):  # noqa: ARG002
        return SimpleNamespace(total_equity=21.9721)


def _make_gr(monkeypatch, tmp_path):
    import risk.global_risk as gr_mod
    import risk.equity_ledger as el_mod

    status_path = tmp_path / "risk_status.json"
    status_path.write_text(json.dumps({"engine_peak_equity": 461.2169}), encoding="utf-8")
    monkeypatch.setattr(gr_mod, "RISK_STATUS_PATH", str(status_path))
    # r179 批外：r138 双写默认落 ./data/equity_ledger.json（默认参数 def 时绑定，patch 常量无效），
    # 必须包装成显式 tmp 路径，避免测试 fixture 改写实盘 data/equity_ledger.json。
    ledger_path = tmp_path / "equity_ledger.json"
    orig_write = el_mod.atomic_write_ledger
    monkeypatch.setattr(el_mod, "atomic_write_ledger",
                        lambda payload, path=None: orig_write(payload, str(ledger_path)))
    gr = gr_mod.GlobalRiskControl(_risk_cfg(tmp_path), MagicMock(), _StubOKX(), MagicMock())
    return gr_mod, gr, status_path


async def test_initialize_equity_consumes_signed_repair(monkeypatch, tmp_path):
    gr_mod, gr, status_path = _make_gr(monkeypatch, tmp_path)
    applied = {"repair_id": "pr-abc123def456", "basis": "A_max_current_initial",
               "values": dict(VALUES_A), "superseded": dict(SUPERSEDED), "note": NOTE,
               "evidence": EVIDENCE, "applied_at": "2026-12-08T18:00:00", "archived_to": "x"}
    calls = []
    monkeypatch.setattr(gr_mod, "apply_signed_repair",
                        lambda **kw: (calls.append(kw), dict(applied))[1])

    assert await gr._initialize_equity() is True

    assert calls, "boot 必须经签字消费通道（不许旁路直写峰值）"
    assert gr._peak_equity == pytest.approx(21.9721)
    assert gr._effective_peak == pytest.approx(21.9721)
    assert gr._engine_peak_equity == pytest.approx(21.9721)
    assert gr._peak_repair_id == "pr-abc123def456"

    gr._export_risk_status()
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["repair_id"] == "pr-abc123def456"
    assert status["peak_repair"]["values"]["engine_peak_equity"] == pytest.approx(21.9721)


async def test_initialize_equity_without_signed_file_keeps_existing_behavior(monkeypatch, tmp_path):
    gr_mod, gr, _ = _make_gr(monkeypatch, tmp_path)
    monkeypatch.setattr(gr_mod, "apply_signed_repair", lambda **kw: None)

    assert await gr._initialize_equity() is True

    # 零行为变化：既有 r117 engine_peak 恢复（461.2169）照旧，repair 字段为 None
    assert gr._engine_peak_equity == pytest.approx(461.2169)
    assert gr._peak_repair_id is None
    assert gr._peak_repair_info is None


def test_export_risk_status_isolates_equity_ledger_to_tmp(monkeypatch, tmp_path):
    """r179 批外：r138 双写必须隔离到 tmp_path；否则 fixture 改写实盘 data/equity_ledger.json。

    spy 须在 _make_gr 之前装入：_make_gr 的隔离包装把 spy 链到 tmp 路径；
    红灯（未隔离）时 spy 收到默认 path（None），全程不触碰实盘文件。
    """
    import risk.equity_ledger as el_mod

    calls = []
    monkeypatch.setattr(el_mod, "atomic_write_ledger",
                        lambda payload, path=None: (calls.append(path), True)[1])
    gr_mod, gr, _ = _make_gr(monkeypatch, tmp_path)
    gr._export_risk_status()
    assert calls, "r138 双写未被调用（口径变化需同步本用例）"
    assert calls[-1] == str(tmp_path / "equity_ledger.json")
