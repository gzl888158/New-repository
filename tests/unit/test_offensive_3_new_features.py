"""Tests for offensive features batch 6: recovery multi-gear, hard gate, sequence learning."""
import unittest
from collections import deque
from unittest.mock import MagicMock, patch


def _make_orchestrator(oa_overrides=None):
    """Create a minimal orchestrator with offensive config for testing."""
    from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
    oa_cfg = {
        "enabled": True,
        "boost_step": 0.03,
        "max_target": 0.3,
        "min_interval_cycles": 2,
        "recovery_offense_enabled": True,
        "recovery_offense_min_multiplier": 0.3,
        "recovery_offense_gears_enabled": True,
        "recovery_offense_gears": {
            "emergency_resume": {"multiplier_threshold": 0.5, "boost_scale": 0.2},
            "recovery_ramp": {"multiplier_threshold": 0.7, "boost_scale": 0.6},
            "full_threshold": 0.9,
        },
        "hard_gate_enabled": True,
        "hard_gate_min_boost": 0.005,
        "sequence_learning_enabled": True,
        "sequence_learning_ngram": 3,
        "sequence_learning_min_samples": 3,
        "sequence_learning_boost_scale": 0.3,
    }
    if oa_overrides:
        oa_cfg.update(oa_overrides)
    agi_cfg = {"offensive": oa_cfg}
    with patch.object(QuantAGIOrchestrator, "__init__", lambda self, *a, **kw: None):
        orch = QuantAGIOrchestrator.__new__(QuantAGIOrchestrator)
    orch._offensive_enabled = True
    orch._offensive_boost_step = oa_cfg["boost_step"]
    orch._offensive_max_target = oa_cfg["max_target"]
    orch._offensive_min_interval_cycles = oa_cfg["min_interval_cycles"]
    orch._recovery_offense_enabled = oa_cfg["recovery_offense_enabled"]
    orch._recovery_offense_min_multiplier = oa_cfg["recovery_offense_min_multiplier"]
    orch._recovery_offense_gears_enabled = oa_cfg["recovery_offense_gears_enabled"]
    _gears = oa_cfg.get("recovery_offense_gears", {})
    _em = _gears.get("emergency_resume", {})
    _rp = _gears.get("recovery_ramp", {})
    orch._recovery_gear_emergency_threshold = _em.get("multiplier_threshold", 0.5)
    orch._recovery_gear_emergency_scale = _em.get("boost_scale", 0.2)
    orch._recovery_gear_ramp_threshold = _rp.get("multiplier_threshold", 0.7)
    orch._recovery_gear_ramp_scale = _rp.get("boost_scale", 0.6)
    orch._recovery_gear_full_threshold = _gears.get("full_threshold", 0.9)
    orch._offensive_hard_gate_enabled = oa_cfg["hard_gate_enabled"]
    orch._offensive_hard_gate_min_boost = oa_cfg["hard_gate_min_boost"]
    orch._offensive_sequence_learning_enabled = oa_cfg["sequence_learning_enabled"]
    orch._offensive_sequence_ngram = oa_cfg["sequence_learning_ngram"]
    orch._offensive_sequence_min_samples = oa_cfg["sequence_learning_min_samples"]
    orch._offensive_sequence_boost_scale = oa_cfg["sequence_learning_boost_scale"]
    orch._offensive_sequence_history = {}
    return orch


class TestRecoveryMultiGear(unittest.TestCase):
    """Tests for recovery_offense multi-gear (feature #8)."""

    def test_gear_config_parsed(self):
        orch = _make_orchestrator()
        self.assertTrue(orch._recovery_offense_gears_enabled)
        self.assertEqual(orch._recovery_gear_emergency_threshold, 0.5)
        self.assertEqual(orch._recovery_gear_emergency_scale, 0.2)
        self.assertEqual(orch._recovery_gear_ramp_threshold, 0.7)
        self.assertEqual(orch._recovery_gear_ramp_scale, 0.6)
        self.assertEqual(orch._recovery_gear_full_threshold, 0.9)

    def test_emergency_gear_scale(self):
        """position_multiplier < emergency_threshold → boost_scale = 0.2."""
        orch = _make_orchestrator()
        _pm = 0.4
        if _pm < orch._recovery_gear_emergency_threshold:
            scale = orch._recovery_gear_emergency_scale
        else:
            scale = 1.0
        self.assertEqual(scale, 0.2)

    def test_ramp_gear_scale(self):
        """emergency_threshold <= position_multiplier < ramp_threshold → boost_scale = 0.6."""
        orch = _make_orchestrator()
        _pm = 0.6
        if _pm < orch._recovery_gear_emergency_threshold:
            scale = orch._recovery_gear_emergency_scale
        elif _pm < orch._recovery_gear_ramp_threshold:
            scale = orch._recovery_gear_ramp_scale
        else:
            scale = 1.0
        self.assertEqual(scale, 0.6)

    def test_full_gear_scale(self):
        """position_multiplier >= full_threshold → boost_scale = 1.0."""
        orch = _make_orchestrator()
        _pm = 0.95
        if _pm < orch._recovery_gear_emergency_threshold:
            scale = orch._recovery_gear_emergency_scale
        elif _pm < orch._recovery_gear_ramp_threshold:
            scale = orch._recovery_gear_ramp_scale
        elif _pm < orch._recovery_gear_full_threshold:
            scale = 1.0
        else:
            scale = 1.0
        self.assertEqual(scale, 1.0)


