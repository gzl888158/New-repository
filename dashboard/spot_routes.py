"""OKX 现货模块同步只读路由。

暴露：现货目录同步 / 交易对清单 / 行情快照 / 统一账户币种资产。
数据源与口径见 core/okx_spot_client.py；不加入交易池、不下单。
"""

from flask import jsonify, request
from loguru import logger

_CLIENT = None


def _build_client():
    from configs.settings import load_config
    from core.okx_spot_client import OkxSpotClient

    cfg = load_config()
    okx_client = None
    try:
        import dashboard_api
        okx_client = dashboard_api._get_scheduler_attr("okx_client")
    except Exception as exc:  # noqa: BLE001 - 看板可能独立运行，无引擎注入
        logger.debug(f"okx_spot reuse engine client skipped: {exc}")
    return OkxSpotClient(cfg, okx_client=okx_client)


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
    """注册现货只读路由"""

    @app.route("/api/spot/summary", methods=["GET"])
    def get_spot_summary():
        return jsonify(_client().get_summary(refresh=_refresh_flag()))

    @app.route("/api/spot/sync", methods=["GET"])
    def sync_spot_instruments():
        data = _client().sync_instruments(refresh=True)
        if data.get("ok"):
            return jsonify({
                "ok": True, "source": data.get("source"),
                "synced_at": data.get("synced_at"),
                "count": data.get("count"), "counts": data.get("counts"),
                "quote_counts": data.get("quote_counts"),
            })
        return jsonify(data), 502

    @app.route("/api/spot/instruments", methods=["GET"])
    def get_spot_instruments():
        data = _client().sync_instruments(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        category = (request.args.get("category") or "").strip()
        quote = (request.args.get("quote") or "").strip().upper()
        keyword = (request.args.get("q") or "").strip().upper()
        state = (request.args.get("state") or "").strip().lower()
        limit = _int_arg("limit", 500, 2000)
        items = data.get("instruments") or []
        if category:
            items = [i for i in items
                     if str(i.get("category")) == category
                     or i.get("category_label") == category]
        if quote:
            items = [i for i in items if i.get("quote") == quote]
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
            "quote_counts": data.get("quote_counts"),
            "count": len(items),
            "instruments": items[:limit],
        })

    @app.route("/api/spot/quotes", methods=["GET"])
    def get_spot_quotes():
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
            "ok": True,
            "source": data.get("source"),
            "count": data.get("count"),
            "up": data.get("up"), "down": data.get("down"), "flat": data.get("flat"),
            "avg_chg24h_pct": data.get("avg_chg24h_pct"),
            "quotes": quotes[:limit],
        })

    @app.route("/api/spot/balances", methods=["GET"])
    def get_spot_balances():
        data = _client().get_balances(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        try:
            min_usd = max(0.0, float(request.args.get("min_usd", 0)))
        except (TypeError, ValueError):
            min_usd = 0.0
        balances = [b for b in (data.get("balances") or [])
                    if abs(b.get("eq_usd", 0.0)) >= min_usd]
        return jsonify({**data, "count": len(balances), "balances": balances})
