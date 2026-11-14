"""网格防收割开仓门禁的接线单测（`PerformanceMixin._check_cost_viability`）。

回归对象是实盘事故本身：原实现读 `self.sqlite_storage`（GridStrategy 从未注入），
每次抛 AttributeError 被吞成 "allowing"，门禁 100% 失效。因此这里的宿主类**故意不提供
sqlite_storage**——只要实现再去碰它就会直接失败。
"""
import pytest

import strategies.grid_strategy._performance as perf_mod
from strategies.grid_strategy._performance import PerformanceMixin


class _Verdict:
    def __init__(self, allow=True, reason="ok", cost_bps=12.0, required_spacing_bps=34.0,
                 spacing=0.009, samples=25, expectancy_bps=-1.0, hold_median_min=30.0):
        self.allow = allow
        self.reason = reason
        self.cost_bps = cost_bps
        self.required_spacing_bps = required_spacing_bps
        self.spacing = spacing
        self.samples = samples
        self.expectancy_bps = expectancy_bps
        self.hold_median_min = hold_median_min


class _Model:
    def __init__(self, verdict=None, error=None):
        self._verdict = verdict or _Verdict()
        self._error = error
        self.calls = []

    def entry_verdict(self, symbol, strategy_name, spacing, **kw):
        self.calls.append((symbol, strategy_name, spacing, kw))
        if self._error:
            raise self._error
        return self._verdict


class _Host(PerformanceMixin):
    """只提供门禁所需的最小宿主能力；刻意没有 sqlite_storage。"""

    def __init__(self, anti_harvest=None):
        self.config = {"anti_harvest": anti_harvest or {"enabled": True}}
        self.metrics = []

    def _increment_metric(self, name, value, tags):
        self.metrics.append((name, value, dict(tags)))


def _patch(monkeypatch, model):
    monkeypatch.setattr(perf_mod, "get_roundtrip_cost_model", lambda cfg: model)


def test_gate_does_not_touch_sqlite_storage(monkeypatch):
    model = _Model()
    _patch(monkeypatch, model)
    host = _Host()
    assert not hasattr(host, "sqlite_storage")
    assert host._check_cost_viability("XRP-USDT-SWAP", 1.0, 0.009) is True
    assert model.calls[0][0] == "XRP-USDT-SWAP" and model.calls[0][1] == "grid"


def test_kill_switch_skips_model(monkeypatch):
    model = _Model(verdict=_Verdict(allow=False, reason="negative_net_expectancy"))
    _patch(monkeypatch, model)
    host = _Host({"enabled": False})
    assert host._check_cost_viability("XRP-USDT-SWAP", 1.0, 0.009) is True
    assert model.calls == []


def test_negative_expectancy_vetoes_open(monkeypatch):
    model = _Model(verdict=_Verdict(allow=False, reason="negative_net_expectancy"))
    _patch(monkeypatch, model)
    host = _Host()
    assert host._check_cost_viability("SUI-USDT-SWAP", 0.5, 0.009) is False
    assert host.metrics and host.metrics[0][2]["reason"] == "anti_harvest_negative_net_expectancy"
    assert host.metrics[0][2]["symbol"] == "SUI-USDT-SWAP"


def test_veto_log_and_metric_are_rate_limited(monkeypatch):
    model = _Model(verdict=_Verdict(allow=False, reason="cost_exceeds_spacing"))
    _patch(monkeypatch, model)
    host = _Host()
    assert host._check_cost_viability("ARB-USDT-SWAP", 1.0, 0.001) is False
    assert host._check_cost_viability("ARB-USDT-SWAP", 1.0, 0.001) is False
    assert len(host.metrics) == 1          # 60s 冷却：判定照常，留痕不刷屏


def test_model_failure_allows_without_silence(monkeypatch):
    model = _Model(error=RuntimeError("db locked"))
    _patch(monkeypatch, model)
    host = _Host()
    assert host._check_cost_viability("BTC-USDT-SWAP", 1.0, 0.009) is True


def test_config_values_forwarded_to_model(monkeypatch):
    model = _Model()
    _patch(monkeypatch, model)
    host = _Host({
        "enabled": True,
        "max_cost_share": 0.5,
        "min_expectancy_samples": 30,
        "expectancy_tolerance_bps": 1.5,
        "expectancy_window_days": 10,
        "expectancy_lock_enabled": False,
    })
    host._check_cost_viability("ETH-USDT-SWAP", 2000.0, 0.012)
    kw = model.calls[0][3]
    assert kw == {
        "max_cost_share": 0.5,
        "min_expectancy_samples": 30,
        "expectancy_tolerance_bps": 1.5,
        "expectancy_window_days": 10,
        "check_expectancy": False,
    }


def test_missing_metric_helper_does_not_break_veto(monkeypatch):
    class _NoMetrics(PerformanceMixin):
        config = {"anti_harvest": {"enabled": True}}

    model = _Model(verdict=_Verdict(allow=False, reason="cost_exceeds_spacing"))
    _patch(monkeypatch, model)
    host = _NoMetrics()
    assert host._check_cost_viability("XRP-USDT-SWAP", 1.0, 0.001) is False
