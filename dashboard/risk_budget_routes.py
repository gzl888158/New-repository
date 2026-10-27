"""
Risk budget routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: risk decomposition, risk parity, RAPM, budget planning, correlation analysis.
"""
import os
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def load_config():
    """加载配置（从 dashboard_api 导入）"""
    try:
        from dashboard_api import load_config as _orig_load_config
        return _orig_load_config()
    except Exception:
        return {}


def _get_scheduler_attr(attr_name: str):
    """安全获取全局调度器属性（从 dashboard_api 导入）"""
    try:
        from dashboard_api import _get_scheduler_attr as _orig_get_scheduler_attr
        return _orig_get_scheduler_attr(attr_name)
    except Exception:
        return None


def register_routes(app):
    """Register risk budget routes"""

    # ============================================================
    # 风险预算 API — RiskBudgetEngine 风险分解 / 风险平价 / RAPM
    # ============================================================

    def _get_risk_budget_engine():
        """获取风险预算引擎"""
        try:
            from risk.risk_budget_engine import get_risk_budget_engine
            global_config = load_config()
            return get_risk_budget_engine(global_config)
        except Exception as e:
            logger.error(f"Failed to get RiskBudgetEngine: {e}")
            return None


    def _get_intelligent_decision_engine():
        """获取智能决策引擎"""
        try:
            from decision.intelligent_decision_engine import get_intelligent_decision_engine
            global_config = load_config()
            return get_intelligent_decision_engine(global_config)
        except Exception as e:
            logger.error(f"Failed to get IntelligentDecisionEngine: {e}")
            return None


    @app.route('/api/risk_budget/plan', methods=['GET'])
    def get_risk_budget_plan():
        """
        获取完整风险预算分配方案

        返回：
          - 策略风险预算（budget_pct, budget_amount, consumed, remaining, utilization）
          - 风险分解（VaR95/VaR99/CVaR95, MRC/CRC/RC%）
          - 风险调整绩效（Sharpe/Sortino/Calmar/RoMAD）
          - 动态调整触发
          - 建议与警告
        """
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            plan = engine.get_last_plan()
            if not plan:
                return jsonify({"error": "No risk budget plan computed yet"}), 404

            return jsonify(plan)
        except Exception as e:
            logger.error(f"Error getting risk budget plan: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/utilization', methods=['GET'])
    def get_risk_budget_utilization():
        """获取风险利用率摘要（总体 + 各策略）"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            utilization = engine.get_risk_utilization()
            return jsonify(utilization)
        except Exception as e:
            logger.error(f"Error getting risk utilization: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/decomposition', methods=['GET'])
    def get_risk_budget_decomposition():
        """获取风险分解详情（VaR/CVaR/分散化比率/MRC/CRC）"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            decomposition = engine.get_risk_decomposition()
            return jsonify(decomposition)
        except Exception as e:
            logger.error(f"Error getting risk decomposition: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/rapm', methods=['GET'])
    def get_risk_budget_rapm():
        """获取风险调整绩效排名（RAPM: Sharpe/Sortino/Calmar 综合评分）"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            ranking = engine.get_rapm_ranking()
            return jsonify({"ranking": ranking, "timestamp": datetime.now().isoformat()})
        except Exception as e:
            logger.error(f"Error getting RAPM ranking: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/compute', methods=['POST'])
    def compute_risk_budget():
        """
        手动触发风险预算计算

        POST body:
            {
                "total_equity": 5000,
                "market_regime": "ranging",
                "strategy_names": ["scalping", "trend", "grid", "arbitrage"]
            }
        """
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            data = request.get_json() or {}
            total_equity = data.get("total_equity", 5000)
            market_regime = data.get("market_regime", "unknown")
            strategy_names = data.get("strategy_names", ["scalping", "trend", "grid", "arbitrage"])

            # 从 AllocationAgent 获取策略指标
            agent = _get_scheduler_attr("allocation_agent")
            strategy_metrics = {}
            if agent:
                for name in strategy_names:
                    m = agent._get_strategy_metrics(name)
                    m["consecutive_losses"] = agent._get_consecutive_count(name, "loss")
                    m["annualized_return"] = m.get("total_pnl", 0) / max(total_equity, 1)
                    strategy_metrics[name] = m

            import asyncio
            loop = asyncio.new_event_loop()
            plan = loop.run_until_complete(
                engine.compute_risk_budget_plan(
                    total_equity=total_equity,
                    strategy_names=strategy_names,
                    strategy_metrics=strategy_metrics,
                    current_risk_consumed=None,
                    market_regime=market_regime,
                )
            )
            loop.close()

            return jsonify({
                "success": True,
                "plan": plan.to_dict(),
            })
        except Exception as e:
            logger.error(f"Error computing risk budget: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/check_trade', methods=['POST'])
    def check_trade_risk_budget():
        """
        交易前风险预算校验

        POST body:
            {
                "strategy_name": "scalping",
                "trade_var": 50,
                "total_equity": 5000
            }
        """
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            data = request.get_json() or {}
            strategy_name = data.get("strategy_name", "")
            trade_var = data.get("trade_var", 0)
            total_equity = data.get("total_equity", 5000)

            import asyncio
            loop = asyncio.new_event_loop()
            approved, reason, details = loop.run_until_complete(
                engine.check_trade_risk_budget(strategy_name, trade_var, total_equity)
            )
            loop.close()

            return jsonify({
                "approved": approved,
                "reason": reason,
                "details": details,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error checking trade risk: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/rebalance', methods=['POST'])
    def rebalance_risk_budgets():
        """
        手动触发风险预算再平衡
        """
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            agent = _get_scheduler_attr("allocation_agent")
            strategy_metrics = {}
            if agent:
                for name in agent._strategy_names:
                    m = agent._get_strategy_metrics(name)
                    strategy_metrics[name] = m

            total_equity = 5000
            try:
                if agent and hasattr(agent, 'account_manager'):
                    total_equity = agent.account_manager.get_total_equity()
            except Exception:
                pass

            import asyncio
            loop = asyncio.new_event_loop()
            result = loop.run_until_complete(
                engine.rebalance_risk_budgets(strategy_metrics, total_equity)
            )
            loop.close()

            return jsonify(result)
        except Exception as e:
            logger.error(f"Error rebalancing risk budgets: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/health', methods=['GET'])
    def risk_budget_health():
        """风险预算引擎健康检查"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"status": "unavailable"}), 503

            plan = engine.get_last_plan()
            if not plan:
                return jsonify({"status": "no_plan", "message": "No plan computed yet"})

            # 增强健康检查：包含新功能状态
            health_data = {
                "status": "ok",
                "overall_utilization": plan.get("overall_utilization", 0),
                "exhausted": plan.get("exhausted_strategies", []),
                "diversification_ratio": plan.get("diversification_ratio", 0),
                "warnings": plan.get("warnings", []),
                "recommendations": plan.get("recommendations", []),
                "timestamp": datetime.now().isoformat(),
            }

            # Var回测状态
            var_bt = engine.get_var_backtest()
            if "error" not in var_bt:
                health_data["var_backtest"] = var_bt

            # 币种集中度状态
            symbol_conc = engine.get_symbol_concentration()
            if symbol_conc:
                critical_syms = [s for s, d in symbol_conc.items() if d.get("warning_level") == "critical"]
                health_data["symbol_concentration_alerts"] = len(critical_syms)

            # 漂移告警
            drift = engine.get_budget_drift()
            drift_alerts = [n for n, d in drift.items() if d.get("alert")]
            health_data["drift_alerts"] = len(drift_alerts)

            return jsonify(health_data)
        except Exception as e:
            logger.error(f"Error in risk budget health: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/symbol_concentration', methods=['GET'])
    def get_symbol_concentration():
        """获取币种级风险集中度监控"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            concentration = engine.get_symbol_concentration()
            return jsonify({
                "symbols": concentration,
                "over_limit": [
                    sym for sym, d in concentration.items()
                    if d.get("is_over")
                ],
                "total_symbols": len(concentration),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting symbol concentration: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/leverage_caps', methods=['GET'])
    def get_leverage_caps():
        """获取策略级动态杠杆上限"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            caps = engine.get_leverage_caps()
            plan = engine.get_last_plan()

            # 附带风险预算上下文
            details = {}
            if plan:
                for name, cap in caps.items():
                    sb = plan.get("strategy_budgets", {}).get(name, {})
                    details[name] = {
                        "leverage_cap": cap,
                        "budget_pct": sb.get("budget_pct", 0),
                        "ann_volatility": sb.get("ann_volatility", sb.get("volatility_30d", 0)),
                        "utilization_pct": sb.get("utilization_pct", 0),
                    }

            return jsonify({
                "lever_age_caps": caps,
                "details": details,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting leverage caps: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/correlation_report', methods=['GET'])
    def get_correlation_risk_report():
        """获取风险预算引擎中的相关性风险报告"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            report = engine.get_correlation_risk_report()
            return jsonify(report)
        except Exception as e:
            logger.error(f"Error getting correlation risk report: {e}")
            return jsonify({"error": str(e)}), 500


    # ============================================================
    # 策略协同系统 API — 信号聚合、熔断联动、健康监控
    # ============================================================

    @app.route('/api/coordination/signal_hub', methods=['GET'])
    def get_signal_hub_status():
        """获取信号聚合中心状态"""
        try:
            hub = _get_scheduler_attr("signal_hub")
            if not hub:
                return jsonify({"error": "SignalAggregationHub not available"}), 503

            summary = hub.get_summary()
            return jsonify(summary)
        except Exception as e:
            logger.error(f"Error getting signal hub status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/coordination/signal_hub/<symbol>', methods=['GET'])
    def get_signal_consensus(symbol):
        """获取指定币种的信号共识"""
        try:
            hub = _get_scheduler_attr("signal_hub")
            if not hub:
                return jsonify({"error": "SignalAggregationHub not available"}), 503

            import asyncio
            loop = asyncio.new_event_loop()
            consensus = loop.run_until_complete(hub.compute_consensus(symbol.upper()))
            loop.close()
            return jsonify(consensus)
        except Exception as e:
            logger.error(f"Error getting signal consensus: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/coordination/breaker', methods=['GET'])
    def get_breaker_status():
        """获取熔断联动器状态"""
        try:
            linker = _get_scheduler_attr("breaker_linker")
            if not linker:
                return jsonify({"error": "CircuitBreakerLinker not available"}), 503

            import asyncio
            loop = asyncio.new_event_loop()
            state = loop.run_until_complete(linker.get_breaker_state())
            loop.close()
            return jsonify(state)
        except Exception as e:
            logger.error(f"Error getting breaker status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/coordination/health', methods=['GET'])
    def get_health_monitor_report():
        """获取策略健康监控报告"""
        try:
            monitor = _get_scheduler_attr("health_monitor")
            if not monitor:
                return jsonify({"error": "StrategyHealthMonitor not available"}), 503

            import asyncio
            loop = asyncio.new_event_loop()
            report = loop.run_until_complete(monitor.get_health_report())
            loop.close()
            return jsonify(report)
        except Exception as e:
            logger.error(f"Error getting health report: {e}")
            return jsonify({"error": str(e)}), 500


    # ============================================================
    # 组合再平衡 API
    # ============================================================

    @app.route('/api/rebalance/status', methods=['GET'])
    def get_rebalance_status():
        """获取组合再平衡器状态"""
        try:
            rebalancer = _get_scheduler_attr("portfolio_rebalancer")
            if not rebalancer:
                return jsonify({"error": "PortfolioRebalancer not available"}), 503

            # 获取当前权重和目标权重
            current_weights = {}
            target_weights = {}
            total_equity = 5000

            agent = _get_scheduler_attr("allocation_agent")
            if agent:
                for name in getattr(agent, '_strategy_names', []):
                    current_weights[name] = agent._get_strategy_metrics(name).get("position_pct", 0)
                    target_weights[name] = agent._get_strategy_metrics(name).get("target_weight", 0)

            try:
                if agent and hasattr(agent, 'account_manager'):
                    total_equity = agent.account_manager.get_total_equity()
            except Exception:
                pass

            import asyncio
            loop = asyncio.new_event_loop()
            check = loop.run_until_complete(
                rebalancer.check_rebalance_needed(current_weights, target_weights)
            )
            loop.close()

            return jsonify(check)
        except Exception as e:
            logger.error(f"Error getting rebalance status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/diversification/metrics', methods=['GET'])
    def get_diversification_metrics():
        """获取分散化优化指标"""
        try:
            div_optimizer = _get_scheduler_attr("diversification_optimizer")
            if not div_optimizer:
                return jsonify({"error": "DiversificationOptimizer not available"}), 503

            strategy_returns = {}
            # 从相关性分析器获取收益率数据
            corr = _get_scheduler_attr("strategy_correlation")
            if corr:
                strategy_returns = getattr(corr, '_returns', {})

            import asyncio
            loop = asyncio.new_event_loop()

            if strategy_returns:
                result = loop.run_until_complete(
                    div_optimizer.optimize(strategy_returns, method="max_sharpe")
                )
                loop.close()
                return jsonify({
                    "weights": result.weights,
                    "sharpe_ratio": result.sharpe_ratio,
                    "diversification_ratio": result.diversification_ratio,
                    "effective_n": result.effective_n,
                    "expected_return": result.expected_return,
                    "expected_risk": result.expected_risk,
                    "timestamp": datetime.now().isoformat(),
                })
            else:
                loop.close()
                return jsonify({"status": "no_return_data", "message": "No strategy return data available yet"})
        except Exception as e:
            logger.error(f"Error getting diversification metrics: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/budget_drift', methods=['GET'])
    def get_budget_drift():
        """获取风险预算漂移追踪"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            drift = engine.get_budget_drift()
            alerts = [name for name, d in drift.items() if d.get("alert")]

            return jsonify({
                "drift": drift,
                "alert_count": len(alerts),
                "alerts": alerts,
                "summary": {
                    "expanding": len([d for d in drift.values() if d.get("direction") == "expanding"]),
                    "contracting": len([d for d in drift.values() if d.get("direction") == "contracting"]),
                    "stable": len([d for d in drift.values() if d.get("direction") == "stable"]),
                },
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting budget drift: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/budget_trend', methods=['GET'])
    def get_budget_trend():
        """获取预算使用趋势预测"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            trend = engine.get_budget_trend()
            return jsonify(trend)
        except Exception as e:
            logger.error(f"Error getting budget trend: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/var_backtest', methods=['GET'])
    def get_var_backtest():
        """获取VaR回测结果"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            backtest = engine.get_var_backtest()
            return jsonify(backtest)
        except Exception as e:
            logger.error(f"Error getting VaR backtest: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/risk_budget/snapshots', methods=['GET'])
    def get_risk_budget_snapshots():
        """获取风险预算历史快照"""
        try:
            engine = _get_risk_budget_engine()
            if not engine:
                return jsonify({"error": "RiskBudgetEngine not available"}), 503

            limit = request.args.get('limit', 50, type=int)
            snapshots = engine.get_historical_snapshots(limit=limit)

            # 计算趋势摘要
            trend_summary = {}
            if len(snapshots) >= 3:
                first = snapshots[0]
                last = snapshots[-1]
                trend_summary = {
                    "utilization_change": round(last.get("overall_utilization", 0) - first.get("overall_utilization", 0), 4),
                    "var_95_change": round(last.get("var_95", 0) - first.get("var_95", 0), 2),
                    "diversification_change": round(last.get("diversification_ratio", 0) - first.get("diversification_ratio", 0), 4),
                }

            return jsonify({
                "count": len(snapshots),
                "snapshots": snapshots,
                "trend_summary": trend_summary,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting risk budget snapshots: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route('/api/risk_budget/status', methods=['GET'])
    def get_risk_budget_status():
        """获取风险预算状态（从 AdaptiveController 持久化的状态文件读取）"""
        try:
            state_path = "./data/risk_budget_state.json"
            if os.path.exists(state_path):
                with open(state_path, "r", encoding="utf-8") as f:
                    import json
                    state = json.load(f)
                # 检查时效性
                last_update = state.get("last_update", "")
                from datetime import datetime as dt
                if last_update:
                    last_dt = dt.fromisoformat(last_update)
                    age = (dt.now() - last_dt).total_seconds()
                    state["status_age_seconds"] = age
                    state["process_running"] = age < 120
                else:
                    state["process_running"] = False
                    state["status_age_seconds"] = 999
                return jsonify(state)
            else:
                return jsonify({
                    "enabled": False,
                    "error": "risk_budget_state.json not found - trading system may not be running",
                    "process_running": False,
                })
        except Exception as e:
            logger.error(f"Error reading risk budget status: {e}")
            return jsonify({"error": str(e)}), 500


