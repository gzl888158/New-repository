"""
可视化客户端API服务
提供交易系统数据的HTTP接口
"""
import json
import os
import sys
import time
from datetime import datetime
from flask import Flask, jsonify, request
from flask_cors import CORS
from loguru import logger
import hmac
import hashlib
import base64

# #256: 进程身份认领必须走带入口判据的通道（见文件头 app 初始化处）
from kernel.unified_layer import StructuredLogger

# Dashboard 运行时状态已提取到 dashboard.context.DashboardContext（Phase 3-1）
from dashboard.context import get_dashboard_context, OKX_FAIL_CACHE_TTL

_ctx = get_dashboard_context()  # 模块导入即加载配置并初始化 auth（时序与原模块级 load_config() 等价）

# #377：三处 OKX 同步读共用一把超时尺。此前持仓读写死 `(1, 2)`，而 11-26 实测该出口
# 中位 1712 ms、p-max 2852 ms（代理链路）——2 s 读预算连自己的 p-max 都盖不住，
# 每次超时还会把全局熔断打开 60 s ⇒ 一次慢读放大成一分钟敞口盲区。
# 取账户/权益两处已在用的 `(2, 3)`：覆盖实测 p-max 并留余量，仍是有界同步读，不会挂死看板。
_OKX_READ_TIMEOUT = (2, 3)

# 历史模块级符号委托到 DashboardContext（PEP 562，兼容全部延迟 import 调用点）
_CTX_ATTR_ALIASES = {
    "_rate_limit_store": "rate_limit_store", "_rate_limit_lock": "rate_limit_lock",
    "_okx_cache": "okx_cache", "_okx_cache_lock": "okx_cache_lock",
    "_okx_session": "okx_session", "_okx_session_lock": "okx_session_lock",
    "_okx_circuit_open_until": "okx_circuit_open_until", "_okx_circuit_lock": "okx_circuit_lock",
    "_account_hashes": "account_hashes", "_get_okx_session": "get_okx_session",
    "_okx_circuit_open": "okx_circuit_open", "_open_okx_circuit": "open_okx_circuit",
    "_get_sqlite_storage": "get_sqlite_storage", "_get_redis_cache": "get_redis_cache",
}


def __getattr__(name):
    target = _CTX_ATTR_ALIASES.get(name, name)
    if hasattr(_ctx, target):
        return getattr(_ctx, target)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Dashboard API modular routes (extracted to reduce God Object complexity)
