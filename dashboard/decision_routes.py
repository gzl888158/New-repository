"""Decision records API，以及已废弃的 IntelligentDecisionEngine API。

- `/api/decisions`、`/api/decisions/metrics`：仍提供真实决策记录查询（直接查库，
  不依赖任何决策引擎），保持原行为不变。
- `/api/decision/audit|stats|threshold|meta`：原属已废弃的 IntelligentDecisionEngine，
  该引擎已从 decision 包移除导出，这里统一返回 410 Gone 而不是 404。
"""
from datetime import datetime

from flask import jsonify
from loguru import logger


def register_routes(app):
    """Register decision record routes + 410 Gone for the deprecated engine API."""

    # Lazy accessor for shared state defined in dashboard_api.py
    def _api():
        import dashboard_api
        return dashboard_api

    # -------------------------------------------------------------------
    # /api/decisions  GET
    # -------------------------------------------------------------------
    @app.route('/api/decisions', methods=['GET'])
    def get_decisions():
        """获取决策记录"""
        api = _api()
        conn = None
        try:
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("""
                SELECT timestamp, strategy, symbol, side, price, quantity,
                       confidence, status, executed
                FROM trading_signals
                ORDER BY timestamp DESC
                LIMIT 50
            """)

            decisions = []
            for row in c.fetchall():
                decisions.append({
                    "timestamp": row['timestamp'],
                    "strategy": row['strategy'],
                    "symbol": row['symbol'],
                    "side": row['side'],
                    "price": float(row['price']) if row['price'] else 0,
                    "quantity": float(row['quantity']) if row['quantity'] else 0,
                    "confidence": float(row['confidence']) if row['confidence'] else 0,
                    "status": row['status'],
                    "executed": bool(row['executed'])
                })

            return jsonify({"decisions": decisions, "total": len(decisions)})
        except Exception as e:
            logger.error(f"Error getting decisions: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/decisions/metrics  GET
    # -------------------------------------------------------------------
    @app.route('/api/decisions/metrics', methods=['GET'])
    def get_decision_metrics():
        """获取决策质量指标"""
        api = _api()
        conn = None
        try:
            conn = api.get_db_connection()
            c = conn.cursor()

            c.execute("SELECT COUNT(*) FROM trading_signals")
            total_signals = c.fetchone()[0] or 0

            c.execute("SELECT COUNT(*) FROM trading_signals WHERE executed=1")
            executed_signals = c.fetchone()[0] or 0

            c.execute("SELECT AVG(confidence) FROM trading_signals")
            avg_confidence = c.fetchone()[0] or 0

            c.execute("""
                SELECT
                    SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                    COUNT(*) as total
                FROM trade_records
                WHERE status='closed'
            """)
            row = c.fetchone()
            wins = row['wins'] or 0
            total_trades = row['total'] or 0
            win_rate = (wins / total_trades * 100) if total_trades > 0 else 0

            return jsonify({
                "quality": {
                    "total_signals": total_signals,
                    "executed_signals": executed_signals,
                    "execution_rate": round((executed_signals / total_signals * 100), 2) if total_signals > 0 else 0,
                    "avg_confidence": round(avg_confidence, 4),
                    "win_rate": round(win_rate, 2)
                },
                "calibration": {
                    "status": "active",
                    "samples": total_trades
                },
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting decision metrics: {e}")
            return jsonify({"error": str(e)}), 500
        finally:
            if conn:
                conn.close()

    # -------------------------------------------------------------------
    # /api/decision/*  — 已废弃引擎接口，统一 410 Gone
    # -------------------------------------------------------------------
    @app.route('/api/decision/<path:_sub>', methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'])
    def _decision_engine_api_gone(_sub):
        return jsonify({
            "error": "IntelligentDecisionEngine API has been removed (deprecated)",
            "gone": True,
        }), 410
