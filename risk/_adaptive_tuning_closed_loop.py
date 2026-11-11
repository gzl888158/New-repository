"""自适应调参闭环 mixin：调参账本、结果归因、自动回滚与冷却期。

设计要点：
- 每次参数调整登记一条实验记录，保存调参前胜率基线；
- 观察窗（新增 ≥8 笔平仓或 ≥6 小时）结束后，用新样本评估效果；
- 胜率较基线恶化超过 10 个百分点时自动回滚并进入冷却期，防止参数震荡；
- 账本与冷却期持久化到 JSON，重启后继续结算，闭环不被打断。
"""
import json
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from loguru import logger


class AdaptiveTuningClosedLoopMixin:
    """调参闭环能力，供 AdaptiveController 组合使用。"""

    def _ensure_tuning_state(self) -> None:
        if not hasattr(self, "_tuning_ledger"):
            self._tuning_ledger: List[Dict[str, Any]] = []
            self._tuning_cooldown: Dict[str, datetime] = {}
            self._restore_tuning_ledger()

    def _tuning_ledger_state(self) -> List[Dict[str, Any]]:
        self._ensure_tuning_state()
        return self._tuning_ledger

    def _tuning_cooldown_state(self) -> Dict[str, datetime]:
        self._ensure_tuning_state()
        return self._tuning_cooldown

    def _tuning_ledger_path_value(self) -> Optional[str]:
        """账本路径：与交易库同目录；内存库或其他非文件库则不持久化。"""
        if hasattr(self, "_tuning_ledger_path_cache"):
            return self._tuning_ledger_path_cache
        db_path = getattr(getattr(self, "sqlite_storage", None), "_db_path", None)
        path = (
            os.path.join(os.path.dirname(db_path), "adaptive_tuning_ledger.json")
            if db_path and db_path != ":memory:"
            else None
        )
        self._tuning_ledger_path_cache = path
        return path

    def _persist_tuning_ledger(self) -> None:
        path = self._tuning_ledger_path_value()
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "ledger": self._tuning_ledger[-50:],
                        "cooldown": {
                            k: v.isoformat() for k, v in self._tuning_cooldown.items()
                        },
                    },
                    f,
                    ensure_ascii=False,
                    indent=1,
                )
        except Exception as e:
            logger.debug(f"Persist tuning ledger error: {e}")

    def _restore_tuning_ledger(self) -> None:
        """重启后恢复未结算实验与冷却期，避免闭环被重启打断。"""
        path = self._tuning_ledger_path_value()
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                return
            self._tuning_ledger = [
                x for x in state.get("ledger", []) if isinstance(x, dict)
            ][-50:]
            self._tuning_cooldown = {}
            for key, val in (state.get("cooldown") or {}).items():
                try:
                    self._tuning_cooldown[key] = datetime.fromisoformat(val)
                except (TypeError, ValueError):
                    continue
        except Exception as e:
            logger.debug(f"Restore tuning ledger error: {e}")

    def _record_tuning(
        self,
        strategy: str,
        param: str,
        old: Any,
        new: Any,
        perf: Dict[str, Any],
        reason: str,
    ) -> None:
        """登记一次调参实验，记录调参前基线供后续归因评估。"""
        self._ensure_tuning_state()
        reason_text = str(reason)
        source = (
            "signal_relaxation"
            if reason_text.startswith("signal_relaxation:")
            else "execution_quality"
            if reason_text.startswith("execution_quality:")
            else "optimizer"
            if reason_text.startswith("optimizer:")
            else "auto_tune"
        )
        self._tuning_ledger.append(
            {
                "ts": datetime.now().isoformat(),
                "strategy": strategy,
                "param": param,
                "old": old,
                "new": new,
                "reason": reason,
                "source": source,
                "baseline_win_rate": float(perf.get("win_rate", 0.5) or 0.5),
                "baseline_trades": int(perf.get("total_trades", 0) or 0),
                "status": "observing",
                "min_trades": 8,
                "max_hours": 6.0,
                "cooldown_hours": 6.0,
            }
        )
        self._persist_tuning_ledger()

    def record_execution_quality_tuning(
        self,
        strategy: str,
        param: str,
        old: Any,
        new: Any,
        metrics: Dict[str, Any],
        reason: str,
    ) -> None:
        """登记执行质量驱动的调整（审计型）：执行层度量口径与胜率口径解耦。

        执行质量条目自带 reject_rate / fill_rate 指标，回滚由执行层的 probe/退避
        自行负责，故直接标记 status=audit，不进入胜率观察窗，也不阻塞其他调参。
        """
        self._ensure_tuning_state()
        self._record_tuning(
            strategy, param, old, new,
            {"win_rate": 0.5, "total_trades": int(metrics.get("samples", 0) or 0)},
            reason,
        )
        if not self._tuning_ledger:
            return
        entry = self._tuning_ledger[-1]
        entry["status"] = "audit"
        entry["audit_only"] = True
        entry["metrics"] = {
            k: metrics.get(k)
            for k in (
                "attempts", "rejects", "fills", "requotes", "partials",
                "samples", "reject_rate", "fill_rate",
            )
        }
        self._persist_tuning_ledger()

    def _count_trades_since(self, strategy: str, since: datetime) -> int:
        """统计调参后新增的已平仓样本数，作为观察窗评估依据。"""
        try:
            records = self.sqlite_storage.get_trade_records(
                strategy_name=strategy, limit=200
            )
        except Exception:
            return 0
        count = 0
        for r in records:
            if r.get("status") != "closed":
                continue
            close_time = r.get("close_time")
            if isinstance(close_time, str):
                try:
                    close_time = datetime.fromisoformat(close_time)
                except (TypeError, ValueError):
                    continue
            if isinstance(close_time, datetime) and close_time >= since:
                count += 1
        return count

    def _apply_single_param_hot_update(
        self, strategy: str, param: str, value: Any
    ) -> None:
        """把回滚后的参数即时下发到策略实例，避免等下一轮配置同步。"""
        optimizer = getattr(self, "_strategy_optimizer", None)
        instances = getattr(optimizer, "_strategy_instances", {}) if optimizer else {}
        instance = instances.get(strategy) if isinstance(instances, dict) else None
        if instance is None or not hasattr(instance, "apply_param_update"):
            return
        try:
            instance.apply_param_update({param: value})
        except Exception as e:
            logger.debug(f"Hot update rollback {strategy}.{param} failed: {e}")

    def _evaluate_pending_tunings(
        self, perf_map: Dict[str, Dict[str, Any]]
    ) -> None:
        """观察窗结束后评估调参效果：显著恶化则回滚并进入冷却期。"""
        self._ensure_tuning_state()
        now = datetime.now()
        for item in self._tuning_ledger:
            if item.get("status") != "observing":
                continue
            try:
                started = datetime.fromisoformat(item.get("ts"))
            except (TypeError, ValueError):
                item["status"] = "invalid"
                continue
            strategy = item.get("strategy")
            param = item.get("param")
            new_trades = self._count_trades_since(strategy, started)
            elapsed_h = (now - started).total_seconds() / 3600.0
            min_trades = int(item.get("min_trades", 8))
            if new_trades < min_trades and elapsed_h < float(
                item.get("max_hours", 6.0)
            ):
                continue

            cur_wr = float(
                (perf_map.get(strategy) or {}).get("win_rate", 0.5) or 0.5
            )
            base_wr = float(item.get("baseline_win_rate", 0.5) or 0.5)
            strategy_cfg = self.config.get("strategies", {}).get(strategy)
            if not isinstance(strategy_cfg, dict):
                item["status"] = "invalid"
                continue

            if new_trades >= min_trades and cur_wr < base_wr - 0.10:
                strategy_cfg[param] = item.get("old")
                self._apply_single_param_hot_update(strategy, param, item.get("old"))
                item["status"] = "rolled_back"
                cooldown_h = float(item.get("cooldown_hours", 6.0))
                self._tuning_cooldown[strategy] = now + timedelta(hours=cooldown_h)
                logger.warning(
                    f"[CLOSED-LOOP] Rollback {strategy}.{param} "
                    f"{item.get('new')} -> {item.get('old')}: win_rate "
                    f"{base_wr:.1%} -> {cur_wr:.1%} over {new_trades} new trades "
                    f"(cooldown {cooldown_h:.0f}h)"
                )
            else:
                item["status"] = "confirmed"
                logger.info(
                    f"[CLOSED-LOOP] Confirm {strategy}.{param}={item.get('new')}: "
                    f"win_rate {base_wr:.1%} -> {cur_wr:.1%} over {new_trades} new trades"
                )
        self._persist_tuning_ledger()

    def _should_skip_tuning(self, strategy: str) -> bool:
        """冷却期内或仍有未结算实验时，跳过对该策略的新调参。"""
        self._ensure_tuning_state()
        cooldown_until = self._tuning_cooldown.get(strategy)
        if cooldown_until and datetime.now() < cooldown_until:
            logger.debug(
                f"Auto-tune {strategy}: cooldown until {cooldown_until:%H:%M}, skipping"
            )
            return True
        if any(
            e.get("status") == "observing" and e.get("strategy") == strategy
            for e in self._tuning_ledger
        ):
            logger.debug(
                f"Auto-tune {strategy}: pending observation window, skipping new adjustment"
            )
            return True
        return False

    def _track_signal_relaxation_experiment(
        self, strategy: str, old: Any, new: Any, reason: str
    ) -> None:
        """把信号放宽接入统一账本：放宽与自动调优共享同一实验闭环。

        - 仅对"降低阈值"的放宽登记实验；
        - 恢复初始阈值时，关闭该策略未结算的放宽实验；
        - 同策略已有未结算实验（无论来源）时不重复登记。
        """
        if reason in ("restore_initial_threshold", "idle_cash_target_reached"):
            self._close_signal_relaxation_experiments(strategy, "closed_restored")
            return
        if reason not in ("idle_cash_severity", "capital_utilization_engine"):
            return
        try:
            old_val = float(old)
            new_val = float(new)
        except (TypeError, ValueError):
            return
        if new_val >= old_val:
            return
        if self._should_skip_tuning(strategy):
            return
        try:
            perf = self._analyze_strategy_performance(days=3).get(strategy, {})
        except Exception:
            perf = {}
        self._record_tuning(
            strategy, "min_signal_quality", old_val, new_val, perf,
            f"signal_relaxation:{reason}",
        )

    def _close_signal_relaxation_experiments(self, strategy: str, status: str) -> None:
        """关闭该策略仍在观察中的信号放宽实验（阈值已由系统自行恢复）。"""
        self._ensure_tuning_state()
        closed = 0
        for item in self._tuning_ledger:
            if (
                item.get("status") == "observing"
                and item.get("strategy") == strategy
                and item.get("source") == "signal_relaxation"
            ):
                item["status"] = status
                closed += 1
        if closed:
            self._persist_tuning_ledger()
            logger.debug(
                f"[CLOSED-LOOP] Signal relaxation experiment closed ({status}) "
                f"for {strategy} (x{closed})"
            )

    def _blocked_by_tuning_closed_loop(
        self, strategy: str, current: Any, target: float
    ) -> bool:
        """放宽（阈值下调）在冷却期或存在未结算实验时应被阻止，避免双写覆盖。"""
        if current is None:
            return False
        try:
            if float(target) >= float(current):
                return False
        except (TypeError, ValueError):
            return False
        return self._should_skip_tuning(strategy)

    def get_tuning_status(self) -> Dict[str, Any]:
        """对外暴露调参账本与冷却期，供诊断/看板查询。"""
        return {
            "ledger": self._tuning_ledger_state()[-10:],
            "cooldown": {
                k: v.isoformat() for k, v in self._tuning_cooldown_state().items()
            },
        }
