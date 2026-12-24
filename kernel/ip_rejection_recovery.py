"""#361 OKX「IP 不在白名单」拒绝的自恢复判据与去重状态。

单独成模块的两个理由：

1. `core/okx_client.py` 是 3.6k 行的存量文件，复杂度冻结门禁（`scripts/complexity_freeze.py` [B]/[C]）
   要求新逻辑成模块而不是继续加长存量函数；
2. 「什么算白名单拒绝」「这个出口是否已经告过警」是一把可独立下判的尺子。放进客户端里就只能
   靠把整条 HTTP 通道搬进用例来测，而那种测法历来是假绿的温床（台账#369 同一课）。

生产实据（2026-11-25 18:58–19:04）：引擎 5.8 分钟被 50110 拒 562 次、出口固定 2 个未加白 IP，
而同代理新起的签名请求 7 把密钥 21/21 全部 `code 0` ⇒ 锁死点在「长连接复用同一出口 + 4xx 分支
不切密钥」，不在密钥本身。

判据只有一条被放宽过一次就再也收不回来的东西——哪些 4xx 算白名单拒绝，所以这里写得比调用方更窄：
状态码只认 401/403，文案必须同时具备白名单语义，其他 4xx 一律返回空串（调用方据此保持即时返回）。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any, Callable, Dict, Optional

from loguru import logger

#: 同一个出口的归因行去重窗口（实测 97 次/分钟，逐条刷会淹掉整张日志面）
IP_REJECT_LOG_SEC = 30.0
#: 「整条签名通道不可用」CRITICAL 的去重窗口
IP_REJECT_ALL_SEC = 300.0
#: 「这把密钥在这个出口被拒」的记忆窗口；过期后清零，避免跨小时累积成假的全拒
IP_REJECT_TTL_SEC = 120.0
#: 归因重试前的固定小睡：够让代理重新选路，又不至于把下单延迟拖成秒级
RETRY_BACKOFF_SEC = 0.25
#: r233：同一出口确认「全池被拒」后，整条私网签名通道的熔断基础/上限冷却（秒）。
#: 全拒期间每次探针仍失败则指数退避，避免 5 小时持续轮询 7 把 key 的 401 风暴。
AUTH_CIRCUIT_BASE_SEC = 30.0
AUTH_CIRCUIT_MAX_SEC = 300.0
#: r234：门闩短路期间的汇总日志窗口。每次业务轮询都会撞门，逐条 DEBUG 仍会形成数万行噪声。
AUTH_GATE_SUMMARY_SEC = 30.0
#: 需要签名的私网 REST 前缀。公共行情（/api/v5/market、/api/v5/public）永不受此熔断影响。
_PRIVATE_AUTH_PREFIXES = (
    "/api/v5/account/", "/api/v5/asset/", "/api/v5/trade/", "/api/v5/users/",
    "/api/v5/finance/", "/api/v5/subaccount/", "/api/v5/copytrading/", "/api/v5/broker/",
)

_IP_IN_MSG = re.compile(r"Your IP ([0-9a-fA-F:.]+)")


def is_private_auth_path(path: Any) -> bool:
    """是否是需要 API-key 签名的私网 REST 路径（纯函数，供熔断与单测共用）。"""
    return isinstance(path, str) and path.startswith(_PRIVATE_AUTH_PREFIXES)


def is_auth_circuit_response(data: Any) -> bool:
    """是否是本地门闩返回的结构化短路结果（没有发出真实网络请求）。"""
    return isinstance(data, dict) and str(data.get("code", "")) == "auth_circuit_open"


def detect(status: Any, body: Any) -> str:
    """返回被拒的出口 IP（识别不到文案里的 IP 时返回 `"unknown"`），非白名单类返回空串。"""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return ""
    if code not in (401, 403) or not body:
        return ""
    text = body if isinstance(body, str) else str(body)
    if "50110" not in text and "not included in your API key" not in text:
        return ""
    m = _IP_IN_MSG.search(text)
    return m.group(1) if m else "unknown"


def key_fingerprint(api_key: Optional[str]) -> str:
    """归因用的单向指纹：密钥明文一旦进日志就进了可外传的取证面。"""
    if not api_key:
        return "none"
    return hashlib.sha256(str(api_key).encode("utf-8")).hexdigest()[:8]


def drop_pinned_connection(old: Any, make_new: Callable[[], Any]) -> None:
    """丢掉连接池里那条被坏出口钉死的长连接：先换上新的，再尽力关旧的。

    只 `close()` 不重建等于继续复用同一对象，出口照旧（探针实证），所以顺序是「先换后关」。
    """
    fresh = make_new()
    try:
        old.close()
    except Exception:  # 关闭失败不影响新连接已就位
        pass
    return fresh


class IpRejectionLedger:
    """按出口去重的归因账本 + 按密钥记忆的「这批都在这个出口被拒」判定。"""

    def __init__(self, pool_size: Callable[[], int], rotate: Callable[[], None],
                 log: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self._pool_size = pool_size
        self._rotate = rotate
        self._log = log
        self._clock = clock
        self._rejected_keys: Dict[str, float] = {}
        self._logged_exits: Dict[str, float] = {}
        self._pruned_at = 0.0
        self._all_alerted_at = 0.0
        # r233：全池拒绝熔断闩锁，仅真实签名成功可清。代理会在每次重连/丢连接时换出口，
        # 不能把“换出口”当恢复证据，否则 7 key 的发现风暴会从一个 IP 传染到下一个 IP。
        self._blocked_until = 0.0
        self._blocked_ip = ""
        self._all_rejected = False
        self._block_streak = 0
        # r234：门闩短路汇总日志的节流状态（只统计，不改变熔断判定）。
        self._gate_skips_since_log = 0
        self._gate_last_log_at: Optional[float] = None

    def _reset_all_rejected(self, now: float) -> None:
        self._rejected_keys.clear()
        self._all_rejected = False
        self._blocked_ip = ""
        self._block_streak = 0
        self._blocked_until = 0.0
        self._pruned_at = now
        self._all_alerted_at = 0.0
        self._gate_skips_since_log = 0
        self._gate_last_log_at = None

    def note(self, rejected_ip: str, path: str, api_key: Optional[str]) -> int:
        """记一笔、切一把密钥、按需落归因行；返回窗口内已被拒的密钥数。"""
        now = self._clock()
        if not self._all_rejected and now - self._pruned_at > IP_REJECT_TTL_SEC:
            self._rejected_keys.clear()
            self._pruned_at = now
        self._rejected_keys[api_key or ""] = now
        self._rotate()
        if now - self._logged_exits.get(rejected_ip, 0.0) > IP_REJECT_LOG_SEC:
            self._logged_exits[rejected_ip] = now
            self._log.warning(
                f"[OKX-50110] 出口 {rejected_ip} 不在密钥指纹 {key_fingerprint(api_key)} 的"
                f"白名单内（{path}）：已丢弃钉死的长连接并切换密钥（#361）")
        pool_n = max(1, int(self._pool_size() or 1))
        count = len(self._rejected_keys)
        if count >= pool_n:
            if not self._all_rejected:
                self._all_rejected = True
                self._block_streak = 1
                self._blocked_until = now + AUTH_CIRCUIT_BASE_SEC
            elif now >= self._blocked_until:
                # 冷却结束后的探针仍被拒（出口可能已轮换）：继续指数退避，不重新发 7 把钥匙。
                self._block_streak += 1
                cooldown = min(AUTH_CIRCUIT_MAX_SEC,
                               AUTH_CIRCUIT_BASE_SEC * (2 ** (self._block_streak - 1)))
                self._blocked_until = now + cooldown
            # 同一故障窗内的并发拒绝不重复加倍冷却/延长计时。
            self._blocked_ip = rejected_ip
            if now - self._all_alerted_at > IP_REJECT_ALL_SEC:
                self._all_alerted_at = now
                self._log.critical(
                    f"[OKX-50110] {pool_n} 把密钥在出口 {rejected_ip} 上全部无可用白名单（{path}）："
                    f"整条签名通道不可用，需运营者加白该出口或钉死代理节点（#357）")
        return count

    def rejected_count(self) -> int:
        return len(self._rejected_keys)

    def is_blocked(self) -> bool:
        """当前是否处于私网全拒熔断（冷却期内）。"""
        return self._clock() < self._blocked_until

    def retry_after(self) -> float:
        return max(0.0, self._blocked_until - self._clock())

    def consume_gate_log(self) -> tuple[bool, int]:
        """门闩短路日志节流：最多每 AUTH_GATE_SUMMARY_SEC 输出一条汇总。

        返回 ``(should_log, suppressed_since_last)``。计数仅用于日志汇总；
        每次短路仍会真实增加计数，绝不丢弃/合并任何业务请求。
        """
        self._gate_skips_since_log += 1
        now = self._clock()
        if (self._gate_last_log_at is not None
                and now - self._gate_last_log_at < AUTH_GATE_SUMMARY_SEC):
            return False, 0
        suppressed = max(0, self._gate_skips_since_log - 1)
        self._gate_skips_since_log = 0
        self._gate_last_log_at = now
        return True, suppressed

    @property
    def blocked_ip(self) -> str:
        return self._blocked_ip if self.is_blocked() else ""

    def allow_request(self, path: Any) -> bool:
        """公共行情始终放行；私网仅在冷却窗口内短路，到期只允许新一轮发现/探针。"""
        if not is_private_auth_path(path):
            return True
        return not self.is_blocked()

    def note_success(self, path: Any) -> bool:
        """已签名私网请求成功才解除全拒闩锁；公共接口成功绝不代清零。"""
        if not is_private_auth_path(path):
            return False
        now = self._clock()
        changed = bool(self._rejected_keys) or self._blocked_until > 0
        self._reset_all_rejected(now)
        if changed:
            self._log.info(f"[OKX-50110] 私网签名通道恢复（{path}）：清零全拒熔断状态")
        return changed


def new_ledger(client: Any) -> IpRejectionLedger:
    """客户端接线：池大小与切密钥都从宿主取，日志走 loguru（与客户端其余归因行同源）。"""
    return IpRejectionLedger(
        lambda: client._api_pool.count if client._api_pool else 1, client._rotate_key, logger)


class IpRejectionRecoveryMixin:
    """挂到 `OKXClient` 上的 4xx 处置接线：判据、去重、日志全在本模块，类里只留调用点。

    放 Mixin 而不是继续往 `core/okx_client.py`（3.6k 行存量文件）里加方法，
    是复杂度冻结门禁 [B]/[C] 的直接要求，也让这套判据可脱离整条 HTTP 通道单测。
    """

    @staticmethod
    def sync_error_body(response: Any) -> Any:
        """4xx 响应体：先按 JSON 取，取不到退回截断文本（与历史行为逐字相同）。"""
        try:
            return response.json()
        except Exception:
            return response.text[:200]

    def _auth_gate_allows(self, path: str) -> bool:
        ledger = getattr(self, "_ip_ledger", None)
        return ledger is None or ledger.allow_request(path)

    @property
    def private_auth_blocked(self) -> bool:
        """r234：只读门闩状态，供上游数据新鲜度门避免把本地短路当网络故障。"""
        ledger = getattr(self, "_ip_ledger", None)
        return bool(ledger is not None and ledger.is_blocked())

    def _auth_gate_blocked_response(self, path: str) -> Dict[str, Any]:
        ledger = getattr(self, "_ip_ledger", None)
        wait = ledger.retry_after() if ledger is not None else 0.0
        exit_ip = ledger.blocked_ip if ledger is not None else ""
        if ledger is not None:
            should_log, suppressed = ledger.consume_gate_log()
            if should_log:
                logger.warning(
                    f"[OKX-auth-circuit] signed requests suppressed by local breaker: "
                    f"latest={path}, exit={exit_ip or 'unknown'}, retry_in={wait:.1f}s, "
                    f"suppressed_since_last={suppressed}")
        else:
            logger.debug(f"[OKX-auth-circuit] skip signed request {path}: exit {exit_ip or 'unknown'}, retry in {wait:.1f}s")
        return {"code": "auth_circuit_open", "data": {},
                "msg": "private API auth circuit open; retry after cooldown"}

    def _auth_gate_success(self, path: str) -> None:
        ledger = getattr(self, "_ip_ledger", None)
        if ledger is not None:
            ledger.note_success(path)

    def _warn_proxy_blocked(self, status: int, current_proxy: Optional[str],
                            use_direct: bool, path: str) -> None:
        """403 且走代理：代理节点可能被 OKX 屏蔽，5 分钟去重告警（直连环境无意义降级）。"""
        if status != 403 or not current_proxy or use_direct:
            return
        now = time.time()
        if now - getattr(self, "_last_proxy_403_warn_ts", 0.0) > 300:
            self._last_proxy_403_warn_ts = now
            logger.warning(f"HTTP 403 from {path}: 代理节点 {current_proxy} 可能被 OKX 屏蔽，"
                           f"建议更换节点或检查代理配置")

    def _new_proxied_session(self) -> Any:
        import requests
        s = requests.Session()
        if self.proxy:
            s.proxies = {"http": self.proxy, "https": self.proxy}
        return s

    def _new_direct_session(self) -> Any:
        import requests
        s = requests.Session()
        s.proxies = {"http": None, "https": None}
        s.trust_env = False  # 禁用系统代理环境变量
        return s

    def _build_async_session(self, adaptive_timeout: float) -> Any:
        """新建带独立连接池的 async session（P6/P7 原内联逻辑抽出，供 #361 丢弃后重建复用）。"""
        import aiohttp
        connector = aiohttp.TCPConnector(
            limit=50,           # P7: 总连接数50（原20）
            limit_per_host=25,  # P7: 单host连接数25（原10）
            ttl_dns_cache=300,  # P7: DNS缓存5分钟
            force_close=False,  # P7: 启用keep-alive连接复用
            enable_cleanup_closed=True,
        )
        session_kwargs: Dict[str, Any] = {
            "connector": connector,
            "timeout": aiohttp.ClientTimeout(total=adaptive_timeout),
            "trust_env": True,
        }
        if self.proxy:
            os.environ.setdefault("HTTP_PROXY", self.proxy)
            os.environ.setdefault("HTTPS_PROXY", self.proxy)
            logger.debug(f"P6: aiohttp proxy set via env: {self.proxy}")
        return aiohttp.ClientSession(**session_kwargs)

    async def _drop_async_session(self) -> None:
        """异步侧同样不能只 close：置空后由本轮重试重建，旧 session 尽力关闭。"""
        old = self._async_session
        self._async_session = None
        if old is not None:
            try:
                await old.close()
            except Exception as e:
                logger.debug(f"旧 async session 关闭失败（不影响已置空的重建）: {e}")

    def _ip_reject_recover(self, status: Any, body: Any, path: str, use_direct: bool) -> bool:
        """同步通道：命中白名单拒绝就换连接 + 切密钥，返回「值得重试本轮」＝True。

        只 `close()` 不重建等于继续复用同一对象、出口照旧（探针实证：引擎 5.8 分钟被拒 562 次，
        同代理新连接 21/21 通过），所以连接替换走「先换后关」。
        """
        rejected_ip = detect(status, body)
        if not rejected_ip:
            return False
        factory = self._new_direct_session if use_direct else self._new_proxied_session
        attr = "_session_direct" if use_direct else "_session"
        setattr(self, attr, drop_pinned_connection(getattr(self, attr), factory))
        self._ip_ledger.note(rejected_ip, path, self.api_key)
        return self._ip_ledger.allow_request(path)

    async def _ip_reject_recover_async(self, status: Any, body: Any, path: str,
                                       use_direct: bool) -> bool:
        """异步通道：除同步侧的换连接/切密钥，还要丢弃被钉死的 ClientSession。"""
        if not detect(status, body):
            return False
        retry = self._ip_reject_recover(status, body, path, use_direct)
        await self._drop_async_session()
        return retry
