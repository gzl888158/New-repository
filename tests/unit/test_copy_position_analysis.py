"""带单持仓采集、原子快照、PIT 和 shadow 证据测试（全部使用假客户端）。"""
import json
from pathlib import Path

import pytest

from analysis.copy_position_metrics import build_position_metrics
from orchestration.copy_position_wiring import build_copy_position_analysis
from services.copy_position_analysis import CopyPositionAnalysisService, register_copy_position_task

NOW = 2_000_000_000.0


class FakeCopyClient:
    def __init__(self, codes=(), follows=None):
        self.rows = {code: self._row(code) for code in codes}
        self.follows = follows if follows is not None else [
            {"unique_code": code, "nickname": code} for code in codes]
        self.my_result = None
        self.calls = []

    @staticmethod
    def _row(code, side="long"):
        return {
            "ok": True, "source": "live", "unique_code": code,
            "positions": [{"inst_id": "BTC-USDT-SWAP", "side": side,
                           "margin_usdt": 100, "leverage": 10,
                           "open_time": (NOW - 3600) * 1000}],
            "position_summary": {"count": 1, "total_margin_usdt": 100},
            "history_metrics": {"win_rate_pct": 99},
            "weekly_metrics": {"total_return_pct": 500}, "risk_flags": [],
        }

    def get_my(self, inst_type="SWAP", refresh=False):
        self.calls.append(("my", inst_type, refresh))
        if self.my_result is not None:
            return self.my_result
        return {"ok": True, "source": "live", "follows": self.follows}

    def get_leader(self, code, inst_type="SWAP", refresh=False):
        self.calls.append(("leader", code, inst_type, refresh))
        return self.rows[code]

    def get_leaders(self, *args, **kwargs):
        raise AssertionError("analysis must never select from the performance leaderboard")


def _config(tmp_path, codes=(), max_leaders=3, stale=900, retention=7, followed=True):
    return {"okx_copy": {"analysis": {
        "enabled": True, "mode": "shadow", "leader_codes": list(codes),
        "use_followed_if_empty": followed, "max_leaders": max_leaders,
        "interval_seconds": 300, "stale_after_seconds": stale,
        "directory": str(tmp_path / "analysis"), "retention_days": retention,
    }}}


def _service(config, client, clock):
    return CopyPositionAnalysisService(config, client=client, clock=clock,
                                       metrics_builder=build_position_metrics)


def test_live_collection_is_capped_sequential_and_persists_display_only_performance(tmp_path):
    codes = ["AAAAAA", "BBBBBB", "CCCCCC", "DDDDDD"]
    client = FakeCopyClient(codes)
    clock = [NOW]
    service = _service(
        _config(tmp_path, codes), client=client, clock=lambda: clock[0])

    result = service.collect_once()

    assert result == {"ok": True, "observed_at": NOW, "leader_count": 3, "symbol_count": 1}
    assert [call[1] for call in client.calls] == codes[:3]
    assert all(call[0] == "leader" and call[3] is True for call in client.calls)
    latest = json.loads((tmp_path / "analysis" / "latest.json").read_text(encoding="utf-8"))
    assert latest["mode"] == "shadow" and latest["source"] == "live"
    assert latest["leaders"][0]["history_metrics"]["win_rate_pct"] == 99
    assert latest["symbols"]["BTC-USDT-SWAP"]["long_leader_count"] == 3
    assert len(list((tmp_path / "analysis").glob("positions_*.jsonl"))) == 1

    client.calls.clear()
    evidence = service.evidence_for("BTC-USDT-SWAP", "buy")
    assert evidence["schema"] == "copy_position.v1"
    assert evidence["alignment"] == "aligned" and evidence["usable"] is True
    assert evidence["total_margin_usdt"] == 300
    assert client.calls == []  # 信号内零 REST


def test_empty_manual_codes_reuse_only_current_follows(tmp_path):
    client = FakeCopyClient(["AAAAAA", "BBBBBB", "CCCCCC"])
    service = _service(
        _config(tmp_path, max_leaders=2), client=client, clock=lambda: NOW)

    assert service.collect_once()["ok"] is True
    assert client.calls[0] == ("my", "SWAP", True)
    assert [call[1] for call in client.calls[1:]] == ["AAAAAA", "BBBBBB"]


def test_stale_follow_selection_cannot_create_or_refresh_snapshot(tmp_path):
    client = FakeCopyClient(["AAAAAA"])
    client.my_result = {"ok": True, "source": "stale_cache", "follows": client.follows}
    service = _service(_config(tmp_path), client=client, clock=lambda: NOW)

    result = service.collect_once()

    assert result["ok"] is False and result["error"] == "followed_leaders_unavailable"
    assert len(client.calls) == 1
    assert not (tmp_path / "analysis" / "latest.json").exists()


