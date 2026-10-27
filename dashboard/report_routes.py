"""
Report and analysis routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: strategy_performance, strategy_performance_detailed, trading_statistics,
report/daily, report/weekly, report/custom, analysis/intelligent, analysis/optimization,
logs, logs/persistence_stats, logs/query, grid_details, signals.
"""
import json
import os
import sqlite3
import time
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register report and analysis routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    def _get_strategy_performance_rows(conn):
        """Get strategy performance rows: prefer strategy_performance table;
        fall back to trade_records aggregation when the table is empty.
        """
        cursor = conn.cursor()
        cursor.execute('''
            SELECT strategy_name, symbol, total_trades, winning_trades, losing_trades,
                   total_pnl, max_drawdown, win_rate, profit_factor, last_update
            FROM strategy_performance
            ORDER BY last_update DESC
        ''')
        rows = cursor.fetchall()
        if rows:
            return rows

        # Fallback: aggregate from trade_records
        cursor.execute('''
            SELECT strategy_name, symbol,
                   COUNT(*) AS total_trades,
                   SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS winning_trades,
                   SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losing_trades,
                   COALESCE(SUM(pnl), 0) AS total_pnl,
                   0.0 AS max_drawdown,
                   CASE WHEN COUNT(*) > 0
                        THEN SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) * 1.0 / COUNT(*)
                        ELSE 0 END AS win_rate,
                   CASE WHEN SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END) > 0
                        THEN SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) / SUM(CASE WHEN pnl < 0 THEN ABS(pnl) ELSE 0 END)
                        ELSE 0 END AS profit_factor,
                   MAX(COALESCE(close_time, create_time)) AS last_update
            FROM trade_records
            WHERE status = 'closed' AND strategy_name IS NOT NULL AND strategy_name != 'sync'
            GROUP BY strategy_name, symbol
            ORDER BY last_update DESC
        ''')
        return cursor.fetchall()

    # ===================================================================
    # Report & Analysis API
    # ===================================================================

    @app.route('/api/strategy_performance', methods=['GET'])
    def get_strategy_performance():
        """获取策略表现"""
        api = _api()
        conn = None
        try:
            conn = api.get_db_connection()
            cursor = conn.cursor()

            performances = _get_strategy_performance_rows(conn)

            perf_list = []
            for p in performances:
                perf_list.append({
                    "strategy_name": p['strategy_name'],
                    "symbol": p['symbol'],
                    "total_trades": p['total_trades'],
                    "winning_trades": p['winning_trades'],
                    "losing_trades": p['losing_trades'],
                    "total_pnl": p['total_pnl'],
                    "max_drawdown": p['max_drawdown'],
                    "win_rate": p['win_rate'],
                    "profit_factor": p['profit_factor'],
                    "last_update": p['last_update']
                })

            return jsonify({"performance": perf_list})
        except Exception as e:
            logger.error(f"Error getting strategy performance: {e}")
            return jsonify({"performance": []})
        finally:
            if conn:
                conn.close()

    @app.route('/api/strategy_performance_detailed', methods=['GET'])
    def get_strategy_performance_detailed():
        """获取策略绩效详情（多维分析）"""
        api = _api()
        try:
            strategy_name = request.args.get('strategy', None)
            start_date = request.args.get('start_date', None)
            end_date = request.args.get('end_date', None)

            engine = api.get_data_analysis_engine()
            if engine:
                result = engine.analyze_strategy_performance(strategy_name, start_date, end_date)
                return jsonify({"performance": result})
            return jsonify({"performance": {}})
        except Exception as e:
            logger.error(f"Error getting strategy performance detailed: {e}")
            return jsonify({"performance": {}})

    @app.route('/api/trading_statistics', methods=['GET'])
    def get_trading_statistics():
        """获取交易统计分析"""
        api = _api()
        try:
            start_date = request.args.get('start_date', None)
            end_date = request.args.get('end_date', None)

            engine = api.get_data_analysis_engine()
            if engine:
                result = engine.analyze_trading_statistics(start_date, end_date)
                return jsonify({"statistics": result})
            return jsonify({"statistics": {}})
        except Exception as e:
            logger.error(f"Error getting trading statistics: {e}")
            return jsonify({"statistics": {}})

    @app.route('/api/report/daily', methods=['GET'])
    def get_daily_report():
        """获取日报"""
        api = _api()
        try:
            date = request.args.get('date', None)

            generator = api.get_report_generator()
            if generator:
                report = generator.generate_daily_report(date)
                return jsonify({"report": report})
            return jsonify({"report": {}})
        except Exception as e:
            logger.error(f"Error getting daily report: {e}")
            return jsonify({"report": {}})

    @app.route('/api/report/weekly', methods=['GET'])
    def get_weekly_report():
        """获取周报"""
        api = _api()
        try:
            week_offset = request.args.get('week_offset', 0, type=int)

            generator = api.get_report_generator()
            if generator:
                report = generator.generate_weekly_report(week_offset)
                return jsonify({"report": report})
            return jsonify({"report": {}})
        except Exception as e:
            logger.error(f"Error getting weekly report: {e}")
            return jsonify({"report": {}})

    @app.route('/api/analysis/intelligent', methods=['GET'])
    def get_intelligent_analysis_report():
        """企业级智能交易记录分析报告"""
        import asyncio
        api = _api()
        try:
            include_adx = request.args.get('include_adx', '1') == '1'
            agent = api.get_intelligent_analysis_agent()
            if not agent:
                return jsonify({"report": {}})
            report = asyncio.run(agent.generate_analysis_report(include_adx=include_adx))
            return jsonify({"report": report})
        except Exception as e:
            logger.error(f"Error getting intelligent analysis report: {e}")
            return jsonify({"report": {}})

    @app.route('/api/analysis/optimization', methods=['GET'])
    def get_optimization_direction_report():
        """优化方向分析报告"""
        import asyncio
        api = _api()
        try:
            agent = api.get_intelligent_analysis_agent()
            if not agent:
                return jsonify({"report": {}})
            report = asyncio.run(agent.generate_optimization_report())
            return jsonify({"report": report})
        except Exception as e:
            logger.error(f"Error getting optimization direction report: {e}")
            return jsonify({"report": {}})

    @app.route('/api/report/custom', methods=['POST'])
    def get_custom_report():
        """获取自定义报表"""
        api = _api()
        try:
            data = request.get_json()
            start_date = data.get('start_date')
            end_date = data.get('end_date')
            title = data.get('title', '自定义报表')

            generator = api.get_report_generator()
            if generator:
                report = generator.generate_custom_report(start_date, end_date, title)
                return jsonify({"report": report})
            return jsonify({"report": {}})
        except Exception as e:
            logger.error(f"Error getting custom report: {e}")
            return jsonify({"report": {}})

    @app.route('/api/logs', methods=['GET'])
    def get_logs():
        """获取系统日志"""
        api = _api()
        conn = None
        try:
            log_type = request.args.get('type', 'trading')
            limit = request.args.get('limit', 100, type=int)

            conn = api.get_db_connection()
            cursor = conn.cursor()

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='system_logs'")
            if not cursor.fetchone():
                return jsonify({"logs": []})

            cursor.execute(f'''
                SELECT timestamp, level, message, module
                FROM system_logs
                ORDER BY timestamp DESC
                LIMIT {limit}
            ''')
            logs = cursor.fetchall()

            log_list = []
            for log in logs:
                log_list.append({
                    "timestamp": log['timestamp'],
                    "level": log['level'],
                    "message": log['message'],
                    "module": log['module']
                })

            return jsonify({"logs": log_list})
        except Exception as e:
            logger.error(f"Error getting logs: {e}")
            return jsonify({"logs": []})
        finally:
            if conn:
                conn.close()

    @app.route('/api/logs/persistence_stats', methods=['GET'])
    def get_log_persistence_stats():
        """获取日志持久化统计"""
        try:
            db_path = "./data/trading_logs.db"
            if not os.path.exists(db_path):
                return jsonify({
                    "enabled": True,
                    "total_logs": 0,
                    "by_type": {},
                    "db_exists": False
                })

            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            tables = [
                ("market", "market_logs"),
                ("signal", "signal_logs"),
                ("order", "order_logs"),
                ("risk", "risk_logs"),
                ("error", "error_logs"),
                ("system", "system_logs"),
                ("position", "position_logs"),
                ("pnl", "pnl_logs"),
            ]

            by_type = {}
            total = 0
            for type_name, table_name in tables:
                try:
                    cursor.execute(f"SELECT COUNT(*) as cnt FROM {table_name} WHERE timestamp > ?",
                                  (time.time() - 86400,))
                    row = cursor.fetchone()
                    cnt = row[0] if row else 0
                    by_type[type_name] = cnt
                    total += cnt
                except Exception:
                    by_type[type_name] = 0

            conn.close()

            return jsonify({
                "enabled": True,
                "total_logs_24h": total,
                "by_type_24h": by_type,
                "db_exists": True,
                "db_path": db_path
            })
        except Exception as e:
            logger.error(f"Error getting log persistence stats: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/logs/query', methods=['GET'])
    def query_logs():
        """查询日志"""
        log_type = request.args.get('type', 'system')
        symbol = request.args.get('symbol', '')
        limit = request.args.get('limit', 50, type=int)
        offset = request.args.get('offset', 0, type=int)

        try:
            db_path = "./data/trading_logs.db"
            if not os.path.exists(db_path):
                return jsonify({"logs": [], "total": 0})

            table_map = {
                "market": "market_logs",
                "signal": "signal_logs",
                "order": "order_logs",
                "risk": "risk_logs",
                "error": "error_logs",
                "system": "system_logs",
                "position": "position_logs",
                "pnl": "pnl_logs",
            }

            table_name = table_map.get(log_type, "system_logs")

            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            query = f"SELECT * FROM {table_name} WHERE 1=1"
            params = []

            if symbol:
                query += " AND symbol = ?"
                params.append(symbol)

            query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])

            cursor.execute(query, params)
            rows = [dict(row) for row in cursor.fetchall()]

            count_query = f"SELECT COUNT(*) as cnt FROM {table_name} WHERE 1=1"
            count_params = []
            if symbol:
                count_query += " AND symbol = ?"
                count_params.append(symbol)
            cursor.execute(count_query, count_params)
            total = cursor.fetchone()[0]

            conn.close()

            return jsonify({
                "logs": rows,
                "total": total,
                "limit": limit,
                "offset": offset,
                "type": log_type
            })
        except Exception as e:
            logger.error(f"Error querying logs: {e}")
            return jsonify({"error": str(e), "logs": []}), 500

    @app.route('/api/grid_details', methods=['GET'])
    def get_grid_details():
        """获取网格策略详情"""
        path = "./data/strategy_state/grid.json"
        try:
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
            grids_map = state.get("_grids") or {}
            perf = state.get("_grid_performance") or {}
            grid_list = []
            for symbol, levels in grids_map.items():
                levels = levels or []
                prices = [lv.get("price", 0) for lv in levels]
                spacings = [lv.get("adjusted_spacing", 0) for lv in levels if lv.get("adjusted_spacing")]
                p = perf.get(symbol) or {}
                grid_list.append({
                    "symbol": symbol,
                    "grid_count": len(levels),
                    "grid_spacing": (sum(spacings) / len(spacings)) if spacings else 0,
                    "current_price": float(p.get("last_price") or p.get("current_price") or 0),
                    "upper_price": max(prices) if prices else 0,
                    "lower_price": min(prices) if prices else 0,
                    "filled_count": sum(1 for lv in levels if lv.get("filled")),
                    "total_pnl": float(p.get("total_pnl") or 0)
                })
            return jsonify({"grids": grid_list,
                            "snapshot_at": (state.get("_meta") or {}).get("saved_at", "")})
        except FileNotFoundError:
            return jsonify({"grids": [], "snapshot_at": ""})
        except Exception as e:
            logger.error(f"Error getting grid details: {e}")
            return jsonify({"grids": []})

    @app.route('/api/signals', methods=['GET'])
    def get_signals():
        """获取最近交易信号"""
        api = _api()
        conn = None
        try:
            limit = request.args.get('limit', 50, type=int)

            conn = api.get_db_connection()
            cursor = conn.cursor()

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='trading_signals'")
            if not cursor.fetchone():
                return jsonify({"signals": []})

            cursor.execute(f'''
                SELECT timestamp, strategy, symbol, side, price, quantity,
                       confidence, status, executed
                FROM trading_signals
                ORDER BY timestamp DESC
                LIMIT {limit}
            ''')
            signals = cursor.fetchall()

            signal_list = []
            for s in signals:
                signal_list.append({
                    "timestamp": s['timestamp'],
                    "strategy": s['strategy'],
                    "symbol": s['symbol'],
                    "side": s['side'],
                    "price": float(s['price']) if s['price'] else 0,
                    "quantity": float(s['quantity']) if s['quantity'] else 0,
                    "confidence": float(s['confidence']) if s['confidence'] else 0,
                    "status": s['status'],
                    "executed": bool(s['executed'])
                })

            return jsonify({"signals": signal_list})
        except Exception as e:
            logger.error(f"Error getting signals: {e}")
            return jsonify({"signals": []})
        finally:
            if conn:
                conn.close()
