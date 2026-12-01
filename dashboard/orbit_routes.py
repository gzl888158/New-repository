"""OKX 星球（Orbit）只读数据路由。

仅暴露采集结果（用户资料 / 动态），不参与交易决策，不写交易状态。
数据源与解析见 core/okx_orbit_client.py。
"""

import yaml
from flask import jsonify, request
from loguru import logger

_CLIENT = None


def _build_client():
    from configs.settings import config_yaml_path
    from core.okx_orbit_client import OkxOrbitClient

    try:
        with open(config_yaml_path(), encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception as exc:  # noqa: BLE001 - 配置读取失败时按默认关闭
        logger.warning(f"okx_orbit config load failed: {exc}")
        cfg = {}
    return OkxOrbitClient(cfg)


def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = _build_client()
    return _CLIENT


def _refresh_flag() -> bool:
    return (request.args.get("refresh") or "").lower() in ("1", "true", "yes")


def register_routes(app):
    """注册星球只读路由"""

    @app.route("/api/orbit/profile", methods=["GET"])
    def get_orbit_profile():
        uid = (request.args.get("uid") or "").strip()
        if not uid:
            return jsonify({"ok": False, "error": "uid_required"}), 400
        return jsonify(_client().get_profile(uid, refresh=_refresh_flag()))

    @app.route("/api/orbit/feed", methods=["GET"])
    def get_orbit_feed():
        uid = (request.args.get("uid") or "").strip()
        if not uid:
            return jsonify({"ok": False, "error": "uid_required"}), 400
        try:
            limit = max(1, min(50, int(request.args.get("limit", 20))))
        except (TypeError, ValueError):
            limit = 20
        return jsonify(_client().get_feed(uid, limit=limit, refresh=_refresh_flag()))
