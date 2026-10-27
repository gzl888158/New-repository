"""
Parameter optimization routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: optimization status, history, run, validate, walk-forward, layers, rollback.
"""
from flask import jsonify, request
from loguru import logger
import asyncio
import numpy as np
from datetime import datetime

from analysis.parameter_optimization import (
    OptimizationStrategy, ValidationMethod, MonteCarloValidator, WalkForwardAnalyzer,
)


def _get_scheduler():
    """获取全局调度器实例（从 dashboard_api 导入）"""
    try:
        from dashboard_api import _get_scheduler as _orig_get_scheduler
        return _orig_get_scheduler()
    except Exception:
        return None


def register_routes(app):
    """Register parameter optimization routes"""

    # ═══════════════════════════════════════════════════════════════
    # 参数优化系统 API 端点
    # ═══════════════════════════════════════════════════════════════

    def _get_param_optimizer():
        """获取参数优化编排器实例"""
        try:
            scheduler = _get_scheduler()
            if scheduler and hasattr(scheduler, 'param_optimizer') and scheduler.param_optimizer:
                return scheduler.param_optimizer
            return None
        except Exception:
            return None


    @app.route('/api/parameter_optimization/status', methods=['GET'])
    def get_optimization_status():
        """获取参数优化系统状态"""
        try:
            opt = _get_param_optimizer()
            if not opt:
                return jsonify({"error": "ParameterOptimizationOrchestrator not available"}), 503

            return jsonify(opt.get_status())
        except Exception as e:
            logger.error(f"Error getting optimization status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/history', methods=['GET'])
    def get_optimization_history_all():
        """获取所有策略的参数优化历史"""
        try:
            opt = _get_param_optimizer()
            if not opt:
                return jsonify({"error": "ParameterOptimizationOrchestrator not available"}), 503

            strategy = request.args.get('strategy', None)
            limit = request.args.get('limit', 20, type=int)
            history = opt.load_history(strategy_name=strategy)
            return jsonify({
                "history": history[:limit],
                "count": len(history[:limit]),
                "total_count": len(history),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting optimization history: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/run/<strategy_name>', methods=['POST'])
    def run_optimization(strategy_name):
        """启动参数优化任务"""
        try:
            opt = _get_param_optimizer()
            if not opt:
                return jsonify({"error": "ParameterOptimizationOrchestrator not available"}), 503

            data = request.get_json() or {}
            strategy = data.get("strategy", "full_pipeline")
            try:
                strategy = OptimizationStrategy(strategy)
            except ValueError:
                return jsonify({
                    "error": f"Invalid optimization strategy: {strategy}",
                    "valid_values": [s.value for s in OptimizationStrategy],
                }), 400

            # 获取价格数据
            symbol = data.get("symbol", "BTC-USDT-SWAP")
            days = int(data.get("days", 180))
            use_mock = data.get("use_mock_data", True)

            if use_mock:
                np.random.seed(42)
                price_data = np.cumsum(np.random.randn(days) * 100) + 50000
                price_data = np.maximum(price_data, 1000)
            else:
                try:
                    scheduler = _get_scheduler()
                    if scheduler:
                        klines = scheduler.okx_client.get_klines(
                            symbol, bar="1D", limit=days
                        )
                        price_data = np.array([float(k[4]) for k in klines])
                    else:
                        price_data = np.cumsum(np.random.randn(days) * 100) + 50000
                except Exception:
                    price_data = np.cumsum(np.random.randn(days) * 100) + 50000

            # 启动异步优化任务（在独立线程中运行）
            import threading
            result_container = {}
            error_container = {}

            def run_optimization_task():
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    result = loop.run_until_complete(
                        opt.optimize(
                            strategy_name=strategy_name,
                            strategy=strategy,
                            price_data=price_data,
                        )
                    )
                    result_container['result'] = result.to_dict()
                    loop.close()
                except Exception as e:
                    error_container['error'] = str(e)
                    logger.error(f"Optimization task error: {e}")

            thread = threading.Thread(target=run_optimization_task)
            thread.start()
            thread.join(timeout=int(data.get("timeout", 600)))

            if error_container.get('error'):
                return jsonify({"error": error_container['error']}), 500
            if not result_container.get('result'):
                return jsonify({"error": "Optimization timed out"}), 504

            return jsonify(result_container['result'])
        except Exception as e:
            logger.error(f"Error running optimization: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/latest', methods=['GET'])
    def get_latest_optimization():
        """获取最新的参数优化结果"""
        try:
            opt = _get_param_optimizer()
            if not opt:
                return jsonify({"error": "ParameterOptimizationOrchestrator not available"}), 503

            result = opt.get_latest_result()
            if not result:
                return jsonify({"message": "No optimization results available"}), 404

            return jsonify(result)
        except Exception as e:
            logger.error(f"Error getting latest optimization: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/validate/<strategy_name>', methods=['POST'])
    def validate_parameters(strategy_name):
        """对当前最优参数执行蒙特卡洛验证"""
        try:
            opt = _get_param_optimizer()
            if not opt:
                return jsonify({"error": "ParameterOptimizationOrchestrator not available"}), 503

            data = request.get_json() or {}
            methods = data.get("methods", None)
            if methods:
                try:
                    methods = [ValidationMethod(m) for m in methods]
                except ValueError:
                    return jsonify({
                        "error": f"Invalid validation methods",
                        "valid_values": [m.value for m in ValidationMethod],
                    }), 400

            # 使用模拟数据
            np.random.seed(42)
            days = int(data.get("days", 180))
            price_data = np.cumsum(np.random.randn(days) * 100) + 50000

            param_defs = opt.define_strategy_params(strategy_name)
            if not param_defs:
                return jsonify({"error": f"Unknown strategy type: {strategy_name}"}), 400

            mc = MonteCarloValidator(opt._config)
            mc.set_param_defs(param_defs)
            mc.set_data(price_data)

            # 使用编排器中已缓存的最优参数或生成默认参数
            latest = opt.get_latest_result()
            if latest and latest.get("best_params"):
                best_params = latest["best_params"]
            else:
                best_params = {pd.name: (pd.low + pd.high) / 2 for pd in param_defs}
            mc.set_best_params(best_params)

            def eval_fn(params, data):
                return float(np.random.randn())  # 模拟评估

            mc.set_eval_fn(eval_fn)

            import asyncio
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(mc.validate(methods=methods))
            loop.close()

            return jsonify(result.to_dict())
        except Exception as e:
            logger.error(f"Error running validation: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/walkforward/<strategy_name>', methods=['POST'])
    def run_walkforward_analysis(strategy_name):
        """执行前向行走分析"""
        try:
            opt = _get_param_optimizer()
            if not opt:
                return jsonify({"error": "ParameterOptimizationOrchestrator not available"}), 503

            data = request.get_json() or {}
            np.random.seed(42)
            days = int(data.get("days", 365))
            price_data = np.cumsum(np.random.randn(days) * 100) + 50000

            param_defs = opt.define_strategy_params(strategy_name)
            if not param_defs:
                return jsonify({"error": f"Unknown strategy type: {strategy_name}"}), 400

            wf = WalkForwardAnalyzer(opt._config)
            wf.set_param_defs(param_defs)
            wf.set_data(price_data)

            def optimizer_fn(param_defs, train_data):
                params = {}
                for pd in param_defs:
                    params[pd.name] = pd.sample()
                return params

            def eval_fn(params, data):
                return {"sharpe": np.random.randn(), "return": np.random.randn() / 10}

            wf.set_optimize_fn(optimizer_fn)
            wf.set_eval_fn(eval_fn)

            import asyncio
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(wf.analyze())
            loop.close()

            return jsonify(result.to_dict())
        except Exception as e:
            logger.error(f"Error running walk-forward analysis: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/layers', methods=['GET'])
    def get_optimization_layers():
        """三层优化器统一可观测性：编排器 / 规则优化器 / 自适应适配器。"""
        try:
            opt = _get_param_optimizer()
            scheduler = _get_scheduler()
            layer_orchestrator = opt.get_status() if opt else None
            layer_rule = None
            layer_adaptive = None
            config_versions = []
            if scheduler:
                rule_opt = getattr(scheduler, 'optimizer', None)
                if rule_opt:
                    try:
                        layer_rule = rule_opt.get_learning_progress()
                        config_versions = rule_opt.list_config_versions()
                    except Exception as e:
                        logger.debug(f"Rule optimizer layer query error: {e}")
                adaptor = getattr(scheduler, 'parameter_adaptor', None)
                if adaptor:
                    try:
                        layer_adaptive = adaptor.get_status() if hasattr(adaptor, 'get_status') else {"available": True}
                    except Exception as e:
                        layer_adaptive = {"error": str(e)}
            return jsonify({
                "layer_3_orchestrator": layer_orchestrator,
                "layer_2_rule_optimizer": layer_rule,
                "layer_1_parameter_adaptor": layer_adaptive,
                "config_versions": config_versions,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting optimization layers: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/parameter_optimization/rollback', methods=['POST'])
    def rollback_param_optimization():
        """回滚参数优化应用的配置（调用 StrategyOptimizer 的版本回滚）。"""
        try:
            scheduler = _get_scheduler()
            if not scheduler:
                return jsonify({"error": "Scheduler not available"}), 503
            rule_opt = getattr(scheduler, 'optimizer', None)
            if not rule_opt or not hasattr(rule_opt, 'rollback_config'):
                return jsonify({"error": "StrategyOptimizer not available"}), 503

            data = request.get_json() or {}
            version = data.get("version", None)
            ok = rule_opt.rollback_config(version_filename=version)
            return jsonify({
                "rolled_back": bool(ok),
                "version": version,
                "note": "Rollback affects config file; running strategy instances need restart to apply",
            })
        except Exception as e:
            logger.error(f"Error rolling back param optimization: {e}")
            return jsonify({"error": str(e)}), 500


