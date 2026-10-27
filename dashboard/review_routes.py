"""
Review engine routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: daily/monthly review reports, symbol trends, manual triggers.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def register_routes(app):
    """Register review engine routes"""

    _standalone_review_engine = None

    def load_config():
        """加载配置（从 dashboard_api 导入）"""
        try:
            from dashboard_api import load_config as _orig_load_config
            return _orig_load_config()
        except Exception:
            return {}

    def _get_review_engine():
        """获取ReviewEngine实例（从scheduler引用或独立初始化）"""
        nonlocal _standalone_review_engine
        try:
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and hasattr(scheduler, 'review_engine'):
                return scheduler.review_engine
        except Exception:
            pass

        if _standalone_review_engine is None:
            try:
                from review.review_engine import ReviewEngine
                config = load_config()
                _standalone_review_engine = ReviewEngine(config, okx_client=None, risk_gate=None, trade_journal=None)
                logger.info("Standalone ReviewEngine initialized for dashboard")
            except Exception as e:
                logger.error(f"Failed to create standalone review engine: {e}")
        return _standalone_review_engine

    # ═══════════════════════════════════════════════════════════════
    # 复盘迭代指导框架 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/review/daily/<date_str>', methods=['GET'])
    def get_daily_review(date_str):
        """获取指定日期复盘报告"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            report = engine.get_daily_report(date_str)
            if not report:
                return jsonify({"error": f"No daily review found for {date_str}"}), 404
            return jsonify(report)
        except Exception as e:
            logger.error(f"Error getting daily review: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/review/daily/recent', methods=['GET'])
    def get_recent_daily_reviews():
        """获取最近N天复盘报告"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            days = request.args.get('days', 7, type=int)
            reports = engine.get_recent_daily_reports(days=days)
            return jsonify({
                "count": len(reports),
                "reports": reports,
            })
        except Exception as e:
            logger.error(f"Error getting recent daily reviews: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/review/monthly/<month_str>', methods=['GET'])
    def get_monthly_plan(month_str):
        """获取指定月度迭代计划"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            plan = engine.get_monthly_plan(month_str)
            if not plan:
                return jsonify({"error": f"No monthly plan found for {month_str}"}), 404
            return jsonify(plan)
        except Exception as e:
            logger.error(f"Error getting monthly plan: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/review/monthly/latest', methods=['GET'])
    def get_latest_monthly_plan():
        """获取最新月度迭代计划"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            plan = engine.get_latest_monthly_plan()
            if not plan:
                return jsonify({"error": "No monthly plan found"}), 404
            return jsonify(plan)
        except Exception as e:
            logger.error(f"Error getting latest monthly plan: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/review/symbol/<symbol>/trend', methods=['GET'])
    def get_symbol_review_trend(symbol):
        """获取指定币种复盘趋势"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            days = request.args.get('days', 30, type=int)
            trend = engine.get_symbol_trend(symbol, days=days)
            return jsonify(trend)
        except Exception as e:
            logger.error(f"Error getting symbol trend: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/review/trigger/daily', methods=['POST'])
    def trigger_daily_review():
        """手动触发每日复盘"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            date_str = request.args.get('date', '')
            date = datetime.strptime(date_str, "%Y-%m-%d") if date_str else None
            import asyncio
            loop = asyncio.new_event_loop()
            report = loop.run_until_complete(engine.run_daily_review(date))
            loop.close()
            return jsonify(report.to_dict())
        except Exception as e:
            logger.error(f"Error triggering daily review: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/review/trigger/monthly', methods=['POST'])
    def trigger_monthly_plan():
        """手动触发月度迭代计划"""
        try:
            engine = _get_review_engine()
            if not engine:
                return jsonify({"error": "ReviewEngine not available"}), 503
            month_str = request.args.get('month', '')
            month = datetime.strptime(month_str, "%Y-%m") if month_str else None
            import asyncio
            loop = asyncio.new_event_loop()
            plan = loop.run_until_complete(engine.run_monthly_iteration(month))
            loop.close()
            return jsonify(plan.to_dict())
        except Exception as e:
            logger.error(f"Error triggering monthly plan: {e}")
            return jsonify({"error": str(e)}), 500
