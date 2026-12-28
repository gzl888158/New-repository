"""r291 P1-4 信号饥饿修复：门槛比较容差 + grid EV 门与自身 anti_harvest 门对齐。

- quality_gate_passes：消除 0.50 - 0.05 = 0.44999999999999996 < 0.45 的浮点边界误拒。
- grid_ev_reject_override：grid 在 _trigger_grid_order 已用 entry_verdict 校验间距成本
  与 14d 净期望；决策层 EV 门再按 p90 成本拒绝会形成双重门禁（XRP 14d 净期望 +8.8bp、
  p90 成本 18.4bp → ratio 0.4796 被拒），只对 grid 的「已实现净期望为正」放行；
  负期望、非 realized、其他策略仍按原逻辑拒绝。
"""
from typing import Any

from loguru import logger


def quality_gate_passes(effective_quality: Any, threshold: Any, tol: float = 1e-9) -> bool:
    """质量分达到阈值即通过；加 tol 吸收浮点减法尾差，非法值 fail-closed。"""
    try:
        return float(effective_quality) + tol >= float(threshold)
    except (TypeError, ValueError):
        return False


def grid_ev_reject_override(verdict: Any, strategy: Any) -> bool:
    """grid 已实现净期望为正时，决策 EV 门的临界拒绝让位于策略自身门禁。"""
    if str(strategy or "").strip().lower() != "grid":
        return False
    try:
        if str(getattr(verdict, "source", "") or "") != "realized":
            return False
        if str(getattr(verdict, "reason", "") or "") != "ev_below_cost":
            return False
        edge = float(getattr(verdict, "edge_bps", 0.0) or 0.0)
        if edge > 0.0:
            logger.info(
                "[EVGATE] grid own gate authoritative: edge=%.1fbp > 0, "
                "ratio=%.2f (decision EV reject overridden)" % (
                    edge, float(getattr(verdict, "ratio", 0.0) or 0.0))
            )
            return True
        return False
    except (TypeError, ValueError):
        return False
