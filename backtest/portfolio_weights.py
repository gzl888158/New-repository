"""组合权重解析（P1-①）+ 风险预算约束（P1-③）。"""
from typing import Dict, List, Optional

import numpy as np


def equal_weights(n: int) -> np.ndarray:
    return np.ones(max(n, 1)) / max(n, 1)


def resolve_weights(
    names: List[str], weights: Optional[Dict[str, float]]
) -> np.ndarray:
    """按 names 顺序解析权重并归一化。

    - weights 为空 → 等权
    - 键集合与 names 不一致 → 等权（fail-safe，不抛异常打断回测）
    - 权重和 <= 0 → 等权
    """
    if not weights or set(weights.keys()) != set(names):
        return equal_weights(len(names))
    raw = np.array([float(weights.get(n, 0.0)) for n in names])
    total = float(raw.sum())
    if total <= 0:
        return equal_weights(len(names))
    return raw / total


def risk_budget_weights(cov, budgets=None, max_iter=1000, tol=1e-8):
    """ERC 风险预算权重（Maillard 循环坐标下降）。budgets=None → 等风险贡献。"""
    n = len(cov)
    b = np.ones(n) / n if budgets is None else np.asarray(budgets, float)
    b = b / b.sum()
    x = np.ones(n) / n
    for _ in range(max_iter):
        sig = float(np.sqrt(max(x @ cov @ x, 1e-24)))
        mrc = cov @ x / sig
        x = np.array([b[i] * sig / (mrc[i] + 1e-12) for i in range(n)])
        x = x / x.sum()
        sig2 = float(np.sqrt(max(x @ cov @ x, 1e-24)))
        rc = x * (cov @ x) / sig2
        if np.max(np.abs(rc / rc.sum() - b)) < tol:
            break
    return x

def portfolio_vol(weights, cov) -> float:
    """组合波动率 = sqrt(w' Σ w)。"""
    return float(np.sqrt(max(weights @ cov @ weights, 0.0)))

def risk_contributions(weights, cov) -> np.ndarray:
    """各资产对组合波动率的边际风险贡献（和 = 组合波动率）。"""
    sig = portfolio_vol(weights, cov)
    if sig <= 0:
        return np.zeros_like(weights, dtype=float)
    return weights * (cov @ weights) / sig