from dashboard.sandbox_routes import register_routes as register_sandbox_routes
from dashboard.portfolio_routes import register_routes as register_portfolio_routes
from dashboard.algo_orders_routes import register_routes as register_algo_orders_routes
from dashboard.dashboard_routes import register_routes as register_dashboard_routes
from dashboard.risk_budget_routes import register_routes as register_risk_budget_routes
from dashboard.rule_engine_routes import register_routes as register_rule_engine_routes
from dashboard.ml_routes import register_routes as register_ml_routes
from dashboard.rl_routes import register_routes as register_rl_routes
from dashboard.param_opt_routes import register_routes as register_param_opt_routes
from dashboard.strategy_manager_routes import register_routes as register_strategy_manager_routes
from dashboard.learning_routes import register_routes as register_learning_routes
from dashboard.coordinator_routes import register_routes as register_coordinator_routes
from dashboard.loader_routes import register_routes as register_loader_routes
from dashboard.review_routes import register_routes as register_review_routes
from dashboard.market_data_routes import register_routes as register_market_data_routes
from dashboard.events_routes import register_routes as register_events_routes
from dashboard.intervention_routes import register_routes as register_intervention_routes
from dashboard.allocation_routes import register_routes as register_allocation_routes
from dashboard.auth_routes import register_routes as register_auth_routes
from dashboard.core_data_routes import register_routes as register_core_data_routes
from dashboard.system_routes import register_routes as register_system_routes
from dashboard.alignment_routes import register_routes as register_alignment_routes
from dashboard.execution_routes import register_routes as register_execution_routes
from dashboard.report_routes import register_routes as register_report_routes
from dashboard.risk_routes import register_routes as register_risk_routes
from dashboard.authorization_routes import register_routes as register_authorization_routes
from dashboard.ops_routes import register_routes as register_ops_routes
from dashboard.tp_sl_routes import register_routes as register_tp_sl_routes
from dashboard.alerts_routes import register_routes as register_alerts_routes
from dashboard.signal_quality_routes import register_routes as register_signal_quality_routes
from dashboard.health_routes import register_routes as register_health_routes
from dashboard.decision_routes import register_routes as register_decision_routes
from dashboard.capital_routes import register_routes as register_capital_routes
from dashboard.monitoring_routes import register_routes as register_monitoring_routes
from dashboard.ops_data_routes import register_routes as register_ops_data_routes
from dashboard.adaptive_audit_routes import register_routes as register_adaptive_audit_routes
from dashboard.regime_arbiter_routes import register_routes as register_regime_arbiter_routes
from dashboard.static_routes import register_routes as register_static_routes
from dashboard.orbit_routes import register_routes as register_orbit_routes
from dashboard.copy_routes import register_routes as register_copy_routes
from dashboard.tradfi_routes import register_routes as register_tradfi_routes
from dashboard.spot_routes import register_routes as register_spot_routes
from dashboard.contract_routes import register_routes as register_contract_routes
from dashboard.contract_derivatives_routes import register_routes as register_contract_derivatives_routes
# r129 B1：全局趋势扫描（只读 /api/trend/scan）+ 开单验证（只读 /api/verification/*）
from dashboard.trend_scan_routes import register_routes as register_trend_scan_routes
from dashboard.verification_routes import register_routes as register_verification_routes
# Re-export public API for backward compatibility
from dashboard.dashboard_routes import (
    inject_dashboard_dependencies,
    get_dashboard_engine,
    start_alert_evaluator,
)

app = Flask(__name__)
# #210→#256: 看板进程身份必须带入口判据。此前这里是模块级的 proc_role 直写 configure，
# 而引擎在 orchestration/scheduler/_config_builder.py 里惰性 `from dashboard_api import ...`，
# 于是整窗引擎日志被改标成 dashboard（实盘 pid=64316：2933 行 dashboard / 0 行 engine），
# 上一轮「账本存在第二个写进程」的误判正是这条谎话喂出来的。
StructuredLogger.claim_process_identity("dashboard", "dashboard_api.py")
CORS(app, resources={r"/api/*": {"origins": ["http://localhost:8080", "http://127.0.0.1:8080", "http://192.168.1.100:8080"]}})

# Register extracted route modules
register_sandbox_routes(app)
register_portfolio_routes(app)
register_algo_orders_routes(app)
register_dashboard_routes(app)
register_risk_budget_routes(app)
register_rule_engine_routes(app)
register_ml_routes(app)
register_rl_routes(app)
register_param_opt_routes(app)
register_strategy_manager_routes(app)
register_learning_routes(app)
register_coordinator_routes(app)
register_loader_routes(app)
register_review_routes(app)
register_market_data_routes(app)
register_events_routes(app)
register_intervention_routes(app)
register_allocation_routes(app)
register_auth_routes(app)
register_core_data_routes(app)
register_system_routes(app)
register_alignment_routes(app)
register_execution_routes(app)
register_report_routes(app)
register_risk_routes(app)
# 台账#388/#389：授权窗口/待授权队列的运营者出入口（新模块，不再加长 risk_routes）
register_authorization_routes(app)
register_ops_routes(app)
register_tp_sl_routes(app)
register_alerts_routes(app)
register_signal_quality_routes(app)
register_health_routes(app)
register_decision_routes(app)
register_capital_routes(app)
register_monitoring_routes(app)
register_ops_data_routes(app)
register_adaptive_audit_routes(app)
register_regime_arbiter_routes(app)
register_static_routes(app)
# OKX 星球（Orbit）只读采集：/api/orbit/profile、/api/orbit/feed
register_orbit_routes(app)
# OKX 跟单只读体检：/api/copy/leaders、/api/copy/leader、/api/copy/my
register_copy_routes(app)
# OKX TradFi 品种同步（只读）：/api/tradfi/summary、/instruments、/quotes、/positions、/sync
register_tradfi_routes(app)
# OKX 现货模块同步（只读）：/api/spot/summary、/instruments、/quotes、/balances、/sync
register_spot_routes(app)
# OKX 永续/交割合约同步（只读）：/api/contracts/summary、/instruments、/quotes、/positions、/sync
register_contract_routes(app)
# OKX 合约衍生指标（只读）：/api/contracts/derivatives、/open-interest
register_contract_derivatives_routes(app)
# r129 B1/1a：全局趋势扫描快照（只读）：/api/trend/scan
register_trend_scan_routes(app)
# r129 B1/1b：开单验证（只读）：/api/verification/trace/<id>、/recent、/summary
register_verification_routes(app)

