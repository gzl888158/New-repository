"""因子衰减告警闭环（P1-⑤）：基于 IC 半衰期与衰减趋势触发告警，JSON 安全。"""
from typing import Dict, List, Sequence

from analysis.multi_factor.factor_metrics import half_life, ic


def check_decay(factor: Sequence[float], forward_return: Sequence[float],
                ic_series: Sequence[float], min_half_life: float = 5.0,
                min_abs_ic: float = 0.0) -> Dict:
    """单次衰减检查：半衰期过短或 |IC| 不显著 → 告警（fail-open：无 IC 序列不告警）。"""
    hl = half_life(ic_series)
    cur_ic = ic(factor, forward_return)
    alerts: List[str] = []
    if ic_series and hl < min_half_life:
        alerts.append(f"half_life {hl:.2f} < {min_half_life}")
    if abs(cur_ic) < min_abs_ic:
        alerts.append(f"|ic| {abs(cur_ic):.4f} < {min_abs_ic}")
    return {"ok": not alerts, "half_life": round(hl, 4), "ic": round(cur_ic, 6),
            "alerts": alerts}


def decay_trend(ic_series: Sequence[float], window: int = 10,
                drop_ratio: float = 0.5) -> Dict:
    """IC 衰减趋势：近期窗口均值 vs 全期均值，下降超 drop_ratio 告警。"""
    s = [float(x) for x in ic_series]
    if len(s) < window * 2:
        return {"ok": True, "recent": None, "overall": None, "alerts": []}
    recent = sum(s[-window:]) / window
    overall = sum(s) / len(s)
    alerts: List[str] = []
    if overall > 0 and recent < overall * drop_ratio:
        alerts.append(f"recent_ic {recent:.4f} < {drop_ratio:.0%} of overall {overall:.4f}")
    return {"ok": not alerts, "recent": round(recent, 6), "overall": round(overall, 6),
            "alerts": alerts}


def should_pull(factor: Sequence[float], forward_return: Sequence[float],
                ic_series: Sequence[float], **kwargs) -> Dict:
    """综合判定是否应下线因子：半衰期 + 趋势任一告警即建议下线。"""
    d = check_decay(factor, forward_return, ic_series, **kwargs)
    t = decay_trend(ic_series)
    return {"ok": d["ok"] and t["ok"], "decay": d, "trend": t,
            "alerts": d["alerts"] + t["alerts"]}
