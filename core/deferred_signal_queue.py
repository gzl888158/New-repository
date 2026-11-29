"""待授权信号持久队列 DeferredSignalQueue（台账#389，第 86 轮）
=============================================================

= 为什么存在 =
运营者 11-26 的链路第 2 步写的是：其余闸门全过、但没有有效授权窗口时，信号**入持久队列**、
告警、等待授权。今天的行为不是这样——`services/signal_processor.py:1687` 把 L0 拦截的信号
送进 `_push_dead_letter`，而那是**一个内存列表（上限 100，重启即丢）**，且全仓没有任何
消费方（`get_dead_letters` / `replay_dead_letter` 零调用者）。也就是说：

  · 熔断期间的信号既没有留下来，也没有留痕；
  · 运营者事后下发窗口时，系统里已经没有东西可以放了——只能等下一个信号碰巧再来；
  · 「为什么这段时间没出单」在磁盘上无法回答。

本模块把这条改成可举证的持久队列：一个信号 = 一行 JSONL（push / 状态迁移各一行），
状态词表封闭，重启后从磁盘重建，窗口打开时按**新鲜度**消费，过期的当场标 expired。
无授权窗口时由调度环有界清理，`push()` 前也先清理，避免陈旧条目永久占满上限、把新信号
挤成 `voided_overflow`（#485）。

= 三条判据 =
1. **落盘优先**：`push()` 写不进磁盘就返回 None，调用方按「没排上队」处理（宁可丢信号，
   也不留一个无法审计、可能被重复消费的执行凭据）。
2. **消费要重过全链**：队列只负责「留下并按时交出」，放行判断永远在下游
   `signal_processor._process_signal` 的闸门里重新发生——排了 90 秒的旧信号不能靠
   排队时的结论下单。
3. **有界**：`push()` 先按 `DEFAULT_DRAIN_LIMIT` 清理最旧陈旧条目，再用
   `max_entries` 截断最旧的 queued（标 `voided_overflow` 并留行），文件超过
   `rotation_bytes` 折叠成「仅活跃条目 + 一行 rotation 记录」。无界增长的状态文件
   在这套系统里已经是第 N 次事故源（`control_audit.jsonl` 同理，见 #390）。

信号载荷用 `signal` 字段整份存下（重放需要原物），但 `signal_id` 在**入队时**去重：
同一个 5 秒桶内的同一 (symbol, strategy, direction) 只会占一个位置。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

NAME = "deferred_signals.jsonl"

#: 状态词表（封闭）。每条迁移都要落一行，事后能回答「这个信号最后怎么没的」。
ENTRY_STATES: tuple = ("queued", "dispatched", "expired", "denied", "voided_overflow",
                       "voided_restart")

DEFAULT_MAX_ENTRIES = 500
DEFAULT_MAX_AGE_S = 120.0
DEFAULT_ROTATION_BYTES = 2_000_000
DEFAULT_DRAIN_LIMIT = 10

__all__ = ["NAME", "ENTRY_STATES", "DeferredSignalQueue", "default_queue_path"]


def default_queue_path(path: Optional[str] = None) -> Optional[str]:
    """默认 = 仓库 `data/deferred_signals.jsonl`；pytest 会话里返回 None（#338 同族）。"""
    from utils.status_file import default_data_path

    if path:
        return os.path.abspath(path)
    return default_data_path(NAME)