# ============================================================
# 生产级安全头（CSP, X-Content-Type-Options, X-Frame-Options 等）
# ============================================================
@app.after_request
def add_security_headers(response):
    """为所有响应添加生产级安全头"""
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    # CSP: 内部仪表盘，允许内联脚本
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://fonts.googleapis.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https://trae-api-cn.mchost.guru; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    # 缓存控制：API 响应不缓存
    if request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, private'
        response.headers['Pragma'] = 'no-cache'
    return response


# ============================================================
# 统一错误码常量
# ============================================================
class ErrorCode:
    SUCCESS = 0
    BAD_REQUEST = 400
    UNAUTHORIZED = 401
    FORBIDDEN = 403
    NOT_FOUND = 404
    RATE_LIMITED = 429
    SERVER_ERROR = 500
    SERVICE_UNAVAILABLE = 503
    # 业务错误码
    SOR_NOT_AVAILABLE = 1001
    INVALID_PARAMETER = 1002
    PRICE_UNAVAILABLE = 1003
    OKX_API_ERROR = 1004
    DATABASE_ERROR = 1005


def make_response(data=None, error=None, code=ErrorCode.SUCCESS, status=200):
    """构建统一响应格式"""
    resp = {"code": code, "success": code == ErrorCode.SUCCESS}
    if data is not None:
        resp["data"] = data
    if error is not None:
        resp["error"] = error
    return jsonify(resp), status


def make_error(error_msg, code=ErrorCode.SERVER_ERROR, status=500):
    """构建统一错误响应"""
    return make_response(error=error_msg, code=code, status=status)

# ============================================================
# 速率限制 / OKX缓存 / 熔断 / 共享会话 / 配置 / auth 组件
# 已全部迁移至 dashboard.context.DashboardContext（经 __getattr__ 委托访问）
# ============================================================

@app.before_request
def require_auth():
    """对 /api/ 路径请求进行认证（静态 Bearer Token 或手机登录会话 Token）+ 全局速率限制
    - 健康检查端点 / 和 /api/system_status 和 /api/health* 免认证
    - 手机验证码登录端点 /api/auth/send-code、/api/auth/login 免认证
    - 静态 DASHBOARD_TOKEN 或 AuthSessionManager 签发的会话 Token 二者任一即可
    """
    # 健康检查端点和首页免认证
    if request.path == '/' or request.path == '/api/system_status' or request.path.startswith('/api/health'):
        return None
    # SSE 实时推送：EventSource 无法携带 Authorization 头，token 通过 ?token= 查询参数传递，在路由内二次校验
    if request.path == '/api/dashboard/stream':
        return None
    # 登录相关端点免认证（发送验证码、验证码登录、账号密码登录）
    if request.path in ('/api/auth/send-code', '/api/auth/login', '/api/auth/password-login'):
        return None
    # 仅对 /api/ 路径要求认证
    if not request.path.startswith('/api/'):
        return None
    auth_header = request.headers.get('Authorization', '')
    if not auth_header.startswith('Bearer '):
        return jsonify({"error": "Missing or invalid Authorization header"}), 401
    provided_token = auth_header[7:]  # 去掉 "Bearer " 前缀

    # 优先匹配静态 DASHBOARD_TOKEN（兼容旧客户端 / .env 配置）
    token = _ctx.get_auth_token()
    if token and hmac.compare_digest(provided_token, token):
        return None
    # 其次匹配手机验证码登录签发的长期会话 Token
    if _ctx.session_manager.validate(provided_token):
        return None
    return jsonify({"error": "Invalid token"}), 401


