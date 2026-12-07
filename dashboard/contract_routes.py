"""OKX 永续/交割合约模块同步只读路由。"""

from flask import jsonify, request
from loguru import logger

_CLIENT = None


def _build_client():
    from configs.settings import load_config
    from core.okx_contract_client import OkxContractClient

    cfg = load_config()
    okx_client = None
    try:
        import dashboard_api
        okx_client = dashboard_api._get_scheduler_attr("okx_client")
    except Exception as exc:  # noqa: BLE001 - 看板可能独立运行，无引擎注入
        logger.debug(f"okx_contract reuse engine client skipped: {exc}")
    return OkxContractClient(cfg, okx_client=okx_client)


def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = _build_client()
    return _CLIENT


def _refresh_flag() -> bool:
    return (request.args.get("refresh") or "").lower() in ("1", "true", "yes")


def _int_arg(name: str, default: int, maximum: int) -> int:
    try:
        return max(1, min(maximum, int(request.args.get(name, default))))
    except (TypeError, ValueError):
        return default


def register_routes(app):
    """注册合约只读路由"""

    @app.route("/api/contracts/summary", methods=["GET"])
    def get_contracts_summary():
        return jsonify(_client().get_summary(refresh=_refresh_flag()))

    @app.route("/api/contracts/sync", methods=["GET"])
    def sync_contracts_instruments():
        data = _client().sync_instruments(refresh=True)
        if data.get("ok"):
            return jsonify({
                "ok": True, "source": data.get("source"),
                "synced_at": data.get("synced_at"), "count": data.get("count"),
                "type_counts": data.get("type_counts"),
                "category_counts": data.get("category_counts"),
            })
        return jsonify(data), 502

    @app.route("/api/contracts/instruments", methods=["GET"])
    def get_contracts_instruments():
        data = _client().sync_instruments(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        inst_type = (request.args.get("inst_type") or "").strip().upper()
        category = (request.args.get("category") or "").strip()
        keyword = (request.args.get("q") or "").strip().upper()
        state = (request.args.get("state") or "").strip().lower()
        expiring_within = _int_arg("expiring_within", 0, 3650)
        limit = _int_arg("limit", 500, 2000)
        items = data.get("instruments") or []
        if inst_type:
            items = [i for i in items if i.get("inst_type") == inst_type]
        if category:
            items = [i for i in items
                     if str(i.get("category")) == category or i.get("category_label") == category]
        if keyword:
            items = [i for i in items
                     if keyword in i.get("inst_id", "").upper()
                     or keyword in i.get("inst_family", "").upper()]
        if state:
            items = [i for i in items if i.get("state") == state]
        if expiring_within:
            # 仅交割合约：0 ≤ 剩余天数 ≤ N（已过期合约 days<0 不混入「即将到期」）
            items = [i for i in items
                     if i.get("inst_type") == "FUTURES"
                     and isinstance(i.get("days_to_expiry"), (int, float))
                     and 0 <= i["days_to_expiry"] <= expiring_within]
        return jsonify({
            "ok": True, "source": data.get("source"), "synced_at": data.get("synced_at"),
            "type_counts": data.get("type_counts"), "category_counts": data.get("category_counts"),
            "count": len(items), "instruments": items[:limit],
        })

    @app.route("/api/contracts/quotes", methods=["GET"])
    def get_contracts_quotes():
        data = _client().get_quotes(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        sort = (request.args.get("sort") or "chg").strip().lower()
        limit = _int_arg("limit", 200, 2000)
        quotes = data.get("quotes") or []
        if sort == "chg":
            quotes = sorted(quotes, key=lambda q: abs(q.get("chg24h_pct", 0.0)), reverse=True)
        elif sort == "vol":
            quotes = sorted(quotes, key=lambda q: q.get("vol_ccy24h", 0.0), reverse=True)
        else:
            quotes = sorted(quotes, key=lambda q: q.get("inst_id", ""))
        return jsonify({
            "ok": True, "source": data.get("source"), "count": data.get("count"),
            "up": data.get("up"), "down": data.get("down"), "flat": data.get("flat"),
            "avg_chg24h_pct": data.get("avg_chg24h_pct"), "quotes": quotes[:limit],
        })

    @app.route("/api/contracts/positions", methods=["GET"])
    def get_contracts_positions():
        data = _client().get_positions(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        return jsonify(data)
