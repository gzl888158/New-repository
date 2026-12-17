"""r129 B1/1a: 全局趋势扫描只读路由（GET /api/trend/scan、GET /api/trend/gainers）。

纯只读：仅读取扫描器落盘的快照 JSON 并返回，不触发扫描、不下单、
不读写交易库。快照不存在时返回 available=False（HTTP 200），
前端据此展示"尚未扫描"。r184 的 /api/trend/gainers 仅暴露快照内
`gainers` 段（USDT 永续 24h 涨幅榜只读参考），不参与交易判定。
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


def _read_snapshot(path: str):
    """读取快照 JSON；返回 (snapshot, error_reason)。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, "snapshot_not_found"
    except Exception as e:
        logger.debug(f"trend scan snapshot read failed: {e}")
        return None, "snapshot_unreadable"


def register_routes(app):
    @app.route("/api/trend/scan", methods=["GET"])
    def trend_scan_current():
        path = _snapshot_path()
        snapshot, err = _read_snapshot(path)
        if err:
            return jsonify({"available": False, "reason": err, "path": path})
        return jsonify({"available": True, "snapshot": snapshot})

    @app.route("/api/trend/gainers", methods=["GET"])
    def trend_scan_gainers():
        """r184：USDT 永续 24h 涨幅榜只读参考（趋势快照 gainers 段）。"""
        path = _snapshot_path()
        snapshot, err = _read_snapshot(path)
        if err:
            return jsonify({"available": False, "reason": err, "path": path})
        gainers = snapshot.get("gainers") if isinstance(snapshot, dict) else None
        if not isinstance(gainers, dict):
            return jsonify({
                "available": False,
                "reason": "gainers_not_available",
                "path": path,
                "snapshot_ts": snapshot.get("ts") if isinstance(snapshot, dict) else None,
            })
        return jsonify({
            "available": True,
            "gainers": gainers,
            "snapshot_ts": snapshot.get("ts"),
            "path": path,
        })
