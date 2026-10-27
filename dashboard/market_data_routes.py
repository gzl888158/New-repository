"""
Market data routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: market data status, ticker, batch tickers, klines, quality, issues.
"""
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register market data routes"""

    def get_market_data_manager():
        """获取市场数据管理器实例（market_data 包已移除，返回 None 由调用方降级处理）"""
        return None

    # ═══════════════════════════════════════════════════════════════
    # 市场数据 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/market_data/status', methods=['GET'])
    def get_market_data_status():
        """获取市场数据系统状态"""
        try:
            manager = get_market_data_manager()
            if manager:
                status = manager.get_status()
                return jsonify({"status": status})
            return jsonify({"status": {}})
        except Exception as e:
            logger.error(f"Error getting market data status: {e}")
            return jsonify({"status": {}})


    @app.route('/api/market_data/ticker/<symbol>', methods=['GET'])
    def get_market_ticker(symbol: str):
        """获取单个行情"""
        try:
            import asyncio
            manager = get_market_data_manager()
            if not manager:
                return jsonify({"ticker": None})

            loop = asyncio.new_event_loop()
            try:
                ticker = loop.run_until_complete(manager.get_ticker(symbol))
            finally:
                loop.close()

            return jsonify({"ticker": ticker})
        except Exception as e:
            logger.error(f"Error getting ticker for {symbol}: {e}")
            return jsonify({"ticker": None})


    @app.route('/api/market_data/tickers', methods=['POST'])
    def get_market_tickers_batch():
        """批量获取行情"""
        try:
            data = request.get_json() or {}
            symbols = data.get('symbols', [])
            if not symbols:
                return jsonify({"tickers": {}})

            import asyncio
            manager = get_market_data_manager()
            if not manager:
                return jsonify({"tickers": {}})

            loop = asyncio.new_event_loop()
            try:
                tickers = loop.run_until_complete(manager.get_multiple_tickers(symbols))
            finally:
                loop.close()

            return jsonify({"tickers": tickers})
        except Exception as e:
            logger.error(f"Error getting batch tickers: {e}")
            return jsonify({"tickers": {}})


    @app.route('/api/market_data/klines', methods=['GET'])
    def get_market_klines():
        """获取K线数据"""
        try:
            symbol = request.args.get('symbol', '')
            timeframe = request.args.get('timeframe', '1m')
            limit = request.args.get('limit', 100, type=int)

            if not symbol:
                return jsonify({"klines": []})

            import asyncio
            manager = get_market_data_manager()
            if not manager:
                return jsonify({"klines": []})

            loop = asyncio.new_event_loop()
            try:
                klines = loop.run_until_complete(manager.get_klines(symbol, timeframe, limit))
            finally:
                loop.close()

            return jsonify({"klines": klines or []})
        except Exception as e:
            logger.error(f"Error getting klines: {e}")
            return jsonify({"klines": []})


    @app.route('/api/market_data/quality', methods=['GET'])
    def get_market_data_quality():
        """获取数据质量报告"""
        try:
            symbol = request.args.get('symbol', '')
            manager = get_market_data_manager()
            if not manager:
                return jsonify({"quality": {}})

            return jsonify({
                "quality": {
                    "score": manager.get_quality_score(symbol),
                    "stats": manager.get_status().get("quality", {}),
                    "symbol_stats": manager.get_status(),
                }
            })
        except Exception as e:
            logger.error(f"Error getting quality: {e}")
            return jsonify({"quality": {}})


    @app.route('/api/market_data/issues', methods=['GET'])
    def get_market_data_issues():
        """获取数据质量问题"""
        try:
            limit = request.args.get('limit', 50, type=int)
            severity = request.args.get('severity', None)

            manager = get_market_data_manager()
            if not manager:
                return jsonify({"issues": []})

            issues = manager.get_recent_issues(limit=limit, severity=severity)
            return jsonify({"issues": issues})
        except Exception as e:
            logger.error(f"Error getting issues: {e}")
            return jsonify({"issues": []})
