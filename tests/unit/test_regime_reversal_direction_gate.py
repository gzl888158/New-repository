"""反转型 regime 下"反转方向不可判定"时的开仓门控行为。

背景（生产事故闭环）：
- RegimeArbiter 的低阈值 reversal 接管使全市场 regime=reversal；
- 而检测器 `_infer_reversal_direction` 在无法确认方向时返回 None，RegimeGate
  原先以 `direction_key != reversal_direction` 硬拒，`"long" != ""` 恒真，
  导致该币种全部开仓信号被永久否决（实测零开单）。
本文件锁定修复后的语义：方向不可判定 ≠ 方向性否决。
"""
from datetime import datetime
from unittest.mock import MagicMock

from services.regime_gate import GateAuthorization, RegimeGate
from services.regime_arbiter import RegimeArbiter

_REPO = __import__("pathlib").Path(__file__).resolve().parents[2]


def _engine(regime_info):
    engine = MagicMock()
    engine.get_regime.return_value = regime_info
    return engine


def _reversal_info(probability=0.80, direction="__unset__"):
    info = {
        "regime": "reversal",
        "probabilities": {"reversal": probability},
    }
    if direction != "__unset__":
        info["reversal_direction"] = direction
    return info


# ── 方向不可判定：不得构成方向性否决 ─────────────────────────

class TestReversalDirectionUnconfirmed:
    def test_grid_allowed_when_reversal_direction_unconfirmed(self):
        """grid 双向入场：方向不可判定时按 range_bound 语义放行。"""
        gate = RegimeGate(_engine(_reversal_info(direction=None)))
        result = gate.evaluate("SUI-USDT-SWAP", "grid", "grid_trade", direction="long", confidence=0.9)
        assert result.allowed is True
        assert result.regime == "reversal"
        assert "without confirmable direction" in result.reason

    def test_grid_allowed_when_reversal_direction_key_absent(self):
        gate = RegimeGate(_engine(_reversal_info()))
        result = gate.evaluate("ETH-USDT-SWAP", "grid", "grid_trade", direction="short", confidence=0.9)
        assert result.allowed is True

    def test_trend_rejected_when_reversal_direction_unconfirmed(self):
        """趋势跟随类仍需方向确认，避免在反转期逆势开仓。"""
        gate = RegimeGate(_engine(_reversal_info(direction=None)))
        result = gate.evaluate("XRP-USDT-SWAP", "trend", "open", direction="long", confidence=0.9)
        assert result.allowed is False
        assert result.action == "reject"
        assert "unconfirmed" in result.reason

    def test_adaptive_allowed_only_with_fresh_agi_confirmation(self):
        info = _reversal_info(direction=None)
        info["data_stale"] = False
        info["last_update"] = datetime.now().isoformat()
        gate = RegimeGate(_engine(info))

        without_auth = gate.evaluate("ARB-USDT-SWAP", "custom", "open", direction="short", confidence=0.9)
        auth = GateAuthorization(
            adaptive_allocation=0.2,
            agi_direction="short",
            agi_confidence=0.8,
            agi_model_version="test",
        )
        with_auth = gate.evaluate(
            "ARB-USDT-SWAP", "custom", "open", direction="short", confidence=0.9, authorization=auth
        )

        assert without_auth.allowed is False
        assert with_auth.allowed is True
        assert "adaptive+AGI" in with_auth.reason or "override" in with_auth.reason

    def test_unconfirmed_probability_still_rejected(self):
        """概率门槛在方向判定之前生效：证据不足仍然拒绝。"""
        gate = RegimeGate(_engine(_reversal_info(probability=0.40, direction=None)))
        result = gate.evaluate("SUI-USDT-SWAP", "grid", "grid_trade", direction="long", confidence=0.9)
        assert result.allowed is False
        assert "confirmation insufficient" in result.reason


# ── 方向可判定：既有硬拒语义保持不变 ─────────────────────────

class TestReversalDirectionConfirmed:
    def test_mismatched_direction_still_rejected(self):
        gate = RegimeGate(_engine(_reversal_info(direction="short")))
        result = gate.evaluate("BTC-USDT-SWAP", "grid", "grid_trade", direction="long", confidence=0.9)
        assert result.allowed is False
        assert "matching direction confirmation" in result.reason

    def test_matched_grid_direction_allowed(self):
        gate = RegimeGate(_engine(_reversal_info(direction="bullish")))
        result = gate.evaluate("BTC-USDT-SWAP", "grid", "grid_trade", direction="long", confidence=0.9)
        assert result.allowed is True

    def test_stale_data_still_rejected_before_direction_logic(self):
        info = _reversal_info(direction=None)
        info["data_stale"] = True
        gate = RegimeGate(_engine(info))
        result = gate.evaluate("BTC-USDT-SWAP", "grid", "grid_trade", direction="long", confidence=0.9)
        assert result.allowed is False
        assert "stale" in result.reason


# ── 仲裁器阈值：低置信反转不得接管全市场 regime ───────────────

def _arbiter(reversal_prob, confidence, threshold):
    detector = MagicMock()
    detector.get_regime.return_value = {
        "symbol": "BTC-USDT-SWAP",
        "regime": "reversal",
        "probabilities": {"reversal": reversal_prob},
        "confidence": confidence,
        "early_warnings": [],
    }
    main_engine = MagicMock()
    main_engine._base_symbol = "BTC-USDT-SWAP"
    main_engine.get_regime.return_value = {
        "regime": "range_bound",
        "normalized_regime": "range_bound",
        "confidence": 0.55,
        "strength": 0.5,
        "last_update": "2026-10-14T09:00:00",
    }
    return RegimeArbiter(main_engine=main_engine, detector=detector,
                         config={"reversal_threshold": threshold})


class TestArbiterReversalThreshold:
    def test_low_probability_does_not_hijack_regime(self):
        """概率 0.50 < 阈值 0.55 → 主引擎 range_bound 保持，不被 reversal 接管。"""
        resolved = _arbiter(reversal_prob=0.50, confidence=0.53, threshold=0.55).arbitrate()
        assert resolved["regime"] == "range_bound"
        assert "detector_reversal_override" not in str(resolved.get("arbiter_strategy"))

    def test_high_probability_still_overrides(self):
        """概率 0.62 >= 阈值 0.55 → 仍允许高置信反转接管（fail-closed 保留）。"""
        resolved = _arbiter(reversal_prob=0.62, confidence=0.53, threshold=0.55).arbitrate()
        assert resolved["regime"] == "reversal"
        assert resolved["arbiter_strategy"] == "detector_reversal_override"

    def test_live_config_declares_threshold(self):
        """生产 config 必须显式声明阈值，避免回落到宽松的代码默认 0.45。"""
        import yaml

        cfg = yaml.safe_load((_REPO / "config.yaml").read_text(encoding="utf-8"))
        assert cfg["regime_arbiter"]["reversal_threshold"] == 0.55
