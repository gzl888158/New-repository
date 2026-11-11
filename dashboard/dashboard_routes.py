"""
Dashboard engine routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: dashboard engine singleton, health checks, account snapshots, SSE streaming.
"""
import threading
import time
import json
import hmac
import os
from datetime import datetime
from flask import jsonify, request, Response, stream_with_context
from loguru import logger


def _get_scheduler_attr(attr_name: str):
    """安全获取全局调度器属性（从 dashboard_api 导入）"""
    try:
        from dashboard_api import _get_scheduler_attr as _orig_get_scheduler_attr
        return _orig_get_scheduler_attr(attr_name)
    except Exception:
        return None


def make_error(error_msg, code=500, status=500):
    """构建错误响应（从 dashboard_api 导入）"""
    try:
        from dashboard_api import make_error as _orig_make_error
        return _orig_make_error(error_msg, code, status)
    except Exception:
        return jsonify({"error": str(error_msg)}), status


def _diff_dashboard_snapshot(prev, cur):
    """计算快照增量：返回 cur 相对 prev 发生变化的顶层字段。

    prev 为 None（首帧）时返回全量副本；缓存命中时同一对象引用会被
    判为未变化（缓存 TTL 内数据本就不变），避免无意义的序列化开销。
    """
    if not prev:
        return dict(cur)
    return {key: value for key, value in cur.items() if prev.get(key) != value}


def get_auth_token():
    """获取认证令牌（从 dashboard_api 导入）"""
    try:
        from dashboard_api import get_auth_token as _orig_get_auth_token
        return _orig_get_auth_token()
    except Exception:
        return None


def _get_session_manager():
    """获取会话管理器（从 dashboard_api 导入）"""
    try:
        from dashboard_api import session_manager
        return session_manager
    except Exception:
        return None


# Dashboard engine singleton
_dashboard_engine = None
_dashboard_engine_lock = threading.Lock()


def get_dashboard_engine():
    """获取或创建 DashboardEngine 单例"""
    global _dashboard_engine
    if _dashboard_engine is None:
        with _dashboard_engine_lock:
            if _dashboard_engine is None:
                from dashboard.engine import DashboardEngine
                from dashboard_api import config
                _dashboard_engine = DashboardEngine(config)
                logger.info("DashboardEngine singleton created")
    return _dashboard_engine


# ============================================================
# P0-1 告警自动评估后台线程
# ============================================================
_alert_evaluator_thread = None
_alert_evaluator_stop_event = threading.Event()


def _build_alert_notifier():
    """构建告警通知器（AlertManager，Webhook/Telegram）。

    从已验证的配置加载（解析 ${ENV} 占位符），构建失败或通知未启用时返回 None，
    使告警自动评估仍可运行（仅跳过通知渠道，静默降级）。
    """
    try:
        from configs.settings import load_config as load_validated_config
        cfg = load_validated_config()
    except Exception as e:
        logger.warning(f"告警通知渠道配置加载失败（跳过通知）: {e}")
        return None

    if not cfg.get("notifications", {}).get("enabled", False):
        return None

    try:
        from monitoring.alert_manager import AlertManager
        return AlertManager(cfg)
    except Exception as e:
        logger.warning(f"告警通知管理器构建失败（跳过通知）: {e}")
        return None


def start_alert_evaluator(interval: int = 60):
    """启动告警自动评估后台线程（幂等，daemon）

    后台循环采集核心指标 → AlertRegistry.evaluate() → 记录最近触发结果，
    供 /api/alerts/v2/latest 与 SSE 读取；同时将触发告警推送到 Webhook/Telegram。
    """
    global _alert_evaluator_thread
    if _alert_evaluator_thread is not None and _alert_evaluator_thread.is_alive():
        return _alert_evaluator_thread

    from eval.alert_evaluator import run_alert_evaluator

    _alert_evaluator_stop_event.clear()
    engine = get_dashboard_engine()
    notifier = _build_alert_notifier()
    _alert_evaluator_thread = threading.Thread(
        target=run_alert_evaluator,
        args=(engine, interval, _alert_evaluator_stop_event, notifier),
        daemon=True,
        name="alert-auto-evaluator",
    )
    _alert_evaluator_thread.start()
    logger.info(f"告警自动评估后台线程已启动（周期 {interval}s，通知渠道 {'已接入' if notifier else '未接入'}）")
    return _alert_evaluator_thread


