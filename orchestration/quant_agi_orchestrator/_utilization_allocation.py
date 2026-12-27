"""r276: AGI-owned capital utilization allocation deepening.

AGI consumes the utilization snapshot (current/target/gap/capacity/strategy_targets)
and emits bounded `reallocate` actions so utilization-driven allocation runs through
AGI's decision/action/audit loop instead of the standalone utilization loop directly
shifting weights. Pure helper `build_utilization_actions` is unit-testable.
"""
from __future__ import annotations

from typing import Any, Dict, List

from loguru import logger

from utils.helpers import safe_float

_EMERGENCY_ACTIONS = frozenset({"emergency_freeze"})
_HIGH_TIERS = frozenset({"high", "critical_high", "emergency_high"})
_HIGH_ACTIONS = frozenset({"force_rebalance", "reduce_exposure"})


def build_utilization_actions(
    util: Any,
    plan: Any,
    *,
    min_gap: float = 0.05,
    high_gap: float = 0.05,
    alpha: float = 0.5,
    max_step: float = 0.10,
    max_actions: int = 2,
    min_target: float = 0.05,
    max_target: float = 0.80,
) -> List[Dict[str, Any]]:
    """Translate utilization gap + strategy_targets into bounded reallocate actions."""
    if not isinstance(util, dict) or not util:
        return []
    if util.get("margin_reconciliation_ok") is False:
        return []
    action = str(util.get("recommended_action") or "").strip().lower()
    tier = str(util.get("utilization_tier") or "").strip().lower()
    if action in _EMERGENCY_ACTIONS or tier.startswith("emergency"):
        return []
    if not isinstance(plan, dict):
        return []
    allocations = plan.get("strategy_allocations") or {}
    if not isinstance(allocations, dict) or not allocations:
        return []

    current = safe_float(util.get("current_utilization", util.get("utilization_rate")), 0.0)
    target = safe_float(util.get("dynamic_target", util.get("target_utilization")), 0.0)
    cap_raw = util.get("capacity_target")
    if cap_raw is not None:
        cap = safe_float(cap_raw, 0.0)
        if cap > 0:
            target = min(target, cap)
    if target <= 0:
        return []
    gap = target - current

    weights: Dict[str, float] = {}
    for s, info in allocations.items():
        if isinstance(info, dict):
            weights[str(s)] = max(0.0, safe_float(info.get("target_weight"), 0.0))
    if not weights:
        return []

    util_targets = util.get("strategy_targets")
    pref: Dict[str, float] = {}
    if isinstance(util_targets, dict):
        pref = {s: max(0.0, safe_float(util_targets.get(s), 0.0))
                for s in weights if s in util_targets}
        if sum(pref.values()) <= 0:
            pref = {}

    actions: List[Dict[str, Any]] = []
    # r281: min_gap 相对容量目标缩放，避免 nano 账户 target(1.07%) < min_gap(5%) 时永久休眠
    effective_min_gap = min_gap
    if target > 0 and min_gap > 0:
        effective_min_gap = min(min_gap, max(1e-6, target * 0.5))
    if gap >= effective_min_gap:
        cands = []
        for s, w in weights.items():
            p = pref.get(s, w)
            delta = p - w
            if delta <= 0.01:
                continue
            step = min(max_step, max(0.01, delta * alpha))
            new_t = min(max_target, w + step)
            if new_t - w >= 0.01:
                cands.append((delta, s, new_t, p))
        cands.sort(key=lambda x: (-x[0], x[1]))
        for delta, s, new_t, p in cands[:max(1, int(max_actions))]:
            actions.append({
                "type": "reallocate",
                "strategy": s,
                "action": "increase",
                "target_allocation": round(new_t, 4),
                "reason": (
                    f"agi_utilization_low: util {current:.1%} < target {target:.1%} "
                    f"(gap {gap:+.1%}); align weight {weights[s]:.1%}->{new_t:.1%} "
                    f"toward util target {p:.1%}"
                ),
            })
    elif gap <= -high_gap or action in _HIGH_ACTIONS or tier in _HIGH_TIERS:
        cands = []
        for s, w in weights.items():
            if pref:
                delta = w - pref.get(s, w)
                if delta <= 0.01:
                    continue
                step = min(max_step, max(0.01, delta * alpha))
            else:
                if w < max(weights.values()) - 1e-9:
                    continue
                step = max_step
            new_t = max(min_target, w - step)
            if w - new_t >= 0.01:
                cands.append((w - new_t, s, new_t))
        cands.sort(key=lambda x: (-x[0], x[1]))
        for _, s, new_t in cands[:max(1, int(max_actions))]:
            actions.append({
                "type": "reallocate",
                "strategy": s,
                "action": "decrease",
                "target_allocation": round(new_t, 4),
                "reason": (
                    f"agi_utilization_high: util {current:.1%} vs target {target:.1%} "
                    f"(gap {gap:+.1%}); trim weight {weights[s]:.1%}->{new_t:.1%}"
                ),
            })
    return actions


class UtilizationAllocationMixin:
    """AGI action generator for utilization-driven allocation (r276)."""

    def _utilization_allocation_cfg(self) -> Dict[str, Any]:
        try:
            agi_cfg = (self.config.get("agi_orchestrator") or {})
            cfg = agi_cfg.get("utilization_allocation") or {}
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def _utilization_allocation_actions(self, decision: Dict[str, Any],
                                        alerts: Any = None) -> List[Dict[str, Any]]:
        try:
            cfg = self._utilization_allocation_cfg()
            if not cfg.get("enabled", False):
                return []
            for a in (alerts or []):
                if isinstance(a, dict) and a.get("type") in (
                    "capital_reconciliation_failed", "kill_switch_active",
                ):
                    return []
            util = (decision or {}).get("capital_utilization") or {}
            plan = (decision or {}).get("allocation_plan") or {}
            if not isinstance(util, dict) or not util:
                return []
            if util.get("available") is False:
                return []
            return build_utilization_actions(
                util, plan,
                min_gap=safe_float(cfg.get("min_gap"), 0.05),
                high_gap=safe_float(cfg.get("high_gap"), 0.05),
                alpha=safe_float(cfg.get("alpha"), 0.5),
                max_step=safe_float(cfg.get("max_step"), 0.10),
                max_actions=int(safe_float(cfg.get("max_actions"), 2)),
                min_target=safe_float(cfg.get("min_target"), 0.05),
                max_target=safe_float(cfg.get("max_target"), 0.80),
            )
        except Exception as exc:
            logger.warning("[AGI-UtilAlloc] action generation failed (fail-open): {}", exc)
            return []
