"""walk_forward 分折与 OOS 汇总测试（P0-2）。"""
from backtest.walk_forward import build_folds, run


class TestBuildFolds:
    def test_purge_and_embargo_create_gap(self):
        folds = build_folds(100, train=20, test=10, purge=2, embargo=1)
        train_rng, test_rng = folds[0]
        assert train_rng == range(0, 20)
        assert test_rng == range(23, 33)
        # 训练末端与测试起点之间留出 purge+embargo=3 个样本
        assert test_rng.start - train_rng.stop == 3

    def test_test_windows_do_not_overlap_when_step_equals_test(self):
        folds = build_folds(200, train=30, test=20, purge=5, embargo=0, step=20)
        tests = [set(r) for _, r in folds]
        assert len(tests) > 1
        for i in range(len(tests) - 1):
            assert tests[i].isdisjoint(tests[i + 1])

    def test_step_smaller_than_test_rolls_forward(self):
        folds = build_folds(200, train=30, test=20, purge=5, step=10)
        assert folds[1][0].start - folds[0][0].start == 10

    def test_insufficient_data_returns_empty(self):
        assert build_folds(10, train=20, test=10) == []
        assert build_folds(0, train=5, test=5) == []
        assert build_folds(100, train=0, test=10) == []

    def test_train_never_sees_future(self):
        for train_rng, test_rng in build_folds(120, train=40, test=15, purge=3):
            assert train_rng.stop <= test_rng.start


class TestRun:
    def test_fold_metrics_and_summary(self):
        data = list(range(100))
        seen = []

        def evaluate(train_slice, test_slice):
            seen.append((len(train_slice), len(test_slice)))
            return {"sharpe": 1.0, "note": "ignored"}

        result = run(data, evaluate, train=20, test=10, purge=2)
        assert len(seen) == len(result["folds"])
        assert seen[0] == (20, 10)
        assert result["summary"]["n_folds"] == len(result["folds"])
        assert result["summary"]["sharpe"] == {"mean": 1.0, "std": 0.0}
        assert "note" not in result["summary"]

    def test_evaluate_none_is_tolerated(self):
        result = run(list(range(50)), lambda tr, te: None, train=10, test=5)
        assert result["folds"]
        assert all(f["metrics"] == {} for f in result["folds"])
        assert result["summary"] == {"n_folds": len(result["folds"])}

    def test_tracker_auto_logs_experiment(self, tmp_path):
        from analysis.experiment_tracker import ExperimentTracker
        tracker = ExperimentTracker(str(tmp_path / "exp.jsonl"))
        data = list(range(100))
        run(data, lambda tr, te: {"sharpe": 1.5, "mdd": 0.1},
            train=20, test=10, purge=2, tracker=tracker)
        runs = tracker.list(name="walk_forward")
        assert len(runs) == 1
        rec = runs[0]
        assert rec["params"] == {"train": 20, "test": 10, "purge": 2, "embargo": 0}
        assert rec["metrics"]["sharpe"] == 1.5
        assert rec["metrics"]["mdd"] == 0.1
        assert rec["tags"] == ["walk_forward"]

    def test_no_tracker_no_logging(self):
        result = run(list(range(50)), lambda tr, te: {"sharpe": 1.0},
                     train=10, test=5)
        assert result["summary"]["sharpe"]["mean"] == 1.0
