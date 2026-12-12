"""r172 帽约束目标与双口径 — 单元测试。

四层口径矛盾之二：五因子目标给出 33–36%，但并发 2 × 单笔 6U、总杠杆 2x 在
55.29U 权益上可达保证金上限只有 6U（10.85%）。旧引擎拿不可达目标做基准，
收益日报永远"低利用率"、position_boost 永远被拉起。r172 把目标钳到
`min(五因子目标, 并发×单笔帽/杠杆/权益)`，并单独留档 `uncapped_target`，
达到可达上限后返回 HOLD 而不是继续 BOOST。本组测试锁定该口径。
"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.capital_utilization_engine import (
    CapitalUtilizationEngine,
    UtilizationAction,
    UtilizationTier,
)
from risk._adaptive_capital_utilization import AdaptiveCapitalUtilizationMixin

# 2026-12-12 实盘权益与账户占用（只读快照）
LIVE_EQUITY = 55.2949
LIVE_USED = 13.7629


def _config(
    *,
    adaptive_cap=6.0,
    risk_cap=0.0,
    grid_cap=0.0,
    max_positions=2,
    max_leverage=2.0,
):
    return {
        "trading": {
            "target_utilization": 0.85,
            "min_utilization": 0.50,
            "max_concurrent_positions": max_positions,
            "max_total_leverage": max_leverage,
        },
        "adaptive_position_sizing": {"max_order_usdt": adaptive_cap},
        "risk": {"max_single_order_absolute_usd": risk_cap},
        "strategies": {"grid": {"max_order_notional_usdt": grid_cap}},
    }


def _analyze(engine, equity, used, deployed=0.0):
    return engine.analyze(
        total_equity=equity,
        used_margin=used,
        available=max(0.0, equity - used),
        atr_ratio=1.0,
        session="asian",
        deployed_notional=deployed,
    )


class TestPerOrderCapResolution:
    def test_grid_absolute_cap_is_tightest(self):
        eng = CapitalUtilizationEngine(_config(adaptive_cap=6.0, grid_cap=4.0))
        assert eng._per_order_notional_cap == pytest.approx(4.0)

    def test_risk_absolute_cap_is_tightest(self):
        eng = CapitalUtilizationEngine(_config(adaptive_cap=6.0, risk_cap=3.0))
        assert eng._per_order_notional_cap == pytest.approx(3.0)

    def test_disabled_caps_ignored(self):
        eng = CapitalUtilizationEngine(_config(adaptive_cap=6.0, risk_cap=0.0))
        assert eng._per_order_notional_cap == pytest.approx(6.0)

    def test_no_positive_cap_means_no_clamp(self):
        eng = CapitalUtilizationEngine(_config(adaptive_cap=0.0))
        assert eng._per_order_notional_cap == 0.0
        assert eng._compute_capacity_target(50.0) == (None, 0.0)


class TestCapacityTarget:
    @pytest.mark.parametrize("equity,expected", [
        (36.5, 6.0 / 36.5),
        (50.3, 6.0 / 50.3),
        (LIVE_EQUITY, 6.0 / LIVE_EQUITY),
    ])
    def test_capacity_target_scales_with_equity(self, equity, expected):
        eng = CapitalUtilizationEngine(_config())
        target, max_notional = eng._compute_capacity_target(equity)
        assert target == pytest.approx(min(0.95, expected))
        assert max_notional == pytest.approx(12.0)

    def test_leverage_lowers_margin_capacity(self):
        eng = CapitalUtilizationEngine(_config(max_leverage=3.0))
        target, _ = eng._compute_capacity_target(50.3)
        assert target == pytest.approx(4.0 / 50.3)

    def test_zero_or_negative_equity_has_no_target(self):
        eng = CapitalUtilizationEngine(_config())
        assert eng._compute_capacity_target(0.0) == (None, 0.0)
        assert eng._compute_capacity_target(-1.0) == (None, 0.0)


class TestAnalyzeClamp:
    def test_dynamic_target_is_capped_and_uncapped_kept(self):
        eng = CapitalUtilizationEngine(_config())
        report = _analyze(eng, LIVE_EQUITY, LIVE_USED)
        assert report.capacity_target == pytest.approx(6.0 / LIVE_EQUITY)
        assert report.dynamic_target == pytest.approx(report.capacity_target)
        assert report.uncapped_target is not None
        assert report.uncapped_target > report.capacity_target
        assert report.utilization_gap == pytest.approx(
            report.dynamic_target - report.current_utilization)

    def test_reaching_cap_holds_instead_of_boosting(self):
        eng = CapitalUtilizationEngine(_config())
        report = _analyze(eng, 50.3, 12.0)
        assert report.current_utilization == pytest.approx(12.0 / 50.3)
        assert report.recommended_action == UtilizationAction.HOLD
        assert report.utilization_gap < 0  # 已超可达目标（gap=target-util），但不再要求加仓

    def test_below_cap_still_boosts(self):
        eng = CapitalUtilizationEngine(_config())
        report = _analyze(eng, 50.3, 1.4)  # 2.8%
        assert report.dynamic_target == pytest.approx(6.0 / 50.3)
        assert report.recommended_action in (
            UtilizationAction.BOOST_AGGRESSIVE,
            UtilizationAction.BOOST_MODERATE,
            UtilizationAction.BOOST_CONSERVATIVE,
        )
        assert report.position_boost > 1.0

    def test_no_caps_preserves_legacy_target(self):
        eng = CapitalUtilizationEngine(_config(adaptive_cap=0.0))
        report = _analyze(eng, 50.3, 1.4)
        assert report.capacity_target is None
        assert report.dynamic_target == report.uncapped_target

    def test_deployed_notional_ratio_is_primary_metric(self):
        eng = CapitalUtilizationEngine(_config())
        report = _analyze(eng, LIVE_EQUITY, LIVE_USED, deployed=4.07)
        assert report.deployed_notional == pytest.approx(4.07)
        assert report.deployed_notional_ratio == pytest.approx(4.07 / LIVE_EQUITY)
        # 保证金口径（账户占用含手动挂单）与名义口径分开，不互相覆盖
        assert report.current_utilization == pytest.approx(LIVE_USED / LIVE_EQUITY)

    def test_summary_exposes_dual_metrics(self):
        eng = CapitalUtilizationEngine(_config())
        _analyze(eng, LIVE_EQUITY, LIVE_USED, deployed=4.07)
        summary = eng.get_utilization_summary()
        assert summary["capacity_target"] == pytest.approx(6.0 / LIVE_EQUITY)
        assert summary["uncapped_target"] > summary["capacity_target"]
        assert summary["per_order_notional_cap"] == pytest.approx(6.0)
        assert summary["max_deployable_notional"] == pytest.approx(12.0)
        assert summary["deployed_notional"] == pytest.approx(4.07)


class _StatusHarness(AdaptiveCapitalUtilizationMixin):
    def __init__(self):
        self._start_time = datetime.now() - timedelta(minutes=120)
        self._warmup_minutes = 30
        self._capital_utilization = {}
        self._equity_monitor = None
        self.alerts = []

    async def _trigger_utilization_alert(self, level, rate):
        self.alerts.append((level, rate))


def _report(**overrides):
    base = dict(
        recommended_action=UtilizationAction.HOLD,
        utilization_tier=UtilizationTier.LOW,
        capacity_target=6.0 / LIVE_EQUITY,
        dynamic_target=6.0 / LIVE_EQUITY,
        capital_efficiency=0.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class TestAtCapacityStatus:
    def test_near_cap_is_at_capacity_without_low_alert(self):
        harness = _StatusHarness()
        asyncio.run(harness._apply_utilization_status(
            _report(), utilization_rate=0.9 * 6.0 / LIVE_EQUITY, total_equity=LIVE_EQUITY))
        assert harness._capital_utilization["status"] == "at_capacity"
        assert harness.alerts == []

    def test_far_below_cap_still_alerts(self):
        harness = _StatusHarness()
        asyncio.run(harness._apply_utilization_status(
            _report(), utilization_rate=0.028, total_equity=LIVE_EQUITY))
        assert harness._capital_utilization["status"] == "low"
        assert harness.alerts == [("low", 0.028)]

    def test_warmup_wins_over_capacity(self):
        harness = _StatusHarness()
        harness._start_time = datetime.now()
        asyncio.run(harness._apply_utilization_status(
            _report(), utilization_rate=0.9 * 6.0 / LIVE_EQUITY, total_equity=LIVE_EQUITY))
        assert harness._capital_utilization["status"] == "warming_up"
        assert harness.alerts == []
