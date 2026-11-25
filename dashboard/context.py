"""
Dashboard 运行时状态上下文
从 dashboard_api.py 提取全部模块级状态（配置/限流/OKX缓存熔断/共享会话/auth/懒加载服务），
解耦 Flask 路由与全局状态；dashboard_api 经 PEP 562 __getattr__ 委托保持向后兼容。
fail-closed：任一服务创建失败仅记日志并返回 None，不阻断 dashboard 启动。
"""
import os
import json
import time
import sqlite3
import threading
from datetime import datetime

import yaml
import requests
from loguru import logger
from dotenv import load_dotenv

from core.sms_sender import SmsSender
from core.auth_session import VerificationCodeStore, AuthSessionManager

# 导入时立即加载环境变量（保持原 dashboard_api 模块级时序）
load_dotenv()

RATE_LIMIT_PER_MINUTE = 120
RATE_LIMIT_WINDOW_SECONDS = 60
OKX_CACHE_TTL_SECONDS = 5   # 缓存5秒
OKX_FAIL_CACHE_TTL = 30     # 失败缓存30秒，避免OKX不可达时重复挂起
OKX_CIRCUIT_BREAK_SECONDS = 60


class DashboardContext:
    """Dashboard 全部运行时状态与懒加载服务。"""

    def __init__(self):
        self.config = None
        self.db_path = "./data/trading.db"
        # 内存限流：每个IP的请求时间戳列表
        self.rate_limit_store = {}
        self.rate_limit_lock = threading.Lock()
        # OKX API 响应缓存（避免前端轮询触发 429 限流）
        self.okx_cache = {}
        self.okx_cache_lock = threading.Lock()
        # #377：每个 key「交易所上次真的答上」的时刻（与 5 秒结果缓存分开计时）
        self.okx_last_answer = {}
        # 全局 OKX 熔断：任一请求失败（代理/OKX 不可达）即短时跳过所有行情请求，
        # 避免 get_orderbook_summary 对每个持仓币种逐个发起会卡死数秒的同步请求
        self.okx_circuit_open_until = 0.0
        self.okx_circuit_lock = threading.Lock()
        # 共享 HTTP 会话：复用 TCP/SSL 连接（keep-alive），避免 SSL 握手把 CPU 打满
        self.okx_session = None
        self.okx_session_lock = threading.Lock()
        # auth 组件（init_auth 初始化）
        self.sms_sender = None
        self.verification_store = None
        self.session_manager = None
        self.account_hashes = {}
        # 懒加载服务单例
        self._sqlite_storage = None
        self._redis_cache = None
        self._data_analysis_engine = None
        self._report_generator = None
        self._intelligent_analysis_agent = None

    # ── 配置 ─────────────────────────────────────────────
    def load_config(self):
        """加载配置（复用 configs.settings.load_config 做 Pydantic 校验与环境变量解析，
        仅在校验失败时回退直接读 config.yaml，避免 dashboard 启动被配置错误阻断）。"""
        try:
            from configs.settings import load_config as _load_validated
            self.config = _load_validated()
            return self.config
        except Exception as e:
            logger.warning(f"Validated config load failed, falling back to raw yaml: {e}")
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.yaml")
        if os.path.exists(config_path):
            with open(config_path, 'r', encoding='utf-8') as f:
                self.config = yaml.safe_load(f)
        return self.config

    def init_auth(self):
        """初始化手机验证码登录与账号密码登录组件（依赖 config，单例创建时调用一次）"""
        auth_cfg = self.config.get("auth", {}) if self.config else {}
        self.sms_sender = SmsSender(auth_cfg.get("sms", {}))
        code_cfg = auth_cfg.get("code", {}) or {}
        self.verification_store = VerificationCodeStore(
            cooldown_seconds=int(code_cfg.get("cooldown_seconds", 60)),
            max_per_hour=int(code_cfg.get("max_per_hour", 5)),
            expire_seconds=int(code_cfg.get("expire_seconds", 300)),
            max_attempts=int(code_cfg.get("max_attempts", 5)),
        )
        session_cfg = auth_cfg.get("session", {}) or {}
        self.session_manager = AuthSessionManager(ttl_days=int(session_cfg.get("ttl_days", 30)))
        # 账号密码登录（config 中明文配置，内存中以哈希存储对比）
        try:
            from werkzeug.security import generate_password_hash
            self.account_hashes = {
                str(u): generate_password_hash(str(p))
                for u, p in (auth_cfg.get("accounts", {}) or {}).items()
            }
        except Exception as e:
            logger.warning(f"账号密码哈希初始化失败: {e}")
            self.account_hashes = {}
        logger.info(f"账号密码登录: 已加载 {len(self.account_hashes)} 个账号")

    def get_auth_token(self):
        """获取认证token：优先从环境变量DASHBOARD_TOKEN读取，否则从config中读取"""
        token = os.getenv("DASHBOARD_TOKEN")
        if token:
            return token
        return self.config.get("dashboard", {}).get("token") if self.config else None

    def get_db_connection(self):
        """获取数据库连接"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ── 限流 ─────────────────────────────────────────────
    def check_rate_limit(self, client_ip, per_minute=RATE_LIMIT_PER_MINUTE, window=RATE_LIMIT_WINDOW_SECONDS):
        """检查给定IP是否超出速率限制。True=允许请求，False=被限流。"""
        now = time.time()
        with self.rate_limit_lock:
            timestamps = [t for t in self.rate_limit_store.get(client_ip, []) if t > now - window]
            if len(timestamps) >= per_minute:
                self.rate_limit_store[client_ip] = timestamps
                return False
            timestamps.append(now)
            self.rate_limit_store[client_ip] = timestamps
            return True

    # ── OKX 缓存 / 熔断 / 会话 ────────────────────────────
    def get_cached_okx(self, key):
        """获取缓存的OKX响应，未命中/过期/失败缓存均返回 None（不重试）"""
        with self.okx_cache_lock:
            entry = self.okx_cache.get(key)
            if not entry:
                return None
            ts, data, is_fail = entry
            if time.time() - ts > (OKX_FAIL_CACHE_TTL if is_fail else OKX_CACHE_TTL_SECONDS):
                self.okx_cache.pop(key, None)
                return None
            return None if is_fail else data

    def set_cached_okx(self, key, data):
        """写入OKX缓存"""
        with self.okx_cache_lock:
            self.okx_cache[key] = (time.time(), data, False)

    def set_cached_okx_fail(self, key):
        """缓存OKX请求失败（避免短时间内重复挂起）"""
        with self.okx_cache_lock:
            self.okx_cache[key] = (time.time(), None, True)

    def okx_circuit_open(self) -> bool:
        """True=熔断打开（最近发生过失败，应跳过请求）"""
        with self.okx_circuit_lock:
            return time.time() < self.okx_circuit_open_until

    def okx_circuit_remaining(self) -> float:
        """#377：熔断剩余秒数（0=没开）。盲区时长必须是可数的数，不是「大概一分钟」。"""
        with self.okx_circuit_lock:
            return max(0.0, self.okx_circuit_open_until - time.time())

    def mark_okx_answer(self, key):
        """#377：记下「交易所这一次真的答上了」的时刻（与 5 秒结果缓存分开）。

        缓存过期后读不到数，但「上次真实答复距今几秒」仍是我判断敞口盲区的唯一降级判据。
        """
        with self.okx_cache_lock:
            self.okx_last_answer[key] = time.time()

    def get_okx_last_answer(self, key):
        """#377：上次真实答复时间戳；从没答过 ⇒ None（不是 0，0 会被读成「刚刚」）。"""
        with self.okx_cache_lock:
            return self.okx_last_answer.get(key)

    def open_okx_circuit(self):
        """打开熔断（记录到未来 60 秒）"""
        with self.okx_circuit_lock:
            self.okx_circuit_open_until = time.time() + OKX_CIRCUIT_BREAK_SECONDS

    def get_okx_session(self):
        """共享 requests.Session（懒初始化，带连接池与代理）"""
        with self.okx_session_lock:
            if self.okx_session is None:
                self.okx_session = requests.Session()
                try:
                    proxy = self.config.get("okx", {}).get("proxy") if self.config else None
                    if proxy:
                        self.okx_session.proxies = {"http": proxy, "https": proxy}
                    adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0)
                    self.okx_session.mount("https://", adapter)
                    self.okx_session.mount("http://", adapter)
                except Exception:
                    pass
            return self.okx_session

    # ── 懒加载服务 ────────────────────────────────────────
    def get_sqlite_storage(self):
        """SQLiteStorage 单例（分析引擎与智能分析体共享同一数据源，避免重复创建 engine）"""
        if self._sqlite_storage is None:
            try:
                from data.sqlite_storage import SQLiteStorage
                self._sqlite_storage = SQLiteStorage(self.config or {})
            except Exception as e:
                logger.error(f"Failed to create SQLiteStorage: {e}")
        return self._sqlite_storage

    def get_redis_cache(self):
        """RedisCache 单例（TradeJournal 依赖，Redis 未启用时回退内存缓存）"""
        if self._redis_cache is None:
            try:
                from data.redis_cache import RedisCache
                self._redis_cache = RedisCache(self.config or {})
            except Exception as e:
                logger.error(f"Failed to create RedisCache: {e}")
        return self._redis_cache

    def get_data_analysis_engine(self):
        """数据分析引擎单例"""
        if self._data_analysis_engine is None:
            try:
                from analysis import DataAnalysisEngine
                self._data_analysis_engine = DataAnalysisEngine(self.config or {}, sqlite_storage=self.get_sqlite_storage())
            except Exception as e:
                logger.error(f"Failed to create DataAnalysisEngine: {e}")
        return self._data_analysis_engine

    def get_report_generator(self):
        """报表生成器单例"""
        if self._report_generator is None:
            try:
                from analysis import ReportGenerator
                engine = self.get_data_analysis_engine()
                if engine:
                    self._report_generator = ReportGenerator(engine)
            except Exception as e:
                logger.error(f"Failed to create ReportGenerator: {e}")
        return self._report_generator

    def get_market_data_manager(self):
        """市场数据管理器（market_data 包已移除，返回 None 由调用方降级处理）"""
        return None

    def get_intelligent_analysis_agent(self):
        """企业级智能交易记录分析智能体（只读分析，注入 sqlite + trade_journal + okx）"""
        if self._intelligent_analysis_agent is None:
            try:
                from analysis.intelligent_analysis_agent import IntelligentAnalysisAgent
                storage = self.get_sqlite_storage()
                okx_client = None
                try:
                    # 优先复用交易引擎注入的 okx_client，避免 dashboard 自建实例
                    from dashboard_api import _get_scheduler_attr
                    okx_client = _get_scheduler_attr("okx_client")
                except Exception:
                    okx_client = None
                if okx_client is None:
                    try:
                        from core.okx_client import OKXClient
                        okx_client = OKXClient(self.config or {})
                    except Exception as e:
                        logger.error(f"Failed to create OKXClient for analysis agent: {e}")
                # 注入 TradeJournal，否则历史分析与参数优化链路为空（available=False）
                trade_journal = None
                try:
                    from core.trade_journal import TradeJournal
                    trade_journal = TradeJournal(self.config or {}, storage, self.get_redis_cache(), okx_client=okx_client)
                except Exception as e:
                    logger.error(f"Failed to create TradeJournal for analysis agent: {e}")
                self._intelligent_analysis_agent = IntelligentAnalysisAgent(
                    config=self.config or {}, trade_journal=trade_journal,
                    sqlite_storage=storage, okx_client=okx_client,
                )
            except Exception as e:
                logger.error(f"Failed to create IntelligentAnalysisAgent: {e}")
        return self._intelligent_analysis_agent

    # ── 系统健康摘要 ──────────────────────────────────────
    def get_system_health_summary(self) -> dict:
        """系统健康摘要：进程存活、WSS状态、最近交易、恢复状态、代理、WAL"""
        import subprocess
        status = {
            "process_alive": True,  # dashboard 能响应说明进程存活
            "watchdog_alive": False, "main_alive": False,
            "wss_public_ok": False, "wss_private_ok": False,
            "last_trade_min_ago": None, "last_recovery_min_ago": None,
            "recovery_status": "unknown", "proxy_available": None,
            "wal": {"wal_enabled": False, "wal_file_bytes": 0},
        }
        try:  # 1. 检测进程
            result = subprocess.run(
                'Get-WmiObject Win32_Process -Filter "Name=\'python.exe\'" | Select-Object ProcessId,CommandLine | ForEach-Object { "$($_.ProcessId)|$($_.CommandLine)" }',
                shell=True, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5)
            for line in result.stdout.split('\n'):
                if 'okx_quant_trading' in line:
                    if 'watchdog.py' in line:
                        status["watchdog_alive"] = True
                    elif 'main.py' in line:
                        status["main_alive"] = True
        except Exception:
            pass
        try:  # 2. 最近交易时间
            conn = self.get_db_connection()
            row = conn.cursor().execute("SELECT MAX(create_time) as last_trade FROM trade_records").fetchone()
            if row and row["last_trade"]:
                last = datetime.fromisoformat(str(row["last_trade"]).replace("Z", "+00:00"))
                status["last_trade_min_ago"] = round((datetime.now() - last).total_seconds() / 60, 1)
            conn.close()
        except Exception:
            pass
        try:  # 3. WebSocket 状态（从缓存读取）
            ws_status = self.get_cached_okx("wss_status")
            if ws_status:
                status["wss_public_ok"] = ws_status.get("public_connected", False)
                status["wss_private_ok"] = ws_status.get("private_connected", False)
        except Exception:
            pass
        try:  # 4. 恢复状态（从持久化文件读取）
            recovery_file = "./data/recovery_state.json"
            if os.path.exists(recovery_file):
                with open(recovery_file, "r", encoding="utf-8") as f:
                    rstate = json.load(f)
                status["recovery_status"] = rstate.get("status", "unknown")
                if rstate.get("last_recovery_time"):
                    last = datetime.fromisoformat(rstate["last_recovery_time"])
                    status["last_recovery_min_ago"] = round((datetime.now() - last).total_seconds() / 60, 1)
        except Exception:
            pass
        try:  # 5. 代理可用性
            proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
            status["proxy_available"] = f"已配置: {proxy[:40]}..." if proxy else "未配置(直连)"
        except Exception:
            pass
        try:  # 6. WAL 预写日志状态（写入安全保障）
            storage = self.get_sqlite_storage()
            if hasattr(storage, "get_wal_status"):
                status["wal"] = storage.get_wal_status()
        except Exception:
            pass
        return status


_ctx = None
_ctx_lock = threading.Lock()


def get_dashboard_context() -> DashboardContext:
    """全局 DashboardContext 单例（首次调用时加载配置并初始化 auth，时序与原 dashboard_api 模块级一致）"""
    global _ctx
    if _ctx is None:
        with _ctx_lock:
            if _ctx is None:
                _ctx = DashboardContext()
                _ctx.load_config()
                _ctx.init_auth()
    return _ctx
