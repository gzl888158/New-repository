"""
Execution monitoring routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: orders, execution/overview, execution_stats, execution_monitor,
recent_orders, execution/slippage_stats, execution/slippage/symbol/<symbol>,
execution/order_sync_status, execution/reconciliation_history.
"""
import json
import os
import sqlite3
from datetime import datetime
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register execution monitoring routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    def get_order_executor():
        """获取订单执行器（同进程单例）。

        dashboard_api 通常作为独立进程运行（端口 8080），与主交易进程内存隔离，
        无法直接访问其 OrderExecutor / OrderLifecycleManager 内存态。
        因此返回 None；开单/执行监控数据改由 trade_records（持久化 DB）提供。
        """
        return None


    def _get_monitor_db_path() -> str:
        """解析用于开单监控的 trade_records 数据库绝对路径"""
        api = _api()
        try:
            from dashboard.dashboard_routes import get_dashboard_engine
            engine = get_dashboard_engine()
            p = getattr(engine, "_db_path", None)
            if p:
                return p
        except Exception:
            pass
        db_path = api.db_path
        if db_path and not os.path.isabs(db_path):
            return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", db_path)
        return db_path


    def _query_monitor_db(sql: str, params=()):
        path = _get_monitor_db_path()
        conn = sqlite3.connect(path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    # ═══════════════════════════════════════════════════════════════
    # 执行监控 API
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/orders', methods=['GET'])
    def get_orders():
        """获取当前挂单"""
        api = _api()
        try:
            # 从OKX API获取挂单
            rest_url = api.config.get("okx", {}).get("rest_url", "https://www.okx.com")
            proxy = api.config.get("okx", {}).get("proxy")
            
            path = "/api/v5/trade/orders-pending"
            headers = api.get_okx_headers("GET", path + "?instType=SWAP")
            
            import requests
            session = requests.Session()
            if proxy:
                session.proxies = {"http": proxy, "https": proxy}
            
            response = session.get(f"{rest_url}{path}?instType=SWAP", headers=headers, timeout=10)
            data = response.json()
            
            orders = []
            if data.get("code") == "0":
                for order in data["data"]:
                    orders.append({
                        "order_id": order.get("ordId", ""),
                        "symbol": order.get("instId", ""),
                        "side": order.get("side", ""),
                        "posSide": order.get("posSide", ""),
                        "order_type": order.get("ordType", ""),
                        "price": float(order.get("px", 0)),
                        "quantity": float(order.get("sz", 0)),
                        "filled_qty": float(order.get("fillSz", 0)),
                        "state": order.get("state", ""),
                        "create_time": order.get("cTime", ""),
                        "strategy": order.get("tag", "")
                    })
            
            return jsonify({"orders": orders})
        except Exception as e:
            logger.error(f"Error getting orders: {e}")
            return jsonify({"orders": []})


    @app.route('/api/execution/overview', methods=['GET'])
    def execution_overview():
        """开单监控概览 — 基于 trade_records 的实时订单流与执行质量（跨进程持久化数据源）"""
        try:
            limit = request.args.get('limit', 50, type=int)
            limit = max(1, min(limit, 500))

            recent = _query_monitor_db(
                "SELECT id, symbol, strategy_name, side, order_type, quantity, price, filled_price, "
                "leverage, pnl, pnl_percent, fees, status, exit_reason, create_time, close_time "
                "FROM trade_records ORDER BY COALESCE(close_time, create_time) DESC LIMIT ?",
                (limit,),
            )

            recent_orders = []
            for r in recent:
                price = float(r["price"] or 0)
                filled = float(r["filled_price"] or 0)
                slippage = abs(filled - price) / price if (price > 0 and filled > 0) else 0.0
                recent_orders.append({
                    "id": r["id"],
                    "symbol": r["symbol"],
                    "strategy_name": r["strategy_name"],
                    "side": r["side"],
                    "order_type": r["order_type"],
                    "quantity": r["quantity"],
                    "price": price,
                    "filled_price": filled,
                    "slippage_pct": round(slippage * 100, 4),
                    "leverage": r["leverage"],
                    "pnl": r["pnl"],
                    "pnl_percent": r["pnl_percent"],
                    "fees": r["fees"],
                    "status": r["status"],
                    "exit_reason": r["exit_reason"],
                    "create_time": r["create_time"],
                    "close_time": r["close_time"],
                })

            quality_row = _query_monitor_db(
                "SELECT COUNT(*) AS cnt, "
                "SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins, "
                "SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losses, "
                "SUM(pnl) AS total_pnl, SUM(fees) AS total_fees, "
                "AVG(pnl) AS avg_pnl "
                "FROM trade_records WHERE status='closed' AND pnl != 0 "
                "AND exit_reason NOT IN ('cancelled','post_only_timeout','ghost_close',"
                "'superseded_sync_placeholder')"
            )
            q = quality_row[0] if quality_row else None
            wins = int(q["wins"] or 0) if q else 0
            losses = int(q["losses"] or 0) if q else 0
            closed_trades = wins + losses

            slip_row = _query_monitor_db(
                "SELECT AVG(ABS(filled_price - price) / NULLIF(price, 0)) AS avg_slip, "
                "MAX(ABS(filled_price - price) / NULLIF(price, 0)) AS max_slip "
                "FROM trade_records WHERE status='closed' AND price IS NOT NULL "
                "AND price != 0 AND filled_price IS NOT NULL AND filled_price != 0"
            )
            s = slip_row[0] if slip_row else None

            open_row = _query_monitor_db(
                "SELECT COUNT(*) AS c FROM trade_records WHERE status='open'"
            )
            open_cnt = int(open_row[0]["c"] or 0) if open_row else 0

            execution_quality = {
                "total_trades": int(q["cnt"] or 0) if q else 0,
                "closed_trades": closed_trades,
                "open_positions": open_cnt,
                "winning_trades": wins,
                "losing_trades": losses,
                "win_rate": round(wins / closed_trades * 100, 2) if closed_trades else 0.0,
                "total_pnl": round(float(q["total_pnl"] or 0), 4) if q else 0.0,
                "total_fees": round(float(q["total_fees"] or 0), 4) if q else 0.0,
                "avg_pnl": round(float(q["avg_pnl"] or 0), 4) if q else 0.0,
                "avg_slippage_pct": round(float(s["avg_slip"] or 0) * 100, 4) if s and s["avg_slip"] is not None else 0.0,
                "max_slippage_pct": round(float(s["max_slip"] or 0) * 100, 4) if s and s["max_slip"] is not None else 0.0,
            }

            return jsonify({
                "execution_overview": {
                    "recent_orders": recent_orders,
                    "execution_quality": execution_quality,
                }
            })
        except Exception as e:
            logger.error(f"Error getting execution overview: {e}")
            return jsonify({"execution_overview": {"recent_orders": [], "execution_quality": {}}})


    @app.route('/api/execution_stats', methods=['GET'])
    def get_execution_stats():
        """获取订单执行统计"""
        try:
            executor = get_order_executor()
            if executor and hasattr(executor, '_lifecycle_manager'):
                stats = executor._lifecycle_manager.get_execution_stats()
                return jsonify({"execution_stats": stats})
            return jsonify({"execution_stats": {}})
        except Exception as e:
            logger.error(f"Error getting execution stats: {e}")
            return jsonify({"execution_stats": {}})


    @app.route('/api/execution_monitor', methods=['GET'])
    def get_execution_monitor():
        """获取订单执行监控状态"""
        try:
            executor = get_order_executor()
            if executor and hasattr(executor, '_lifecycle_manager'):
                monitor = executor._lifecycle_manager.get_monitor_status()
                return jsonify({"execution_monitor": monitor})
            return jsonify({"execution_monitor": {}})
        except Exception as e:
            logger.error(f"Error getting execution monitor: {e}")
            return jsonify({"execution_monitor": {}})


    @app.route('/api/recent_orders', methods=['GET'])
    def get_recent_orders():
        """获取最近订单（生命周期追踪）"""
        try:
            limit = request.args.get('limit', 50, type=int)
            executor = get_order_executor()
            if executor and hasattr(executor, '_lifecycle_manager'):
                orders = executor._lifecycle_manager.get_recent_orders(limit=limit)
                return jsonify({"recent_orders": orders})
            return jsonify({"recent_orders": []})
        except Exception as e:
            logger.error(f"Error getting recent orders: {e}")
            return jsonify({"recent_orders": []})


    @app.route('/api/execution/slippage_stats', methods=['GET'])
    def get_slippage_stats():
        """获取滑点优化统计"""
        api = _api()
        try:
            # 动态导入避免循环依赖
            try:
                from execution.slippage_optimizer import SlippageOptimizer
                # 从全局状态读取滑点统计
                state_path = "./data/health_status.json"
                if os.path.exists(state_path):
                    with open(state_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        slippage = data.get("slippage_optimizer", {})
                        if slippage:
                            return jsonify(slippage)
            except Exception as e:
                logger.debug(f"Slippage optimizer not available: {e}")
            
            # 从成交质量追踪器读取
            try:
                conn = api.get_db_connection()
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT 
                        COUNT(*) as total_fills,
                        AVG(ABS(CAST(raw_slippage AS REAL))) as avg_slippage,
                        MAX(ABS(CAST(raw_slippage AS REAL))) as max_slippage
                    FROM fill_quality
                    WHERE timestamp > datetime('now', 'localtime', '-24 hours')
                """)
                row = cursor.fetchone()
                conn.close()
                
                if row:
                    return jsonify({
                        "total_records_24h": row["total_fills"] or 0,
                        "avg_slippage": row["avg_slippage"] or 0,
                        "max_slippage": row["max_slippage"] or 0,
                        "source": "fill_quality_table"
                    })
            except Exception as e:
                logger.debug(f"Fill quality table not available: {e}")
            
            return jsonify({
                "total_records": 0,
                "avg_slippage": 0,
                "max_slippage": 0,
                "symbols_tracked": 0,
                "enabled": True,
                "source": "default"
            })
        except Exception as e:
            logger.error(f"Error getting slippage stats: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/execution/slippage/symbol/<symbol>', methods=['GET'])
    def get_symbol_slippage(symbol):
        """获取指定币种的滑点统计"""
        api = _api()
        try:
            conn = api.get_db_connection()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT 
                    COUNT(*) as count,
                    side,
                    AVG(ABS(CAST(raw_slippage AS REAL))) as avg_slippage,
                    MAX(ABS(CAST(raw_slippage AS REAL))) as max_slippage
                FROM fill_quality
                WHERE symbol = ?
                GROUP BY side
            """, (symbol,))
            rows = cursor.fetchall()
            conn.close()
            
            result = {
                "symbol": symbol,
                "by_side": {},
                "total_count": 0
            }
            for row in rows:
                result["by_side"][row["side"]] = {
                    "count": row["count"],
                    "avg_slippage": row["avg_slippage"] or 0,
                    "max_slippage": row["max_slippage"] or 0,
                }
                result["total_count"] += row["count"]
            
            return jsonify(result)
        except Exception as e:
            logger.error(f"Error getting symbol slippage: {e}")
            return jsonify({"symbol": symbol, "error": str(e)}), 500


    @app.route('/api/execution/order_sync_status', methods=['GET'])
    def get_order_sync_status():
        """获取订单同步状态"""
        api = _api()
        try:
            # 从全局状态读取
            state_path = "./data/health_status.json"
            sync_data = {}
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    sync_data = data.get("order_synchronizer", {})
            
            # 补充从数据库读取的挂单信息
            try:
                positions = api.fetch_okx_positions()
                pending_count = 0
                conn = api.get_db_connection()
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) as cnt FROM orders WHERE status IN ('live', 'partially_filled')")
                row = cursor.fetchone()
                if row:
                    pending_count = row["cnt"] or 0
                conn.close()
                
                sync_data["exchange_positions"] = len(positions)
                sync_data["pending_orders"] = pending_count
            except Exception:
                pass
            
            return jsonify({
                "timestamp": datetime.now().isoformat(),
                **sync_data,
                "reconciliation_enabled": True,
            })
        except Exception as e:
            logger.error(f"Error getting order sync status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/execution/reconciliation_history', methods=['GET'])
    def get_reconciliation_history():
        """获取对账历史"""
        limit = request.args.get('limit', 10, type=int)
        try:
            # 从全局状态读取
            state_path = "./data/health_status.json"
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    history = data.get("reconciliation_history", [])
                    return jsonify({
                        "history": history[-limit:],
                        "total": len(history)
                    })
            
            return jsonify({"history": [], "total": 0})
        except Exception as e:
            logger.error(f"Error getting reconciliation history: {e}")
            return jsonify({"error": str(e)}), 500
