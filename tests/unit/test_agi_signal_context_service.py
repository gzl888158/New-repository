"""AGI 逐信号服务：shadow/enforce、方向证据、校准与成本后 EV。"""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from decision.confidence_calibrator import ConfidenceCalibrator
from services.agi_direction_evidence import read_direction_evidence
from services.agi_signal_context import AgiSignalContextService
from services.market_regime_engine import MarketRegimeEngine


class _Regime:
    def __init__(self, second_direction=0.8):
        now = datetime.now(timezone.utc).timestamp()
        self.evidence = {
            "1H": {"direction": 0.8, "adx": 30.0, "observed_at": now, "votes": {}},
            "4H": {"direction": second_direction, "adx": 30.0, "observed_at": now, "votes": {}},
        }

    def get_symbol_regime(self, symbol):
        return {"regime": "trend_bullish", "data_stale": False}


class _Calibrated:
    def calibrate_with_metadata(self, score):
        return {
            "status": "calibrated", "probability": 0.8,
            "sample_count": 200, "version": "test.v1", "reliability": 0.9,
        }


@pytest.fixture(autouse=True)
def _stub_service_direction_evidence(monkeypatch):
    monkeypatch.setattr(
        "services.agi_signal_context.read_direction_evidence",
        lambda engine, symbol: engine.evidence)


def _config(mode="shadow", strategies=None):
    return {
        "agi_signal": {"mode": mode, "enforce_strategies": strategies or []},
        "execution": {
            "taker_fee": 0.0, "backtest_slippage_rate": 0.0, "funding_rate": 0.0,
        },
    }


def _signal(**updates):
    signal = {
        "trace_id": "trace-1", "signal_id": "signal-1",
        "symbol": "BTC-USDT-SWAP", "strategy_name": "trend",
        "direction": "long", "signal_type": "open", "confidence": 0.7,
        "price": 100.0, "quantity": 1.0, "take_profit": 200.0, "stop_loss": 90.0,
    }
    signal.update(updates)
    return signal


def test_shadow_records_uncalibrated_score_without_blocking():
    service = AgiSignalContextService(_config(), _Regime(), ConfidenceCalibrator())

    signal = service.finalize(service.build(_signal()))

    context = signal["decision_context"]
    assert "decision_context_error" not in signal
    assert context["direction"] == "long"
    assert context["direction_accepted"] is True
    assert context["calibrated_probability"] is None
    assert context["calibration_status"] == "insufficient_samples"
    assert context["calibration_score"] == pytest.approx(0.74)
    assert context["net_ev_usdt"] is None


def test_enforce_rejects_conflicting_direction_without_reversing():
    service = AgiSignalContextService(
        _config("enforce", ["trend"]), _Regime(second_direction=-0.8), _Calibrated())

    signal = service.finalize(service.build(_signal()))

    assert signal["decision_context"]["direction"] == "neutral"
    assert signal["decision_context"]["direction_accepted"] is False
    assert "DIRECTION_NOT_ACCEPTED" in signal["decision_context_error"]
    assert "RISK_FLAG:path_evidence_insufficient" in signal["decision_context_error"]


def test_final_ev_uses_latest_quantity_and_all_configured_costs():
    service = AgiSignalContextService(_config(), _Regime(), _Calibrated())
    built = service.build(_signal())

    signal = service.finalize({**built, "quantity": 2.0})

    # 0.8*(200-100)*2 - 0.2*(100-90)*2 = 156；本测试成本均为 0。
    assert signal["decision_context"]["net_ev_usdt"] == pytest.approx(156.0)
    assert signal["decision_context"]["calibrated_probability"] == 0.8


def test_close_context_preserves_ids_and_never_enforces_open_gates():
    service = AgiSignalContextService(_config("enforce", ["trend"]), None, None)

    signal = service.finalize(service.build(_signal(
        direction="close", signal_type="stop_loss", reduce_only=True)))

    assert signal["decision_context"]["trace_id"] == "trace-1"
    assert signal["decision_context"]["signal_id"] == "signal-1"
    assert "decision_context_error" not in signal


def test_direction_evidence_uses_collection_time_and_never_calls_exchange(monkeypatch):
    client = MagicMock()
    engine = MarketRegimeEngine({}, okx_client=client)
    now = datetime.now(timezone.utc).timestamp()
    engine._symbol_last_ok_time["BTC-USDT-SWAP"] = now
    engine._kline_cache["BTC-USDT-SWAP_1H"] = [{}]
    engine._kline_cache["BTC-USDT-SWAP_4H"] = [{}]
    monkeypatch.setattr(
        engine, "_extract_ohlc",
        lambda symbol, timeframe: (list(range(20)), list(range(20)), list(range(20))))
    monkeypatch.setattr(
        "services.agi_direction_evidence.compute_trend_vote",
        lambda *args, **kwargs: {"direction": 0.8, "adx": 30.0, "votes": {"long": 1}})

    evidence = read_direction_evidence(engine, "BTC-USDT-SWAP")

    assert set(evidence) == {"1H", "4H"}
    assert all(item["observed_at"] == now for item in evidence.values())
    assert client.mock_calls == []


def _freeze_context_build_time(monkeypatch):
    import services.agi_signal_context as context_module
    original = context_module.build_signal_decision_context
    fixed_now = datetime.now(timezone.utc).isoformat()

    def build_at_fixed_time(*args, **kwargs):
        kwargs["now"] = fixed_now
        return original(*args, **kwargs)

    monkeypatch.setattr(context_module, "build_signal_decision_context", build_at_fixed_time)


@pytest.mark.parametrize("evidence", [
    {"direction": "long", "alignment": "aligned", "stale": False},
    {"direction": "short", "alignment": "opposed", "stale": False},
    {"direction": "neutral", "alignment": "conflict", "stale": False},
    {"direction": "neutral", "alignment": "stale", "stale": True},
])
def test_copy_position_evidence_is_shadow_only_and_never_changes_decision(evidence, monkeypatch):
    _freeze_context_build_time(monkeypatch)
    provider = MagicMock()
    provider.evidence_for.return_value = {"schema": "copy_position.v1", **evidence}
    regime = _Regime()
    baseline_service = AgiSignalContextService(_config(), regime, _Calibrated())
    shadow_service = AgiSignalContextService(
        _config(), regime, _Calibrated(), copy_position_provider=provider)

    baseline = baseline_service.finalize(baseline_service.build(_signal()))
    actual = shadow_service.finalize(shadow_service.build(_signal()))

    attached = actual["decision_context"].pop("copy_position_evidence")
    assert attached == {"schema": "copy_position.v1", **evidence}
    assert actual == baseline
    provider.evidence_for.assert_called_once_with("BTC-USDT-SWAP", "long")


def test_copy_position_provider_failure_and_close_path_leave_context_unchanged(monkeypatch):
    _freeze_context_build_time(monkeypatch)
    provider = MagicMock()
    provider.evidence_for.side_effect = RuntimeError("snapshot failed")
    regime = _Regime()
    baseline_service = AgiSignalContextService(_config(), regime, _Calibrated())
    shadow_service = AgiSignalContextService(
        _config(), regime, _Calibrated(), copy_position_provider=provider)

    baseline = baseline_service.finalize(baseline_service.build(_signal()))
    actual = shadow_service.finalize(shadow_service.build(_signal()))
    assert actual == baseline

    provider.reset_mock()
    close = shadow_service.build(_signal(direction="close", signal_type="stop_loss", reduce_only=True))
    assert "copy_position_evidence" not in close["decision_context"]
    provider.evidence_for.assert_not_called()
