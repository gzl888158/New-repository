"""confidence_calibrator 深化完善 —— 时间衰减加权与样本缓冲上限验证。

覆盖两处修复：
1. Bug A（死代码时间衰减）：_compute_sample_weight 此前定义但从未被调用，
   所有消费方读取 sample.get("_weight", 1.0)（恒为初始 1.0），时间衰减形同虚设。
   修复后 _recalibrate / _fit_platt / _fit_isotonic / get_reliability_diagram
   均通过 _compute_sample_weight 计算惰性衰减权重。
2. Bug B（无界内存增长）：_calibration_data 每条信号 append 且无上限，
   挂在实时信号路径上会导致内存泄漏。修复后按 _max_calibration_samples 封顶。
"""

import asyncio
from datetime import datetime, timedelta

import pytest

from decision.confidence_calibrator import ConfidenceCalibrator


def _run(coro):
    return asyncio.run(coro)


# ═══════════════════════════════════════════════════════════
# Bug B: 样本缓冲上限
# ═══════════════════════════════════════════════════════════

def test_buffer_cap_respected():
    """超过 max_samples 后保留最近 N 条，最旧的被裁剪。"""
    cal = ConfidenceCalibrator({"confidence_calibrator": {"max_samples": 10}})
    for i in range(30):
        _run(cal.add_sample(0.5, i % 2 == 0))
    assert len(cal._calibration_data) == 10


def test_buffer_cap_default_2000():
    cal = ConfidenceCalibrator()
    assert cal._max_calibration_samples == 2000


def test_buffer_cap_keeps_newest():
    """裁剪后保留的是最新的样本，而非最旧的。"""
    cal = ConfidenceCalibrator({"confidence_calibrator": {"max_samples": 3}})
    # 用可辨识的预测值：0.01, 0.02, 0.03, 0.04, 0.05
    for i in range(1, 6):
        _run(cal.add_sample(i / 100.0, True))
    kept = [s["predicted"] for s in cal._calibration_data]
    assert kept == [0.03, 0.04, 0.05]


# ═══════════════════════════════════════════════════════════
# Bug A: 时间衰减加权真正生效
# ═══════════════════════════════════════════════════════════

def test_compute_sample_weight_decays_with_age():
    """越旧的样本权重越低。"""
    cal = ConfidenceCalibrator()
    fresh = {"predicted": 0.5, "actual": 1.0, "timestamp": datetime.now()}
    old = {
        "predicted": 0.5,
        "actual": 1.0,
        "timestamp": datetime.now() - timedelta(hours=10),
    }
    w_fresh = cal._compute_sample_weight(fresh)
    w_old = cal._compute_sample_weight(old)
    assert w_fresh > w_old


def test_compute_sample_weight_floor_at_001():
    """极旧样本权重不低于 0.01 下限，避免零权重。"""
    cal = ConfidenceCalibrator()
    ancient = {
        "predicted": 0.5,
        "actual": 1.0,
        "timestamp": datetime.now() - timedelta(days=365),
    }
    assert cal._compute_sample_weight(ancient) == 0.01


def test_samples_no_longer_carry_static_weight_field():
    """add_sample 不再写入恒为 1.0 的 _weight 字段（改为惰性计算）。"""
    cal = ConfidenceCalibrator()
    _run(cal.add_sample(0.6, True))
    assert "_weight" not in cal._calibration_data[0]


def test_recalibrate_weights_recent_samples_more():
    """_recalibrate 分桶使用衰减权重：新样本占主导。

    构造同一预测桶内新旧两个相反结果的样本，新样本权重远高于旧样本，
    校准后的实际胜率应偏向新样本的结果。
    """
    cal = ConfidenceCalibrator()
    cal._min_samples = 1  # 立即触发 recalibrate

    # 旧样本：predicted 0.5，actual 0（失败），10 小时前 → 权重极低
    cal._calibration_data.append(
        {"predicted": 0.5, "actual": 0.0,
         "timestamp": datetime.now() - timedelta(hours=10)}
    )
    # 新样本：predicted 0.5，actual 1（成功），刚刚 → 权重≈1
    cal._calibration_data.append(
        {"predicted": 0.5, "actual": 1.0, "timestamp": datetime.now()}
    )
    cal._recalibrate()

    calibrated, _ = cal._bucket_calibrate(0.5)
    # 新样本权重占绝对主导，加权胜率应显著高于 0.5（若无衰减则恰为 0.5）
    assert calibrated > 0.5


def test_reliability_diagram_uses_decayed_weights():
    """get_reliability_diagram 的分桶计数使用衰减权重。"""
    cal = ConfidenceCalibrator()
    cal._calibration_data.append(
        {"predicted": 0.55, "actual": 1.0, "timestamp": datetime.now()}
    )
    cal._calibration_data.append(
        {"predicted": 0.55, "actual": 0.0,
         "timestamp": datetime.now() - timedelta(hours=5)}
    )
    diagram = cal.get_reliability_diagram(n_buckets=10)
    assert len(diagram) == 1
    # 新样本权重≈1，旧样本权重很小 → actual_rate 偏向 1.0
    assert diagram[0]["actual_rate"] > 0.5


# ═══════════════════════════════════════════════════════════
# 回归保护：核心校准流程仍可用
# ═══════════════════════════════════════════════════════════

def test_add_sample_triggers_recalibrate_at_min_samples():
    cal = ConfidenceCalibrator()
    cal._min_samples = 5
    for i in range(5):
        _run(cal.add_sample(0.4 + i * 0.05, i % 2 == 0))
    assert cal._is_calibrated is True


def test_calibrate_returns_tuple():
    cal = ConfidenceCalibrator()
    cal._min_samples = 2
    for i in range(4):
        _run(cal.add_sample(0.3 + i * 0.1, True))
    result = cal.calibrate(0.5)
    assert isinstance(result, tuple)
    assert len(result) == 2


def test_reset_clears_buffer():
    cal = ConfidenceCalibrator()
    _run(cal.add_sample(0.5, True))
    cal.reset()
    assert cal._calibration_data == []
    assert cal._is_calibrated is False


def test_brier_score_tracked():
    cal = ConfidenceCalibrator()
    _run(cal.add_sample(0.9, True))   # brier = (0.9-1)^2 = 0.01
    assert cal.get_brier_score() == pytest.approx(0.01)


def test_metadata_does_not_fake_probability_before_fitting():
    cal = ConfidenceCalibrator()

    result = cal.calibrate_with_metadata(0.8)

    assert result["status"] == "insufficient_samples"
    assert result["probability"] is None
    assert result["reliability"] == 0.0
    assert result["sample_count"] == 0


def test_metadata_exposes_fitted_probability_and_version():
    cal = ConfidenceCalibrator()
    cal._min_samples = 2
    for i in range(4):
        _run(cal.add_sample(0.3 + i * 0.1, i % 2 == 0))

    result = cal.calibrate_with_metadata(0.5)

    assert result["status"] == "calibrated"
    assert 0.0 <= result["probability"] <= 1.0
    assert result["sample_count"] == 4
    assert result["version"].startswith("bucket.v1:")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.1, None])
def test_metadata_rejects_invalid_scores(value):
    result = ConfidenceCalibrator().calibrate_with_metadata(value)

    assert result["status"] == "invalid_input"
    assert result["probability"] is None
