"""r129 B1/1a: 全局趋势扫描只读路由（GET /api/trend/scan）。

纯只读：仅读取扫描器落盘的快照 JSON 并返回，不触发扫描、不下单、
不读写交易库。快照不存在时返回 available=False（HTTP 200），
前端据此展示"尚未扫描"。
"""
from __future__ import annotations

import json

from flask import jsonify
from loguru import logger


def _snapshot_path() -> str:
    """解析快照路径（config.yaml trend_scan.snapshot_path 优先）。

    模块级函数便于测试 monkeypatch；解析失败静默回退默认路径。
    """
    try:
        from configs.settings import load_config
        cfg = load_config() or {}
        path = (cfg.get("trend_scan") or {}).get("snapshot_path")
        if path:
            return str(path)
    except Exception as e:
        logger.debug(f"trend scan snapshot path resolve failed: {e}")
    return "data/trend_scan_snapshot.json"


def register_routes(app):
    @app.route("/api/trend/scan", methods=["GET"])
    def trend_scan_current():
        path = _snapshot_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                snapshot = json.load(f)
        except FileNotFoundError:
            return jsonify({"available": False, "reason": "snapshot_not_found", "path": path})
        except Exception as e:
            logger.debug(f"trend scan snapshot read failed: {e}")
            return jsonify({"available": False, "reason": "snapshot_unreadable", "path": path})
        return jsonify({"available": True, "snapshot": snapshot})