def get_okx_headers(method, path, body=""):
    """生成OKX API请求头"""
    api_key = os.getenv("OKX_API_KEY", "")
    secret_key = os.getenv("OKX_SECRET_KEY", "")
    passphrase = os.getenv("OKX_PASSPHRASE", "")
    
    timestamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    message = f"{timestamp}{method}{path}{body}"
    signature = hmac.new(secret_key.encode(), message.encode(), hashlib.sha256).digest()
    sign = base64.b64encode(signature).decode()
    
    return {
        "OK-ACCESS-KEY": api_key,
        "OK-ACCESS-SIGN": sign,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": passphrase,
        "Content-Type": "application/json"
    }

def fetch_okx_account():
    """从OKX API获取账户信息（带5秒缓存，避免前端轮询触发429）"""
    cached = _ctx.get_cached_okx("account")
    if cached is not None:
        return cached
    # 全局熔断：代理/OKX 不可达时直接跳过，避免同步卡死
    if _ctx.okx_circuit_open():
        return None
    try:
        rest_url = _ctx.config.get("okx", {}).get("rest_url", "https://www.okx.com")
        path = "/api/v5/account/balance"
        headers = get_okx_headers("GET", path)
        response = _ctx.get_okx_session().get(f"{rest_url}{path}", headers=headers, timeout=_OKX_READ_TIMEOUT)
        if response is None or response.status_code != 200:
            logger.warning(f"OKX account unexpected status: status={getattr(response, 'status_code', None)}")
            _ctx.set_cached_okx_fail("account")
            _ctx.open_okx_circuit()
            return None
        data = response.json()
        if not isinstance(data, dict):
            logger.warning(f"OKX account returned non-dict: status={response.status_code}, text={str(response.text)[:200]!r}")
            _ctx.set_cached_okx_fail("account")
            _ctx.open_okx_circuit()
            return None
        if data.get("code") == "0":
            result = data["data"][0]
            _ctx.set_cached_okx("account", result)
            _ctx.mark_okx_answer("account")  # #377：权益/敞口的真实答复时刻
            return result
        logger.warning(f"OKX account API error: code={data.get('code')}, msg={data.get('msg')}")
        _ctx.set_cached_okx_fail("account")
    except Exception as e:
        logger.warning(f"Error fetching OKX account: {e}")
        _ctx.set_cached_okx_fail("account")
        _ctx.open_okx_circuit()
    return None

def fetch_okx_positions_checked():
    """从OKX API获取持仓（带5秒缓存），并保留「没读到」与「确实空仓」的区别（#371）。

    返回 None = 请求没成功（熔断跳过 / 非 200 / code!=0 / 异常）；
    返回 list（含空列表）= 交易所确实答复了。旧 `fetch_okx_positions` 把前者塌成 []，
    于是 `/api/positions` 的「0 持仓」永远无法当安全判据用。
    """
    cached = _ctx.get_cached_okx("positions")
    if cached is not None:
        return cached
    # 全局熔断：代理/OKX 不可达时直接跳过，避免同步卡死
    if _ctx.okx_circuit_open():
        return None
    try:
        rest_url = _ctx.config.get("okx", {}).get("rest_url", "https://www.okx.com")
        path = "/api/v5/account/positions"
        headers = get_okx_headers("GET", path)
        response = _ctx.get_okx_session().get(f"{rest_url}{path}", headers=headers, timeout=_OKX_READ_TIMEOUT)
        if response is None or response.status_code != 200:
            logger.warning(f"OKX positions unexpected status: status={getattr(response, 'status_code', None)}")
            _ctx.set_cached_okx_fail("positions")
            _ctx.open_okx_circuit()
            return None
        data = response.json()
        if not isinstance(data, dict):
            logger.warning(f"OKX positions returned non-dict: status={response.status_code}, text={str(response.text)[:200]!r}")
            _ctx.set_cached_okx_fail("positions")
            _ctx.open_okx_circuit()
            return None
        if data.get("code") == "0":
            result = data.get("data")
            if isinstance(result, list):
                _ctx.set_cached_okx("positions", result)
                _ctx.mark_okx_answer("positions")  # #377：盲区计时从这次真实答复起算
                return result
            logger.warning(f"OKX positions payload is not a list: type={type(result).__name__}")
            _ctx.set_cached_okx_fail("positions")
            return None
        logger.warning(f"OKX positions API error: code={data.get('code')}, msg={data.get('msg')}")
        _ctx.set_cached_okx_fail("positions")
    except Exception as e:
        logger.warning(f"Error fetching OKX positions: {e}")
        _ctx.set_cached_okx_fail("positions")
        _ctx.open_okx_circuit()
    return None


