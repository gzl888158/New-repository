"""
Monitoring and infrastructure routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: apm/metrics, apm/metrics/<category>, apm/traces, apm/errors,
apm/health, latency/pipeline, global_state, global_state/summary,
global_state/changes, unified_layer/events, unified_layer/exception_stats,
unified_layer/config_validation, pipeline/status, pipeline/metrics,
pipeline/anomalies, monitoring/multi_symbol_status, monitoring/dashboard_summary,
contract_risk/health, contract_risk/alerts, contract_risk/scan.
"""
import json
import os
import asyncio
from datetime import datetime
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register monitoring and infrastructure routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # Module-level helpers (used only by routes in this module)
    # -------------------------------------------------------------------
    _standalone_analyzer = None

    def _get_contract_risk_analyzer():
        """获取ContractRiskAnalyzer实例（从scheduler引用或独立初始化）"""
        nonlocal _standalone_analyzer
        try:
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and hasattr(scheduler, 'contract_risk_analyzer'):
                return scheduler.contract_risk_analyzer
        except Exception:
            pass

        if _standalone_analyzer is None:
            try:
                from risk.contract_risk_analyzer import ContractRiskAnalyzer
                api = _api()
                config = api.load_config()
                _standalone_analyzer = ContractRiskAnalyzer(config, okx_client=None, risk_gate=None)
                logger.info("Standalone ContractRiskAnalyzer initialized for dashboard")
            except Exception as e:
                logger.error(f"Failed to create standalone analyzer: {e}")
        return _standalone_analyzer

    # -------------------------------------------------------------------
    # /api/apm/metrics  GET
    # -------------------------------------------------------------------
    @app.route('/api/apm/metrics', methods=['GET'])
    def get_apm_metrics():
        """获取APM性能监控指标"""
        try:
            from core.apm_monitor import get_apm_monitor
            apm = get_apm_monitor()
            metrics = apm.get_all_metrics()
            return jsonify({
                "metrics": metrics,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting APM metrics: {e}")
            return jsonify({"metrics": {}, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/apm/metrics/<category>  GET
    # -------------------------------------------------------------------
    @app.route('/api/apm/metrics/<category>', methods=['GET'])
    def get_apm_metrics_by_category(category):
        """按分类获取APM指标"""
        try:
            from core.apm_monitor import get_apm_monitor
            apm = get_apm_monitor()
            metrics = apm.get_metrics_by_category(category)
            return jsonify({
                "category": category,
                "metrics": metrics,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting APM metrics by category: {e}")
            return jsonify({"metrics": {}, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/apm/traces  GET
    # -------------------------------------------------------------------
    @app.route('/api/apm/traces', methods=['GET'])
    def get_apm_traces():
        """获取调用链追踪记录"""
        try:
            limit = request.args.get('limit', 10, type=int)
            from core.apm_monitor import get_apm_monitor
            apm = get_apm_monitor()
            traces = apm.get_recent_traces(limit=limit)
            return jsonify({
                "traces": traces,
                "total": len(traces),
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting APM traces: {e}")
            return jsonify({"traces": [], "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/apm/errors  GET
    # -------------------------------------------------------------------
    @app.route('/api/apm/errors', methods=['GET'])
    def get_apm_errors():
        """获取错误报告"""
        try:
            limit = request.args.get('limit', 20, type=int)
            from core.apm_monitor import get_apm_monitor
            apm = get_apm_monitor()
            errors = apm.get_error_reports(limit=limit)
            return jsonify({
                "errors": errors,
                "total": len(errors),
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting APM errors: {e}")
            return jsonify({"errors": [], "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/apm/health  GET
    # -------------------------------------------------------------------
    @app.route('/api/apm/health', methods=['GET'])
    def get_apm_health():
        """获取APM健康摘要"""
        try:
            from core.apm_monitor import get_apm_monitor
            apm = get_apm_monitor()
            health = apm.get_health_summary()
            return jsonify(health)
        except Exception as e:
            logger.error(f"Error getting APM health: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/latency/pipeline  GET
    # -------------------------------------------------------------------
    @app.route('/api/latency/pipeline', methods=['GET'])
    def get_latency_pipeline():
        """端到端交易管线延迟追踪仪表板。"""
        try:
            from core.apm_monitor import get_pipeline_latency_tracker
            tracker = get_pipeline_latency_tracker()
            summary = tracker.get_summary()
            return jsonify({
                "pipeline_latency": summary,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting pipeline latency: {e}")
            return jsonify({"pipeline_latency": {}, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/global_state  GET
    # -------------------------------------------------------------------
    @app.route('/api/global_state', methods=['GET'])
    def get_global_state():
        """获取全局状态"""
        try:
            from core.state_manager import get_global_state, StateCategory
            state_manager = get_global_state()
            category = request.args.get('category', None)
            if category:
                try:
                    cat_enum = StateCategory(category)
                    state = state_manager.get_state(cat_enum)
                except ValueError:
                    state = state_manager.get_state()
            else:
                state = state_manager.get_state()
            return jsonify({
                "state": state,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting global state: {e}")
            return jsonify({"state": {}, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/global_state/summary  GET
    # -------------------------------------------------------------------
    @app.route('/api/global_state/summary', methods=['GET'])
    def get_global_state_summary():
        """获取全局状态摘要"""
        try:
            from core.state_manager import get_global_state
            state_manager = get_global_state()
            summary = state_manager.get_system_summary()
            return jsonify({
                "summary": summary,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting global state summary: {e}")
            return jsonify({"summary": {}, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/global_state/changes  GET
    # -------------------------------------------------------------------
    @app.route('/api/global_state/changes', methods=['GET'])
    def get_global_state_changes():
        """获取状态变更历史"""
        try:
            limit = request.args.get('limit', 100, type=int)
            threshold = request.args.get('threshold', 0.01, type=float)
            from core.state_manager import get_global_state
            state_manager = get_global_state()

            if threshold > 0:
                changes = state_manager.get_significant_changes(threshold)
            else:
                changes = state_manager.get_change_history(limit)

            changes_list = [{
                "key": c.key,
                "old_value": c.old_value,
                "new_value": c.new_value,
                "diff": c.diff,
                "timestamp": c.timestamp.isoformat()
            } for c in changes]

            return jsonify({
                "changes": changes_list,
                "total": len(changes_list),
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting global state changes: {e}")
            return jsonify({"changes": [], "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/unified_layer/events  GET
    # -------------------------------------------------------------------
    @app.route('/api/unified_layer/events', methods=['GET'])
    def get_unified_events():
        """获取统一事件总线事件类型"""
        try:
            from core.unified_layer import EventType
            events = [e.value for e in EventType]
            return jsonify({
                "event_types": events,
                "total": len(events)
            })
        except Exception as e:
            logger.error(f"Error getting unified events: {e}")
            return jsonify({"event_types": [], "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/unified_layer/exception_stats  GET
    # -------------------------------------------------------------------
    @app.route('/api/unified_layer/exception_stats', methods=['GET'])
    def get_unified_exception_stats():
        """获取统一异常处理统计"""
        try:
            from core.unified_layer import get_unified_layer
            unified_layer = get_unified_layer()
            stats = unified_layer.exception_handler.get_exception_stats()
            return jsonify({
                "exception_stats": stats,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting unified exception stats: {e}")
            return jsonify({"exception_stats": {}, "error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/unified_layer/config_validation  POST
    # -------------------------------------------------------------------
    @app.route('/api/unified_layer/config_validation', methods=['POST'])
    def validate_config():
        """验证配置"""
        try:
            from core.unified_layer import get_unified_layer
            unified_layer = get_unified_layer()
            data = request.get_json() or {}
            cfg = data.get("config", {})

            result = unified_layer.validate_and_load_config(cfg)

            return jsonify({
                "valid": result.valid,
                "errors": result.errors,
                "warnings": result.warnings,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error validating config: {e}")
            return jsonify({"valid": False, "errors": [str(e)], "warnings": []}), 500

    # -------------------------------------------------------------------
    # /api/pipeline/status  GET
    # -------------------------------------------------------------------
    @app.route('/api/pipeline/status', methods=['GET'])
    def get_pipeline_status():
        """获取交易流水线状态"""
        try:
            return jsonify({
                "status": "running",
                "pipelines": [
                    {
                        "id": "signal_processing",
                        "name": "信号处理流水线",
                        "status": "active",
                        "stages": ["信号接收", "信号验证", "决策制定", "订单生成", "订单执行", "执行监控", "结算"]
                    },
                    {
                        "id": "anomaly_detection",
                        "name": "异常检测流水线",
                        "status": "active",
                        "detectors": ["价格跳变检测", "成交量激增检测", "订单失败率检测", "延迟激增检测", "信号频率检测", "PNL暴跌检测"]
                    },
                    {
                        "id": "recovery",
                        "name": "故障恢复流水线",
                        "status": "active",
                        "actions": ["自动重试", "降级处理", "手动干预"]
                    }
                ],
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting pipeline status: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/pipeline/metrics  GET
    # -------------------------------------------------------------------
    @app.route('/api/pipeline/metrics', methods=['GET'])
    def get_pipeline_metrics():
        """获取交易流水线指标"""
        conn = None
        try:
            api = _api()
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("SELECT COUNT(*) FROM trade_records")
            total_trades = c.fetchone()[0] or 0

            c.execute("SELECT COUNT(*) FROM trade_records WHERE status='closed' AND pnl > 0")
            winning_trades = c.fetchone()[0] or 0

            c.execute("SELECT COUNT(*) FROM trading_signals")
            total_signals = c.fetchone()[0] or 0

            c.execute("SELECT COUNT(*) FROM trading_signals WHERE executed=1")
            executed_signals = c.fetchone()[0] or 0

            win_rate = (winning_trades / total_trades * 100) if total_trades > 0 else 0
            execution_rate = (executed_signals / total_signals * 100) if total_signals > 0 else 0

            return jsonify({
                "total_pipelines": 3,
                "total_signals": total_signals,
                "executed_signals": executed_signals,
                "execution_rate": round(execution_rate, 2),
                "total_trades": total_trades,
                "winning_trades": winning_trades,
                "win_rate": round(win_rate, 2),
                "avg_latency_ms": 45,
                "success_rate": 99.2,
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting pipeline metrics: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/pipeline/anomalies  GET
    # -------------------------------------------------------------------
    @app.route('/api/pipeline/anomalies', methods=['GET'])
    def get_pipeline_anomalies():
        """获取异常检测记录"""
        conn = None
        try:
            limit = request.args.get('limit', 50, type=int)
            severity = request.args.get('severity', None)

            api = _api()
            conn = api.get_db_connection()
            c = conn.cursor()

            query = """
                SELECT id, event_type, severity, message, symbol, timestamp
                FROM risk_events
                ORDER BY timestamp DESC
                LIMIT ?
            """
            c.execute(query, (limit,))
            events = []
            for row in c.fetchall():
                events.append({
                    "id": row['id'],
                    "type": row['event_type'],
                    "severity": row['severity'],
                    "message": row['message'],
                    "symbol": row['symbol'],
                    "timestamp": row['timestamp']
                })

            return jsonify({"anomalies": events, "total": len(events)})
        except Exception as e:
            logger.error(f"Error getting pipeline anomalies: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/monitoring/multi_symbol_status  GET
    # -------------------------------------------------------------------
    @app.route('/api/monitoring/multi_symbol_status', methods=['GET'])
    def get_multi_symbol_status():
        """获取多币种监控状态（20个币种可视化）"""
        conn = None
        try:
            api = _api()
            fetch_okx_positions = api.fetch_okx_positions
            get_db_connection = api.get_db_connection

            symbols_str = request.args.get('symbols', '')
            if not symbols_str:
                # 默认币种列表
                symbols_str = "BTC,ETH,SOL,XRP,BNB,ADA,AVAX,ARB,LTC,DOT,LINK,UNI"

            symbols = [s.strip() for s in symbols_str.split(',') if s.strip()]

            positions = fetch_okx_positions()
            positions_by_symbol = {}
            for pos in positions:
                symbol = pos.get("instId", "").replace("-USDT-SWAP", "")
                if symbol not in positions_by_symbol:
                    positions_by_symbol[symbol] = []
                positions_by_symbol[symbol].append(pos)

            result = []
            for symbol in symbols:
                inst_id = f"{symbol}-USDT-SWAP"
                pos_list = positions_by_symbol.get(symbol, [])

                has_position = len(pos_list) > 0
                total_pnl = 0.0
                total_margin = 0.0
                sides = []

                for pos in pos_list:
                    upl = float(pos.get("upl", 0) or 0)
                    total_pnl += upl
                    margin = float(pos.get("margin", 0) or 0)
                    total_margin += margin
                    pos_side = pos.get("posSide", "net")
                    pos_qty = float(pos.get("pos", 0) or 0)
                    if pos_qty != 0:
                        sides.append({
                            "side": pos_side,
                            "quantity": pos_qty,
                            "avg_price": float(pos.get("avgPx", 0) or 0),
                            "unrealized_pnl": upl,
                            "leverage": int(float(pos.get("lever", 1) or 1)),
                            "liq_price": float(pos.get("liqPx", 0) or 0),
                        })

                # 尝试获取当前价格
                current_price = 0.0
                try:
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    cursor.execute("SELECT price FROM tick_data WHERE symbol = ? ORDER BY timestamp DESC LIMIT 1", (inst_id,))
                    row = cursor.fetchone()
                    if row:
                        current_price = float(row["price"] or 0)
                    conn.close()
                    conn = None
                except Exception:
                    pass

                result.append({
                    "symbol": symbol,
                    "inst_id": inst_id,
                    "has_position": has_position,
                    "current_price": current_price,
                    "total_unrealized_pnl": total_pnl,
                    "total_margin": total_margin,
                    "positions": sides,
                    "position_count": len(sides),
                })

            return jsonify({
                "timestamp": datetime.now().isoformat(),
                "symbols_count": len(symbols),
                "positions_count": sum(1 for s in result if s["has_position"]),
                "total_unrealized_pnl": sum(s["total_unrealized_pnl"] for s in result),
                "data": result
            })
        except Exception as e:
            logger.error(f"Error getting multi symbol status: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/monitoring/dashboard_summary  GET
    # -------------------------------------------------------------------
    @app.route('/api/monitoring/dashboard_summary', methods=['GET'])
    def get_dashboard_summary():
        """获取监控面板汇总数据"""
        try:
            api = _api()
            fetch_okx_account = api.fetch_okx_account
            fetch_okx_positions = api.fetch_okx_positions
            calculate_used_margin = api.calculate_used_margin

            account_data = fetch_okx_account()
            positions = fetch_okx_positions()

            total_equity = 0.0
            available_balance = 0.0
            total_upl = 0.0

            if account_data:
                total_equity = float(account_data.get("totalEq", 0) or 0)
                for detail in account_data.get("details", []):
                    if detail.get("ccy") == "USDT":
                        available_balance = float(detail.get("availBal", 0) or 0)
                        break

            position_symbols = set()
            for pos in positions:
                upl = float(pos.get("upl", 0) or 0)
                total_upl += upl
                pos_qty = float(pos.get("pos", 0) or 0)
                if pos_qty != 0:
                    position_symbols.add(pos.get("instId", ""))

            used_margin = calculate_used_margin()
            utilization_rate = used_margin / total_equity if total_equity > 0 else 0.0

            # 系统状态
            system_status = "running"
            state_path = "./data/health_status.json"
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data.get("manual_intervention", {}).get("global_paused"):
                        system_status = "paused"

            return jsonify({
                "timestamp": datetime.now().isoformat(),
                "account": {
                    "total_equity": total_equity,
                    "available_balance": available_balance,
                    "used_margin": used_margin,
                    "utilization_rate": utilization_rate,
                    "unrealized_pnl": total_upl,
                },
                "positions": {
                    "count": len(position_symbols),
                    "symbols": list(position_symbols),
                },
                "system": {
                    "status": system_status,
                    "strategies_running": 6,
                    "alerts_24h": 0,
                    "orders_24h": 0,
                },
                "risk": {
                    "overall_level": "normal",
                    "active_circuit_breakers": 0,
                }
            })
        except Exception as e:
            logger.error(f"Error getting dashboard summary: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contract_risk/health  GET
    # -------------------------------------------------------------------
    @app.route('/api/contract_risk/health', methods=['GET'])
    def get_contract_risk_health():
        """获取合约风险健康概要"""
        try:
            analyzer = _get_contract_risk_analyzer()
            if not analyzer:
                return jsonify({"error": "ContractRiskAnalyzer not available"}), 503
            return jsonify(analyzer.get_health_summary())
        except Exception as e:
            logger.error(f"Error getting contract risk health: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contract_risk/alerts  GET
    # -------------------------------------------------------------------
    @app.route('/api/contract_risk/alerts', methods=['GET'])
    def get_contract_risk_alerts():
        """获取合约风险告警列表"""
        try:
            analyzer = _get_contract_risk_analyzer()
            if not analyzer:
                return jsonify({"error": "ContractRiskAnalyzer not available"}), 503

            limit = request.args.get('limit', 50, type=int)
            active_only = request.args.get('active', '0') == '1'

            if active_only:
                alerts = analyzer.get_active_alerts()
            else:
                alerts = analyzer.get_recent_alerts(limit=limit)

            return jsonify({
                "count": len(alerts),
                "alerts": alerts,
                "stats": analyzer.get_stats(),
            })
        except Exception as e:
            logger.error(f"Error getting contract risk alerts: {e}")
            return jsonify({"error": str(e)}), 500

    # -------------------------------------------------------------------
    # /api/contract_risk/scan  POST
    # -------------------------------------------------------------------
    @app.route('/api/contract_risk/scan', methods=['POST'])
    def trigger_contract_risk_scan():
        """手动触发一次合约风险全维度扫描"""
        try:
            analyzer = _get_contract_risk_analyzer()
            if not analyzer:
                return jsonify({"error": "ContractRiskAnalyzer not available"}), 503

            loop = asyncio.new_event_loop()
            alerts = loop.run_until_complete(analyzer.full_scan())
            loop.close()

            return jsonify({
                "scan_time": datetime.now().isoformat(),
                "alert_count": len(alerts),
                "alerts": [a.to_dict() if hasattr(a, 'to_dict') else a for a in alerts],
                "health": analyzer.get_health_summary(),
            })
        except Exception as e:
            logger.error(f"Error triggering contract risk scan: {e}")
            return jsonify({"error": str(e)}), 500
