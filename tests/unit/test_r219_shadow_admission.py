"""r219：影子准入记录fail-safe/过滤与研究性反事实计算。"""
import json
import pytest
from types import SimpleNamespace
from execution.shadow_admission import ShadowAdmissionRecorder
from scripts.ops.shadow_admission_report import outcome, summarize, _ts_ms


def _signal(**kw):
    d = {"symbol": "SUI-USDT-SWAP", "strategy_name": "trend", "direction": "long",
         "price": 100.0, "confidence": .7, "quantity": 3.0, "leverage": 2,
         "signal_type": "trend_entry", "trace_id": "t1"}
    d.update(kw); return d


def test_r219_disabled_off_never_writes(tmp_path):
    p = tmp_path / "s.jsonl"; r = ShadowAdmissionRecorder(str(p), enabled=False)
    assert r.record(_signal(), "capital_focus_strategy_not_focused") is False
    assert not p.exists()


def test_r219_records_only_open_valid_signal(tmp_path):
    p = tmp_path / "nested" / "s.jsonl"; r = ShadowAdmissionRecorder(str(p), enabled=True)
    assert r.record(_signal(), "capital_focus_strategy_not_focused") is True
    assert r.record(_signal(direction="buy"), "x") is False
    assert r.record(_signal(signal_type="dynamic_tp2_stop_close"), "x") is False
    assert r.record(_signal(price=float("nan")), "x") is False
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["strategy"] == "trend"
    assert rows[0]["reject_reason"] == "capital_focus_strategy_not_focused"


def test_r219_io_error_fails_silent(tmp_path):
    blocker = tmp_path / "file"; blocker.write_text("x")
    r = ShadowAdmissionRecorder(str(blocker / "s.jsonl"), enabled=True)
    assert r.record(_signal(), "focus") is False


def _row():
    return {"ts": "2026-12-22T12:00:00+08:00", "direction": "long", "price": 100.0,
            "strategy": "ema_trend", "symbol": "BTC-USDT-SWAP", "reject_reason": "capital_focus_symbol_not_focused"}


def _candles():
    base = _ts_ms(_row())
    return [[base + i * 60000, 100, 105 if i == 1 else 104, 99 if i == 2 else 100, 104] for i in range(1, 6)]


def test_r219_counterfactual_gross_mfe_mae_and_cost():
    out = outcome(_row(), _candles(), 5, 10.0)
    assert out["ready"] and out["gross_bps"] == pytest.approx(400.0)
    assert out["net_bps"] == pytest.approx(390.0) and out["net_win"] is True
    assert out["mfe_bps"] == pytest.approx(500.0) and out["mae_bps"] == pytest.approx(-100.0)
    rep = summarize([(_row(), out)])
    g = rep["strategy_reason|ema_trend|capital_focus_symbol_not_focused"]
    assert g["ready"] == 1 and g["net_mean_bps"] == pytest.approx(390.0)


def test_r219_insufficient_window_unready_not_counted():
    out = outcome(_row(), _candles()[:1], 5, 10.0)
    assert out["ready"] is False
    rep = summarize([(_row(), out)])
    assert rep["strategy_reason|ema_trend|capital_focus_symbol_not_focused"]["ready"] == 0
