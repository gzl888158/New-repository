"""TradingRLAgent API — 已废弃（deprecated），统一返回 410 Gone。

TradingRLAgent 已从 decision 包移除导出，生产链路不再使用。保留原 URL 前缀并返回
410（而非 404），避免前端把「接口已永久移除」误判为「路由不存在」。
"""
from flask import jsonify


def register_routes(app):
    """注册 /api/rl/* 的 410 Gone 兜底路由。"""

    @app.route('/api/rl/<path:_sub>', methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'])
    def _rl_api_gone(_sub):
        return jsonify({
            "error": "TradingRLAgent API has been removed (deprecated)",
            "gone": True,
        }), 410
