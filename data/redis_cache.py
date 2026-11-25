"""
Redis 缓存服务，缓存行情、持仓与账户数据并在 Redis 不可用时降级为内存缓存。
"""
import json
import time
import threading
import redis
from datetime import datetime
from typing import Dict, Any, Optional, List
from loguru import logger

from kernel.models import TickData, BarData, Position, AccountInfo
from utils.helpers import safe_float, safe_int


def resolve_signal_strategy(signal_data: Dict[str, Any]) -> str:
    """从信号载荷解析策略名，供漏斗计数归属用（第 78 轮 台账#333）。

    键序即语义，三键同源：`strategy_name` 是下游/账本词表（`core/signal_generator.py:1410`
    就写 `strategy_name = signal.strategy_id or ...`），`strategy` 是历史别名，
    `strategy_id` 是**实盘调度器实际下发的键**
    （`orchestration/scheduler/_signal_pipeline.py:466-479` 的载荷里没有 `strategy_name`）。
    原先只认前两个键 ⇒ 发布三段（candidate/published/publish_failed）的 `by_strategy`
    归属率实测 **0.0%**（32,479/32,365/108 三阶段全空），而下游六阶段是 100.0%。
    解析不出就退化成空串：宁可归属未知，也不编一个策略名进账本。
    """
    for key in ("strategy_name", "strategy", "strategy_id"):
        value = signal_data.get(key)
        if value:
            return str(value)
    return ""


