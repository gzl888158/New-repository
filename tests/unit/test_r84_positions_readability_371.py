# -*- coding: utf-8 -*-
"""r84（台账#371）：只读出口必须把「读不到」和「确实没有」分开。

= 实盘成因（11-25，取证不是推测；本文件的归因经两次自纠）=
原判据 `dashboard/core_data_routes.py:226-228` 在异常时 `return jsonify({"positions": []})`，
异常文本只进日志不进 200 的 body。但今日该站点 **0 行**（判据 `core_data_routes:get_positions`
在 11-25 的 10 个日志文件里 0 命中），全天 25,658 行 `Error getting positions` 全部属于
引擎侧 `core.okx_client:get_positions_checked:1913`——那个函数本身用 `None` 保住了
「失败 vs 空仓」的区别，塌成 `[]` 的是它的包装 `get_positions()`。
看板侧真正说谎的是 `fetch_okx_positions()`：**熔断打开时直接 `return []` 且一行日志都不打**，
而熔断是全局共享的（任一 OKX 请求失败即开 60 s）；11-25 引擎侧 401/50110 被拒 70,752 行
⇒ 交易所根本没被问到的那些窗里，`/api/positions` 照样回 `{"positions": []}`。
后果不是我把判据写错，而是判据本身不可判：我从该出口读到的「0 持仓」既可能是清仓也可能是
没问到（敞口未知 ≠ 敞口为零）⇒ r82 那句「0 持仓（`/api/positions` 空）」由 #371 作废。
同类问题还有两处更危险的假数：`:240` 把「账户读不到」的分母写成 `1`（集中度算成 margin/1），
`:112` 把「库里没有权益行」写成 `128.54`——这不是空集，是被造出来的数。
不可测面披露：看板进程的 warning 不落 `logs/trading_*.log`（该 sink 只有 `engine` 标签），
所以「熔断短路了多少次」今日无法从日志测量——本修复把这件事写进 200 的 body，正是为了让它
从此可测。

= 本文件的判据 =
* 两个持仓出口恒定携带 `state`/`source`/`gaps`/`exposure_verified`；键集合由同一个
  `_positions_envelope` 产生（一把尺子，不许各造一套）。
* `exposure_verified` 只允许在「交易所答上了」时为真——这是我能否把「0 持仓」当安全
  判据的唯一谓词，不允许调用方按 `positions == []` 反推。
* 异常路径 200 + `state="error"` + 非空 `error` 文本（把日志里那句话搬进 body）。
* DB 兜底必须自称 `source="db"`、`state="degraded"`、行级 `stale=True`。
* 权益读不到 ⇒ `total_equity` 是 `None`，不是 `1`；库里没有行 ⇒ `total_equity` 是
  `0` 且 `data_available=False`，不是 `128.54`。
* `dashboard/engine.py` 的假 `1` 本轮不修，但用邻行等式 + 站点集合钉住，不许悄悄增殖。
"""
import json
import os
import subprocess
import sys
import time as _t
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import dashboard.core_data_routes as routes  # noqa: E402

ENVELOPE_KEYS = {"positions", "state", "source", "gaps", "exposure_verified"}

POSITION_ROW = {
    "instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "0.5", "avgPx": "50000",
    "markPx": "50000", "upl": "0", "margin": "10", "lever": "3",
    "notionalUsd": "25000", "liqPx": "0",
}

DB_ROW = {
    "symbol": "ETH-USDT-SWAP", "side": "long", "quantity": "1.2", "avg_cost": 3000.0,
    "mark_price": 3100.0, "unrealized_pnl": 12.0, "margin": 100.0, "leverage": 10.0,
    "timestamp": "2026-11-25T00:00:00",
}