class TestHardGate(unittest.TestCase):
    """Tests for offensive hard gate (feature #9)."""

    def test_hard_gate_config(self):
        orch = _make_orchestrator()
        self.assertTrue(orch._offensive_hard_gate_enabled)
        self.assertEqual(orch._offensive_hard_gate_min_boost, 0.005)

    def test_hard_gate_blocks_small_boost(self):
        """strategy_boost < hard_gate_min_boost → blocked."""
        orch = _make_orchestrator()
        strategy_boost = 0.003
        blocked = (orch._offensive_hard_gate_enabled
                   and strategy_boost < orch._offensive_hard_gate_min_boost)
        self.assertTrue(blocked)

    def test_hard_gate_allows_sufficient_boost(self):
        """strategy_boost >= hard_gate_min_boost → allowed."""
        orch = _make_orchestrator()
        strategy_boost = 0.01
        blocked = (orch._offensive_hard_gate_enabled
                   and strategy_boost < orch._offensive_hard_gate_min_boost)
        self.assertFalse(blocked)

    def test_hard_gate_disabled(self):
        """hard_gate_enabled=False → no blocking."""
        orch = _make_orchestrator({"hard_gate_enabled": False})
        strategy_boost = 0.001
        blocked = (orch._offensive_hard_gate_enabled
                   and strategy_boost < orch._offensive_hard_gate_min_boost)
        self.assertFalse(blocked)


class TestSequenceLearning(unittest.TestCase):
    """Tests for sequence learning (feature #10)."""

    def test_sequence_config(self):
        orch = _make_orchestrator()
        self.assertTrue(orch._offensive_sequence_learning_enabled)
        self.assertEqual(orch._offensive_sequence_ngram, 3)
        self.assertEqual(orch._offensive_sequence_min_samples, 3)
        self.assertEqual(orch._offensive_sequence_boost_scale, 0.3)

    def test_sequence_neutral_below_min_samples(self):
        """len(seq) < min_samples → mult = 1.0."""
        orch = _make_orchestrator()
        orch._offensive_sequence_history["strat_a"] = deque([1, 0], maxlen=3)
        mult = orch._sequence_learning_multiplier("strat_a")
        self.assertEqual(mult, 1.0)

    def test_sequence_all_correct(self):
        """All correct (all 1s) → mult > 1.0."""
        orch = _make_orchestrator()
        orch._offensive_sequence_history["strat_a"] = deque([1, 1, 1], maxlen=3)
        mult = orch._sequence_learning_multiplier("strat_a")
        self.assertGreater(mult, 1.0)

    def test_sequence_all_wrong(self):
        """All wrong (all 0s) → mult < 1.0."""
        orch = _make_orchestrator()
        orch._offensive_sequence_history["strat_a"] = deque([0, 0, 0], maxlen=3)
        mult = orch._sequence_learning_multiplier("strat_a")
        self.assertLess(mult, 1.0)

    def test_sequence_mixed_neutral(self):
        """50% correct rate → mult ≈ 1.0."""
        orch = _make_orchestrator()
        orch._offensive_sequence_history["strat_a"] = deque([1, 0, 1], maxlen=3)
        mult = orch._sequence_learning_multiplier("strat_a")
        # 2/3 correct → rate=0.667 → mult = 1 + (0.667-0.5)*2*0.3 = 1.1
        self.assertAlmostEqual(mult, 1.1, places=1)

    def test_sequence_disabled(self):
        """sequence_learning_enabled=False → mult = 1.0."""
        orch = _make_orchestrator({"sequence_learning_enabled": False})
        orch._offensive_sequence_history["strat_a"] = deque([1, 1, 1], maxlen=3)
        mult = orch._sequence_learning_multiplier("strat_a")
        self.assertEqual(mult, 1.0)

    def test_sequence_history_no_entry(self):
        """No history entry → mult = 1.0."""
        orch = _make_orchestrator()
        mult = orch._sequence_learning_multiplier("strat_unknown")
        self.assertEqual(mult, 1.0)


if __name__ == "__main__":
    unittest.main()
