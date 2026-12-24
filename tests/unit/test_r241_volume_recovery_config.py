# -*- coding: utf-8 -*-
"""r241: candidate pool must cover BTC/ETH so auto-focused ema_trend is actionable."""
from pathlib import Path

import yaml


def test_candidate_pool_covers_ema_trend_live_symbols():
    repo = Path(__file__).resolve().parents[2]
    cfg = yaml.safe_load((repo / "config.yaml").read_text(encoding="utf-8"))
    fa = cfg["focused_allocation"]
    assert fa["candidate_pool_mode"] is True
    # ema_trend's live signal path is BTC/ETH. Before r241 those two were outside
    # the pool, so every high-confidence ema_trend signal ended as symbol_not_focused.
    assert {"BTC", "ETH"} <= set(fa["candidate_pool"])
    # Existing pool members and the single-position risk cap stay in force.
    assert {"XRP", "SUI", "ARB"} <= set(fa["candidate_pool"])
    assert fa["single_position"] is True
    assert fa["focus_strategy"] == "auto"
