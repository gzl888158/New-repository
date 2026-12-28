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
r277 去毒：
- 纯通知动作（alert_action / allocation_recommendation）不登记样本——它们不改变系统状态；
- 健康度样本不足（health_grade=N/A 或成交数 < min_health_sample）视为「不可测」，
  不再把 0→0 记成 unchanged 污染起效率；
- 汇总仅统计可测样本；历史落盘里的通知类样本与健康度 0→0 零信号样本不计入分母。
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

from ._r292_action_start_closure import is_not_started_item, not_started_record, summarize_action_start

_DEFAULT_WINDOW = 3
_DEFAULT_TOLERANCE = 0.05
_DEFAULT_MIN_SAMPLES = 4
_DEFAULT_LOW_EFFICACY = 0.3
_STRATEGY_ACTIONS = {"reallocate", "strategy_pause", "param_adjust"}
_NOTIFICATION_ACTIONS = frozenset({"alert_action", "allocation_recommendation"})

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
    def _efficacy_min_health_trades(self) -> int:
        try:
            return max(0, int(getattr(self, "min_health_sample", 5) or 0))
        except (TypeError, ValueError):
            return 5
    def _efficacy_metric_value(
        self, perception: Dict[str, Any], metric: str, strategy: Optional[str] = None
    ) -> Optional[float]:
        contrib = perception.get("contribution") or {}
        min_trades = self._efficacy_min_health_trades()
        if metric == "strategy_health":
            item = (contrib.get("strategies") or {}).get(strategy) or {}
            if not isinstance(item, dict):
                return None
            if str(item.get("health_grade") or "").strip().upper() == "N/A":
                return None
            trades = item.get("total_trades")
            if trades is not None and min_trades > 0 and safe_float(trades, 0.0) < min_trades:
                return None
            raw = item.get("health_score")
        elif metric == "portfolio_health":
            if str(contrib.get("overall_health_grade") or "").strip().upper() == "N/A":
                return None
            trades = contrib.get("total_trades")
            if trades is not None and min_trades > 0 and safe_float(trades, 0.0) < min_trades:
                return None
            raw = contrib.get("overall_health_score")
        elif metric == "equity":
            raw = perception.get("equity")
        elif metric == "proxy_feedback":
            proxy = perception.get("proxy_feedback")
            raw = proxy.get("score") if isinstance(proxy, dict) and proxy.get("available") else None
        elif metric.startswith("proxy_"):
            # r283: 按动作目标子指标归因（如 reallocate → proxy_weight_tracking）
            proxy = perception.get("proxy_feedback")
            if isinstance(proxy, dict) and proxy.get("available"):
                raw = (proxy.get("components") or {}).get(metric[len("proxy_"):])
            else:
                raw = None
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
            if str(action.get("type") or "") in _NOTIFICATION_ACTIONS:
                continue
            metric, strategy = self._efficacy_target_metric(action)
            baseline = self._efficacy_metric_value(perception, metric, strategy)
            if baseline is None:
                # r279/r283: 健康度不可测时回退到低成交期代理反馈；
                # 按动作目标选子指标（reallocate/auto/idle → weight_tracking），再兜底整分
                atype = str(action.get("type") or "")
                if atype in ("reallocate", "allocation_auto_action", "idle_cash_deploy"):
                    fallback_metrics = ("proxy_weight_tracking", "proxy_feedback")
                else:
                    fallback_metrics = ("proxy_feedback",)
                for fallback_metric in fallback_metrics:
                    baseline = self._efficacy_metric_value(perception, fallback_metric, None)
                    if baseline is not None:
                        metric, strategy = fallback_metric, None
                        break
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
        unmeasurable = 0
        not_started = 0
        for item in pending:
            if int(cycle) < int(item["due_cycle"]):
                remaining.append(item)
                continue
            if is_not_started_item(item):
                history.append(not_started_record(item, cycle))
                not_started += 1
                continue
            current = self._efficacy_metric_value(
                perception, item["metric"], item.get("strategy")
            )
            if current is None:
                # r277: 到期但健康度不可测（样本不足/N/A）→ 记 unmeasurable 出队，
                # 不再把 0→0 记成 unchanged 或长期占住 pending
                history.append({
                    **item,
                    "current": None,
                    "observed_delta": None,
                    "verdict": "unmeasurable",
                    "measurable": False,
                    "evaluated_cycle": int(cycle),
                })
                unmeasurable += 1
                continue
            verdict = self._efficacy_classify(float(item["baseline"]), current, tolerance)
            history.append({
                **item,
                "current": current,
                "observed_delta": round(current - float(item["baseline"]), 6),
                "verdict": verdict,
                "measurable": True,
                "evaluated_cycle": int(cycle),
            })
            evaluated += 1
        self._efficacy_pending = remaining
        summary = self._efficacy_summary()
        summary.update(evaluated_this_cycle=evaluated, unmeasurable_this_cycle=unmeasurable,
                       not_started_this_cycle=not_started)
        return summary

    @staticmethod
    def _efficacy_sample_measurable(item: Dict[str, Any]) -> bool:
        """样本是否具备因果可测性（r277）：排除通知类、不可测与零信号健康度样本。"""
        if not isinstance(item, dict):
            return False
        if item.get("verdict") == "unmeasurable" or item.get("measurable") is False or is_not_started_item(item):
            return False
        if str(item.get("action_type") or "") in _NOTIFICATION_ACTIONS:
            return False
        metric = str(item.get("metric") or "")
        if metric in ("strategy_health", "portfolio_health"):
            try:
                base = float(item.get("baseline") or 0.0)
                cur = float(item.get("current") or 0.0)
            except (TypeError, ValueError):
                return False
            # 兼容历史落盘（无 measurable 标记）：health 0→0 是样本不足/无健康度
            # 造成的零信号，不计入分母；r277 新评估的样本带 measurable=True 正常计数
            if base == 0.0 and cur == 0.0 and item.get("measurable") is not True:
                return False
        return True

    def _efficacy_summary(self) -> Dict[str, Any]:
        pending, history = self._efficacy_state()
        cfg = self._efficacy_cfg()
        raw_items = list(history)
        items = [item for item in raw_items if self._efficacy_sample_measurable(item)]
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
            "raw_samples": len(raw_items),
            "unmeasurable": len(raw_items) - total,
            "improved": improved,
            "unchanged": total - improved - deteriorated,
            "deteriorated": deteriorated,
            "improvement_rate": round(improved / total, 4) if total else 0.0,
            "pending": len(pending),
            "by_action_type": by_type,
            "execution_closure": summarize_action_start(raw_items),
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
        """起效率过低（告警激活且可测样本≥50）时暂停进攻型动作（如杠杆恢复）。"""
        try:
            summary = self._efficacy_summary()
        except Exception:
            return False
        return bool(summary.get("alert")) and int(summary.get("samples") or 0) >= 50
