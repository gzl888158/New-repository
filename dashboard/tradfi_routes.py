"""OKX TradFi 品种同步只读路由。

暴露：目录同步 / 品种清单 / 行情快照 / TradFi 持仓。
数据源与口径见 core/okx_tradfi_client.py；不加入交易池、不下单。
"""

from flask import jsonify, request
from loguru import logger

_CLIENT = None


def _build_client():
    from configs.settings import load_config
    from core.okx_tradfi_client import OkxTradfiClient

    cfg = load_config()
    okx_client = None
    try:
        import dashboard_api
        okx_client = dashboard_api._get_scheduler_attr("okx_client")
    except Exception as exc:  # noqa: BLE001 - 看板可能独立运行，无引擎注入
        logger.debug(f"okx_tradfi reuse engine client skipped: {exc}")
    return OkxTradfiClient(cfg, okx_client=okx_client)


def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = _build_client()
    return _CLIENT


def _refresh_flag() -> bool:
    return (request.args.get("refresh") or "").lower() in ("1", "true", "yes")


def register_routes(app):
    """注册 TradFi 只读路由"""

    @app.route("/api/tradfi/summary", methods=["GET"])
    def get_tradfi_summary():
        return jsonify(_client().get_summary(refresh=_refresh_flag()))

    @app.route("/api/tradfi/sync", methods=["GET"])
    def sync_tradfi_instruments():
        data = _client().sync_instruments(refresh=True)
        if data.get("ok"):
            # 只回统计，避免把 250+ 条目录整包塞进响应
            return jsonify({
                "ok": True, "source": data.get("source"),
                "synced_at": data.get("synced_at"),
                "count": data.get("count"), "counts": data.get("counts"),
            })
        return jsonify(data), 502

    @app.route("/api/tradfi/instruments", methods=["GET"])
    def get_tradfi_instruments():
        data = _client().sync_instruments(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        category = (request.args.get("category") or "").strip()
        keyword = (request.args.get("q") or "").strip().upper()
        state = (request.args.get("state") or "").strip().lower()
        try:
            limit = max(1, min(500, int(request.args.get("limit", 500))))
        except (TypeError, ValueError):
            limit = 500
        items = data.get("instruments") or []
        if category:
            items = [i for i in items
                     if str(i.get("category")) == category
                     or i.get("category_label") == category]
        if keyword:
            items = [i for i in items
                     if keyword in i.get("inst_id", "").upper()
                     or keyword in i.get("base", "").upper()]
        if state:
            items = [i for i in items if i.get("state") == state]
        return jsonify({
            "ok": True,
            "source": data.get("source"),
            "synced_at": data.get("synced_at"),
            "counts": data.get("counts"),
            "count": len(items),
            "instruments": items[:limit],
        })

    @app.route("/api/tradfi/quotes", methods=["GET"])
    def get_tradfi_quotes():
        data = _client().get_quotes(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        sort = (request.args.get("sort") or "chg").strip().lower()
        try:
            limit = max(1, min(500, int(request.args.get("limit", 100))))
        except (TypeError, ValueError):
            limit = 100
        quotes = data.get("quotes") or []
        if sort == "chg":
            quotes = sorted(quotes, key=lambda q: abs(q.get("chg24h_pct", 0.0)), reverse=True)
        elif sort == "vol":
            quotes = sorted(quotes, key=lambda q: q.get("vol_ccy24h", 0.0), reverse=True)
        else:
            quotes = sorted(quotes, key=lambda q: q.get("inst_id", ""))
        return jsonify({
            "ok": True,
            "source": data.get("source"),
            "count": data.get("count"),
            "up": data.get("up"), "down": data.get("down"), "flat": data.get("flat"),
            "avg_chg24h_pct": data.get("avg_chg24h_pct"),
            "quotes": quotes[:limit],
        })

    @app.route("/api/tradfi/positions", methods=["GET"])
    def get_tradfi_positions():
        data = _client().get_positions(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        return jsonify(data)
