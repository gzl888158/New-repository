"""P1-④ 轻量实验追踪测试：log / list / best / clear。"""
import json
import os

from analysis.experiment_tracker import ExperimentTracker


def test_log_and_list(tmp_path):
    t = ExperimentTracker(str(tmp_path / "exp.jsonl"))
    rid = t.log("ma_cross", {"fast": 5, "slow": 20}, {"sharpe": 1.2, "dd": 0.1}, ["prod"])
    assert len(rid) == 12
    runs = t.list()
    assert len(runs) == 1
    assert runs[0]["name"] == "ma_cross"
    assert runs[0]["params"]["fast"] == 5
    assert runs[0]["metrics"]["sharpe"] == 1.2
    assert runs[0]["tags"] == ["prod"]


def test_list_filter_by_name_and_tag(tmp_path):
    t = ExperimentTracker(str(tmp_path / "exp.jsonl"))
    t.log("ma", {"a": 1}, {"s": 1.0}, ["x"])
    t.log("ma", {"a": 2}, {"s": 2.0}, ["y"])
    t.log("bb", {"a": 3}, {"s": 3.0}, ["x"])
    assert len(t.list(name="ma")) == 2
    assert len(t.list(tag="x")) == 2
    assert len(t.list(name="ma", tag="x")) == 1
    assert len(t.list(name="nope")) == 0


def test_best_maximize_and_minimize(tmp_path):
    t = ExperimentTracker(str(tmp_path / "exp.jsonl"))
    t.log("ma", {}, {"sharpe": 0.5})
    t.log("ma", {}, {"sharpe": 2.0})
    t.log("ma", {}, {"sharpe": 1.0})
    best = t.best("ma", "sharpe", maximize=True)
    assert best["metrics"]["sharpe"] == 2.0
    worst = t.best("ma", "sharpe", maximize=False)
    assert worst["metrics"]["sharpe"] == 0.5
    assert t.best("ma", "missing") is None
    assert t.best("nope", "sharpe") is None


def test_clear(tmp_path):
    t = ExperimentTracker(str(tmp_path / "exp.jsonl"))
    t.log("ma", {}, {"s": 1})
    t.log("bb", {}, {"s": 2})
    n = t.clear(name="ma")
    assert n == 1
    assert len(t.list()) == 1
    assert t.list()[0]["name"] == "bb"
    n = t.clear()
    assert n == 1
    assert len(t.list()) == 0


def test_corrupt_line_skipped(tmp_path):
    path = tmp_path / "exp.jsonl"
    t = ExperimentTracker(str(path))
    t.log("good", {}, {"s": 1})
    with open(path, "a", encoding="utf-8") as f:
        f.write("not json\n")
    runs = t.list()
    assert len(runs) == 1
    assert runs[0]["name"] == "good"