def fetch_okx_positions():
    """从OKX API获取持仓信息（带5秒缓存，避免前端轮询触发429）"""
    positions = fetch_okx_positions_checked()
    return [] if positions is None else positions


def okx_answer_age(key: str):
    """#377：交易所对 `key` 上次真实答复距今几秒；从没答过 ⇒ None（不是 0）。

    只读出口在 `state=error` 时靠它把「盲区多久」写进 body——#371 让出口能说「没读到」，
    这条让它能说「多久没读到」。缓存 TTL 与它无关：结果缓存过期不代表没答过。
    """
    ts = _ctx.get_okx_last_answer(key)
    return None if ts is None else max(0.0, time.time() - ts)


def circuit_remaining_sec() -> float:
    """#377：全局 OKX 熔断剩余秒数（0=未开）。慢读放大成的 60 s 盲区必须可数。"""
    return _ctx.okx_circuit_remaining()


def _make_okx_request(method, path, body=""):
    """通用 OKX GET 请求助手（行情等公开接口，带签名与代理）

    返回解析后的完整 JSON dict（含 code/data 字段），失败返回 None。
    供 dashboard_engine.get_market_overview 等行情回退逻辑使用。

    增加失败熔断：代理/OKX 不可达时，30 秒内同一路径直接返回 None，
    避免 SSE 每 3 秒循环对每个持仓币种重复发起会卡死 3~8 秒的同步请求，
    导致 dashboard 进程 CPU 100% 与线程堆积。
    """
    cache_key = f"okx_req:{method}:{path}"
    # 全局熔断：最近任一请求失败过，直接跳过所有行情请求（不再逐币种卡死）
    if _ctx.okx_circuit_open():
        return None
    # 失败熔断：最近 30 秒内该路径失败过，直接短路返回 None，不再重试
    with _ctx.okx_cache_lock:
        entry = _ctx.okx_cache.get(cache_key)
        if entry and entry[2] and (time.time() - entry[0] <= OKX_FAIL_CACHE_TTL):
            return None
    # 命中成功缓存直接返回
    cached = _ctx.get_cached_okx(cache_key)
    if cached is not None:
        return cached

    try:
        rest_url = _ctx.config.get("okx", {}).get("rest_url", "https://www.okx.com")
        headers = get_okx_headers(method, path, body)
        response = _ctx.get_okx_session().get(f"{rest_url}{path}", headers=headers, timeout=_OKX_READ_TIMEOUT)
        if response is None or response.status_code != 200:
            logger.warning(f"OKX request failed: {path} status={getattr(response, 'status_code', None)}")
            _ctx.set_cached_okx_fail(cache_key)
            _ctx.open_okx_circuit()
            return None
        data = response.json()
        if not isinstance(data, dict):
            logger.warning(f"OKX request non-dict: {path} status={response.status_code} text={str(response.text)[:200]!r}")
            _ctx.set_cached_okx_fail(cache_key)
            _ctx.open_okx_circuit()
            return None
        _ctx.set_cached_okx(cache_key, data)
        return data
    except Exception as e:
        logger.warning(f"OKX request error: {path} {e}")
        _ctx.set_cached_okx_fail(cache_key)
        _ctx.open_okx_circuit()
        return None