class RedisCache:
    #: 同一原因的丢弃在窗内只出声一次；首笔必出声（边沿触发），窗内后续只累计数（#232 同族的噪声纪律）。
    _DROP_LOG_INTERVAL = 300.0
    #: 原因词表与 kernel.signal_funnel 账本的 reason 严格同名，不另造第二套名字（#316：
    #: 日志词表与账本词表分叉时，两边的计数不能互证）。
    _DROP_NO_CALLBACK = "redis_unavailable_no_callback"
    _DROP_SERIALIZATION = "serialization_error"
    _DROP_REDIS_AND_CALLBACK = "redis_and_callback_failed"
    _DROP_MARKER = "publish_failed"
    #: 类级默认槽：本仓存在 `RedisCache.__new__(RedisCache)` 的骨架构造先例
    #: （tests/unit/test_signal_flow_stats.py 不跑 `__init__`）。出声是可见性旁路，绝不能因为
    #: 实例少了某个 `__init__` 状态就把 `publish_signal` 的 fail-closed 返回值换成异常——
    #: 「接线不加严」必须写成结构上做不到，而不是靠调用方自觉。共享锁只放粗粒度，
    #: 计数仍在实例：`_signal_drops` 首用时在锁内换成实例字典（#302 类级可变状态串用同一课）。
    _cache_lock = threading.RLock()
    _signal_drops: Optional[Dict[str, Dict[str, Any]]] = None
    _signal_callback: Any = None

    def __init__(self, config: Dict[str, Any]):
        self._tick_prefix = "tick:"
        self._bar_prefix = "bar:"
        self._position_prefix = "position:"
        self._account_key = "account:info"
        self._signal_prefix = "signal:"
        self._risk_prefix = "risk:"

        self._memory_cache = {}
        self._cache_lock = threading.RLock()
        self._redis_available = False
        self._signal_callback = None
        # 逐原因的丢弃计数（实例级：#302 的教训是类级可变状态会被跨用例串用）
        self._signal_drops: Dict[str, Dict[str, Any]] = {}
        self._reconnect_interval = 30
        self._reconnect_task = None
        self._stop_event = threading.Event()
        self._reconnect_failures = 0  # 连续失败计数
        self._max_reconnect_failures = 10  # 连续失败上限后停止重试
        self._reconnect_suppressed = False  # 是否已停止重试

        self._redis_config = config["redis"]
        self._redis_enabled = self._redis_config.get("enabled", True)

        if self._redis_enabled:
            try:
                self._redis = redis.Redis(
                    host=self._redis_config["host"],
                    port=self._redis_config["port"],
                    db=self._redis_config["db"],
                    password=self._redis_config.get("password"),
                    decode_responses=True,
                    socket_timeout=5,
                    socket_connect_timeout=5,
                    protocol=2  # RESP2协议，兼容Redis 5.x (Windows)
                )
                self._redis.ping()
                self._redis_available = True
                logger.info("Redis connection established")
            except Exception as e:
                logger.warning(f"Redis not available, using memory cache: {e}")
                self._redis = None
        else:
            self._redis = None
            logger.info("Redis disabled in config, using memory cache only")

        # Start auto-reconnect daemon thread (only if Redis enabled)
        if self._redis_enabled:
            self._reconnect_task = threading.Thread(
                target=self._reconnect_loop, daemon=True
            )
            self._reconnect_task.start()

    def is_available(self) -> bool:
        """检查Redis是否可用"""
        return self._redis_available

    def set_signal_callback(self, callback):
        was_unregistered = self._signal_callback is None
        pre_drops = ((self._signal_drops or {}).get(
            self._DROP_NO_CALLBACK, {}).get("total", 0) if was_unregistered else 0)
        self._signal_callback = callback
        if pre_drops:
            # 启动期「发布早于路由注册」窗口的闭合回执：账本只有比率（3/1456=0.2060%），
            # 读不出被吞的是哪几笔；注册那一刻把笔数报出来，运营者才不用反推（#323/#298 同一课）。
            logger.warning(
                f"信号回调已注册 注册前丢弃={pre_drops} 笔 publish_failed "
                f"reason={self._DROP_NO_CALLBACK} —— 这些信号未到达执行侧，"
                f"逐笔明细见该 reason 的首条出声行")

    def _drop_identity(self, signal_data: Any) -> Dict[str, str]:
        """从信号载荷里取归主用的三件套；取不到就标 unknown/none，不猜也不抛。

        策略侧的形态是 `{"type": ..., "data": {"symbol": ..., "trace_id": ...}}`
        （`strategies/_trend_base.py:357`），与 `_invoke_signal_callback:94` 用的
        `signal_data.get("data", signal_data)` 同一份回退规则，两处判据才不会分叉。
        """
        payload = signal_data.get("data", signal_data) if isinstance(signal_data, dict) else {}
        out = {}
        # 第一个命中的别名生效：策略侧用 data.signal_type，其它发布方（如 scalping）用顶层 type。
        for name, keys in (("symbol", ("symbol",)), ("trace_id", ("trace_id",)),
                           ("signal_type", ("signal_type", "type")),
                           ("direction", ("direction", "side"))):
            value = None
            for key in keys:
                if isinstance(payload, dict) and payload.get(key) is not None:
                    value = payload[key]
                    break
                if isinstance(signal_data, dict) and signal_data.get(key) is not None:
                    value = signal_data[key]
                    break
            out[name] = str(value) if value is not None else (
                "unknown" if name == "symbol" else "none")
        return out

    def _drop_counters(self) -> Dict[str, Dict[str, Any]]:
        """取实例级丢弃计数表；骨架实例（无 `__init__`）在锁内补建，出声路径不抛。"""
        counters = self._signal_drops
        if counters is None:
            with self._cache_lock:
                counters = self._signal_drops
                if counters is None:
                    counters = {}
                    self._signal_drops = counters
        return counters

    def _note_signal_drop(self, reason: str, signal_data: Any, detail: str = "") -> None:
        """账本记了一次 publish_failed ⇒ 日志必须能点名是哪一笔（#323）。

        本方法只出声、只计数：不抛、不返回成败、不改任何控制流，`publish_signal` 的
        fail-closed 返回值契约一字未动（「接线而不是加严」）。
        首笔必出声（边沿），同因后续按 `_DROP_LOG_INTERVAL` 限频，窗内只累计数；
        `emitted + suppressed == total` 恒成立，运营者才能判「没看到行」是限频还是丢数。
        """
        ident = self._drop_identity(signal_data)
        counters = self._drop_counters()
        with self._cache_lock:
            row = counters.setdefault(
                reason, {"total": 0, "emitted": 0, "suppressed": 0, "since_log": 0,
                         "last_log": 0.0})
            row["total"] += 1
            now = time.monotonic()
            if row["total"] == 1 or now - row["last_log"] >= self._DROP_LOG_INTERVAL:
                row["emitted"] += 1
                row["last_log"] = now
                suppressed_in_window = row["since_log"]
                row["since_log"] = 0
            else:
                row["suppressed"] += 1
                row["since_log"] += 1
                suppressed_in_window = None
        if suppressed_in_window is None:
            return
        logger.warning(
            f"信号发布失败 publish_failed reason={reason} signal_type={ident['signal_type']} "
            f"symbol={ident['symbol']} direction={ident['direction']} "
            f"trace_id={ident['trace_id']} 累计丢弃={row['total']} "
            f"本窗已抑制={suppressed_in_window} {detail}".rstrip())

    def signal_drop_stats(self) -> Dict[str, Any]:
        """只读出口：逐原因的 total/emitted/suppressed 副本（消费方改动不得回写内部计数）。"""
        with self._cache_lock:
            counters = self._signal_drops or {}
            return {reason: dict(row) for reason, row in counters.items()}

    def _mark_redis_unavailable(self, operation: str, error: Exception = None) -> None:
        """统一处理 Redis 操作失败：置可用标志为 False，仅在「可用→不可用」状态切换时
        记录一次 warning，避免连续失败刷屏。fail-closed：Redis 降级必须可观测，而非静默吞掉。
        """
        was_available = self._redis_available
        self._redis_available = False
        if was_available:
            logger.warning(f"Redis {operation} failed, degrading to memory cache: {error}")
        else:
            logger.debug(f"Redis {operation} failed (already degraded): {error}")

    def _invoke_signal_callback(self, signal_data: Dict[str, Any]) -> bool:
        """以一致方式调用信号回调，兼容事件循环运行中/未运行两种场景。

        返回 True 表示回调已成功调度/执行，False 表示无回调或执行失败。
        """
        if not self._signal_callback:
            return False
        import asyncio
        try:
            signal_payload = signal_data.get("data", signal_data)
            loop = asyncio.get_event_loop()
            if loop.is_running():
                asyncio.create_task(self._signal_callback(signal_payload))
            else:
                loop.run_until_complete(self._signal_callback(signal_payload))
            return True
        except Exception as e:
            logger.error(f"Signal callback error: {e}")
            return False

    def set_tick(self, tick: TickData, ttl_seconds: int = 120):
        key = f"{self._tick_prefix}{tick.symbol}"
        now = time.time()
        data = {
            "price": tick.price,
            "volume": tick.volume,
            "bid_price": tick.bid_price,
            "bid_volume": tick.bid_volume,
            "ask_price": tick.ask_price,
            "ask_volume": tick.ask_volume,
            "timestamp": tick.timestamp.isoformat(),
            "received_at": now,
        }

        if self._redis_available:
            try:
                self._redis.hset(key, mapping=data)
                self._redis.expire(key, ttl_seconds)
            except Exception as e:
                self._mark_redis_unavailable("set_tick", e)

        with self._cache_lock:
            self._memory_cache[key] = data

    def set_ticks(self, ticks: List[TickData], ttl_seconds: int = 120):
        """批量写入多个tick，减少Redis往返"""
        if not ticks:
            return

        now = time.time()
        pipe = None
        if self._redis_available:
            try:
                pipe = self._redis.pipeline()
            except Exception as e:
                self._mark_redis_unavailable("set_ticks.pipeline", e)

        with self._cache_lock:
            for tick in ticks:
                key = f"{self._tick_prefix}{tick.symbol}"
                data = {
                    "price": tick.price,
                    "volume": tick.volume,
                    "bid_price": tick.bid_price,
                    "bid_volume": tick.bid_volume,
                    "ask_price": tick.ask_price,
                    "ask_volume": tick.ask_volume,
                    "timestamp": tick.timestamp.isoformat(),
                    "received_at": now,
                }
                self._memory_cache[key] = data
                if pipe is not None:
                    pipe.hset(key, mapping=data)
                    pipe.expire(key, ttl_seconds)

        if pipe is not None:
            try:
                pipe.execute()
            except Exception as e:
                self._mark_redis_unavailable("set_ticks.execute", e)

    def get_tick(self, symbol: str, max_age_seconds: float = 120.0) -> Optional[TickData]:
        key = f"{self._tick_prefix}{symbol}"

        data = None
        if self._redis_available:
            try:
                data = self._redis.hgetall(key)
            except Exception as e:
                self._mark_redis_unavailable("get_tick", e)

        if not data:
            with self._cache_lock:
                data = self._memory_cache.get(key)

        if not data:
            return None

        try:
            received_at = safe_float(data.get("received_at", 0))
            if max_age_seconds > 0 and time.time() - received_at > max_age_seconds:
                logger.debug(f"Tick data for {symbol} is stale (age={time.time()-received_at:.1f}s)")
                return None

            return TickData(
                symbol=symbol,
                price=safe_float(data.get("price")),
                volume=safe_float(data.get("volume")),
                bid_price=safe_float(data.get("bid_price")),
                bid_volume=safe_float(data.get("bid_volume")),
                ask_price=safe_float(data.get("ask_price")),
                ask_volume=safe_float(data.get("ask_volume")),
                timestamp=datetime.fromisoformat(data["timestamp"])
            )
        except Exception as e:
            logger.error(f"Error parsing cached tick for {symbol}: {e}")
            return None

    def is_tick_fresh(self, symbol: str, max_age_seconds: float = 30.0) -> bool:
        key = f"{self._tick_prefix}{symbol}"
        data = None
        if self._redis_available:
            try:
                data = self._redis.hgetall(key)
            except Exception as e:
                self._mark_redis_unavailable("is_tick_fresh", e)
        if not data:
            with self._cache_lock:
                data = self._memory_cache.get(key)
        if not data:
            return False
        received_at = safe_float(data.get("received_at", 0))
        return time.time() - received_at <= max_age_seconds

    def set_bar(self, bar: BarData):
        key = f"{self._bar_prefix}{bar.symbol}:{bar.interval}"
        data = {
            "timestamp": bar.timestamp.isoformat(),
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume
        }

        if self._redis_available:
            try:
                self._redis.hset(key, mapping=data)
                self._redis.expire(key, 86400)
            except Exception as e:
                self._mark_redis_unavailable("set_bar", e)

        with self._cache_lock:
            self._memory_cache[key] = data

    def get_bar(self, symbol: str, interval: str) -> Optional[BarData]:
        key = f"{self._bar_prefix}{symbol}:{interval}"

        if self._redis_available:
            try:
                data = self._redis.hgetall(key)
                if data:
                    return BarData(
                        symbol=symbol,
                        interval=interval,
                        timestamp=datetime.fromisoformat(data["timestamp"]),
                        open=safe_float(data.get("open")),
                        high=safe_float(data.get("high")),
                        low=safe_float(data.get("low")),
                        close=safe_float(data.get("close")),
                        volume=safe_float(data.get("volume"))
                    )
            except Exception as e:
                self._mark_redis_unavailable("get_bar", e)

        with self._cache_lock:
            data = self._memory_cache.get(key)
        if not data:
            return None

        return BarData(
            symbol=symbol,
            interval=interval,
            timestamp=datetime.fromisoformat(data["timestamp"]),
            open=safe_float(data.get("open")),
            high=safe_float(data.get("high")),
            low=safe_float(data.get("low")),
            close=safe_float(data.get("close")),
            volume=safe_float(data.get("volume"))
        )

    def set_position(self, position: Position):
        key = f"{self._position_prefix}{position.symbol}"
        data = {
            "symbol": position.symbol,
            "side": position.side,
            "quantity": position.quantity,
            "avg_cost": position.avg_cost,
            "mark_price": position.mark_price,
            "unrealized_pnl": position.unrealized_pnl,
            "margin": position.margin,
            "leverage": position.leverage,
            "maintenance_margin_rate": position.maintenance_margin_rate,
            "notional_usd": position.notional_usd,
            "liquidation_price": position.liquidation_price,
            "margin_ratio": getattr(position, "margin_ratio", 0.0),
            "timestamp": position.timestamp.isoformat()
        }

        if self._redis_available:
            try:
                self._redis.hset(key, mapping=data)
                self._redis.expire(key, 30)
            except Exception as e:
                self._mark_redis_unavailable("set_position", e)

        with self._cache_lock:
            self._memory_cache[key] = data

    def get_position(self, symbol: str) -> Optional[Position]:
        key = f"{self._position_prefix}{symbol}"

        if self._redis_available:
            try:
                data = self._redis.hgetall(key)
                if data:
                    return Position(
                        symbol=data["symbol"],
                        side=data["side"],
                        quantity=safe_float(data.get("quantity")),
                        avg_cost=safe_float(data.get("avg_cost")),
                        mark_price=safe_float(data.get("mark_price")),
                        unrealized_pnl=safe_float(data.get("unrealized_pnl")),
                        margin=safe_float(data.get("margin")),
                        leverage=safe_int(data.get("leverage")),
                        maintenance_margin_rate=safe_float(data.get("maintenance_margin_rate")),
                        notional_usd=safe_float(data.get("notional_usd")),
                        liquidation_price=safe_float(data.get("liquidation_price")),
                        margin_ratio=safe_float(data.get("margin_ratio")),
                        timestamp=datetime.fromisoformat(data["timestamp"])
                    )
            except Exception as e:
                self._mark_redis_unavailable("get_position", e)

        with self._cache_lock:
            data = self._memory_cache.get(key)
        if not data:
            return None

        return Position(
            symbol=data["symbol"],
            side=data["side"],
            quantity=safe_float(data.get("quantity")),
            avg_cost=safe_float(data.get("avg_cost")),
            mark_price=safe_float(data.get("mark_price")),
            unrealized_pnl=safe_float(data.get("unrealized_pnl")),
            margin=safe_float(data.get("margin")),
            leverage=safe_int(data.get("leverage")),
            maintenance_margin_rate=safe_float(data.get("maintenance_margin_rate")),
            notional_usd=safe_float(data.get("notional_usd")),
            liquidation_price=safe_float(data.get("liquidation_price")),
            margin_ratio=safe_float(data.get("margin_ratio")),
            timestamp=datetime.fromisoformat(data["timestamp"])
        )

    def set_account_info(self, account: AccountInfo):
        data = {
            "total_equity": str(account.total_equity),
            "available_balance": str(account.available_balance),
            "used_margin": str(account.used_margin),
            "unrealized_pnl": str(account.unrealized_pnl),
            "margin_rate": str(account.margin_rate),
            "timestamp": account.timestamp.isoformat()
        }

        if self._redis_available:
            try:
                self._redis.hset(self._account_key, mapping=data)
                self._redis.expire(self._account_key, 60)
            except Exception as e:
                self._mark_redis_unavailable("set_account_info", e)

        with self._cache_lock:
            self._memory_cache[self._account_key] = data

    def get_account_info(self) -> Optional[AccountInfo]:
        if self._redis_available:
            try:
                data = self._redis.hgetall(self._account_key)
                if data:
                    return AccountInfo(
                        total_equity=safe_float(data.get("total_equity")),
                        available_balance=safe_float(data.get("available_balance")),
                        used_margin=safe_float(data.get("used_margin")),
                        unrealized_pnl=safe_float(data.get("unrealized_pnl")),
                        margin_rate=safe_float(data.get("margin_rate")),
                        timestamp=datetime.fromisoformat(data["timestamp"])
                    )
            except Exception as e:
                self._mark_redis_unavailable("get_account_info", e)

        with self._cache_lock:
            data = self._memory_cache.get(self._account_key)
        if not data:
            return None

        return AccountInfo(
            total_equity=safe_float(data.get("total_equity")),
            available_balance=safe_float(data.get("available_balance")),
            used_margin=safe_float(data.get("used_margin")),
            unrealized_pnl=safe_float(data.get("unrealized_pnl")),
            margin_rate=safe_float(data.get("margin_rate")),
            timestamp=datetime.fromisoformat(data["timestamp"])
        )

    def publish_signal(self, signal_data: Dict[str, Any]) -> bool:
        """发布信号：优先 Redis pub/sub，不可用时降级为直接回调。

        fail-closed：返回 True 表示信号已成功发布/回调，False 表示信号被丢弃
        （Redis 不可用且无回调），调用方据此可观测到信号丢失而非静默吞掉。
        """
        strategy = resolve_signal_strategy(signal_data)
        from kernel.signal_flow_stats import record_signal_flow_event
        record_signal_flow_event("candidate", strategy=strategy)

        # Redis 不可用时直接走回调（无 pub/sub 通道）
        if not self._redis_available:
            published = self._invoke_signal_callback(signal_data)
            record_signal_flow_event(
                "published" if published else "publish_failed",
                strategy=strategy,
                reason="callback" if published else "redis_unavailable_no_callback",
            )
            if not published:
                self._note_signal_drop(self._DROP_NO_CALLBACK, signal_data)
            return published

        channel = f"{self._signal_prefix}trading"
        try:
            message = json.dumps(signal_data)
        except Exception as e:
            record_signal_flow_event(
                "publish_failed",
                strategy=strategy,
                reason="serialization_error",
            )
            logger.error(f"Signal serialization failed: {e}")
            self._note_signal_drop(self._DROP_SERIALIZATION, signal_data, detail=repr(e))
            return False

        try:
            self._redis.publish(channel, message)
            record_signal_flow_event("published", strategy=strategy, reason="redis")
            return True
        except Exception as e:
            self._mark_redis_unavailable("publish_signal", e)
            # 发布失败，尝试直接回调兜底
            published = self._invoke_signal_callback(signal_data)
            record_signal_flow_event(
                "published" if published else "publish_failed",
                strategy=strategy,
                reason="callback_fallback" if published else "redis_and_callback_failed",
            )
            if not published:
                self._note_signal_drop(self._DROP_REDIS_AND_CALLBACK, signal_data,
                                       detail=repr(e))
            return published

    def subscribe_signals(self):
        if self._redis_available:
            try:
                pubsub = self._redis.pubsub()
                pubsub.subscribe(f"{self._signal_prefix}trading")
                return pubsub
            except Exception as e:
                self._mark_redis_unavailable("subscribe_signals", e)

        return None

    def cache_signal(self, symbol: str, signal_data: Dict[str, Any]):
        """缓存信号（供信号处理器去重/查询使用）。

        P0 修复：scheduler._on_strategy_signal 曾调用不存在的 cache_signal 导致
        信号记录链路 AttributeError 中断。现提供内存 + 可选 Redis 双层缓存。
        """
        try:
            key = f"{self._signal_prefix}cache:{symbol}"
            with self._cache_lock:
                self._memory_cache[key] = {
                    "symbol": symbol,
                    "signal": signal_data,
                    "timestamp": datetime.now().isoformat(),
                }
            if self._redis_available:
                try:
                    self._redis.set(key, json.dumps(signal_data), ex=300)
                except Exception as e:
                    self._mark_redis_unavailable("cache_signal", e)
        except Exception as e:
            logger.warning(f"cache_signal error: {e}")

    def set_risk_limit(self, key: str, value: float):
        risk_key = f"{self._risk_prefix}{key}"

        if self._redis_available:
            try:
                self._redis.set(risk_key, value)
                self._redis.expire(risk_key, 3600)
            except Exception as e:
                self._mark_redis_unavailable("set_risk_limit", e)

        with self._cache_lock:
            self._memory_cache[risk_key] = value

    def get_risk_limit(self, key: str, default: float = 0.0) -> float:
        risk_key = f"{self._risk_prefix}{key}"

        if self._redis_available:
            try:
                value = self._redis.get(risk_key)
                if value is not None:
                    return safe_float(value)
            except Exception as e:
                self._mark_redis_unavailable("get_risk_limit", e)

        with self._cache_lock:
            return safe_float(self._memory_cache.get(risk_key, default), default)

    def incr_risk_counter(self, key: str) -> int:
        counter_key = f"{self._risk_prefix}counter:{key}"

        if self._redis_available:
            try:
                return int(self._redis.incr(counter_key))
            except Exception as e:
                self._mark_redis_unavailable("incr_risk_counter", e)

        with self._cache_lock:
            current = self._memory_cache.get(counter_key, 0)
            current += 1
            self._memory_cache[counter_key] = current
            return current

    def reset_risk_counter(self, key: str):
        counter_key = f"{self._risk_prefix}counter:{key}"

        if self._redis_available:
            try:
                self._redis.delete(counter_key)
            except Exception as e:
                self._mark_redis_unavailable("reset_risk_counter", e)

        with self._cache_lock:
            self._memory_cache.pop(counter_key, None)

    def set_strategy_state(self, strategy_name: str, state: Dict[str, Any]):
        key = f"strategy:{strategy_name}:state"
        data = json.dumps(state)

        if self._redis_available:
            try:
                self._redis.set(key, data)
                self._redis.expire(key, 3600)
            except Exception as e:
                self._mark_redis_unavailable("set_strategy_state", e)

        with self._cache_lock:
            self._memory_cache[key] = data

    def get_strategy_state(self, strategy_name: str) -> Optional[Dict[str, Any]]:
        key = f"strategy:{strategy_name}:state"

        if self._redis_available:
            try:
                data = self._redis.get(key)
                if data:
                    return json.loads(data)
            except Exception as e:
                self._mark_redis_unavailable("get_strategy_state", e)

        with self._cache_lock:
            data = self._memory_cache.get(key)
        if not data:
            return None

        return json.loads(data)

    def health_check(self) -> bool:
        """健康检查：Redis 禁用时始终返回 True"""
        if not self._redis_enabled:
            return True
        if self._redis_available:
            try:
                self._redis.ping()
                return True
            except Exception as e:
                self._mark_redis_unavailable("health_check", e)

        # 即使 _redis_available=False 也主动尝试重连
        if self._try_reconnect():
            return True

        return False

    def _try_reconnect(self) -> bool:
        """尝试重新连接 Redis，成功返回 True。使用指数退避避免日志轰炸。"""
        if self._reconnect_suppressed:
            return False

        if self._redis is None:
            try:
                self._redis = redis.Redis(
                    host=self._redis_config["host"],
                    port=self._redis_config["port"],
                    db=self._redis_config["db"],
                    password=self._redis_config.get("password"),
                    decode_responses=True,
                    socket_timeout=5,
                    socket_connect_timeout=5,
                    protocol=2
                )
                self._redis.ping()
                self._redis_available = True
                self._reconnect_failures = 0
                self._reconnect_suppressed = False
                logger.info("Redis initial connection recovered")
                return True
            except Exception as e:
                self._reconnect_failures += 1
                if self._reconnect_failures >= self._max_reconnect_failures:
                    if not self._reconnect_suppressed:
                        self._reconnect_suppressed = True
                        logger.warning(f"Redis unavailable after {self._reconnect_failures} attempts, "
                                     f"suppressing further reconnect logs. Caching disabled.")
                    return False
                # 指数退避：每N次失败只打印一次日志
                if self._reconnect_failures <= 3 or self._reconnect_failures % 5 == 0:
                    logger.debug(f"Redis initial reconnect failed (attempt {self._reconnect_failures}): {e}")
                return False
        try:
            self._redis.ping()
            if not self._redis_available:
                self._redis_available = True
                self._reconnect_failures = 0
                self._reconnect_suppressed = False
                logger.info("Redis reconnected successfully")
            return True
        except Exception as e:
            self._reconnect_failures += 1
            self._redis_available = False
            if self._reconnect_failures >= self._max_reconnect_failures:
                if not self._reconnect_suppressed:
                    self._reconnect_suppressed = True
                    logger.warning(f"Redis unavailable after {self._reconnect_failures} attempts, "
                                 f"suppressing further reconnect logs. Caching disabled.")
                return False
            # 指数退避：每N次失败只打印一次日志
            if self._reconnect_failures <= 3 or self._reconnect_failures % 5 == 0:
                logger.debug(f"Redis reconnect failed (attempt {self._reconnect_failures}): {e}")
            return False

    def _reconnect_loop(self):
        """后台重连循环，使用指数退避调整重试间隔。
        
        P5: 长时间抑制后自动重置，定期尝试恢复Redis连接
        """
        self._last_suppressed_reset = 0.0  # P5: 上次重置抑制的时间戳

        while not self._stop_event.wait(self._reconnect_interval):
            try:
                if self._reconnect_suppressed:
                    # P5: 已停止重试，但每10分钟自动重置抑制状态，给Redis一次恢复机会
                    now = time.time()
                    if now - self._last_suppressed_reset > 600:  # 10分钟
                        self._reconnect_suppressed = False
                        self._reconnect_failures = 0
                        self._last_suppressed_reset = now
                        logger.info("Redis reconnect suppression reset after 10min, attempting recovery")
                        self._try_reconnect()
                    else:
                        self._stop_event.wait(300)
                    continue
                if not self.health_check():
                    self._try_reconnect()
                    # 指数退避：失败越多，等待越久（上限5分钟）
                    if self._reconnect_failures > 0:
                        backoff = min(300, self._reconnect_interval * (2 ** min(self._reconnect_failures, 5)))
                        self._stop_event.wait(backoff)
            except Exception as e:
                logger.error(f"Reconnect loop error: {e}")

    def start_reconnect_task(self):
        """启动后台重连任务（幂等，重复调用安全）。"""
        if self._reconnect_task is not None and self._reconnect_task.is_alive():
            return
        self._stop_event.clear()
        self._reconnect_task = threading.Thread(
            target=self._reconnect_loop, daemon=True
        )
        self._reconnect_task.start()
        logger.info("Redis reconnect task started")

    def stop_reconnect_task(self):
        """停止后台重连任务。"""
        self._stop_event.set()
        if self._reconnect_task is not None:
            self._reconnect_task.join(timeout=5)
        logger.info("Redis reconnect task stopped")