def test_failed_or_stale_member_preserves_last_success_and_original_timestamp(tmp_path):
    codes = ["AAAAAA", "BBBBBB"]
    client = FakeCopyClient(codes)
    clock = [NOW]
    service = _service(
        _config(tmp_path, codes), client=client, clock=lambda: clock[0])
    assert service.collect_once()["ok"] is True
    latest_path = tmp_path / "analysis" / "latest.json"
    original = latest_path.read_bytes()

    client.rows["AAAAAA"] = {"ok": True, "source": "stale_cache", "unique_code": "AAAAAA"}
    clock[0] = NOW + 60
    failed = service.collect_once()
    assert failed["ok"] is False and failed["error"] == "collection_incomplete"
    assert failed["observed_at"] == NOW
    assert latest_path.read_bytes() == original

    clock[0] = NOW + 901
    evidence = service.evidence_for("BTC-USDT-SWAP", "long")
    assert evidence["stale"] is True and evidence["direction"] == "neutral"
    assert evidence["snapshot_direction"] == "long"
    assert evidence["observed_at"] == NOW and "stale" in evidence["reason_codes"]
    assert service.latest()["observed_at"] == NOW


def test_pit_never_reads_future_and_recomputes_staleness_at_historical_time(tmp_path):
    client = FakeCopyClient(["AAAAAA"])
    service = _service(
        _config(tmp_path, ["AAAAAA"], stale=900), client=client, clock=lambda: NOW + 2000)
    assert service.collect_once(now=NOW)["ok"] is True
    client.rows["AAAAAA"] = FakeCopyClient._row("AAAAAA", side="short")
    assert service.collect_once(now=NOW + 2000)["ok"] is True

    assert service.evidence_for("BTC-USDT-SWAP", "long", as_of=NOW - 1)["available"] is False
    first = service.evidence_for("BTC-USDT-SWAP", "long", as_of=NOW + 100)
    assert first["direction"] == "long" and first["stale"] is False
    historical_stale = service.evidence_for("BTC-USDT-SWAP", "long", as_of=NOW + 1000)
    assert historical_stale["observed_at"] == NOW
    assert historical_stale["stale"] is True and historical_stale["direction"] == "neutral"
    second = service.evidence_for("BTC-USDT-SWAP", "long", as_of=NOW + 2000)
    assert second["direction"] == "short" and second["alignment"] == "opposed"


def test_daily_history_retention_is_bounded(tmp_path):
    client = FakeCopyClient(["AAAAAA"])
    service = _service(
        _config(tmp_path, ["AAAAAA"], retention=7), client=client, clock=lambda: NOW)
    assert service.collect_once(now=NOW)["ok"] is True
    old_files = list((tmp_path / "analysis").glob("positions_*.jsonl"))

    assert service.collect_once(now=NOW + 8 * 86400)["ok"] is True

    remaining = list((tmp_path / "analysis").glob("positions_*.jsonl"))
    assert old_files[0] not in remaining
    assert len(remaining) == 1


def test_conflicts_and_missing_symbols_are_explicitly_neutral(tmp_path):
    client = FakeCopyClient(["AAAAAA", "BBBBBB"])
    client.rows["BBBBBB"] = FakeCopyClient._row("BBBBBB", side="short")
    service = _service(
        _config(tmp_path, ["AAAAAA", "BBBBBB"]), client=client, clock=lambda: NOW)
    service.collect_once()

    conflict = service.evidence_for("BTC-USDT-SWAP", "long")
    assert conflict["direction"] == "neutral" and conflict["alignment"] == "conflict"
    assert "leader_direction_disagreement" in conflict["reason_codes"]
    missing = service.evidence_for("ETH-USDT-SWAP", "long")
    assert missing["available"] is False and missing["reason_codes"] == ["symbol_not_found"]
    json.dumps(service.latest(), allow_nan=False)


def test_production_factory_injects_dependencies_and_task_registration_is_unique(tmp_path):
    config = _config(tmp_path, ["AAAAAA"])
    config["okx_copy"]["enabled"] = True
    exchange = object()
    scheduler = type("Scheduler", (), {"config": config, "okx_client": exchange})()
    service = build_copy_position_analysis(scheduler)
    assert service._client._okx_client is exchange
    assert service._metrics_builder is build_position_metrics

    scheduler.copy_position_analysis = service
    scheduler._tasks = {}

    class Pending:
        @staticmethod
        def done():
            return False

    def register(name, coroutine):
        coroutine.close()
        scheduler._tasks[name] = Pending()
        return scheduler._tasks[name]

    scheduler._register_task = register
    register_copy_position_task(scheduler)
    register_copy_position_task(scheduler)
    assert list(scheduler._tasks) == ["copy_position_analysis"]
