"""第 79 轮 台账#341/#342/#350/#352/#353：两条账户口径只读出口的路由存在性双证（C 类探针）。

为什么要这两条出口：11-25 的账户对齐取证原先只能在终端跑
`python scripts/ops/account_align.py`，跑完只剩聊天里的一行摘要——**引擎活着的时候没人愿意
为一次判读去开终端**，于是「交易所读不到、基准没吸收、文件被另一种 schema 覆盖」这些事
只能等下一轮重新采样。出口把同一把尺变成随时可问的读数（承 #272/#318/#330/#326 契约：
读不到也回 200，并把「读不到」写进 `state`/`gaps`）。

两个硬性约束在本批用测试钉住，而不是靠注释：
  1. **读侧不联网**（#326 常驻规则）——看板每次刷新都不能打交易所 API；
  2. **不与 CLI 各写一份判据**（#308 同族病）——出口必须走 `utils.account_alignment`
     这一份，否则一个说 7.31、另一个说 0。
"""

import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


@pytest.fixture()
def client():
    from flask import Flask

    import dashboard.alignment_routes as module

    app = Flask("r79_test")
    module.register_routes(app)
    return app.test_client()


def test_both_r79_exits_are_registered_on_the_app(client):
    """双证之一：路由真挂在 app 上（存在性），不是只写在文档里。

    两条出口单独成模块而不是塞进 `system_routes.register_routes`：后者 282 行是复杂度冻结
    基线，「加长 god function」是门禁明令禁止的方向（#321 拆分债）。所以这里同时证明
    `dashboard_api` 真的注册了它——否则模块存在但没人挂，端点照样 404。
    """
    rules = {str(r) for r in client.application.url_map.iter_rules()}
    for want in ("/api/system/account_alignment", "/api/system/exchange_reachability"):
        assert want in rules, f"{want} 未注册；已有: {sorted(r for r in rules if 'system' in r)}"
    src = open(os.path.join(REPO, "dashboard_api.py"), encoding="utf-8").read()
    assert "register_alignment_routes(app)" in src, (
        "模块写了但没挂到 app 上——路由存在性双证只证了一半"
    )


def _seed_db(tmp_path):
    """建一份带三张表的临时库——判据的空/缺分支由 gaps 证，不由「打不开」证。

    实盘形状（`sqlite3 .schema`）：`pnl_reconciliation.timestamp` 用空格分隔，
    `equity_curve.timestamp` 带 T，两套格式同一把尺都得吃下。
    """
    import sqlite3

    path = str(tmp_path / "trading.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE equity_curve (timestamp TEXT PRIMARY KEY, total_equity REAL, "
                 "available_balance REAL, used_margin REAL, data_source TEXT)")
    conn.execute("CREATE TABLE account_history (id TEXT PRIMARY KEY, timestamp TEXT, "
                 "total_equity REAL, available_balance REAL, used_margin REAL, margin_rate REAL)")
    conn.execute("CREATE TABLE pnl_reconciliation (id TEXT PRIMARY KEY, initial_capital REAL, "
                 "okx_equity REAL, okx_total_pnl REAL, db_realized_pnl REAL, unrealized_pnl REAL, "
                 "discrepancy REAL, unattributed REAL, timestamp TEXT, external_flow REAL, "
                 "funding_fee REAL, slippage_spread REAL, gap_alert INTEGER)")
    conn.execute("INSERT INTO equity_curve VALUES (?,?,?,?,?)",
                 ("2026-11-25T04:33:49.023710", 29.4297, 22.118, 7.3117, "exchange"))
    # 两行而不是一行：单行时「基准动不动」本身不可判（#323/#350 的同一课），
    # 所以必须给出事件前那一行，才能钉住「划转没被吸收」这个形状。
    conn.execute("INSERT INTO pnl_reconciliation (timestamp, initial_capital, okx_equity, "
                 "okx_total_pnl, db_realized_pnl, external_flow, gap_alert) "
                 "VALUES (?,?,?,?,?,?,?)",
                 ("2026-11-22 21:28:00.000000", 163.5233, 122.2561, -41.2672, -41.2672, 0.0, 0))
    conn.execute("INSERT INTO pnl_reconciliation (timestamp, initial_capital, okx_equity, "
                 "okx_total_pnl, db_realized_pnl, external_flow, gap_alert) "
                 "VALUES (?,?,?,?,?,?,?)",
                 ("2026-11-22 22:28:13.826410", 163.5233, 0.5289, -162.9944, -41.27, -121.7269, 1))
    conn.commit()
    conn.close()
    return path


def _seed_paths(tmp_path):
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    with open(paths["risk_status"], "w", encoding="utf-8") as fh:
        json.dump({"is_paused": True, "pause_reason": "operator", "current_equity": 29.4297,
                   "peak_equity": 30.0284, "available_balance": 22.118}, fh)
    with open(paths["global_state"], "w", encoding="utf-8") as fh:
        json.dump({"state": {"trading.paused": True},
                   "timestamp": "2026-11-25T04:33:49"}, fh)
    with open(paths["kill_switch"], "w", encoding="utf-8") as fh:
        json.dump({"enabled": True, "enabled_by": "risk_monitor:margin"}, fh)
    return paths


class _FrozenTime:
    """把尺子读的墙钟冻住：两次采样必须落在同一刻，否则比的是时钟不是判据。"""

    def __init__(self, epoch):
        self._epoch = epoch

    def time(self):
        return self._epoch


