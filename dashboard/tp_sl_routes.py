"""
TP/SL and conditional order routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: conditional_orders, stop_loss_audit, profit_lock_audit,
stop_loss_monitor, tp_sl_protection, tp_sl_pipeline_health,
tp_sl_config, exit_reason_stats.
"""
import json
import os
from datetime import datetime
from typing import Dict, Any
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register TP/SL and conditional order routes"""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    def get_order_executor():
        """获取订单执行器（同进程单例）。

        dashboard 通常作为独立进程运行，与主交易进程内存隔离，
        无法直接访问 OrderExecutor 内存态，返回 None。
        """
        return None

    # ===================================================================
    # TP/SL & Conditional Orders API
    # ===================================================================

    @app.route('/api/conditional_orders', methods=['GET'])
    def get_conditional_orders():
        """获取条件单状态"""
        try:
            orders_file = "data/conditional_orders.json"
            if not os.path.exists(orders_file):
                return jsonify({
                    "success": True,
                    "data": {
                        "active_orders": {},
                        "pending_orders": {},
                        "failed_orders": {},
                        "stats": {
                            "active_sl_count": 0,
                            "active_tp_count": 0,
                            "total_active": 0,
                            "pending_count": 0,
                            "failed_count": 0
                        }
                    }
                })

            with open(orders_file, 'r', encoding='utf-8') as f:
                state = json.load(f)

            if isinstance(state, dict) and "active_orders" in state:
                active_orders = state.get("active_orders", {}) or {}
            elif isinstance(state, dict):
                active_orders = state
            else:
                active_orders = {}

            sl_count = 0
            tp_count = 0
            for order_info in active_orders.values():
                if not isinstance(order_info, dict):
                    continue
                if order_info.get("type") == "stop_loss":
                    sl_count += 1
                else:
                    tp_count += 1

            return jsonify({
                "success": True,
                "data": {
                    "active_orders": active_orders,
                    "pending_orders": {},
                    "failed_orders": {},
                    "stats": {
                        "active_sl_count": sl_count,
                        "active_tp_count": tp_count,
                        "total_active": len(active_orders),
                        "pending_count": 0,
                        "failed_count": 0
                    }
                }
            })
        except Exception as e:
            logger.error(f"Failed to get conditional orders: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/stop_loss_audit', methods=['GET'])
    def get_stop_loss_audit():
        """获取止损审计记录"""
        api = _api()
        from core.tp_sl_monitor import TpSlMonitor
        conn = None
        try:
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='stop_loss_audit'")
            if not c.fetchone():
                return jsonify({"success": True, "data": {"events": [], "stats": {}}})

            c.execute("""
                SELECT symbol, strategy_name, trigger_type, entry_price, trigger_price, exit_price,
                       quantity, pnl, pnl_percent, exit_reason, timestamp, execution_latency_ms, slippage_pct
                FROM stop_loss_audit
                WHERE timestamp >= datetime('now', 'localtime', '-30 days')
                ORDER BY timestamp DESC LIMIT 100
            """)

            events = [dict(row) for row in c.fetchall()]

            c.execute("""
                SELECT trigger_type, execution_latency_ms, slippage_pct, pnl_percent
                FROM stop_loss_audit
                WHERE timestamp >= datetime('now', 'localtime', '-30 days')
            """)
            stats = TpSlMonitor.compute_sl_execution_stats(c.fetchall())

            return jsonify({"success": True, "data": {"events": events, "stats": stats}})
        except Exception as e:
            logger.error(f"Failed to get stop_loss_audit: {e}")
            return jsonify({"success": False, "error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    @app.route('/api/profit_lock_audit', methods=['GET'])
    def get_profit_lock_audit():
        """获取利润锁定审计记录"""
        api = _api()
        conn = None
        try:
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='profit_lock_audit'")
            if not c.fetchone():
                return jsonify({"success": True, "data": {"events": [], "stats": {}}})

            c.execute("""
                SELECT symbol, pos_side, action, exit_reason, phase, entry_price, close_price,
                       pnl_pct, peak_price, retrace_pct, quantity, notional, created_at
                FROM profit_lock_audit
                WHERE created_at >= datetime('now', 'localtime', '-30 days')
                ORDER BY created_at DESC LIMIT 200
            """)
            events = [dict(row) for row in c.fetchall()]

            c.execute("""
                SELECT action, COUNT(*), AVG(pnl_pct), AVG(retrace_pct), SUM(notional)
                FROM profit_lock_audit
                WHERE created_at >= datetime('now', 'localtime', '-30 days')
                GROUP BY action
            """)
            by_action = {}
            total_count = 0
            total_notional = 0.0
            for row in c.fetchall():
                action, cnt, avg_pnl, avg_retrace, sum_notional = row
                by_action[action] = {
                    "count": cnt,
                    "avg_pnl_pct": round(avg_pnl or 0, 6),
                    "avg_retrace_pct": round(avg_retrace or 0, 6),
                    "total_notional": round(sum_notional or 0, 4),
                }
                total_count += cnt
                total_notional += (sum_notional or 0)

            stats = {
                "total_count": total_count,
                "total_notional_locked": round(total_notional, 4),
                "by_action": by_action,
            }

            return jsonify({"success": True, "data": {"events": events, "stats": stats}})
        except Exception as e:
            logger.error(f"Failed to get profit_lock_audit: {e}")
            return jsonify({"success": False, "error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    @app.route('/api/stop_loss_monitor', methods=['GET'])
    def get_stop_loss_monitor():
        """获取止盈止损实时监控状态"""
        api = _api()
        try:
            result = {
                "success": True,
                "data": {
                    "positions": [],
                    "conditional_orders": {},
                    "stats": {
                        "active_positions": 0,
                        "tp1_triggered": 0,
                        "tp2_triggered": 0,
                        "breakeven_active": 0,
                        "trailing_active": 0,
                        "time_exit_warning": 0,
                        "volatility_alerts": 0,
                    }
                }
            }

            executor = None
            try:
                executor = get_order_executor()
            except Exception:
                pass

            if executor and hasattr(executor, '_stop_managers'):
                positions_data = []
                stats = result["data"]["stats"]

                for strategy_name, sm in executor._stop_managers.items():
                    if not hasattr(sm, 'get_all_sts'):
                        continue
                    all_stops = sm.get_all_stops()
                    for symbol, state in all_stops.items():
                        entry_price = state.get("entry_price", 0)
                        direction = state.get("direction", "long")
                        current_stop = state.get("current_stop", 0)
                        peak = state.get("peak_price", entry_price)
                        trough = state.get("trough_price", entry_price)
                        tp1_price = state.get("tp1_price", 0)
                        tp2_price = state.get("tp2_price", 0)
                        tp_target = state.get("tp_target", 0)

                        tp1_filled = state.get("tp1_filled", False)
                        tp2_filled = state.get("tp2_filled", False)
                        tp3_active = state.get("tp3_trailing_active", False)
                        breakeven = state.get("breakeven_activated", False)
                        trailing = state.get("trailing_activated", False)

                        entry_time = state.get("entry_time")
                        hold_hours = 0
                        if entry_time:
                            hold_hours = (datetime.now() - entry_time).total_seconds() / 3600

                        max_hold = state.get("max_hold_hours", 72)
                        time_warning = hold_hours > max_hold * 0.8 if max_hold > 0 else False

                        vol_spike = state.get("vol_spike_detected", False)
                        avg_atr = state.get("avg_atr", 0)
                        last_atr = state.get("last_atr", 0)

                        total_closed = state.get("total_closed_qty", 0)
                        initial_qty = state.get("quantity", 0)
                        remaining = max(0, initial_qty - total_closed)

                        pos_data = {
                            "symbol": symbol,
                            "strategy": strategy_name,
                            "direction": direction,
                            "entry_price": round(entry_price, 6),
                            "current_stop": round(current_stop, 6),
                            "peak_price": round(peak, 6),
                            "trough_price": round(trough, 6),
                            "tp_target": round(tp_target, 6),
                            "tp1_price": round(tp1_price, 6),
                            "tp2_price": round(tp2_price, 6),
                            "tp1_filled": tp1_filled,
                            "tp2_filled": tp2_filled,
                            "tp3_trailing_active": tp3_active,
                            "breakeven_activated": breakeven,
                            "trailing_activated": trailing,
                            "hold_hours": round(hold_hours, 2),
                            "max_hold_hours": max_hold,
                            "time_exit_warning": time_warning,
                            "volatility_spike": vol_spike,
                            "avg_atr": round(avg_atr, 6),
                            "last_atr": round(last_atr, 6),
                            "initial_quantity": initial_qty,
                            "remaining_quantity": round(remaining, 6),
                            "total_closed_qty": round(total_closed, 6),
                        }
                        positions_data.append(pos_data)

                        if tp1_filled:
                            stats["tp1_triggered"] += 1
                        if tp2_filled:
                            stats["tp2_triggered"] += 1
                        if breakeven:
                            stats["breakeven_active"] += 1
                        if trailing:
                            stats["trailing_active"] += 1
                        if time_warning:
                            stats["time_exit_warning"] += 1
                        if vol_spike:
                            stats["volatility_alerts"] += 1

                result["data"]["positions"] = positions_data
                stats["active_positions"] = len(positions_data)

            # Conditional order stats
            try:
                if executor and hasattr(executor, '_conditional_manager') and executor._conditional_manager:
                    cm = executor._conditional_manager
                    if hasattr(cm, 'get_detailed_stats'):
                        result["data"]["conditional_orders"] = cm.get_detailed_stats()
                    elif hasattr(cm, 'get_stats'):
                        result["data"]["conditional_orders"] = cm.get_stats()
            except Exception as ce:
                logger.debug(f"Error getting conditional orders stats: {ce}")

            return jsonify(result)
        except Exception as e:
            logger.error(f"Failed to get stop_loss_monitor: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/tp_sl_protection', methods=['GET'])
    def get_tp_sl_protection():
        """统一止盈止损保护视图"""
        api = _api()
        from configs.settings import load_config
        from core.tp_sl_monitor import TpSlMonitor

        config = load_config()
        monitor = TpSlMonitor(config)

        def _load_execution_stats() -> Dict[str, Any]:
            """从 stop_loss_audit 汇总止损执行质量"""
            conn = None
            try:
                conn = api.get_db_connection()
                c = conn.cursor()
                c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='stop_loss_audit'")
                if not c.fetchone():
                    return {}
                c.execute("""
                    SELECT trigger_type, execution_latency_ms, slippage_pct, pnl_percent
                    FROM stop_loss_audit
                    WHERE timestamp >= datetime('now', 'localtime', '-30 days')
                """)
                return TpSlMonitor.compute_sl_execution_stats(c.fetchall())
            except Exception as e:
                logger.warning(f"tp_sl_protection execution_stats failed: {e}")
                return {}
            finally:
                if conn:
                    conn.close()

        # In-process conditional order manager
        cm = api._get_scheduler_attr("conditional_order_manager")
        if cm is not None and hasattr(cm, "get_protection_view"):
            try:
                view = cm.get_protection_view()
                view["execution_stats"] = _load_execution_stats()
                return jsonify({"success": True, "data": view})
            except Exception as e:
                logger.warning(f"tp_sl_protection in-process view failed, fallback to standalone: {e}")

        # Standalone fallback: 优先复用交易引擎注入的 okx_client，避免自建实例
        positions, algo_orders = [], []
        try:
            client = api._get_scheduler_attr("okx_client")
            if client is None:
                from core.okx_client import OKXClient
                client = OKXClient(config)
            positions = client.get_positions() or []
            algo_orders = client.get_algo_orders() or []
        except Exception as e:
            logger.warning(f"tp_sl_protection standalone fetch failed: {e}")

        view = monitor.build_protection_view(positions, algo_orders)
        view["execution_stats"] = _load_execution_stats()
        return jsonify({"success": True, "data": view})

    @app.route('/api/tp_sl_pipeline_health', methods=['GET'])
    def get_tp_sl_pipeline_health():
        """TP/SL 链路健康看板"""
        api = _api()
        try:
            cm = api._get_scheduler_attr("conditional_order_manager")
            if cm is None:
                return jsonify({
                    "success": False,
                    "error": "ConditionalOrderManager not available (scheduler not running or not in same process)"
                }), 503

            if hasattr(cm, "get_enhanced_stats"):
                stats = cm.get_enhanced_stats()

                health_score = 100
                health_issues = []

                placement_latency = stats.get("placement_latency", {})
                avg_latency = placement_latency.get("avg_seconds")
                if avg_latency is not None:
                    if avg_latency > 2.0:
                        health_score -= 30
                        health_issues.append(f"High placement latency: {avg_latency:.2f}s")
                    elif avg_latency > 1.0:
                        health_score -= 15
                        health_issues.append(f"Elevated placement latency: {avg_latency:.2f}s")

                circuit_breaker = stats.get("circuit_breaker", {})
                open_symbols = circuit_breaker.get("open_symbols", [])
                if open_symbols:
                    health_score -= 20 * len(open_symbols)
                    health_issues.append(f"Circuit breaker open for: {', '.join(open_symbols)}")

                heartbeat_metrics = stats.get("heartbeat_metrics", {})
                restore_max = heartbeat_metrics.get("restore_max_seconds")
                if restore_max is not None and restore_max > 10.0:
                    health_score -= 15
                    health_issues.append(f"Slow heartbeat restoration: {restore_max:.2f}s max")

                success_rate = stats.get("success_rate", 100)
                if success_rate < 90:
                    health_score -= 20
                    health_issues.append(f"Low placement success rate: {success_rate:.1f}%")
                elif success_rate < 95:
                    health_score -= 10
                    health_issues.append(f"Below-target success rate: {success_rate:.1f}%")

                if health_score >= 80:
                    health_status = "healthy"
                elif health_score >= 60:
                    health_status = "degraded"
                else:
                    health_status = "critical"

                return jsonify({
                    "success": True,
                    "data": {
                        "health_score": max(0, health_score),
                        "health_status": health_status,
                        "health_issues": health_issues,
                        "pipeline_metrics": stats,
                        "timestamp": datetime.now().isoformat(),
                    }
                })
            else:
                return jsonify({
                    "success": False,
                    "error": "ConditionalOrderManager does not support get_enhanced_stats"
                }), 501

        except Exception as e:
            logger.error(f"Failed to get tp_sl_pipeline_health: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/tp_sl_config', methods=['GET', 'POST'])
    def tp_sl_config():
        """获取或更新止盈止损配置"""
        try:
            from configs.settings import load_config
            config = load_config()

            if request.method == 'GET':
                strategy = request.args.get('strategy', 'trend')
                strategies = config.get("strategies", {})
                strategy_cfg = strategies.get(strategy, {})
                tp_sl_cfg = {
                    "stop_loss_pct": strategy_cfg.get("stop_loss_pct", 0.02),
                    "take_profit_pct": strategy_cfg.get("take_profit_pct", 0.03),
                    "trailing_stop_enabled": strategy_cfg.get("trailing_stop_enabled", True),
                    "tp1_ratio": strategy_cfg.get("tp1_ratio", 0.4),
                    "tp1_pct": strategy_cfg.get("tp1_pct", 0.6),
                    "tp2_ratio": strategy_cfg.get("tp2_ratio", 0.5),
                    "tp2_pct": strategy_cfg.get("tp2_pct", 1.0),
                    "tp3_ratio": strategy_cfg.get("tp3_ratio", 0.1),
                    "tp3_trailing_pct": strategy_cfg.get("tp3_trailing_pct", 0.02),
                    "time_exit_enabled": strategy_cfg.get("time_exit_enabled", True),
                    "max_hold_hours": strategy_cfg.get("max_hold_hours", 72),
                    "time_exit_partial_pct": strategy_cfg.get("time_exit_partial_pct", 0.5),
                    "time_exit_after_hours": strategy_cfg.get("time_exit_after_hours", 48),
                    "volatility_stop_enabled": strategy_cfg.get("volatility_stop_enabled", True),
                    "vol_spike_threshold": strategy_cfg.get("vol_spike_threshold", 2.0),
                    "vol_stop_partial_pct": strategy_cfg.get("vol_stop_partial_pct", 0.3),
                    "volatility_lockout_minutes": strategy_cfg.get("volatility_lockout_minutes", 30),
                    "breakeven_trigger_pct": strategy_cfg.get("breakeven_trigger_pct", 0.01),
                    "breakeven_stop_pct": strategy_cfg.get("breakeven_stop_pct", 0.003),
                }
                return jsonify({"success": True, "data": {"strategy": strategy, "config": tp_sl_cfg}})

            else:
                body = request.get_json() or {}
                return jsonify({
                    "success": False,
                    "message": "Config update via API not yet implemented. Use config.yaml directly."
                }), 501

        except Exception as e:
            logger.error(f"Failed to get tp_sl_config: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @app.route('/api/exit_reason_stats', methods=['GET'])
    def get_exit_reason_stats():
        """获取平仓原因统计"""
        api = _api()
        conn = None
        try:
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("PRAGMA table_info(trade_records)")
            columns = [col[1] for col in c.fetchall()]

            if 'exit_reason' not in columns:
                return jsonify({
                    "success": True,
                    "data": {"by_reason": {}, "by_strategy": {}, "note": "exit_reason column not yet available"}
                })

            c.execute("""
                SELECT exit_reason, COUNT(*) as count, AVG(pnl) as avg_pnl, SUM(pnl) as total_pnl
                FROM trade_records
                WHERE status = 'closed' AND exit_reason IS NOT NULL
                GROUP BY exit_reason ORDER BY count DESC
            """)

            by_reason = {}
            for row in c.fetchall():
                by_reason[row['exit_reason']] = {
                    "count": row['count'],
                    "avg_pnl": row['avg_pnl'] or 0,
                    "total_pnl": row['total_pnl'] or 0
                }

            c.execute("""
                SELECT strategy_name, exit_reason, COUNT(*) as count, AVG(pnl) as avg_pnl
                FROM trade_records
                WHERE status = 'closed' AND exit_reason IS NOT NULL
                GROUP BY strategy_name, exit_reason ORDER BY strategy_name, count DESC
            """)

            by_strategy = {}
            for row in c.fetchall():
                strategy = row['strategy_name']
                if strategy not in by_strategy:
                    by_strategy[strategy] = {}
                by_strategy[strategy][row['exit_reason']] = {
                    "count": row['count'],
                    "avg_pnl": row['avg_pnl'] or 0
                }

            return jsonify({"success": True, "data": {"by_reason": by_reason, "by_strategy": by_strategy}})
        except Exception as e:
            logger.error(f"Failed to get exit_reason_stats: {e}")
            return jsonify({"success": False, "error": str(e)}), 500
        finally:
            if conn:
                conn.close()
