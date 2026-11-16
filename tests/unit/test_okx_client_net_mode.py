"""v5 净仓模式自适应 — 单元测试。

背景：账户由 long_short_mode 切换 net_mode（2026-10-20 SUI 多空对锁修复，用户已确认）。
- net_mode 下合约单/条件单/set-leverage 禁止传 posSide（OKX 会拒单）
- net_mode 下持仓 posSide='net' 按 pos 符号归一化为 long/short，
  下游（P10 ghost 检查/dashboard/止损匹配）全部按 long/short 过滤，零改动兼容
- _is_net_mode 惰性查询 /account/config：成功值带 TTL 缓存（可感知账户切换 posMode），
  查询失败只回退本轮语义、不写缓存（#81，原实现会把回退值永久钉死）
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


def test_is_net_mode_fallback_not_cached():
    """#81：查询失败只回退本轮语义，不得把回退值写进缓存。

    写入缓存等于把瞬时失败永久化：净仓账户的 posSide 从此一直是 'net'，
    手动开单白名单与 ghost 判定的 `{symbol}:{side}` 键全部静默失配。
    """
    c = _make_client(None)
    calls = []

    def _boom(m, p):
        calls.append(p)
        raise RuntimeError("network down")

    c._make_request = _boom
    assert c._is_net_mode() is False
    assert c._pos_mode is None  # 未缓存：下一轮还能重查，不会永久停在回退值上
    assert c._is_net_mode() is False
    assert len(calls) == 1  # 失败按 60s 限频重试（见下一条用例）

    c._pos_mode_failed_ts = 0.0  # 限频窗口过期
    c._make_request = lambda m, p: calls.append(p) or {"code": "0", "data": [{"posMode": "net_mode"}]}
    assert c._is_net_mode() is True
    assert c._pos_mode == "net_mode"


def test_is_net_mode_failure_rate_limited_then_recovers():
    c = _make_client(None)
    calls = []
    c._make_request = lambda m, p: calls.append(p) or (_ for _ in ()).throw(RuntimeError("down"))
    assert c._is_net_mode() is False
    assert c._is_net_mode() is False
    assert len(calls) == 1  # 60s 限频窗口内不再逐次打 /account/config

    c._pos_mode_failed_ts = 0.0  # 窗口过期
    c._make_request = lambda m, p: {"code": "0", "data": [{"posMode": "net_mode"}]}
    assert c._is_net_mode() is True
    assert c._pos_mode == "net_mode"


def test_is_net_mode_change_logged_and_adopted():
    """账户切换 posMode 后 TTL 到期要自适应并告警（历史上真切过：long_short → net）。"""
    c = _make_client("long_short_mode")
    c._pos_mode_ts = 0.0  # 强制过期
    c._make_request = lambda m, p: {"code": "0", "data": [{"posMode": "net_mode"}]}
    assert c._is_net_mode() is True
    assert c._pos_mode == "net_mode"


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
