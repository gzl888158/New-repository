"""自适应调参闭环 mixin：调参账本、结果归因、自动回滚与冷却期。

设计要点：
- 每次参数调整登记一条实验记录，保存调参前胜率基线；
- 观察窗（新增 ≥8 笔平仓或 ≥6 小时）结束后，用新样本评估效果；
- 胜率较基线恶化超过 10 个百分点时自动回滚并进入冷却期，防止参数震荡；
- 账本与冷却期持久化到 JSON，重启后继续结算，闭环不被打断。

#251 账本闭合契约（本文件是 `min_signal_quality` 的唯一记账出口）：
- **一次实际写入 = 恰好一行账本**，方向（tighten/loosen/flat）、来源、进程 PID 都落盘；
  只有「放宽」才占用胜率观察窗（status=observing），其余登记为 status=receipt，
  回执行不参与 `_should_skip_tuning`，因此不会给实盘新增任何拦截。
- 链条断裂不再静默：写入的 `old` 与前一条 `new` 不一致时记 `chain_gap`，
  并区分「同进程内的未登记写入」与「跨进程/重启回落到 config.yaml 基准」。
- 落盘走原子写：裸 `open(path,"w")` 在 `os.replace` 失败前已截断文件，账本会丢史。
- 留存窗口从 50 行放大到 `LEDGER_RETENTION`，并把被裁掉的行数写进文件本身。
"""
import json
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from loguru import logger

from utils.atomic_writer import atomic_write_json

# 账本留存行数：50 行只覆盖 11-16→11-23，审计轨迹被静默裁掉（#251 实测 45 次写入 0 回执）
LEDGER_RETENTION = 400
# 只有这类参数「变大 = 更严」，方向词才用收紧/放宽；其余用 increase/decrease 免生歧义
_STRICTER_WHEN_RAISED = frozenset({"min_signal_quality"})
# 进入统一回执的信号侧原因（其余 reason 原样入账，不再被丢弃）
_RELAXATION_REASONS = (
    "idle_cash_severity",
    "capital_utilization_engine",
    "restore_initial_threshold",
    "idle_cash_target_reached",
)


