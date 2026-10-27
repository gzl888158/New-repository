"""Idempotency keys, rate limiting, circuit breaker, error classification."""
import random
import time
from typing import Optional
from loguru import logger
from ._enums import RetryableError


class IdempotencyMixin:
    """Idempotency keys, rate limiting, circuit breaker, error classification."""

    def _generate_idempotency_key(self, symbol: str, strategy_name: str,
                                   signal_type: str, timestamp: float = None) -> str:
        """生成确定性、可复现的幂等键（clOrdId）

        OKX clOrdId 要求: 纯字母+数字，最长32位，不允许任何特殊字符（含下划线）
        格式: {prefix}{strategy}{symbol}{timestamp_ms}{signal_type}

        企业级强化：去掉随机后缀，改用 signal_type 确定性指纹，使同一
        (strategy, symbol, signal_type, 毫秒时间戳) 生成相同 clOrdId——
        网络重试或重复信号能命中同一幂等键，由交易所侧据此去重，避免重复下单。
        """
        import re
        if timestamp is None:
            timestamp = time.time()
        ts_ms = int(timestamp * 1000)
        # 取符号名（去掉-USDT后缀，并移除所有非字母数字字符）
        short_symbol = symbol.replace("-USDT", "").replace("-USDC", "")
        short_symbol = re.sub(r'[^a-zA-Z0-9]', '', short_symbol)[:6]
        # 截断策略名长度（同时移除特殊字符）
        short_strategy = re.sub(r'[^a-zA-Z0-9]', '', strategy_name)[:4]
        # 信号类型指纹（确定性，替换原随机后缀，保证同参数可复现）
        short_type = re.sub(r'[^a-zA-Z0-9]', '', str(signal_type or ""))[:4]
        # 构建 clOrdId（纯字母+数字，无任何分隔符，确保不超过32位）
        clordid = f"{self._idempotency_prefix}{short_strategy}{short_symbol}{ts_ms}{short_type}"
        # 截断到32位
        if len(clordid) > 32:
            clordid = clordid[:32]
        return clordid

    def _check_idempotency(self, clordid: str) -> Optional[str]:
        """检查幂等键是否已存在，返回已有的 exchange_order_id 或 None"""
        self._cleanup_clordid_cache()
        with self._sent_clordids_lock:
            if clordid in self._sent_clordids:
                ts, existing_ord_id = self._sent_clordids[clordid]
                with self._stats_lock:
                    self._execution_stats["idempotency_hits"] += 1
                logger.info(
                    f"Idempotency key hit: {clordid} -> existing order {existing_ord_id}"
                )
                return existing_ord_id
        return None

    def _record_idempotency_key(self, clordid: str, exchange_order_id: str):
        """记录已使用的幂等键"""
        with self._sent_clordids_lock:
            self._sent_clordids[clordid] = (time.time(), exchange_order_id)
            # 缓存超限时清理最旧的一半
            if len(self._sent_clordids) > self._clordid_cache_max:
                sorted_keys = sorted(
                    self._sent_clordids.items(), key=lambda x: x[1][0]
                )
                remove_count = len(sorted_keys) // 2
                for key, _ in sorted_keys[:remove_count]:
                    del self._sent_clordids[key]

    def _cleanup_clordid_cache(self):
        """清理过期的 clOrdId 缓存"""
        now = time.time()
        with self._sent_clordids_lock:
            expired = [
                k for k, (ts, _) in self._sent_clordids.items()
                if now - ts > self._clordid_cache_ttl
            ]
            for k in expired:
                del self._sent_clordids[k]

    def _cleanup_partial_fill_tracker(self):
        """清理超时的部分成交跟踪记录，防止长期挂单/孤儿记录内存泄漏。

        部分成交在 WAIT 分支若长时间未被再次回调（如订单被交易所取消、
        或跟踪循环异常中断），记录会永久残留。这里按 start_time 过期清理。
        """
        with self._partial_fill_tracker_lock:
            if not self._partial_fill_tracker:
                return
            now = time.time()
            stale = [
                k for k, tr in self._partial_fill_tracker.items()
                if now - tr.get("start_time", now) > self._partial_fill_tracker_ttl
            ]
            for k in stale:
                self._partial_fill_tracker.pop(k, None)
        if stale:
            logger.info(f"Cleaned {len(stale)} stale partial-fill tracker entries")

    # ═══════════════════════════════════════════════════════════════
    # 生产级指数退避重试
    # ═══════════════════════════════════════════════════════════════

    async def _acquire_retry_rate_slot(self) -> float:
        """P0-重试全局限频：滑动窗口限流，防止并发重试集中打爆 OKX API。

        返回需要额外等待的秒数（0 = 立即可发）。
        """
        now = time.time()
        window = self._retry_rate_window
        max_count = self._retry_rate_max
        async with self._retry_rate_lock:
            cutoff = now - window
            self._retry_rate_timestamps = [
                t for t in self._retry_rate_timestamps if t > cutoff
            ]
            if len(self._retry_rate_timestamps) >= max_count:
                oldest = self._retry_rate_timestamps[0]
                wait = oldest + window - now + 0.5
                logger.warning(
                    f"Retry rate limit: {len(self._retry_rate_timestamps)} retries in "
                    f"{window:.0f}s window, throttling next retry by {wait:.1f}s"
                )
                return max(0.0, wait)
            self._retry_rate_timestamps.append(now)
            return 0.0

    async def _circuit_breaker_record_failure(self, symbol: str, error: str):
        """P0-熔断器：记录一次失败，若在窗口内累计到阈值则触发熔断。"""
        if not self._circuit_breaker_enabled:
            return
        now = time.time()
        async with self._cb_lock:
            cutoff = now - self._cb_window_sec
            self._cb_failure_timestamps = [
                t for t in self._cb_failure_timestamps if t > cutoff
            ]
            self._cb_failure_timestamps.append(now)
            if len(self._cb_failure_timestamps) >= self._cb_failure_threshold:
                self._cb_trip_time = now
                logger.critical(
                    f"CIRCUIT BREAKER TRIPPED: {len(self._cb_failure_timestamps)} failures "
                    f"in {self._cb_window_sec:.0f}s window. All trading halted for "
                    f"{self._cb_cooldown_sec:.0f}s. Last error: {error}"
                )
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="circuit_breaker",
                            message=(
                                f"熔断器已触发！{self._cb_failure_threshold}次失败/"
                                f"{self._cb_window_sec:.0f}秒内，所有交易暂停"
                                f"{self._cb_cooldown_sec:.0f}秒。最后错误: {error}"
                            ),
                            severity="CRITICAL",
                            symbol=symbol or "SYSTEM",
                            metadata={
                                "failure_count": len(self._cb_failure_timestamps),
                                "window_sec": self._cb_window_sec,
                                "cooldown_sec": self._cb_cooldown_sec,
                                "last_error": error,
                            },
                        )
                    except Exception as e:
                        logger.error(f"Circuit breaker alert failed: {e}")

    async def _circuit_breaker_is_open(self) -> bool:
        """P0-熔断器检查：返回 True 表示允许交易，False 表示熔断中。

        熔断冷却期过后自动恢复（半开状态允许单次试探）。
        """
        if not self._circuit_breaker_enabled:
            return True
        async with self._cb_lock:
            if self._cb_trip_time <= 0:
                return True
            elapsed = time.time() - self._cb_trip_time
            if elapsed >= self._cb_cooldown_sec:
                logger.warning(
                    f"Circuit breaker cooldown elapsed ({elapsed:.0f}s), "
                    f"resetting to half-open state"
                )
                self._cb_trip_time = 0.0
                self._cb_failure_timestamps.clear()
                return True
            remaining = self._cb_cooldown_sec - elapsed
            logger.warning(
                f"Circuit breaker OPEN: trading blocked, {remaining:.0f}s remaining"
            )
            return False

    def _calculate_backoff_delay(self, attempt: int, error_type: RetryableError = None) -> float:
        """计算指数退避延迟（带随机抖动）
        
        公式: delay = min(max_delay, base_delay * multiplier^(attempt-1)) + jitter
        jitter = delay * jitter_pct * random(-1, 1)
        
        不同错误类型使用不同基础延迟:
        - RATE_LIMIT: base_delay * 2（更保守）
        - SERVER_ERROR: base_delay（标准）
        - NETWORK_ERROR: base_delay * 0.5（快速重试）
        """
        base = self._retry_base_delay
        if error_type == RetryableError.RATE_LIMIT:
            base *= 2.0
        elif error_type == RetryableError.NETWORK_ERROR:
            base *= 0.5

        backoff = base * (self._retry_multiplier ** max(attempt - 1, 0))

        # 添加随机抖动，避免惊群效应（在capping之前，确保最终值不超过max_delay）
        jitter = backoff * self._retry_jitter_pct * (random.random() * 2 - 1)
        backoff = max(0.1, backoff + jitter)

        # 抖动后再capping，确保不超过上限
        backoff = min(self._retry_max_delay, backoff)

        return backoff

    def _classify_error(self, error_code: str, error_msg: str = "") -> Optional[RetryableError]:
        """分类错误类型，判断是否可重试"""
        if not error_code:
            # 网络异常（无错误码）= 可重试
            return RetryableError.NETWORK_ERROR

        # 精确匹配可重试错误码
        if error_code in self._retryable_error_codes:
            return self._retryable_error_codes[error_code]

        # HTTP 状态码模式匹配（仅3位HTTP状态码，排除OKX 5位业务错误码）
        if len(error_code) == 3 and error_code.startswith("5"):
            return RetryableError.SERVER_ERROR
        if error_code == "429":
            return RetryableError.RATE_LIMIT

        # 消息中包含超时关键词
        msg_lower = error_msg.lower()
        if any(kw in msg_lower for kw in ["timeout", "timed out", "connection reset"]):
            return RetryableError.NETWORK_ERROR

        return None  # 不可重试

