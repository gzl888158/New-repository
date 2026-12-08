"""r132 告警通道决策落地（ledger_only）：配置放行 + 两本账只读可见面。

2026-12-08 运营者拍板：正式告警兜底＝data/alerts_failed/ 落盘＋看板可见，
暂不接 Telegram/企微（凭证不填）。据此：
- config: notifications.allow_live_without_delivery=true（显式放行无外部通道实盘）；
- 看板新增只读端点（payload 纯函数在此隔离测试），给两本账提供可见面。
"""
import json
import os
import sys
import types
from functools import reduce

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from dashboard.alerts_routes import _delivery_ledger_payload, _tail_jsonl  # noqa: E402
from live.runner import LiveTradingRunner  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ── 配置与启动门禁 ──────────────────────────────────────────────

def _load_raw_config():
    with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_config_allows_live_without_external_delivery():
    cfg = _load_raw_config()
    assert cfg["notifications"]["allow_live_without_delivery"] is True


def test_config_comment_records_the_decision():
    """决策必须可追溯：置 true 不是默认值，是 12-08 拍板（ledger_only）。"""
    with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
        text = f.read()
    idx = text.index("allow_live_without_delivery: true")
    nearby = text[max(0, idx - 400):idx]
    assert "ledger_only" in nearby
    assert "2026-12-08" in nearby


def _runner_with(cfg):
    """只带 `_check_alert_delivery` 需要的两个成员，避免拉起整个 Runner。"""
    fake = types.SimpleNamespace(_config=cfg)
    fake._cfg = lambda *keys, default=None: (
        reduce(lambda d, k: (d or {}).get(k), keys, cfg) if keys else cfg
    )
    return fake


def test_preflight_passes_without_external_channel_when_override_on():
    cfg = _load_raw_config()
    # 明确构造"无外部通道"：去掉 webhook/telegram 凭据（原始 yaml 里是 ${ENV} 占位）
    cfg.setdefault("monitoring", {})["alert_webhook"] = ""
    cfg["telegram"] = {}
    check = LiveTradingRunner._check_alert_delivery(_runner_with(cfg))
    assert check.passed is True
    assert (check.detail or {}).get("override") is True


def test_preflight_still_fails_closed_without_override():
    """门禁不能被测试改动顺带废掉：override=false 且无通道 ⇒ 必须拒绝。"""
    cfg = _load_raw_config()
    cfg["notifications"]["allow_live_without_delivery"] = False
    cfg.setdefault("monitoring", {})["alert_webhook"] = ""
    cfg["telegram"] = {}
    check = LiveTradingRunner._check_alert_delivery(_runner_with(cfg))
    assert check.passed is False


# ── 投递账本 payload ───────────────────────────────────────────

def _write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def test_payload_reads_receipts_and_counts(tmp_path):
    rows = [
        {"ts": "2026-12-08T12:00:00", "severity": "WARNING", "alert_type": "a",
         "delivery": "no_channel_configured", "channels": []},
        {"ts": "2026-12-08T12:01:00", "severity": "CRITICAL", "alert_type": "b",
         "delivery": "delivered", "channels": ["webhook"]},
        {"ts": "2026-12-08T12:02:00", "severity": "CRITICAL", "alert_type": "c",
         "delivery": "failed_all_channels", "channels": ["webhook"]},
    ]
    _write_jsonl(tmp_path / "alert_delivery.jsonl", rows)
    payload = _delivery_ledger_payload(str(tmp_path), limit=50)
    assert [r["alert_type"] for r in payload["recent_receipts"]] == ["a", "b", "c"]
    assert payload["delivery_counts"] == {
        "no_channel_configured": 1, "delivered": 1, "failed_all_channels": 1,
    }


def test_payload_limit_keeps_newest(tmp_path):
    rows = [{"ts": f"t{i}", "delivery": "delivered", "alert_type": f"t{i}"} for i in range(30)]
    _write_jsonl(tmp_path / "alert_delivery.jsonl", rows)
    payload = _delivery_ledger_payload(str(tmp_path), limit=5)
    assert [r["alert_type"] for r in payload["recent_receipts"]] == ["t25", "t26", "t27", "t28", "t29"]


def test_payload_includes_failed_fallback(tmp_path):
    _write_jsonl(tmp_path / "alert_delivery.jsonl", [])
    failed_dir = tmp_path / "alerts_failed"
    failed_dir.mkdir()
    _write_jsonl(failed_dir / "alerts_2026-12-07.jsonl", [
        {"timestamp": "2026-12-07T13:18:43", "severity": "EMERGENCY",
         "alert_type": "MARGIN_CALL", "message": "x" * 500},
    ])
    _write_jsonl(failed_dir / "alerts_2026-12-08.jsonl", [
        {"timestamp": "2026-12-08T01:00:00", "severity": "CRITICAL",
         "alert_type": "KILL", "message": "y"},
    ])
    payload = _delivery_ledger_payload(str(tmp_path), limit=10)
    files = payload["failed_fallback"]["files"]
    assert [f["file"] for f in files] == ["alerts_2026-12-07.jsonl", "alerts_2026-12-08.jsonl"]
    assert files[0]["size"] > 0 and files[0]["mtime"]
    # recent 取最新一天的落盘，且消息被截断（防看板被长文拖垮）
    recent = payload["failed_fallback"]["recent"]
    assert len(recent) == 1 and recent[0]["alert_type"] == "KILL"


def test_payload_is_fail_soft_on_missing_files(tmp_path):
    payload = _delivery_ledger_payload(str(tmp_path), limit=10)
    assert payload["recent_receipts"] == []
    assert payload["delivery_counts"] == {}
    assert payload["failed_fallback"] == {"files": [], "recent": []}


def test_tail_jsonl_skips_broken_lines(tmp_path):
    p = tmp_path / "alert_delivery.jsonl"
    p.write_text('{"a": 1}\nnot-json\n{"a": 2}\n', encoding="utf-8")
    assert _tail_jsonl(str(p), limit=10) == [{"a": 1}, {"a": 2}]
