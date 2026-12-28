"""r293 P1-7 网络/慢 I/O 韧性：慢日志限流、启动同步预算、巡检瞬断重试、代理恢复限流。

背景（实盘 2026-12-28 13:47–15:10）：fetch_open_orders 0.5–1.5s 的慢日志每巡检都打，
1 小时数百条；代理健康恢复日志 56 条；启动同步重试被 10s 总超时截断（首次慢即放弃
全部重试）；巡检单次异常即关闸。这里只做有界韧性增强，不放宽风控与 fail-closed 语义：
- 慢 I/O 日志阈值 2.0s 且同 operation 60s 内最多一条（附 suppressed 计数）；
- 启动同步超时预算覆盖重试轮次（默认 3 次 × exchange_api_timeout + 退避总和）；
- 巡检拉单仅对非超时异常做 1 次快速重试；超时仍立即 fail-closed；
- 代理恢复日志同 URL 60s 内最多一条。
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Callable, Dict, Optional

from loguru import logger

_LOCK = threading.Lock()
_LAST_LOG: Dict[str, float] = {}
_SUPPRESSED: Dict[str, int] = {}
_SLOW_WARN_SEC = 2.0
_LOG_INTERVAL_SEC = 60.0


def reset_io_resilience_state() -> None:
    with _LOCK:
        _LAST_LOG.clear()
        _SUPPRESSED.clear()


def _allow_log(key: str, interval_sec: float, now: Optional[float] = None) -> tuple:
    now = time.monotonic() if now is None else float(now)
    with _LOCK:
        last = _LAST_LOG.get(key)
        if last is not None and now - last < float(interval_sec):
            _SUPPRESSED[key] = _SUPPRESSED.get(key, 0) + 1
            return False, 0
        suppressed = _SUPPRESSED.pop(key, 0)
        _LAST_LOG[key] = now
        return True, suppressed


def maybe_log_slow_patrol_io(operation: str, queue_seconds: float, run_seconds: float,
                             warn_sec: float = _SLOW_WARN_SEC,
                             interval_sec: float = _LOG_INTERVAL_SEC,
                             now: Optional[float] = None) -> bool:
    elapsed = max(float(queue_seconds or 0.0), float(run_seconds or 0.0))
    if elapsed < float(warn_sec):
        return False
    ok, suppressed = _allow_log("slow_io:" + str(operation), interval_sec, now)
    if not ok:
        return False
    suffix = f" suppressed={suppressed}" if suppressed else ""
    logger.warning(
        "[order_persistence] slow patrol I/O: "
        f"operation={operation} queue={float(queue_seconds):.3f}s "
        f"run={float(run_seconds):.3f}s{suffix}"
    )
    return True


def maybe_log_proxy_restore(proxy_url: str, interval_sec: float = _LOG_INTERVAL_SEC,
                            now: Optional[float] = None) -> bool:
    ok, suppressed = _allow_log("proxy_restore:" + str(proxy_url), interval_sec, now)
    if not ok:
        return False
    suffix = f" suppressed={suppressed}" if suppressed else ""
    logger.info(f"Proxy {proxy_url} health restored (fail_count reset){suffix}")
    return True


def startup_sync_timeout(exchange_timeout: Any, max_retries: Any, retry_delay: Any,
                         configured_total: Any = None) -> float:
    """启动同步总预算：覆盖每次尝试超时与线性退避之和，避免首轮超时截断重试。"""
    base = max(0.1, float(exchange_timeout or 0.0))
    attempts = max(1, int(max_retries or 1))
    delay = max(0.0, float(retry_delay or 0.0))
    computed = base * attempts + delay * attempts * (attempts + 1) / 2.0
    if configured_total is not None:
        try:
            total = float(configured_total)
            if total > 0:
                return max(base, total)
        except (TypeError, ValueError):
            pass
    return max(base, computed)


async def patrol_fetch_with_retry(service: Any, fetch_fn: Callable[..., Any],
                                  executor: Any, retries: int = 2,
                                  backoff: float = 0.2) -> Any:
    """巡检拉单：非超时异常做 1 次快速重试；超时立即抛出保持 fail-closed。"""
    attempts = max(1, int(retries or 1))
    last_exc: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return await service._run_patrol_io(
                "fetch_open_orders", fetch_fn, service.okx_client,
                executor=executor, timeout=service._patrol_api_timeout,
            )
        except asyncio.TimeoutError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts:
                break
            await asyncio.sleep(backoff * attempt)
    if last_exc is not None:
        raise last_exc
    return []