def calculate_used_margin():
    """从持仓数据准确计算已用保证金
    cross模式: 使用imr字段（初始保证金要求）
    isolated模式: 使用margin字段
    兜底: notionalUsd / lever
    """
    try:
        positions = fetch_okx_positions()
        total_margin = 0.0
        for pos in positions:
            pos_qty = float(pos.get("pos", 0) or 0)
            if pos_qty == 0:
                continue
            margin = pos.get("margin", "")
            imr = pos.get("imr", "")
            lever = float(pos.get("lever", 1) or 1)
            notional = float(pos.get("notionalUsd", 0) or 0)
            if margin and margin != "":
                m = float(margin)
            elif imr and imr != "":
                m = float(imr)
            elif lever > 0 and notional > 0:
                m = notional / lever
            else:
                m = 0.0
            total_margin += m
        return total_margin
    except Exception as e:
        logger.error(f"Error calculating used margin: {e}")
        return 0.0


def _compute_capital_utilization(conn):
    """计算资金利用率详情，供 batch API 和直接端点复用。
    返回字段：utilization_rate, used_margin, available_balance, total_equity,
             target_utilization, status, position_boost, idle_ratio
    """
    # 优先读取 AdaptiveController 持久化的状态文件
    state_path = "./data/capital_utilization_state.json"
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            return {
                "utilization_rate": float(state.get("utilization_rate", 0)),
                "used_margin": float(state.get("total_used", 0)),
                "available_balance": float(state.get("total_available", 0)),
                "total_equity": float(state.get("total_equity", 0)),
                "target_utilization": float(state.get("target_utilization", 0.85)),
                "status": state.get("status", "normal"),
                "position_boost": float(state.get("position_boost", 1.0)),
                "idle_ratio": max(0, 1 - float(state.get("utilization_rate", 0))),
                "by_strategy": state.get("by_strategy", {}),
                "timestamp": state.get("timestamp", datetime.now().isoformat()),
                # ── 企业级资金利用率引擎字段 ──
                "recommended_action": state.get("recommended_action", "none"),
                "capital_efficiency": float(state.get("capital_efficiency", 0.0) or 0),
                "capital_efficiency_valid": bool(state.get("capital_efficiency_valid", False)),
                "strategy_used_margin": float(state.get("strategy_used_margin", 0.0) or 0),
                "margin_reconciliation_delta": float(state.get("margin_reconciliation_delta", 0.0) or 0),
                "margin_reconciliation_ok": state.get("margin_reconciliation_ok"),
                "utilization_tier": state.get("utilization_tier"),
                "utilization_trend": float(state.get("utilization_trend", 0.0) or 0),
                "equity_mode": state.get("equity_mode", "normal"),
            }
        except Exception:
            pass

    # 回退：从 OKX 账户实时计算
    try:
        account_data = fetch_okx_account()
        total_equity = 0.0
        available_balance = 0.0
        used_margin = 0.0
        if account_data:
            for detail in account_data.get("details", []):
                if detail.get("ccy") == "USDT":
                    total_equity = float(detail.get("eq", 0))
                    available_balance = float(detail.get("availBal", 0))
                    used_margin = float(detail.get("frozenBal", 0))
        utilization = used_margin / total_equity if total_equity > 0 else 0
        cfg = _ctx.load_config()
        target = cfg.get("trading", {}).get("target_utilization", 0.85)
        # 状态分级
        if utilization < 0.5:
            status = "low"
        elif utilization < 0.75:
            status = "low"
        elif utilization <= 0.95:
            status = "normal"
        else:
            status = "high"
        return {
            "utilization_rate": utilization,
            "used_margin": used_margin,
            "available_balance": available_balance,
            "total_equity": total_equity,
            "target_utilization": target,
            "status": status,
            "position_boost": 1.0,
            "idle_ratio": max(0, 1 - utilization),
            "by_strategy": {},
            "timestamp": datetime.now().isoformat(),
            "recommended_action": "none",
            "capital_efficiency": 0.0,
            "capital_efficiency_valid": False,
            "strategy_used_margin": 0.0,
            "margin_reconciliation_delta": 0.0,
            "margin_reconciliation_ok": None,
            "utilization_tier": None,
            "utilization_trend": 0.0,
            "equity_mode": "normal",
        }
    except Exception as e:
        return {"error": str(e), "utilization_rate": 0, "used_margin": 0,
                "available_balance": 0, "total_equity": 0, "status": "unknown",
                "position_boost": 1.0, "target_utilization": 0.85, "idle_ratio": 1,
                "recommended_action": "none", "capital_efficiency": 0.0,
                "capital_efficiency_valid": False,
                "strategy_used_margin": 0.0, "margin_reconciliation_delta": 0.0,
                "margin_reconciliation_ok": None,
                "utilization_tier": None, "utilization_trend": 0.0, "equity_mode": "normal"}




