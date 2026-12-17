"""止损条件单在途登记表（r187 B：消除 ORPHAN 路径与引擎 SL 并发双挂）。

Why：r183（12-17 17:55）引擎经 ConditionalOrderManager 发起 XRP SL，交易所 4.4s 才回 algoId；
期间孤儿保护路径（`risk/_adaptive_orphan_positions.py`）查交易所条件单列表未见 SL，遂直连再挂一张
ORPHAN SL（`4191368108491649027`），且该单不带 COM 登记 → 同步口 `#205 非本系统条件单不认领`，
交易所 algo 9 vs 本地 8 → reconciliation_mismatch。

本模块提供 per-(symbol, side) 的在途 SL 登记（纯内存、线程安全、无 IO）：
- `begin(symbol, side, owner, ttl_sec)` 非阻塞声明；已被占用返回 None；
- `abegin(...)` 异步版（可 `wait_sec` 短暂轮询，供引擎侧权威路径等待孤儿短提交结束）；
- `end(token)` 释放；
- `has_inflight(symbol, side=None)` 查询是否有在途 SL 提交（side 为空 = 任一方向）。
孤儿路径、COM `_place_stop_loss_serialized` 外部路径、`_manage_orphan_risk` 审计共用同一实例
（`get_sl_inflight_registry()`）。TTL 兜底（默认 60s）防异常泄漏；进程重启为空表。
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

DEFAULT_SL_TTL_SEC = 60.0


class SlInflightRegistry:
    """per-(symbol, side) 止损提交在途登记。"""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._lock = threading.Lock()
        self._clock = clock
        self._items: Dict[str, Dict[str, Any]] = {}
        self._by_token: Dict[str, str] = {}
        self._stats = {"claimed": 0, "released": 0, "expired": 0, "refused": 0}

    @staticmethod
    def _key(symbol: Any, side: Any) -> str:
        return "%s:%s" % (str(symbol or "").strip(), str(side or "").strip().lower())

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if float(v.get("expires_at", 0.0)) <= now]
        for key in expired:
            token = self._items[key].get("token", "")
            self._items.pop(key, None)
            self._by_token.pop(token, None)
        self._stats["expired"] += len(expired)

    def begin(self, symbol: Any, side: Any, owner: str = "", ttl_sec: Any = DEFAULT_SL_TTL_SEC) -> Optional[str]:
        """非阻塞声明；已被占用返回 None。成功返回 token（供 `end`）。"""
        key = self._key(symbol, side)
        if not key or key == ":":
            return None
        try:
            ttl = max(1.0, float(ttl_sec if ttl_sec is not None else DEFAULT_SL_TTL_SEC))
        except (TypeError, ValueError):
            ttl = DEFAULT_SL_TTL_SEC
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            if key in self._items:
                self._stats["refused"] += 1
                return None
            token = "sl:%s:%s" % (key, uuid.uuid4().hex[:10])
            self._items[key] = {
                "token": token,
                "owner": str(owner or ""),
                "symbol": str(symbol or ""),
                "side": str(side or "").lower(),
                "acquired_at": now,
                "expires_at": now + ttl,
            }
            self._by_token[token] = key
            self._stats["claimed"] += 1
            return token

    async def abegin(self, symbol: Any, side: Any, owner: str = "", ttl_sec: Any = DEFAULT_SL_TTL_SEC,
                     wait_sec: Any = 0.0) -> Optional[str]:
        """异步声明：被占用时最多轮询 `wait_sec` 秒等待对方 release；超时返回 None。"""
        try:
            wait = max(0.0, float(wait_sec or 0.0))
        except (TypeError, ValueError):
            wait = 0.0
        deadline = time.monotonic() + wait
        while True:
            token = self.begin(symbol, side, owner, ttl_sec)
            if token is not None:
                return token
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    def end(self, token: Optional[str]) -> bool:
        """按 token 释放登记；token 不存在/已释放返回 False。"""
        tok = str(token or "")
        if not tok:
            return False
        with self._lock:
            key = self._by_token.pop(tok, None)
            if key is None:
                return False
            item = self._items.get(key)
            if item is not None and item.get("token") == tok:
                self._items.pop(key, None)
            self._stats["released"] += 1
            return True

    def has_inflight(self, symbol: Any, side: Any = None) -> bool:
        """是否存在在途 SL 提交；side 为空/None 表示任一方向。"""
        now = self._clock()
        sym = str(symbol or "").strip()
        sd = str(side or "").strip().lower()
        with self._lock:
            self._prune_locked(now)
            if sd:
                return self._key(sym, sd) in self._items
            return any(v.get("symbol") == sym for v in self._items.values())

    def holder(self, symbol: Any, side: Any = None) -> Optional[Dict[str, Any]]:
        now = self._clock()
        sym = str(symbol or "").strip()
        sd = str(side or "").strip().lower()
        with self._lock:
            self._prune_locked(now)
            if sd:
                item = self._items.get(self._key(sym, sd))
                return dict(item) if item else None
            for v in self._items.values():
                if v.get("symbol") == sym:
                    return dict(v)
            return None

    def snapshot(self) -> Dict[str, Any]:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            return {"active": {k: dict(v) for k, v in self._items.items()}, "stats": dict(self._stats)}

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._by_token.clear()
            for k in self._stats:
                self._stats[k] = 0


_REGISTRY = SlInflightRegistry()


def get_sl_inflight_registry() -> SlInflightRegistry:
    return _REGISTRY


__all__ = ["DEFAULT_SL_TTL_SEC", "SlInflightRegistry", "get_sl_inflight_registry"]
