"""
Algorithm orders execution system routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: smart order routing, algorithm execution, quality monitoring, SOR history/performance.
"""
import threading
import time
from flask import jsonify, request
from loguru import logger
import numpy as np


def _get_scheduler_attr(attr_name: str):
    """安全获取全局调度器属性（从 dashboard_api 导入）"""
    try:
        from dashboard_api import _get_scheduler_attr as _orig_get_scheduler_attr
        return _orig_get_scheduler_attr(attr_name)
    except Exception:
        return None


def _get_execution_monitor():
    """获取执行监控器数据（优先实时对象，回退到文件桥接）"""
    try:
        engine = _get_scheduler_attr("algo_execution_engine")
        if engine:
            return engine.get_execution_monitor()
    except Exception:
        pass
    return None


def _read_monitor_file():
    """从文件读取监控状态桥接数据"""
    import json
    import os
    try:
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "algo_orders", "algo_monitor.json")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


# ============================================================
# SOR 路由历史记录（内存存储，最多保留20条）
# ============================================================
_sor_history = []
_sor_history_lock = threading.Lock()
SOR_HISTORY_MAX = 20


def _save_sor_history(record: dict):
    """保存路由模拟记录到内存历史"""
    with _sor_history_lock:
        _sor_history.insert(0, record)
        if len(_sor_history) > SOR_HISTORY_MAX:
            _sor_history.pop()


