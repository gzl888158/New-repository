"""
Portfolio optimization routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
"""
from flask import jsonify, request
from loguru import logger


def _get_pf_optimizer():
    """获取策略组合优化器"""
    try:
        from core.portfolio_optimizer import get_portfolio_optimizer
        from dashboard_api import load_config
        global_config = load_config()
        return get_portfolio_optimizer(global_config)
    except Exception as e:
        logger.error(f"Failed to initialize PortfolioOptimizer: {e}")
        return None


def register_routes(app):
    """Register portfolio optimization routes"""

    @app.route('/api/portfolio/optimize', methods=['GET', 'POST'])
    def optimize_portfolio():
        """
        MPT 组合优化

        GET: 使用默认目标（max_sharpe）
        POST: 指定优化目标和约束
            {
                "objective": "max_sharpe",
                "constraints": {"fixed_weights": {"trend": 0.2}}
            }
        """
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            objective = None
            constraints = None

            if request.method == 'POST':
                data = request.get_json() or {}
                from core.portfolio_optimizer import OptimizationObjective
                obj_str = data.get("objective", "max_sharpe")
                try:
                    objective = OptimizationObjective(obj_str)
                except ValueError:
                    objective = None
                constraints = data.get("constraints")

            result = optimizer.optimize(objective=objective, constraints=constraints)
            if not result:
                return jsonify({"error": "Insufficient data for optimization"}), 400

            return jsonify(result.to_dict())
        except Exception as e:
            logger.error(f"Error optimizing portfolio: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/correlation', methods=['GET'])
    def get_portfolio_correlation():
        """获取策略相关性矩阵"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            corr = optimizer.compute_correlation_matrix()
            return jsonify(corr.to_dict())
        except Exception as e:
            logger.error(f"Error computing correlation: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/var', methods=['GET'])
    def get_portfolio_var():
        """
        获取组合 VaR/CVaR 风险度量

        Query params:
            method: historical / parametric
            confidence: 0.95 / 0.99
        """
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            method = request.args.get("method", "historical")
            confidence = float(request.args.get("confidence", 0.95))

            result = optimizer.compute_var(method=method, confidence=confidence)
            all_results = {k: v.to_dict() for k, v in optimizer._last_var.items()}

            return jsonify({
                "requested": result.to_dict(),
                "all": all_results,
            })
        except Exception as e:
            logger.error(f"Error computing VaR: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/attribution', methods=['GET'])
    def get_portfolio_attribution():
        """获取绩效归因分析"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            attr = optimizer.compute_attribution()
            return jsonify(attr.to_dict())
        except Exception as e:
            logger.error(f"Error computing attribution: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/combos', methods=['GET'])
    def list_portfolio_combos():
        """列出所有策略组合模板"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            regime_str = request.args.get("regime")
            from core.portfolio_optimizer import ComboMarketRegime
            regime = None
            if regime_str:
                try:
                    regime = ComboMarketRegime(regime_str)
                except ValueError:
                    pass

            combos = optimizer.list_combos(regime)
            return jsonify({
                "combos": [c.to_dict() for c in combos],
                "count": len(combos),
            })
        except Exception as e:
            logger.error(f"Error listing combos: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/combos/recommend', methods=['GET'])
    def recommend_portfolio_combo():
        """
        根据市场状态推荐策略组合

        Query params:
            regime: trending_up / ranging / high_volatility / trending_down
            capital: 当前资金量
        """
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            regime_str = request.args.get("regime", "all")
            capital = request.args.get("capital", type=float)

            from core.portfolio_optimizer import ComboMarketRegime
            try:
                regime = ComboMarketRegime(regime_str)
            except ValueError:
                regime = ComboMarketRegime.ALL

            recommendations = optimizer.recommend_combo(regime, capital)
            return jsonify({
                "regime": regime.value,
                "capital": capital,
                "recommendations": recommendations[:3],
            })
        except Exception as e:
            logger.error(f"Error recommending combo: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/combos/apply', methods=['POST'])
    def apply_portfolio_combo():
        """
        应用策略组合模板

        Body: {"combo_id": "trend_focused"}
        """
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            data = request.get_json() or {}
            combo_id = data.get("combo_id", "")
            if not combo_id:
                return jsonify({"error": "combo_id is required"}), 400

            result = optimizer.apply_combo(combo_id)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Error applying combo: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/stress_test', methods=['GET'])
    def portfolio_stress_test():
        """执行组合压力测试"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            results = optimizer.stress_test()
            return jsonify({
                "scenarios": results,
                "count": len(results),
            })
        except Exception as e:
            logger.error(f"Error in stress test: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/capital_efficiency', methods=['GET'])
    def portfolio_capital_efficiency():
        """
        资金效率最大化分析

        Query params:
            capital: 总资金
            max_leverage: 最大杠杆
        """
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            capital = request.args.get("capital", 0, type=float)
            max_leverage = request.args.get("max_leverage", 3.0, type=float)

            if capital <= 0:
                # 尝试从配置获取
                from dashboard_api import load_config
                cfg = load_config()
                capital = cfg.get("trading", {}).get("total_capital", 10000.0)

            result = optimizer.maximize_capital_efficiency(capital, max_leverage)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Error in capital efficiency: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/health', methods=['GET'])
    def portfolio_health_check():
        """组合级健康检查"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            health = optimizer.health_check()
            return jsonify(health)
        except Exception as e:
            logger.error(f"Error in health check: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/summary', methods=['GET'])
    def portfolio_summary():
        """获取组合管理完整摘要"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            summary = optimizer.get_summary()
            return jsonify(summary)
        except Exception as e:
            logger.error(f"Error getting summary: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/portfolio/performances', methods=['GET'])
    def get_all_strategy_performances():
        """获取所有策略绩效数据"""
        try:
            optimizer = _get_pf_optimizer()
            if not optimizer:
                return jsonify({"error": "PortfolioOptimizer not available"}), 503

            perfs = optimizer.get_all_performances()
            return jsonify({"strategies": perfs, "count": len(perfs)})
        except Exception as e:
            logger.error(f"Error getting performances: {e}")
            return jsonify({"error": str(e)}), 500
