"""动作效果闭环（action efficacy / credit assignment）
=====================================================
补齐「派发成功 ≠ 动作起效」的缺口：

  1. 每个周期动作生成后登记基线：动作类型、目标策略、评估指标与基线值；
  2. 经过 eval_window_cycles 个周期，用同一指标对比，判定
     improved / unchanged / deteriorated；
  3. 汇总各动作类型的起效率，写入 decision_report["efficacy"]，
     并由诊断消费（action_inefficacy 告警）。

指标优先级：策略级动作 → strategy_health；组合级动作 → portfolio_health。
状态保存在内存并随 report 落盘（v1 不跨重启恢复 pending 队列）。

配置（agi_orchestrator.action_efficacy）：
  enabled: true
  eval_window_cycles: 3
  tolerance: 0.05            # 相对变化阈值
  min_samples: 4             # 诊断告警最小样本
  low_efficacy_threshold: 0.3
"""
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from utils.helpers import safe_float

_DEFAULT_WINDOW = 3
_DEFAULT_TOLERANCE = 0.05
_DEFAULT_MIN_SAMPLES = 4
_DEFAULT_LOW_EFFICACY = 0.3
_STRATEGY_ACTIONS = {"reallocate", "strategy_pause", "param_adjust"}


class ActionEfficacyMixin:
    # ── 配置与状态 ──────────────────────────────────────────

    def _efficacy_cfg(self) -> Dict[str, Any]:
        root = getattr(self, "config", None) or {}
        agi_cfg = root.get("agi_orchestrator") or {}
        cfg = agi_cfg.get("action_efficacy")
        return cfg if isinstance(cfg, dict) else {}

    def _efficacy_enabled(self) -> bool:
        return bool(self._efficacy_cfg().get("enabled", True))

    def _efficacy_state(self) -> Tuple[deque, deque]:
        if not hasattr(self, "_efficacy_pending"):
            self._efficacy_pending = deque(maxlen=300)
            self._efficacy_history = deque(maxlen=300)
        return self._efficacy_pending, self._efficacy_history

    # ── 指标抽取与判定 ──────────────────────────────────────

    def _efficacy_metric_value(
        self, perception: Dict[str, Any], metric: str, strategy: Optional[str] = None
    ) -> Optional[float]:
        contrib = perception.get("contribution") or {}
        if metric == "strategy_health":
            item = (contrib.get("strategies") or {}).get(strategy) or {}
            raw = item.get("health_score")
        elif metric == "portfolio_health":
            raw = contrib.get("overall_health_score")
        elif metric == "equity":
            raw = perception.get("equity")
        else:
            raw = None
        try:
            return None if raw is None else float(raw)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _efficacy_target_metric(action: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        atype = str(action.get("type") or "")
        strategy = action.get("strategy")
        if strategy and atype in _STRATEGY_ACTIONS:
            return "strategy_health", str(strategy)
        return "portfolio_health", None

    @staticmethod
    def _efficacy_classify(baseline: float, current: float, tolerance: float) -> str:
        if baseline == 0:
            ratio = 0.0 if current == 0 else (1.0 if current > 0 else -1.0)
        else:
            ratio = (current - baseline) / abs(baseline)
        if ratio > tolerance:
            return "improved"
        if ratio < -tolerance:
            return "deteriorated"
        return "unchanged"

    # ── 登记 / 评估 / 汇总 ──────────────────────────────────

    def _efficacy_register(
        self,
        actions: Optional[List[Dict[str, Any]]],
        perception: Dict[str, Any],
        cycle: int,
        decision_id: str = "",
    ) -> int:
        if not self._efficacy_enabled():
            return 0
        pending, _ = self._efficacy_state()
        window = max(1, int(self._efficacy_cfg().get("eval_window_cycles", _DEFAULT_WINDOW)))
        registered = 0
        for action in actions or []:
            if not isinstance(action, dict):
                continue
            metric, strategy = self._efficacy_target_metric(action)
            baseline = self._efficacy_metric_value(perception, metric, strategy)
            if baseline is None:
                continue
            pending.append({
                "cycle": int(cycle),
                "due_cycle": int(cycle) + window,
                "decision_id": str(decision_id),
                "action_type": str(action.get("type") or "unknown"),
                "strategy": strategy,
                "metric": metric,
                "baseline": baseline,
                "detail": str(action.get("action") or action.get("detail") or "")[:120],
            })
            registered += 1
        return registered

    def _efficacy_evaluate(self, perception: Dict[str, Any], cycle: int) -> Dict[str, Any]:
        if not self._efficacy_enabled():
            return {}
        pending, history = self._efficacy_state()
        cfg = self._efficacy_cfg()
        tolerance = safe_float(cfg.get("tolerance", _DEFAULT_TOLERANCE), _DEFAULT_TOLERANCE)
        tolerance = tolerance if tolerance >= 0 else _DEFAULT_TOLERANCE
        remaining: deque = deque(maxlen=pending.maxlen or 300)
        evaluated = 0
        for item in pending:
            if int(cycle) < int(item["due_cycle"]):
                remaining.append(item)
                continue
            current = self._efficacy_metric_value(
                perception, item["metric"], item.get("strategy")
            )
            if current is None:
                remaining.append(item)
                continue
            verdict = self._efficacy_classify(float(item["baseline"]), current, tolerance)
            history.append({
                **item,
                "current": current,
                "observed_delta": round(current - float(item["baseline"]), 6),
                "verdict": verdict,
                "evaluated_cycle": int(cycle),
            })
            evaluated += 1
        self._efficacy_pending = remaining
        summary = self._efficacy_summary()
        summary["evaluated_this_cycle"] = evaluated
        return summary

    def _efficacy_summary(self) -> Dict[str, Any]:
        pending, history = self._efficacy_state()
        cfg = self._efficacy_cfg()
        items = list(history)
        by_type: Dict[str, Dict[str, Any]] = {}
        for item in items:
            bucket = by_type.setdefault(
                item["action_type"],
                {"total": 0, "improved": 0, "unchanged": 0, "deteriorated": 0},
            )
            bucket["total"] += 1
            bucket[item["verdict"]] = bucket.get(item["verdict"], 0) + 1
        for bucket in by_type.values():
            bucket["improvement_rate"] = (
                round(bucket["improved"] / bucket["total"], 4) if bucket["total"] else 0.0
            )
        total = len(items)
        improved = sum(1 for item in items if item["verdict"] == "improved")
        deteriorated = sum(1 for item in items if item["verdict"] == "deteriorated")
        summary: Dict[str, Any] = {
            "samples": total,
            "improved": improved,
            "unchanged": total - improved - deteriorated,
            "deteriorated": deteriorated,
            "improvement_rate": round(improved / total, 4) if total else 0.0,
            "pending": len(pending),
            "by_action_type": by_type,
            "alert": False,
        }
        min_samples = int(cfg.get("min_samples", _DEFAULT_MIN_SAMPLES))
        threshold = safe_float(
            cfg.get("low_efficacy_threshold", _DEFAULT_LOW_EFFICACY), _DEFAULT_LOW_EFFICACY
        )
        if total >= min_samples and summary["improvement_rate"] < threshold:
            summary["alert"] = True
            summary["alert_level"] = "warning" if improved > 0 else "critical"
            summary["message"] = (
                f"动作起效率偏低 {summary['improvement_rate']:.0%}"
                f"（{improved}/{total} 改善，阈值 {threshold:.0%}）"
            )
        return summary

    def _efficacy_growth_suppressed(self) -> bool:
        """起效率过低（告警激活且样本≥50）时暂停进攻型动作（如杠杆恢复）。"""
        try:
            summary = self._efficacy_summary()
        except Exception:
            return False
        return bool(summary.get("alert")) and int(summary.get("samples") or 0) >= 50