def register_routes(app):
    """Register algorithm orders execution system routes"""

    # ============================================================
    # 算法订单执行系统 API — 智能路由/算法执行/质量监控
    # ============================================================

    @app.route('/api/algo_orders/router/stats', methods=['GET'])
    def get_algo_router_stats():
        """获取智能订单路由器统计"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available", "enabled": False}), 503
            return jsonify({
                "enabled": True,
                "max_slices": router._max_slices,
                "split_threshold": router._split_threshold_notional,
                "venue_count": len(router._venues),
                "venues": {
                    vid: {"type": v.venue_type.value, "name": v.name}
                    for vid, v in router._venues.items()
                },
                "route_stats": dict(router._route_stats),
                "anti_gaming": router._anti_gaming,
            })
        except Exception as e:
            logger.error(f"Error getting algo router stats: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/engine/status', methods=['GET'])
    def get_algo_engine_status():
        """获取算法执行引擎状态"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if not engine:
                return jsonify({"error": "AlgoExecutionEngine not available", "enabled": False}), 503
            return jsonify({
                "enabled": engine._enabled,
                "max_concurrent": engine._max_concurrent_algos,
                "active_orders": len(engine._active_orders),
                "registered_executors": [t.value for t in engine._executors.keys()],
                "order_statuses": {
                    oid: {"status": s.value, "algo_type": engine._active_orders.get(oid, {}).algo_type.value if hasattr(engine._active_orders.get(oid, {}), 'algo_type') else "unknown"}
                    for oid, s in engine._order_statuses.items()
                } if engine._order_statuses else {},
                "total_completed": len([r for r in engine._order_results.values() if r.status.value == "completed"]),
                "total_failed": len([r for r in engine._order_results.values() if r.status.value == "failed"]),
            })
        except Exception as e:
            logger.error(f"Error getting algo engine status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/engine/active', methods=['GET'])
    def get_algo_active_orders():
        """获取活跃算法订单列表"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if not engine:
                return jsonify({"error": "AlgoExecutionEngine not available"}), 503
        
            active = []
            for oid, config in engine._active_orders.items():
                state = engine._order_states.get(oid)
                status = engine._order_statuses.get(oid)
                result = engine._order_results.get(oid)
                active.append({
                    "order_id": oid,
                    "symbol": config.symbol,
                    "algo_type": config.algo_type.value,
                    "side": config.side,
                    "total_quantity": config.total_quantity,
                    "state": state.value if state else "unknown",
                    "status": status.value if status else "unknown",
                    "filled_quantity": result.filled_quantity if result else 0,
                    "fill_rate": result.fill_rate if result else 0,
                    "avg_price": result.avg_execution_price if result else 0,
                    "slices_completed": len([s for s in engine._order_slices.get(oid, []) if s.status == "filled"]),
                })
            return jsonify({
                "count": len(active),
                "active_orders": active,
            })
        except Exception as e:
            logger.error(f"Error getting active algo orders: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/engine/order/<order_id>', methods=['GET'])
    def get_algo_order_detail(order_id):
        """获取算法订单详情"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if not engine:
                return jsonify({"error": "AlgoExecutionEngine not available"}), 503
        
            config = engine._active_orders.get(order_id)
            if not config:
                # 尝试从已完成结果中查找
                result = engine._order_results.get(order_id)
                if result:
                    return jsonify({
                        "order_id": order_id,
                        "status": result.status.value,
                        "filled_quantity": result.filled_quantity,
                        "fill_rate": result.fill_rate,
                        "avg_price": result.avg_execution_price,
                        "arrival_slippage_bps": result.arrival_slippage_bps,
                        "duration_seconds": result.duration_seconds,
                        "completed": True,
                    })
                return jsonify({"error": "Order not found"}), 404
        
            state = engine._order_states.get(order_id)
            status = engine._order_statuses.get(order_id)
            result = engine._order_results.get(order_id)
            slices = engine._order_slices.get(order_id, [])
        
            return jsonify({
                "order_id": order_id,
                "symbol": config.symbol,
                "algo_type": config.algo_type.value,
                "side": config.side,
                "total_quantity": config.total_quantity,
                "duration_seconds": config.duration_seconds,
                "num_slices": config.num_slices,
                "state": state.value if state else "unknown",
                "status": status.value if status else "unknown",
                "result": {
                    "filled_quantity": result.filled_quantity if result else 0,
                    "fill_rate": result.fill_rate if result else 0,
                    "avg_price": result.avg_execution_price if result else 0,
                    "arrival_slippage_bps": result.arrival_slippage_bps if result else 0,
                },
                "slices": [{
                    "slice_id": s.slice_id,
                    "sequence": s.sequence,
                    "quantity": s.quantity,
                    "filled_quantity": s.filled_quantity,
                    "avg_price": s.avg_fill_price,
                    "status": s.status,
                    "slippage_bps": s.slippage_bps,
                } for s in slices],
                "completed": False,
            })
        except Exception as e:
            logger.error(f"Error getting algo order detail: {e}")
            return jsonify({"error": str(e)}), 500




    @app.route('/api/algo_orders/monitor/status', methods=['GET'])
    def get_execution_monitor_status():
        """获取执行监控器实时状态"""
        try:
            # 尝试实时对象
            engine = _get_scheduler_attr("algo_execution_engine")
            if engine:
                monitor = engine.get_execution_monitor()
                if monitor and monitor._enabled:
                    return jsonify(monitor.get_status())

            # 回退到文件桥接
            data = _read_monitor_file()
            if data and data.get("status", {}).get("enabled"):
                return jsonify(data["status"])

            return jsonify({"enabled": False, "active_orders": 0, "message": "No data available"})
        except Exception as e:
            logger.error(f"Error getting execution monitor status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/monitor/timeline/<order_id>', methods=['GET'])
    def get_execution_monitor_timeline(order_id):
        """获取指定算法订单的实时执行时间线"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if engine:
                monitor = engine.get_execution_monitor()
                if monitor and monitor._enabled:
                    timeline = monitor.get_order_timeline(order_id)
                    if timeline:
                        return jsonify(timeline)

            return jsonify({"error": "Order not found in monitor", "order_id": order_id}), 404
        except Exception as e:
            logger.error(f"Error getting execution timeline: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/monitor/cost_savings', methods=['GET'])
    def get_execution_cost_savings():
        """获取算法执行成本节省汇总"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if engine:
                monitor = engine.get_execution_monitor()
                if monitor and monitor._enabled:
                    return jsonify(monitor.get_cost_savings())

            data = _read_monitor_file()
            if data and data.get("status", {}).get("cost_savings"):
                return jsonify(data["status"]["cost_savings"])

            return jsonify({
                "total_notional": 0, "savings": {"total_usd": 0, "total_bps": 0},
                "message": "No data available"
            })
        except Exception as e:
            logger.error(f"Error getting execution cost savings: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/monitor/alerts', methods=['GET'])
    def get_execution_monitor_alerts():
        """获取执行监控告警"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if engine:
                monitor = engine.get_execution_monitor()
                if monitor and monitor._enabled:
                    min_severity = request.args.get('severity', 'warning')
                    alerts = monitor.get_alerts(min_severity)
                    return jsonify({"count": len(alerts), "alerts": alerts})

            return jsonify({"count": 0, "alerts": []})
        except Exception as e:
            logger.error(f"Error getting execution monitor alerts: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/monitor/events', methods=['GET'])
    def get_execution_monitor_events():
        """获取最近执行事件"""
        try:
            engine = _get_scheduler_attr("algo_execution_engine")
            if engine:
                monitor = engine.get_execution_monitor()
                if monitor and monitor._enabled:
                    limit = int(request.args.get('limit', 20))
                    return jsonify(monitor.get_recent_events(limit))

            data = _read_monitor_file()
            if data and data.get("status", {}).get("recent_events"):
                return jsonify(data["status"]["recent_events"])

            return jsonify([])
        except Exception as e:
            logger.error(f"Error getting execution monitor events: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/quality/report', methods=['GET'])
    def get_execution_quality_report():
        """获取执行质量报告"""
        try:
            monitor = _get_scheduler_attr("execution_quality_monitor")
            if not monitor:
                return jsonify({"error": "ExecutionQualityMonitor not available"}), 503
        
            period = request.args.get('period', 'daily')
            report = monitor.generate_report(period)
            return jsonify(report.to_dict() if hasattr(report, 'to_dict') else {
                "report_id": report.report_id,
                "period": report.period,
                "summary": {
                    "total_orders": report.summary.total_orders if report.summary else 0,
                    "filled_orders": report.summary.filled_orders if report.summary else 0,
                    "fill_rate_avg": report.summary.fill_rate_avg if report.summary else 0,
                    "avg_arrival_slippage_bps": report.summary.avg_arrival_slippage_bps if report.summary else 0,
                    "avg_vwap_slippage_bps": report.summary.avg_vwap_slippage_bps if report.summary else 0,
                    "avg_implementation_shortfall_bps": report.summary.avg_implementation_shortfall_bps if report.summary else 0,
                    "avg_total_cost_bps": report.summary.avg_total_cost_bps if report.summary else 0,
                    "quality_grade": report.summary.quality_grade.value if report.summary else "unknown",
                    "quality_score": report.summary.quality_score if report.summary else 0,
                },
                "recommendations": report.recommendations,
                "start_time": report.start_time,
                "end_time": report.end_time,
            })
        except Exception as e:
            logger.error(f"Error getting execution quality report: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/quality/summary', methods=['GET'])
    def get_execution_quality_summary():
        """获取执行质量摘要"""
        try:
            monitor = _get_scheduler_attr("execution_quality_monitor")
            if not monitor:
                return jsonify({"error": "ExecutionQualityMonitor not available"}), 503
        
            metrics = monitor.compute_quality_metrics()
            return jsonify({
                "enabled": monitor._enabled,
                "rolling_window": monitor._rolling_window,
                "arrival_slippage": {
                    "avg_bps": metrics.avg_arrival_slippage_bps,
                    "median_bps": metrics.arrival_slippage_p50,
                    "p75_bps": metrics.arrival_slippage_p75,
                    "p90_bps": metrics.arrival_slippage_p90,
                    "p95_bps": metrics.arrival_slippage_p95,
                },
                "vwap_slippage": {
                    "avg_bps": metrics.avg_vwap_slippage_bps,
                },
                "fill_rate": {
                    "avg": metrics.fill_rate_avg,
                },
                "costs": {
                    "avg_total_cost_bps": metrics.avg_total_cost_bps,
                },
                "quality_grade": metrics.quality_grade.value,
                "quality_score": metrics.quality_score,
                "total_orders_tracked": metrics.total_orders,
                "filled_orders": metrics.filled_orders,
            })
        except Exception as e:
            logger.error(f"Error getting execution quality summary: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/quality/symbol/<symbol>', methods=['GET'])
    def get_execution_quality_by_symbol(symbol):
        """获取按标的的执行质量统计"""
        try:
            monitor = _get_scheduler_attr("execution_quality_monitor")
            if not monitor:
                return jsonify({"error": "ExecutionQualityMonitor not available"}), 503
        
            sym_stat = monitor._symbol_stats.get(symbol, {})
            if not sym_stat:
                return jsonify({"symbol": symbol, "trades": 0, "message": "No data for this symbol"})
        
            arrival_slips = list(sym_stat["arrival_slips"])
            vwap_slips = list(sym_stat["vwap_slips"])
        
            return jsonify({
                "symbol": symbol,
                "trade_count": sym_stat["count"],
                "total_volume": sym_stat["volume"],
                "arrival_slippage": {
                    "avg_bps": round(np.mean(arrival_slips), 2) if arrival_slips else 0,
                    "median_bps": round(np.median(arrival_slips), 2) if arrival_slips else 0,
                    "p75_bps": round(np.percentile(arrival_slips, 75), 2) if len(arrival_slips) > 1 else 0,
                },
                "vwap_slippage": {
                    "avg_bps": round(np.mean(vwap_slips), 2) if vwap_slips else 0,
                    "median_bps": round(np.median(vwap_slips), 2) if vwap_slips else 0,
                },
            })
        except Exception as e:
            logger.error(f"Error getting execution quality by symbol: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/quality/enhanced', methods=['GET'])
    def get_execution_quality_enhanced():
        """获取增强版执行质量报告（行业对标）

        对标行业最佳实践的完整报告：
          - 实现缺口分解 (Implementation Shortfall)
          - Almgren-Chriss 市场冲击分解（永久 vs 临时）
          - 区间 VWAP 基准（Interval VWAP）
          - 参与率分析（Participation Rate）
          - 交易后价格回归（Post-trade Drift）
          - 实现价差分析（Realized Spread）
        """
        try:
            monitor = _get_scheduler_attr("execution_quality_monitor")
            if not monitor:
                return jsonify({"error": "ExecutionQualityMonitor not available"}), 503

            period = request.args.get('period', 'daily')
            symbol = request.args.get('symbol')

            if hasattr(monitor, 'generate_enhanced_report'):
                report = monitor.generate_enhanced_report(period=period, symbol=symbol)
                return jsonify(report)
            else:
                # Fallback to basic report
                report = monitor.generate_report(period) if hasattr(monitor, 'generate_report') else monitor.get_status()
                return jsonify({"note": "Enhanced report not available, using basic", "report": report.to_dict() if hasattr(report, 'to_dict') else report})
        except Exception as e:
            logger.error(f"Error getting enhanced quality report: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/quality/market_impact', methods=['GET'])
    def get_market_impact_analysis():
        """获取市场冲击分解分析"""
        try:
            monitor = _get_scheduler_attr("execution_quality_monitor")
            if not monitor:
                return jsonify({"error": "ExecutionQualityMonitor not available"}), 503

            symbol = request.args.get('symbol')
            if hasattr(monitor, 'get_market_impact_summary'):
                return jsonify(monitor.get_market_impact_summary(symbol))
            return jsonify({"error": "Enhanced metrics not available"}), 500
        except Exception as e:
            logger.error(f"Error getting market impact analysis: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/quality/post_trade', methods=['GET'])
    def get_post_trade_analysis():
        """获取交易后价格回归分析"""
        try:
            monitor = _get_scheduler_attr("execution_quality_monitor")
            if not monitor:
                return jsonify({"error": "ExecutionQualityMonitor not available"}), 503

            symbol = request.args.get('symbol')
            if hasattr(monitor, 'get_post_trade_analysis'):
                return jsonify(monitor.get_post_trade_analysis(symbol))
            return jsonify({"error": "Enhanced metrics not available"}), 500
        except Exception as e:
            logger.error(f"Error getting post-trade analysis: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/route', methods=['POST'])
    def route_order_via_sor():
        """通过智能路由器模拟/测试订单路由"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available"}), 503
        
            data = request.get_json() or {}
            symbol = data.get("symbol", "BTC-USDT-SWAP")
            side = data.get("side", "buy")
            quantity = data.get("quantity", 0.01)
            price = data.get("price", 0)
            urgency = data.get("urgency", "normal")
        
            # 获取当前价格
            if not price:
                okx_client = _get_scheduler_attr("okx_client")
                if okx_client:
                    try:
                        import concurrent.futures
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                            future = executor.submit(okx_client.get_ticker, symbol)
                            ticker = future.result(timeout=5)
                        if ticker:
                            price = float(ticker.get("last", 0))
                    except Exception:
                        price = 0
        
            if not price:
                return jsonify({"error": "Could not determine price"}), 400
        
            from execution.algo_orders.smart_order_router import OrderUrgency
            try:
                urgency_enum = OrderUrgency(urgency)
            except ValueError:
                urgency_enum = OrderUrgency.NORMAL
        
            order_id = f"sor_test_{int(time.time())}"
            _t0 = time.time()
            decision = router.route(order_id, symbol, side, quantity, price, urgency_enum)
            route_latency_ms = round((time.time() - _t0) * 1000, 1)

            response = {
                "order_id": decision.order_id,
                "symbol": decision.symbol,
                "recommended_venue": decision.recommended_venue.value,
                "total_notional": decision.total_notional,
                "urgency": decision.urgency.value,
                "splitting_plan": {
                    "total_slices": decision.splitting_plan.total_slices,
                    "slices": [{
                        "venue_type": s.venue.venue_type.value if getattr(s, 'venue', None) else decision.recommended_venue.value,
                        "quantity": s.quantity,
                        "pct": round(s.quantity / max(decision.total_quantity, 1e-10) * 100, 1),
                    } for s in (decision.splitting_plan.slices if hasattr(decision.splitting_plan, 'slices') else [])],
                    "execution_time_estimate": decision.splitting_plan.execution_time_estimate,
                },
                "estimated_cost": decision.estimated_cost,
                "market_impact_estimate": decision.market_impact_estimate,
                "decision_score": decision.decision_score,
                "reasoning": decision.reasoning,
                "route_latency_ms": route_latency_ms,
                "alternative_venues": [{
                    "type": v.venue_type.value,
                    "score": round(v.score, 3),
                    "cost": v.cost_estimate,
                } for v in decision.alternative_venues],
            }
            # 保存到历史记录
            _save_sor_history(dict(response))
            return jsonify(response)
        except Exception as e:
            logger.error(f"Error routing order via SOR: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/algo_orders/route_v2', methods=['POST'])
    def route_order_via_sor_v2():
        """通过智能路由器v2增强版模拟/测试订单路由（含订单簿感知+最优拆分）"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available", "success": False}), 503

            data = request.get_json() or {}
            symbol = str(data.get("symbol", "BTC-USDT-SWAP")).strip()
            side = str(data.get("side", "buy")).strip().lower()
            quantity = float(data.get("quantity", 0.01))
            price = float(data.get("price", 0))
            urgency = str(data.get("urgency", "normal")).strip().lower()
            use_enhanced = bool(data.get("use_enhanced", True))
            daily_volume = data.get("daily_volume", None)

            # ── 生产级：参数校验 ──
            if side not in ("buy", "sell"):
                return jsonify({"error": "side must be 'buy' or 'sell'", "success": False}), 400
            if quantity <= 0:
                return jsonify({"error": "quantity must be positive", "success": False}), 400
            if price < 0:
                return jsonify({"error": "price must be non-negative", "success": False}), 400
            if daily_volume is not None and (not isinstance(daily_volume, (int, float)) or daily_volume < 0):
                return jsonify({"error": "daily_volume must be non-negative number", "success": False}), 400

            # 获取当前价格
            if not price:
                okx_client = _get_scheduler_attr("okx_client")
                if okx_client:
                    try:
                        import concurrent.futures
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                            future = executor.submit(okx_client.get_ticker, symbol)
                            ticker = future.result(timeout=5)
                        if ticker:
                            price = float(ticker.get("last", 0))
                    except Exception:
                        price = 0

            if not price or price <= 0:
                return jsonify({"error": "Could not determine valid price", "success": False}), 400

            from execution.algo_orders.smart_order_router import OrderUrgency
            try:
                urgency_enum = OrderUrgency(urgency)
            except ValueError:
                urgency_enum = OrderUrgency.NORMAL

            order_id = f"sor_v2_{int(time.time())}"

            # 使用增强路由
            _t0 = time.time()
            if hasattr(router, 'route_v2') and use_enhanced:
                decision = router.route_v2(
                    order_id, symbol, side, quantity, price,
                    urgency_enum, daily_volume=daily_volume, use_enhanced=True
                )
            else:
                decision = router.route(order_id, symbol, side, quantity, price, urgency_enum)
            route_latency_ms = round((time.time() - _t0) * 1000, 1)

            response = decision.to_dict()
            response["route_latency_ms"] = route_latency_ms

            # 如果 v2 提供了完整拆分计划，展开详情
            if decision.splitting_plan and decision.splitting_plan.total_slices > 1:
                response["splitting_v2"] = {
                    "total_slices": decision.splitting_plan.total_slices,
                    "expected_savings": round(decision.splitting_plan.expected_savings, 2),
                    "execution_time_estimate": round(decision.splitting_plan.execution_time_estimate, 2),
                    "slices": [{
                        "slice_id": s.slice_id,
                        "venue_type": s.venue.venue_type.value if getattr(s, 'venue', None) else "unknown",
                        "venue_id": s.venue.venue_id if getattr(s, 'venue', None) else "",
                        "quantity": round(s.quantity, 4),
                        "notional": round(s.notional, 2),
                        "pct_of_total": round(s.quantity / max(decision.total_quantity, 1e-10) * 100, 1),
                        "order_type": s.order_type,
                        "sequence": s.sequence,
                        "delay_after_ms": s.delay_after_ms,
                    } for s in decision.splitting_plan.slices]
                }

            # 市场状态上下文（v2 增强信息）
            if hasattr(router, 'get_market_state'):
                try:
                    mkt = router.get_market_state(symbol)
                    response["market_context"] = {
                        "order_book_imbalance": mkt.get("imbalance", 0),
                        "liquidity_score": mkt.get("liquidity_score", 0),
                        "volatility_penalty": mkt.get("volatility_penalty", 0),
                    }
                except Exception:
                    pass

            # 保存到历史记录
            _save_sor_history(dict(response))
            return jsonify(response)
        except ValueError as e:
            logger.warning(f"SOR v2 input validation: {e}")
            return jsonify({"error": str(e), "success": False}), 400
        except Exception as e:
            logger.error(f"Error routing order via SOR v2: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    @app.route('/api/algo_orders/sor/diagnostic', methods=['GET'])
    def get_sor_diagnostic():
        """获取智能路由器完整诊断报告"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available", "success": False}), 503

            if hasattr(router, 'get_diagnostic'):
                diagnostic = router.get_diagnostic()
            else:
                diagnostic = router.get_status()

            return jsonify({"result": diagnostic, "success": True})
        except Exception as e:
            logger.error(f"Error getting SOR diagnostic: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    @app.route('/api/algo_orders/sor/audit', methods=['GET'])
    def get_sor_audit():
        """获取智能路由器最近的决策审计记录"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available", "success": False}), 503

            limit = request.args.get('limit', 20, type=int)
            # ── 生产级：limit 校验 ──
            if limit < 1:
                limit = 1
            elif limit > 500:
                limit = 500

            if hasattr(router, 'get_decision_audit'):
                audit_records = router.get_decision_audit(limit=limit)
            else:
                audit_records = []

            # 汇总统计
            total = len(audit_records)
            if total > 0:
                venue_counts = {}
                for a in audit_records:
                    v = a.get("recommended_venue", "unknown")
                    venue_counts[v] = venue_counts.get(v, 0) + 1
                avg_score = sum(a.get("top_venue_score", 0) for a in audit_records) / max(total, 1)
            else:
                venue_counts = {}
                avg_score = 0

            return jsonify({
                "success": True,
                "result": {
                    "total_decisions": total,
                    "venue_distribution": venue_counts,
                    "average_top_score": round(avg_score, 4),
                    "recent": audit_records,
                }
            })
        except Exception as e:
            logger.error(f"Error getting SOR audit: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    @app.route('/api/algo_orders/sor/market_state', methods=['GET'])
    def get_sor_market_state():
        """获取指定交易对的市场状态快照（订单簿不平衡、流动性、波动率）"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available", "success": False}), 503

            symbol = request.args.get('symbol', '').strip()
            if not symbol:
                return jsonify({"error": "symbol parameter required", "success": False}), 400

            if hasattr(router, 'get_market_state'):
                state = router.get_market_state(symbol)
                return jsonify({"result": state, "success": True})
            else:
                return jsonify({"error": "Market state tracking not available", "success": False}), 500
        except Exception as e:
            logger.error(f"Error getting SOR market state: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    @app.route('/api/algo_orders/sor/venues', methods=['GET'])
    def get_sor_venues():
        """获取所有执行场所状态（价差、深度、费率、延迟等）"""
        try:
            router = _get_scheduler_attr("smart_order_router")
            if not router:
                return jsonify({"error": "SmartOrderRouter not available", "success": False}), 503

            side = request.args.get('side', 'buy').strip().lower()
            # ── 生产级：side 校验 ──
            if side not in ("buy", "sell"):
                return jsonify({"error": "side must be 'buy' or 'sell'", "success": False}), 400

            min_depth = request.args.get('min_depth', 0, type=float)
            if min_depth < 0:
                min_depth = 0

            available = router.get_available_venues(side, min_depth)
            return jsonify({
                "success": True,
                "result": {
                    "total_venues": len(router._venues) if hasattr(router, '_venues') else 0,
                    "available_venues": len(available),
                    "venues": [
                        {
                            "venue_id": v.venue_id,
                            "type": v.venue_type.value,
                            "name": v.name,
                            "spread_bps": round(v.spread_bps, 2),
                            "bid_price": v.bid_price,
                            "ask_price": v.ask_price,
                            "bid_depth": round(v.bid_depth, 2),
                            "ask_depth": round(v.ask_depth, 2),
                            "fee_rate_bps": round(v.fee_rate * 10000, 1),
                            "latency_ms": round(v.latency_ms, 1),
                            "fill_rate": round(v.fill_rate, 3),
                            "max_order_size": v.max_order_size,
                            "is_available": v.is_available,
                            "reliability_score": round(v.reliability_score, 3),
                            "avg_slippage_bps": round(v.avg_slippage_bps, 2),
                        }
                        for v in available
                    ]
                }
            })
        except Exception as e:
            logger.error(f"Error getting SOR venues: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    # ============================================================
    # SOR 路由历史记录（内存存储，最多保留20条）
    # ============================================================
    _sor_history = []
    _sor_history_lock = threading.Lock()
    SOR_HISTORY_MAX = 20


    def _save_sor_history(record: dict):
        """保存路由模拟记录到内存历史"""
        with _sor_history_lock:
            _sor_history.insert(0, record)
            if len(_sor_history) > SOR_HISTORY_MAX:
                _sor_history.pop()


    @app.route('/api/algo_orders/sor/history', methods=['GET'])
    def get_sor_history():
        """获取 SOR 路由模拟历史记录（最近20条）"""
        try:
            limit = request.args.get('limit', 20, type=int)
            if limit < 1:
                limit = 1
            elif limit > SOR_HISTORY_MAX:
                limit = SOR_HISTORY_MAX

            with _sor_history_lock:
                records = list(_sor_history[:limit])

            # 汇总统计
            total = len(records)
            if total > 0:
                venue_counts = {}
                urgency_counts = {}
                avg_score = 0
                avg_latency = 0
                for r in records:
                    v = r.get("recommended_venue", "unknown")
                    venue_counts[v] = venue_counts.get(v, 0) + 1
                    u = r.get("urgency", "normal")
                    urgency_counts[u] = urgency_counts.get(u, 0) + 1
                    avg_score += r.get("decision_score", 0)
                    avg_latency += r.get("route_latency_ms", 0)
                avg_score = round(avg_score / total, 4)
                avg_latency = round(avg_latency / total, 1)
            else:
                venue_counts = {}
                urgency_counts = {}
                avg_score = 0
                avg_latency = 0

            return jsonify({
                "success": True,
                "result": {
                    "total": total,
                    "records": records,
                    "stats": {
                        "venue_distribution": venue_counts,
                        "urgency_distribution": urgency_counts,
                        "average_score": avg_score,
                        "average_latency_ms": avg_latency,
                    }
                }
            })
        except Exception as e:
            logger.error(f"Error getting SOR history: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    @app.route('/api/algo_orders/sor/history', methods=['DELETE'])
    def clear_sor_history():
        """清空 SOR 路由模拟历史记录"""
        try:
            with _sor_history_lock:
                _sor_history.clear()
            return jsonify({"success": True, "result": {"message": "History cleared"}})
        except Exception as e:
            logger.error(f"Error clearing SOR history: {e}")
            return jsonify({"error": str(e), "success": False}), 500


    @app.route('/api/algo_orders/sor/performance', methods=['GET'])
    def get_sor_performance():
        """获取 SOR 性能指标汇总（路由耗时、场所选择分布、切片统计等）"""
        try:
            router = _get_scheduler_attr("smart_order_router")

            with _sor_history_lock:
                records = list(_sor_history)

            total = len(records)

            # 计算路由耗时分布
            latencies = [r.get("route_latency_ms", 0) for r in records if r.get("route_latency_ms")]
            latency_stats = {
                "avg_ms": round(sum(latencies) / max(len(latencies), 1), 1),
                "min_ms": min(latencies) if latencies else 0,
                "max_ms": max(latencies) if latencies else 0,
                "p50_ms": round(sorted(latencies)[len(latencies) // 2], 1) if latencies else 0,
                "p95_ms": round(sorted(latencies)[int(len(latencies) * 0.95)] if len(latencies) >= 20 else 0, 1) if len(latencies) >= 5 else 0,
            }

            # 场所选择分布
            venue_dist = {}
            for r in records:
                v = r.get("recommended_venue", "unknown")
                venue_dist[v] = venue_dist.get(v, 0) + 1

            # 紧急度分布
            urgency_dist = {}
            for r in records:
                u = r.get("urgency", "normal")
                urgency_dist[u] = urgency_dist.get(u, 0) + 1

            # 平均决策评分
            avg_score = round(sum(r.get("decision_score", 0) for r in records) / max(total, 1), 4)

            # 切片统计
            slice_counts = [r.get("splitting_plan", {}).get("total_slices", 0) for r in records]
            avg_slices = round(sum(slice_counts) / max(len(slice_counts), 1), 1)

            # 路由诊断信息（如果 router 可用）
            router_status = None
            if router and hasattr(router, 'get_status'):
                try:
                    router_status = router.get_status()
                except Exception:
                    pass

            return jsonify({
                "success": True,
                "result": {
                    "total_routes": total,
                    "latency": latency_stats,
                    "venue_distribution": venue_dist,
                    "urgency_distribution": urgency_dist,
                    "average_decision_score": avg_score,
                    "average_slices": avg_slices,
                    "router_status": router_status,
                    "recent": records[:10],
                }
            })
        except Exception as e:
            logger.error(f"Error getting SOR performance: {e}")
            return jsonify({"error": str(e), "success": False}), 500


