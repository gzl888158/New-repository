"""r155：v2 报告 CLI 窗口起点过滤（--since-ts）红绿验证。

预注册口径（`_r154_shadow_paper_design_v2.md` §8 采纳流程）：采纳 v2 时
Stage 1 的 100 笔计数与 ≥4 周窗口自切换时点重起，日常报告需以
`--since-ts` 只统计切换时点之后的意图。本文件验证：
- 缺省（不带 --since-ts）行为不变：全账本统计，inputs.since_ts=null；
- 带 --since-ts：仅该时点及之后的意图进入撮合与 inputs.intents 计数。
"""
import importlib.util
import json
from datetime import datetime
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "ops" / "shadow_paper_report_v2.py"
BASE_TS = int(datetime(2026, 12, 10, 0, 0, 0).timestamp() * 1000)
M1 = 60_000


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "shadow_paper_report_v2_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _iso(minute):
    return datetime.fromtimestamp((BASE_TS + minute * M1) / 1000).isoformat()


def _intent(intent_id, minute):
    return {
        "event": "intent", "intent_id": intent_id, "ts": _iso(minute),
        "trace_id": "trc_" + intent_id, "signal_id": "sid_" + intent_id,
        "symbol": "ARB-USDT-SWAP", "strategy": "grid", "signal_type": "grid_trade",
        "direction": "long", "order_type": "limit",
        "price": 100.0, "quantity": 1.0, "leverage": 1, "confidence": 0.6,
        "is_close": False,
    }


def _verdict(intent_id):
    return {"event": "verdict", "intent_id": intent_id,
            "verdict": "passed", "reason": ""}


def _k(minute, o, h, l, c):
    return [BASE_TS + minute * M1, o, h, l, c]


def _fixtures(tmp_path):
    rows = [
        _intent("SI00000001", 0), _verdict("SI00000001"),
        _intent("SI00000002", 5), _verdict("SI00000002"),
    ]
    intents = tmp_path / "intents.jsonl"
    intents.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    klines = {"ARB-USDT-SWAP": [
        _k(0, 101, 102, 100.5, 101.5),
        _k(1, 100.6, 101.0, 99.8, 100.2),   # SI1 成交 @100
        _k(2, 100.2, 100.5, 99.9, 100.0),
        _k(5, 101, 102, 100.5, 101.5),
        _k(6, 100.6, 101.0, 99.8, 100.2),   # SI2 成交 @100
        _k(7, 100.2, 100.5, 99.9, 100.0),
    ]}
    kl = tmp_path / "klines.json"
    kl.write_text(json.dumps(klines), encoding="utf-8")
    kl15 = tmp_path / "klines15.json"
    kl15.write_text("{}", encoding="utf-8")
    return str(intents), str(kl), str(kl15)


def _run(tmp_path, extra):
    cli = _load_cli()
    intents, kl, kl15 = _fixtures(tmp_path)
    out = tmp_path / "report.json"
    rc = cli.main([
        "--intents", intents, "--klines", kl, "--klines-15m", kl15,
        "--attempts-db", str(tmp_path / "missing.db"),
        "--mirror", str(tmp_path / "missing_mirror.jsonl"),
        "--base-capital", "1000",  # 名义 100U，避免 P1 保证金拒绝干扰本测试
        "--out", str(out), *extra,
    ])
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8"))


def test_default_counts_full_ledger(tmp_path):
    rep = _run(tmp_path, [])
    assert rep["inputs"]["since_ts"] is None
    assert rep["inputs"]["intents"] == 2
    assert rep["modes"]["limit"]["counts"]["filled"] == 2


def test_since_ts_filters_pre_window_intents(tmp_path):
    rep = _run(tmp_path, ["--since-ts", _iso(4)])
    assert rep["inputs"]["since_ts"] == _iso(4)
    assert rep["inputs"]["intents"] == 1
    limit = rep["modes"]["limit"]
    assert limit["counts"]["would_trade"] == 1
    assert limit["counts"]["filled"] == 1
    assert limit["counts"]["unfilled"] == 0


def test_since_ts_bad_value_is_treated_as_none(tmp_path):
    rep = _run(tmp_path, ["--since-ts", "not-a-date"])
    assert rep["inputs"]["since_ts"] == "not-a-date"
    assert rep["inputs"]["intents"] == 2  # 解析失败不筛（保持观测不变）
