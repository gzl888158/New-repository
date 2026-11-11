"""
Strategy manager routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: strategy lifecycle management, health monitoring, configuration, metrics.
"""
from flask import jsonify, request
from loguru import logger
from datetime import datetime


def register_routes(app):
    """Register strategy manager routes"""

    def _get_strategy_manager():
        """获取StrategyManager实例"""
        try:
            from orchestration.scheduler import TradingScheduler
            scheduler = getattr(app, '_scheduler', None)
            if scheduler and getattr(scheduler, 'strategy_manager', None):
                return scheduler.strategy_manager
        except Exception:
            pass

        try:
            from core.strategy_manager import get_strategy_manager
            from dashboard_api import load_config
            config = load_config()
            mgr = get_strategy_manager(config)
            if mgr and not mgr._strategy_instances:
                return None
            return mgr
        except Exception as e:
            logger.error(f"Failed to get strategy manager: {e}")
        return None

    # ═══════════════════════════════════════════════════════════════
    # 策略管理器 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/strategy_manager/status', methods=['GET'])
    def get_strategy_manager_status():
        """获取策略管理器完整状态"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503
            return jsonify(mgr.get_status())
        except Exception as e:
            logger.error(f"Error getting strategy manager status: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/lifecycle', methods=['GET'])
    def get_strategy_lifecycle_states():
        """获取所有策略生命周期状态"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            states = mgr.get_all_lifecycle_states()
            return jsonify({
                "lifecycle_states": states,
                "total_strategies": len(states),
                "active_count": sum(1 for s in states.values() if s.get('state') == 'running'),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting lifecycle states: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/health', methods=['GET'])
    def get_strategy_health():
        """获取所有策略健康状态"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            health = mgr.get_health_status()
            return jsonify({
                "health": health,
                "healthy_count": sum(1 for h in health.values() if h.get('healthy', False)),
                "total_count": len(health),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting strategy health: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/pause', methods=['POST'])
    def pause_strategy(name):
        """暂停策略"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            reason = request.get_json(silent=True).get('reason', 'Manual pause via dashboard')
            result = mgr.pause_strategy(name, reason=reason)
            return jsonify({
                "success": result,
                "strategy": name,
                "action": "pause",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error pausing strategy {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/resume', methods=['POST'])
    def resume_strategy(name):
        """恢复策略"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            result = mgr.resume_strategy(name)
            return jsonify({
                "success": result,
                "strategy": name,
                "action": "resume",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error resuming strategy {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/restart', methods=['POST'])
    def restart_strategy(name):
        """重启策略"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            reason = request.get_json(silent=True).get('reason', 'Manual restart via dashboard')
            result = mgr.restart_strategy(name, reason=reason)
            return jsonify({
                "success": result,
                "strategy": name,
                "action": "restart",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error restarting strategy {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/reinstate', methods=['POST'])
    def reinstate_strategy(name):
        """恢复策略到正常状态（从异常/降级状态）"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            result = mgr.reinstate_strategy(name)
            return jsonify({
                "success": result,
                "strategy": name,
                "action": "reinstate",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error reinstating strategy {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/stop', methods=['POST'])
    def stop_strategy(name):
        """停止策略"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            reason = request.get_json(silent=True).get('reason', 'Manual stop via dashboard')
            result = mgr.stop_strategy(name, reason=reason)
            return jsonify({
                "success": result,
                "strategy": name,
                "action": "stop",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error stopping strategy {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/config', methods=['GET'])
    def get_strategy_config(name):
        """获取策略配置"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            config = mgr.get_strategy_config(name)
            if not config:
                return jsonify({"error": f"Strategy {name} not found"}), 404

            return jsonify({
                "strategy": name,
                "config": config.to_dict() if hasattr(config, 'to_dict') else config,
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting strategy config {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/config', methods=['PUT'])
    def update_strategy_config(name):
        """更新策略配置（热重载）"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            new_config = request.get_json(silent=True)
            if not new_config:
                return jsonify({"error": "No configuration provided"}), 400

            result = mgr.update_strategy_config(name, new_config)
            return jsonify({
                "success": result,
                "strategy": name,
                "action": "config_update",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error updating strategy config {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/config/versions', methods=['GET'])
    def get_strategy_config_versions(name):
        """获取策略配置历史版本"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            versions = mgr.get_config_versions(name)
            return jsonify({
                "strategy": name,
                "versions": versions,
                "count": len(versions),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting config versions for {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/config/rollback', methods=['POST'])
    def rollback_strategy_config(name):
        """回滚策略配置到指定版本"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            data = request.get_json(silent=True)
            version_id = data.get('version_id') if data else None
            if not version_id:
                return jsonify({"error": "version_id required"}), 400

            result = mgr.rollback_config(name, version_id)
            return jsonify({
                "success": result,
                "strategy": name,
                "version_id": version_id,
                "action": "config_rollback",
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error rolling back config for {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/<name>/metrics', methods=['GET'])
    def get_strategy_metrics(name):
        """获取策略运行时指标"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            metrics = mgr.get_strategy_metrics(name)
            if not metrics:
                return jsonify({"error": f"Strategy {name} not found or no metrics available"}), 404

            return jsonify({
                "strategy": name,
                "metrics": {
                    "trades_total": metrics.trades_total,
                    "signals_generated": metrics.signals_generated,
                    "pnl_total": metrics.pnl_total,
                    "last_signal_time": metrics.last_signal_time,
                    "uptime_seconds": metrics.uptime_seconds,
                },
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting strategy metrics {name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/strategy_manager/all/metrics', methods=['GET'])
    def get_all_strategy_metrics():
        """获取所有策略运行时指标"""
        try:
            mgr = _get_strategy_manager()
            if not mgr:
                return jsonify({"error": "StrategyManager not available"}), 503

            all_metrics = mgr.collect_all_metrics()
            result = {}
            for name, metrics in all_metrics.items():
                result[name] = {
                    "trades_total": metrics.trades_total,
                    "signals_generated": metrics.signals_generated,
                    "pnl_total": metrics.pnl_total,
                    "last_signal_time": metrics.last_signal_time,
                    "uptime_seconds": metrics.uptime_seconds,
                }
            return jsonify({
                "strategies": result,
                "lifecycle_summary": mgr.get_all_lifecycle_states(),
                "timestamp": datetime.now().isoformat(),
            })
        except Exception as e:
            logger.error(f"Error getting all strategy metrics: {e}")
            return jsonify({"error": str(e)}), 500
