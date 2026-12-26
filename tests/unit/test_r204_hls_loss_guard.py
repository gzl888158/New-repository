"""r204：r203 十笔审计后的 HLS 暂停与 AGI fail-closed 硬闸门配置回归。

仅验证配置与既有 AGI enforce 链的组合，不改变策略信号/执行器行为。
恢复 HLS 前必须同时有新样本证据与用户确认；本文件锁定的是当前保护姿态。
"""
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from decision.confidence_calibrator import ConfidenceCalibrator
from services.agi_signal_context import AgiSignalContextService


ROOT = Path(__file__).resolve().parents[2]


def _repo_config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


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
        return {"status": "calibrated", "probability": 0.8, "sample_count": 200,
                "version": "test.v1", "reliability": 0.9}


@pytest.fixture(autouse=True)
def _stub_direction_evidence(monkeypatch):
    monkeypatch.setattr(
        "services.agi_signal_context.read_direction_evidence",
        lambda engine, symbol: engine.evidence)


def _config():
    return {
        "agi_signal": dict(_repo_config()["agi_signal"]),
        "execution": {"taker_fee": 0.0, "backtest_slippage_rate": 0.0, "funding_rate": 0.0},
    }


def _signal(strategy="high_leverage_scalp", **updates):
    signal = {
        "trace_id": "trace-r204", "signal_id": "signal-r204",
        "symbol": "SUI-USDT-SWAP", "strategy_name": strategy,
        "direction": "long", "signal_type": "open", "confidence": 0.78,
        "price": 0.585, "quantity": 33.0, "take_profit": 0.589, "stop_loss": 0.583,
    }
    signal.update(updates)
    return signal


def test_r204_repo_config_pauses_hls_and_enforces_only_hls():
    cfg = _repo_config()
    assert cfg["strategies"]["high_leverage_scalp"]["enabled"] is False
    # r272 P1：trend 近 14 日毛利为负、0/21 亏损单 MFE≥0.18%，暂停观察。
    assert cfg["strategies"]["trend"]["enabled"] is False
    assert cfg["position_manager"]["dynamic_adjust"]["enabled"] is True
    agi = cfg["agi_signal"]
    assert agi["enabled"] is True
    assert agi["mode"] == "enforce"
    assert agi["enforce_strategies"] == ["high_leverage_scalp"]
    assert agi["calibration"]["min_samples"] == 100


def test_r204_agi_enforce_scope_is_hls_only():
    service = AgiSignalContextService(_config(), _Regime(), ConfidenceCalibrator())
    assert service.enforce_for("high_leverage_scalp") is True
    for other in ("trend", "grid", "ema_trend", "high_leverage_scalp_close"):
        assert service.enforce_for(other) is False


def test_r204_unconfirmed_hls_is_fail_closed_with_explicit_reasons():
    service = AgiSignalContextService(_config(), _Regime(second_direction=-0.8), ConfidenceCalibrator())
    signal = service.finalize(service.build(_signal()))
    context = signal["decision_context"]
    assert context["direction"] == "neutral"
    assert context["direction_accepted"] is False
    error = signal["decision_context_error"]
    for reason in ("DIRECTION_NOT_ACCEPTED", "RISK_FLAG:path_evidence_insufficient",
                   "CALIBRATION_REQUIRED", "CALIBRATED_PROBABILITY_REQUIRED", "NET_EV_REQUIRED"):
        assert reason in error


def test_r204_calibrated_accepted_positive_ev_hls_can_pass_future_review():
    service = AgiSignalContextService(_config(), _Regime(), _Calibrated())
    signal = service.finalize(service.build(_signal()))
    context = signal["decision_context"]
    assert context["direction_accepted"] is True
    assert context["calibration_status"] == "calibrated"
    assert context["net_ev_usdt"] > 0
    assert "decision_context_error" not in signal


def test_r204_other_strategies_remain_shadow_and_not_blocked():
    service = AgiSignalContextService(_config(), _Regime(second_direction=-0.8), ConfidenceCalibrator())
    signal = service.finalize(service.build(_signal(strategy="trend")))
    assert signal["decision_context"]["direction_accepted"] is False
    assert "decision_context_error" not in signal


def test_r204_hls_close_signal_never_blocked_by_open_gate():
    service = AgiSignalContextService(_config(), _Regime(second_direction=-0.8), ConfidenceCalibrator())
    signal = service.finalize(service.build(_signal(
        direction="close", signal_type="high_leverage_scalp_stop_loss", reduce_only=True)))
    assert "decision_context_error" not in signal
