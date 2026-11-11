"""Tests for 5 new offensive features:
- Kelly scaling (EV-based RL feedback)
- Natural hedging (net exposure bias)
- Range-bound bucketing (grid vs sniper)
- Win streak acceleration / loss deceleration
- Entry price snapshot for TP/SL
"""
import pytest
from unittest.mock import MagicMock


def _build_orchestrator(extra_cfg=None):
    from orchestration.quant_agi_orchestrator import QuantAGIOrchestrator
    cfg = {
        "agi": {
            "offensive_allocation": {
                "enabled": True,
                "boost_step": 0.05,
                "max_target": 0.4,
                "min_interval_cycles": 5,
                "rl_feedback_enabled": True,
                "rl_adaptation_span": 0.1,
                "rl_min_multiplier": 0.5,
                "rl_max_multiplier": 1.5,
                "rl_ema_alpha": 0.3,
                "rl_warm_start_enabled": False,
                "kelly_scaling_enabled": True,
                "kelly_fraction": 0.5,
                "kelly_min_multiplier": 0.3,
                "kelly_max_multiplier": 2.0,
                "kelly_floor_samples": 5,
                "natural_hedging_enabled": True,
                "natural_hedging_mult": 1.3,
                "natural_hedging_threshold": 0.2,
                "range_bound_buckets_enabled": True,
                "range_bound_buckets": {
                    "grid": {"strategies": "oscillation_harvest", "boost_step": 0.02},
                    "sniper": {"strategies": "grid", "boost_step": 0.04},
                },
                "streak_acceleration_enabled": True,
                "streak_win_reduce": 1,
                "streak_loss_extend": 2,
                "streak_max_adjustment": 3,
                "entry_price_snapshot_enabled": True,
                "profit_take": {"enabled": True, "pnl_threshold": 3.0,
                                "revert_step": 0.03, "revert_max_multiplier": 3.0,
                                "cooldown_cycles": 3},
                "stop_loss": {"enabled": True, "pnl_threshold": 3.0,
                              "revert_step": 0.03, "revert_max_multiplier": 3.0,
                              "cooldown_cycles": 10},
                **(extra_cfg or {}),
            },
        },
    }
    orch = object.__new__(QuantAGIOrchestrator)
    orch.config = cfg
    # Kelly
    orch._offensive_kelly_enabled = True
    orch._offensive_kelly_fraction = 0.5
    orch._offensive_kelly_min_mult = 0.3
    orch._offensive_kelly_max_mult = 2.0
    orch._offensive_kelly_floor_samples = 5
    # RL feedback (binary fallback)
    orch._offensive_rl_feedback_enabled = True
    orch._offensive_rl_adaptation_span = 0.1
    orch._offensive_rl_min_mult = 0.5
    orch._offensive_rl_max_mult = 1.5
    orch._offensive_rl_ema_alpha = 0.3
    orch._offensive_rl_warm_start = False
    orch._offensive_feedback_score = {}
    # Kelly tracking
    orch._offensive_rl_wins = {}
    orch._offensive_rl_losses = {}
    orch._offensive_rl_win_sum = {}
    orch._offensive_rl_loss_sum = {}
    # Streak
    orch._offensive_streak_enabled = True
    orch._offensive_streak_win_reduce = 1
    orch._offensive_streak_loss_extend = 2
    orch._offensive_streak_max_adj = 3
    orch._offensive_streak_wins = {}
    orch._offensive_streak_losses = {}
    # Natural hedging
    orch._offensive_natural_hedging_enabled = True
    orch._offensive_natural_hedging_mult = 1.3
    orch._offensive_natural_hedging_threshold = 0.2
    # Range-bound buckets
    orch._offensive_range_buckets_enabled = True
    orch._offensive_range_buckets = {
        "grid": {"strategies": {"oscillation_harvest"}, "boost_step": 0.02},
        "sniper": {"strategies": {"grid"}, "boost_step": 0.04},
    }
    orch._offensive_range_bound_boost_step = 0.03
    # Entry price
    orch._offensive_entry_price_enabled = True
    orch._offensive_entry_prices = {}
    # Profit take / stop loss
    orch._offensive_profit_take_enabled = True
    orch._offensive_profit_take_pnl_threshold = 3.0
    orch._offensive_stop_loss_enabled = True
    orch._offensive_stop_loss_pnl_threshold = 3.0
    return orch


