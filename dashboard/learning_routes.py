"""
Learning system routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: adaptive learning status, parameters, evolutions, market regime, knowledge base, performance feedback, meta learner.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def register_routes(app):
    """Register learning system routes"""

    def _get_scheduler():
        """获取全局调度器实例（从 dashboard_api 导入）"""
        try:
            from dashboard_api import _get_scheduler as _orig_get_scheduler
            return _orig_get_scheduler()
        except Exception:
            return None

    def get_db_connection():
        """获取数据库连接（从 dashboard_api 导入）"""
        try:
            from dashboard_api import get_db_connection as _orig_get_db_connection
            return _orig_get_db_connection()
        except Exception:
            return None

    # ═══════════════════════════════════════════════════════════════
    # 自适应学习系统 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/learning/status', methods=['GET'])
    def get_learning_status():
        """获取自适应学习系统状态"""
        try:
            conn = get_db_connection()
            c = conn.cursor()

            c.execute("SELECT COUNT(*) FROM trade_records WHERE status='closed'")
            total_closed_trades = c.fetchone()[0] or 0

            c.execute("SELECT SUM(pnl) FROM trade_records WHERE status='closed'")
            total_pnl = c.fetchone()[0] or 0

            c.execute("""
                SELECT strategy_name,
                       COUNT(*) as total,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins
                FROM trade_records
                WHERE status='closed'
                GROUP BY strategy_name
            """)
            strategy_performance = {}
            for row in c.fetchall():
                total = row['total'] or 0
                wins = row['wins'] or 0
                strategy_performance[row['strategy_name']] = {
                    "total_trades": total,
                    "win_rate": round(wins / total * 100, 2) if total > 0 else 0
                }

            return jsonify({
                "online_learner": {
                    "status": "active",
                    "mode": "online",
                    "samples_processed": total_closed_trades,
                    "learning_rate": 0.01,
                    "decay_rate": 0.99
                },
                "parameter_adaptor": {
                    "status": "active",
                    "adaptation_interval": 300,
                    "strategies": list(strategy_performance.keys())
                },
                "strategy_evolver": {
                    "status": "active",
                    "evolution_strategy": "hill_climbing",
                    "performance_history": strategy_performance,
                    "total_pnl": round(total_pnl, 4)
                },
                "timestamp": datetime.now().isoformat()
            })
        except Exception as e:
            logger.error(f"Error getting learning status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/parameters', methods=['GET'])
    def get_learning_parameters():
        """获取自适应参数调整记录"""
        try:
            from configs.settings import load_config
            config = load_config()

            strategies_cfg = config.get("strategies", {})

            parameters = {}
            for strategy_name in ["grid", "trend", "scalping", "arbitrage", "spot_grid", "spot_martingale"]:
                strat_cfg = strategies_cfg.get(strategy_name, {})
                parameters[strategy_name] = {
                    "enabled": strat_cfg.get("enabled", False),
                    "base_allocation": config.get("trading", {}).get(f"{strategy_name}_allocation", 0),
                    "signal_threshold": strat_cfg.get("signal_threshold", 0),
                    "cooldown": strat_cfg.get("cooldown", 0),
                    "adaptive_enabled": strat_cfg.get("adaptive_threshold", True),
                    "parameters": {k: v for k, v in strat_cfg.items() if k not in ["enabled", "name"]}
                }

            return jsonify({"parameters": parameters})
        except Exception as e:
            logger.error(f"Error getting learning parameters: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/evolutions', methods=['GET'])
    def get_learning_evolutions():
        """获取策略进化记录"""
        try:
            conn = get_db_connection()
            c = conn.cursor()

            c.execute("""
                SELECT strategy_name, MAX(pnl) as best_pnl, MIN(pnl) as worst_pnl,
                       AVG(pnl) as avg_pnl, COUNT(*) as trades
                FROM trade_records
                WHERE status='closed'
                GROUP BY strategy_name
            """)

            evolutions = []
            for row in c.fetchall():
                evolutions.append({
                    "strategy_name": row['strategy_name'],
                    "best_pnl": round(row['best_pnl'], 4) if row['best_pnl'] else 0,
                    "worst_pnl": round(row['worst_pnl'], 4) if row['worst_pnl'] else 0,
                    "avg_pnl": round(row['avg_pnl'], 4) if row['avg_pnl'] else 0,
                    "total_trades": row['trades'] or 0
                })

            return jsonify({"evolutions": evolutions})
        except Exception as e:
            logger.error(f"Error getting learning evolutions: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/market_regime', methods=['GET'])
    def get_learning_market_regime():
        """获取市场状态检测器信息"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'market_regime_detector'):
                detector = scheduler.market_regime_detector
                summary = detector.get_summary()
                return jsonify({
                    "market_regime_detector": summary,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "MarketRegimeDetector not available"}), 503
        except Exception as e:
            logger.error(f"Error getting market regime info: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/market_regime/<symbol>', methods=['GET'])
    def get_learning_market_regime_symbol(symbol):
        """获取指定交易对的市场状态"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'market_regime_detector'):
                detector = scheduler.market_regime_detector
                regime = detector.get_regime(symbol)
                history = detector.get_regime_history(symbol, limit=20)
                return jsonify({
                    "symbol": symbol,
                    "current_regime": regime,
                    "history": history,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "MarketRegimeDetector not available"}), 503
        except Exception as e:
            logger.error(f"Error getting symbol market regime: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/knowledge', methods=['GET'])
    def get_learning_knowledge():
        """获取知识库状态"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'knowledge_base'):
                kb = scheduler.knowledge_base
                stats = kb.get_stats()
                return jsonify({
                    "knowledge_base": stats,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "KnowledgeBase not available"}), 503
        except Exception as e:
            logger.error(f"Error getting knowledge base: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/knowledge/<strategy>', methods=['GET'])
    def get_learning_knowledge_strategy(strategy):
        """获取指定策略的知识"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'knowledge_base'):
                kb = scheduler.knowledge_base
                best = kb.get_best_practices(strategy, top_k=10)
                rule = kb.get_rule(strategy)
                return jsonify({
                    "strategy": strategy,
                    "best_practices": best,
                    "distilled_rule": rule,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "KnowledgeBase not available"}), 503
        except Exception as e:
            logger.error(f"Error getting strategy knowledge: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/performance', methods=['GET'])
    def get_learning_performance():
        """获取绩效反馈系统状态"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'performance_feedback'):
                pf = scheduler.performance_feedback
                summary = pf.get_summary()
                return jsonify({
                    "performance_feedback": summary,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "PerformanceFeedback not available"}), 503
        except Exception as e:
            logger.error(f"Error getting performance feedback: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/performance/<strategy>', methods=['GET'])
    def get_learning_performance_strategy(strategy):
        """获取指定策略的绩效评分与反馈"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'performance_feedback'):
                pf = scheduler.performance_feedback
                score = pf.get_score(strategy)
                feedback = pf.get_feedback(strategy)
                return jsonify({
                    "strategy": strategy,
                    "score": score,
                    "feedback": feedback,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "PerformanceFeedback not available"}), 503
        except Exception as e:
            logger.error(f"Error getting strategy performance: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/meta', methods=['GET'])
    def get_learning_meta():
        """获取元学习器状态"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'meta_learner'):
                ml = scheduler.meta_learner
                summary = ml.get_summary()
                return jsonify({
                    "meta_learner": summary,
                    "timestamp": datetime.now().isoformat(),
                })
            return jsonify({"error": "MetaLearner not available"}), 503
        except Exception as e:
            logger.error(f"Error getting meta learner: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/learning/health', methods=['GET'])
    def get_learning_health():
        """获取自适应学习系统整体健康状态"""
        try:
            scheduler = _get_scheduler()
            components = {}

            if scheduler:
                for comp_name in ['online_learner', 'parameter_adaptor', 'strategy_evolver',
                                 'market_regime_detector', 'knowledge_base',
                                 'performance_feedback', 'meta_learner']:
                    if hasattr(scheduler, comp_name):
                        comp = getattr(scheduler, comp_name)
                        components[comp_name] = {
                            "status": getattr(comp, 'get_status', lambda: 'unknown')(),
                        }

            return jsonify({
                "components": components,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting learning health: {e}")
            return jsonify({"error": str(e)}), 500
