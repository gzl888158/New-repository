"""ml_decision_engine 审计回归测试：ModelEnsemble.predict 规范列映射（P1）。

不依赖 sklearn/xgboost —— 用暴露 classes_ 的假模型直接验证列到
[sell, hold, buy] 的映射，覆盖训练窗口缺失类别与平移标签两种情况。"""
import numpy as np

from decision.ml_decision_engine import ModelEnsemble


class _FakeModel:
    def __init__(self, classes, proba):
        self.classes_ = list(classes)
        self._proba = np.asarray(proba, dtype=float)

    def predict_proba(self, X):
        return self._proba


def _ensemble_with(model, name="logistic_regression", shifted=False):
    ens = ModelEnsemble({})
    ens._models = {name: model}
    ens._is_fitted = True
    ens._shifted_models = {name} if shifted else set()
    return ens


def test_full_three_class_maps_positionally():
    ens = _ensemble_with(_FakeModel([-1, 0, 1], [[0.1, 0.2, 0.7]]))
    pred = ens.predict(np.zeros((1, 4)))[0]
    assert pred.direction == "buy"
    assert np.isclose(pred.sell_prob, 0.1)
    assert np.isclose(pred.hold_prob, 0.2)
    assert np.isclose(pred.buy_prob, 0.7)


def test_missing_class_is_not_smeared():
    """P1: 训练窗口只有 {sell, buy}（缺 hold）时，2 列概率必须映射到
    规范 [sell, buy] 槽位，而非按位置塞进 [sell, hold]。"""
    ens = _ensemble_with(_FakeModel([-1, 1], [[0.2, 0.8]]))
    pred = ens.predict(np.zeros((1, 4)))[0]
    assert pred.direction == "buy"
    assert np.isclose(pred.sell_prob, 0.2)
    assert np.isclose(pred.buy_prob, 0.8)
    assert np.isclose(pred.hold_prob, 0.0), "missing class must map to 0, not smear"


def test_shifted_model_labels_are_unshifted():
    """xgb/lgb 以 y+1 训练：classes_=[0,2] 应还原为 sell(-1)/buy(1)。"""
    ens = _ensemble_with(_FakeModel([0, 2], [[0.3, 0.7]]), shifted=True)
    pred = ens.predict(np.zeros((1, 4)))[0]
    assert pred.direction == "buy"
    assert np.isclose(pred.sell_prob, 0.3)
    assert np.isclose(pred.buy_prob, 0.7)
    assert np.isclose(pred.hold_prob, 0.0)


def test_multi_sample_batch_alignment():
    ens = _ensemble_with(_FakeModel([-1, 0, 1], [
        [0.7, 0.2, 0.1],   # sell
        [0.1, 0.7, 0.2],   # hold
        [0.1, 0.2, 0.7],   # buy
    ]))
    preds = ens.predict(np.zeros((3, 4)))
    assert [p.direction for p in preds] == ["sell", "hold", "buy"]


def test_unfitted_returns_neutral():
    ens = ModelEnsemble({})
    preds = ens.predict(np.zeros((2, 4)))
    assert all(p.direction == "hold" and np.isclose(p.hold_prob, 1.0) for p in preds)
