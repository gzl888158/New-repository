"""
Dynamic allocation routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: allocation plan, pools, strategies, streaks, compute, health check.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def register_routes(app):
    """Register dynamic allocation routes"""

    def load_config():
        """加载配置（从 dashboard_api 导入）"""
        try:
            from dashboard_api import load_config as _orig_load_config
            return _orig_load_config()
        except Exception:
            return {}

    def _get_scheduler_attr(attr_name: str):
        """安全获取全局调度器属性"""
        try:
            from dashboard_api import _get_scheduler_attr as _orig_get_scheduler_attr
            return _orig_get_scheduler_attr(attr_name)
        except Exception:
            return None

    def _get_dynamic_allocator():
        """获取动态资金分配引擎"""
        try:
            from risk.dynamic_allocator import get_dynamic_allocator
            global_config = load_config()
            return get_dynamic_allocator(global_config)
        except Exception as e:
            logger.error(f"Failed to get DynamicAllocator: {e}")
            return None

    # ═══════════════════════════════════════════════════════════════
    # 动态资金分配 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/allocation/dynamic/plan', methods=['GET'])
    def get_dynamic_allocation_plan():
        """
        获取动态资金分配方案

        返回完整的三级资金池状态、策略分配、Kelly 指标、
        权重变化、闲置资金、资金效率等。
        """
        try:
            allocator = _get_dynamic_allocator()
            if not allocator:
                return jsonify({"error": "DynamicAllocator not available"}), 503

            plan = allocator.get_last_plan()
            if not plan:
                return jsonify({"error": "No allocation plan computed yet"}), 404

            return jsonify(plan)
        except Exception as e:
            logger.error(f"Error getting dynamic allocation plan: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/allocation/dynamic/pools', methods=['GET'])
    def get_dynamic_allocation_pools():
        """获取三级资金池状态（底仓/加仓/风控隔离）"""
        try:
            allocator = _get_dynamic_allocator()
            if not allocator:
                return jsonify({"error": "DynamicAllocator not available"}), 503

            pools = allocator.get_pool_status()
            return jsonify({"pools": pools, "timestamp": datetime.now().isoformat()})
        except Exception as e:
            logger.error(f"Error getting pool status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/allocation/dynamic/strategies', methods=['GET'])
    def get_dynamic_allocation_strategies():
        """获取各策略资金分配详情（含Kelly、优先级、冻结状态）"""
        try:
            allocator = _get_dynamic_allocator()
            if not allocator:
                return jsonify({"error": "DynamicAllocator not available"}), 503

            allocations = allocator.get_strategy_allocations()
            return jsonify({"strategy_allocations": allocations, "timestamp": datetime.now().isoformat()})
        except Exception as e:
            logger.error(f"Error getting strategy allocations: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/allocation/dynamic/streaks', methods=['GET'])
    def get_dynamic_allocation_streaks():
        """获取策略连续盈亏检测（触发增减配建议）"""
        try:
            from risk.allocation_agent import AllocationAgent
            # 通过全局调度器获取 allocation_agent 实例
            agent = _get_scheduler_attr("allocation_agent")
            if not agent:
                return jsonify({"error": "AllocationAgent not available"}), 503

            # 收集策略指标
            strategy_metrics = {}
            for name in agent._strategy_names:
                m = agent._get_strategy_metrics(name)
                m["consecutive_wins"] = agent._get_consecutive_count(name, "win")
                m["consecutive_losses"] = agent._get_consecutive_count(name, "loss")
                strategy_metrics[name] = m

            allocator = _get_dynamic_allocator()
            if allocator:
                streaks = allocator.check_consecutive_streaks(strategy_metrics)
            else:
                streaks = {"error": "DynamicAllocator not available"}

            return jsonify({"streaks": streaks, "timestamp": datetime.now().isoformat()})
        except Exception as e:
            logger.error(f"Error getting streaks: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/allocation/dynamic/compute', methods=['POST'])
    def compute_dynamic_allocation():
        """
        手动触发动态资金分配计算

        POST body 可选:
            {
                "market_regime": "ranging",
                "total_equity": 5000,
                "total_capital": 5000
            }
        """
        try:
            allocator = _get_dynamic_allocator()
            if not allocator:
                return jsonify({"error": "DynamicAllocator not available"}), 503

            data = request.get_json() or {}

            # 市场状态
            regime_str = data.get("market_regime", "unknown")
            try:
                from risk.dynamic_allocator import MarketRegime
                regime = MarketRegime(regime_str)
            except ValueError:
                regime = MarketRegime.UNKNOWN

            # 从 AllocationAgent 获取指标
            agent = _get_scheduler_attr("allocation_agent")
            strategy_names = [
                "grid", "trend", "scalping", "arbitrage", "spot_grid", "spot_martingale"
            ]
            strategy_metrics = {}
            if agent:
                for name in strategy_names:
                    m = agent._get_strategy_metrics(name)
                    m["consecutive_wins"] = agent._get_consecutive_count(name, "win")
                    m["consecutive_losses"] = agent._get_consecutive_count(name, "loss")
                    m["volatility_30d"] = agent._compute_30d_volatility(name)
                    strategy_metrics[name] = m

            import asyncio
            total_equity = data.get("total_equity", 5000)
            total_capital = data.get("total_capital", total_equity)

            loop = asyncio.new_event_loop()
            plan = loop.run_until_complete(
                allocator.compute_allocation_plan(
                    total_capital=total_capital,
                    total_equity=total_equity,
                    strategy_names=strategy_names,
                    strategy_metrics=strategy_metrics,
                    market_regime=regime,
                    current_weights=None,
                )
            )
            loop.close()

            return jsonify({
                "success": True,
                "plan": plan.to_dict(),
            })
        except Exception as e:
            logger.error(f"Error computing dynamic allocation: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/allocation/dynamic/health', methods=['GET'])
    def dynamic_allocation_health():
        """动态资金分配健康检查"""
        try:
            allocator = _get_dynamic_allocator()
            if not allocator:
                return jsonify({"status": "unavailable"}), 503

            plan = allocator.get_last_plan()
            if not plan:
                return jsonify({"status": "no_plan", "message": "No allocation plan computed yet"})

            return jsonify({
                "status": "ok",
                "capital_efficiency": plan.get("capital_efficiency", 0),
                "idle_cash": plan.get("idle_cash", 0),
                "frozen_strategies": sum(
                    1 for v in plan.get("strategy_allocations", {}).values()
                    if v.get("is_frozen")
                ),
                "warnings": plan.get("warnings", []),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error in allocation health check: {e}")
            return jsonify({"error": str(e)}), 500
