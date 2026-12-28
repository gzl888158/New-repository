"""OKX 交易所客户端封装，提供多 API 密钥轮询、REST 与 WebSocket 行情和交易接口。"""
import asyncio
import json
import hmac
import hashlib
import math
import base64
import os
import random
import time
import threading
from collections import deque
from datetime import datetime
from typing import Dict, Any, List, Optional
from loguru import logger
import websockets
import aiohttp

from kernel import contracts as contract_math
import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type, before_sleep_log

# websockets v13+ 用 .state 代替 .open，兼容性辅助
try:
    from websockets.protocol import State as _ws_State
    _WS_OPEN_STATE = _ws_State.OPEN
except ImportError:
    _WS_OPEN_STATE = None  # 旧版使用 .open 属性

from core.models import TickData, BarData, Position, AccountInfo, FundingRate
from kernel.order_ownership import is_own_order, prefix_from_config
from kernel import ip_rejection_recovery as ip_recovery
from kernel.algo_order_scope import algo_client_id, is_own_algo_id
from core.account_equity import parse_equity_breakdown
# 台账#362/#392：交易所时间戳与本机时钟的差由 utils.clock_skew 统一折算
# （一把尺：年龄判据只在 clock_skew.ticker_freshness() 里写一次，不在此重写）
from utils import clock_skew
from kernel._r293_io_resilience import maybe_log_proxy_restore

class APIKeyPool:
    """API密钥池 - 轮询多个密钥解决限流问题"""

    def __init__(self, api_keys: List[Dict[str, str]]):
        self._keys = api_keys
        self._index = 0
        self._lock = threading.Lock()
        self._rate_limited = {}  # 记录每个密钥的限流恢复时间

    @property
    def count(self) -> int:
        return len(self._keys)

    def get_current(self) -> Dict[str, str]:
        """获取当前API密钥"""
        with self._lock:
            now = time.time()
            # 如果当前密钥被限流，跳过它
            current_key = self._keys[self._index]["api_key"]
            if current_key in self._rate_limited:
                if now < self._rate_limited[current_key]:
                    # 切换到下一个可用的
                    self._index = (self._index + 1) % len(self._keys)
                else:
                    # 限流已过，清除标记
                    del self._rate_limited[current_key]
            return self._keys[self._index].copy()

    def next(self) -> Dict[str, str]:
        """切换到下一个API密钥并返回"""
        with self._lock:
            self._index = (self._index + 1) % len(self._keys)
            return self._keys[self._index].copy()

    def mark_rate_limited(self, api_key: str, duration_seconds: int = 10):
        """标记某个API密钥为限流状态"""
        with self._lock:
            self._rate_limited[api_key] = time.time() + duration_seconds
            # 立即切换到下一个
            self._index = (self._index + 1) % len(self._keys)

    def reset(self):
        """重置所有限流状态"""
        with self._lock:
            self._rate_limited.clear()

