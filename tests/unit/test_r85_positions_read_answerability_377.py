# -*- coding: utf-8 -*-
"""r85（台账#377）：只读出口必须**问得到**，否则 #371 的诚实只是「诚实地说不知道」。

= 实盘成因（取证在 docs/ops/_r84_positions_latency_1126.txt，不是推测）=
11-26 00:0x–00:4x 我从 `/api/positions` 读到的是 `state="error"`＋`gaps=["positions_unreadable"]`，
而不是 #371 想要的 `exposure_verified=true` 空仓。根因不是 OKX 拒了（同一窗内我直连签名
`GET /api/v5/account/positions` 6/6 全部 `code 0`、`data=[]`），是**看板自己的读超时**：
`dashboard_api.py:310` 写死 `timeout=(1, 2)`——同一文件另两处 OKX 读（`:269` 账户、`:372` 权益）
都是 `(2, 3)`。实测该出口的持仓查询中位 **1712 ms**、p-max **2852 ms**（代理链路），
2 s 读预算连自己的 p-max 都盖不住 ⇒ 每次超时又 `_ctx.open_okx_circuit()` 全局短路 60 s，
于是「一次慢读」放大成「一分钟敞口盲区」。
后果：我判断「是否已清仓、能不能下开仓令」的安全谓词长期不可用（#371 把它写成可测，
但取不到数）。本文件把三件事钉住：读预算对齐文件内同一把尺、字面量不再各写一份、
以及盲区时长必须进 200 的 body。

= 本文件的判据 =
* 三处 OKX 同步读共用一个模块级常量；源码里不许再出现 `timeout=(` 字面量（可数）。
* 读预算必须盖得住实测 p-max（2852 ms）并留余量：`_OKX_READ_TIMEOUT[1] >= 3.0`。
* 成功答复必须留下时间戳；任何一次调用都能报出「上次交易所答复距今几秒」，
  取不到时报 `answer_age_unknown` gap，而不是把「没记录」说成「刚答过」。
* 熔断短路时 gaps 必须带 `circuit_open:<剩余秒>`——盲区从 60 s 变成可观测的数。
* 配对判据（#369 纪律）：`exposure_verified` 语义**不许**因放宽超时而变松——
  超时/熔断/非 200 一律 None ⇒ 出口仍是 `state="error"`、`exposure_verified=false`。
  本文件 test_ 定义 7 个（27 例含 r84 的 371 套），走新分支＝超时常量 ×3、答龄 ×3、熔断余量 ×1。
"""
import os
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

