"""执行质量反馈闭环：post_only 入场质量度量 → `grid.entry_post_only` 自动开关。

闭环链路：
1. 度量：入场 post_only 提交被拒 / 被接受 / 成交 / 秒撤重挂 / 部分成交；
2. 决策（滞回 + 最小样本 + 指数退避，避免参数抖动）：
   - 拒单率 > 25% 或成交率 < 10%（样本 ≥ 20）→ 关闭 entry_post_only，
     避免每笔开仓都被交易所拒单、信号白丢；
   - 关闭态按退避周期发起 probe（临时开启收集证据），probe 期拒单率 ≤ 10%
     且成交率 ≥ 20% → 确认开启；否则回退关闭并指数退避（2h → 12h）。
3. 登记：所有切换写入统一调参账本（source=execution_quality，仅审计 + 自有退避，
   不参与胜率回滚，避免与 signal_relaxation / auto_tune 的胜率口径互相覆盖）。
"""
import json
import os
import threading
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from loguru import logger

# 度量窗口（滚动）：只看最近 1 小时内的事件，避免旧行情状态长期污染决策
WINDOW_SEC = 3600.0
# 事件队列上限：防止长时间运行内存膨胀
MAX_EVENTS = 400
# 进入决策所需的最小样本（被接受 + 被拒的提交次数）
MIN_SAMPLES = 20
# probe 期最少样本与最长观察时长（先到者触发结算）
PROBE_MIN_SAMPLES = 5
PROBE_MAX_SEC = 1800.0
# 关闭阈值（滞回上沿）
REJECT_RATE_DISABLE = 0.25
FILL_RATE_DISABLE = 0.10
# 确认开启阈值（滞回下沿，与关闭阈值留出带宽避免抖动）
REJECT_RATE_CONFIRM = 0.10
FILL_RATE_CONFIRM = 0.20
# 首次 probe 前的稳定观察期；失败后的基础退避与上限
BASE_PROBE_DELAY_SEC = 1800.0
BASE_BACKOFF_SEC = 7200.0
MAX_BACKOFF_SEC = 43200.0
# 状态文件有效期：超过 24h 的落盘开关不再覆盖 config.yaml（避免旧状态压过人工修改）
STATE_MAX_AGE_SEC = 86400.0

CORE_METRIC_KEYS = (
    "attempts", "rejects", "fills", "requotes", "partials",
    "samples", "reject_rate", "fill_rate",
)


