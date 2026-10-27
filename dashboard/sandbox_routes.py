"""
Sandbox API Routes — 沙盒测试环境管理

Extracted from dashboard_api.py to reduce God Object complexity.
22 routes for sandbox template/instance management, performance tracking, and comparison.
"""
from flask import jsonify, request
from loguru import logger


def _get_sandbox_manager():
    """获取全局沙盒管理器"""
    try:
        from sandbox.sandbox_manager import get_sandbox_manager
        from dashboard_api import load_config
        global_config = load_config()
        return get_sandbox_manager(global_config)
    except Exception as e:
        logger.error(f"Failed to initialize SandboxManager: {e}")
        return None


def register_routes(app):
    """注册沙盒相关路由到 Flask app"""
    
    @app.route('/api/sandbox/templates', methods=['GET'])
    def get_sandbox_templates():
        """获取沙盒模板列表"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            tags = request.args.getlist('tags')
            return jsonify({
                "templates": manager.list_templates(tags if tags else None),
                "count": len(manager._templates),
            })
        except Exception as e:
            logger.error(f"Error getting sandbox templates: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/templates/<template_id>', methods=['GET'])
    def get_sandbox_template(template_id):
        """获取单个模板详情"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            template = manager.get_template(template_id)
            if not template:
                return jsonify({"error": f"Template '{template_id}' not found"}), 404
            return jsonify(template)
        except Exception as e:
            logger.error(f"Error getting template {template_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances', methods=['GET'])
    def list_sandbox_instances():
        """列出所有沙盒实例"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            state = request.args.get('state')
            tags = request.args.getlist('tags')
            
            instances = manager.list_instances(
                state=state, tags=tags if tags else None
            )
            return jsonify({
                "instances": instances,
                "count": len(instances),
                "summary": manager.get_instance_count(),
            })
        except Exception as e:
            logger.error(f"Error listing sandbox instances: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>', methods=['GET'])
    def get_sandbox_instance(sandbox_id):
        """获取单个沙盒详情"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            instance = manager.get_instance(sandbox_id)
            if not instance:
                return jsonify({"error": f"Sandbox '{sandbox_id}' not found"}), 404
            
            # 丰富的详情数据
            engine = instance.engine
            detail = instance.to_summary()
            detail["equity_curve"] = engine.get_equity_curve()
            detail["positions"] = engine.get_positions()
            detail["recent_orders"] = engine.get_orders(limit=20)
            detail["recent_trades"] = engine.get_performance_summary().get("recent_trades", [])[:20]
            detail["status"] = engine.get_status()
            
            return jsonify(detail)
        except Exception as e:
            logger.error(f"Error getting sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/performance', methods=['GET'])
    def get_sandbox_performance(sandbox_id):
        """获取沙盒绩效详情"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            engine = manager.get_engine(sandbox_id)
            if not engine:
                return jsonify({"error": f"Sandbox '{sandbox_id}' not found"}), 404
            
            return jsonify(engine.get_performance_summary())
        except Exception as e:
            logger.error(f"Error getting sandbox performance {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/equity', methods=['GET'])
    def get_sandbox_equity(sandbox_id):
        """获取沙盒资金曲线"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            engine = manager.get_engine(sandbox_id)
            if not engine:
                return jsonify({"error": f"Sandbox '{sandbox_id}' not found"}), 404
            
            return jsonify({
                "sandbox_id": sandbox_id,
                "equity_curve": engine.get_equity_curve(),
            })
        except Exception as e:
            logger.error(f"Error getting sandbox equity {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/positions', methods=['GET'])
    def get_sandbox_positions_api(sandbox_id):
        """获取沙盒当前持仓"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            engine = manager.get_engine(sandbox_id)
            if not engine:
                return jsonify({"error": f"Sandbox '{sandbox_id}' not found"}), 404
            
            return jsonify({
                "sandbox_id": sandbox_id,
                "positions": engine.get_positions(),
            })
        except Exception as e:
            logger.error(f"Error getting sandbox positions {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/orders', methods=['GET'])
    def get_sandbox_orders_api(sandbox_id):
        """获取沙盒订单历史"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            engine = manager.get_engine(sandbox_id)
            if not engine:
                return jsonify({"error": f"Sandbox '{sandbox_id}' not found"}), 404
            
            limit = request.args.get('limit', 50, type=int)
            return jsonify({
                "sandbox_id": sandbox_id,
                "orders": engine.get_orders(limit=limit),
            })
        except Exception as e:
            logger.error(f"Error getting sandbox orders {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/create', methods=['POST'])
    def create_sandbox():
        """
        创建新沙盒
        
        Body (JSON):
            template_id: 模板ID (与custom_config二选一)
            name: 自定义名称 (可选)
            notes: 备注 (可选)
            custom_config: 自定义配置字典 (与template_id二选一)
            overrides: 覆盖配置 (与template_id配合使用)
        
        示例：
            {"template_id": "aggressive_trend", "name": "Test 1", "overrides": {"max_leverage": 12}}
            {"custom_config": {"name": "My Sandbox", "symbols": [...], "strategies": [...]}}
        """
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            data = request.get_json() or {}
            template_id = data.get("template_id")
            custom_config = data.get("custom_config")
            
            sandbox_id = None
            
            if custom_config:
                sandbox_id = manager.create_custom(custom_config)
            elif template_id:
                sandbox_id = manager.create_from_template(
                    template_id,
                    name=data.get("name"),
                    overrides=data.get("overrides"),
                    notes=data.get("notes", ""),
                )
            else:
                return jsonify({"error": "Either template_id or custom_config is required"}), 400
            
            if not sandbox_id:
                return jsonify({"error": "Failed to create sandbox"}), 500
            
            return jsonify({
                "success": True,
                "sandbox_id": sandbox_id,
                "message": f"Sandbox '{sandbox_id}' created",
            }), 201
        except Exception as e:
            logger.error(f"Error creating sandbox: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/clone', methods=['POST'])
    def clone_sandbox(sandbox_id):
        """
        克隆沙盒（A/B测试）
        
        Body (JSON):
            name: 新沙盒名称 (可选)
            overrides: 需要修改的配置项 (可选)
            notes: 备注 (可选)
        """
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            data = request.get_json() or {}
            new_id = manager.clone(
                sandbox_id,
                overrides=data.get("overrides"),
                name=data.get("name"),
            )
            
            if not new_id:
                return jsonify({"error": f"Failed to clone sandbox '{sandbox_id}'"}), 500
            
            return jsonify({
                "success": True,
                "sandbox_id": new_id,
                "cloned_from": sandbox_id,
            }), 201
        except Exception as e:
            logger.error(f"Error cloning sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/start', methods=['POST'])
    def start_sandbox(sandbox_id):
        """启动沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            if manager.start(sandbox_id):
                return jsonify({"success": True, "message": f"Sandbox '{sandbox_id}' started"})
            return jsonify({"error": f"Failed to start sandbox '{sandbox_id}'"}), 500
        except Exception as e:
            logger.error(f"Error starting sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/stop', methods=['POST'])
    def stop_sandbox(sandbox_id):
        """停止沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            if manager.stop(sandbox_id):
                return jsonify({"success": True, "message": f"Sandbox '{sandbox_id}' stopped"})
            return jsonify({"error": f"Failed to stop sandbox '{sandbox_id}'"}), 500
        except Exception as e:
            logger.error(f"Error stopping sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/pause', methods=['POST'])
    def pause_sandbox(sandbox_id):
        """暂停沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            if manager.pause(sandbox_id):
                return jsonify({"success": True, "message": f"Sandbox '{sandbox_id}' paused"})
            return jsonify({"error": f"Failed to pause sandbox '{sandbox_id}'"}), 500
        except Exception as e:
            logger.error(f"Error pausing sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/resume', methods=['POST'])
    def resume_sandbox(sandbox_id):
        """恢复沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            if manager.resume(sandbox_id):
                return jsonify({"success": True, "message": f"Sandbox '{sandbox_id}' resumed"})
            return jsonify({"error": f"Failed to resume sandbox '{sandbox_id}'"}), 500
        except Exception as e:
            logger.error(f"Error resuming sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>', methods=['DELETE'])
    def delete_sandbox(sandbox_id):
        """删除沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            if manager.delete(sandbox_id):
                return jsonify({"success": True, "message": f"Sandbox '{sandbox_id}' deleted"})
            return jsonify({"error": f"Failed to delete sandbox '{sandbox_id}'"}), 500
        except Exception as e:
            logger.error(f"Error deleting sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances', methods=['DELETE'])
    def delete_all_sandboxes():
        """删除所有沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            count = manager.delete_all()
            return jsonify({"success": True, "deleted_count": count})
        except Exception as e:
            logger.error(f"Error deleting all sandboxes: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/bulk/start', methods=['POST'])
    def start_all_sandboxes():
        """启动所有沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            count = manager.start_all()
            return jsonify({"success": True, "started_count": count})
        except Exception as e:
            logger.error(f"Error starting all sandboxes: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/bulk/stop', methods=['POST'])
    def stop_all_sandboxes():
        """停止所有运行中沙盒"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            count = manager.stop_all()
            return jsonify({"success": True, "stopped_count": count})
        except Exception as e:
            logger.error(f"Error stopping all sandboxes: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/compare', methods=['GET'])
    def compare_sandboxes():
        """
        沙盒对比分析
        
        Query params:
            ids: 逗号分隔的沙盒ID列表 (可选，默认所有)
            metric: 排名指标 (默认roi_pct)
            multi: 是否多维对比 (默认false)
        """
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            ids_str = request.args.get('ids', '')
            sandbox_ids = [s.strip() for s in ids_str.split(',') if s.strip()] if ids_str else None
            metric = request.args.get('metric', 'roi_pct')
            multi = request.args.get('multi', '0') == '1'
            
            if multi:
                comparisons = manager.compare_multi(sandbox_ids)
                return jsonify({
                    "comparisons": {k: v.to_dict() for k, v in comparisons.items()},
                })
            else:
                comparison = manager.compare(sandbox_ids, metric)
                return jsonify(comparison.to_dict())
        except Exception as e:
            logger.error(f"Error comparing sandboxes: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/rankings', methods=['GET'])
    def get_sandbox_rankings():
        """获取沙盒排名"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            metric = request.args.get('metric', 'roi_pct')
            rankings = manager.rank_all(metric)
            return jsonify({"rankings": rankings, "metric": metric})
        except Exception as e:
            logger.error(f"Error getting sandbox rankings: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/aggregate', methods=['GET'])
    def get_sandbox_aggregate():
        """获取所有沙盒聚合统计"""
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            return jsonify(manager.aggregate_stats())
        except Exception as e:
            logger.error(f"Error getting sandbox aggregate: {e}")
            return jsonify({"error": str(e)}), 500
    
    
    @app.route('/api/sandbox/instances/<sandbox_id>/step', methods=['POST'])
    def step_sandbox(sandbox_id):
        """
        手动步进沙盒（手动模式用）
        
        Body (JSON):
            symbol: 交易对
            bar: K线数据 {"close": 50000, "open": 49900, ...}
        """
        try:
            manager = _get_sandbox_manager()
            if not manager:
                return jsonify({"error": "SandboxManager not available"}), 503
            
            data = request.get_json() or {}
            symbol = data.get("symbol", "")
            bar = data.get("bar", {})
            
            if not symbol or not bar:
                return jsonify({"error": "symbol and bar are required"}), 400
            
            signals = manager.step_bar(sandbox_id, symbol, bar)
            return jsonify({
                "sandbox_id": sandbox_id,
                "symbol": symbol,
                "signals": signals,
            })
        except Exception as e:
            logger.error(f"Error stepping sandbox {sandbox_id}: {e}")
            return jsonify({"error": str(e)}), 500