class OKXClient(ip_recovery.IpRejectionRecoveryMixin):
    _POS_MODE_TTL_SEC = 600.0   # posMode 成功值的复用窗口，超时后重查以感知账户切换（#81）
    _POS_MODE_RETRY_SEC = 60.0  # posMode 查询失败后的重试间隔，避免逐单打爆 /account/config

    def __init__(self, config: Dict[str, Any]):
        # 支持多API密钥配置
        api_keys_config = config["okx"].get("api_keys", [])

        if api_keys_config and len(api_keys_config) > 0:
            # 使用API密钥池
            self._api_pool = APIKeyPool(api_keys_config)
            current = self._api_pool.get_current()
            self.api_key = current["api_key"]
            self.secret_key = current["secret_key"]
            self.passphrase = current["passphrase"]
            logger.info(f"API密钥池已初始化: {self._api_pool.count}个密钥")
        else:
            # 单密钥模式（兼容旧配置）
            self._api_pool = None
            self.api_key = config["okx"]["api_key"]
            self.secret_key = config["okx"]["secret_key"]
            self.passphrase = config["okx"]["passphrase"]

        self.is_testnet = config["okx"]["is_testnet"]
        self.rest_url = config["okx"]["rest_url"]
        self.ws_public_url = config["okx"]["websocket_url"]
        self.ws_private_url = config["okx"]["websocket_private_url"]
        self.proxy = config["okx"].get("proxy")
        # 境内直连被墙时关闭直连回退：代理失败仅切换/重试代理，不切直连、不临时禁用全部代理
        self.allow_direct_fallback = bool(config["okx"].get("allow_direct_fallback", False))
        # 破坏性撤单的作用域边界：只有带本系统 clOrdId 前缀的单才认定为本系统下单
        self._cl_ord_id_prefix = prefix_from_config(config)

        # ── 多代理源自动切换 ──
        # proxy_list 优先级 > proxy 单值；为空时无代理（直连）
        _proxy_list_raw = config["okx"].get("proxy_list")
        if _proxy_list_raw and isinstance(_proxy_list_raw, list):
            self._proxy_list = [p.strip() for p in _proxy_list_raw
                                if p and isinstance(p, str) and p.strip()]
        elif self.proxy:
            self._proxy_list = [self.proxy]
        else:
            self._proxy_list = []
        # 兼容旧字段：self.proxy 始终指向当前活跃代理（供日志/外部读取）
        self.proxy = self._proxy_list[0] if self._proxy_list else None
        # 每个代理独立的失败计数 / 禁用截止时间 / 退避周期
        self._proxy_states: Dict[str, Dict[str, float]] = {
            p: {"fail_count": 0, "disabled_until": 0.0, "disable_cycle": 0}
            for p in self._proxy_list
        }
        self._current_proxy_idx = 0  # 当前活跃代理在 _proxy_list 中的索引
        self._proxy_fail_threshold = 3  # 单代理连续失败次数阈值，超过则禁用该代理并切换
        self._proxy_disable_duration = 60.0  # 单代理禁用基础时长（秒）
        self._proxy_max_disable = 600.0  # 单代理禁用上限（秒）

        self._session = self._new_proxied_session()
        self._async_session: Optional[aiohttp.ClientSession] = None
        self._async_session_direct: Optional[aiohttp.ClientSession] = None  # 直连备用 async session（代理故障降级）
        self._timeout = 15  # 全局请求超时15秒
        self._connect_timeout = 5  # 连接(含TLS握手)超时5秒：代理故障时快速失败并降级直连
        if self.proxy:
            logger.info(f"Using proxy: {self.proxy}")
        # 直连备用session（代理故障时降级使用，显式清除代理防止环境变量干扰）
        self._session_direct = self._new_direct_session()
        # 代理恢复探测：代理被禁用后主动探测其是否恢复，避免半死代理被盲目重连
        self._proxy_probe_path = "/api/v5/public/time"  # 轻量探测端点（OKX服务器时间）
        self._proxy_probe_interval = 30.0  # 代理禁用期间每隔30秒探测一次
        self._proxy_probe_timeout = 3.0  # 探测超时（轻量探测，快速失败，不阻塞交易核心）
        self._proxy_last_probe_ts = 0.0  # 上次探测时间戳
        self._proxy_probe_in_progress = False  # 探测去重标志，防止并发重复探测

        # #361: 白名单拒绝（50110）归因账本（出口不唯一 ⇒ 按出口去重；判据见 kernel/ip_rejection_recovery）
        self._ip_ledger = ip_recovery.new_ledger(self)

        # P5: API延迟韧性 - 自适应超时和延迟熔断
        self._latency_ema = 0.0  # 延迟指数移动平均（ms）
        self._latency_ema_alpha = 0.2  # EMA平滑系数
        self._latency_samples: deque = deque(maxlen=20)  # 最近20次延迟采样
        self._latency_circuit_open = False  # 延迟熔断开关
        self._latency_circuit_opened_at = 0.0  # 熔断开启时间
        self._latency_circuit_cooldown = 60.0  # 熔断冷却60秒
        self._latency_critical_threshold = 20000  # P7: 延迟>20秒触发熔断检查（10s太敏感，API延迟5-15s很常见）
        self._latency_critical_count = 0  # 连续高延迟计数
        self._latency_critical_count_max = 5  # P7: 连续5次高延迟触发熔断（3次太敏感）
        self._adaptive_timeout_min = 20  # P7: 自适应超时下限20s（15s太短，API延迟经常10-15s）
        self._adaptive_timeout_max = 60  # P7: 自适应超时上限60s（45s不足应对极端延迟）

        self._ws_public = None
        self._ws_private = None
        self._ws_running = False
        self._subscribed_public_channels: List[Dict[str, Any]] = []
        self._subscribed_private_channels: List[Dict[str, Any]] = []
        self._subscribed_symbols: List[str] = []
        self._books_last_sequence: Dict[str, int] = {}
        self._books_resync_pending: set = set()

        # 连接状态跟踪
        self._ws_public_connected = False
        self._ws_private_connected = False
        self._ws_public_last_pong = 0.0
        self._ws_private_last_pong = 0.0
        self._ws_public_last_data = 0.0
        self._ws_private_last_data = 0.0
        self._ws_heartbeat_interval = 30  # OKX要求30秒内发送ping
        self._ws_pong_timeout = 30  # P2: 30s (API延迟4000-7000ms，15s太激进)
        self._ws_data_timeout = max(10.0, float(config.get("market_data", {}).get("ws_data_stall_reconnect_seconds", 120)))
        self._ws_reconnect_lock_public = asyncio.Lock()
        self._ws_reconnect_lock_private = asyncio.Lock()
        self._ws_public_tasks: List[asyncio.Task] = []
        self._ws_private_tasks: List[asyncio.Task] = []
        self._ws_public_reconnecting = False
        self._ws_private_reconnecting = False
        self._ws_private_logged_in = False

        self.tick_callback = None
        self.order_callback = None

        # 风控埋点回调（由scheduler注入RiskGate的record_api_call/record_latency）
        self._on_api_call = None
        self._on_latency = None
        self.position_callback = None

        # instrument info 缓存（symbol -> info dict），避免每次下单都发HTTP请求
        self._instrument_cache: Dict[str, Dict[str, Any]] = {}
        self._instrument_cache_ts: Dict[str, float] = {}
        self._instrument_cache_ttl = 3600  # 缓存1小时
        self._instrument_cache_lock = threading.Lock()  # P3: 保护缓存跨线程访问

        # 全局REST请求频率控制：每个窗口最多N次请求，避免触发429限流
        self._rest_request_times: deque = deque(maxlen=50)
        self._rest_rate_limit_window = 2.0  # 2秒窗口
        self._rest_max_requests_per_window = 10  # 最多10次/2秒 = 5次/秒
        self._rest_rate_limit_lock = threading.Lock()  # P3: 保护 deque 跨线程访问

        # P23: 异步请求并发信号量，防止同时发出过多请求触发429
        self._async_request_semaphore = asyncio.Semaphore(5)  # 最多5个并发请求

        # P26: 网络健康追踪 - 自适应降级
        self._network_fail_count = 0  # 连续网络失败计数
        self._network_healthy = True  # 网络健康状态
        self._network_health_lock = threading.Lock()  # P3: 保护网络健康状态跨线程访问
        self._kline_cache = {}  # P4-3: K线数据缓存 {key: {"data": [...], "ts": timestamp}}
        self._network_fail_threshold = 3  # 连续3次失败判定为网络降级
        self._network_recovery_threshold = 2  # 连续2次成功恢复网络
        self._network_success_count = 0  # 连续成功计数（用于恢复判定）
        self._positions_cache = None  # 持仓缓存
        self._pos_mode = None  # v5: 账户持仓模式缓存（net_mode/long_short_mode，惰性查询）
        self._pos_mode_ts = 0.0  # posMode 成功取值时间（TTL 判定，#81）
        self._pos_mode_failed_ts = 0.0  # posMode 最近一次查询失败时间（限频重试，#81）
        self._positions_cache_ts = 0.0  # 持仓缓存时间戳
        # 网络降级时延长缓存TTL
        self._positions_cache_ttl_normal = 15  # 正常15秒
        self._positions_cache_ttl_degraded = 300  # 降级300秒

        # 网络断连告警：连续 N 次失败时写入醒目告警，避免"静默无单"不易察觉
        self._consecutive_net_fail = 0  # 跨请求类型统一的连续网络失败计数
        self._net_alert_threshold = 5   # 连续失败达到该阈值时发出明显告警
        self._net_alert_emitted = False  # 是否已发出断连告警（避免刷屏，恢复后重置）
        self._disconnect_cancel_needed = False  # 断连后需在恢复时撤掉挂单（等位挂单暴露保护）
        self._disconnect_cancel_in_progress = False  # 撤单进行中标志，避免撤单请求失败再次触发断连告警

        # P5-1: 429限流追踪 - 防止限流风暴
        self._rate_limited_until = 0.0  # 限流恢复时间戳
        self._rate_limit_429_count = 0  # 429计数
        self._rate_limit_429_reset_ts = 0.0  # 429计数重置时间

        # P27: 网络降级冷却 - 防止重试风暴导致CPU 100%
        self._network_degraded_since = 0.0  # 网络开始降级的时间戳
        self._network_degraded_cooldown = 60.0  # 降级后60秒内减少非关键请求
        self._last_retry_storm_warning = 0.0  # 上次重试风暴警告时间
        self._retry_storm_count = 0  # 重试风暴计数
        self._retry_storm_threshold = 5  # P30: 5秒内超过此数触发风暴保护(原10)

        # P28: Ticker缓存 - 减少网络不稳定时的重复API调用
        self._ticker_cache: Dict[str, Dict[str, Any]] = {}  # {symbol: {"data": ticker, "ts": timestamp}}
        self._ticker_cache_ttl_normal = 2.0  # 正常2秒
        self._ticker_cache_ttl_degraded = 30.0  # 降级30秒
        self._ticker_max_server_age_seconds = max(
            0.0,
            float(config.get("market_data", {}).get("ticker_max_server_age_seconds", 5.0)),
        )
        market_data_config = config.get("market_data", {})
        self._funding_rate_cache: Dict[str, Dict[str, Any]] = {}
        self._funding_rate_cache_ttl = max(
            0.0, float(market_data_config.get("funding_rate_cache_ttl_seconds", 60.0))
        )
        self._funding_rate_settlement_window = max(
            0.0, float(market_data_config.get("funding_rate_settlement_window_seconds", 120.0))
        )
        self._funding_rate_settlement_ttl = max(
            0.0, float(market_data_config.get("funding_rate_settlement_ttl_seconds", 10.0))
        )
        self._funding_rate_stale_fallback_ttl = max(
            self._funding_rate_cache_ttl,
            float(market_data_config.get("funding_rate_stale_fallback_ttl_seconds", 300.0)),
        )
        self._funding_history_cache: Dict[str, Dict[str, Any]] = {}
        self._funding_history_cache_ttl = max(
            0.0, float(market_data_config.get("funding_rate_history_ttl_seconds", 1800.0))
        )
        self._orderbook_min_depth = max(1, int(config.get("market_data", {}).get("orderbook_min_depth", 1)))

    def _get_current_keys(self) -> Dict[str, str]:
        """获取当前使用的API密钥（支持密钥池）"""
        if self._api_pool:
            keys = self._api_pool.get_current()
            self.api_key = keys["api_key"]
            self.secret_key = keys["secret_key"]
            self.passphrase = keys["passphrase"]
        return {
            "api_key": self.api_key,
            "secret_key": self.secret_key,
            "passphrase": self.passphrase
        }

    def _rotate_key(self):
        """切换到下一个API密钥"""
        if self._api_pool and self._api_pool.count > 1:
            old_key = self.api_key
            keys = self._api_pool.next()
            self.api_key = keys["api_key"]
            self.secret_key = keys["secret_key"]
            self.passphrase = keys["passphrase"]
            logger.debug(f"API密钥切换: {old_key[:8]}... -> {self.api_key[:8]}...")

    @property
    def is_network_healthy(self) -> bool:
        """P26: 网络健康状态 - 供其他模块查询"""
        return self._network_healthy

    @property
    def is_network_degraded(self) -> bool:
        """P27: 网络是否处于降级状态（含冷却期和429限流）"""
        # P5-1: 429限流也视为网络降级
        if self._rate_limited_until > 0 and time.time() < self._rate_limited_until:
            return True
        if not self._network_healthy:
            return True
        # 刚恢复后也保持一段冷却期
        if self._network_degraded_since > 0:
            elapsed = time.time() - self._network_degraded_since
            if elapsed < self._network_degraded_cooldown:
                return True
        return False

    # ──────────────────────────────────────────────────────────
    # 多代理源自动切换：代理获取 / 失败标记 / 成功标记
    # 设计原则：代理获取、失败判定、回退策略解耦；回退（切换代理）只在编排层发生。
    # ──────────────────────────────────────────────────────────

    def active_proxy(self) -> str:
        """台账#362：给编排层的公开只读出口——当前实际使用的代理 URL（直连时为空串）。

        周期刷新时钟偏移要用**与行情同一出口**去探测，否则测出来的偏移与真实数据路径
        不同源（代理往返 0.8–1.5 s 正好落在新鲜度阈值的量级上）。
        """
        return self._get_active_proxy() or ""

    def _get_active_proxy(self) -> Optional[str]:
        """返回当前可用的代理 URL（跳过被禁用的代理，轮询切换）。

        规则：
        - 无代理列表 → 返回 None（直连）
        - 从当前索引开始轮询，返回第一个未被禁用的代理
        - 若全部被禁用：
          * allow_direct_fallback=True → 返回 None（直连兜底）
          * allow_direct_fallback=False → 返回列表第一个代理（强制走代理，让上层重试）
        """
        proxy_list = getattr(self, "_proxy_list", []) or []
        if not proxy_list:
            return None
        n = len(proxy_list)
        now = time.time()
        for offset in range(n):
            idx = (self._current_proxy_idx + offset) % n
            proxy_url = proxy_list[idx]
            state = getattr(self, "_proxy_states", {}).get(proxy_url, {})
            disabled_until = state.get("disabled_until", 0.0)
            if now >= disabled_until:
                # 冷却期已过（且之前确实被冷却过）：重置失败计数和冷却时间，给代理重新评估的机会
                # disabled_until == 0 表示从未被冷却，不重置 fail_count（让失败计数正常累加）
                if disabled_until > 0 and state.get("fail_count", 0) > 0:
                    state["fail_count"] = 0
                    state["disabled_until"] = 0.0
                # 找到可用代理，更新当前索引
                if idx != self._current_proxy_idx:
                    self._current_proxy_idx = idx
                    self.proxy = proxy_url
                    logger.info(f"Proxy switched to: {proxy_url}")
                return proxy_url
        # 全部被禁用
        if self.allow_direct_fallback:
            return None
        # 不允许直连：返回第一个代理（上层会重试，等待禁用到期或探测恢复）
        first = self._proxy_list[0]
        self._current_proxy_idx = 0
        self.proxy = first
        return first

    def _get_request_attempt_limits(self) -> tuple[int, int]:
        """Return bounded total attempts and API-key retry attempts."""
        api_pool_count = getattr(self, "_api_pool", None)
        api_attempts = min(api_pool_count.count if api_pool_count else 1, 3)
        network_healthy = getattr(self, "_network_healthy", True)
        if not network_healthy:
            api_attempts = 1
        if getattr(self, "_is_rate_limited", lambda: False)():
            return 1, 1

        proxy_list = getattr(self, "_proxy_list", []) or []
        proxy_attempts = min(len(proxy_list), 3)
        return max(api_attempts, proxy_attempts, 1), api_attempts

    @staticmethod
    def _is_connection_refused(exc) -> bool:
        """判断代理连接异常是否为「连接被拒」（目标端口无监听，永久死）而非「超时」（半死）。

        区分意义：无监听的代理（如 Clash 实例未启动）短时间内不会恢复，应直接拉满冷却，
        避免在死代理上反复空转并产生噪音；半死代理（TCP 可连但握手挂起）则维持指数退避，
        等待其自行恢复。异常可能被 urllib3/aiohttp/websockets 多层包装，需沿
        __cause__/__context__ 链下钻到最底层原因。
        """
        if exc is None:
            return False
        cur = exc
        seen = set()
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            if type(cur).__name__ == "ConnectionRefusedError":
                return True
            # 注意：urllib3 的 ProxyError 对超时与拒绝的 message 都是 "Cannot connect to proxy."，
            # 不能据此判断；必须下钻到底层（TimeoutError vs NewConnectionError/ConnectionRefusedError）。
            msg = (str(cur) + " " + repr(cur)).lower()
            if ("connection refused" in msg or "actively refused" in msg or "10061" in msg):
                return True
            # errno.ECONNREFUSED：Windows 10061 / Linux 111
            errno = getattr(cur, "errno", None)
            if errno in (10061, 111):
                return True
            cur = cur.__cause__ or cur.__context__
        return False

    def _mark_proxy_failed(self, proxy_url: Optional[str], hard_fail: bool = False) -> None:
        """标记某个代理失败，达到阈值或确认连接被拒后禁用并切换。

        仅禁用单个代理，不影响其他代理；不会触发全局代理禁用（消除死亡螺旋）。
        若该代理已处于禁用冷却期，则不再累加失败计数和退避周期（避免 allow_direct_fallback=False
        时强制复用被禁用代理导致退避周期在数秒内飙到上限）。

        hard_fail=True 表示「连接被拒」（目标无监听，永久死），冷却直接拉满 _proxy_max_disable，
        避免在死代理上反复重试；否则维持指数退避（适用于半死/超时类软故障）。
        """
        if not proxy_url or proxy_url not in self._proxy_states:
            return
        state = self._proxy_states[proxy_url]
        now = time.time()
        # 已在冷却期内：不再累加，避免退避周期指数飙升
        if now < state.get("disabled_until", 0.0):
            return
        state["fail_count"] = state.get("fail_count", 0) + 1
        if hard_fail or state["fail_count"] >= self._proxy_fail_threshold:
            state["disable_cycle"] = state.get("disable_cycle", 0) + 1
            if hard_fail:
                backoff = self._proxy_max_disable
            else:
                backoff = min(
                    self._proxy_max_disable,
                    self._proxy_disable_duration * (2 ** (state["disable_cycle"] - 1)),
                )
            state["disabled_until"] = now + backoff
            logger.warning(f"Proxy {proxy_url} disabled for {backoff}s (cycle={state['disable_cycle']}, fail_count={state['fail_count']}, hard_fail={hard_fail}), switching to next proxy")
            # 切换到下一个代理索引
            n = len(self._proxy_list)
            if n > 1:
                self._current_proxy_idx = (self._current_proxy_idx + 1) % n
                self.proxy = self._proxy_list[self._current_proxy_idx]

    def _mark_proxy_success(self, proxy_url: Optional[str]) -> None:
        """标记某个代理成功：重置其失败计数和禁用状态。"""
        if not proxy_url or proxy_url not in self._proxy_states:
            return
        state = self._proxy_states[proxy_url]
        if state.get("fail_count", 0) > 0 or state.get("disabled_until", 0.0) > 0:
            state["fail_count"] = 0
            state["disable_cycle"] = 0
            state["disabled_until"] = 0.0
            maybe_log_proxy_restore(proxy_url)

    def _on_network_failure(self):
        """网络断连告警：统一失败计数，连续 N 次失败时写入醒目告警。

        供同步 _make_request 与异步 _async_make_request_inner 的异常分支调用，
        跨请求类型聚合计数，避免每请求一条 ERROR 淹没在日志中而"静默无单"。
        """
        # 撤单过程中产生的网络失败不重复计数，避免撤单触发断连告警形成循环
        if self._disconnect_cancel_in_progress:
            return
        self._consecutive_net_fail += 1
        if self._consecutive_net_fail >= self._net_alert_threshold:
            self._network_healthy = False
            self._network_degraded_since = time.time()
            # 断连后标记：恢复时需撤掉所有挂单，避免旧限价/等位挂单在跳空后以不利价格成交
            self._disconnect_cancel_needed = True
            if not self._net_alert_emitted:
                self._net_alert_emitted = True
                logger.error(f"[NETWORK-DOWN] 连续 {self._consecutive_net_fail} 次网络断连，无法访问 OKX，无法开单/平仓，请检查网络与代理 (proxy={self.proxy})。")

    def _on_network_success(self):
        """网络恢复：状态复位，并**就地**撤销断连期间遗留的挂单（同步 REST 扇出）。

        只有一个入口名，与 `_on_network_failure` 同形；差别在调用方怎么用它：
        - 同步 `_make_request` 就地调用——它常跑在执行器线程里，那里没有运行中的事件循环，
          `asyncio.create_task` 会直接抛 `no running event loop`（#166 的同类现场）。
        - 异步 `_async_make_request_inner` 必须 `await asyncio.to_thread(self._on_network_success)`
          ——扇出是 `get_orders()` ＋ 每张挂单一次 `cancel_order()` 的同步 REST（#441）：09:21:37
          那份 dump 就是在 async 请求路径里就地跑它，当时在途单为 0 只付了一次查单就冻了 2.36 s，
          网格有 N 张挂单时按 #431 实测分布（中位 2.08 s／p90 6.58 s）会冻住 N×2 s 量级——
          被冻住的正是同循环上的心跳、止损与后续撤单本身。
        """
        if self._begin_disconnect_cancel():
            self._cancel_all_orders_after_disconnect()

    def _begin_disconnect_cancel(self) -> bool:
        """复位断连计数/告警，并判定本次调用方是否应执行断连撤单。

        返回 True＝把 need 交给本调用方消费（已在此处清空）；False＝什么都不用做。
        已有扇出在途时**保留** need：旧写法先清再让扇出早退，等于把第二次恢复的撤单吞掉。
        """
        if self._consecutive_net_fail > 0 or not self._network_healthy or self._net_alert_emitted:
            if self._net_alert_emitted:
                logger.warning("[NETWORK-RECOVERED] 网络已恢复，交易系统恢复正常开单。")
            self._consecutive_net_fail = 0
            self._net_alert_emitted = False
            self._network_healthy = True
            self._network_success_count = 0

        # 断连后恢复：撤销所有挂单，避免断连期间市场跳空导致旧限价/等位挂单以不利价格成交
        if not self._disconnect_cancel_needed:
            return False
        if self._disconnect_cancel_in_progress:
            return False
        self._disconnect_cancel_needed = False
        return True

    def _cancel_all_orders_after_disconnect(self):
        """断连恢复后撤销普通挂单（等位挂单暴露保护）。

        仅撤销普通限价/等位挂单，不撤销 algo 条件单（TP/SL 保护单）。
        断连恢复不应破坏持仓的保护单体系；TP/SL 由 heartbeat 自动维护。

        只撤销带本系统 clOrdId 前缀的单：同一账户并存的用户手动单/第三方单
        （clOrdId 为空或为 OKX 生成的 O{ordId}）不得被撤销。

        用 _disconnect_cancel_in_progress 标志隔离撤单过程中的网络失败，
        避免撤单请求再次触发 _on_network_failure 造成告警抖动/重复撤单。
        """
        if self._disconnect_cancel_in_progress:
            return
        self._disconnect_cancel_in_progress = True
        try:
            cancelled_orders = 0
            foreign_orders: list = []
            errors: list = []
            legs: dict = {}
            # 仅撤销普通挂单，不撤销 algo 条件单（TP/SL 保护单）
            try:
                # #446: `get_orders()` 默认只给 SWAP 腿，现货网格的等位限价单（`okxqtspot…`，
                # 今日实测存活 26.5–322.2 s）从未被这条扇出扫到；按 ordId 去重防重复撤单。
                legs = {leg: (self.get_orders(inst_type=leg) or []) for leg in ("SWAP", "SPOT")}
                pending = list({
                    str(o.get("ordId") or ""): o
                    for rows in legs.values()
                    for o in rows
                }.values())
                for order in pending:
                    inst_id = order.get("instId", "")
                    ord_id = order.get("ordId", "")
                    if not inst_id or not ord_id:
                        continue
                    if not is_own_order(order.get("clOrdId"), self._cl_ord_id_prefix):
                        foreign_orders.append(f"{inst_id}:{ord_id}")
                        continue
                    if self.cancel_order(inst_id, ord_id) is not None:
                        cancelled_orders += 1
                    else:
                        errors.append(f"撤单失败: {inst_id} {ord_id}")
            except Exception as e:
                errors.append(f"撤销普通挂单异常: {e}")

            # #463: 判词必须点名两条腿各自查到几条——只有 `0 单` 时，「两腿都枚举了」与
            # 「只枚举了 SWAP」在日志里一模一样，#446 的验收因此永远读不到（今日 32 次扇出全是 0 单）。
            logger.warning(f"[DISCONNECT-CANCEL] 网络恢复后撤销普通挂单 {cancelled_orders} 单"
                           f"（枚举挂单 SWAP {len(legs.get('SWAP', []))}／SPOT {len(legs.get('SPOT', []))}，"
                           "algo 条件单已跳过，保护持仓 TP/SL 不受影响）"
                           + (f"，跳过非本系统挂单 {len(foreign_orders)} 单: {foreign_orders[:10]}" if foreign_orders else "")
                           + (f"，错误: {errors}" if errors else ""))
        except Exception as e:
            logger.error(f"[DISCONNECT-CANCEL] 撤单异常: {e}")
        finally:
            self._disconnect_cancel_in_progress = False

    def _probe_proxy_recovery(self) -> bool:
        """代理恢复探测（同步）：代理被禁用期间主动探测当前活跃代理是否恢复。

        用极短超时通过代理请求 OKX 轻量端点 /api/v5/public/time，
        成功则判定代理恢复并重置该代理的禁用状态，失败保持禁用。
        仅在代理被禁用且到达探测间隔时调用，返回 True 表示可切回代理。
        """
        now = time.time()
        if now - self._proxy_last_probe_ts < self._proxy_probe_interval:
            return False
        if self._proxy_probe_in_progress:
            return False
        self._proxy_last_probe_ts = now
        self._proxy_probe_in_progress = True
        try:
            current_proxy = self._get_active_proxy()
            if not current_proxy:
                return False
            url = f"{self.rest_url}{self._proxy_probe_path}"
            resp = self._session.get(
                url,
                headers={"Content-Type": "application/json"},
                timeout=(self._proxy_probe_timeout, self._proxy_probe_timeout),
                proxies={"http": current_proxy, "https": current_proxy},
            )
            if resp.status_code < 400:
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                if data.get("code") == "0" or resp.status_code == 200:
                    self._mark_proxy_success(current_proxy)
                    logger.info(f"[PROXY-RECOVERED] 代理 {current_proxy} 恢复探测成功。")
                    return True
            logger.debug(f"Proxy probe failed: HTTP {resp.status_code}")
            return False
        except Exception as e:
            logger.debug(f"Proxy probe exception: {type(e).__name__}: {e}")
            return False
        finally:
            self._proxy_probe_in_progress = False

    async def _probe_proxy_recovery_async(self) -> bool:
        """代理恢复探测（异步）：使用 aiohttp 临时会话，避免阻塞事件循环。"""
        now = time.time()
        if now - self._proxy_last_probe_ts < self._proxy_probe_interval:
            return False
        if self._proxy_probe_in_progress:
            return False
        self._proxy_last_probe_ts = now
        self._proxy_probe_in_progress = True
        try:
            current_proxy = self._get_active_proxy()
            if not current_proxy:
                return False
            url = f"{self.rest_url}{self._proxy_probe_path}"
            timeout = aiohttp.ClientTimeout(total=self._proxy_probe_timeout)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get(url, proxy=current_proxy) as resp:
                    if resp.status < 400:
                        try:
                            data = await resp.json()
                        except Exception:
                            data = {}
                        if data.get("code") == "0" or resp.status == 200:
                            self._mark_proxy_success(current_proxy)
                            logger.info(f"[PROXY-RECOVERED] 代理 {current_proxy} 恢复探测成功。")
                            return True
            return False
        except Exception as e:
            logger.debug(f"Async proxy probe exception: {type(e).__name__}: {e}")
            return False
        finally:
            self._proxy_probe_in_progress = False

    def _handle_429_rate_limit(self):
        """P5-1: 处理429限流，全局降级和动态退避"""
        now = time.time()
        # 重置窗口内的429计数
        if now - self._rate_limit_429_reset_ts > 60:
            self._rate_limit_429_count = 0
            self._rate_limit_429_reset_ts = now

        self._rate_limit_429_count += 1

        # 根据429频率动态设置恢复时间
        if self._rate_limit_429_count <= 2:
            backoff = 10
        elif self._rate_limit_429_count <= 5:
            backoff = 30
            # 减少并发数
            self._async_request_semaphore = asyncio.Semaphore(2)
        else:
            backoff = 60
            self._async_request_semaphore = asyncio.Semaphore(1)
            # 连续多次429，标记为网络降级
            self._network_healthy = False
            self._network_degraded_since = now
            logger.warning(f"P5-1: Network degraded due to {self._rate_limit_429_count} 429s in 60s")

        self._rate_limited_until = now + backoff
        logger.debug(f"P5-1: 429 rate limited, backoff={backoff}s, count={self._rate_limit_429_count}")

    def _is_rate_limited(self) -> bool:
        """P5-1: 检查是否处于429限流恢复期"""
        if self._rate_limited_until > 0 and time.time() < self._rate_limited_until:
            return True
        return False

    def _should_skip_non_critical_request(self) -> bool:
        """P27: 网络降级时是否应跳过非关键请求"""
        if self.is_network_degraded:
            # 随机跳过50%的非关键请求以减轻负载
            return random.random() < 0.5
        return False

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        """安全地将值转换为float，处理空字符串和None
        OKX API返回的数值字段为字符串格式，当值为空时返回""而非"0"，
        直接float("")会抛出ValueError。
        """
        if value is None or value == "":
            return default
        try:
            return float(value)
        except (ValueError, TypeError):
            return default

    def _handle_rate_limit(self):
        """处理限流：标记当前密钥并切换，延长退避时间（异步安全）"""
        if self._api_pool and self._api_pool.count > 1:
            current_key = self.api_key
            backoff_seconds = self._get_rate_limit_backoff()
            self._api_pool.mark_rate_limited(current_key, duration_seconds=backoff_seconds)
            keys = self._api_pool.get_current()
            self.api_key = keys["api_key"]
            self.secret_key = keys["secret_key"]
            self.passphrase = keys["passphrase"]
            logger.warning(f"触发限流，切换API密钥: {current_key[:8]}... -> {self.api_key[:8]}... (退避{backoff_seconds}s)")
        else:
            backoff = self._get_rate_limit_backoff()
            logger.warning(f"单密钥模式触发限流，等待{min(backoff, 5)}秒后重试")
            # 尝试使用异步sleep，失败则降级为同步sleep
            try:
                loop = asyncio.get_running_loop()
                if loop.is_running():
                    # 在异步上下文中无法直接await，由调用方使用_async_rate_limit_backoff处理
                    logger.warning("Rate limit in async context, caller should use _async_rate_limit_backoff")
                    return
            except RuntimeError:
                pass
            time.sleep(min(backoff, 5))

    def _get_rate_limit_backoff(self) -> int:
        """获取限流退避时间（指数退避，最大60秒）"""
        if not hasattr(self, '_rate_limit_count'):
            self._rate_limit_count = 0
            self._last_rate_limit_time = 0

        now = time.time()
        if now - self._last_rate_limit_time > 300:
            self._rate_limit_count = 0

        self._rate_limit_count += 1
        self._last_rate_limit_time = now

        base = 10
        backoff = min(60, base * (2 ** (self._rate_limit_count - 1)))
        return int(backoff)

    async def _async_rate_limit_backoff(self):
        """异步版本的限流退避（在异步上下文中使用）"""
        backoff = self._get_rate_limit_backoff()
        logger.warning(f"异步限流退避：等待{min(backoff, 5)}秒")
        await asyncio.sleep(min(backoff, 5))

    # P5: API延迟韧性方法
    def _track_latency(self, latency_ms: float):
        """追踪API延迟，维护EMA和采样窗口"""
        if latency_ms <= 0:
            return

        self._latency_samples.append(latency_ms)

        # EMA平滑
        if self._latency_ema == 0.0:
            self._latency_ema = latency_ms
        else:
            self._latency_ema = (self._latency_ema_alpha * latency_ms +
                                 (1 - self._latency_ema_alpha) * self._latency_ema)

        # 延迟熔断检查
        if latency_ms > self._latency_critical_threshold:
            self._latency_critical_count += 1
            if self._latency_critical_count >= self._latency_critical_count_max:
                self._latency_circuit_open = True
                self._latency_circuit_opened_at = time.time()
                logger.error(f"API latency circuit breaker OPEN: EMA={self._latency_ema:.0f}ms, last={latency_ms:.0f}ms, consecutive_critical={self._latency_critical_count}")
        else:
            # 延迟正常，递减计数
            self._latency_critical_count = max(0, self._latency_critical_count - 1)

    def _get_adaptive_timeout(self) -> float:
        """P5: 基于EMA延迟计算自适应超时
        超时 = max(min_timeout, min(ema * 2, max_timeout))
        确保超时始终 >= 延迟EMA的2倍，但不超过上限
        """
        if self._latency_ema <= 0:
            return float(self._timeout)

        # 基于EMA的2倍作为超时，确保有足够余量
        adaptive = max(self._adaptive_timeout_min,
                       min(self._latency_ema * 2 / 1000, self._adaptive_timeout_max))
        return adaptive

    def _is_latency_circuit_open(self) -> bool:
        """P5: 检查延迟熔断是否开启
        熔断自动恢复条件：
        - 熔断持续时间超过冷却时间
        - 且最近采样延迟低于阈值
        """
        if not self._latency_circuit_open:
            return False

        elapsed = time.time() - self._latency_circuit_opened_at

        # 冷却时间到期后自动恢复
        if elapsed >= self._latency_circuit_cooldown:
            # 检查最近延迟是否已恢复
            recent_samples = list(self._latency_samples)[-5:]
            if recent_samples:
                avg_recent = sum(recent_samples) / len(recent_samples)
                if avg_recent < self._latency_critical_threshold:
                    self._latency_circuit_open = False
                    self._latency_critical_count = 0
                    logger.info(
                        f"API latency circuit breaker CLOSED: "
                        f"recent_avg={avg_recent:.0f}ms, EMA={self._latency_ema:.0f}ms"
                    )
                    return False

            # 如果冷却时间超过2倍，即使延迟仍高也强制恢复（避免永久熔断）
            if elapsed >= self._latency_circuit_cooldown * 2:
                self._latency_circuit_open = False
                self._latency_critical_count = 0
                logger.warning(
                    f"API latency circuit breaker FORCE CLOSED after {elapsed:.0f}s "
                    f"(2x cooldown), EMA={self._latency_ema:.0f}ms"
                )
                return False

        return self._latency_circuit_open

    def get_latency_stats(self) -> Dict[str, Any]:
        """P5: 获取延迟统计信息"""
        return {
            "ema_ms": round(self._latency_ema, 1),
            "adaptive_timeout_s": round(self._get_adaptive_timeout(), 1),
            "circuit_open": self._latency_circuit_open,
            "critical_count": self._latency_critical_count,
            "recent_samples": list(self._latency_samples)[-5:],
            "sample_count": len(self._latency_samples)
        }

    def _request_with_retry(self, method: str, url: str, headers: dict, data: str = None) -> Optional[dict]:
        """带重试的HTTP请求，仅对网络错误和5xx重试，4xx不重试"""
        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=1, max=8),
            retry=retry_if_exception_type((requests.ConnectionError, requests.Timeout)),
            before_sleep=before_sleep_log(logger, "WARNING"),
            reraise=True
        )
        def _do_request():
            current_proxy = self._get_active_proxy()
            _proxies = {"http": current_proxy, "https": current_proxy} if current_proxy else None
            if method == "GET":
                resp = self._session.get(url, headers=headers, timeout=(self._connect_timeout, self._timeout), proxies=_proxies)
            else:
                resp = self._session.post(url, headers=headers, data=data, timeout=(self._connect_timeout, self._timeout), proxies=_proxies)
            # 5xx 服务端错误重试
            if resp.status_code >= 500:
                raise requests.ConnectionError(f"Server error {resp.status_code}")
            if current_proxy:
                self._mark_proxy_success(current_proxy)
            return resp.json()

        try:
            result = _do_request()
            # 检查是否是限流错误 (50011 = Too Many Requests)
            if result and isinstance(result, dict) and result.get("code") == "50011":
                self._handle_rate_limit()
            return result
        except (requests.ConnectionError, requests.Timeout) as e:
            logger.error(f"Request failed after retries: {url} - {e}")
            return None
        except Exception as e:
            logger.error(f"Request error: {url} - {e}")
            return None

    def _generate_signature(self, timestamp: str, method: str, path: str, body: str = "") -> str:
        message = f"{timestamp}{method}{path}{body}"
        signature = hmac.new(self.secret_key.encode(), message.encode(), hashlib.sha256).digest()
        return base64.b64encode(signature).decode()

    def _get_headers(self, method: str, path: str, body: str = "") -> Dict[str, str]:
        # 确保使用当前密钥（密钥池模式下可能已切换）
        self._get_current_keys()
        timestamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        signature = self._generate_signature(timestamp, method, path, body)
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": signature,
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json"
        }
        # OKX 模拟盘（is_testnet）：REST 请求必须携带该头，否则会打到真实主网账户
        if self.is_testnet:
            headers["x-simulated-trading"] = "1"
        return headers

    def set_risk_callbacks(self, on_api_call=None, on_latency=None):
        """注入风控埋点回调（由scheduler调用，连接RiskGate的L2事中风控）"""
        self._on_api_call = on_api_call
        self._on_latency = on_latency

    # P6: 延迟熔断绕过的关键API路径前缀
    _CRITICAL_API_PREFIXES = (
        "/api/v5/market/",           # 市场数据（策略决策必需）
        "/api/v5/account/positions", # 持仓查询
        "/api/v5/account/balance",   # 账户余额
        "/api/v5/trade/order",       # 交易操作（下单/撤单/改单）
        "/api/v5/public/funding-rate", # 资金费率
        "/api/v5/public/instruments",  # 合约信息
    )

    async def _async_make_request(self, method: str, path: str, body: str = "",
                                   bypass_circuit: bool = False) -> Optional[dict]:
        """异步统一请求方法 - 使用 aiohttp 避免阻塞事件循环
        P5: 自适应超时和延迟熔断
        P6: 关键API（市场数据、持仓、账户、交易操作）绕过延迟熔断，
            避免WS断开时连REST回退也被阻断
        """
        # P23: 并发请求信号量控制，防止同时发出过多请求触发429
        async with self._async_request_semaphore:
            return await self._async_make_request_inner(method, path, body, bypass_circuit)

    async def _async_make_request_inner(self, method: str, path: str, body: str = "",
                                   bypass_circuit: bool = False) -> Optional[dict]:
        """内部实际HTTP请求执行（信号量已获取）"""
        if not self._auth_gate_allows(path): return self._auth_gate_blocked_response(path)
        # P6: 检查是否为关键API路径，自动绕过熔断
        is_critical = bypass_circuit or any(path.startswith(prefix) for prefix in self._CRITICAL_API_PREFIXES)
        # P5: 延迟熔断检查（非关键API才受熔断影响）
        if not is_critical and self._is_latency_circuit_open():
            logger.debug(f"Latency circuit breaker open, skipping non-critical request to {path}")
            return {"code": "circuit_open", "data": {}, "msg": "Latency circuit breaker open"}
        # P14: WS断开期间降低非关键REST调用频率
        # 当公/私WS都断开时，网络可能不稳定，非关键API调用应降级
        if not is_critical and not self._ws_public_connected and not self._ws_private_connected:
            # 仅允许每30秒最多1次非关键调用，避免网络拥塞导致超时雪崩
            if not hasattr(self, '_ws_down_degrade_ts'):
                self._ws_down_degrade_ts = 0.0
            now = time.time()
            if now - self._ws_down_degrade_ts < 30:
                logger.debug(f"P14: WS disconnected, throttling non-critical request to {path}")
                return None
            self._ws_down_degrade_ts = now

        # P5-1: 429限流恢复期间跳过非关键请求
        if not is_critical and self._is_rate_limited():
            logger.debug(f"P5-1: 429 rate limited, skipping non-critical request to {path}")
            return None

        # P5: 自适应超时
        adaptive_timeout = self._get_adaptive_timeout()

        # 确保 async session 已初始化
        if self._async_session is None or self._async_session.closed:
            self._async_session = self._build_async_session(adaptive_timeout)
        else:
            # P5: 动态更新超时
            try:
                self._async_session._timeout = aiohttp.ClientTimeout(
                    connect=self._connect_timeout, total=adaptive_timeout
                )
            except Exception:
                pass

        # ── 直连备用 async session（trust_env=False，不走代理），供代理故障时降级 ──
        if self._async_session_direct is None or self._async_session_direct.closed:
            connector_direct = aiohttp.TCPConnector(
                limit=25, limit_per_host=10, ttl_dns_cache=300,
                force_close=False, enable_cleanup_closed=True,
            )
            timeout_direct = aiohttp.ClientTimeout(total=adaptive_timeout)
            self._async_session_direct = aiohttp.ClientSession(
                connector=connector_direct, timeout=timeout_direct, trust_env=False
            )

        # 全局请求频率控制：滑动窗口限流（异步版）
        while True:
            wait_s = 0
            with self._rest_rate_limit_lock:
                now = time.time()
                while self._rest_request_times and now - self._rest_request_times[0] >= self._rest_rate_limit_window:
                    self._rest_request_times.popleft()
                if len(self._rest_request_times) < self._rest_max_requests_per_window:
                    self._rest_request_times.append(now)
                    break
                oldest = self._rest_request_times[0]
                wait_s = min(0.5, self._rest_rate_limit_window - (now - oldest) + 0.05)
            if wait_s > 0:
                await asyncio.sleep(wait_s)

        max_attempts, api_attempts = self._get_request_attempt_limits()
        # P29: 网络降级时减少重试次数，避免CPU浪费
        # P7: 连接重试指数退避
        _consecutive_conn_failures = 0

        for attempt in range(max_attempts):
            # ── 多代理源自动切换：获取当前活跃代理（自动跳过被禁用的代理）──
            current_proxy = self._get_active_proxy()
            use_direct = current_proxy is None
            # ── 代理恢复探测：当前代理被禁用期间主动探测恢复 ──
            # 下单/撤单等延迟敏感操作跳过内联探测，避免阻塞交易核心
            if not use_direct and not path.startswith("/api/v5/trade/order"):
                cur_state = self._proxy_states.get(current_proxy, {})
                if time.time() < cur_state.get("disabled_until", 0.0):
                    if await self._probe_proxy_recovery_async():
                        current_proxy = self._get_active_proxy()
                        use_direct = current_proxy is None
            session = self._async_session_direct if use_direct else self._async_session
            if not use_direct and (session is None or session.closed):
                # #361：本轮内因 50110 丢弃过长连接后，重试必须落在新建 session 上，
                # 否则等于拿着一个 closed 的 session 发请求（旧出口照旧、失败照旧）。
                session = self._async_session = self._build_async_session(adaptive_timeout)

            try:
                headers = self._get_headers(method, path, body)
                url = f"{self.rest_url}{path}"
                _req_start = time.time()
                if method == "GET":
                    async with session.get(url, headers=headers, proxy=current_proxy) as resp:
                        _latency_ms = (time.time() - _req_start) * 1000
                        if resp.status == 429:
                            logger.warning(f"HTTP 429 rate limited on {path}, backing off")
                            self._handle_rate_limit()
                            self._handle_429_rate_limit()  # P5-1: 追踪429用于全局降级
                            if attempt < api_attempts - 1:
                                await self._async_rate_limit_backoff()
                                continue
                            return {"code": "429", "data": {}, "msg": "HTTP 429"}
                        if resp.status >= 400:
                            error_body = await resp.text()
                            self._warn_proxy_blocked(resp.status, current_proxy, use_direct, path)
                            # #361：白名单类拒绝＝出口/密钥问题 ⇒ 换连接+换密钥+本轮重试
                            if await self._ip_reject_recover_async(resp.status, error_body[:400], path, use_direct):
                                if attempt < api_attempts - 1:
                                    await asyncio.sleep(ip_recovery.RETRY_BACKOFF_SEC)
                                    continue
                            logger.debug(f"HTTP {resp.status} from {path}: {error_body[:200]}")
                            return {"code": str(resp.status), "data": {}, "msg": f"HTTP {resp.status}"}
                        data = await resp.json()
                else:
                    async with session.post(url, headers=headers, data=body, proxy=current_proxy) as resp:
                        _latency_ms = (time.time() - _req_start) * 1000
                        if resp.status == 429:
                            logger.warning(f"HTTP 429 rate limited on {path}, backing off")
                            self._handle_rate_limit()
                            self._handle_429_rate_limit()  # P5-1: 追踪429用于全局降级
                            if attempt < api_attempts - 1:
                                await self._async_rate_limit_backoff()
                                continue
                            return {"code": "429", "data": {}, "msg": "HTTP 429"}
                        if resp.status >= 400:
                            error_body = await resp.text()
                            self._warn_proxy_blocked(resp.status, current_proxy, use_direct, path)
                            # #361：白名单类拒绝＝出口/密钥问题 ⇒ 换连接+换密钥+本轮重试
                            if await self._ip_reject_recover_async(resp.status, error_body[:400], path, use_direct):
                                if attempt < api_attempts - 1:
                                    await asyncio.sleep(ip_recovery.RETRY_BACKOFF_SEC)
                                    continue
                            logger.debug(f"HTTP {resp.status} from {path}: {error_body[:200]}")
                            return {"code": str(resp.status), "data": {}, "msg": f"HTTP {resp.status}"}
                        data = await resp.json()

                # 风控埋点
                if self._on_latency:
                    try:
                        self._on_latency(_latency_ms)
                    except Exception:
                        pass
                if self._on_api_call:
                    try:
                        self._on_api_call()
                    except Exception:
                        pass

                # P5: 延迟追踪和自适应
                self._track_latency(_latency_ms)

                # 检查限流
                if data.get("code") == "50011":
                    if attempt < api_attempts - 1:
                        await self._async_rate_limit_backoff()
                        continue
                    else:
                        logger.warning(f"所有API密钥均触发限流: {path}")
                        return data

                # 代理成功：重置该代理的失败计数
                if current_proxy:
                    self._mark_proxy_success(current_proxy)
                if str(data.get("code")) == "0": self._auth_gate_success(path)
                await asyncio.to_thread(self._on_network_success)
                return data
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self._on_network_failure()
                # ── 代理故障：标记当前代理失败（达阈值后禁用该代理并自动切换下一个）──
                hard_fail = bool(
                    current_proxy and not use_direct and self._is_connection_refused(e)
                )
                if current_proxy and not use_direct:
                    self._mark_proxy_failed(current_proxy, hard_fail=hard_fail)
                # allow_direct_fallback=True 时立即直连重试一次
                if current_proxy and not use_direct and self.allow_direct_fallback:
                    logger.warning(f"Proxy {current_proxy} failed for {path}: {e}, retrying direct...")
                    try:
                        _direct_session = self._async_session_direct
                        if _direct_session is None or _direct_session.closed:
                            _direct_session = aiohttp.ClientSession(
                                connector=aiohttp.TCPConnector(
                                    limit=25, limit_per_host=10, ttl_dns_cache=300,
                                    force_close=False, enable_cleanup_closed=True,
                                ),
                                timeout=aiohttp.ClientTimeout(total=adaptive_timeout),
                                trust_env=False,
                            )
                            self._async_session_direct = _direct_session
                        if method == "GET":
                            async with _direct_session.get(url, headers=headers) as resp:
                                if resp.status < 400:
                                    data = await resp.json()
                                    if data.get("code") == "0":
                                        self._auth_gate_success(path)
                                        await asyncio.to_thread(self._on_network_success)
                                        return data
                        else:
                            async with _direct_session.post(url, headers=headers, data=body) as resp:
                                if resp.status < 400:
                                    data = await resp.json()
                                    if data.get("code") == "0":
                                        self._auth_gate_success(path)
                                        await asyncio.to_thread(self._on_network_success)
                                        return data
                        logger.warning(f"Async direct connection also failed for {path}")
                    except Exception as direct_e:
                        logger.warning(f"Async direct connection failed for {path}: {direct_e}")
                _consecutive_conn_failures += 1
                # P27: 重试风暴检测 - 防止CPU 100%
                self._retry_storm_count += 1
                now_ts = time.time()
                if now_ts - self._last_retry_storm_warning < 10 and self._retry_storm_count > self._retry_storm_threshold:
                    if now_ts - self._last_retry_storm_warning > 5:
                        logger.warning(f"P27: Retry storm detected ({self._retry_storm_count} retries in <10s), "
                                      f"reducing concurrent requests")
                        self._last_retry_storm_warning = now_ts
                    # 风暴期间减少并发
                    self._async_request_semaphore = asyncio.Semaphore(2)
                    # 跳过非关键请求
                    if random.random() < 0.7:
                        return None
                elif self._retry_storm_count > self._retry_storm_threshold:
                    self._retry_storm_count = 0
                    self._async_request_semaphore = asyncio.Semaphore(5)  # 风暴过去后恢复

                logger.debug(f"Async request failed for {path}: {type(e).__name__}: {e}")
                # P5: 超时也计入延迟追踪（视为极端延迟）
                if isinstance(e, asyncio.TimeoutError):
                    self._track_latency(adaptive_timeout * 1000)
                if (
                    hard_fail
                    and len(self._proxy_list) > 1
                    and attempt < max_attempts - 1
                ):
                    continue
                if not hard_fail and attempt < api_attempts - 1:
                    # P7: 指数退避重试，P27: 添加随机抖动防止惊群
                    backoff = 0.5 * (2 ** attempt) + random.uniform(0, 0.5)
                    await asyncio.sleep(backoff)
                    continue
                logger.warning(f"Async request exhausted retries for {path}: {type(e).__name__}")
                return None
            except Exception as e:
                logger.error(f"Async request error for {path}: {e}")
                if attempt < api_attempts - 1:
                    await asyncio.sleep(0.5)
                    self._rotate_key()
                    continue
                return None

        return None

    def _make_request(
        self,
        method: str,
        path: str,
        body: str = "",
        require_proxy: bool = False,
    ) -> Optional[dict]:
        """同步统一请求方法 - 兼容旧代码，新异步代码请使用 _async_make_request"""
        if not self._auth_gate_allows(path): return self._auth_gate_blocked_response(path)
        # 全局请求频率控制：滑动窗口限流
        while True:
            wait_s = 0
            with self._rest_rate_limit_lock:
                now = time.time()
                while self._rest_request_times and now - self._rest_request_times[0] >= self._rest_rate_limit_window:
                    self._rest_request_times.popleft()
                if len(self._rest_request_times) < self._rest_max_requests_per_window:
                    self._rest_request_times.append(now)
                    break
                oldest = self._rest_request_times[0]
                wait_s = min(0.5, self._rest_rate_limit_window - (now - oldest) + 0.05)
            if wait_s > 0:
                time.sleep(wait_s)
        max_attempts, api_attempts = self._get_request_attempt_limits()
        for attempt in range(max_attempts):
            # ── 多代理源自动切换：获取当前活跃代理（自动跳过被禁用的代理）──
            current_proxy = self._get_active_proxy()
            if require_proxy and not current_proxy:
                raise RuntimeError(f"Proxy is required for {path}, but no proxy is configured or available")
            use_direct = current_proxy is None
            # ── 代理恢复探测：当前代理被禁用期间主动探测恢复 ──
            # 下单/撤单等延迟敏感操作跳过内联探测，避免阻塞交易核心
            if not use_direct and not path.startswith("/api/v5/trade/order"):
                cur_state = self._proxy_states.get(current_proxy, {})
                if time.time() < cur_state.get("disabled_until", 0.0):
                    if self._probe_proxy_recovery():
                        current_proxy = self._get_active_proxy()
                        use_direct = current_proxy is None
            session = self._session_direct if use_direct else self._session
            _proxies = {"http": current_proxy, "https": current_proxy} if current_proxy else None
            try:
                headers = self._get_headers(method, path, body)
                url = f"{self.rest_url}{path}"
                _req_start = time.time()

                if method == "GET":
                    response = session.get(url, headers=headers, timeout=(self._connect_timeout, self._timeout), proxies=_proxies)
                else:
                    response = session.post(url, headers=headers, data=body, timeout=(self._connect_timeout, self._timeout), proxies=_proxies)

                # 代理成功：重置该代理的失败计数
                if current_proxy:
                    self._mark_proxy_success(current_proxy)

                # 风控埋点：记录API调用延迟和频次
                _latency_ms = (time.time() - _req_start) * 1000
                if self._on_latency:
                    try:
                        self._on_latency(_latency_ms)
                    except Exception:
                        pass
                if self._on_api_call:
                    try:
                        self._on_api_call()
                    except Exception:
                        pass

                # 检查 HTTP 状态码，4xx/5xx 直接返回错误信息
                if response.status_code >= 400:
                    error_body = self.sync_error_body(response)
                    # P5-1: 429限流处理
                    if response.status_code == 429:
                        logger.warning(f"HTTP 429 rate limited on {path} (sync)")
                        self._handle_rate_limit()
                        self._handle_429_rate_limit()
                        if attempt < api_attempts - 1:
                            time.sleep(self._get_rate_limit_backoff())
                            continue
                        return {"code": "429", "data": {}, "msg": "HTTP 429"}
                    if self._ip_reject_recover(response.status_code, error_body, path, use_direct):
                        if attempt < api_attempts - 1:
                            time.sleep(ip_recovery.RETRY_BACKOFF_SEC)
                            continue
                    logger.debug(f"HTTP {response.status_code} from {path}: {error_body}")
                    return {"code": str(response.status_code), "data": {}, "msg": f"HTTP {response.status_code}"}

                data = response.json()

                # 检查限流
                if data.get("code") == "50011":
                    if attempt < api_attempts - 1:
                        try:
                            loop = asyncio.get_running_loop()
                            if loop.is_running():
                                logger.warning("Rate limited in async context, using async backoff")
                                # Can't await here, fall through to no-sleep approach
                        except RuntimeError:
                            pass
                        self._handle_rate_limit()
                        continue
                    else:
                        logger.warning(f"所有API密钥均触发限流: {path}")
                        return data

                if str(data.get("code")) == "0": self._auth_gate_success(path)
                self._on_network_success()
                return data
            except (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout,
                    requests.exceptions.ConnectionError) as e:
                self._on_network_failure()
                # ── 代理故障：标记当前代理失败（达阈值后禁用该代理并自动切换下一个）──
                hard_fail = bool(
                    current_proxy and not use_direct and self._is_connection_refused(e)
                )
                if current_proxy and not use_direct:
                    self._mark_proxy_failed(current_proxy, hard_fail=hard_fail)
                # allow_direct_fallback=True 时直连重试一次
                if current_proxy and not use_direct and self.allow_direct_fallback and not require_proxy:
                    logger.warning(f"Proxy {current_proxy} failed for {path}: {e}, retrying without proxy...")
                    try:
                        headers = self._get_headers(method, path, body)
                        url = f"{self.rest_url}{path}"
                        if method == "GET":
                            response = self._session_direct.get(url, headers=headers, timeout=(self._connect_timeout, self._timeout))
                        else:
                            response = self._session_direct.post(url, headers=headers, data=body, timeout=(self._connect_timeout, self._timeout))
                        if response.status_code < 400:
                            data = response.json()
                            if data.get("code") == "0":
                                self._auth_gate_success(path)
                                return data
                        logger.warning(f"Direct connection also failed for {path}")
                    except Exception as direct_e:
                        logger.warning(f"Direct connection failed for {path}: {direct_e}")
                if (
                    hard_fail
                    and len(self._proxy_list) > 1
                    and attempt < max_attempts - 1
                ):
                    continue
                if not hard_fail and attempt < api_attempts - 1:
                    # 代理/连接错误不切换密钥，避免无意义轮换
                    continue
                raise e
            except Exception as e:
                if attempt < api_attempts - 1:
                    self._rotate_key()
                    continue
                raise e

        return None

    def _ticker_server_age_seconds(self, ticker: Any) -> tuple:
        """(与交易所对齐时钟的秒差, 补偿依据)；拿不到 ts 时回 (None, 'no_ts')。

        台账#392：年龄判据整体交给 `utils.clock_skew.ticker_freshness`——本文件不再
        自己写「对齐后时间 - ts」，否则 5 s 这道门会在补偿可疑时（例如 OS 时钟修好后
        盘上仍是旧的 +13 s）把**全部**行情判成陈旧，比挡单更糟。
        """
        if not isinstance(ticker, dict):
            return None, "no_ts"
        out = clock_skew.ticker_freshness(ticker.get("ts"), max_age_s=self._ticker_max_server_age_seconds)
        return out["age_s"], out["basis"]

    def _is_ticker_server_fresh(self, ticker: Any) -> bool:
        if not isinstance(ticker, dict):
            return False
        age, _basis = self._ticker_server_age_seconds(ticker)
        if age is None:
            return False
        # 台账#362：与 OKX 时间戳比的是**对齐后的**本机时间——裸 time.time() 在实测
        # +13 045 ms 偏移下会把每个真 ticker 判成陈旧（一天 387 次丢弃）。阈值不动。
        return age <= self._ticker_max_server_age_seconds

    def update_ticker_from_ws(self, symbol: str, data: Dict[str, Any]) -> None:
        """R4: WS tick 数据写入 ticker 缓存，供 get_ticker(_async) 命中缓存跳过 REST。"""
        if not data or not symbol:
            return
        self._ticker_cache[symbol] = {"data": data, "ts": time.time()}

    def get_ticker(self, symbol: str) -> Optional[Dict[str, Any]]:
        # P28: Ticker缓存 - 减少网络不稳定时的重复API调用
        ttl = self._ticker_cache_ttl_degraded if not self._network_healthy else self._ticker_cache_ttl_normal
        cache_entry = self._ticker_cache.get(symbol)
        if (
            cache_entry
            and time.time() - cache_entry["ts"] < ttl
            and self._is_ticker_server_fresh(cache_entry.get("data"))
        ):
            return cache_entry["data"]

        try:
            path = f"/api/v5/market/ticker?instId={symbol}"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                ticker = data["data"][0]
                if self._is_ticker_server_fresh(ticker):
                    self._ticker_cache[symbol] = {"data": ticker, "ts": time.time()}
                    return ticker
                _age, _basis = self._ticker_server_age_seconds(ticker)
                _age_txt = "n/a" if _age is None else f"{_age:.1f}"
                logger.warning(
                    f"Ignoring stale ticker response for {symbol}: age={_age_txt}s > "
                    f"{self._ticker_max_server_age_seconds:.1f}s (clock_basis={_basis})"
                )
            logger.debug(f"Failed to get ticker for {symbol}: {data.get('msg', '') if data else ''}")
            if cache_entry and self._is_ticker_server_fresh(cache_entry.get("data")):
                return cache_entry["data"]
            return None
        except Exception as e:
            logger.debug(f"Error getting ticker for {symbol}: {e}")
            # P28: 网络异常时返回过期缓存
            if cache_entry and self._is_ticker_server_fresh(cache_entry.get("data")):
                return cache_entry["data"]
            return None

    async def get_ticker_async(self, symbol: str) -> Optional[Dict[str, Any]]:
        """异步获取ticker数据"""
        # P28: Ticker缓存 - 减少网络不稳定时的重复API调用
        ttl = self._ticker_cache_ttl_degraded if not self._network_healthy else self._ticker_cache_ttl_normal
        cache_entry = self._ticker_cache.get(symbol)
        if (
            cache_entry
            and time.time() - cache_entry["ts"] < ttl
            and self._is_ticker_server_fresh(cache_entry.get("data"))
        ):
            return cache_entry["data"]

        try:
            path = f"/api/v5/market/ticker?instId={symbol}"
            data = await self._async_make_request("GET", path)
            if data and data["code"] == "0":
                ticker = data["data"][0]
                if self._is_ticker_server_fresh(ticker):
                    self._ticker_cache[symbol] = {"data": ticker, "ts": time.time()}
                    return ticker
                _age, _basis = self._ticker_server_age_seconds(ticker)
                _age_txt = "n/a" if _age is None else f"{_age:.1f}"
                logger.warning(
                    f"Ignoring stale ticker response for {symbol}: age={_age_txt}s > "
                    f"{self._ticker_max_server_age_seconds:.1f}s (clock_basis={_basis})"
                )
            logger.debug(f"Failed to get ticker for {symbol}: {data.get('msg', '') if data else ''}")
            if cache_entry and self._is_ticker_server_fresh(cache_entry.get("data")):
                return cache_entry["data"]
            return None
        except Exception as e:
            logger.debug(f"Error getting ticker for {symbol}: {e}")
            if cache_entry and self._is_ticker_server_fresh(cache_entry.get("data")):
                return cache_entry["data"]
            return None

    def get_liquidation_orders(self, uly: str = "BTC-USDT", inst_type: str = "SWAP",
                               state: str = "filled") -> Optional[Dict[str, Any]]:
        """获取合约爆仓单（public/liquidation-orders），用于风控爆仓量检测。

        复用 _make_request 的直连/代理降级、限流与超时处理，避免调用方裸
        requests.get 走系统代理（trust_env）导致 ProxyError。返回 OKX 完整响应
        {"code": "0", "data": [...]}；失败返回 None。

        注意：OKX 该接口路径为 /api/v5/public/liquidation-orders（非 market），
        参数用 uly（标的指数，如 BTC-USDT）+ state（filled/unfilled，必填）。
        data 中每项为按 instId 聚合的记录，真正的爆仓明细在 item["details"]。
        """
        path = f"/api/v5/public/liquidation-orders?instType={inst_type}&uly={uly}&state={state}"
        try:
            return self._make_request("GET", path)
        except Exception as e:
            logger.debug(f"Error getting liquidation orders for {uly}: {e}")
            return None

    def get_atr(self, symbol: str, period: int = 14, interval: str = "15m") -> float:
        """计算指定品种的 ATR（平均真实波幅）"""
        klines = self.get_kline(symbol, interval, limit=period + 2)
        if not klines or len(klines) < period:
            return 0.0

        tr_values = []
        for i in range(1, len(klines)):
            high = float(klines[i][2])
            low = float(klines[i][3])
            prev_close = float(klines[i - 1][4])
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            tr_values.append(tr)

        if not tr_values:
            return 0.0
        return sum(tr_values[-period:]) / period

    def get_kline(self, symbol: str, interval: str, limit: int = 100) -> List[Dict[str, Any]]:
        try:
            bar_map = {
                "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
                "1H": "1H", "2H": "2H", "4H": "4H", "6H": "6H",
                "8H": "8H", "12H": "12H", "1D": "1D", "1W": "1W",
                "1M": "1M", "1h": "1H", "4h": "4H", "1d": "1D", "5h": "5H", "15h": "15H"
            }
            bar = bar_map.get(interval, interval)

            path = f"/api/v5/market/history-candles?instId={symbol}&bar={bar}&limit={limit}"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"]
            logger.error(f"Failed to get kline for {symbol} (interval={interval}): {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting kline for {symbol}: {e}")
            return []

    async def get_kline_async(self, symbol: str, interval: str, limit: int = 100) -> List[Dict[str, Any]]:
        """异步获取K线数据（失败时自动降级为同步请求）
        P4-3: 添加K线缓存，网络降级时优先使用缓存避免重复请求
        P0-118: 增强缓存 — 根据K线周期动态调整TTL，减少高频REST调用
        """
        try:
            bar_map = {
                "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
                "1H": "1H", "2H": "2H", "4H": "4H", "6H": "6H",
                "8H": "8H", "12H": "12H", "1D": "1D", "1W": "1W",
                "1M": "1M", "1h": "1H", "4h": "4H", "1d": "1D", "5h": "5H", "15h": "15H"
            }
            bar = bar_map.get(interval, interval)
            cache_key = f"{symbol}:{bar}:{limit}"

            # P0-118: 根据K线周期动态调整缓存TTL
            # 短周期（1m-15m）：30秒 — 数据变化快，缓存窗口短
            # 中周期（30m-2H）：60秒 — 平衡新鲜度与API负载
            # 长周期（4H+）：120秒 — 数据变化慢，可长时间缓存
            bar_minutes = {
                "1m": 1, "5m": 5, "15m": 15, "30m": 30,
                "1H": 60, "2H": 120, "4H": 240, "6H": 360,
                "8H": 480, "12H": 720, "1D": 1440, "1W": 10080, "1M": 43200
            }
            minutes = bar_minutes.get(bar, 60)
            if minutes <= 15:
                cache_ttl = 30
            elif minutes <= 120:
                cache_ttl = 60
            else:
                cache_ttl = 120
            # P0-1: 陈旧缓存硬上限 —— 网络长时间降级时禁止返回跨多个 bar 周期的旧K线，
            # 否则 EMA/ATR 冻结导致策略逆势开单（2026-10-11 ARB 双止损根因）。
            bar_secs = minutes * 60
            max_stale_cache = bar_secs * 2 + 120

            # P0-118: 优先检查缓存（即使网络正常也使用缓存，减少API调用）
            cached = self._kline_cache.get(cache_key)
            if cached and (time.time() - cached["ts"]) < cache_ttl:
                logger.debug(f"P0-118: Using cached kline for {symbol} {bar} (age={time.time()-cached['ts']:.0f}s, ttl={cache_ttl}s)")
                return cached["data"]

            # P4-3: 网络降级时优先使用缓存（更长TTL）
            if not self._network_healthy:
                if cached and (time.time() - cached["ts"]) < 300:  # 5分钟缓存
                    logger.debug(f"P4-3: Using cached kline for {symbol} (network degraded, age={time.time()-cached['ts']:.0f}s)")
                    return cached["data"]

            path = f"/api/v5/market/history-candles?instId={symbol}&bar={bar}&limit={limit}"
            data = await self._async_make_request("GET", path)
            if data and data["code"] == "0":
                # P4-3: 更新缓存
                self._kline_cache[cache_key] = {"data": data["data"], "ts": time.time()}
                # 清理过期缓存
                if len(self._kline_cache) > 200:
                    old_keys = sorted(self._kline_cache.keys(), key=lambda k: self._kline_cache[k]["ts"])[:50]
                    for k in old_keys:
                        del self._kline_cache[k]
                return data["data"]
            # 异步失败，检查缓存
            if data is None:
                if cached and (time.time() - cached["ts"]) < 120:  # 2分钟缓存
                    logger.debug(f"P4-3: Using cached kline for {symbol} after async failure (age={time.time()-cached['ts']:.0f}s)")
                    return cached["data"]
                # P4-3: 网络降级时不再降级到同步请求，直接返回缓存或空
                if not self._network_healthy:
                    logger.debug(f"P4-3: Skipping sync fallback for {symbol} (network degraded)")
                    # P0-1: 原实现无条件返回 cached["data"]（无年龄上限），网络中断数小时后
                    # 策略拿到冻结 K线做趋势判定。超过硬上限的缓存必须丢弃，返回空让消费侧 fail-closed。
                    if cached and (time.time() - cached["ts"]) < max_stale_cache:
                        return cached["data"]
                    if cached:
                        logger.warning(f"P0-1: Discarding stale kline cache for {symbol} {bar} (age={time.time()-cached['ts']:.0f}s > limit={max_stale_cache:.0f}s, network degraded)")
                    return []
                logger.debug(f"Async kline failed for {symbol}, falling back to sync request")
                data = await asyncio.to_thread(self._make_request, "GET", path)
                if data and data.get("code") == "0":
                    self._kline_cache[cache_key] = {"data": data["data"], "ts": time.time()}
                    return data["data"]
            # P5-1: 429限流 / 403代理屏蔽 - 跳过同步回退，直接使用缓存
            elif data.get("code") in ("429", "403"):
                if cached:
                    age = time.time() - cached["ts"]
                    # 403（代理被屏蔽）恢复较慢，用更长缓存窗口（10分钟）
                    ttl = 600 if data.get("code") == "403" else 300
                    if age < ttl:
                        logger.debug( f"Using cached kline for {symbol} after {data['code']} " f"(age={age:.0f}s, ttl={ttl}s)"
                        )
                        return cached["data"]
                logger.debug(f"No valid cache for {symbol} after {data.get('code')}, returning empty")
                # P0-1: 原实现此处无条件 return cached["data"]，403 超 10 分钟后仍返回
                # 数小时前的旧K线。加硬上限，超限丢弃让消费侧 fail-closed。
                if cached and (time.time() - cached["ts"]) < max_stale_cache:
                    return cached["data"]
                if cached:
                    logger.warning(f"P0-1: Discarding stale kline cache for {symbol} {bar} after {data.get('code')} (age={time.time()-cached['ts']:.0f}s > limit={max_stale_cache:.0f}s)")
                return []
            logger.error(f"Failed to get kline for {symbol} (interval={interval}): {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting kline for {symbol}: {e}")
            return []

    async def get_swap_tickers_async(self) -> List[Dict[str, Any]]:
        """r129: 批量拉取全市场 SWAP tickers（只读公开行情，供全局趋势扫描）。

        失败返回空列表（fail-empty），不抛异常；单次请求覆盖全市场，
        避免 Top-N 扫描时按币种逐个请求造成限速压力。
        """
        try:
            data = await self._async_make_request("GET", "/api/v5/market/tickers?instType=SWAP")
            if data and data.get("code") == "0":
                return data.get("data") or []
            logger.debug(f"get_swap_tickers failed: {data.get('msg', '') if data else 'no response'}")
            return []
        except Exception as e:
            logger.debug(f"Error getting swap tickers: {e}")
            return []

    async def get_swap_instruments_async(self) -> List[Dict[str, Any]]:
        """r129: 批量拉取全市场 SWAP instruments（ctVal/lotSz/state，只读）。"""
        try:
            data = await self._async_make_request("GET", "/api/v5/public/instruments?instType=SWAP")
            if data and data.get("code") == "0":
                return data.get("data") or []
            logger.debug(f"get_swap_instruments failed: {data.get('msg', '') if data else 'no response'}")
            return []
        except Exception as e:
            logger.debug(f"Error getting swap instruments: {e}")
            return []

    async def get_candles_async(self, symbol: str, interval: str, limit: int = 300) -> List[Dict[str, Any]]:
        """r129: 拉取最近 K 线（/market/candles，单次上限 300，供趋势扫描 EMA200 预热）。

        与 get_kline_async（history-candles，上限 100）互补；返回 OKX 原始倒序数组，
        不做缓存（扫描器按自身周期节流）。失败返回空列表。
        """
        try:
            bar_map = {
                "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
                "1H": "1H", "2H": "2H", "4H": "4H", "6H": "6H",
                "8H": "8H", "12H": "12H", "1D": "1D", "1W": "1W", "1M": "1M",
                "1h": "1H", "4h": "4H", "1d": "1D",
            }
            bar = bar_map.get(interval, interval)
            path = f"/api/v5/market/candles?instId={symbol}&bar={bar}&limit={limit}"
            data = await self._async_make_request("GET", path)
            if data and data.get("code") == "0":
                return data.get("data") or []
            logger.debug(f"get_candles failed for {symbol} {bar}: {data.get('msg', '') if data else 'no response'}")
            return []
        except Exception as e:
            logger.debug(f"Error getting candles for {symbol}: {e}")
            return []

    def get_klines(self, symbol: str, interval: str, limit: int = 100,
                   after: int = None) -> List[Dict[str, Any]]:
        """获取K线数据（支持 after 分页参数，供 historical_loader 等批量拉取使用）"""
        try:
            bar_map = {
                "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
                "1H": "1H", "2H": "2H", "4H": "4H", "6H": "6H",
                "8H": "8H", "12H": "12H", "1D": "1D", "1W": "1W",
                "1M": "1M", "1h": "1H", "4h": "4H", "1d": "1D", "5h": "5H", "15h": "15H"
            }
            bar = bar_map.get(interval, interval)
            path = f"/api/v5/market/history-candles?instId={symbol}&bar={bar}&limit={limit}"
            if after:
                path += f"&after={after}"
            data = self._make_request("GET", path)
            if data and data.get("code") == "0":
                return data["data"]
            logger.error(f"Failed to get klines for {symbol} (interval={interval}, after={after}): {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting klines for {symbol}: {e}")
            return []

    def _funding_rate_ttl(self, funding_rate: Dict[str, Any]) -> float:
        try:
            next_funding_ts = float(funding_rate.get("nextFundingTime", 0))
        except (TypeError, ValueError):
            return self._funding_rate_cache_ttl
        if next_funding_ts > 1e11:
            next_funding_ts /= 1000.0
        seconds_to_settlement = next_funding_ts - time.time()
        if abs(seconds_to_settlement) <= self._funding_rate_settlement_window:
            return self._funding_rate_settlement_ttl
        return self._funding_rate_cache_ttl

    def _cached_funding_rate(self, symbol: str, max_age: float) -> Optional[Dict[str, Any]]:
        entry = self._funding_rate_cache.get(symbol)
        if not entry or time.time() - entry["ts"] > max_age:
            return None
        return entry["data"]

    def get_funding_rate(self, symbol: str) -> Optional[Dict[str, Any]]:
        cache_entry = self._funding_rate_cache.get(symbol)
        if cache_entry and time.time() - cache_entry["ts"] < self._funding_rate_ttl(cache_entry["data"]):
            return cache_entry["data"]
        try:
            path = f"/api/v5/public/funding-rate?instId={symbol}"
            data = self._make_request("GET", path)
            if data and data.get("code") == "0" and data.get("data"):
                funding_rate = data["data"][0]
                self._funding_rate_cache[symbol] = {"data": funding_rate, "ts": time.time()}
                return funding_rate
            logger.debug(f"Failed to get funding rate for {symbol}: {data.get('msg', '') if data else ''}")
        except Exception as e:
            logger.debug(f"Error getting funding rate for {symbol}: {e}")
        return self._cached_funding_rate(symbol, self._funding_rate_stale_fallback_ttl)

    async def get_funding_rate_async(self, symbol: str) -> Optional[Dict[str, Any]]:
        """异步获取资金费率"""
        cache_entry = self._funding_rate_cache.get(symbol)
        if cache_entry and time.time() - cache_entry["ts"] < self._funding_rate_ttl(cache_entry["data"]):
            return cache_entry["data"]
        try:
            path = f"/api/v5/public/funding-rate?instId={symbol}"
            data = await self._async_make_request("GET", path)
            if data and data.get("code") == "0" and data.get("data"):
                funding_rate = data["data"][0]
                self._funding_rate_cache[symbol] = {"data": funding_rate, "ts": time.time()}
                return funding_rate
            logger.debug(f"Failed to get funding rate for {symbol}: {data.get('msg', '') if data else ''}")
        except Exception as e:
            logger.debug(f"Error getting funding rate for {symbol}: {e}")
        return self._cached_funding_rate(symbol, self._funding_rate_stale_fallback_ttl)

    async def get_funding_rate_history_async(self, symbol: str,
                                             limit: int = 30) -> List[Dict[str, Any]]:
        """近 N 次**已结算**资金费率（交易所返回新→旧）。

        `/public/funding-rate` 只给当期与下期两个读数，决策层的 lookback 均值（用近几次结算
        平滑单次抖动）没有数据源；缺了历史，「均值套保」实际退化成单点费率赌一把。
        失败返回 []，由调用方 fail-closed 成不对冲，绝不伪造费率。
        """
        cached = self._funding_history_cache.get(symbol)
        if cached and time.time() - cached["ts"] < self._funding_history_cache_ttl:
            return cached["data"]
        try:
            path = f"/api/v5/public/funding-rate-history?instId={symbol}&limit={max(1, min(100, int(limit)))}"
            data = await self._async_make_request("GET", path)
            if data and data.get("code") == "0" and data.get("data"):
                rows = [row for row in data["data"] if isinstance(row, dict)]
                self._funding_history_cache[symbol] = {"data": rows, "ts": time.time()}
                return rows
            logger.debug(f"Failed to get funding history for {symbol}: "
                         f"{data.get('msg', '') if data else ''}")
        except Exception as e:
            logger.debug(f"Error getting funding history for {symbol}: {e}")
        return cached["data"] if cached else []

    def get_order_book(self, symbol: str, depth: int = 5) -> Optional[Dict[str, Any]]:
        try:
            requested_depth = min(400, max(int(depth), self._orderbook_min_depth))
            path = f"/api/v5/market/books?instId={symbol}&sz={requested_depth}"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                if not data.get("data") or not isinstance(data["data"][0], dict):
                    logger.warning(f"Empty order book response for {symbol}")
                    return None
                orderbook = data["data"][0]
                if not self._is_valid_orderbook(orderbook):
                    logger.warning(f"Rejecting incomplete or invalid order book for {symbol}")
                    return None
                return orderbook
            logger.error(f"Failed to get order book for {symbol}: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting order book: {e}")
            return None

    def _is_valid_orderbook(self, orderbook: Dict[str, Any]) -> bool:
        bids = orderbook.get("bids")
        asks = orderbook.get("asks")
        min_depth = self._orderbook_min_depth
        if not isinstance(bids, list) or not isinstance(asks, list):
            return False
        if len(bids) < min_depth or len(asks) < min_depth:
            return False

        for side in (bids[:min_depth], asks[:min_depth]):
            for level in side:
                if not isinstance(level, (list, tuple)) or len(level) < 2:
                    return False
                try:
                    price = float(level[0])
                    size = float(level[1])
                except (TypeError, ValueError, OverflowError):
                    return False
                if not math.isfinite(price) or not math.isfinite(size) or price <= 0 or size < 0:
                    return False
        return True

    def get_instrument_info(self, symbol: str, use_cache: bool = True) -> Optional[Dict[str, Any]]:
        # 使用缓存避免每次下单都发HTTP请求（加剧API延迟）
        now = time.time()
        with self._instrument_cache_lock:
            if use_cache and symbol in self._instrument_cache:
                if now - self._instrument_cache_ts.get(symbol, 0) < self._instrument_cache_ttl:
                    return self._instrument_cache[symbol]
        try:
            inst_type = "SPOT" if "-" in symbol and "SWAP" not in symbol else "SWAP"
            path = f"/api/v5/public/instruments?instType={inst_type}&instId={symbol}"
            data = self._make_request("GET", path)
            if data and data["code"] == "0" and data["data"]:
                info = data["data"][0]
                with self._instrument_cache_lock:
                    self._instrument_cache[symbol] = info
                    self._instrument_cache_ts[symbol] = now
                return info
            logger.error(f"Failed to get instrument info for {symbol}: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting instrument info: {e}")
            return None

    async def get_instrument_info_async(self, symbol: str, use_cache: bool = True) -> Optional[Dict[str, Any]]:
        """异步获取合约信息"""
        now = time.time()
        with self._instrument_cache_lock:
            if use_cache and symbol in self._instrument_cache:
                if now - self._instrument_cache_ts.get(symbol, 0) < self._instrument_cache_ttl:
                    return self._instrument_cache[symbol]
        try:
            inst_type = "SPOT" if "-" in symbol and "SWAP" not in symbol else "SWAP"
            path = f"/api/v5/public/instruments?instType={inst_type}&instId={symbol}"
            data = await self._async_make_request("GET", path)
            if data and data["code"] == "0" and data["data"]:
                info = data["data"][0]
                with self._instrument_cache_lock:
                    self._instrument_cache[symbol] = info
                    self._instrument_cache_ts[symbol] = now
                return info
            logger.error(f"Failed to get instrument info for {symbol}: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting instrument info: {e}")
            return None

    def get_price_limit(self, symbol: str, use_cache: bool = True) -> Optional[Dict[str, float]]:
        """r191：只读获取交易所价格带（buyLmt/sellLmt；逻辑与缓存见 core.price_limit_cache）。"""
        from core import price_limit_cache
        return price_limit_cache.get_price_limit(self, symbol, use_cache=use_cache)

    async def get_price_limit_async(self, symbol: str, use_cache: bool = True) -> Optional[Dict[str, float]]:
        """r191：异步只读获取交易所价格带（fail-open 返回 None）。"""
        from core import price_limit_cache
        return await price_limit_cache.get_price_limit_async(self, symbol, use_cache=use_cache)

    def coin_to_contracts(self, symbol: str, coin_qty: float) -> float:
        """将策略的币数转换为合约张数（换算数学统一委托 kernel.contracts）"""
        return contract_math.coins_to_contracts(
            coin_qty, contract_math.parse_face_value(self.get_instrument_info(symbol)))

    def contracts_to_coins(self, symbol: str, contract_qty: float) -> float:
        """将合约张数转换为币数（ctVal 合约面值反向换算）

        用于从 OKX API 获取的持仓数量（contract_qty 为合约张数）转回币数，
        确保传入 place_order 前数量统一为币数，由 place_order 统一做 coin→contracts 转换。
        """
        return contract_math.contracts_to_coins(
            contract_qty, contract_math.parse_face_value(self.get_instrument_info(symbol)))

    def round_quantity_to_lot(self, symbol: str, quantity: float, round_up: bool = False) -> float:
        """按合约 lot size 取整数量

        round_up=False (默认, 开仓): 向下取整到 lot_sz 倍数，不足 1 lot 保底 1 lot（R71）
        round_up=True (减仓/平仓): 向上取整到 lot_sz 倍数，至少返回 lot_sz（避免残留仓位）

        注意：quantity 应为合约张数（非币数），币数需先通过 coin_to_contracts 转换
        """
        info = self.get_instrument_info(symbol)
        if not info:
            return quantity
        try:
            return contract_math.round_to_lot(quantity, float(info.get("lotSz", "1")),
                                              round_up=round_up, min_one_lot=True)
        except Exception as e:
            logger.debug(f"round_quantity_to_lot failed for {symbol}: {e}")
            return quantity

    def place_reduce_market(self, symbol: str, side: str, position_contracts: float,
                           target_contracts: Optional[float] = None, leverage: int = 1,
                           clOrdId: str = "", reason: str = "") -> Optional[Dict[str, Any]]:
        """按「交易所持仓张数」下市价减仓单的唯一正门（#202）。

        持仓数量在交易所口径是**合约张数**（`_parse_position().quantity`、WS `pos`、
        `PositionSnapshot.quantity`），而 `place_order(quantity=)` 对 SWAP 期望**币数**
        （:2117 会再 `coin_to_contracts` 除以 ctVal）。直接把张数递进去，下单量被放大
        1/ctVal 倍（ETH-USDT-SWAP 10×、BTC 100×）：带 reduce_only 的单会被交易所截断成
        **整仓平掉**，不带 reduce_only 的单会朝反方向**开出等量新仓**。本方法把
        「目标张数 → lotSz 向上取整 → 夹到持仓上限 → 换算币数 → reduce_only」收在一处，
        调用方只需按张数说话，没有把量纲写错的机会。

        `target_contracts=None` 即整仓平掉。取整向上（可到「持仓量再进 1 lot」）是刻意保留的：
        向下取整会留下不足 1 lot 的残仓，而残仓正是 #191 那类死循环的来源。超过这个上限即判为
        量纲/判据再次错位 ⇒ 拒单并留痕（宁可少处置，也不许把用户的仓反向开出去）。
        """
        pos_c = abs(float(position_contracts or 0))
        if pos_c <= 0:
            logger.warning(f"[#202] {symbol} 减仓放弃: 持仓张数为 0（reason={reason or 'n/a'}）")
            return {"_failed": True, "sCode": "no_position", "sMsg": "position contracts = 0"}
        want = pos_c if target_contracts is None else abs(float(target_contracts))
        if want <= 0:
            logger.warning(f"[#202] {symbol} 减仓放弃: 目标张数为 0（reason={reason or 'n/a'}）")
            return {"_failed": True, "sCode": "zero_target", "sMsg": "target contracts = 0"}

        info = self.get_instrument_info(symbol) or {}
        try:
            lot_sz = float(info.get("lotSz") or "0")
        except (TypeError, ValueError):
            lot_sz = 0.0
        max_sz = contract_math.round_to_lot(pos_c, lot_sz, round_up=True, min_one_lot=True)
        sz_c = contract_math.round_to_lot(want, lot_sz, round_up=True, min_one_lot=True)
        if sz_c > max_sz + 1e-12:
            logger.critical(
                f"[#202] {symbol} 拒发超额减仓: 请求 {sz_c} 张 > 持仓上限 {max_sz} 张"
                f"（持仓 {pos_c} 张，目标 {want} 张，lot {lot_sz}，reason={reason or 'n/a'}）"
                f"——量纲疑似又写成张数喂币数入口，宁可不动单"
            )
            return {"_failed": True, "sCode": "oversize_reduce",
                    "sMsg": f"requested {sz_c} contracts > position cap {max_sz}"}

        coins = contract_math.contracts_to_coins(
            sz_c, contract_math.parse_face_value(info))
        logger.info(
            f"[#202] {symbol} 减仓 {side}: 持仓 {pos_c} 张 → 目标 {want} 张 → 下单 {sz_c} 张"
            f"（={coins} 币，lot={lot_sz}，reason={reason or 'n/a'}）"
        )
        return self.place_order(
            symbol=symbol, side=side, order_type="market", quantity=coins,
            leverage=leverage, reduce_only=True, clOrdId=clOrdId
        )

    def round_price_to_tick(self, symbol: str, price: float) -> float:
        """按合约 tick size 取整价格
        确保价格与交易所 tick size 对齐，避免 PRICE_PRECISION 验证失败。
        """
        info = self.get_instrument_info(symbol)
        if not info:
            return price
        try:
            tick_sz = float(info.get("tickSz", "0.01"))
            if tick_sz <= 0:
                return price

            from decimal import Decimal, ROUND_HALF_UP
            d_price = Decimal(str(price))
            d_tick = Decimal(str(tick_sz))
            rounded = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * d_tick
            return float(rounded)
        except Exception as e:
            logger.debug(f"round_price_to_tick failed for {symbol}: {e}")
            return price

    def _is_net_mode(self) -> bool:
        """v5: 账户净仓模式判定（/account/config posMode，结果带 TTL 缓存）。

        #81：查询失败**不写缓存**。原实现在一次瞬时失败后把回退值 `long_short_mode`
        永久钉死，净仓账户的 `posSide` 从此一直是 "net"，下游所有 `{symbol}:{side}`
        归属键（手动开单白名单、ghost 判定、止损匹配）静默失配。失败只限频重试，
        成功值也带 TTL——账户真实切换 posMode 时能在分钟内自适应，变更必然告警。
        """
        mode = getattr(self, "_pos_mode", None)
        now = time.monotonic()
        cached_at = getattr(self, "_pos_mode_ts", None)
        if mode is not None and (cached_at is None or now - cached_at < self._POS_MODE_TTL_SEC):
            return mode == "net_mode"
        failed_at = getattr(self, "_pos_mode_failed_ts", None)
        if failed_at is not None and now - failed_at < self._POS_MODE_RETRY_SEC:
            return mode == "net_mode" if mode else False
        try:
            # callable 防御：测试中 _make_request 可能被 mock 为 None
            data = self._make_request("GET", "/api/v5/account/config") if callable(getattr(self, "_make_request", None)) else None
            raw = str((((data or {}).get("data") or [{}])[0]).get("posMode") or "")
        except Exception as e:
            logger.warning(f"posMode 查询异常，本轮按双向语义处理且不缓存: {e}")
            self._pos_mode_failed_ts = now
            return mode == "net_mode" if mode else False
        if not raw:
            logger.warning("posMode 未取到有效值，本轮按双向语义处理且不缓存"
                           "（净仓持仓的 posSide='net' 由 kernel.position_scope 按数量符号归一）")
            self._pos_mode_failed_ts = now
            return mode == "net_mode" if mode else False
        if mode and mode != raw:
            logger.warning(f"账户持仓模式变更: {mode} -> {raw}——"
                           f"持仓方向键与下单 posSide 语义随之改变，请核对手动开单白名单")
        self._pos_mode = raw
        self._pos_mode_ts = now
        return raw == "net_mode"

    @staticmethod
    def _normalize_net_positions(positions):
        """v5: net_mode 持仓归一化——posSide='net' 按 pos 符号重写为 long/short。

        下游全链路（P10 ghost 检查/dashboard/止损匹配）均按 long/short 过滤，
        在 client 层归一化让净仓模式零改动兼容下游。
        """
        for p in positions or []:
            if str(p.get("posSide", "")) == "net":
                try:
                    p["posSide"] = "long" if float(p.get("pos", 0) or 0) >= 0 else "short"
                except (TypeError, ValueError):
                    pass
        return positions

    def get_positions_checked(self) -> Optional[List[Dict[str, Any]]]:
        """查询持仓并保留请求失败与合法空仓之间的区别。"""
        try:
            path = "/api/v5/account/positions"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                positions = data.get("data")
                if isinstance(positions, list):
                    return self._normalize_net_positions(positions) if self._is_net_mode() else positions
                logger.error(f"Invalid positions response: {data}")
                return None
            logger.error(f"Failed to get positions: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting positions: {e}")
            return None

    def get_positions(self) -> List[Dict[str, Any]]:
        positions = self.get_positions_checked()
        return positions if positions is not None else []

    def _get_position_mgn_mode(self, symbol: str, pos_side: str = "") -> str:
        """查询交易所持仓的实际保证金模式（cross/isolated）。

        系统默认 isolated，但用户手动开的仓可能是 cross 模式；若 reduce-only 单的
        tdMode 与持仓实际 mgnMode 不一致，OKX 会在对应保证金桶内找不到持仓，返回
        51169（"该方向无持仓可平"）。返回 "" 表示未查询到持仓或查询失败。
        """
        try:
            positions = self.get_positions() or []
            for p in positions:
                if p.get("instId") != symbol:
                    continue
                if pos_side and p.get("posSide") != pos_side:
                    continue
                try:
                    if abs(float(p.get("pos", 0) or 0)) > 0:
                        return p.get("mgnMode", "")
                except (ValueError, TypeError):
                    continue
        except Exception:
            pass
        return ""

    async def get_positions_async(self) -> List[Dict[str, Any]]:
        """异步获取持仓，带重试机制和缓存回退"""
        max_retries = 3
        base_delay = 0.5
        circuit_blocked = False
        for attempt in range(max_retries):
            try:
                path = "/api/v5/account/positions"
                data = await self._async_make_request("GET", path)
                if data and data["code"] == "0":
                    # P25: 缓存成功结果，用于网络异常时回退；net_mode 持仓归一化（v5）
                    # #430：`_is_net_mode` TTL 过期时会打同步 REST，卸载到线程执行、结果原样使用
                    net_mode = await asyncio.to_thread(self._is_net_mode)
                    self._positions_cache = self._normalize_net_positions(data["data"]) if net_mode else data["data"]
                    self._positions_cache_ts = time.time()
                    # P26: 网络健康追踪 - 成功时恢复计数
                    with self._network_health_lock:
                        self._network_success_count += 1
                        if self._network_success_count >= self._network_recovery_threshold and not self._network_healthy:
                            self._network_healthy = True
                            self._network_fail_count = 0
                            logger.info("P26: Network recovered, health restored")
                    return self._positions_cache
                if ip_recovery.is_auth_circuit_response(data):
                    # r234：门闩是本地有意短路，不是网络失败；不重试、不睡、不污染网络健康计数。
                    circuit_blocked = True
                    break
                logger.error(f"Failed to get positions: {data}")
                # 非业务错误才重试
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    await asyncio.sleep(delay)
            except Exception as e:
                logger.error(f"Error getting positions (attempt {attempt+1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)
                    await asyncio.sleep(delay)

        # P26: 网络健康追踪 - 失败时更新降级状态
        if not circuit_blocked:
            with self._network_health_lock:
                self._network_fail_count += 1
                self._network_success_count = 0
                if self._network_fail_count >= self._network_fail_threshold and self._network_healthy:
                    self._network_healthy = False
                    self._network_degraded_since = time.time()  # P27: 记录降级开始时间
                    logger.warning(f"P26: Network degraded after {self._network_fail_count} consecutive failures")

        # P25/P26: 所有重试失败，使用缓存回退
        # 正常状态：15秒TTL；降级状态：300秒TTL
        cache_ttl = (self._positions_cache_ttl_degraded
                     if circuit_blocked or not self._network_healthy
                     else self._positions_cache_ttl_normal)
        if self._positions_cache is not None and self._positions_cache:
            cache_age = time.time() - self._positions_cache_ts
            if cache_age < cache_ttl:
                logger.warning(
                    f"P26: Using cached positions (age={cache_age:.1f}s, ttl={cache_ttl}s, "
                    f"network={'degraded' if not self._network_healthy else 'healthy'})"
                )
                return self._positions_cache

        return []

    def get_account_info(self) -> Optional[Dict[str, Any]]:
        try:
            path = "/api/v5/account/balance"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"][0]
            logger.error(f"Failed to get account info: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting account info: {e}")
            return None

    async def get_account_info_async(self) -> Optional[Dict[str, Any]]:
        """异步获取账户信息"""
        try:
            path = "/api/v5/account/balance"
            data = await self._async_make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"][0]
            logger.error(f"Failed to get account info: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting account info: {e}")
            return None

    async def get_order_book_async(self, symbol: str, depth: int = 5) -> Optional[Dict[str, Any]]:
        """异步获取盘口深度（线程池执行同步实现，保留限流/代理降级逻辑）"""
        return await asyncio.to_thread(self.get_order_book, symbol, depth)

    async def get_order_async(self, symbol: str, order_id: str) -> Optional[Dict[str, Any]]:
        """异步查询单个订单（线程池执行同步实现）"""
        return await asyncio.to_thread(self.get_order, symbol, order_id)

    async def get_algo_orders_async(self, symbol: str = None, ord_type: str = "conditional") -> Optional[List[Dict[str, Any]]]:
        """异步获取条件单列表（线程池执行同步实现，保留分页逻辑）"""
        return await asyncio.to_thread(self.get_algo_orders, symbol, ord_type)

    def get_account_trade_fee(self, inst_type: str = "SWAP") -> Optional[Dict[str, Any]]:
        """查询账户当前交易费率等级与 maker/taker 费率（企业级资费）。

        接口: GET /api/v5/account/trade-fee?instType={inst_type}
        返回归一化结构:
            {
              "level": "Lv1",    # VIP等级（普通用户为 Lv1，VIP1~VIP9）
              "maker": 0.0002,   # 挂单费率
              "taker": 0.0005,   # 吃单费率
              "inst_type": "SWAP",
              "raw": {...}
            }
        查询失败返回 None。
        """
        try:
            path = f"/api/v5/account/trade-fee?instType={inst_type}"
            data = self._make_request("GET", path)
            if data and data.get("code") == "0":
                items = data.get("data") or []
                if not items:
                    return None
                item = items[0]
                maker = self._safe_float(item.get("maker", "0"))
                taker = self._safe_float(item.get("taker", "0"))
                # 合约费率优先取 swap 数组首项（分币种/分组费率）
                swap_list = item.get("swap") or []
                if inst_type.upper() == "SWAP" and swap_list:
                    maker = self._safe_float(swap_list[0].get("maker", str(maker)))
                    taker = self._safe_float(swap_list[0].get("taker", str(taker)))
                return {
                    "level": item.get("level", ""),
                    "maker": maker,
                    "taker": taker,
                    "inst_type": inst_type.upper(),
                    "raw": item,
                }
            logger.debug(f"Failed to get account trade fee: {data}")
            return None
        except Exception as e:
            logger.debug(f"Error getting account trade fee: {e}")
            return None

    def get_spot_balance(self, currency: str) -> Optional[Dict[str, Any]]:
        try:
            path = "/api/v5/account/balance"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                for bal in data["data"]:
                    for detail in bal.get("details", []):
                        if detail.get("ccy") == currency:
                            return {
                                "currency": detail.get("ccy"),
                                "available": self._safe_float(detail.get("availBal", "0")),
                                "frozen": self._safe_float(detail.get("frozenBal", "0")),
                                "total": self._safe_float(detail.get("bal", "0"))
                            }
                return {"currency": currency, "available": 0, "frozen": 0, "total": 0}
            logger.error(f"Failed to get spot balance: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting spot balance for {currency}: {e}")
            return None

    def get_funding_balance(self, currency: str) -> Optional[Dict[str, Any]]:
        """查询资金账户（funding account）余额。"""
        try:
            path = f"/api/v5/asset/balances?ccy={currency}"
            data = self._make_request("GET", path)
            if data and data.get("code") == "0":
                for bal in data.get("data", []):
                    if bal.get("ccy") == currency:
                        return {
                            "currency": bal.get("ccy"),
                            "available": self._safe_float(bal.get("availBal", "0")),
                            "frozen": self._safe_float(bal.get("frozenBal", "0")),
                            "total": self._safe_float(bal.get("bal", "0"))
                        }
                return {"currency": currency, "available": 0, "frozen": 0, "total": 0}
            logger.debug(f"Failed to get funding balance: {data}")
            return None
        except Exception as e:
            logger.debug(f"Error getting funding balance for {currency}: {e}")
            return None

    def _transfer(self, currency: str, amount: float, from_acct: str, to_acct: str) -> bool:
        """账户间划转（6=资金账户，18=交易账户），含余额预检与 58350 降级。"""
        try:
            # 划转前检查来源账户可用余额，避免统一账户模式（资金池共享）下无意义的 58350
            source = self.get_spot_balance(currency) if from_acct == "18" else self.get_funding_balance(currency)
            avail = (source or {}).get("available", 0)
            if source is not None:
                if avail <= 0:
                    logger.debug(f"Skip transfer {amount} {currency}: no available balance in {from_acct}")
                    return False
                amount = round(min(amount, avail), 8)  # 可用不足时仅划转可用部分，避免 58350
            body = {"ccy": currency, "amt": str(amount), "from": from_acct, "to": to_acct, "type": "0"}
            data = self._make_request("POST", "/api/v5/asset/transfer", json.dumps(body))
            if data and data.get("code") == "0":
                logger.info(f"Transferred {amount} {currency}: {from_acct} -> {to_acct}")
                return True
            # 58350 余额不足属预期情况（统一账户/资金已划转），降级为 debug
            if data and str(data.get("code")) == "58350":
                logger.debug(f"Transfer skipped: insufficient balance for {currency} in {from_acct}")
            else:
                logger.error(f"Transfer failed: {data}")
            return False
        except Exception as e:
            logger.error(f"Error transferring {currency}: {e}")
            return False

    def transfer_to_trading(self, currency: str, amount: float) -> bool:
        """资金账户 → 交易账户（补保证金）。"""
        return self._transfer(currency, amount, "6", "18")

    def transfer_to_funding(self, currency: str, amount: float) -> bool:
        """交易账户 → 资金账户（现货已实现利润落袋）。"""
        return self._transfer(currency, amount, "18", "6")

    def place_order(self, symbol: str, side: str, order_type: str, quantity: float,
                   price: float = None, leverage: int = 1, stop_price: float = None,
                   reduce_only: bool = False, pos_side: str = None,
                   conditional_type: str = "stop_loss",
                   clOrdId: str = "",
                   extra_params: Dict[str, Any] = None) -> Optional[Dict[str, Any]]:
        try:
            # 判断是否为现货交易（不包含-SWAP后缀）
            is_spot = "-SWAP" not in symbol

            if order_type in ("conditional", "move_stop"):
                return self._place_conditional_order(symbol, side, quantity, price,
                                                    leverage, stop_price, reduce_only, pos_side,
                                                    conditional_type, order_type, extra_params,
                                                    clOrdId)

            # 合约交易：币数→合约张数转换（策略信号默认传入币数）
            if not is_spot:
                quantity = self.coin_to_contracts(symbol, quantity)

            # 按合约 lot size 取整数量（开仓向下取整，减仓向上取整避免残留仓位）
            # 现货减仓必须向下取整：向上取整会超过可卖余额，直接吃 51xxx 拒单
            rounded_qty = self.round_quantity_to_lot(symbol, quantity, round_up=(reduce_only and not is_spot))
            if rounded_qty <= 0:
                logger.warning(
                    f"Skipping order for {symbol}: quantity {quantity} below lot size "
                    f"(reduce_only={reduce_only})"
                )
                return None
            # 减仓时取整后的数量不能超过持仓量（reduce_only=True时OKX会自动截断，但提前检查避免误下单）
            quantity = rounded_qty

            path = "/api/v5/trade/order"
            body = {
                "instId": symbol,
                "side": side,
                "ordType": order_type,
                "sz": str(quantity)
            }

            # post_only 单必须有价格，否则 OKX 拒绝；前置校验避免发出无效单
            if order_type == "post_only" and not price:
                logger.error(f"post_only order for {symbol} requires price, refusing")
                return {"_failed": True, "sCode": "param_error", "sMsg": "post_only requires price"}

            if is_spot:
                body["tdMode"] = "cash"
            else:
                body["tdMode"] = "isolated"
                body["lever"] = str(leverage)

            if clOrdId:
                body["clOrdId"] = clOrdId
            if price:
                body["px"] = str(price)
            # 现货(cash) 不支持 reduceOnly —— OKX 直接拒 51205，带上它等于现货止损/止盈永久
            # 发不出去。现货的平仓保护由上游「裁剪到可卖余额」承担，此处一律不下发。
            if reduce_only and not is_spot:
                body["reduceOnly"] = True
            if pos_side and not is_spot and not self._is_net_mode():
                body["posSide"] = pos_side
            elif not is_spot and not self._is_net_mode():
                # 合约交易必须指定 posSide（包括 reduce_only 平仓单）；net_mode 禁传（v5）
                # reduce_only=True 时：sell=平多→posSide=long, buy=平空→posSide=short
                body["posSide"] = ("long" if side == "sell" else "short") if reduce_only else ("long" if side == "buy" else "short")

            # P-fix: 平仓/减仓单必须匹配持仓实际保证金模式（cross/isolated）。
            # 用户手动开的仓可能是 cross 模式，而系统默认 isolated；模式不一致会导致
            # OKX 在 isolated 桶内找不到持仓，返回 51169。
            if not is_spot and reduce_only:
                actual_mgn_mode = self._get_position_mgn_mode(symbol, body.get("posSide", ""))
                if actual_mgn_mode in ("cross", "isolated"):
                    body["tdMode"] = actual_mgn_mode

            body_str = json.dumps(body)
            logger.debug(f"place_order request body: {body_str}")
            data = self._make_request("POST", path, body_str)
            if data is None:
                return {"_failed": True, "sCode": "0", "sMsg": "Network error"}
            if data["code"] == "0":
                return data["data"][0]
            # 失败时返回包含 sCode 的字典，便于上层判断错误类型（51008资金不足等）
            logger.error(f"Failed to place order: {data}")
            err_item = (data.get("data") or [{}])[0] if isinstance(data.get("data"), list) else {}
            return {
                "sCode": err_item.get("sCode", data.get("code", "")),
                "sMsg": err_item.get("sMsg", data.get("msg", "")),
                "code": data.get("code", ""),
                "_failed": True
            }
        except Exception as e:
            logger.error(f"Error placing order: {e}")
            return {"sCode": "exception", "sMsg": str(e), "_failed": True}

    def place_batch_orders(self, order_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """批量下单 — /api/v5/trade/batch-orders，最多 20 单/批。

        每个 order 必须是已预处理好的请求体（instId/side/ordType/sz/tdMode/posSide 等），
        与 place_order 内部构建的 body 格式一致。
        返回与 order_list 等长的结果列表，每项包含 ordId/sCode/sMsg 或 _failed 标记。
        """
        if not order_list:
            return []
        if len(order_list) > 20:
            logger.warning(f"place_batch_orders: {len(order_list)} orders exceeds max 20, truncating")
            order_list = order_list[:20]

        try:
            path = "/api/v5/trade/batch-orders"
            body_str = json.dumps({"orderList": order_list})
            logger.debug(f"place_batch_orders request: {len(order_list)} orders")
            data = self._make_request("POST", path, body_str)
            if data is None:
                return [{"_failed": True, "sCode": "0", "sMsg": "Network error"}] * len(order_list)

            if data["code"] == "0":
                results = data.get("data", [])
                # OKX 返回的 data 顺序与请求 orderList 一致
                return results if len(results) == len(order_list) else results + [
                    {"_failed": True, "sCode": "missing", "sMsg": "Result not returned"}
                ] * (len(order_list) - len(results))

            # 整批失败
            logger.error(f"Batch order failed: code={data.get('code')} msg={data.get('msg')}")
            return [{"_failed": True, "sCode": data.get("code", ""), "sMsg": data.get("msg", "")}] * len(order_list)
        except Exception as e:
            logger.error(f"Error in place_batch_orders: {e}")
            return [{"sCode": "exception", "sMsg": str(e), "_failed": True}] * len(order_list)

    def close_position(self, symbol: str, pos_side: str = "net") -> Dict[str, Any]:
        """平仓单个持仓（市价 reduce_only）

        根据 symbol 与 pos_side 定位持仓，用反向市价单 + reduce_only=True 平仓。
        pos_side 为空或 "net" 时，自动匹配该 symbol 下第一个非零持仓。
        """
        try:
            positions = self.get_positions() or []
            if not positions:
                return {"success": False, "error": "未获取到持仓数据"}

            target = None
            for p in positions:
                if p.get("instId") != symbol:
                    continue
                pos_qty = float(p.get("pos", 0) or 0)
                if pos_qty == 0:
                    continue
                p_side = p.get("posSide", "net")
                if pos_side and pos_side != "net" and p_side != pos_side:
                    continue
                target = p
                break

            if target is None:
                return {"success": False, "error": f"未找到 {symbol} {pos_side} 的持仓"}

            pos_qty = float(target.get("pos", 0) or 0)
            p_side = target.get("posSide", "net")

            # 平仓方向：多头卖、空头买；net 模式按持仓正负判断
            if p_side == "long":
                side, close_pos_side = "sell", "long"
            elif p_side == "short":
                side, close_pos_side = "buy", "short"
            else:
                side = "sell" if pos_qty > 0 else "buy"
                close_pos_side = "net"

            # 合约张数 → 币数（place_order 内部再统一转回合约张数）
            qty_coins = self.contracts_to_coins(symbol, abs(pos_qty))

            result = self.place_order(
                symbol=symbol,
                side=side,
                order_type="market",
                quantity=qty_coins,
                reduce_only=True,
                pos_side=close_pos_side,
            )

            if result is None:
                return {"success": False, "error": "下单失败：数量不足或网络错误"}
            if result.get("_failed"):
                return {
                    "success": False,
                    "error": f"{result.get('sCode', '')}: {result.get('sMsg', '下单失败')}",
                }
            return {
                "success": True,
                "symbol": symbol,
                "side": side,
                "pos_side": close_pos_side,
                "order": result,
            }
        except Exception as e:
            logger.error(f"close_position error for {symbol} {pos_side}: {e}")
            return {"success": False, "error": str(e)}

    def validate_conditional_price(self, symbol: str, order_type: str, trigger_price: float,
                                   pos_side: str = None, side: str = None) -> Optional[float]:
        """校验条件单触发价方向，返回触发价；方向错误时返回 None 拒绝下单。

        OKX 会以 sCode 51277 拒绝方向错误的止盈/止损价，例如：
        - long 持仓止盈价必须高于最新价，止损价必须低于最新价
        - short 持仓止盈价必须低于最新价，止损价必须高于最新价
        无法获取最新价或无法判定方向时不做拦截（返回原价），交由交易所决定。
        """
        if not trigger_price or float(trigger_price) <= 0:
            return None

        ticker = self.get_ticker(symbol)
        if not ticker:
            return trigger_price
        try:
            last = float(ticker.get("last", 0) or 0)
        except (ValueError, TypeError):
            return trigger_price
        if last <= 0:
            return trigger_price

        # 判定持仓方向：pos_side 优先；否则按平仓 side 推导（sell平多 / buy平空）
        if pos_side and pos_side in ("long", "short"):
            is_long_position = (pos_side == "long")
        elif side:
            is_long_position = (side == "sell")
        else:
            return trigger_price

        if order_type == "take_profit":
            valid = (trigger_price > last) if is_long_position else (trigger_price < last)
        else:  # stop_loss / move_stop 均按止损方向校验
            valid = (trigger_price < last) if is_long_position else (trigger_price > last)

        if not valid:
            logger.warning(
                f"Reject conditional {order_type} price {trigger_price} for {symbol} "
                f"(pos_side={pos_side}, side={side}, last={last}): would be rejected as sCode 51277"
            )
            return None
        return trigger_price

    def _place_conditional_order(self, symbol: str, side: str, quantity: float,
                                price: float = None, leverage: int = 1, stop_price: float = None,
                                reduce_only: bool = False, pos_side: str = None,
                                order_type: str = "stop_loss",
                                algo_type: str = "conditional",
                                extra_params: Dict[str, Any] = None,
                                clOrdId: str = "") -> Optional[Dict[str, Any]]:
        try:
            is_spot = "-SWAP" not in symbol

            if is_spot:
                logger.warning(f"Conditional orders are not supported for spot trading: {symbol}")
                return None

            # 账本一致性（修复4）：条件单与普通单统一「币数→合约张数」转换，再按 lot 取整
            quantity = self.coin_to_contracts(symbol, quantity)

            # 条件单同样需要按 lot size 取整。
            # 修复：条件单（TP/SL）为 reduce_only，数量必须 <= 实际持仓。开仓单向下取整（round_up=False），
            # 若条件单向上取整（round_up=reduce_only=True），当原始数量非 lot_sz 整数倍（如 0.755 张）时，
            # 开仓成交 0.75 张而 SL 挂 0.76 张，超挂 0.01 张。统一向下取整与开仓一致，避免超挂。
            rounded_qty = self.round_quantity_to_lot(symbol, quantity, round_up=False)
            if rounded_qty <= 0:
                logger.warning( f"Skipping conditional order for {symbol}: quantity {quantity} below lot size" )
                return None
            quantity = rounded_qty

            path = "/api/v5/trade/order-algo"
            body = {
                "instId": symbol,
                "tdMode": "isolated",
                "side": side,
                "ordType": algo_type if algo_type else "conditional",
                "sz": str(quantity),
                "lever": str(leverage),
                "triggerType": "last"
            }

            # move_stop 类型：使用 callbackRatio 作为回调幅度
            if algo_type == "move_stop":
                trigger_price = stop_price if stop_price else price
                if trigger_price:
                    body["slTriggerPx"] = str(trigger_price)
                    body["slOrdPx"] = "-1"  # 市价
                if extra_params and "callbackRatio" in extra_params:
                    body["callbackRatio"] = extra_params["callbackRatio"]
                body["slTriggerPx"] = body.get("slTriggerPx", "0")
            else:
                trigger_price = stop_price if stop_price else price
                if trigger_price:
                    trigger_price = self.validate_conditional_price(
                        symbol, order_type, trigger_price, pos_side=pos_side, side=side
                    )
                    if trigger_price is None:
                        return None
                    if order_type == "take_profit":
                        body["tpTriggerPx"] = str(trigger_price)
                        # 触发后使用市价单（-1）确保一定成交，避免限价单在价格反弹时挂不上导致止盈失效
                        # 根因：tpOrdPx=tpTriggerPx（限价）时，触发后价格反弹会导致限价平仓单不成交，
                        # 最终过期被撤销，出现"止盈被撤销、止损一直挂着"的不对称失效
                        body["tpOrdPx"] = "-1"
                    else:
                        body["slTriggerPx"] = str(trigger_price)
                        # 止损同样使用市价单，避免触发后限价单不成交（比止盈更危险：止损不成交=裸仓暴露）
                        body["slOrdPx"] = "-1"

            if reduce_only:
                body["reduceOnly"] = True
            if pos_side and not self._is_net_mode():
                body["posSide"] = pos_side
            # P-fix: 平仓/减仓条件单同样匹配持仓实际保证金模式，避免 51169
            if reduce_only:
                effective_pos_side = pos_side or ("long" if side == "sell" else "short")
                actual_mgn_mode = self._get_position_mgn_mode(symbol, effective_pos_side)
                if actual_mgn_mode in ("cross", "isolated"):
                    body["tdMode"] = actual_mgn_mode
            if clOrdId:
                # 算法单幂等：客户端订单 ID（/api/v5/trade/order-algo 使用 algoClOrdId）
                body["algoClOrdId"] = clOrdId

            # 合并额外参数（允许调用方覆盖或扩展 body）
            if extra_params:
                for k, v in extra_params.items():
                    if k not in ("callbackRatio",):  # 已处理的字段跳过
                        body[k] = v

            body_str = json.dumps(body)
            logger.debug(f"place_conditional_order request body: {body_str}")
            data = self._make_request("POST", path, body_str)
            if data is None:
                return {"_failed": True, "sCode": "0", "sMsg": "Network error"}
            if data["code"] == "0":
                return data["data"][0]
            # 失败时返回包含 sCode/sMsg 的字典，便于上层区分错误类型（网络/限流可重试，参数错误不重试）
            logger.error(f"Failed to place conditional order: {data}")
            err_item = (data.get("data") or [{}])[0] if isinstance(data.get("data"), list) else {}
            return {
                "sCode": err_item.get("sCode", data.get("code", "")),
                "sMsg": err_item.get("sMsg", data.get("msg", "")),
                "code": data.get("code", ""),
                "_failed": True
            }
        except Exception as e:
            logger.error(f"Error placing conditional order: {e}")
            return {"sCode": "exception", "sMsg": str(e), "_failed": True}

    def cancel_order(self, symbol: str, order_id: str) -> Optional[Dict[str, Any]]:
        try:
            path = "/api/v5/trade/cancel-order"
            body = {"instId": symbol, "ordId": order_id}
            body_str = json.dumps(body)
            data = self._make_request("POST", path, body_str)
            if data and data["code"] == "0":
                return data["data"][0]
            logger.error(f"Failed to cancel order: {data}")
            return None
        except Exception as e:
            logger.error(f"Error canceling order: {e}")
            return None

    def amend_order(self, symbol: str, order_id: str, new_price: float) -> Optional[Dict[str, Any]]:
        """修改挂单价格（O4b）：仅对 live 挂单有效，保持 ordId 与挂单身份不变。"""
        try:
            path = "/api/v5/trade/amend-order"
            body = {"instId": symbol, "ordId": order_id, "newPx": str(new_price)}
            data = self._make_request("POST", path, json.dumps(body))
            if data and data["code"] == "0":
                item = (data.get("data") or [{}])[0]
                if str(item.get("sCode", "0")) == "0":
                    return item
                # 业务级拒绝（如 51400 订单已终态）：不算异常，交由调用方回退处理
                logger.warning(f"amend_order rejected: {symbol} {order_id} -> {new_price}: {item}")
                return None
            logger.error(f"Failed to amend order: {data}")
            return None
        except Exception as e:
            logger.error(f"Error amending order: {e}")
            return None

    def cancel_all_orders(self, inst_type: str = "SWAP", only_own: bool = True) -> Dict[str, Any]:
        """撤销挂单（普通挂单 + 算法/条件单），供 Dashboard 干预使用。

        默认只撤本系统的单：普通挂单认 clOrdId 前缀，条件单认引擎生成前缀
        （stoploss/takeprofit/movestop）。同一账户并存的用户手动单/第三方单一律
        放过并计入 skipped_foreign。全撤须显式 only_own=False。
        条件单此处只用前缀判定（拿不到 ConditionalOrderManager 的本地登记），
        判定不动时放过——少处置，绝不误撤用户的单。
        """
        cancelled_orders = 0
        cancelled_algos = 0
        skipped_foreign: List[str] = []
        errors: List[str] = []

        # 1. 普通挂单
        try:
            for order in self.get_orders(inst_type=inst_type) or []:
                inst_id = order.get("instId", "")
                ord_id = order.get("ordId", "")
                if not inst_id or not ord_id:
                    continue
                if only_own and not is_own_order(order.get("clOrdId"), self._cl_ord_id_prefix):
                    skipped_foreign.append(f"order {inst_id}:{ord_id}")
                    continue
                if self.cancel_order(inst_id, ord_id) is not None:
                    cancelled_orders += 1
                else:
                    errors.append(f"撤单失败: {inst_id} {ord_id}")
        except Exception as e:
            errors.append(f"撤销普通挂单异常: {e}")

        # 2. 算法/条件单（止盈止损/计划委托等）
        try:
            for ord_type in ("conditional", "oco", "trigger", "move_order_stop"):
                for algo in self.get_algo_orders(ord_type=ord_type) or []:
                    inst_id = algo.get("instId", "")
                    algo_id = algo.get("algoId", "")
                    if not inst_id or not algo_id:
                        continue
                    if only_own and not is_own_algo_id(algo_client_id(algo), self._cl_ord_id_prefix):
                        skipped_foreign.append(f"algo {inst_id}:{algo_id}")
                        continue
                    if self.cancel_algo_order(inst_id, algo_id) is not None:
                        cancelled_algos += 1
                    else:
                        errors.append(f"撤销条件单失败: {inst_id} {algo_id}")
        except Exception as e:
            errors.append(f"撤销条件单异常: {e}")

        if skipped_foreign:
            logger.warning(f"[cancel_all_orders] 非本系统单不处置 {len(skipped_foreign)} 笔: "
                           f"{skipped_foreign[:10]}")
        return {
            "cancelled_orders": cancelled_orders,
            "cancelled_algos": cancelled_algos,
            "skipped_foreign": len(skipped_foreign),
            "errors": errors,
        }

    def get_order(self, symbol: str, order_id: str = "", cl_ord_id: str = "") -> Optional[Dict[str, Any]]:
        try:
            path = f"/api/v5/trade/order?instId={symbol}&" + (f"ordId={order_id}" if order_id else f"clOrdId={cl_ord_id}")
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"][0]
            logger.error(f"Failed to get order: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting order: {e}")
            return None

    def get_order_details(self, symbol: str, order_id: str) -> Optional[Dict[str, Any]]:
        """查询单笔订单详情（别名：get_order）。

        供 order_executor 的僵尸订单清理/轮询调用，修复历史缺失该方法导致的
        AttributeError（'OKXClient' object has no attribute 'get_order_details'）。
        """
        return self.get_order(symbol, order_id)

    def get_orders_checked(self, inst_type: str = "SWAP") -> Optional[List[Dict[str, Any]]]:
        """查询挂单并保留请求失败与合法空挂单之间的区别（#182，与持仓侧同构）。"""
        try:
            path = f"/api/v5/trade/orders-pending?instType={inst_type}"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                orders = data.get("data")
                if isinstance(orders, list):
                    return orders
                logger.error(f"Invalid pending orders response: {data}")
                return None
            logger.error(f"Failed to get pending orders: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting pending orders: {e}")
            return None

    def get_orders(self, inst_type: str = "SWAP") -> List[Dict[str, Any]]:
        orders = self.get_orders_checked(inst_type)
        return orders if orders is not None else []

    def get_order_history(self, limit: int = 50, state: str = "filled") -> List[Dict[str, Any]]:
        try:
            params = [f"instType=SWAP", f"limit={limit}"]
            # state 为空表示不过滤状态，返回全部（含 partially_filled/canceled 带部分成交），
            # 用于 fill 回执兜底覆盖部分平仓场景；默认仅拉已成交，保持既有调用方语义。
            if state:
                params.append(f"state={state}")
            path = "/api/v5/trade/orders-history?" + "&".join(params)
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"]
            logger.error(f"Failed to get order history: {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting order history: {e}")
            return []

    def get_fills(self, limit: int = 100, inst_type: str = "SWAP") -> Optional[List[Dict[str, Any]]]:
        """最近成交明细（/trade/fills，交易所只保留近 3 天）。

        #497：跟单/框架外成交归因用。None=请求失败（调用方 fail-safe 不隔离），
        []=成功但无成交。fields: instId, side, posSide, fillPx, fillSz,
        fillPnl（仅平仓非空）, fee（负数）, ts(ms), ordId, clOrdId, billId, tradeId。
        """
        try:
            params = [f"instType={inst_type}", f"limit={min(limit, 100)}"]
            path = "/api/v5/trade/fills?" + "&".join(params)
            data = self._make_request("GET", path)
            if data is None:
                return None
            if data and data["code"] == "0":
                return data.get("data", [])
            logger.error(f"Failed to get fills: {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting fills: {e}")
            return None

    def get_bills(self, symbol: str = None, bill_type: str = None, limit: int = 50,
                  before: str = None, after: str = None) -> List[Dict[str, Any]]:
        """获取账户账单（成交记录），用于PnL对账
        bill_type: 1=所有, 2=开仓, 3=平仓, 4=强制平仓
        before: 此时间戳（毫秒）之前的账单（用于向前翻页）
        after: 此时间戳（毫秒）之后的账单（用于向后翻页）
        limit: 最大100
        """
        try:
            params = [f"instType=SWAP", f"limit={min(limit, 100)}"]
            if symbol:
                params.append(f"instId={symbol}")
            if bill_type:
                params.append(f"type={bill_type}")
            if before:
                params.append(f"before={before}")
            if after:
                params.append(f"after={after}")
            path = f"/api/v5/account/bills?" + "&".join(params)
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"]
            logger.error(f"Failed to get bills: {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting bills: {e}")
            return []

    def get_all_bills_paginated(self, symbol: str = None, bill_type: str = "2",
                                earliest_ts_ms: str = None, max_pages: int = 10) -> List[Dict[str, Any]]:
        """分页拉取所有账单；billId(缺失用 ts/instId/subType/tradeId) 去重，本页零新增立即停止。"""
        all_bills = []
        seen = set()
        before = None
        for _ in range(max_pages):
            bills = self.get_bills(symbol=symbol, bill_type=bill_type, limit=100, before=before)
            if not bills:
                break
            new_count = 0
            for b in bills:
                key = b.get("billId") or (b.get("ts"), b.get("instId"), b.get("subType"), b.get("tradeId"))
                if key not in seen:
                    seen.add(key)
                    all_bills.append(b)
                    new_count += 1
            oldest_ts = min((b.get("ts", "0") for b in bills), default="0")
            # before=最老 ts 时 OKX 会重复返回同一页；零新增即到边界，立即停止防重复入账
            if new_count == 0 or (earliest_ts_ms and oldest_ts <= earliest_ts_ms) or len(bills) < 100:
                break
            before = oldest_ts
        return all_bills

    def get_pnl_history(self, days: int = 7) -> List[Dict[str, Any]]:
        """获取已实现盈亏历史，用于对账"""
        try:
            path = f"/api/v5/account/pnl?days={days}"
            data = self._make_request("GET", path)
            if data and data["code"] == "0":
                return data["data"]
            logger.error(f"Failed to get pnl history: {data}")
            return []
        except Exception as e:
            logger.error(f"Error getting pnl history: {e}")
            return []

    def cancel_algo_order(self, symbol: str, algo_id: str) -> Optional[Dict[str, Any]]:
        """取消算法/条件单（止盈止损单），使用 cancel-algos 接口"""
        try:
            path = "/api/v5/trade/cancel-algos"
            body = [{"instId": symbol, "algoId": algo_id}]
            body_str = json.dumps(body)
            data = self._make_request("POST", path, body_str)
            if data and data["code"] == "0":
                return data["data"][0] if data.get("data") else {"success": True}
            # P1: 51400 幂等识别——订单已成交/已撤销/不存在 = 撤销目标已达成，视为成功
            # 避免把「本地残留单 vs 交易所已自动撤销」的良性竞态误报为 ERROR，掩盖真实撤单失败
            if self._is_idempotent_cancel(data):
                logger.debug(f"Algo order already gone (idempotent success): {symbol} {algo_id}")
                return {"success": True, "idempotent": True}
            logger.error(f"Failed to cancel algo order: {data}")
            return None
        except Exception as e:
            logger.error(f"Error canceling algo order: {e}")
            return None

    @staticmethod
    def _is_idempotent_cancel(data: Dict[str, Any]) -> bool:
        """判断撤单返回是否为「订单已不存在」的幂等成功语义（sCode=51400）"""
        try:
            items = data.get("data") or []
            if not items:
                return False
            return str(items[0].get("sCode", "")) == "51400"
        except Exception:
            return False

    def get_algo_orders(self, symbol: str = None, ord_type: str = "conditional") -> Optional[List[Dict[str, Any]]]:
        """获取条件单列表（分页拉全；OKX 单页上限 100，不翻页会漏看 >100 的残留单）"""
        try:
            path = "/api/v5/trade/orders-algo-pending"
            out, after = [], None
            while len(out) < 10000:
                params = {"ordType": ord_type}
                if symbol:
                    params["instId"] = symbol
                if after:
                    params["after"] = after
                data = self._make_request("GET", f"{path}?" + "&".join(f"{k}={v}" for k, v in params.items()))
                if not data or data.get("code") != "0":
                    logger.error(f"Failed to get algo orders: {data}")
                    return None
                page = data.get("data", [])
                out.extend(page)
                if len(page) < 100 or not page[-1].get("algoId"):
                    break
                after = page[-1]["algoId"]
            return out
        except Exception as e:
            logger.error(f"Error getting algo orders: {e}")
            return None

    def get_algo_order_history(self, symbol: str = None, ord_type: str = "conditional",
                               state: str = None, limit: int = 100,
                               algo_id: str = None) -> Optional[List[Dict[str, Any]]]:
        """获取条件单历史（与 pending 互补；判断消失的单是「已触发」还是「已取消」）。
        必须携带 ordType 否则返回 51000。None=查询失败，[]=成功但无记录，语义同 get_algo_orders。
        """
        try:
            path = "/api/v5/trade/orders-algo-history"
            params = {"ordType": ord_type, "limit": str(min(limit, 100))}
            if symbol:
                params["instId"] = symbol
            if state:
                params["state"] = state
            if algo_id:
                # r207: OKX orders-algo-history 要求 state 或 algoId 至少一个；按已知algoId精确查询终态。
                params["algoId"] = str(algo_id)
            params_str = "&".join([f"{k}={v}" for k, v in params.items()])
            data = self._make_request("GET", f"{path}?{params_str}")
            if data and data["code"] == "0":
                return data.get("data", [])
            logger.error(f"Failed to get algo order history: {data}")
            return None
        except Exception as e:
            logger.error(f"Error getting algo order history: {e}")
            return None

    def set_leverage(self, symbol: str, leverage: int, pos_side: str = None,
                     mgn_mode: str = "isolated") -> Optional[Dict[str, Any]]:
        # 安全检查：过滤无效交易对名称
        if not symbol or symbol == "ALL" or "-" not in symbol:
            logger.warning(f"set_leverage rejected invalid symbol: '{symbol}'")
            return None
        # r185：按持仓实际保证金模式下发；未知值回退 isolated（老调用方默认值不变）
        norm_mode = str(mgn_mode or "").strip().lower()
        if norm_mode not in ("isolated", "cross"):
            norm_mode = "isolated"
        try:
            path = "/api/v5/account/set-leverage"
            body = {
                "instId": symbol,
                "lever": str(leverage),
                "mgnMode": norm_mode
            }
            # 双向模式下 set-leverage 必须指定 posSide；net_mode 禁传（v5）
            if pos_side and not self._is_net_mode():
                body["posSide"] = pos_side
            body_str = json.dumps(body)
            data = self._make_request("POST", path, body_str)
            if data and data["code"] == "0":
                logger.debug(f"Leverage set: {symbol} {leverage}x {norm_mode} (posSide={pos_side})")
                return data["data"][0]
            logger.error(f"Failed to set leverage for {symbol}: {data}")
            return None
        except Exception as e:
            logger.error(f"Error setting leverage: {e}")
            return None

    async def subscribe_market_data(self, symbols: List[str]):
        """订阅市场数据，记录订阅状态以便重连后自动恢复"""
        self._ws_running = True
        self._subscribed_symbols = symbols
        self._subscribed_public_channels = [
            {"channel": "books", "instId": symbol}
            for symbol in symbols
        ]

        await self._ensure_public_subscription()

    async def _ensure_public_subscription(self):
        """确保公共WebSocket已连接并完成订阅"""
        await self._connect_public_ws()

        if not self._ws_public or not self._is_ws_open(self._ws_public):
            logger.error("Cannot subscribe to market data: WebSocket not connected")
            self._start_ws_monitor("public")
            return

        if not self._subscribed_public_channels:
            return

        subscribe_msg = {
            "op": "subscribe",
            "args": self._subscribed_public_channels
        }

        try:
            msg_str = json.dumps(subscribe_msg)
            logger.info(f"Sending public subscription: {msg_str[:200]}")
            await self._ws_public.send(msg_str)
            logger.info(f"Subscribed to {len(self._subscribed_public_channels)} public market data channels")
        except Exception as e:
            logger.error(f"Failed to send public subscription: {e}")

    async def subscribe_private_data(self):
        """订阅私有数据，记录订阅状态以便重连后自动恢复"""
        self._ws_running = True
        # OKX v5 私有频道必须指定 instType（SWAP=永续合约）
        self._subscribed_private_channels = [
            {"channel": "positions", "instType": "SWAP"},
            {"channel": "orders", "instType": "SWAP"},
            {"channel": "account"}
        ]

        await self._ensure_private_subscription()

    async def _ensure_private_subscription(self):
        """确保私有WebSocket已连接、登录并完成订阅"""
        await self._connect_private_ws()

        if not self._ws_private or not self._is_ws_open(self._ws_private):
            logger.error("Cannot subscribe to private data: WebSocket not connected")
            self._start_ws_monitor("private")
            return

        # 等待login成功，最多等待5秒
        login_waited = 0
        while not self._ws_private_logged_in and login_waited < 5:
            await asyncio.sleep(0.2)
            login_waited += 0.2
        if not self._ws_private_logged_in:
            logger.warning("Private WebSocket login not confirmed, proceeding with subscription anyway")

        if not self._subscribed_private_channels:
            return

        subscribe_msg = {
            "op": "subscribe",
            "args": self._subscribed_private_channels
        }

        try:
            await self._ws_private.send(json.dumps(subscribe_msg))
            logger.info(f"Subscribed to {len(self._subscribed_private_channels)} private data channels")
        except Exception as e:
            logger.error(f"Failed to send private subscription: {e}")

    async def _connect_public_ws(self):
        if self._ws_public_reconnecting:
            return
        self._ws_public_reconnecting = True
        logger.info(f"Attempting public WebSocket reconnection (attempt {self._ws_public_retry_count + 1 if hasattr(self, '_ws_public_retry_count') else 1})")
        try:
            async with self._ws_reconnect_lock_public:
                if self._ws_public and self._is_ws_open(self._ws_public):
                    self._ws_public_connected = True
                    return

                # 清理旧任务和连接，防止重连后任务泄漏
                self._cancel_ws_tasks(self._ws_public_tasks, "public")
                await self._close_ws(self._ws_public, "public")
                self._ws_public = None

                if not hasattr(self, '_ws_public_retry_count'):
                    self._ws_public_retry_count = 0
                    self._ws_public_last_retry = 0

                now = time.time()
                backoff = self._get_ws_backoff(self._ws_public_retry_count)
                if now - self._ws_public_last_retry < backoff:
                    await asyncio.sleep(backoff - (now - self._ws_public_last_retry))

                self._ws_public_retry_count += 1
                self._ws_public_last_retry = time.time()

                # P6: 重试超过20次后重置计数（避免退避一直停留在300秒）
                if self._ws_public_retry_count > 20:
                    self._ws_public_retry_count = 0
                    logger.info("Public WS retry count reset after 20 attempts, starting fresh cycle")

                # ── 多代理源自动切换：获取当前活跃代理（自动跳过被禁用的代理）──
                current_proxy = self._get_active_proxy()
                use_proxy_pub = current_proxy is not None

                try:
                    # P3-1-FIX: 境内环境必须优先代理（OKX 直连被墙）。配置了代理时先走代理，
                    # 代理失败才回退直连（境外环境 proxy=None 时直接走直连）。
                    if use_proxy_pub:
                        try:
                            from websockets_proxy import Proxy, proxy_connect
                            proxy = Proxy.from_url(current_proxy)
                            # P33: 代理连接必须显式超时，否则代理半死（TCP可连但握手挂起）时重连永久阻塞
                            self._ws_public = await proxy_connect(self.ws_public_url, proxy=proxy, ping_interval=25, proxy_conn_timeout=10)
                            self._mark_proxy_success(current_proxy)
                            logger.info(f"Connected to OKX public WebSocket (via proxy {current_proxy})")
                        except ImportError:
                            if self.allow_direct_fallback:
                                logger.error("websockets-proxy not installed, falling back to direct")
                                self._ws_public = await websockets.connect(self.ws_public_url, ping_interval=20,
                                    close_timeout=5, max_size=2**20)
                                logger.info("Connected to OKX public WebSocket (direct)")
                            else:
                                raise
                        except Exception as proxy_e:
                            # 标记当前代理失败（达阈值后禁用该代理并自动切换下一个）
                            self._mark_proxy_failed(current_proxy, hard_fail=self._is_connection_refused(proxy_e))
                            if self.allow_direct_fallback:
                                # P3-1: 代理失败时回退直连
                                logger.warning(f"P3-1: Proxy public WS failed ({proxy_e}), falling back to direct")
                                self._ws_public = await websockets.connect(self.ws_public_url, ping_interval=20,
                                    close_timeout=5, max_size=2**20)
                                logger.info("P3-1: Connected to OKX public WebSocket (direct after proxy fail)")
                            else:
                                logger.warning(f"Public WS proxy connect failed ({proxy_e}), will retry with next proxy")
                                raise
                    else:
                        self._ws_public = await websockets.connect(self.ws_public_url, ping_interval=20,
                            close_timeout=5, max_size=2**20)
                        logger.info("Connected to OKX public WebSocket (direct)")

                    self._ws_public_connected = True
                    self._ws_public_last_pong = time.time()
                    self._ws_public_last_data = time.time()
                    self._ws_public_retry_count = 0

                    # P14: 网络恢复后重置延迟状态，允许系统快速恢复正常
                    self._reset_latency_state()

                    # 启动消息处理、心跳和连接监控任务
                    self._ws_public_tasks.append(asyncio.create_task(self._process_public_ws()))
                    self._ws_public_tasks.append(asyncio.create_task(self._heartbeat_public()))
                    self._start_ws_monitor("public")

                    # 自动恢复订阅
                    await self._ensure_public_subscription()
                except ImportError:
                    logger.error("websockets-proxy not installed, trying without proxy...")
                    try:
                        self._ws_public = await websockets.connect(self.ws_public_url, ping_interval=25, close_timeout=5)
                        self._ws_public_connected = True
                        self._ws_public_last_pong = time.time()
                        self._ws_public_last_data = time.time()
                        self._ws_public_retry_count = 0
                        logger.info("Connected to OKX public WebSocket (without proxy)")
                        self._ws_public_tasks.append(asyncio.create_task(self._process_public_ws()))
                        self._ws_public_tasks.append(asyncio.create_task(self._heartbeat_public()))
                        self._start_ws_monitor("public")
                        await self._ensure_public_subscription()
                    except Exception as e:
                        self._ws_public_connected = False
                        logger.error(f"Failed to connect to public WebSocket: {e} (retry {self._ws_public_retry_count}, backoff {self._get_ws_backoff(self._ws_public_retry_count)}s)")
                except Exception as e:
                    self._ws_public_connected = False
                    logger.error(f"Failed to connect to public WebSocket: {e} (retry {self._ws_public_retry_count}, backoff {self._get_ws_backoff(self._ws_public_retry_count)}s)")
        finally:
            self._ws_public_reconnecting = False

    async def _connect_private_ws(self):
        if self._ws_private_reconnecting:
            return
        self._ws_private_reconnecting = True
        try:
            async with self._ws_reconnect_lock_private:
                if self._ws_private and self._is_ws_open(self._ws_private):
                    self._ws_private_connected = True
                    return

                # 清理旧任务和连接，防止重连后任务泄漏
                self._cancel_ws_tasks(self._ws_private_tasks, "private")
                await self._close_ws(self._ws_private, "private")
                self._ws_private = None
                self._ws_private_logged_in = False

                if not hasattr(self, '_ws_private_retry_count'):
                    self._ws_private_retry_count = 0
                    self._ws_private_last_retry = 0

                now = time.time()
                backoff = self._get_ws_backoff(self._ws_private_retry_count)
                if now - self._ws_private_last_retry < backoff:
                    await asyncio.sleep(backoff - (now - self._ws_private_last_retry))

                self._ws_private_retry_count += 1
                self._ws_private_last_retry = time.time()

                # ── 多代理源自动切换：获取当前活跃代理（自动跳过被禁用的代理）──
                current_proxy = self._get_active_proxy()
                use_proxy = current_proxy is not None

                try:
                    # P3-1-FIX: 境内环境必须优先代理（OKX 直连被墙）。配置了代理时先走代理，
                    # 代理失败才回退直连（境外环境 proxy=None 时直接走直连）。
                    if use_proxy:
                        try:
                            from websockets_proxy import Proxy, proxy_connect
                            proxy = Proxy.from_url(current_proxy)
                            # P33: 代理连接必须显式超时，否则代理半死时重连永久阻塞
                            self._ws_private = await proxy_connect(self.ws_private_url, proxy=proxy, ping_interval=25, proxy_conn_timeout=10)
                            self._mark_proxy_success(current_proxy)
                            logger.info(f"Connected to OKX private WebSocket (via proxy {current_proxy})")
                        except ImportError:
                            if self.allow_direct_fallback:
                                logger.error("websockets-proxy not installed, falling back to direct")
                                self._ws_private = await websockets.connect(self.ws_private_url, ping_interval=None,
                                    close_timeout=5, max_size=2**20)
                                logger.info("Connected to OKX private WebSocket (direct)")
                            else:
                                raise
                        except Exception as proxy_e:
                            # 标记当前代理失败（达阈值后禁用该代理并自动切换下一个）
                            self._mark_proxy_failed(current_proxy, hard_fail=self._is_connection_refused(proxy_e))
                            if self.allow_direct_fallback:
                                # P3-1: 代理失败时回退直连
                                logger.warning(f"P3-1: Proxy WS failed ({proxy_e}), falling back to direct")
                                self._ws_private = await websockets.connect(self.ws_private_url, ping_interval=None,
                                    close_timeout=5, max_size=2**20)
                                logger.info("P3-1: Connected to OKX private WebSocket (direct after proxy fail)")
                            else:
                                logger.warning(f"Private WS proxy connect failed ({proxy_e}), will retry with next proxy")
                                raise
                    else:
                        self._ws_private = await websockets.connect(self.ws_private_url, ping_interval=None,
                            close_timeout=5, max_size=2**20)
                        logger.info("Connected to OKX private WebSocket (direct)")

                    self._ws_private_connected = True
                    self._ws_private_last_pong = time.time()
                    self._ws_private_logged_in = False

                    # P14: 网络恢复后重置延迟状态
                    self._reset_latency_state()

                    await self._send_ws_login()

                    self._ws_private_tasks.append(asyncio.create_task(self._process_private_ws()))
                    self._ws_private_tasks.append(asyncio.create_task(self._heartbeat_private()))
                    self._start_ws_monitor("private")
                    await self._ensure_private_subscription()
                except Exception as e:
                    self._ws_private_connected = False
                    self._ws_private_logged_in = False
                    logger.error(f"Failed to connect to private WebSocket: {e} (retry {self._ws_private_retry_count}, backoff {self._get_ws_backoff(self._ws_private_retry_count)}s)")
        finally:
            self._ws_private_reconnecting = False

    def _get_ws_backoff(self, retry_count: int) -> int:
        """WebSocket重连退避时间
        P6: 扩展退避上限，快速重试→逐渐延长→最大5分钟
        0-3次: 2-8s, 4-6次: 16-64s, 7-10次: 128-300s
        P14: 添加随机jitter防止重连风暴
        """
        import random
        if retry_count <= 3:
            backoff = min(8, 2 * (2 ** max(0, retry_count - 1)))
        elif retry_count <= 6:
            backoff = min(60, 16 * (2 ** max(0, retry_count - 4)))
        else:
            backoff = min(300, 128 * (2 ** max(0, retry_count - 7)))
        # P14: 添加±30%的随机jitter，防止公/私WS同时重连
        jitter = random.uniform(0.7, 1.3)
        return int(backoff * jitter)

    def _reset_latency_state(self):
        """P14: WebSocket重连成功后重置延迟状态
        网络恢复后延迟EMA可能仍反映断开前的高延迟，需要重置
        以允许系统快速恢复正常运行。
        """
        if self._latency_ema > 5000:
            logger.info(
                f"P14: Resetting latency state after WS reconnect "
                f"(EMA was {self._latency_ema:.0f}ms, circuit_open={self._latency_circuit_open})"
            )
            self._latency_ema = 0.0
            self._latency_circuit_open = False
            self._latency_critical_count = 0
            self._latency_samples.clear()

    def _cancel_ws_tasks(self, tasks: List[asyncio.Task], ws_name: str = ""):
        """取消并清理旧的WebSocket任务，防止重连后任务泄漏
        P6: 跳过当前正在执行的任务（避免取消调用者自身导致竞态条件）
        """
        current_task = asyncio.current_task()
        for task in list(tasks):  # 复制列表避免迭代中修改
            if task is current_task:
                continue  # P6: 不取消当前任务
            if not task.done():
                try:
                    task.cancel()
                except Exception:
                    pass
        tasks.clear()
        logger.debug(f"Cancelled {ws_name} WebSocket tasks")

    async def _close_ws(self, ws, ws_name: str = ""):
        """安全关闭WebSocket连接"""
        if ws is None:
            return
        try:
            if self._is_ws_open(ws):
                await ws.close()
        except Exception:
            pass
        logger.debug(f"Closed {ws_name} WebSocket connection")

    async def _send_ws_login(self):
        if not self._ws_private or not self._is_ws_open(self._ws_private):
            return
        try:
            self._get_current_keys()
            timestamp = str(int(time.time()))
            method = "GET"
            path = "/users/self/verify"
            signature = self._generate_signature(timestamp, method, path)

            login_msg = {
                "op": "login",
                "args": [{
                    "apiKey": self.api_key,
                    "timestamp": timestamp,
                    "passphrase": self.passphrase,
                    "sign": signature
                }]
            }

            await self._ws_private.send(json.dumps(login_msg))
            logger.info("Sent WebSocket login message")
        except Exception as e:
            logger.error(f"Failed to send WebSocket login: {e}")

    async def _process_public_ws(self):
        """处理公共WebSocket消息循环，异常时由监控任务触发重连"""
        ws = self._ws_public
        try:
            async for message in ws:
                try:
                    # 处理纯文本 pong 响应（OKX pong 是纯文本 "pong"）
                    if message == "pong":
                        self._ws_public_last_pong = time.time()
                        continue

                    data = json.loads(message)

                    if data.get("event") == "subscribe":
                        continue

                    # 处理错误/取消订阅事件
                    if data.get("event") == "error":
                        logger.warning(f"Public WebSocket error event: {data}")
                        continue

                    channel = data.get("arg", {}).get("channel", "")
                    symbol = data.get("arg", {}).get("instId", "")
                    if channel == "books" and symbol:
                        tick_data = await self._consume_sequenced_orderbook(data, symbol)
                        if tick_data and self.tick_callback:
                            self._ws_public_last_data = time.time()
                            asyncio.create_task(self._dispatch_tick_callback(tick_data))
                except Exception as e:
                    logger.error(f"Error handling public WS message: {e}")
        except websockets.exceptions.ConnectionClosed as e:
            logger.warning(f"Public WebSocket connection closed: {e}")
        except Exception as e:
            logger.error(f"Error processing public WebSocket: {e}")
        finally:
            # 只有当前处理的连接仍是当前连接时才更新状态，避免覆盖新连接状态
            if self._ws_public is ws:
                self._ws_public_connected = False

    async def _dispatch_tick_callback(self, tick_data):
        """独立分发tick回调，防止回调阻塞消息循环"""
        try:
            result = self.tick_callback(tick_data)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.error(f"Error in tick callback: {e}")

    async def _consume_sequenced_orderbook(
        self,
        message: Dict[str, Any],
        symbol: str,
    ) -> Optional[TickData]:
        """Validate the OKX books snapshot/delta chain before deriving a quote tick."""
        rows = message.get("data") or []
        if not rows or not isinstance(rows[0], dict):
            return None
        book = rows[0]
        action = message.get("action")

        if action == "snapshot":
            try:
                self._books_last_sequence[symbol] = int(book["seqId"])
            except (KeyError, TypeError, ValueError):
                await self._resync_orderbook_stream(symbol, "snapshot_missing_seq_id")
                return None
            self._books_resync_pending.discard(symbol)
            return self._parse_tick_data(message, symbol)

        if action != "update" or symbol in self._books_resync_pending:
            return None

        try:
            previous_sequence = int(book["prevSeqId"])
            sequence = int(book["seqId"])
        except (KeyError, TypeError, ValueError):
            await self._resync_orderbook_stream(symbol, "update_missing_sequence")
            return None

        last_sequence = self._books_last_sequence.get(symbol)
        if last_sequence is None:
            await self._resync_orderbook_stream(symbol, "update_before_snapshot")
            return None
        if sequence == last_sequence and previous_sequence == last_sequence:
            return None
        if previous_sequence != last_sequence or sequence <= previous_sequence:
            await self._resync_orderbook_stream(symbol, "sequence_gap")
            return None

        self._books_last_sequence[symbol] = sequence
        return self._parse_tick_data(message, symbol)

    async def _resync_orderbook_stream(self, symbol: str, reason: str) -> None:
        self._books_last_sequence.pop(symbol, None)
        if symbol in self._books_resync_pending:
            return
        self._books_resync_pending.add(symbol)
        logger.warning(f"Orderbook sequence invalid for {symbol}: {reason}; resyncing")

        try:
            fallback_book = await asyncio.to_thread(self.get_order_book, symbol, 50)
            if fallback_book:
                fallback_tick = self._parse_tick_data({"data": [fallback_book]}, symbol)
                if fallback_tick and self.tick_callback:
                    asyncio.create_task(self._dispatch_tick_callback(fallback_tick))
        except Exception as exc:
            logger.warning(f"REST orderbook fallback failed for {symbol}: {exc}")

        if self._ws_public is None or not self._is_ws_open(self._ws_public):
            return
        subscription = {"channel": "books", "instId": symbol}
        try:
            await self._ws_public.send(json.dumps({"op": "unsubscribe", "args": [subscription]}))
            await self._ws_public.send(json.dumps({"op": "subscribe", "args": [subscription]}))
        except Exception as exc:
            logger.warning(f"Orderbook resubscribe failed for {symbol}: {exc}")

    async def _process_private_ws(self):
        """处理私有WebSocket消息循环，异常时由监控任务触发重连"""
        ws = self._ws_private
        try:
            async for message in ws:
                try:
                    # 处理纯文本 pong 响应（OKX pong 是纯文本 "pong"）
                    if message == "pong":
                        self._ws_private_last_pong = time.time()
                        continue

                    data = json.loads(message)

                    # 处理login成功事件
                    if data.get("event") == "login":
                        if data.get("code") == "0":
                            self._ws_private_logged_in = True
                            self._ws_private_retry_count = 0
                            logger.info("Private WebSocket login successful")
                        else:
                            logger.error(f"Private WebSocket login failed: {data}")
                        continue

                    if data.get("event") == "subscribe":
                        continue

                    # 处理错误/取消订阅事件
                    if data.get("event") == "error":
                        logger.warning(f"Private WebSocket error event: {data}")
                        continue

                    channel = data.get("arg", {}).get("channel", "")
                    if channel in ("positions", "orders", "account"):
                        self._ws_private_last_data = time.time()
                    if channel == "positions" and self.position_callback:
                        for pos in data.get("data", []):
                            asyncio.create_task(self._dispatch_position_callback(pos))
                    elif channel == "orders" and self.order_callback:
                        for order in data.get("data", []):
                            asyncio.create_task(self._dispatch_order_callback(order))
                except Exception as e:
                    logger.error(f"Error handling private WS message: {e}")
        except websockets.exceptions.ConnectionClosed as e:
            logger.warning(f"Private WebSocket connection closed: {e}")
        except Exception as e:
            logger.error(f"Error processing private WebSocket: {e}")
        finally:
            # 只有当前处理的连接仍是当前连接时才更新状态，避免覆盖新连接状态
            if self._ws_private is ws:
                self._ws_private_connected = False

    async def _dispatch_position_callback(self, position):
        try:
            result = self.position_callback(position)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.error(f"Error in position callback: {e}")

    async def _dispatch_order_callback(self, order):
        try:
            result = self.order_callback(order)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.error(f"Error in order callback: {e}")

    async def _heartbeat_public(self):
        """公共WebSocket心跳：定期发送 ping 保持连接活跃"""
        while self._ws_running and self._ws_public and self._is_ws_open(self._ws_public):
            try:
                await self._ws_public.send("ping")
                await asyncio.sleep(15)
            except Exception as e:
                logger.warning(f"Public WebSocket heartbeat error: {e}")
                break

    async def _heartbeat_private(self):
        """私有WebSocket心跳：定期发送 ping 保持连接活跃"""
        while self._ws_running and self._ws_private and self._is_ws_open(self._ws_private):
            try:
                await self._ws_private.send("ping")
                await asyncio.sleep(15)
            except Exception as e:
                logger.warning(f"Private WebSocket heartbeat error: {e}")
                break

    def _start_ws_monitor(self, ws_name: str):
        """r181: 单例启动WS连接监控（首次连接失败也重连，避免重复监控）。"""
        task = getattr(self, f"_ws_{ws_name}_monitor_task", None)
        if getattr(self, "_ws_running", False) and not (task and not task.done() and not task.cancelling()):
            task = asyncio.create_task(getattr(self, f"_monitor_{ws_name}_connection")())
            getattr(self, f"_ws_{ws_name}_tasks").append(task)
            setattr(self, f"_ws_{ws_name}_monitor_task", task)

    async def _monitor_public_connection(self):
        """监控公共WebSocket连接健康，必要时触发重连"""
        # 启动后短暂等待，让初始连接和订阅完成
        await asyncio.sleep(2)
        while self._ws_running:
            try:
                if self._ws_public_reconnecting:
                    await asyncio.sleep(1)
                    continue

                if not self._ws_public or not self._is_ws_open(self._ws_public):
                    self._ws_public_connected = False
                    if self._subscribed_public_channels:
                        logger.warning("Public WebSocket disconnected, triggering reconnect")
                        await self._connect_public_ws()
                else:
                    now = time.time()
                    data_age = now - self._ws_public_last_data if self._ws_public_last_data else None
                    # 数据断流检测（独立于 pong）：books 是高频推送，一旦断流即视为半死连接。旧逻辑用
                    # max(pong, data) 合并判断，pong 正常会掩盖断流，导致半死连接永不重连 → 交易停滞。
                    if data_age is not None and data_age > self._ws_data_timeout:
                        logger.warning(f"Public WebSocket data stall ({data_age:.0f}s no books data), closing and reconnecting")
                        try:
                            await self._ws_public.close()
                        except Exception:
                            pass
                        self._ws_public_connected = False
                        await self._connect_public_ws()
                    elif now - self._ws_public_last_pong > self._ws_heartbeat_interval + self._ws_pong_timeout:
                        # pong 超时但数据仍在流动：可能只是 pong 丢失，连接层仍健康，暂不关闭
                        logger.debug("Public WebSocket pong missed but data flowing, keeping connection")
                await asyncio.sleep(5)
            except Exception as e:
                logger.error(f"Error monitoring public WS: {e}")
                await asyncio.sleep(5)

    async def _monitor_private_connection(self):
        """监控私有WebSocket连接健康，必要时触发重连"""
        # 启动后短暂等待，让初始连接、登录和订阅完成
        await asyncio.sleep(2)
        while self._ws_running:
            try:
                if self._ws_private_reconnecting:
                    await asyncio.sleep(1)
                    continue

                if not self._ws_private or not self._is_ws_open(self._ws_private):
                    self._ws_private_connected = False
                    if self._subscribed_private_channels:
                        logger.warning("Private WebSocket disconnected, triggering reconnect")
                        await self._connect_private_ws()
                else:
                    now = time.time()
                    last_heartbeat = max(self._ws_private_last_pong, self._ws_private_last_data)
                    if now - last_heartbeat > self._ws_heartbeat_interval + self._ws_pong_timeout:
                        if now - self._ws_private_last_data <= 120:  # 私有推送稀疏，保持原宽阈值
                            logger.debug("Private WebSocket pong missed but data flowing, keeping connection")
                        else:
                            logger.warning("Private WebSocket heartbeat timeout, closing and reconnecting")
                            try:
                                await self._ws_private.close()
                            except Exception:
                                pass
                            self._ws_private_connected = False
                            await self._connect_private_ws()
                await asyncio.sleep(5)
            except Exception as e:
                logger.error(f"Error monitoring private WS: {e}")
                await asyncio.sleep(5)

    def is_ws_public_connected(self) -> bool:
        return self._ws_public_connected and self._ws_public is not None and self._is_ws_open(self._ws_public)

    def is_ws_private_connected(self) -> bool:
        return self._ws_private_connected and self._ws_private is not None and self._is_ws_open(self._ws_private)

    @staticmethod
    def _is_ws_open(ws) -> bool:
        """兼容 websockets v13+ 的 .state 和新老版本的 .open 属性"""
        if ws is None:
            return False
        if _WS_OPEN_STATE is not None:
            # websockets v13+：使用 state 属性
            return ws.state == _WS_OPEN_STATE
        # 回退到旧版 .open 属性
        return getattr(ws, 'open', False)

    def get_ws_status(self) -> Dict[str, Any]:
        """获取WebSocket连接状态摘要"""
        now = time.time()
        return {
            "public_connected": self.is_ws_public_connected(),
            "private_connected": self.is_ws_private_connected(),
            "public_last_pong_age": round(now - self._ws_public_last_pong, 2) if self._ws_public_last_pong else None,
            "private_last_pong_age": round(now - self._ws_private_last_pong, 2) if self._ws_private_last_pong else None,
            "public_last_data_age": round(now - self._ws_public_last_data, 2) if self._ws_public_last_data else None,
            "private_last_data_age": round(now - self._ws_private_last_data, 2) if self._ws_private_last_data else None,
            "public_subscribed_channels": len(self._subscribed_public_channels),
            "private_subscribed_channels": len(self._subscribed_private_channels),
        }

    async def close_websocket(self):
        self._ws_running = False

        # 取消所有WebSocket相关任务
        self._cancel_ws_tasks(self._ws_public_tasks, "public")
        self._cancel_ws_tasks(self._ws_private_tasks, "private")

        if self._ws_public:
            try:
                await self._ws_public.close()
                logger.info("Public WebSocket closed")
            except Exception as e:
                logger.error(f"Error closing public WebSocket: {e}")

        if self._ws_private:
            try:
                await self._ws_private.close()
                logger.info("Private WebSocket closed")
            except Exception as e:
                logger.error(f"Error closing private WebSocket: {e}")

        self._ws_public_connected = False
        self._ws_private_connected = False

    def _parse_tick_data(self, raw_data: Dict[str, Any], symbol: str) -> Optional[TickData]:
        try:
            data = raw_data.get("data", [{}])[0]

            if "asks" in data and "bids" in data:
                asks = data.get("asks", [])
                bids = data.get("bids", [])
                bid_price = float(bids[0][0]) if bids else 0
                bid_volume = float(bids[0][1]) if bids else 0
                ask_price = float(asks[0][0]) if asks else 0
                ask_volume = float(asks[0][1]) if asks else 0
                price = (bid_price + ask_price) / 2 if bid_price > 0 and ask_price > 0 else ask_price or bid_price
                return TickData(
                    symbol=symbol,
                    price=price,
                    volume=0,
                    bid_price=bid_price,
                    bid_volume=bid_volume,
                    ask_price=ask_price,
                    ask_volume=ask_volume,
                    timestamp=datetime.fromtimestamp(int(data.get("ts", str(int(time.time() * 1000)))) / 1000)
                )
            else:
                return TickData(
                    symbol=symbol,
                    price=float(data.get("last", "0")),
                    volume=float(data.get("vol24h", "0")),
                    bid_price=float(data.get("bidPx", "0")),
                    bid_volume=float(data.get("bidSz", "0")),
                    ask_price=float(data.get("askPx", "0")),
                    ask_volume=float(data.get("askSz", "0")),
                    timestamp=datetime.fromtimestamp(int(data.get("ts", "0")) / 1000)
                )
        except Exception as e:
            logger.error(f"Error parsing tick data: {e}")
            return None

    def _parse_bar_data(self, raw_data: List[List[str]], symbol: str, interval: str) -> List[BarData]:
        bars = []
        for bar in raw_data:
            try:
                bars.append(BarData(
                    symbol=symbol,
                    timestamp=datetime.fromtimestamp(int(bar[0]) / 1000),
                    open=float(bar[1]),
                    high=float(bar[2]),
                    low=float(bar[3]),
                    close=float(bar[4]),
                    volume=float(bar[5]),
                    interval=interval
                ))
            except Exception as e:
                logger.error(f"Error parsing bar data: {e}")
        return bars

    def _parse_position(self, raw_data: Dict[str, Any]) -> Optional[Position]:
        try:
            pos = raw_data.get("pos", "0")
            avg_px = raw_data.get("avgPx", "0")
            mark_px = raw_data.get("markPx", "0")
            upl = raw_data.get("upl", "0")
            margin = raw_data.get("margin", "0")
            lever = raw_data.get("lever", "1")
            mmr = raw_data.get("mmr", "0")
            notional_usd = raw_data.get("notionalUsd", "0")
            liq_px = raw_data.get("liqPx", "0")
            # mgnRatio＝交易所口径的保证金率。实盘量纲是百分数量级（2026-11-20
            # XRP-USDT-SWAP short 实测 52.26933813361085），下游做阈值判定前必须过量纲门禁。
            mgn_ratio = raw_data.get("mgnRatio", "0")

            pos_qty = float(pos) if pos else 0.0
            avg_cost_val = float(avg_px) if avg_px else 0.0
            mark_price_val = float(mark_px) if mark_px else 0.0
            margin_val = float(margin) if margin else 0.0
            leverage_val = int(lever) if lever else 1
            notional_val = float(notional_usd) if notional_usd else 0.0
            liq_px_val = float(liq_px) if liq_px else 0.0
            mgn_ratio_val = float(mgn_ratio) if mgn_ratio else 0.0

            # 降级方案：如果API返回的margin为0，用名义价值/杠杆估算
            if margin_val == 0 and pos_qty != 0 and leverage_val > 0:
                if notional_val > 0:
                    margin_val = notional_val / leverage_val
                elif avg_cost_val > 0:
                    # 最后降级：用数量×均价估算（不准确，未计入ctVal）
                    notional_val = abs(pos_qty) * avg_cost_val
                    margin_val = notional_val / leverage_val
                logger.debug(f"Position margin estimated for {raw_data.get('instId', '')}: {margin_val:.2f} (notional={notional_val:.2f}, leverage={leverage_val})")

            return Position(
                symbol=raw_data.get("instId", ""),
                side=raw_data.get("posSide", ""),
                quantity=pos_qty,
                avg_cost=avg_cost_val,
                mark_price=mark_price_val,
                unrealized_pnl=float(upl) if upl else 0.0,
                margin=margin_val,
                leverage=leverage_val,
                maintenance_margin_rate=float(mmr) if mmr else 0.0,
                notional_usd=notional_val,
                liquidation_price=liq_px_val,
                margin_ratio=mgn_ratio_val,
                timestamp=datetime.now()
            )
        except Exception as e:
            logger.error(f"Error parsing position: {e}")
            return None

    def _parse_account_info(self, raw_data: Dict[str, Any]) -> Optional[AccountInfo]:
        try:
            # 权益口径（方案B）统一由 core.account_equity 解析：
            # 总权益 = USDT 权益 + 现货持仓 eqUsd；保证金占用/可用余额只由 USDT 推导。
            equity = parse_equity_breakdown(raw_data)
            margin_rate = equity.used_margin / equity.total_equity if equity.total_equity > 0 else 0.0

            return AccountInfo(
                total_equity=equity.total_equity,
                available_balance=equity.available_balance,
                used_margin=equity.used_margin,
                unrealized_pnl=equity.unrealized_pnl,
                margin_rate=margin_rate,
                timestamp=datetime.now()
            )
        except Exception as e:
            logger.error(f"Error parsing account info: {e}")
            return None

    def _parse_funding_rate(self, raw_data: Dict[str, Any], symbol: str) -> Optional[FundingRate]:
        try:
            return FundingRate(
                symbol=symbol,
                funding_rate=float(raw_data.get("fundingRate", "0")),
                next_funding_time=datetime.fromtimestamp(int(raw_data.get("nextFundingTime", "0")) / 1000),
                timestamp=datetime.now()
            )
        except Exception as e:
            logger.error(f"Error parsing funding rate: {e}")
            return None

    def close(self):
        self._session.close()
        if self._async_session and not self._async_session.closed:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.create_task(self._async_session.close())
                else:
                    loop.run_until_complete(self._async_session.close())
            except RuntimeError:
                pass
        if self._ws_public:
            asyncio.create_task(self._ws_public.close())
        if self._ws_private:
            asyncio.create_task(self._ws_private.close())