def _numeric(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _direction_of(param: str, old: Any, new: Any) -> Optional[str]:
    """把一次写入标成方向，供「账本是否闭合」直接被数出来。"""
    old_val, new_val = _numeric(old), _numeric(new)
    if old_val is None or new_val is None:
        return None
    if new_val == old_val:
        return "flat"
    higher = "tighten" if param in _STRICTER_WHEN_RAISED else "increase"
    lower = "loosen" if param in _STRICTER_WHEN_RAISED else "decrease"
    return higher if new_val > old_val else lower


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
        retention = int(getattr(self, "_tuning_ledger_retention", LEDGER_RETENTION))
        rows = self._tuning_ledger[-retention:]
        dropped = max(0, len(self._tuning_ledger) - retention)
        self._tuning_dropped_rows = max(
            int(getattr(self, "_tuning_dropped_rows", 0) or 0), dropped
        )
        # #251：裸 open(path,"w") 在写中途失败（看板/备份正打开目标文件）会先把文件截断，
        # 账本整份丢史；改走带 WinError 5 有界重试的原子写（#89/#122 同一课）。
        ok = atomic_write_json(
            path,
            {
                "ledger": rows,
                "cooldown": {
                    k: v.isoformat() for k, v in self._tuning_cooldown.items()
                },
                "retention": retention,
                "dropped_rows": self._tuning_dropped_rows,
                "written_at": datetime.now().isoformat(timespec="seconds"),
            },
            indent=1,
        )
        if not ok:
            logger.warning(f"[TUNING-LEDGER] 账本落盘失败，最后 {len(rows)} 行未持久化: {path}")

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
            # #251：恢复窗口必须不小于落盘窗口，否则「已落盘 400 / 重启只认 50」= 静默丢账
            retention = int(state.get("retention") or LEDGER_RETENTION)
            self._tuning_ledger_retention = retention
            self._tuning_dropped_rows = int(state.get("dropped_rows") or 0)
            self._tuning_ledger = [
                x for x in state.get("ledger", []) if isinstance(x, dict)
            ][-retention:]
            self._tuning_cooldown = {}
            for key, val in (state.get("cooldown") or {}).items():
                try:
                    self._tuning_cooldown[key] = datetime.fromisoformat(val)
                except (TypeError, ValueError):
                    continue
        except Exception as e:
            logger.warning(f"Restore tuning ledger error: {e}")

    def _last_ledger_row_for(self, strategy: str, param: str) -> Optional[Dict[str, Any]]:
        """该 (strategy, param) 最近一条账本记录——链条连续性的唯一对照点。"""
        prev = None
        for item in self._tuning_ledger_state():
            if item.get("strategy") == strategy and item.get("param") == param:
                prev = item
        return prev

    def _chain_gap_for(self, strategy: str, param: str, old: Any) -> Optional[Dict[str, Any]]:
        """把「本次声称的 old ≠ 上一条登记的 new」显式记下来，而不是让账本静默断裂。

        kind=restart：跨进程（写入者 PID 变了），阈值多半已回落到 config.yaml 基准；
        kind=unaccounted_write：同进程内存在未走账本的写主，属于 #251 要消灭的对象。
        """
        prev = self._last_ledger_row_for(strategy, param)
        if prev is None:
            return None
        prev_new, observed_old = _numeric(prev.get("new")), _numeric(old)
        if prev_new is None or observed_old is None:
            return None
        if abs(prev_new - observed_old) <= 1e-9:
            return None
        same_process = prev.get("pid") == os.getpid()
        return {
            "prev_new": prev.get("new"),
            "observed_old": old,
            "prev_ts": prev.get("ts"),
            "delta": round(observed_old - prev_new, 6),
            "kind": "unaccounted_write" if same_process else "restart",
        }

    def _record_tuning(
        self,
        strategy: str,
        param: str,
        old: Any,
        new: Any,
        perf: Dict[str, Any],
        reason: str,
        *,
        status: str = "observing",
        note: Optional[str] = None,
        source: Optional[str] = None,
        runtime: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """登记一次参数写入，返回落账的那一行。

        `status="observing"` 才进胜率观察窗（会挡同策略的后续调参，这是既有闭环语义）；
        `status="receipt"` 只做记账，不改任何实盘判定——#251 要求「写一次记一行」，
        但记账本身不得给交易链路新增拦截，所以放宽/收紧/恢复的回执一律走 receipt。
        `source` 显式指定来源；缺省时按 reason 前缀推导（历史调用点保持原语义）。
        """
        self._ensure_tuning_state()
        reason_text = str(reason)
        source = source or (
            "signal_relaxation"
            if reason_text.startswith("signal_relaxation:")
            else "execution_quality"
            if reason_text.startswith("execution_quality:")
            else "optimizer"
            if reason_text.startswith("optimizer:")
            else "auto_recovery"
            if reason_text.startswith("auto_recovery:")
            else "closed_loop"
            if reason_text.startswith("closed_loop:")
            else "auto_tune"
        )
        gap = self._chain_gap_for(strategy, param, old)
        if gap:
            logger.warning(
                f"[TUNING-LEDGER] 链条断裂 {strategy}.{param}: 上一条登记值 "
                f"{gap['prev_new']} → 本次声称起点 {gap['observed_old']} "
                f"({gap['kind']}, delta={gap['delta']}, prev_ts={gap['prev_ts']})"
            )
        entry = {
            "ts": datetime.now().isoformat(),
            "strategy": strategy,
            "param": param,
            "old": old,
            "new": new,
            "reason": reason,
            "source": source,
            "direction": _direction_of(param, old, new),
            "pid": os.getpid(),
            "baseline_win_rate": float(perf.get("win_rate", 0.5) or 0.5),
            "baseline_trades": int(perf.get("total_trades", 0) or 0),
            "status": status,
            "min_trades": 8,
            "max_hours": 6.0,
            "cooldown_hours": 6.0,
        }
        if gap:
            entry["chain_gap"] = gap
        if runtime:
            # #252：账本行不只要说「值被改成什么」，还要说「有没有真的到达运行实例」
            entry["runtime"] = runtime
        if note:
            entry["note"] = note
        self._tuning_ledger.append(entry)
        self._persist_tuning_ledger()
        return entry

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
        entry = self._record_tuning(
            strategy, param, old, new,
            {"win_rate": 0.5, "total_trades": int(metrics.get("samples", 0) or 0)},
            reason,
        )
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
        settled = 0
        # 快照迭代：回滚会追加回执行，直接遍历 self._tuning_ledger 会把新行也卷进来
        for item in list(self._tuning_ledger):
            if item.get("status") != "observing":
                continue
            try:
                started = datetime.fromisoformat(item.get("ts"))
            except (TypeError, ValueError):
                item["status"] = "invalid"
                settled += 1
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
                settled += 1
                continue

            if new_trades >= min_trades and cur_wr < base_wr - 0.10:
                rolled_back_to = item.get("old")
                strategy_cfg[param] = rolled_back_to
                self._apply_single_param_hot_update(strategy, param, rolled_back_to)
                item["status"] = "rolled_back"
                cooldown_h = float(item.get("cooldown_hours", 6.0))
                self._tuning_cooldown[strategy] = now + timedelta(hours=cooldown_h)
                # #251：回滚本身就是一次阈值写入。不补记的话链条末值停留在已被推翻的
                # new 上，下一次登记的 old 就会被误判成「未登记写主」。
                self._record_tuning(
                    strategy, param, item.get("new"), rolled_back_to,
                    {"win_rate": cur_wr, "total_trades": new_trades},
                    f"closed_loop:rollback({item.get('reason')})",
                    status="receipt",
                )
                settled += 1
                logger.warning(
                    f"[CLOSED-LOOP] Rollback {strategy}.{param} "
                    f"{item.get('new')} -> {rolled_back_to}: win_rate "
                    f"{base_wr:.1%} -> {cur_wr:.1%} over {new_trades} new trades "
                    f"(cooldown {cooldown_h:.0f}h)"
                )
            else:
                item["status"] = "confirmed"
                settled += 1
                logger.info(
                    f"[CLOSED-LOOP] Confirm {strategy}.{param}={item.get('new')}: "
                    f"win_rate {base_wr:.1%} -> {cur_wr:.1%} over {new_trades} new trades"
                )
        if settled:
            self._persist_tuning_ledger()

    def _should_skip_tuning(self, strategy: str) -> bool:
        """冷却期内或仍有未结算实验时，跳过对该策略的新调参。"""
        self._ensure_tuning_state()
        cooldown_until = self._tuning_cooldown.get(strategy)
        if cooldown_until and datetime.now() < cooldown_until:
            logger.debug( f"Auto-tune {strategy}: cooldown until {cooldown_until:%H:%M}, skipping" )
            return True
        if any(
            e.get("status") == "observing" and e.get("strategy") == strategy
            for e in self._tuning_ledger
        ):
            logger.debug( f"Auto-tune {strategy}: pending observation window, skipping new adjustment" )
            return True
        return False

    def _track_signal_relaxation_experiment(
        self, strategy: str, old: Any, new: Any, reason: str,
        *, dispatch: Optional[Dict[str, Any]] = None,
    ) -> None:
        """阈值写点的唯一记账出口：写一次 = 记一行（#251 账本闭合契约）。

        - 恢复初始阈值：先关闭未结算的放宽实验，再补记本次写入本身；
        - 有资格的放宽（阈值下调且该策略当前可调参）：仍是唯一的胜率观察窗实验；
        - 其余（收紧、持平、被观察窗挡下的放宽、P3-3 自动恢复）：登记 receipt，
          可审计但不给实盘新增任何 `_should_skip_tuning` 拦截。
        """
        reason_text = str(reason)
        is_relaxation_reason = reason_text in _RELAXATION_REASONS
        if reason_text in ("restore_initial_threshold", "idle_cash_target_reached"):
            self._close_signal_relaxation_experiments(strategy, "closed_restored")
        try:
            old_val = float(old)
            new_val = float(new)
        except (TypeError, ValueError):
            return

        note: Optional[str] = None
        perf: Dict[str, Any] = {}
        eligible_loosen = new_val < old_val and is_relaxation_reason
        if eligible_loosen:
            if self._should_skip_tuning(strategy):
                # 值已被写主改掉，但窗口内有未结算实验 ⇒ 不进观察窗，只留痕
                eligible_loosen = False
                note = "experiment_deferred_pending_window"
            else:
                try:
                    perf = self._analyze_strategy_performance(days=3).get(strategy, {})
                except Exception:
                    perf = {}
        runtime: Optional[Dict[str, Any]] = None
        if isinstance(dispatch, dict):
            runtime = {
                "outcome": str(dispatch.get("outcome") or "<none>"),
                "instance_found": bool(dispatch.get("instance_found")),
                "hot_update_api": bool(dispatch.get("hot_update_api")),
                "attr_before": _numeric(dispatch.get("attr_before")),
                "attr_after": _numeric(dispatch.get("attr_after")),
            }
        self._record_tuning(
            strategy, "min_signal_quality", old_val, new_val, perf,
            reason_text,
            status="observing" if eligible_loosen else "receipt",
            note=note,
            source="signal_relaxation" if is_relaxation_reason else None,
            runtime=runtime,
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
        """对外暴露调参账本与冷却期，供诊断/看板查询。

        `closure` 把「账本是否闭合」做成直接可读的数：行数、断裂数、按来源/方向的分桶。
        """
        self._ensure_tuning_state()
        rows = self._tuning_ledger
        by_source: Dict[str, int] = {}
        by_direction: Dict[str, int] = {}
        gapped = 0
        for item in rows:
            by_source[str(item.get("source"))] = by_source.get(str(item.get("source")), 0) + 1
            key = str(item.get("direction"))
            by_direction[key] = by_direction.get(key, 0) + 1
            if item.get("chain_gap"):
                gapped += 1
        return {
            "ledger": rows[-10:],
            "cooldown": {
                k: v.isoformat() for k, v in self._tuning_cooldown_state().items()
            },
            "closure": {
                "rows": len(rows),
                "gapped": gapped,
                "clean": len(rows) - gapped,
                "by_source": by_source,
                "by_direction": by_direction,
                "dropped_rows": int(getattr(self, "_tuning_dropped_rows", 0) or 0),
            },
        }
