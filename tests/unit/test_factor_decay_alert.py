"""P1-⑤ 因子衰减告警闭环测试：check_decay / decay_trend / should_pull。"""
import numpy as np

from analysis.multi_factor.factor_decay_alert import check_decay, decay_trend, should_pull


def test_check_decay_healthy():
    rng = np.random.default_rng(42)
    factor = rng.standard_normal(100)
    fwd = factor * 0.05 + rng.standard_normal(100) * 0.1
    ic_series = [0.05] * 30  # 高自相关 → 长半衰期
    out = check_decay(factor, fwd, ic_series, min_half_life=2.0, min_abs_ic=0.0)
    assert out["ok"] is True
    assert out["half_life"] > 2.0
    assert out["alerts"] == []


def test_check_decay_short_half_life_alerts():
    factor = [1.0, 2.0, 3.0]
    fwd = [0.01, -0.01, 0.02]
    ic_series = [0.1, -0.05, 0.02, -0.01, 0.0]  # 低自相关 → 短半衰期
    out = check_decay(factor, fwd, ic_series, min_half_life=10.0)
    assert out["ok"] is False
    assert any("half_life" in a for a in out["alerts"])


def test_check_decay_low_ic_alerts():
    rng = np.random.default_rng(1)
    factor = rng.standard_normal(100)
    fwd = rng.standard_normal(100)  # 与因子无关
    out = check_decay(factor, fwd, [], min_half_life=0.0, min_abs_ic=0.3)
    assert out["ok"] is False
    assert any("|ic|" in a for a in out["alerts"])


def test_check_decay_no_ic_series_fail_open():
    factor = [1.0, 2.0]
    fwd = [0.01, 0.02]
    out = check_decay(factor, fwd, [], min_half_life=5.0)
    assert out["ok"] is True  # 无 IC 序列不触发半衰期告警


def test_decay_trend_insufficient_data():
    out = decay_trend([0.1, 0.2, 0.3], window=10)
    assert out["ok"] is True
    assert out["recent"] is None


def test_decay_trend_drop_alerts():
    ic_series = [0.1] * 30 + [0.01] * 10  # 近期大幅下降
    out = decay_trend(ic_series, window=10, drop_ratio=0.5)
    assert out["ok"] is False
    assert out["recent"] < out["overall"]


def test_decay_trend_stable_ok():
    ic_series = [0.08] * 40
    out = decay_trend(ic_series, window=10)
    assert out["ok"] is True


def test_should_pull_combines_decay_and_trend():
    rng = np.random.default_rng(7)
    factor = rng.standard_normal(100)
    fwd = factor * 0.05 + rng.standard_normal(100) * 0.1
    ic_series = [0.1] * 30 + [0.0] * 10
    out = should_pull(factor, fwd, ic_series, min_half_life=20.0)
    assert out["ok"] is False
    assert "decay" in out and "trend" in out
    assert len(out["alerts"]) > 0
