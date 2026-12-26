"""AGI 震荡市策略活动感知与选择（r262）。

纯函数模块，被感知/决策/诊断 mixin 复用：
- build_strategy_activity: 汇总每个策略的运行态活动（启用/震荡归属/持仓/过滤分布/
  评估样本/区间质量均值/自适应过滤/健康等级/贡献），并在震荡策略集合内按
  「质量分 + 区间质量 + 评估活跃度」排序选出最优候选。
- select_cold_start_candidates: 震荡市进攻时，为尚无 24h 成交（不在贡献表）但已
  充分评估且区间质量达标的震荡策略提供有限冷启动试探名额（不挤占真实健康候选）。
- apply_range_bound_selection: 把感知阶段的震荡策略选择带入决策与决策理由。

约束：
- 只读感知，不修改策略状态、不放松任何风控/趋势/质量门槛；
- 所有输出 JSON-safe（float/int/str/bool/dict/list/None）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from utils.helpers import safe_float, safe_int

from ._serialization import _coerce_dict

# 震荡策略评估阶段过滤原因（用于计算评估活跃度；不含趋势/持仓/冷却类过滤）
_RANGE_EVAL_REASONS = (
    "range_untested",
    "low_range_quality",
    "band_too_narrow",
    "no_entry",
    "no_support_resistance",
)

# 冷启动候选最低综合分
_COLD_START_MIN_SCORE = 0.45


def _enabled_strategy_names(host) -> Optional[Set[str]]:
    """运行时启用策略集合；provider 注入后空集合为权威 fail-closed 结果。"""
    provider = getattr(host, "_deployable_strategy_names_provider", None)
    if callable(provider):
        try:
            raw = provider()
            if isinstance(raw, (list, tuple, set)):
                return {str(n).strip() for n in raw if str(n).strip()}
            return set()
        except Exception:
            return set()
    getter = getattr(host, "_enabled_strategy_names_from_config", None)
    if callable(getter):
        try:
            raw = getter()
            if isinstance(raw, (list, tuple, set)):
                return {str(n).strip() for n in raw if str(n).strip()}
        except Exception:
            pass
    return None


def _strategy_health_map(host) -> Dict[str, Dict[str, Any]]:
    provider = getattr(host, "_strategy_health_provider", None)
    if not callable(provider):
        return {}
    try:
        raw = provider()
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for name, health in raw.items():
        if isinstance(health, dict):
            result[str(name)] = health
    return result


def _activity_samples(filter_stats: Dict[str, Any]) -> int:
    return sum(max(0, safe_int(filter_stats.get(k), 0)) for k in _RANGE_EVAL_REASONS)


def _score_range_candidate(host, c: Optional[Dict[str, Any]],
                           range_quality_avg: Optional[float],
                           eval_samples: int) -> float:
    """震荡策略综合分 [0,1]：基础质量 + 区间质量修正 + 评估活跃度修正。"""
    if isinstance(c, dict) and c:
        if getattr(host, "_offensive_quality_score_enabled", False):
            scorer = getattr(host, "_offense_quality_score", None)
            base = safe_float(scorer(c), 0.5) if callable(scorer) else 0.5
        else:
            hs = safe_float(c.get("health_score"), 50.0)
            base = max(0.0, min(1.0, hs / 100.0 if hs > 1.0 else hs))
    else:
        base = 0.5  # 冷启动：无成交历史 → 中性先验
    rq_adj = 0.0
    if range_quality_avg is not None:
        rq_adj = max(-0.2, min(0.2, (safe_float(range_quality_avg, 0.5) - 0.5) * 0.4))
    if eval_samples >= 10:
        act_adj = 0.05
    elif eval_samples <= 0:
        act_adj = -0.10
    else:
        act_adj = 0.0
    return max(0.0, min(1.0, base + rq_adj + act_adj))


def build_strategy_activity(host, perception: Dict[str, Any]) -> Dict[str, Any]:
    """构建感知阶段策略活动快照 + 震荡市策略排序选择。"""
    perception = _coerce_dict(perception)
    contrib = _coerce_dict(perception.get("contribution"))
    strat_map = _coerce_dict(contrib.get("strategies"))
    health_map = _strategy_health_map(host)
    enabled_set = _enabled_strategy_names(host)
    range_strategies = set(
        getattr(host, "_offensive_range_bound_strategies", set()) or set()
    )
    names = set(strat_map) | set(health_map) | set(range_strategies)
    if enabled_set:
        names |= enabled_set

    strategies: Dict[str, Dict[str, Any]] = {}
    range_candidates: List[Dict[str, Any]] = []
    for name in sorted(str(n) for n in names if str(n).strip()):
        health = _coerce_dict(health_map.get(name))
        c = strat_map.get(name) if isinstance(strat_map.get(name), dict) else None
        filter_stats = {
            str(k): safe_int(v, 0)
            for k, v in _coerce_dict(health.get("filter_stats")).items()
        }
        filter_total = sum(max(0, v) for v in filter_stats.values())
        eval_samples = _activity_samples(filter_stats)
        adaptive_filter = _coerce_dict(health.get("adaptive_filter"))
        rq_raw = health.get("range_quality_avg")
        rq_avg = None if rq_raw is None else safe_float(rq_raw, 0.0)
        has_open_position = bool(
            health.get("has_open_position")
            or safe_int(health.get("open_positions"), 0) > 0
            or safe_int(health.get("range_positions"), 0) > 0
        )
        is_range = name in range_strategies
        if enabled_set is not None:
            enabled = name in enabled_set
        else:
            enabled = bool(health.get("enabled", True))
        in_contribution = isinstance(c, dict)
        strategies[name] = {
            "enabled": enabled,
            "range_bound": is_range,
            "has_open_position": has_open_position,
            "filter_stats": filter_stats,
            "filter_total": filter_total,
            "evaluation_samples": eval_samples,
            "range_quality_avg": rq_avg,
            "adaptive_filter": adaptive_filter,
            "health_grade": str((c or {}).get("health_grade") or "N/A"),
            "total_pnl": safe_float((c or {}).get("total_pnl"), 0.0),
            "in_contribution": in_contribution,
        }
        if is_range:
            score = _score_range_candidate(host, c, rq_avg, eval_samples)
            range_candidates.append({
                "name": name,
                "score": round(score, 4),
                "cold_start": not in_contribution,
                "enabled": enabled,
                "in_contribution": in_contribution,
                "health_grade": strategies[name]["health_grade"],
                "range_quality_avg": None if rq_avg is None else round(rq_avg, 4),
                "evaluation_samples": eval_samples,
                "filter_total": filter_total,
                "adaptive_filter_mode": str(adaptive_filter.get("mode") or "neutral"),
            })

    range_candidates.sort(
        key=lambda x: (
            -safe_float(x.get("score"), 0.0),
            bool(x.get("cold_start")),
            str(x.get("name")),
        )
    )
    selected = range_candidates[0]["name"] if range_candidates else None
    if not range_candidates:
        reason = "无震荡策略候选"
    else:
        top = range_candidates[0]
        reason = (
            f"震荡策略选择 {selected}(score={top['score']:.2f},"
            f"冷启动={'是' if top['cold_start'] else '否'},"
            f"评估样本={top['evaluation_samples']})"
        )
    return {
        "strategies": strategies,
        "range_bound": {
            "candidates": range_candidates,
            "selected": selected,
            "reason": reason,
        },
    }


def select_cold_start_candidates(host, perception: Dict[str, Any],
                                 healthy: List[str],
                                 quality_scores: Dict[str, float],
                                 limit: int) -> List[str]:
    """震荡市冷启动候选：从感知的震荡策略候选中补位（不挤占真实健康候选）。"""
    if limit <= 0:
        return []
    if not bool(getattr(host, "_offensive_range_bound_cold_start_enabled", True)):
        return []
    activity = _coerce_dict(_coerce_dict(perception).get("strategy_activity"))
    rb = _coerce_dict(activity.get("range_bound"))
    candidates = rb.get("candidates")
    if not isinstance(candidates, list):
        return []
    min_rq = safe_float(
        getattr(host, "_offensive_range_bound_cold_start_min_range_quality", 0.5), 0.5)
    min_evals = max(1, safe_int(
        getattr(host, "_offensive_range_bound_cold_start_min_evaluations", 10), 10))
    range_strategies = set(
        getattr(host, "_offensive_range_bound_strategies", set()) or set()
    )
    picked: List[str] = []
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        name = str(cand.get("name") or "").strip()
        if not name or name in healthy or name in picked:
            continue
        if range_strategies and name not in range_strategies:
            continue
        if not bool(cand.get("enabled", False)):
            continue
        if safe_int(cand.get("evaluation_samples"), 0) < min_evals:
            continue
        rq = cand.get("range_quality_avg")
        if rq is None or safe_float(rq, 0.0) < min_rq:
            continue
        score = safe_float(cand.get("score"), 0.0)
        if score < _COLD_START_MIN_SCORE:
            continue
        quality_scores[name] = round(score, 4)
        picked.append(name)
        if len(picked) >= limit:
            break
    return picked


def apply_range_bound_selection(decision: Dict[str, Any],
                                perception: Dict[str, Any],
                                rationale: List[str]) -> None:
    """把感知阶段的震荡市策略选择带入决策（审计字段 + 震荡 regime 决策理由）。"""
    if not isinstance(decision, dict):
        return
    activity = _coerce_dict(_coerce_dict(perception).get("strategy_activity"))
    rb = _coerce_dict(activity.get("range_bound"))
    if not rb:
        return
    selected = rb.get("selected")
    reason = str(rb.get("reason") or "")
    candidates = rb.get("candidates")
    decision["range_bound_selection"] = {
        "selected": str(selected) if selected else None,
        "reason": reason,
        "candidates": [
            dict(c) for c in (candidates if isinstance(candidates, list) else [])
            if isinstance(c, dict)
        ][:5],
    }
    regime = str(decision.get("market_regime") or "").strip().lower()
    if selected and regime in ("range_bound", "ranging", "range") and isinstance(rationale, list):
        rationale.append(f"震荡市策略选择: {selected}（{reason}）")
