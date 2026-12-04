"""置信度校准元数据计算。"""
import math
from typing import Any, Dict, Optional


def calibrate_with_metadata(calibrator: Any, confidence: float, use_platt: Optional[bool] = None,
                            use_isotonic: bool = False) -> Dict[str, Any]:
    """返回显式校准状态；未拟合时绝不把原分数包装成校准概率。"""
    sample_count = len(calibrator._calibration_data)
    try:
        score = float(confidence)
    except (TypeError, ValueError, OverflowError):
        score = math.nan
    if not math.isfinite(score) or not 0.0 <= score <= 1.0:
        return {
            "status": "invalid_input", "probability": None,
            "sample_count": sample_count, "version": None, "reliability": 0.0,
        }
    if not calibrator._is_calibrated or not calibrator._calibration_map:
        return {
            "status": "insufficient_samples", "probability": None,
            "sample_count": sample_count, "version": None, "reliability": 0.0,
        }

    probability, reliability = calibrator.calibrate(
        score, use_platt=use_platt, use_isotonic=use_isotonic)
    if (not math.isfinite(probability) or not 0.0 <= probability <= 1.0
            or not math.isfinite(reliability)):
        return {
            "status": "invalid_calibration", "probability": None,
            "sample_count": sample_count, "version": None, "reliability": 0.0,
        }
    method = "isotonic" if use_isotonic and calibrator._isotonic_fitted else (
        "platt" if calibrator._platt_fitted and use_platt is not False else "bucket")
    return {
        "status": "calibrated", "probability": float(probability),
        "sample_count": sample_count, "version": f"{method}.v1:{sample_count}",
        "reliability": float(reliability),
    }