def _point_ruler_at_tmp(monkeypatch, tmp_path, db, epoch=None):
    import time as _time

    import utils.account_alignment as ruler

    paths = _seed_paths(tmp_path)
    monkeypatch.setattr(ruler, "db_path", lambda: db, raising=False)
    monkeypatch.setattr(ruler, "status_paths", lambda: paths, raising=False)
    monkeypatch.setattr(ruler, "time", _FrozenTime(_time.time() if epoch is None else epoch))
    return paths


def test_route_account_alignment_answers_200_with_every_section(client, monkeypatch, tmp_path):
    """出口必须把 CLI 依赖的**每一段**都渲染出来，缺一段就是「网页没这项、终端报了」。

    这里刻意用「有表但只有极少量行」的库：`table_absent` 分支在 #341 那批复核过，本批要钉的
    是路由契约（200 + 全段 + gaps 结构）。
    """
    db = _seed_db(tmp_path)
    _point_ruler_at_tmp(monkeypatch, tmp_path, db)
    r = client.get("/api/system/account_alignment")
    assert r.status_code == 200, (r.status_code, r.data[:400])
    body = r.get_json()
    assert body["db_readable"] is True, body
    for key in ("equity_curve", "account_history", "fund_flow", "pause_surfaces",
                "equity_baseline", "risk_budget_basis", "capital_peak",
                "account_history_lag"):
        assert key in body, f"出口少了 {key} 这一段，CLI 与网页就会各说一套"
    assert body["fund_flow"]["rows_scanned"] == 2, body["fund_flow"]
    assert body["fund_flow"]["unabsorbed_outflow_usdt"] == pytest.approx(-121.7269, abs=1e-4), (
        "121.7 的划转没被基准吸收却不在出口里——这正是 okx_total_pnl=-162.99 的来源（台账#350）"
    )
    assert body["fund_flow"]["stale_baseline_rows_max"] == 1, body["fund_flow"]


def test_route_account_alignment_on_an_unopenable_db_is_200_not_500(client, monkeypatch, tmp_path):
    """库打不开（缺文件）时：出口照回 200，将「不可读」写进 gaps，绝不抛 500。"""
    _point_ruler_at_tmp(monkeypatch, tmp_path, str(tmp_path / "absent.db"))
    r = client.get("/api/system/account_alignment")
    assert r.status_code == 200, (r.status_code, r.data[:400])
    body = r.get_json()
    assert body["db_readable"] is False, "缺库被当成了可读库——所有段都会退化成空读数"
    assert body["equity_curve"]["gaps"] and body["fund_flow"]["gaps"], body


def test_route_exchange_reachability_answers_without_touching_network(client, monkeypatch):
    """可达性出口在测试里必须一次网络请求都不发（#326）：发了就抛，抛了就不是 200。"""
    import utils.exchange_reachability as reach
    import utils.status_file as sf

    def _boom(*a, **k):
        raise AssertionError("只读出口发了网络请求（台账#326 常驻规则被破）")

    monkeypatch.setattr(reach, "probe_reachability", _boom, raising=False)
    monkeypatch.setattr(sf, "default_data_path", lambda name=None: None, raising=False)
    r = client.get("/api/system/exchange_reachability")
    assert r.status_code == 200, (r.status_code, r.data[:300])
    body = r.get_json()
    assert body.get("state"), body
    if body["state"] == "test_session":
        assert body["gaps"], "退让必须可归因，不能只给一个和「没记录」同形的空读数"


def test_exit_and_cli_share_one_ruler(client, monkeypatch, tmp_path):
    """一把尺的正向证据：同一份盘，出口体与 `alignment_report()` 逐字段相等。

    判据用 `sort_keys` 序列化整段对比而不是挑几个字段——挑字段等于把「其余字段可以不同」
    写进了契约，而那正是 #308 复发的形状。
    """
    from utils.account_alignment import alignment_report

    db = _seed_db(tmp_path)
    _point_ruler_at_tmp(monkeypatch, tmp_path, db)
    served = client.get("/api/system/account_alignment").get_json()
    # 出口自己会解析 config 路径（#345 的常量分母），这里必须同样注入，
    # 否则比的是「谁记得传参」而不是「同一把尺」。
    direct = alignment_report(config_path=os.path.join(REPO, "config.yaml"))
    assert json.dumps(served, sort_keys=True, default=str) ==         json.dumps(direct, sort_keys=True, default=str), (
        "出口与 CLI 读到的不是同一把尺——下次就会出现一个说 7.31、另一个说 0（#308/#342）"
    )


def test_alignment_report_carries_no_credentials_in_its_gaps(client, monkeypatch, tmp_path):
    """出口体是暴露面（Bearer 之后仍可被日志/截图带走）：50110 自带 key 名，必须已过 redact。"""
    _point_ruler_at_tmp(monkeypatch, tmp_path, _seed_db(tmp_path))
    body = client.get("/api/system/account_alignment").get_json()
    blob = json.dumps(body, ensure_ascii=False, default=str)
    assert "OK-ACCESS-KEY" not in blob and "api_key" not in blob.lower(), (
        "出口体里出现了凭证字段名——渲染层不得把上游的原始错误直接抄进 body"
    )
    assert "***" in blob or "50110" not in blob, "50110 文案未经 redact 就进了出口体"
