"""
Strategy loader routes for dashboard API.

Extracted from dashboard_api.py to reduce God Object complexity.
Includes: strategy discovery, validation, loading reports, stats, reload, rediscover, dependency graph, dry-run, cache invalidation.
"""
from flask import jsonify, request
from loguru import logger


def register_routes(app):
    """Register strategy loader routes"""

    def load_config():
        """加载配置（从 dashboard_api 导入）"""
        try:
            from dashboard_api import load_config as _orig_load_config
            return _orig_load_config()
        except Exception:
            return {}

    def _get_loader():
        """获取策略加载器"""
        try:
            from core.strategy_loader import get_strategy_loader
            global_config = load_config()
            return get_strategy_loader(global_config)
        except Exception as e:
            logger.error(f"Failed to initialize StrategyLoader: {e}")
            return None

    # ═══════════════════════════════════════════════════════════════
    # 策略加载器 API 端点
    # ═══════════════════════════════════════════════════════════════

    @app.route('/api/loader/discovery', methods=['GET'])
    def get_loader_discovery():
        """获取策略自动发现结果"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503
            discoveries = loader.get_discovery_summary()
            return jsonify({
                "discoveries": discoveries,
                "count": len(discoveries),
                "auto_discover": loader._auto_discover,
            })
        except Exception as e:
            logger.error(f"Error getting loader discovery: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/validate', methods=['GET'])
    def validate_strategies():
        """验证所有策略（预加载检查）"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            validations = loader.validate()
            results = {}
            for name, (is_valid, error, warnings) in validations.items():
                results[name] = {
                    "valid": is_valid,
                    "error": error,
                    "warnings": warnings,
                }

            return jsonify({
                "validations": results,
                "total": len(results),
                "valid_count": sum(1 for v in results.values() if v["valid"]),
            })
        except Exception as e:
            logger.error(f"Error validating strategies: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/report', methods=['GET'])
    def get_loader_report():
        """获取最后一次加载报告"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            report = loader.get_last_report()
            if not report:
                return jsonify({"message": "No load report available yet"})

            return jsonify(report.to_dict())
        except Exception as e:
            logger.error(f"Error getting loader report: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/stats', methods=['GET'])
    def get_loader_stats():
        """获取加载器统计信息"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503
            return jsonify(loader.get_load_stats())
        except Exception as e:
            logger.error(f"Error getting loader stats: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/reload/<strategy_name>', methods=['POST'])
    def reload_strategy_config(strategy_name):
        """
        热重载单个策略配置

        Body (JSON): 新的策略配置字典
        """
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            data = request.get_json() or {}
            success, message = loader.reload_config(strategy_name, data)
            return jsonify({
                "strategy_name": strategy_name,
                "success": success,
                "message": message,
            })
        except Exception as e:
            logger.error(f"Error reloading strategy {strategy_name}: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/discover', methods=['POST'])
    def rediscover_strategies():
        """强制重新发现策略（清除缓存）"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            discoveries = loader.discover(force=True)
            return jsonify({
                "discoveries": [d.to_dict() for d in discoveries],
                "count": len(discoveries),
                "message": f"Rediscovered {len(discoveries)} strategies",
            })
        except Exception as e:
            logger.error(f"Error rediscovering strategies: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/dependency_graph', methods=['GET'])
    def get_loader_dependency_graph():
        """获取策略依赖关系图"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            discoveries = loader.discover()
            start_order, dep_graph = loader.resolver.resolve(discoveries)
            strategies_cfg = (load_config() or {}).get("strategies", {}) or {}

            # 构建依赖图数据
            nodes = []
            edges = []
            for info in discoveries:
                nodes.append({
                    "name": info.name,
                    "display_name": info.display_name,
                    "category": info.category,
                    "dependencies": info.dependencies,
                    "enabled": strategies_cfg.get(info.name, {}).get("enabled", info.enabled_by_default),
                })
                for dep in info.dependencies:
                    edges.append({"from": dep, "to": info.name})

            return jsonify({
                "start_order": start_order,
                "nodes": nodes,
                "edges": edges,
            })
        except Exception as e:
            logger.error(f"Error getting dependency graph: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/dry_run', methods=['GET'])
    def dry_run_strategies():
        """
        Dry-Run 预加载预览

        执行完整的发现、验证、依赖解析、接口契约检查，
        但不创建策略实例。用于启动前检查。
        """
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            result = loader.dry_run()
            return jsonify(result)
        except Exception as e:
            logger.error(f"Error in dry_run: {e}")
            return jsonify({"error": str(e)}), 500


    @app.route('/api/loader/cache/invalidate', methods=['POST'])
    def invalidate_loader_cache():
        """清除策略发现缓存（强制重新扫描）"""
        try:
            loader = _get_loader()
            if not loader:
                return jsonify({"error": "StrategyLoader not available"}), 503

            success = loader.invalidate_cache()
            return jsonify({
                "success": success,
                "message": "Discovery cache invalidated" if success else "Failed to invalidate cache",
            })
        except Exception as e:
            logger.error(f"Error invalidating cache: {e}")
            return jsonify({"error": str(e)}), 500
