"""OKX 永续/交割合约衍生指标只读路由：资金费率/基差聚合与全市场 OI。

独立成文件的原因：`complexity_freeze` 禁止往存量路由文件继续堆逻辑。
客户端复用 `dashboard.contract_routes` 的进程级单例（同一缓存与同一 OKXClient）。
所有数据来自只读端点，不触交易池、不下单。
"""
from flask import jsonify, request

from dashboard.contract_routes import _client, _int_arg, _refresh_flag


def register_routes(app):
    """注册合约衍生指标只读路由"""

    @app.route("/api/contracts/derivatives", methods=["GET"])
    def get_contracts_derivatives():
        raw = (request.args.get("inst_ids") or "").strip()
        inst_ids = [x for x in (s.strip() for s in raw.split(",")) if x] or None
        data = _client().get_derivatives(inst_ids=inst_ids, refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        return jsonify(data)

    @app.route("/api/contracts/open-interest", methods=["GET"])
    def get_contracts_open_interest():
        data = _client().get_open_interest(refresh=_refresh_flag())
        if data.get("ok") is False:
            return jsonify(data), 502
        inst_type = (request.args.get("inst_type") or "").strip().upper()
        keyword = (request.args.get("q") or "").strip().upper()
        limit = _int_arg("limit", 200, 2000)
        items = data.get("items") or []
        if inst_type:
            items = [i for i in items if i.get("inst_type") == inst_type]
        if keyword:
            items = [i for i in items if keyword in i.get("inst_id", "").upper()]
        return jsonify({
            "ok": True, "source": data.get("source"), "count": len(items),
            "total_oi_usd": data.get("total_oi_usd"), "items": items[:limit],
        })
