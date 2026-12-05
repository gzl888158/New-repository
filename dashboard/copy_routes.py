"""OKX 跟单（Copy Trading）只读数据路由。

暴露：带单员榜单 / 单个带单员体检（持仓+历史+周收益）/ 我的跟单。
数据源与口径见 core/okx_copy_client.py；本模块不写交易状态、不触发任何下单。
"""

from flask import jsonify, request
from loguru import logger

_CLIENT = None


def _build_client():
    from configs.settings import load_config
    from core.okx_copy_client import OkxCopyClient

    cfg = load_config()
    okx_client = None
    try:
        import dashboard_api
        okx_client = dashboard_api._get_scheduler_attr("okx_client")
    except Exception as exc:  # noqa: BLE001 - 看板可能独立运行，无引擎注入
        logger.debug(f"okx_copy reuse engine client skipped: {exc}")
    return OkxCopyClient(cfg, okx_client=okx_client)

def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = _build_client()
    return _CLIENT

def _refresh_flag() -> bool:
    return (request.args.get("refresh") or "").lower() in ("1", "true", "yes")


def _inst_type() -> str:
    return (request.args.get("instType") or "SWAP").strip().upper()


def register_routes(app):
    """注册跟单只读路由"""
    from dashboard.copy_analysis_routes import register_analysis_routes
    register_analysis_routes(app)

    @app.route("/api/copy/leaders", methods=["GET"])
    def get_copy_leaders():
        try:
            limit = max(1, min(100, int(request.args.get("limit", 20))))
        except (TypeError, ValueError):
            limit = 20
        sort_type = (request.args.get("sortType") or "pnl").strip()
        return jsonify(_client().get_leaders(
            inst_type=_inst_type(), sort_type=sort_type,
            limit=limit, refresh=_refresh_flag()))

    @app.route("/api/copy/leader", methods=["GET"])
    def get_copy_leader():
        code = (request.args.get("code") or "").strip()
        if not code:
            return jsonify({"ok": False, "error": "code_required"}), 400
        return jsonify(_client().get_leader(
            code, inst_type=_inst_type(), refresh=_refresh_flag()))

    @app.route("/api/copy/my", methods=["GET"])
    def get_copy_my():
        return jsonify(_client().get_my(
            inst_type=_inst_type(), refresh=_refresh_flag()))