POSITION_ROW = {"instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "1"}


class _Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status
        self.text = "ok"

    def json(self):
        return self.payload


class _Ctx:
    """记录每次 requests 调用的 timeout 实参——判据要量的是**传进去的值**，不是注释。"""

    def __init__(self, *, circuit=False, response=None, answer_ts=None):
        self.circuit, self.response = circuit, response
        self.timeouts = []
        self.answer_ts = answer_ts
        self.config = {"okx": {"rest_url": "https://www.okx.com", "proxy": None}}
        self._answers = {}
        if answer_ts is not None:
            self._answers["positions"] = answer_ts

    def get_cached_okx(self, key):
        return None

    def okx_circuit_open(self):
        return self.circuit

    def open_okx_circuit(self):
        pass

    def set_cached_okx(self, key, data):
        pass

    def set_cached_okx_fail(self, key):
        pass

    def mark_okx_answer(self, key):
        self._answers[key] = time.time()

    def get_okx_last_answer(self, key):
        return self._answers.get(key)

    def okx_circuit_remaining(self):
        return 42.0 if self.circuit else 0.0

    def get_okx_session(self):
        ctx = self

        class _S:
            def get(self, *a, **kw):
                ctx.timeouts.append(kw.get("timeout"))
                return ctx.response

        return _S()


def _real_api(monkeypatch, ctx):
    import dashboard_api
    monkeypatch.setattr(dashboard_api, "_ctx", ctx, raising=False)
    monkeypatch.setattr(dashboard_api, "get_okx_headers", lambda *a, **k: {}, raising=False)
    return dashboard_api


def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# 读预算：一把尺，且盖得住实测 p-max
# ---------------------------------------------------------------------------
def test_positions_read_budget_covers_the_measured_p_max(monkeypatch):
    """实测 p-max 2852 ms：`(1, 2)` 让最诚实的那个读法必然自己掐死自己。"""
    api = _real_api(monkeypatch, _Ctx(response=_Resp({"code": "0", "data": [dict(POSITION_ROW)]})))
    assert api.fetch_okx_positions_checked() is not None
    assert len(api._ctx.timeouts) == 1
    connect, read = api._ctx.timeouts[0]
    assert read >= 3.0, f"读预算 {read}s 盖不住实测 p-max 2.852s（#377）"
    assert connect >= 2.0, "连接预算与同文件另两处 OKX 读不一致＝尺子分叉"


def test_all_okx_sync_reads_share_one_constant():
    """`:269`/`:310`/`:372` 三处必须引用同一个常量；字面量增殖＝下次只会修一个。"""
    src = _src("dashboard_api.py")
    assert src.count("timeout=_OKX_READ_TIMEOUT") == 3, "OKX 同步读没全用同一把尺"
    assert "timeout=(" not in src, "dashboard_api.py 里仍有写死的 timeout 字面量"


def test_the_constant_is_declared_once_and_is_the_loosest_observed_need():
    src = _src("dashboard_api.py")
    assert src.count("_OKX_READ_TIMEOUT = ") == 1
    body = src[src.index("_OKX_READ_TIMEOUT = "):]
    literal = body[body.index("(") + 1:body.index(")")].split(",")
    connect, read = float(literal[0]), float(literal[1])
    assert (connect, read) >= (2.0, 3.0), "常量本身低于实测所需（改判据前先给红证）"


# ---------------------------------------------------------------------------
# 盲区必须可数：上次答复时间 + 熔断剩余
# ---------------------------------------------------------------------------
def test_successful_answer_is_stamped(monkeypatch):
    api = _real_api(monkeypatch, _Ctx(response=_Resp({"code": "0", "data": []})))
    assert api.fetch_okx_positions_checked() == []
    assert api.okx_answer_age("positions") is not None, "答上了却没留时间戳＝盲区时长不可测"
    assert 0.0 <= api.okx_answer_age("positions") < 5.0


def test_answer_age_survives_a_later_failure(monkeypatch):
    """熔断/超时把本次读废掉，但「上次交易所答复是 40 秒前」是我能用的降级判据。"""
    ctx = _Ctx(circuit=True, answer_ts=time.time() - 40.0)
    api = _real_api(monkeypatch, ctx)
    assert api.fetch_okx_positions_checked() is None
    age = api.okx_answer_age("positions")
    assert age is not None and 39.0 <= age <= 45.0, age


def test_missing_answer_record_is_reported_not_invented(monkeypatch):
    api = _real_api(monkeypatch, _Ctx(circuit=True))
    assert api.okx_answer_age("positions") is None, "没记录却回 0＝把「从没答过」说成「刚答过」"


def test_circuit_short_circuit_exposes_remaining_blind_window(monkeypatch):
    import dashboard.core_data_routes as routes
    stub = types.ModuleType("dashboard_api")
    stub.fetch_okx_positions_checked = lambda: None
    stub.fetch_okx_positions = lambda: []
    stub._okx_circuit_open = lambda: True
    stub.circuit_remaining_sec = lambda: 42.0
    stub.okx_answer_age = lambda key: 90.0
    stub.get_db_connection = lambda: _NoDb()
    stub.get_system_health_summary = lambda: {}
    stub.load_config = lambda: {"strategies": {}}
    stub.calculate_used_margin = lambda: 0.0
    stub.fetch_okx_account = lambda: None
    monkeypatch.setitem(sys.modules, "dashboard_api", stub)
    from flask import Flask
    app = Flask(__name__)
    routes.register_routes(app)
    body = app.test_client().get("/api/positions").get_json()
    assert body["state"] == "error" and body["exposure_verified"] is False, "配对判据：超时放宽≠敞口已核实"
    assert any(g.startswith("circuit_open:") for g in body["gaps"]), body["gaps"]
    assert body["last_answer_age_sec"] == 90.0, "盲区时长没进 200 的 body"


class _NoDb:
    def cursor(self):
        class _C:
            def execute(self, *a):
                pass

            def fetchall(self):
                return []

            def fetchone(self):
                return None

            def close(self):
                pass

        return _C()

    def close(self):
        pass