class _Db:
    """只回预置行的假 connection，避免测试碰到真实 data/trading.db。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def cursor(self):
        rows = self.rows

        class _Cursor:
            def execute(self, *a):
                pass

            def fetchall(self):
                return rows

            def fetchone(self):
                return rows[0] if rows else None

            def close(self):
                pass

        return _Cursor()

    def close(self):
        pass


def _client(monkeypatch, *, positions=(), read_failed=False, fetch_error=None,
            account="missing", db_rows=()):
    """注册真路由，但把 `dashboard_api` 换成显式桩子。

    披露：`_api()` 走的是 `sys.modules` 里这个假模块，桩子里没有真实 `load_config`
    返回的配置树 ⇒ 本测试面不从生产 `config.yaml` 继承任何键。
    `read_failed=True` 复现 #371 的主通道：交易所没答上（code!=0 / 熔断 / 非 200），
    旧代码把它塌成 []，新代码是 None。
    """
    stub = types.ModuleType("dashboard_api")

    def _checked():
        if fetch_error is not None:
            raise fetch_error
        return None if read_failed else ([dict(POSITION_ROW)] if positions else [])

    stub.fetch_okx_positions_checked = _checked
    stub.fetch_okx_positions = lambda: _checked() or []
    stub._okx_circuit_open = lambda: read_failed
    stub.get_db_connection = lambda: _Db(db_rows)
    stub.get_system_health_summary = lambda: {}
    stub.load_config = lambda: {"strategies": {}}
    stub.calculate_used_margin = lambda: 0.0
    stub.fetch_okx_account = (lambda: None) if account in ("missing", None) else (lambda: dict(account))
    monkeypatch.setitem(sys.modules, "dashboard_api", stub)

    from flask import Flask
    app = Flask(__name__)
    routes.register_routes(app)
    return app.test_client()


def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# /api/positions
# ---------------------------------------------------------------------------
def test_exchange_read_failure_is_visible_in_the_200_body(monkeypatch):
    """:226-228 现在把异常塌成空集 ⇒ 本用例改前必红。"""
    client = _client(monkeypatch, fetch_error=RuntimeError("okx 50110 ip not in whitelist"))
    body = client.get("/api/positions").get_json()
    assert body["positions"] == []
    assert body["state"] == "error", body
    assert body["exposure_verified"] is False, "读失败却声称敞口已核实＝安全判据造假"
    assert "50110" in body["error"], "异常文本没进 body，只进了日志"
    assert ENVELOPE_KEYS <= set(body)


def test_truly_flat_is_distinguishable_from_unreadable(monkeypatch):
    """同样是空集，交易所答复与取数失败必须是两个不同的 body。"""
    body = _client(monkeypatch).get("/api/positions").get_json()
    assert body["state"] == "ok" and body["source"] == "exchange"
    assert body["exposure_verified"] is True, "交易所确认无持仓时这才是可当判据的空集"
    assert body["gaps"] == []


def test_db_fallback_is_labeled_stale_not_live(monkeypatch):
    client = _client(monkeypatch, read_failed=True, db_rows=[DB_ROW])
    body = client.get("/api/positions").get_json()
    assert body["source"] == "db", body
    assert body["state"] == "degraded", body
    assert body["exposure_verified"] is False, "过期库行被读成实时敞口"
    assert body["positions"][0]["stale"] is True
    assert any("db_fallback" in g for g in body["gaps"]), body["gaps"]


def test_live_position_is_verified_and_not_stale(monkeypatch):
    body = _client(monkeypatch, positions=[POSITION_ROW]).get("/api/positions").get_json()
    assert body["state"] == "ok" and body["source"] == "exchange"
    assert body["exposure_verified"] is True
    assert body["positions"][0]["stale"] is False


def test_verified_flat_is_never_polluted_by_stale_db_rows(monkeypatch):
    """交易所答复空仓时，库里即使有 5 分钟内的行也不许盖上去（旧代码只看熔断）。"""
    body = _client(monkeypatch, db_rows=[DB_ROW]).get("/api/positions").get_json()
    assert body["positions"] == [] and body["exposure_verified"] is True, body


def test_unreadable_with_no_db_rows_is_not_verified(monkeypatch):
    body = _client(monkeypatch, read_failed=True).get("/api/positions").get_json()
    assert body["exposure_verified"] is False, "交易所没答上且库里没行＝没读到，不是清仓"
    assert body["state"] == "error", body
    assert any("unreadable" in g for g in body["gaps"]), body["gaps"]


# ---------------------------------------------------------------------------
# /api/positions/risk
# ---------------------------------------------------------------------------
def test_risk_endpoint_does_not_fabricate_the_equity_denominator(monkeypatch):
    """`:240` 的 `1` 会让集中度变成 margin/1，本轮改成 None。"""
    body = _client(monkeypatch, positions=[POSITION_ROW]).get("/api/positions/risk").get_json()
    assert body["total_equity"] is None, body
    assert body["equity_source"] == "unavailable"
    assert "equity_unavailable" in json.dumps(body["gaps"], ensure_ascii=False)
    assert body["positions"][0]["breakdown"]["concentration"]["value"] == "n/a"
    assert ENVELOPE_KEYS | {"total_equity", "equity_source"} <= set(body)


def test_risk_endpoint_uses_the_real_equity_when_readable(monkeypatch):
    body = _client(monkeypatch, positions=[POSITION_ROW],
                   account={"totalEq": "100"}).get("/api/positions/risk").get_json()
    assert body["total_equity"] == 100.0
    assert body["equity_source"] == "exchange"
    assert body["exposure_verified"] is True
    assert body["positions"][0]["breakdown"]["concentration"]["value"] == "10.0%"


def test_risk_endpoint_error_state_is_labeled(monkeypatch):
    body = _client(monkeypatch, fetch_error=RuntimeError("timeout")).get("/api/positions/risk").get_json()
    assert body["state"] == "error" and body["exposure_verified"] is False
    assert "timeout" in body["error"]


def test_the_two_position_exits_use_one_ruler(monkeypatch):
    """两个出口的判据字段必须同值，否则「按哪个字段读敞口」又变回口头约定。"""
    ok = _client(monkeypatch, account={"totalEq": "100"}).get("/api/positions").get_json()
    risk = _client(monkeypatch, account={"totalEq": "100"}).get("/api/positions/risk").get_json()
    for key in ("state", "source", "gaps", "exposure_verified"):
        assert ok[key] == risk[key], (key, ok.get(key), risk.get(key))


# ---------------------------------------------------------------------------
# 取数层：None vs [] 才是本次修复的落点（熔断短路那一条连日志都不打）
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload


class _Ctx:
    def __init__(self, *, circuit=False, response=None, error=None):
        self.circuit, self.response, self.error = circuit, response, error
        self._answers = {}
        self.cached = 0
        self.failed = 0
        self.requested = 0
        # 披露：rest_url 是桩子里写死的，不从真实 config.yaml 继承
        self.config = {"okx": {"rest_url": "https://www.okx.com", "proxy": None}}

    def get_cached_okx(self, key):
        return None

    def okx_circuit_open(self):
        return self.circuit

    def set_cached_okx(self, key, data):
        self.cached += 1

    def set_cached_okx_fail(self, key):
        self.failed += 1

    def open_okx_circuit(self):
        pass

    # #377 起真实 DashboardContext 多了这两个方法；桩子必须跟着长，
    # 否则被测函数会走进 except 把「答上了」读成「没读到」——接口漂移的信号，不是噪声。
    def mark_okx_answer(self, key):
        self._answers[key] = _t.time()

    def get_okx_last_answer(self, key):
        return getattr(self, "_answers", {}).get(key)

    def get_okx_session(self):
        outer = self

        class _Session:
            def get(self, *a, **kw):
                outer.requested += 1
                if outer.error:
                    raise outer.error
                return outer.response

        return _Session()


def _readers(monkeypatch, ctx):
    import dashboard_api
    monkeypatch.setattr(dashboard_api, "_ctx", ctx, raising=False)
    monkeypatch.setattr(dashboard_api, "get_okx_headers", lambda *a, **k: {}, raising=False)
    return dashboard_api, ctx


def test_circuit_short_circuit_is_no_longer_reported_as_flat(monkeypatch):
    """旧行为：熔断打开 → `return []` 且零日志；新行为：None（没读到）。"""
    api, ctx = _readers(monkeypatch, _Ctx(circuit=True))
    assert api.fetch_okx_positions_checked() is None
    assert ctx.requested == 0, "判据没走到熔断分支，本用例是假绿"
    assert api.fetch_okx_positions() == [], "兼容包装必须继续把失败塌成 []（既有调用方不变）"


@pytest.mark.parametrize("payload,error", [
    ({"code": "50110", "msg": "ip not in whitelist"}, None),
    ({"code": "0", "data": "不是列表"}, None),
    (None, RuntimeError("proxy 连接被重置")),
])
def test_unsuccessful_reads_never_look_like_a_verified_account(monkeypatch, payload, error):
    resp = None if payload is None else _Resp(payload)
    ctx = _Ctx(response=resp, error=error)
    api, ctx = _readers(monkeypatch, ctx)
    assert api.fetch_okx_positions_checked() is None, "非 0 code / 非列表 / 异常都必须报「没读到」"
    assert ctx.requested == 1 and ctx.failed == 1, (ctx.requested, ctx.failed)


def test_answered_empty_is_a_list_and_gets_cached(monkeypatch):
    ctx = _Ctx(response=_Resp({"code": "0", "data": []}))
    api, ctx = _readers(monkeypatch, ctx)
    assert api.fetch_okx_positions_checked() == []
    assert ctx.requested == 1 and ctx.failed == 0
    assert ctx.cached == 1, "交易所答复没进缓存 ⇒ 每次轮询都发真请求（429 风险）"


def test_non_200_is_a_failure_not_an_empty_answer(monkeypatch):
    api, ctx = _readers(monkeypatch, _Ctx(response=_Resp({"code": "0", "data": []}, status=500)))
    assert api.fetch_okx_positions_checked() is None, "HTML 错误页被当成合法空仓"
    assert ctx.failed == 1


def test_the_conflating_reader_is_gone_from_the_http_exits():
    """`core_data_routes` 里的两个持仓出口不许再调用会塌成 [] 的旧读法。"""
    src = _src("dashboard/core_data_routes.py")
    block = src[src.index("def get_positions():"):src.index("@app.route('/api/trades'")]
    assert "fetch_okx_positions_checked()" in block
    assert "api.fetch_okx_positions()" not in block, "持仓出口又用回塌成 [] 的读法＝#371 复发"


# ---------------------------------------------------------------------------
# /api/overview
# ---------------------------------------------------------------------------
def test_overview_does_not_invent_equity_from_an_empty_table(monkeypatch):
    """`:112` 的 `128.54` 是被造出来的权益。"""
    assert "128.54" not in _src("dashboard/core_data_routes.py"), "硬编码假权益仍在源码里"
    body = _client(monkeypatch, account=None).get("/api/overview").get_json()
    assert body["account"]["total_equity"] == 0
    assert body["account"]["data_available"] is False


# ---------------------------------------------------------------------------
# 越界披露：本轮不修，但必须可数
# ---------------------------------------------------------------------------
ENGINE_FAKE_EQUITY = '            total_equity = float(account_data.get("totalEq", 1)) if account_data else 1'


def test_fake_equity_sites_are_a_declared_closed_set():
    """假分母站点是封闭集，且**分母口径**必须写明（#374）。

    `git grep` 只搜已入库文件：本文件为了红证把那行源码原样抄成 `ENGINE_FAKE_EQUITY`，
    未入库时它恒不在分母里 ⇒ 判据「恒绿」，`1ec7fd2` 入库当天立刻自指（21:59 全量回归实测）。
    所以这里不悄悄排除，而是把两侧各钉死：生产面只许 `dashboard/engine.py`，
    测试面只许本文件——再有人抄这行，就会顶到 `measured` 这条断言上。
    """
    out = subprocess.run(["git", "-C", ROOT, "grep", "-l", 'get("totalEq", 1)', "--", "*.py"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    hits = sorted(out.split())
    prod = [f for f in hits if not f.startswith("tests/")]
    measured = [f for f in hits if f.startswith("tests/")]
    this_file = os.path.relpath(__file__, ROOT).replace(os.sep, "/")
    assert prod == ["dashboard/engine.py"], f"假分母生产站点集合变了：{prod}"
    assert measured == [this_file], f"测试面自指集合变了（新抄这行的文件要在此披露）：{measured}"
    assert ENGINE_FAKE_EQUITY in _src("dashboard/engine.py"), \
        "engine.py 那行已被改动，请把 #371 的披露一并更新"


def test_envelope_predicate_is_defined_once_and_reused():
    src = _src("dashboard/core_data_routes.py")
    assert src.count("def _positions_envelope(") == 1
    assert src.count("_positions_envelope(") >= 3, "定义了却没在两个出口复用＝又长回两套"
    assert src.count('"exposure_verified"') == 1, "字段在 envelope 之外还被人手写字面量＝谓词会漂移"