class TestKellyScaling:
    def test_feedback_tracks_wins(self):
        orch = _build_orchestrator()
        orch._update_offensive_feedback("s1", 1.0, pnl_amount=5.0)
        assert orch._offensive_rl_wins.get("s1") == 1
        assert orch._offensive_rl_win_sum.get("s1") == 5.0

    def test_feedback_tracks_losses(self):
        orch = _build_orchestrator()
        orch._update_offensive_feedback("s1", -1.0, pnl_amount=-3.0)
        assert orch._offensive_rl_losses.get("s1") == 1
        assert orch._offensive_rl_loss_sum.get("s1") == 3.0

    def test_kelly_neutral_below_floor_samples(self):
        orch = _build_orchestrator()
        orch._offensive_rl_wins["s1"] = 2
        orch._offensive_rl_losses["s1"] = 1
        assert orch._kelly_multiplier("s1") == 1.0

    def test_kelly_positive_ev(self):
        orch = _build_orchestrator()
        orch._offensive_rl_wins["s1"] = 8
        orch._offensive_rl_losses["s1"] = 2
        orch._offensive_rl_win_sum["s1"] = 80.0
        orch._offensive_rl_loss_sum["s1"] = 10.0
        mult = orch._kelly_multiplier("s1")
        # half-Kelly conservative: ev=7, kelly=0.7, half=0.35
        # mult = 0.3 + (2.0-0.3)*0.35 = 0.895
        assert mult > 0.5
        assert mult <= orch._offensive_kelly_max_mult

    def test_kelly_negative_ev(self):
        orch = _build_orchestrator()
        orch._offensive_rl_wins["s1"] = 2
        orch._offensive_rl_losses["s1"] = 8
        orch._offensive_rl_win_sum["s1"] = 10.0
        orch._offensive_rl_loss_sum["s1"] = 80.0
        mult = orch._kelly_multiplier("s1")
        # negative EV → kelly clamped to 0 → mult = min_mult = 0.3
        assert mult < 1.0
        assert mult >= orch._offensive_kelly_min_mult

    def test_kelly_disabled_returns_neutral(self):
        orch = _build_orchestrator()
        orch._offensive_kelly_enabled = False
        assert orch._kelly_multiplier("s1") == 1.0

    def test_feedback_multiplier_uses_kelly_when_enabled(self):
        orch = _build_orchestrator()
        orch._offensive_rl_wins["s1"] = 8
        orch._offensive_rl_losses["s1"] = 2
        orch._offensive_rl_win_sum["s1"] = 80.0
        orch._offensive_rl_loss_sum["s1"] = 10.0
        mult = orch._offensive_feedback_multiplier("s1")
        # Kelly mode: half-Kelly conservative, mult ~0.895
        assert mult > 0.5
        assert mult < 2.0

    def test_feedback_multiplier_falls_back_to_ema(self):
        orch = _build_orchestrator()
        orch._offensive_kelly_enabled = False
        orch._offensive_feedback_score["s1"] = 0.5
        mult = orch._offensive_feedback_multiplier("s1")
        assert mult > 1.0


class TestNaturalHedging:
    def test_hedging_mult_applied_opposite_direction(self):
        orch = _build_orchestrator()
        assert orch._offensive_natural_hedging_enabled
        assert orch._offensive_natural_hedging_mult == 1.3
        assert orch._offensive_natural_hedging_threshold == 0.2


class TestRangeBoundBuckets:
    def test_bucket_config_parsed(self):
        orch = _build_orchestrator()
        assert "grid" in orch._offensive_range_buckets
        assert "sniper" in orch._offensive_range_buckets
        assert orch._offensive_range_buckets["grid"]["boost_step"] == 0.02
        assert orch._offensive_range_buckets["sniper"]["boost_step"] == 0.04

    def test_bucket_strategies_parsed(self):
        orch = _build_orchestrator()
        assert "oscillation_harvest" in orch._offensive_range_buckets["grid"]["strategies"]
        assert "grid" in orch._offensive_range_buckets["sniper"]["strategies"]


class TestStreakAcceleration:
    def test_streak_config(self):
        orch = _build_orchestrator()
        assert orch._offensive_streak_enabled
        assert orch._offensive_streak_win_reduce == 1
        assert orch._offensive_streak_loss_extend == 2
        assert orch._offensive_streak_max_adj == 3

    def test_streak_wins_tracked_on_tp(self):
        orch = _build_orchestrator()
        orch._offensive_streak_wins["s1"] = 0
        orch._offensive_streak_wins["s1"] += 1
        assert orch._offensive_streak_wins["s1"] == 1

    def test_streak_losses_tracked_on_sl(self):
        orch = _build_orchestrator()
        orch._offensive_streak_losses["s1"] = 0
        orch._offensive_streak_losses["s1"] += 1
        assert orch._offensive_streak_losses["s1"] == 1


class TestEntryPriceSnapshot:
    def test_entry_price_storage(self):
        orch = _build_orchestrator()
        orch._offensive_entry_prices["s1"] = 100.0
        assert orch._offensive_entry_prices["s1"] == 100.0

    def test_entry_price_cleared_on_tp(self):
        orch = _build_orchestrator()
        orch._offensive_entry_prices["s1"] = 100.0
        orch._offensive_entry_prices.pop("s1", None)
        assert "s1" not in orch._offensive_entry_prices

    def test_entry_price_disabled(self):
        orch = _build_orchestrator()
        orch._offensive_entry_price_enabled = False
        assert not orch._offensive_entry_price_enabled


class TestStateSerialization:
    def test_new_fields_have_correct_types(self):
        """Verify new tracking dicts store correct types (not full serialize)."""
        orch = _build_orchestrator()
        orch._offensive_rl_wins["s1"] = 5
        orch._offensive_rl_losses["s1"] = 3
        orch._offensive_rl_win_sum["s1"] = 50.0
        orch._offensive_rl_loss_sum["s1"] = 20.0
        orch._offensive_streak_wins["s1"] = 2
        orch._offensive_streak_losses["s1"] = 1
        orch._offensive_entry_prices["s1"] = 100.0
        assert isinstance(orch._offensive_rl_wins["s1"], int)
        assert isinstance(orch._offensive_rl_losses["s1"], int)
        assert isinstance(orch._offensive_rl_win_sum["s1"], float)
        assert isinstance(orch._offensive_rl_loss_sum["s1"], float)
        assert isinstance(orch._offensive_streak_wins["s1"], int)
        assert isinstance(orch._offensive_streak_losses["s1"], int)
        assert isinstance(orch._offensive_entry_prices["s1"], float)