class DeferredSignalQueue:
    """L0 拦截信号的持久队列（append-only JSONL + 内存索引 + 重启重建）。"""

    def __init__(self, path: Optional[str] = None, max_entries: int = DEFAULT_MAX_ENTRIES,
                 max_age_s: float = DEFAULT_MAX_AGE_S, audit=None,
                 rotation_bytes: int = DEFAULT_ROTATION_BYTES):
        self._path = path
        self._max_entries = max(1, int(max_entries or DEFAULT_MAX_ENTRIES))
        self._max_age_s = float(max_age_s if max_age_s and max_age_s > 0 else DEFAULT_MAX_AGE_S)
        self._rotation_bytes = max(4096, int(rotation_bytes or DEFAULT_ROTATION_BYTES))
        self._audit = audit
        self._lock = threading.RLock()
        self._index: Dict[str, Dict[str, Any]] = {}
        self._counters = {"pushed": 0, "dispatched": 0, "expired": 0, "denied": 0,
                          "voided_overflow": 0, "push_failed": 0, "rotations": 0,
                          "by_verdict": {}}
        self._loaded = False

    # ── 路径 / 落盘 ───────────────────────────────────────
    def resolved_path(self) -> Optional[str]:
        return default_queue_path(self._path)

    def _append_line(self, row: Dict[str, Any]) -> bool:
        target = self.resolved_path()
        if target is None:
            logger.warning("[DEFER-QUEUE] 测试会话禁写默认路径，本次未落盘（#338）")
            return False
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            line = json.dumps(row, ensure_ascii=False, default=str)
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            return True
        except Exception as e:
            logger.error(f"[DEFER-QUEUE] 落盘失败（判据 1：不落盘就不算排队）: {e}")
            self._counters["push_failed"] += 1
            return False

    def _rotate_if_needed(self) -> None:
        target = self.resolved_path()
        if not target:
            return
        try:
            size = os.path.getsize(target)
        except OSError:
            return
        if size <= self._rotation_bytes:
            return
        rows: List[str] = []
        for entry in list(self._index.values()):
            if entry.get("state") == "queued":
                rows.append(json.dumps({"ts": datetime.now().isoformat(), "event": "push",
                                        **entry}, ensure_ascii=False, default=str))
        rows.append(json.dumps({"ts": datetime.now().isoformat(), "event": "rotation",
                                "old_bytes": size, "kept": len(rows),
                                "dropped": "history_pruned"}, ensure_ascii=False))
        try:
            tmp = target + ".rotating"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(rows) + "\n")
            os.replace(tmp, target)
            self._counters["rotations"] += 1
            logger.info(f"[DEFER-QUEUE] 队列折叠 {size}B → {len(rows)} 行（活跃条目保留）")
        except Exception as e:
            logger.error(f"[DEFER-QUEUE] 折叠失败（不影响在内存里的索引）: {e}")

    # ── 启动重建 ──────────────────────────────────────────
    def load(self) -> int:
        """从磁盘尾部重放事件，重建「仍在等待授权」的条目。"""
        target = self.resolved_path()
        with self._lock:
            self._index = {}
            if not target or not os.path.exists(target):
                self._loaded = True
                return 0
            try:
                size = os.path.getsize(target)
                with open(target, "rb") as fh:
                    if size > self._rotation_bytes:
                        fh.seek(size - self._rotation_bytes)
                        fh.readline()   # 丢掉半行
                    lines = fh.read().decode("utf-8", errors="replace").splitlines()
            except Exception as e:
                logger.error(f"[DEFER-QUEUE] 重建失败（按空队列处理，绝不凭空放行）: {e}")
                self._loaded = True
                return 0
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                eid = str(row.get("entry_id") or "")
                if not eid:
                    continue
                if row.get("event") == "push":
                    self._index[eid] = {k: v for k, v in row.items()
                                        if k not in ("event", "ts")}
                    self._index[eid]["entry_id"] = eid
                elif row.get("event") == "state":
                    ent = self._index.get(eid)
                    if ent is not None:
                        ent["state"] = str(row.get("state") or ent.get("state"))
                        ent["updated_at"] = row.get("ts")
                        ent["detail"] = row.get("detail", ent.get("detail", ""))
            queued = [e for e in self._index.values() if e.get("state") == "queued"]
            self._loaded = True
        if queued:
            logger.warning(f"[DEFER-QUEUE] 重启重建：仍有 {len(queued)} 条信号在等授权")
        return len(queued)

    # ── 入队 ─────────────────────────────────────────────
    def push(self, signal_dict: Dict[str, Any], *, verdict: str, reason: str = "",
             window_id: str = "", request_id: str = "",
             now: Optional[float] = None) -> Optional[str]:
        """L0 拦截且无有效窗口 ⇒ 入队。返回 entry_id；落盘失败返回 None（没排上队）。"""
        sig = dict(signal_dict or {})
        if not self._loaded:
            self.load()          # #485：重启后的首个 push 也必须先看见磁盘上的陈旧条目
        now = time.time() if now is None else float(now)
        sig_id = str(sig.get("signal_id") or "")
        with self._lock:
            self._expire_stale_locked(now, DEFAULT_DRAIN_LIMIT)
            if sig_id:
                for ent in self._index.values():
                    if ent.get("state") == "queued" and ent.get("signal_id") == sig_id:
                        return None          # 判据 3：同一个 5s 桶只占一个位置
            eid = uuid.uuid4().hex[:20]
            entry = {
                "entry_id": eid,
                "signal_id": sig_id,
                "symbol": str(sig.get("symbol", "")),
                "strategy": str(sig.get("strategy_name", "") or sig.get("strategy", "")),
                "direction": str(sig.get("direction", "")),
                "queued_at_epoch": now,
                "queued_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                "state": "queued",
                "verdict": str(verdict or ""),
                "reason": str(reason or "")[:200],
                "window_id": str(window_id or ""),
                "request_id": str(request_id or ""),
                "signal": sig,
            }
            row = {"ts": entry["queued_at"], "event": "push", **entry}
            if not self._append_line(row):
                return None
            self._index[eid] = entry
            self._counters["pushed"] += 1
            self._counters["by_verdict"][entry["verdict"] or "none"] = \
                self._counters["by_verdict"].get(entry["verdict"] or "none", 0) + 1
            self._enforce_cap_locked()
        self._safe_audit("signal_deferred",
                         {"entry_id": eid, "signal_id": sig_id, "symbol": entry["symbol"],
                          "strategy": entry["strategy"], "direction": entry["direction"],
                          "verdict": entry["verdict"]},
                         f"queued:{entry['verdict'] or 'no_window'}", request_id)
        self._rotate_if_needed()
        return eid

    def _enforce_cap_locked(self) -> None:
        queued = [e for e in self._index.values() if e.get("state") == "queued"]
        if len(queued) <= self._max_entries:
            return
        queued.sort(key=lambda e: e.get("queued_at_epoch") or 0.0)
        overflow = queued[:len(queued) - self._max_entries]
        for ent in overflow:
            self._set_state_locked(ent["entry_id"], "voided_overflow",
                                   detail=f"队列上限 {self._max_entries}，丢最旧的排队信号")

    # ── 陈旧清理 ───────────────────────────────────────────
    def _expire_stale_locked(self, now: float, limit: Optional[int] = None) -> int:
        """持锁清理陈旧条目；``limit=None`` 表示全部，否则按最旧优先有界清理。"""
        stale = []
        for ent in self._index.values():
            if ent.get("state") != "queued":
                continue
            age = now - float(ent.get("queued_at_epoch") or 0.0)
            if age > self._max_age_s:
                stale.append((age, ent))
        stale.sort(key=lambda item: item[0], reverse=True)
        if limit is not None:
            stale = stale[:max(0, int(limit))]
        expired = 0
        for age, ent in stale:
            previous = (ent.get("state"), ent.get("updated_at"), ent.get("detail"))
            if self._set_state_locked(
                ent["entry_id"], "expired",
                detail=f"排队 {round(age, 1)}s > max_age {self._max_age_s}s",
            ):
                expired += 1
            else:
                # 状态行没落盘就不能算清理成功；恢复内存快照，避免重启后“假过期”。
                ent["state"], ent["updated_at"], ent["detail"] = previous
                self._counters["expired"] = max(0, self._counters.get("expired", 0) - 1)
        return expired

    def expire_stale(self, *, limit: int = DEFAULT_DRAIN_LIMIT,
                     now: Optional[float] = None) -> int:
        """不依赖授权窗口的有界清理；返回本轮标为 expired 的条目数。"""
        if not self._loaded:
            self.load()
        now = time.time() if now is None else float(now)
        with self._lock:
            return self._expire_stale_locked(now, limit)

    # ── 交出 ─────────────────────────────────────────────
    def due(self, *, limit: int = DEFAULT_DRAIN_LIMIT,
            now: Optional[float] = None) -> List[Dict[str, Any]]:
        """按新鲜度取出可消费的条目（不改变状态；取走后调用方必须 `mark()`）。"""
        if not self._loaded:
            self.load()
        now = time.time() if now is None else float(now)
        with self._lock:
            # 过期的当场定性：这是判据 2——旧信号不能靠窗口打开那一刻的结论下单
            self._expire_stale_locked(now, None)
            candidates = [e for e in self._index.values() if e.get("state") == "queued"]
        fresh = []
        for ent in candidates:
            age = now - float(ent.get("queued_at_epoch") or 0.0)
            if age <= self._max_age_s:
                fresh.append((age, ent))
        fresh.sort(key=lambda item: item[0])
        return [ent for _age, ent in fresh[:max(0, int(limit or 0))]]

    def mark(self, entry_id: str, state: str, *, detail: str = "",
              window_id: str = "", request_id: str = "") -> bool:
        """状态迁移（词表外一律拒绝）；每步迁移落一行，事后能回答「这个信号怎么没的」。"""
        if state not in ENTRY_STATES:
            logger.error(f"[DEFER-QUEUE] 非法状态 {state!r}（词表={ENTRY_STATES}）")
            return False
        with self._lock:
            return self._set_state_locked(entry_id, state, detail=detail, window_id=window_id,
                                          request_id=request_id)

    def _set_state_locked(self, entry_id: str, state: str, *, detail: str = "",
                          window_id: str = "", request_id: str = "") -> bool:
        ent = self._index.get(entry_id)
        if ent is None:
            return False
        if ent.get("state") != "queued":
            return False            # 终态不可逆：dispatched/expired/denied 都不许再改写
        ent["state"] = state
        ent["updated_at"] = datetime.now().isoformat(timespec="seconds")
        ent["detail"] = str(detail or "")[:200]
        row = {"ts": ent["updated_at"], "event": "state", "entry_id": entry_id,
               "signal_id": ent.get("signal_id"), "state": state,
               "detail": ent["detail"], "window_id": str(window_id or ""),
               "request_id": str(request_id or ent.get("request_id") or "")}
        ok = self._append_line(row)
        self._counters[state] = self._counters.get(state, 0) + 1
        if ok:
            self._safe_audit("signal_deferred_state",
                             {"entry_id": entry_id, "signal_id": ent.get("signal_id"),
                              "symbol": ent.get("symbol"), "strategy": ent.get("strategy"),
                              "state": state, "detail": ent["detail"]},
                             state, str(request_id or ent.get("request_id") or ""))
        return ok

    def _safe_audit(self, action: str, payload: Dict[str, Any], result: str,
                    request_id: str = "") -> None:
        try:
            if self._audit is not None:
                self._audit(action=action, payload=payload, result=result,
                            request_id=request_id, source="core.deferred_signal_queue")
                return
            from core.control_audit import append_control_audit
            append_control_audit(action, payload, result, request_id=request_id,
                                 source="core.deferred_signal_queue")
        except Exception as e:
            logger.critical(f"[DEFER-QUEUE] 审计行丢失（{action}→{result}）: {e}")

    # ── 读数 ─────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        if not self._loaded:
            self.load()
        with self._lock:
            states: Dict[str, int] = {}
            oldest = None
            fresh_pending = 0
            now = time.time()
            for ent in self._index.values():
                states[ent.get("state", "?")] = states.get(ent.get("state", "?"), 0) + 1
                if ent.get("state") == "queued":
                    ep = float(ent.get("queued_at_epoch") or 0.0)
                    oldest = ep if oldest is None else min(oldest, ep)
                    # #478：与 drain 同一把尺（age > max_age_s 即陈旧），否则标题会把积压放大
                    if now - ep <= self._max_age_s:
                        fresh_pending += 1
            out = dict(self._counters)
            pending = int(states.get("queued", 0))
            out.update(index_size=len(self._index), by_state=states,
                       pending=pending,
                       fresh_pending=fresh_pending, stale_pending=pending - fresh_pending,
                       oldest_pending_age_s=(round(now - oldest, 1) if oldest else None),
                       max_entries=self._max_entries, max_age_s=self._max_age_s,
                       path=self.resolved_path())
            out["writable_evidence"] = "append-only jsonl; state rows are one-way"
            return out

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for e in self._index.values() if e.get("state") == "queued")