def _invalidate_trading_caches():
    """手动平仓/干预后失效持仓、账户、批量查询缓存，确保前端立即刷新。

    平仓由 dashboard 进程直接调用 OKX API 完成，服务端持仓已变，但本进程内
    仍持有平仓前的旧数据缓存（/api/batch 5s、OKX 持仓 5s、DashboardEngine 3s），
    若不平掉会延迟数秒才反映到面板。这里统一失效三层缓存。
    """
    # 1) 失效 /api/batch 的 5 秒窗口缓存（缓存对象已迁至 dashboard.core_data_routes）
    try:
        from dashboard.core_data_routes import _batch_lock, _batch_cache
        with _batch_lock:
            _batch_cache["data"] = None
            _batch_cache["timestamp"] = 0
    except Exception:
        pass
    # 2) 失效 OKX 持仓/账户 5 秒缓存
    try:
        with _ctx.okx_cache_lock:
            _ctx.okx_cache.pop("positions", None)
            _ctx.okx_cache.pop("account", None)
    except Exception:
        pass
    # 3) 失效 DashboardEngine 3 秒缓存（position_distribution/account_snapshot 等）
    try:
        engine = get_dashboard_engine()
        with engine._cache_lock:
            engine._cache.clear()
    except Exception:
        pass




def _get_scheduler():
    """安全获取全局调度器实例"""
    try:
        from orchestration.scheduler import scheduler
        return scheduler
    except Exception:
        return None


def _get_scheduler_attr(attr_name: str):
    """安全获取全局调度器属性"""
    try:
        from orchestration.scheduler import scheduler
        if hasattr(scheduler, attr_name):
            return getattr(scheduler, attr_name)
        return None
    except Exception:
        return None


if __name__ == '__main__':
    # ── 单例互斥（P0-2 深化完善：杜绝多进程残留空转烧资源）──
    # 此前无互斥：重复启动的 dashboard 抢不到 8080 也不退出，持续轮询占用 CPU/内存
    # （实测曾出现 3 个 dashboard 同时运行、2 个空转）。启动前检测端口已被占用则退出。
    import socket as _socket_probe
    def _port_in_use(host: str, port: int) -> bool:
        _s = _socket_probe.socket(_socket_probe.AF_INET, _socket_probe.SOCK_STREAM)
        try:
            _s.settimeout(0.5)
            _s.bind((host, port))
            return False
        except OSError:
            return True
        finally:
            _s.close()
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("DASHBOARD_PORT", "8080") or "8080")
    if _port_in_use(host, port):
        logger.warning(f"Port {port} already in use by another dashboard process. "
                       "Exiting to enforce single-instance (prevent orphan process burn).")
        sys.exit(0)
    # SO_REUSEADDR 不需要在这里做：Werkzeug BaseWSGIServer.allow_reuse_address=True
    # 已由服务端设置。此处曾把 socket.socket 全局替换为工厂函数，后果（2026-12-04 实证）：
    # asyncio proactor 事件循环的 isinstance(conn, socket.socket) 抛 TypeError，评估线程
    # 里的 asyncio.run(send_alert) 在真正需要投递（webhook 已配置）时永久挂起——回执不写、
    # 告警不外发、60s 评估循环停摆（18:49:31 之后零评估）。全局 monkeypatch 已删除。

    # 初始化配置
    _ctx.load_config()
    # 启动告警自动评估后台线程（P0-1）
    try:
        start_alert_evaluator(interval=60)
    except Exception as e:
        logger.error(f"启动告警自动评估失败: {e}")
    logger.info(f"Starting Dashboard API on http://{host}:{port}")
    app.run(host=host, port=port, debug=False, threaded=True)


