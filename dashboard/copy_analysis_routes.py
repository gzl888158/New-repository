"""带单持仓分析只读路由；不提供采集刷新、配置写入或交易动作。"""
from types import SimpleNamespace

from flask import jsonify, request
from loguru import logger

_ANALYSIS = None


def _build_analysis():
    from configs.settings import load_config
    from orchestration.copy_position_wiring import build_copy_position_analysis
    return build_copy_position_analysis(SimpleNamespace(config=load_config(), okx_client=None))


def _analysis():
    global _ANALYSIS
    if _ANALYSIS is not None:
        return _ANALYSIS
    try:
        import dashboard_api
        service = dashboard_api._get_scheduler_attr("copy_position_analysis")
        if service is not None:
            _ANALYSIS = service
            return _ANALYSIS
        return _build_analysis()  # 独立看板每次重读 latest，不缓存跨进程旧快照
    except Exception as exc:
        logger.warning(f"copy position analysis reader unavailable: {exc}")
    return _ANALYSIS


def _unavailable(reason="analysis_unavailable"):
    return {"ok": True, "available": False, "mode": "shadow", "symbols": {},
            "leaders": [], "reason_codes": [reason]}


def register_analysis_routes(app):
    @app.route("/api/copy/analysis/latest", methods=["GET"])
    def get_copy_analysis_latest():
        service = _analysis()
        return jsonify(service.latest() if service is not None else _unavailable())

    @app.route("/api/copy/analysis/evidence", methods=["GET"])
    def get_copy_analysis_evidence():
        symbol = (request.args.get("symbol") or "").strip().upper()
        direction = (request.args.get("direction") or "").strip().lower()
        if not symbol:
            return jsonify({"ok": False, "error": "symbol_required"}), 400
        if direction not in {"long", "short", "buy", "sell"}:
            return jsonify({"ok": False, "error": "invalid_direction"}), 400
        service = _analysis()
        if service is None:
            return jsonify({**_unavailable(), "schema": "copy_position.v1",
                            "symbol": symbol, "direction": "neutral", "alignment": "unavailable"})
        as_of = request.args.get("as_of")
        return jsonify(service.evidence_for(symbol, direction, as_of=as_of))
