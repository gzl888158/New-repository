"""AGI 逐信号聚合与只读杠杆晋级评审。"""
import math
import statistics
from typing import Any, Dict, List, Optional

from eval._base import safe_float, safe_div


def _agi_finite_values(samples: List[Dict[str, Any]], key: str) -> List[float]:
    values = []
    for sample in samples:
        try:
            value = float(sample.get(key))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value):
            values.append(value)
    return values


def _agi_group_metrics(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    count = len(samples)
    hits = sum(sample.get("direction_realized") is True for sample in samples)
    pnls = _agi_finite_values(samples, "net_pnl_usdt")
    gross_profit = sum(value for value in pnls if value > 0)
    gross_loss = abs(sum(value for value in pnls if value < 0))
    probabilities = _agi_finite_values(samples, "calibrated_probability")
    paired = [
        (float(sample["calibrated_probability"]), 1.0 if sample["direction_realized"] else 0.0)
        for sample in samples
        if sample.get("calibrated_probability") is not None
        and math.isfinite(safe_float(sample.get("calibrated_probability"), math.nan))
        and 0.0 <= float(sample["calibrated_probability"]) <= 1.0
    ]
    ece = None
    if paired:
        ece = 0.0
        for bucket in range(10):
            members = [(p, y) for p, y in paired if min(9, int(p * 10)) == bucket]
            if members:
                mean_p = statistics.mean(p for p, _ in members)
                actual = statistics.mean(y for _, y in members)
                ece += len(members) / len(paired) * abs(mean_p - actual)
    mfe = _agi_finite_values(samples, "mfe_usdt")
    mae = _agi_finite_values(samples, "mae_usdt")
    net_ev = _agi_finite_values(samples, "net_ev_usdt")
    return {
        "sample_count": count,
        "direction_accuracy": safe_div(hits, count, 0.0),
        "profit_factor": safe_div(gross_profit, gross_loss, 0.0) if gross_loss > 0 else None,
        "net_pnl_usdt": sum(pnls),
        "net_ev_usdt": sum(net_ev) if net_ev else None,
        "brier": (statistics.mean((p - y) ** 2 for p, y in paired)
                  if paired else None),
        "ece": ece,
        "calibrated_sample_count": len(probabilities),
        "avg_mfe_usdt": statistics.mean(mfe) if mfe else None,
        "avg_mae_usdt": statistics.mean(mae) if mae else None,
    }


def evaluate_agi_decision_samples(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    """聚合逐信号结果；缺链路、缺方向结果或非有限 PnL 的样本只计入完整率分母。"""
    source = [sample for sample in samples if isinstance(sample, dict)]
    complete = []
    for sample in source:
        pnl = safe_float(sample.get("net_pnl_usdt"), math.nan)
        if (sample.get("chain_complete") is True
                and isinstance(sample.get("direction_realized"), bool)
                and math.isfinite(pnl)):
            normalized = dict(sample)
            normalized["net_pnl_usdt"] = pnl
            complete.append(normalized)

    buckets: Dict[str, Dict[str, Any]] = {}
    for dimension in ("symbol", "regime", "direction", "strategy"):
        values = sorted({str(sample.get(dimension) or "unknown") for sample in complete})
        buckets[dimension] = {
            value: _agi_group_metrics(
                [sample for sample in complete if str(sample.get(dimension) or "unknown") == value])
            for value in values
        }

    ordered = sorted(complete, key=lambda sample: str(sample.get("timestamp") or ""))
    paired = [sample for sample in ordered if sample.get("calibrated_probability") is not None]
    brier_change = None
    if len(paired) >= 100:
        def brier(items):
            return statistics.mean(
                (float(item["calibrated_probability"]) - float(item["direction_realized"])) ** 2
                for item in items)
        early = brier(paired[:50])
        recent = brier(paired[-50:])
        if early > 0:
            brier_change = (recent - early) / early * 100.0
    return {
        "chain_total": len(source),
        "complete_samples": len(complete),
        "chain_completeness": safe_div(len(complete), len(source), 0.0),
        "overall": _agi_group_metrics(complete),
        "buckets": buckets,
        "recent_brier_change_pct": brier_change,
    }


def build_leverage_promotion_report(
        config: Dict[str, Any], samples: List[Dict[str, Any]], *,
        risk_gates: Optional[Dict[str, bool]] = None,
        walk_forward_consistent: bool = False, calibration_not_worse: bool = False,
        pbo: Optional[float] = None, mfe_mae_not_worse: bool = False) -> Dict[str, Any]:
    """只读晋级评审；任何证据缺失均 NOT_ELIGIBLE，且不提供杠杆写入口。"""
    metrics = evaluate_agi_decision_samples(samples)
    promotion_cfg = (config.get("agi_signal", {}) or {}).get("promotion", {}) or {}
    min_samples = max(100, int(safe_float(promotion_cfg.get("min_samples"), 100)))
    min_bucket = max(1, int(safe_float(promotion_cfg.get("min_bucket_samples"), 20)))
    max_pbo = safe_float(promotion_cfg.get("max_pbo"), 0.5)
    blockers = []
    if metrics["chain_completeness"] < 1.0:
        blockers.append("CHAIN_COMPLETENESS_BELOW_100")
    if metrics["complete_samples"] < min_samples:
        blockers.append("INSUFFICIENT_COMPLETE_SAMPLES")
    for dimension, groups in metrics["buckets"].items():
        if not groups or any(item["sample_count"] < min_bucket for item in groups.values()):
            blockers.append(f"INSUFFICIENT_{dimension.upper()}_BUCKETS")

    oos = []
    for sample in samples:
        pnl = safe_float(sample.get("net_pnl_usdt"), math.nan) if isinstance(sample, dict) else math.nan
        if (isinstance(sample, dict) and sample.get("chain_complete") is True
                and sample.get("out_of_sample") is True
                and isinstance(sample.get("direction_realized"), bool)
                and math.isfinite(pnl)):
            normalized = dict(sample)
            normalized["net_pnl_usdt"] = pnl
            oos.append(normalized)
    oos_metrics = _agi_group_metrics(oos)
    oos_pnl = _agi_finite_values(oos, "net_pnl_usdt")
    ci_lower = None
    if len(oos_pnl) >= 2:
        ci_lower = (statistics.mean(oos_pnl)
                    - 1.96 * statistics.stdev(oos_pnl) / math.sqrt(len(oos_pnl)))
    if len(oos) < min_samples:
        blockers.append("INSUFFICIENT_OUT_OF_SAMPLE")
    if ci_lower is None or ci_lower <= 0:
        blockers.append("OOS_NET_EV_CI_LOWER_NOT_POSITIVE")
    if oos_metrics["profit_factor"] is None or oos_metrics["profit_factor"] <= 1.0:
        blockers.append("OOS_PROFIT_FACTOR_NOT_ABOVE_ONE")
    if not walk_forward_consistent:
        blockers.append("WALK_FORWARD_NOT_CONSISTENT")
    if not calibration_not_worse:
        blockers.append("CALIBRATION_NOT_VERIFIED")
    pbo_value = safe_float(pbo, math.nan)
    if not math.isfinite(pbo_value) or pbo_value >= max_pbo:
        blockers.append("PBO_NOT_BELOW_FROZEN_THRESHOLD")
    if not mfe_mae_not_worse:
        blockers.append("MFE_MAE_NOT_VERIFIED")
    gates = risk_gates or {}
    for gate in ("drawdown", "volatility", "l0_l1", "cost", "capital"):
        if gates.get(gate) is not True:
            blockers.append(f"RISK_GATE_NOT_PASSED:{gate}")
    return {
        "status": "NOT_ELIGIBLE" if blockers else "ELIGIBLE_FOR_MANUAL_REVIEW",
        "read_only": True,
        "requires_user_confirmation": True,
        "leverage_change": None,
        "blockers": sorted(set(blockers)),
        "metrics": metrics,
        "out_of_sample": {**oos_metrics, "net_pnl_ci95_lower": ci_lower},
        "risk_gates": dict(gates),
    }
