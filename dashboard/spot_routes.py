"""OKX 现货模块同步只读路由。

暴露：现货目录同步 / 交易对清单 / 行情快照 / K 线 / 盘口 / 单对详情 / 统一账户币种资产。
数据源与口径见 core/okx_spot_client.py；不加入交易池、不下单。
"""

from flask import jsonify, request
from loguru import logger

from core.okx_spot_market import delisting_brief, filter_instruments, filter_quotes, fnum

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


def _float_arg(name: str):
    raw = (request.args.get(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _bool_flag() -> bool:
    return (request.args.get("history") or "").lower() in ("1", "true", "yes")


def _fail(data):
    """参数不合法是 400，模块禁用/上游失败是 502。"""
    code = 400 if (data.get("error") or "") in ("invalid_inst_id", "unsupported_bar") else 502
    return jsonify(data), code


def _board():
    """目录接口顺带带上行情看板（点差分层）；行情不可用时留空，不影响目录返回。"""
    try:
        return (_client().get_quotes(refresh=False) or {}).get("board") or {}
    except Exception:  # noqa: BLE001 - 看板是附加信息
        return {}


def _flatten_summary(data):
    """把 signals/quote_summary 里的信号计数摊平到顶层，供看板一次取用。"""
    if data.get("ok") is False:
        return data
    out = dict(data)
    for key, value in (out.pop("signals", None) or {}).items():
        out.setdefault(key, value)
    board = (out.get("quote_summary") or {}).get("board")
    if board:
        out.setdefault("board", board)
    return out


def spot_summary():
    return jsonify(_flatten_summary(_client().get_summary(refresh=_refresh_flag())))


def spot_sync():
    data = _client().sync_instruments(refresh=True)
    if data.get("ok") is False:
        return jsonify(data), 502
    keys = ("source", "synced_at", "count", "counts", "quote_counts", "delisting_count",
            "pending_change_count", "new_listing_count", "zero_fee_count")
    return jsonify({"ok": True, **{k: data.get(k) for k in keys}})


def _pick(data: dict, keys, counts=(), lists=(), dicts=()):
    """白名单透传上游字段：计数缺键补 0、列表补 []、字典补 {}，看板不至拿到 null。"""
    out = {}
    for key in keys:
        value = data.get(key)
        if value is None:
            value = 0 if key in counts else [] if key in lists else {} if key in dicts else None
        out[key] = value
    return out


def spot_instruments():
    data = _client().sync_instruments(refresh=_refresh_flag())
    if data.get("ok") is False:
        return jsonify(data), 502
    args = request.args
    items = filter_instruments(
        data.get("instruments") or [],
        category=args.get("category") or "", quote=args.get("quote") or "",
        keyword=args.get("q") or "", state=args.get("state") or "",
        flag=args.get("flag") or "", sort=(args.get("sort") or "").strip().lower(),
    )
    return jsonify({
        "ok": True,
        **_pick(data, ("source", "synced_at", "counts", "quote_counts", "state_counts",
                       "fee_groups", "delisting_count", "pending_change_count",
                       "new_listing_count", "zero_fee_count", "multi_quote_count"),
                counts=("delisting_count", "pending_change_count", "new_listing_count",
                        "zero_fee_count", "multi_quote_count"),
                lists=("newest",), dicts=("counts", "quote_counts", "state_counts", "fee_groups")),
        "delisting": delisting_brief(data.get("delisting") or []),
        "board": _board(),
        "count": len(items),
        "instruments": items[:_int_arg("limit", 500, 2000)],
    })


def spot_quotes():
    data = _client().get_quotes(refresh=_refresh_flag())
    if data.get("ok") is False:
        return jsonify(data), 502
    args = request.args
    quotes = filter_quotes(
        data.get("quotes") or [], sort=(args.get("sort") or "chg").strip().lower(),
        flag=args.get("flag") or "", max_spread_bp=_float_arg("max_spread_bp"),
        min_vol_ccy=_float_arg("min_vol_ccy"), tier=args.get("tier") or "",
    )
    return jsonify({
        "ok": True,
        **_pick(data, ("source", "count", "up", "down", "flat", "avg_chg24h_pct",
                       "excluded_count", "excluded_sample", "board"),
                counts=("count", "up", "down", "flat", "excluded_count"),
                lists=("excluded_sample",), dicts=("board",)),
        "quotes": quotes[:_int_arg("limit", 200, 2000)],
    })


def spot_candles():
    data = _client().get_candles(
        request.args.get("inst_id", ""),
        bar=request.args.get("bar", "1H"),
        limit=_int_arg("limit", 100, 300),
        history=_bool_flag(),
        refresh=_refresh_flag(),
    )
    return jsonify(data) if data.get("ok") else _fail(data)


def spot_book():
    data = _client().get_book(
        request.args.get("inst_id", ""),
        depth=_int_arg("depth", 10, 400),
        refresh=_refresh_flag(),
    )
    return jsonify(data) if data.get("ok") else _fail(data)


def spot_detail():
    data = _client().get_detail(
        request.args.get("inst_id", ""),
        bar=request.args.get("bar", "1H"),
        limit=_int_arg("limit", 100, 300),
        depth=_int_arg("depth", 10, 400),
        refresh=_refresh_flag(),
    )
    return jsonify(data) if data.get("ok") else _fail(data)


def spot_balances():
    data = _client().get_balances(refresh=_refresh_flag())
    if data.get("ok") is False:
        return jsonify(data), 502
    min_usd = _float_arg("min_usd")
    threshold = max(0.0, min_usd) if min_usd is not None else 0.0
    balances = [b for b in (data.get("balances") or [])
                if abs(fnum(b.get("eq_usd"))) >= threshold]
    return jsonify({**data, "count": len(balances), "balances": balances})


_ROUTES = (
    ("/api/spot/summary", spot_summary),
    ("/api/spot/sync", spot_sync),
    ("/api/spot/instruments", spot_instruments),
    ("/api/spot/quotes", spot_quotes),
    ("/api/spot/candles", spot_candles),
    ("/api/spot/book", spot_book),
    ("/api/spot/detail", spot_detail),
    ("/api/spot/balances", spot_balances),
)


def register_routes(app):
    """注册现货只读路由（全部 GET，不下单、不写交易所）。"""
    for rule, handler in _ROUTES:
        app.route(rule, methods=["GET"])(handler)
