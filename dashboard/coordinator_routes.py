"""DecisionCoordinator API — 已废弃（deprecated），统一返回 410 Gone。

DecisionCoordinator 已从 decision 包移除导出，生产链路不再使用。这里保留原 URL
前缀并返回 410（而非 404），让前端/运维得到明确语义：接口被永久移除，不是路由写错。
"""
from flask import jsonify


def register_routes(app):
    """注册 /api/coordinator/* 的 410 Gone 兜底路由。"""

    @app.route('/api/coordinator/<path:_sub>', methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'])
    def _coordinator_api_gone(_sub):
        return jsonify({
            "error": "DecisionCoordinator API has been removed (deprecated)",
            "gone": True,
        }), 410
