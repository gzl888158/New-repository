"""因子评价标准化指标（P0-3）：IC/ICIR/分层收益/单调性/换手/衰减半衰期，JSON 安全。"""
from typing import Dict, List, Sequence

import numpy as np


def _spearman(a: Sequence[float], b: Sequence[float]) -> float:
    x, y = np.asarray(a, float), np.asarray(b, float)
    if x.size < 2 or x.std() == 0 or y.std() == 0:
        return 0.0
    xr, yr = np.argsort(np.argsort(x)), np.argsort(np.argsort(y))
    return float(np.corrcoef(xr, yr)[0, 1])


def ic(factor: Sequence[float], forward_return: Sequence[float]) -> float:
    return _spearman(factor, forward_return)


def icir(ic_series: Sequence[float]) -> float:
    s = np.asarray(ic_series, float)
    sd = float(s.std())
    return 0.0 if s.size < 2 or sd == 0 else float(s.mean() / sd)


def quantile_returns(
    factor: Sequence[float], forward_return: Sequence[float], buckets: int = 5
) -> List[float]:
    ret = np.asarray(forward_return, float)
    order = np.argsort(np.asarray(factor, float))
    return [float(np.mean(chunk)) for chunk in np.array_split(ret[order], buckets)]


def monotonicity(
    factor: Sequence[float], forward_return: Sequence[float], buckets: int = 5
) -> float:
    return _spearman(list(range(buckets)), quantile_returns(factor, forward_return, buckets))


def turnover(prev_top: Sequence, cur_top: Sequence) -> float:
    prev, cur = set(prev_top), set(cur_top)
    if not prev and not cur:
        return 0.0
    return 1.0 - len(prev & cur) / max(len(prev), len(cur))


def half_life(ic_series: Sequence[float]) -> float:
    s = np.asarray(ic_series, float)
    phi = _spearman(s[:-1], s[1:]) if s.size >= 3 else 0.0
    return 0.0 if phi <= 0 or phi >= 1 else float(-np.log(2) / np.log(phi))


def summarize(
    factor: Sequence[float], forward_return: Sequence[float],
    ic_series: Sequence[float] = None, prev_top: Sequence = None, cur_top: Sequence = None,
) -> Dict:
    out: Dict = {
        "ic": ic(factor, forward_return),
        "quantile_returns": quantile_returns(factor, forward_return),
        "monotonicity": monotonicity(factor, forward_return),
    }
    if ic_series is not None:
        out["icir"] = icir(ic_series)
        out["half_life"] = half_life(ic_series)
    if prev_top is not None and cur_top is not None:
        out["turnover"] = turnover(prev_top, cur_top)
    return out
