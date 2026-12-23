"""r219：影子准入记录fail-safe/过滤与研究性反事实计算。"""
import json
import pytest
from types import SimpleNamespace
from execution.shadow_admission import ShadowAdmissionRecorder
from scripts.ops.shadow_admission_report import outcome, summarize, _ts_ms, dedupe_episodes
from unittest.mock import AsyncMock
from execution.order_executor._executor import OrderExecutor
from types import SimpleNamespace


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


def test_r223_dedupe_repeated_signals_keeps_first_of_each_episode():
    base = _row()
    def at(minute, **kw):
        r = {**base, "ts": f"2026-12-22T12:{minute:02d}:00+08:00", **kw}
        return r
    rows = [at(0), at(4), at(10), at(11, direction="short"), at(20)]
    kept = dedupe_episodes(rows, 300)
    assert [r["ts"][14:16] for r in kept] == ["00", "10", "11", "20"]
    chained = [at(0), at(4), at(8), at(12)]
    assert [r["ts"][14:16] for r in dedupe_episodes(chained, 300)] == ["00"]
    assert len(dedupe_episodes(rows, 0)) == 5


def test_r223_stale_grid_anchor_rejected_by_deviation():
    row = {**_row(), "price": 100.6}
    candles = [[_ts_ms(row), 100.0, 100.0, 100.0, 100.0]] + _candles()
    assert outcome(row, candles, 5, 10.0, max_deviation_bps=50.0)["ready"] is False
    assert outcome(_row(), candles, 5, 10.0, max_deviation_bps=50.0)["ready"] is True


def test_r222_shadow_report_cli_direct_script_execution(tmp_path):
    """直接python scripts/ops文件时必须能导入scripts.*并输出报告。"""
    import subprocess, sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "shadow_admission_report.py"
    inp = tmp_path / "rows.jsonl"; ks = tmp_path / "ks.json"; out = tmp_path / "out.json"
    inp.write_text(json.dumps({**_row(), "schema": "shadow_admission.v1"}) + "\n", encoding="utf-8")
    ks.write_text(json.dumps({"BTC-USDT-SWAP": _candles()}), encoding="utf-8")
    r = subprocess.run([sys.executable, str(script), "--input", str(inp), "--klines-json", str(ks),
                        "--out", str(out), "--horizon", "5"], capture_output=True, text=True,
                       encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["evaluated"] == 1


@pytest.mark.asyncio
async def test_r219_execution_trade_cost_block_is_also_shadow_recorded():
    """r209/r217后新暴露的TradeCostAnalyzer block必须进同一影子样本池，但仍是纯观测。"""
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._trade_cost_analyzer = SimpleNamespace(should_open_position=lambda **kw: (False, "vol gap low", None))
    ex._derive_expected_profit_pct = lambda *_: 0.044
    ex._derive_expected_hold_hours = lambda *_: 2
    ex._get_market_volatility = lambda *_: .03
    ex._classify_cost_reason = lambda *_: "insufficient_volatility"
    ex._publish_event = lambda *a, **k: None
    ex._reject_order_async = AsyncMock()
    seen = []
    ex._shadow_admissions = SimpleNamespace(record=lambda sig, reason: seen.append((sig, reason)) or True)
    blocked, _ = await ex._check_trade_cost({"trace_id": "tr1", "signal_id": "s1"}, "XRP-USDT-SWAP", "sell",
        0.744, 8.0, 2, "short", "trend", "trend_entry", "short", False, "ORD1")
    assert blocked is True
    assert len(seen) == 1
    sig, reason = seen[0]
    assert sig["symbol"] == "XRP-USDT-SWAP" and sig["direction"] == "short" and sig["price"] == 0.744
    assert reason == "trade_cost:insufficient_volatility"
    ex._reject_order_async.assert_awaited_once()
