"""因子定期巡检测试：批量衰减告警与下线清单。"""
import numpy as np

from analysis.multi_factor.factor_patrol import patrol


def _healthy_sample():
    rng = np.random.default_rng(42)
    factor = rng.standard_normal(100)
    fwd = factor * 0.05 + rng.standard_normal(100) * 0.1
    return {"factor": factor.tolist(), "forward_return": fwd.tolist(),
            "ic_series": [0.05] * 30}


def _decayed_sample():
    rng = np.random.default_rng(1)
    return {"factor": rng.standard_normal(100).tolist(),
            "forward_return": rng.standard_normal(100).tolist(),
            "ic_series": [0.1, -0.05, 0.02, -0.01, 0.0]}


def test_patrol_all_healthy():
    out = patrol({"f1": _healthy_sample()}, min_half_life=2.0)
    assert out["ok"] is True
    assert out["pull_list"] == []
    assert "f1" in out["details"]


def test_patrol_flags_decayed():
    out = patrol({"bad": _decayed_sample()}, min_half_life=10.0)
    assert out["ok"] is False
    assert out["pull_list"] == ["bad"]


def test_patrol_mixed():
    out = patrol({"good": _healthy_sample(), "bad": _decayed_sample()},
                 min_half_life=10.0)
    assert out["ok"] is False
    assert out["pull_list"] == ["bad"]
    assert out["details"]["good"]["ok"] is True


def test_patrol_empty_samples():
    out = patrol({})
    assert out["ok"] is True
    assert out["pull_list"] == []