class ExecutionQualityLoopMixin:
    """执行质量反馈闭环（度量化 + 自动切换 entry_post_only + 统一账本登记）。"""

    # ── 状态初始化与持久化 ─────────────────────────────────────

    def _ensure_exec_quality_state(self) -> None:
        if getattr(self, "_eq_ready", False):
            return
        self._eq_lock = threading.Lock()
        self._eq_events: deque = deque(maxlen=MAX_EVENTS)
        self._eq_attempt_ids: Dict[str, datetime] = {}
        self._eq_mode = "off"
        self._eq_probe_started: Optional[datetime] = None
        self._eq_failures = 0
        self._eq_last_decision: Dict[str, Any] = {}
        self._eq_controller = None
        self._eq_next_probe: Optional[datetime] = None
        self._eq_state_file = None
        self._eq_ready = True

        grid_cfg = self._eq_grid_config()
        if bool((grid_cfg or {}).get("entry_post_only", True)):
            self._eq_mode = "on"
            self._eq_next_probe = None
        else:
            self._eq_next_probe = datetime.now() + timedelta(seconds=BASE_PROBE_DELAY_SEC)
        self._restore_exec_quality_state()

    def _eq_grid_config(self) -> Optional[Dict[str, Any]]:
        cfg = (getattr(self, "config", None) or {}).get("strategies")
        if not isinstance(cfg, dict):
            return None
        grid = cfg.get("grid")
        return grid if isinstance(grid, dict) else None

    def _eq_state_path(self) -> Optional[str]:
        if self._eq_state_file is not None:
            return self._eq_state_file
        db_path = getattr(getattr(self, "sqlite_storage", None), "_db_path", None)
        if not db_path or db_path == ":memory:":
            self._eq_state_file = ""
            return ""
        self._eq_state_file = os.path.join(
            os.path.dirname(db_path), "execution_quality_loop.json"
        )
        return self._eq_state_file

    def _persist_exec_quality_state(self) -> None:
        path = self._eq_state_path()
        if not path:
            return
        grid_cfg = self._eq_grid_config() or {}
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "ts": datetime.now().isoformat(),
                        "mode": self._eq_mode,
                        "entry_post_only": bool(grid_cfg.get("entry_post_only", True)),
                        "probe_started": self._eq_probe_started.isoformat()
                        if self._eq_probe_started else None,
                        "next_probe": self._eq_next_probe.isoformat()
                        if self._eq_next_probe else None,
                        "consecutive_failures": self._eq_failures,
                        "last_decision": self._eq_last_decision,
                    },
                    f,
                    ensure_ascii=False,
                    indent=1,
                )
        except Exception as e:
            logger.debug(f"Persist execution quality state error: {e}")

    def _restore_exec_quality_state(self) -> None:
        """恢复闭环状态：重启后不丢失 probe/退避进度；过期状态不覆盖人工配置。"""
        path = self._eq_state_path()
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                return
            saved_at = datetime.fromisoformat(str(state.get("ts") or ""))
            if (datetime.now() - saved_at).total_seconds() > STATE_MAX_AGE_SEC:
                return
            mode = str(state.get("mode") or "")
            if mode not in ("off", "probe", "on"):
                return
            self._eq_mode = mode
            self._eq_failures = int(state.get("consecutive_failures", 0) or 0)
            self._eq_last_decision = state.get("last_decision") or {}
            for key in ("probe_started", "next_probe"):
                val = state.get(key)
                try:
                    setattr(self, f"_eq_{key}", datetime.fromisoformat(val) if val else None)
                except (TypeError, ValueError):
                    setattr(self, f"_eq_{key}", None)
            target = bool(state.get("entry_post_only", True))
            grid_cfg = self._eq_grid_config()
            if grid_cfg is not None and bool(grid_cfg.get("entry_post_only", True)) != target:
                grid_cfg["entry_post_only"] = target
                logger.info(
                    f"[EXEC-QUALITY] restored entry_post_only={target} (mode={mode})"
                )
        except Exception as e:
            logger.debug(f"Restore execution quality state error: {e}")

    # ── 事件采集（由执行层埋点调用）─────────────────────────────

    def _eq_record(self, kind: str, exchange_order_id: str = "") -> None:
        self._ensure_exec_quality_state()
        now = datetime.now()
        with self._eq_lock:
            self._eq_events.append((now, kind))
            if exchange_order_id:
                self._eq_attempt_ids[exchange_order_id] = now

    def _note_exec_quality_attempt(self, exchange_order_id: str, strategy_name: str) -> None:
        """post_only 入场单被交易所接受（进入 pending 追踪）。"""
        if "grid" not in str(strategy_name or ""):
            return
        self._eq_record("attempt", str(exchange_order_id or ""))

    def _note_exec_quality_reject(self, strategy_name: str, reason: str = "") -> None:
        """post_only 入场单被交易所拒单（穿价 / post-only 拒单）。"""
        if "grid" not in str(strategy_name or ""):
            return
        self._eq_record("reject")
        logger.debug(f"[EXEC-QUALITY] post_only reject recorded: {reason}")

    def _notify_fill_callbacks(self, fill_payload: Dict[str, Any]):
        """成交回执：仅统计“曾提交过的 post_only 入场单”的成交。"""
        try:
            oid = str((fill_payload or {}).get("exchange_order_id") or "")
            with self._eq_lock:
                tracked = bool(oid) and oid in self._eq_attempt_ids
                if tracked:
                    self._eq_attempt_ids.pop(oid, None)
            if tracked and not bool((fill_payload or {}).get("reduce_only")):
                self._eq_record("fill")
        except Exception as e:
            logger.debug(f"[EXEC-QUALITY] fill metric error: {e}")
        return super()._notify_fill_callbacks(fill_payload)

    async def _try_replace_post_only_on_instant_cancel(
        self, exchange_order_id: str, order_info: Dict[str, Any], state: str
    ) -> bool:
        """秒撤重挂成功 → 计入重挂率（纯观测，不参与决策）。"""
        replaced = await super()._try_replace_post_only_on_instant_cancel(
            exchange_order_id, order_info, state
        )
        if replaced:
            self._eq_record("requote")
        return replaced

    async def _handle_partial_fill(self, exchange_order_id, order_info, filled_qty, total_qty, filled_price):
        """部分成交计入度量（纯观测）。"""
        try:
            if not bool((order_info or {}).get("reduce_only")):
                self._eq_record("partial")
        except Exception:
            pass
        return await super()._handle_partial_fill(
            exchange_order_id, order_info, filled_qty, total_qty, filled_price
        )

    # ── 指标与决策 ─────────────────────────────────────────────

    def _eq_prune(self, now: datetime) -> None:
        cutoff = now - timedelta(seconds=WINDOW_SEC)
        while self._eq_events and self._eq_events[0][0] < cutoff:
            self._eq_events.popleft()
        for oid, ts in list(self._eq_attempt_ids.items()):
            if ts < cutoff:
                self._eq_attempt_ids.pop(oid, None)

    def _eq_stats(self, since: Optional[datetime] = None) -> Dict[str, Any]:
        now = datetime.now()
        with self._eq_lock:
            self._eq_prune(now)
            window_start = since or (now - timedelta(seconds=WINDOW_SEC))
            events = [(ts, kind) for ts, kind in self._eq_events if ts >= window_start]
        attempts = sum(1 for _, k in events if k == "attempt")
        rejects = sum(1 for _, k in events if k == "reject")
        fills = sum(1 for _, k in events if k == "fill")
        requotes = sum(1 for _, k in events if k == "requote")
        partials = sum(1 for _, k in events if k == "partial")
        samples = attempts + rejects
        return {
            "attempts": attempts,
            "rejects": rejects,
            "fills": fills,
            "requotes": requotes,
            "partials": partials,
            "samples": samples,
            "reject_rate": round(rejects / samples, 4) if samples else 0.0,
            "fill_rate": round(fills / attempts, 4) if attempts else 0.0,
        }

    def _eq_apply(self, new_value: bool, reason_tag: str, metrics: Dict[str, Any]) -> None:
        """切换 entry_post_only，并登记到统一调参账本（审计型）。"""
        grid_cfg = self._eq_grid_config()
        if grid_cfg is None:
            return
        old_value = bool(grid_cfg.get("entry_post_only", True))
        if old_value == new_value:
            return
        grid_cfg["entry_post_only"] = new_value
        self._eq_last_decision = {
            "ts": datetime.now().isoformat(),
            "param": "entry_post_only",
            "old": old_value,
            "new": new_value,
            "reason": reason_tag,
            "metrics": {k: metrics.get(k) for k in CORE_METRIC_KEYS},
        }
        logger.warning(
            f"[EXEC-QUALITY] entry_post_only {old_value} -> {new_value} "
            f"({reason_tag}; samples={metrics.get('samples')} "
            f"reject={metrics.get('reject_rate'):.1%} fill={metrics.get('fill_rate'):.1%})"
        )
        controller = self._eq_controller
        if controller is not None and hasattr(controller, "record_execution_quality_tuning"):
            try:
                controller.record_execution_quality_tuning(
                    "grid", "entry_post_only", old_value, new_value, metrics,
                    f"execution_quality:{reason_tag}",
                )
            except Exception as e:
                logger.debug(f"[EXEC-QUALITY] ledger record error: {e}")
        self._persist_exec_quality_state()

    def _eq_start_probe(self, now: datetime, metrics: Dict[str, Any]) -> None:
        self._eq_apply(True, "probe_start", metrics)
        self._eq_mode = "probe"
        self._eq_probe_started = now
        self._eq_next_probe = None
        self._persist_exec_quality_state()

    def _eq_finish_probe(self, now: datetime) -> None:
        started = self._eq_probe_started or now
        probe_stats = self._eq_stats(since=started)
        elapsed = (now - started).total_seconds()
        if probe_stats["samples"] < PROBE_MIN_SAMPLES and elapsed < PROBE_MAX_SEC:
            return
        healthy = (
            probe_stats["samples"] >= PROBE_MIN_SAMPLES
            and probe_stats["reject_rate"] <= REJECT_RATE_CONFIRM
            and probe_stats["fill_rate"] >= FILL_RATE_CONFIRM
        )
        if healthy:
            self._eq_mode = "on"
            self._eq_failures = 0
            self._eq_probe_started = None
            self._eq_next_probe = None
            logger.info(
                f"[EXEC-QUALITY] probe confirmed: reject={probe_stats['reject_rate']:.1%} "
                f"fill={probe_stats['fill_rate']:.1%} samples={probe_stats['samples']}"
            )
        else:
            self._eq_failures += 1
            delay = min(BASE_BACKOFF_SEC * (2 ** (self._eq_failures - 1)), MAX_BACKOFF_SEC)
            self._eq_apply(False, "probe_failed", probe_stats)
            self._eq_mode = "off"
            self._eq_probe_started = None
            self._eq_next_probe = now + timedelta(seconds=delay)
            logger.warning(
                f"[EXEC-QUALITY] probe failed: reject={probe_stats['reject_rate']:.1%} "
                f"fill={probe_stats['fill_rate']:.1%} samples={probe_stats['samples']} "
                f"(next probe in {delay / 3600:.1f}h)"
            )
        self._persist_exec_quality_state()

    async def _reconcile_positions(self):
        """复用对账周期（reconciliation_interval）作为闭环评估心跳。"""
        result = await super()._reconcile_positions()
        try:
            self._evaluate_execution_quality_loop()
        except Exception as e:
            logger.debug(f"[EXEC-QUALITY] evaluate error: {e}")
        return result

    def _evaluate_execution_quality_loop(self) -> None:
        """执行质量 → 参数决策：开启态监控关闭；关闭态到期发起 probe。"""
        self._ensure_exec_quality_state()
        grid_cfg = self._eq_grid_config()
        if grid_cfg is None:
            return
        now = datetime.now()
        enabled = bool(grid_cfg.get("entry_post_only", True))

        if self._eq_mode == "probe":
            self._eq_finish_probe(now)
            return

        if not enabled:
            if self._eq_next_probe and now >= self._eq_next_probe:
                self._eq_start_probe(now, self._eq_stats())
            return

        stats = self._eq_stats()
        if stats["samples"] < MIN_SAMPLES:
            return
        if (stats["reject_rate"] > REJECT_RATE_DISABLE
                or stats["fill_rate"] < FILL_RATE_DISABLE):
            delay = min(
                BASE_BACKOFF_SEC * (2 ** max(self._eq_failures, 0)),
                MAX_BACKOFF_SEC,
            )
            self._eq_apply(False, "post_only_reject", stats)
            self._eq_mode = "off"
            self._eq_failures += 1
            self._eq_next_probe = now + timedelta(seconds=delay)
            logger.warning(
                f"[EXEC-QUALITY] entry_post_only disabled: reject={stats['reject_rate']:.1%} "
                f"fill={stats['fill_rate']:.1%} samples={stats['samples']} "
                f"(retry probe in {delay / 3600:.1f}h)"
            )
            self._persist_exec_quality_state()

    def set_adaptive_controller(self, controller) -> None:
        """注入自适应控制器（统一调参账本宿主）；缺失时仅本地状态生效。"""
        self._ensure_exec_quality_state()
        self._eq_controller = controller

    def get_execution_quality_loop_status(self) -> Dict[str, Any]:
        """对外暴露闭环状态，供诊断/看板查询。"""
        self._ensure_exec_quality_state()
        grid_cfg = self._eq_grid_config() or {}
        return {
            "mode": self._eq_mode,
            "entry_post_only": bool(grid_cfg.get("entry_post_only", True)),
            "metrics": self._eq_stats(),
            "probe_started": self._eq_probe_started.isoformat()
            if self._eq_probe_started else None,
            "next_probe": self._eq_next_probe.isoformat()
            if getattr(self, "_eq_next_probe", None) else None,
            "consecutive_failures": self._eq_failures,
            "last_decision": self._eq_last_decision,
            "ledger_wired": self._eq_controller is not None,
        }

    def get_execution_stats(self) -> Dict[str, Any]:
        """把执行质量度量并入统一执行统计，保证可观测性。"""
        stats = super().get_execution_stats()
        try:
            self._ensure_exec_quality_state()
            stats["execution_quality"] = self._eq_stats()
            stats["execution_quality_loop"] = {
                "mode": self._eq_mode,
                "entry_post_only": bool((self._eq_grid_config() or {}).get("entry_post_only", True)),
                "next_probe": self._eq_next_probe.isoformat()
                if getattr(self, "_eq_next_probe", None) else None,
            }
        except Exception as e:
            logger.debug(f"[EXEC-QUALITY] stats merge error: {e}")
        return stats
