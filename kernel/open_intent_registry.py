"""在途开仓意图登记表（r187 A：消除容量/并发门的 TOCTOU）。

Why：r183（12-17 17:54）两个开仓信号均以 `open_position_count=0` 通过容量门，实际先后成交实开 2 仓
（有效上限 1）。根因是各容量/并发门只认「已成交持仓」（`risk_gate.get_active_position_count` 取交易所持仓、
`account_manager.get_open_position_count` 约 30s 同步重算），从信号过门到订单成交之间存在在途窗口。
本模块提供唯一的「在途开仓意图」登记表（纯内存、线程安全、无 IO）：

- `reserve_within_limit(intent_id, strategy_name, symbol, settled_count=, limit=, scope=, config=)`
  在同一把锁内完成「判定＋预留」：`有效开仓数 = settled_count + in_flight`；`limit<=0` 不限额；
  同一 `intent_id` 重复调用幂等放行（不重复计数）；被拒时不登记。
  - `scope="strategy"`：只统计该策略的在途意图（r186 独立高杠杆短线通道按自有上限裁决）；
  - `scope="global"`：统计非独立通道策略的在途意图（通道自有额度单列，不占全局口径）；
- `release(intent_id, outcome)`：拒单/撤单/失败/超时立即释放；
- `mark_filled(intent_id, grace_sec)`：成交后把到期时间延长到 `now + grace_sec`，覆盖
  「成交 → 持仓计数刷新」的短暂滞后（保守多计，不误放行）；之后由 TTL 扫除；
- TTL 兜底（默认 `DEFAULT_TTL_SEC=120s`）：未收到任何终态通知的意图到期自动释放，防泄漏。

配置缺省无需任何新配置项（行为只收紧不放宽）；状态全在内存，进程重启为空表（重启窗口无并发信号，
且 settled 计数由交易所现查）。所有调用方用 `get_open_intent_registry()` 取同一单例。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

DEFAULT_TTL_SEC = 120.0
DEFAULT_FILL_GRACE_SEC = 10.0
# 非终态：仅排队/执行中，不触发释放
_IGNORE_STATUSES = frozenset({"", "queued", "pending", "executing", "initialized", "init", "submitted"})
# 平仓/减仓类 signal_type 关键词（与 signal_processor 的 is_close_sig 同口径）
_CLOSE_MARKERS = ("close", "stop_loss", "take_profit", "reduce", "exit", "liquidation")


class OpenIntentRegistry:
    """在途开仓意图登记表（线程安全）。"""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._lock = threading.Lock()
        self._clock = clock
        self._intents: Dict[str, Dict[str, Any]] = {}
        self._stats = {"reserved": 0, "released": 0, "filled": 0, "expired": 0, "rejected_limit": 0}

    def _prune_locked(self, now: float) -> int:
        expired = [k for k, v in self._intents.items() if float(v.get("expires_at", 0.0)) <= now]
        for key in expired:
            self._intents.pop(key, None)
        self._stats["expired"] += len(expired)
        return len(expired)

    @staticmethod
    def _is_lane(config: Any, strategy_name: str) -> bool:
        if config is None:
            return False
        try:
            from kernel.independent_lane import is_independent_lane_strategy
            return bool(is_independent_lane_strategy(config, strategy_name))
        except Exception:
            return False

    def _count_locked(self, scope: str, strategy_name: str, config: Any) -> int:
        if scope == "strategy":
            name = str(strategy_name or "")
            return sum(1 for v in self._intents.values() if v.get("strategy") == name)
        if config is None:
            return len(self._intents)
        return sum(1 for v in self._intents.values() if not self._is_lane(config, v.get("strategy", "")))

    def reserve_within_limit(self, intent_id: str, strategy_name: str, symbol: str, *,
                             settled_count: Any = 0, limit: Any = 0, scope: str = "global",
                             config: Any = None, ttl_sec: Any = DEFAULT_TTL_SEC) -> Tuple[bool, int, int]:
        """原子「判定＋预留」：返回 `(allowed, in_flight_before, limit)`。被拒时不登记。"""
        key = str(intent_id or "")
        limit_i = int(limit or 0)
        if not key:
            return False, 0, limit_i
        try:
            settled = int(settled_count or 0)
        except (TypeError, ValueError):
            settled = 0
        settled = max(0, settled)
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            if key in self._intents:
                return True, self._count_locked(scope, strategy_name, config), limit_i
            in_flight = self._count_locked(scope, strategy_name, config)
            if limit_i > 0 and settled + in_flight >= limit_i:
                self._stats["rejected_limit"] += 1
                return False, in_flight, limit_i
            try:
                ttl = max(1.0, float(ttl_sec if ttl_sec is not None else DEFAULT_TTL_SEC))
            except (TypeError, ValueError):
                ttl = DEFAULT_TTL_SEC
            self._intents[key] = {
                "strategy": str(strategy_name or ""),
                "symbol": str(symbol or ""),
                "created_at": now,
                "expires_at": now + ttl,
                "state": "inflight",
            }
            self._stats["reserved"] += 1
            return True, in_flight, limit_i

    def release(self, intent_id: str, outcome: str = "released") -> bool:
        key = str(intent_id or "")
        if not key:
            return False
        with self._lock:
            removed = self._intents.pop(key, None)
            if removed is None:
                return False
            self._stats["released"] += 1
            return True

    def mark_filled(self, intent_id: str, grace_sec: Any = DEFAULT_FILL_GRACE_SEC) -> bool:
        """成交结转：保留计数到 `now + grace_sec`（覆盖持仓计数刷新滞后），随后由 TTL 自动释放。"""
        key = str(intent_id or "")
        if not key:
            return False
        try:
            grace = max(0.0, float(grace_sec if grace_sec is not None else DEFAULT_FILL_GRACE_SEC))
        except (TypeError, ValueError):
            grace = DEFAULT_FILL_GRACE_SEC
        now = self._clock()
        with self._lock:
            item = self._intents.get(key)
            if item is None:
                return False
            item["state"] = "filled"
            item["expires_at"] = now + grace  # 成交结转：由 TTL(120s) 缩短为短宽限期，覆盖持仓计数刷新滞后
            self._stats["filled"] += 1
            return True

    def is_active(self, intent_id: str) -> bool:
        key = str(intent_id or "")
        if not key:
            return False
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            return key in self._intents

    def in_flight_count(self, strategy_name: Optional[str] = None) -> int:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            if strategy_name is None:
                return len(self._intents)
            name = str(strategy_name or "")
            return sum(1 for v in self._intents.values() if v.get("strategy") == name)

    def global_in_flight_count(self, config: Any = None) -> int:
        """非独立通道策略的在途开仓数（config 用于识别 r186 独立通道，其自有额度单列）。"""
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            return self._count_locked("global", "", config)

    def snapshot(self) -> Dict[str, Any]:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            return {"active": {k: dict(v) for k, v in self._intents.items()}, "stats": dict(self._stats)}

    def clear(self) -> None:
        with self._lock:
            self._intents.clear()
            for k in self._stats:
                self._stats[k] = 0


_REGISTRY = OpenIntentRegistry()


def get_open_intent_registry() -> OpenIntentRegistry:
    return _REGISTRY


def is_open_order(order: Any) -> bool:
    """订单 dict 是否为「开仓」单（平仓/减仓单不占在途开仓额度）。"""
    if not isinstance(order, Mapping):
        return False
    if bool(order.get("reduce_only")) or bool(order.get("close_position")):
        return False
    direction = str(order.get("direction", "") or "").lower()
    if direction in ("close", "reduce", "reduce_only"):
        return False
    signal_type = str(order.get("signal_type", "") or "").lower()
    return not any(marker in signal_type for marker in _CLOSE_MARKERS)


def signal_intent_id(signal: Any) -> str:
    """从信号/订单 dict 取稳定意图 ID（优先 trace_id，其次 signal_id；缺失返回空串）。"""
    if not isinstance(signal, Mapping):
        return ""
    return str(signal.get("trace_id") or signal.get("signal_id") or "")


def release_signal_intent(signal: Any, outcome: str = "released") -> bool:
    """按信号 dict 释放在途意图（`_route_signal` 入队失败/异常路径用）。"""
    intent_id = signal_intent_id(signal)
    if not intent_id:
        return False
    return get_open_intent_registry().release(intent_id, outcome)


def notify_order_status(order: Any, status: str) -> None:
    """订单队列状态通知钩子：终态（失败/撤单/拒单等）立即释放在途开仓意图。

    - 仅作用于开仓单（`is_open_order`）；
    - 非终态（queued/pending/executing 等）忽略；
    - "executed" 在 OrderQueue 语义是「已受理/已提交」（可能是挂单未成交），
      不释放——由成交结转/撤单/TTL 兜底处理，保守多计不误放行。
    """
    try:
        st = str(status or "").strip().lower()
        if st in _IGNORE_STATUSES or st == "executed":
            return
        if not is_open_order(order):
            return
        intent_id = signal_intent_id(order)
        if not intent_id:
            return
        get_open_intent_registry().release(intent_id, st or "released")
    except Exception:
        pass


__all__ = [
    "DEFAULT_TTL_SEC",
    "DEFAULT_FILL_GRACE_SEC",
    "OpenIntentRegistry",
    "get_open_intent_registry",
    "is_open_order",
    "signal_intent_id",
    "release_signal_intent",
    "notify_order_status",
]