def inject_dashboard_dependencies(
    okx_client=None,
    capital_manager=None,
    state_manager=None,
    account_manager=None,
    strategy_manager=None,
    agi_orchestrator=None,
):
    """注入交易引擎依赖到 DashboardEngine

    由主交易进程调用，将实时数据源注入仪表板引擎。
    用法（在 trading scheduler 初始化后）:
        from dashboard_api import inject_dashboard_dependencies
        inject_dashboard_dependencies(
            okx_client=trading_client,
            capital_manager=capital_mgr,
            state_manager=state_mgr,
        )
    """
    engine = get_dashboard_engine()
    engine.set_dependencies(
        okx_client=okx_client,
        capital_manager=capital_manager,
        state_manager=state_manager,
        account_manager=account_manager,
        strategy_manager=strategy_manager,
        agi_orchestrator=agi_orchestrator,
    )
    logger.info("DashboardEngine dependencies injected from trading process")


def register_routes(app):
    """Register dashboard engine routes"""

    # 单例、告警评估线程与依赖注入函数统一使用模块级定义（下方不再重复定义，
    # 否则 register_routes 内会遮蔽模块级同名函数，导致 DashboardEngine 双实例、
    # 主进程注入的依赖无法到达路由使用的那个实例）。
    @app.route('/api/alerts/v2/latest', methods=['GET'])
    def alerts_v2_latest():
        """最近一次告警自动评估结果（P0-1）"""
        try:
            from eval.alert_evaluator import get_latest_triggered
            return jsonify(get_latest_triggered())
        except Exception as e:
            logger.error(f"Error getting latest alerts: {e}")
            return jsonify({
                "triggered_alerts": [],
                "count": 0,
                "evaluate_time": None,
                "auto": True,
            })


    @app.route('/api/dashboard/health', methods=['GET'])
    def dashboard_health():
        """仪表板健康检查"""
        return jsonify({
            "status": "ok",
            "engine": "DashboardEngine v2.1",
            "timestamp": datetime.now().isoformat(),
        })


    @app.route('/api/dashboard/account', methods=['GET'])
    def dashboard_account():
        """视图一：账户全景快照 — 权益、可用资金、浮盈浮亏"""
        try:
            engine = get_dashboard_engine()
            snapshot = engine.get_account_snapshot(force_refresh=True)
            return jsonify(engine._snapshot_to_dict(snapshot))
        except Exception as e:
            logger.error(f"Dashboard account API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/equity_curve', methods=['GET'])
    def dashboard_equity_curve():
        """视图二：权益曲线 — 历史权益、回撤、浮盈浮亏走势"""
        try:
            days = request.args.get('days', 30, type=int)
            engine = get_dashboard_engine()
            result = engine.get_equity_curve(days=days, force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard equity curve API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/strategies', methods=['GET'])
    def dashboard_strategies():
        """视图三：策略对比 — 收益、回撤、胜率、磨损率"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_strategy_comparison(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard strategies API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/positions', methods=['GET'])
    def dashboard_positions():
        """视图四：持仓分布 — 按币种/方向/杠杆/风险多维分布"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_position_distribution(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard positions API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/risk', methods=['GET'])
    def dashboard_risk():
        """视图五：风险水位 — 综合风险评估仪表盘（VaR、回撤、集中度、清算风险）"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_risk_dashboard(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard risk API error: {e}")
            return make_error(str(e))


    # ═══════════════════════════════════════════════════════════════
    # V3.0 新增 API 路由
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/dashboard/historical', methods=['GET'])
    def dashboard_historical():
        """历史表现 — 多周期统计（Sharpe/Sortino/Calmar）"""
        try:
            days = request.args.get('days', 30, type=int)
            engine = get_dashboard_engine()
            result = engine.get_historical_performance(days=days, force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard historical API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/capital_efficiency', methods=['GET'])
    def dashboard_capital_efficiency():
        """资金效率 — 三级池使用率、闲置资金检测"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_capital_efficiency(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard capital efficiency API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/alerts', methods=['GET'])
    def dashboard_alerts():
        """活跃告警 — 7类告警自动检测"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_active_alerts(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard alerts API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/funding', methods=['GET'])
    def dashboard_funding():
        """资金费率趋势 — 日/周费用预测"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_funding_trend(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard funding API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/orderbook', methods=['GET'])
    def dashboard_orderbook():
        """订单簿深度 — 流动性评分、买卖比"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_orderbook_summary(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard orderbook API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/heatmap', methods=['GET'])
    def dashboard_heatmap():
        """策略热力图 — 按策略聚合表现"""
        try:
            days = request.args.get('days', 30, type=int)
            engine = get_dashboard_engine()
            result = engine.get_strategy_heatmap(days=days, force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard heatmap API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/market', methods=['GET'])
    def dashboard_market():
        """市场概览 — BTC/ETH价格、市场状态"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_market_overview(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard market API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/grid_adaptive', methods=['GET'])
    def dashboard_grid_adaptive():
        """Grid 自适应资金利用率 — 逐币种乘数/置信度/绩效"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_grid_adaptive_utilization(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard grid adaptive API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/enterprise_sync', methods=['GET'])
    def dashboard_enterprise_sync():
        """企业级同步健康状态 — 通道健康/间隙/过期/恢复"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_enterprise_sync(force_refresh=True)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard enterprise sync API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/full', methods=['GET'])
    def dashboard_full():
        """一站式获取仪表板全量数据（四视图 + 风险水位）"""
        try:
            engine = get_dashboard_engine()
            result = engine.get_dashboard_full()
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard full API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/pnl_projection', methods=['GET'])
    def dashboard_pnl_projection():
        """AGI 前瞻推算与四维归因面板（V5.0 新增）

        返回最近一次推算的三场景（base/bear/bull）、per_strategy 摘要、
        regime 条件化校正因子、准确度历史与最近 20 个偏差比。
        """
        try:
            engine = get_dashboard_engine()
            result = engine.get_pnl_projection_panel()
            return jsonify(result)
        except Exception as e:
            logger.error(f"Dashboard pnl_projection API error: {e}")
            return make_error(str(e))


    @app.route('/api/dashboard/stream', methods=['GET'])
    def dashboard_stream():
        """SSE 实时数据推送：首帧全量快照，后续仅推发生变化的顶层字段（企业级实时推送）

        - EventSource 无法携带 Authorization 头，token 通过 ?token= 查询参数传递
        - 周期通过 ?interval= 指定（2~30 秒，默认 3 秒）
        - 数据源复用 DashboardEngine 内置缓存（CACHE_TTL=3s），不会放大 OKX API 压力
        - 负载格式：{"full": <bool>, "data": {顶层字段...}}，前端按字段合并
        """
        token = request.args.get('token', '')
        expected = get_auth_token() or ''
        # 双通道认证（与 require_auth 同模式）：静态 DASHBOARD_TOKEN 或会话 Token 任一即可
        static_ok = bool(expected) and hmac.compare_digest(token, expected)
        session_mgr = _get_session_manager()
        session_ok = bool(token) and session_mgr and session_mgr.validate(token)
        if not (static_ok or session_ok):
            return jsonify({"error": "Invalid or missing token"}), 401

        try:
            interval = int(request.args.get('interval', 3))
        except (TypeError, ValueError):
            interval = 3
        interval = max(2, min(interval, 30))

        def generate():
            engine = None
            last_snapshot = None
            first_frame = True
            while True:
                try:
                    if engine is None:
                        engine = get_dashboard_engine()
                    data = engine.get_dashboard_full() if engine else {}
                    changed = _diff_dashboard_snapshot(last_snapshot, data)
                    if changed:
                        payload = json.dumps(
                            {"full": first_frame, "data": changed},
                            ensure_ascii=False, default=str,
                        )
                        yield f"event: dashboard\ndata: {payload}\n\n"
                    last_snapshot = data
                    first_frame = False
                except Exception as e:
                    logger.error(f"Dashboard SSE stream error: {e}")
                    err = json.dumps({"error": str(e)}, ensure_ascii=False)
                    yield f"event: error\ndata: {err}\n\n"
                time.sleep(interval)

        return Response(
            stream_with_context(generate()),
            mimetype='text/event-stream',
            headers={
                'Cache-Control': 'no-cache',
                'X-Accel-Buffering': 'no',
                'Connection': 'keep-alive',
            }
        )


