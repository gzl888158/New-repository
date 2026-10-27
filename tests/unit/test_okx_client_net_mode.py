"""v5 净仓模式自适应 — 单元测试。

背景：账户由 long_short_mode 切换 net_mode（2026-10-20 SUI 多空对锁修复，用户已确认）。
- net_mode 下合约单/条件单/set-leverage 禁止传 posSide（OKX 会拒单）
- net_mode 下持仓 posSide='net' 按 pos 符号归一化为 long/short，
  下游（P10 ghost 检查/dashboard/止损匹配）全部按 long/short 过滤，零改动兼容
- _is_net_mode 惰性查询 /account/config 并缓存；查询失败回退双向语义（历史行为）
"""
import json

from core.okx_client import OKXClient


def _make_client(pos_mode=None):
    c = object.__new__(OKXClient)
    c._pos_mode = pos_mode
    return c


def test_normalize_net_positions_by_sign():
    positions = [
        {"instId": "BTC-USDT-SWAP", "posSide": "net", "pos": "5"},
        {"instId": "ETH-USDT-SWAP", "posSide": "net", "pos": "-3"},
        {"instId": "DOGE-USDT-SWAP", "posSide": "long", "pos": "100"},
    ]
    out = OKXClient._normalize_net_positions(positions)
    assert out[0]["posSide"] == "long"
    assert out[1]["posSide"] == "short"
    assert out[2]["posSide"] == "long"  # 非 net 字段不动


def test_is_net_mode_query_cached():
    c = _make_client(None)
    calls = []
    c._make_request = lambda m, p: calls.append(p) or {"code": "0", "data": [{"posMode": "net_mode"}]}
    assert c._is_net_mode() is True
    assert c._is_net_mode() is True
    assert calls == ["/api/v5/account/config"]  # 缓存生效，只查询一次


def test_is_net_mode_fallback_on_failure():
    c = _make_client(None)

    def _boom(m, p):
        raise RuntimeError("network down")

    c._make_request = _boom
    assert c._is_net_mode() is False  # 回退双向语义（历史行为）
    assert c._pos_mode == "long_short_mode"


def _capture_place_order(c, captured):
    c.coin_to_contracts = lambda symbol, qty: qty
    c.round_quantity_to_lot = lambda symbol, qty, round_up=False: qty
    c._get_position_mgn_mode = lambda symbol, pos_side: ""
    c._make_request = lambda m, p, body=None: captured.update(body=json.loads(body)) or {
        "code": "0", "data": [{"ordId": "1", "sCode": "0"}], "msg": ""
    }
    return captured


def test_place_order_net_mode_omits_pos_side():
    c = _make_client("net_mode")
    captured = _capture_place_order(c, {})
    c.place_order("BTC-USDT-SWAP", "buy", "market", 0.01, pos_side="long")
    assert "posSide" not in captured["body"]


def test_place_order_long_short_mode_keeps_explicit_pos_side():
    c = _make_client("long_short_mode")
    captured = _capture_place_order(c, {})
    c.place_order("BTC-USDT-SWAP", "buy", "market", 0.01, pos_side="long")
    assert captured["body"]["posSide"] == "long"


def test_place_order_derives_pos_side_when_missing():
    c = _make_client(None)  # 未缓存 -> 惰性查询 /account/config
    captured = _capture_place_order(c, {})

    real_make = c._make_request

    def _fake(m, p, body=None):
        if p == "/api/v5/account/config":
            return {"code": "0", "data": [{"posMode": "long_short_mode"}]}
        return real_make(m, p, body)

    c._make_request = _fake
    c.place_order("BTC-USDT-SWAP", "sell", "market", 0.01, reduce_only=True)
    assert captured["body"]["posSide"] == "long"  # reduce_only + sell -> 平多方向
