"""台账#342/#172/#344 的对齐判据测试：一把尺，两侧都测（有缺口要报，没缺口不许报）。

实盘形状（11-25 11:5x，docs/ops/_r79_account_align_probe.txt）：
`equity_curve` 末行 avail=29.3925（本地派生）而最后一次交易所实测 avail=22.1180，
`account_history` 04:33:49.023710 两行 rate=1.0（dashboard）/ rate=0.0（引擎），
三张暂停面 risk_status=true / global_state=false / kill_switch=true 互不相同。
"""
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

from utils.account_alignment import (account_history_writer_dedup,  # noqa: E402
                                     alignment_gaps, capital_peak_reanchor,
                                     equity_curve_alignment, flow_absorbable,
                                     equity_baseline_state, fund_flow_alignment,
                                     open_readonly_db, pause_surfaces, risk_budget_basis,
                                     writer_lag, EQUITY_WINDOW_H)

LAST_EXCHANGE_TS = "2026-11-25T04:33:49.023710"
DERIVED_TS = "2026-11-25T11:52:24.232030"
EXCHANGE_AVAIL = 22.117960063878993
DERIVED_AVAIL = 29.392522943201083


def _db(tmp_path, with_source=True):
    path = str(tmp_path / "trading.db")
    conn = sqlite3.connect(path)
    cols = "timestamp TEXT PRIMARY KEY, total_equity REAL, available_balance REAL, used_margin REAL"
    if with_source:
        cols += ", data_source TEXT DEFAULT 'exchange'"
    conn.execute(f"CREATE TABLE equity_curve ({cols})")
    conn.execute("CREATE TABLE account_history (id TEXT PRIMARY KEY, timestamp TEXT, "
                 "total_equity REAL, available_balance REAL, used_margin REAL, margin_rate REAL)")
    # 实盘 `pnl_reconciliation.timestamp` 是**空格**分隔（`2026-11-22 22:28:13.826410`），
    # 而 `equity_curve.timestamp` 带 T——判据两侧都得吃下，否则窗口谓词会静默漏行。
    conn.execute("CREATE TABLE pnl_reconciliation (id TEXT PRIMARY KEY, initial_capital REAL, "
                 "okx_equity REAL, okx_total_pnl REAL, db_realized_pnl REAL, "
                 "unrealized_pnl REAL, discrepancy REAL, unattributed REAL, timestamp TEXT, "
                 "external_flow REAL, funding_fee REAL, slippage_spread REAL, gap_alert INTEGER)")
    return path, conn


def _insert_equity(conn, with_source):
    rows = [(LAST_EXCHANGE_TS, 29.4297, EXCHANGE_AVAIL, 7.3117, "exchange"),
            (DERIVED_TS, 29.4297, DERIVED_AVAIL, 0.0, "local_derived_no_exchange_seen")]
    for ts, eq, avail, used, src in rows:
        if with_source:
            conn.execute("INSERT INTO equity_curve (timestamp, total_equity, "
                         "available_balance, used_margin, data_source) VALUES (?,?,?,?,?)",
                         (ts, eq, avail, used, src))
        else:
            conn.execute("INSERT INTO equity_curve (timestamp, total_equity, "
                         "available_balance, used_margin) VALUES (?,?,?,?)",
                         (ts, eq, avail, used))
    conn.commit()


def test_gap_between_derived_row_and_last_exchange_read_is_measured(tmp_path):
    """#342 有缺口时必须量出数值与时间差——这正是 7.27 USDT 冒充成实测的形状。"""
    path, conn = _db(tmp_path, with_source=True)
    _insert_equity(conn, True)
    conn.close()
    ro = open_readonly_db(path)
    try:
        out = equity_curve_alignment(ro)
    finally:
        ro.close()
    assert out["gaps"] == [], out["gaps"]
    assert out["last_row"]["data_source"] == "local_derived_no_exchange_seen"
    assert out["avail_gap_usdt"] == pytest.approx(DERIVED_AVAIL - EXCHANGE_AVAIL, abs=1e-6)
    assert out["seconds_since_exchange_read"] == pytest.approx(
        (datetime.fromisoformat(DERIVED_TS) - datetime.fromisoformat(LAST_EXCHANGE_TS)
         ).total_seconds(), abs=1.0)
    assert out["source_counts_last_60min"] is not None


def test_absent_source_column_names_the_gap_without_hiding_the_row(tmp_path):
    """旧库没迁移：末行数字照印，但「来源」结论必须缺席——NULL 不许当成 exchange（#263/#265）。"""
    path, conn = _db(tmp_path, with_source=False)
    _insert_equity(conn, False)
    conn.close()
    ro = open_readonly_db(path)
    try:
        out = equity_curve_alignment(ro)
    finally:
        ro.close()
    assert out["data_source_column_present"] is False
    assert out["last_row"]["available_balance"] == pytest.approx(DERIVED_AVAIL)
    assert out["gaps"] and "data_source_column_absent" in out["gaps"][0]
    assert "avail_gap_usdt" not in out, "列缺失却给出来源差值，等于凭空造读"


def test_double_writer_divergent_rate_is_counted(tmp_path):
    """#172：同一时刻两行、rate 口径相反（used/equity 与 1-used/equity）要数出来。"""
    path, conn = _db(tmp_path)
    conn.execute("INSERT INTO account_history VALUES (?,?,?,?,?,?)",
                 ("2026-11-25 04:33:49.023710", LAST_EXCHANGE_TS, 29.4297, 22.118, 7.3117, 1.0))
    conn.execute("INSERT INTO account_history VALUES (?,?,?,?,?,?)",
                 ("2026-11-25T04:33:49.023710", LAST_EXCHANGE_TS, 29.4297, 22.118, 7.3117, 0.0))
    conn.commit()
    conn.close()
    ro = open_readonly_db(path)
    try:
        out = account_history_writer_dedup(ro)
    finally:
        ro.close()
    assert out["divergent_rate_groups"] == 1, out
    assert alignment_gaps({"account_history": out})["divergences"], "双写被量出却没进分歧清单"


def test_single_writer_is_not_reported_as_divergence(tmp_path):
    """反证：只有一行时不得报出「同刻双写」——否则这条判据永远在响，等于没有。"""
    path, conn = _db(tmp_path)
    conn.execute("INSERT INTO account_history VALUES (?,?,?,?,?,?)",
                 ("2026-11-25T04:33:49.023710", LAST_EXCHANGE_TS, 29.4297, 22.118, 7.3117,
                  7.3117 / 29.4297))
    conn.commit()
    conn.close()
    ro = open_readonly_db(path)
    try:
        out = account_history_writer_dedup(ro)
    finally:
        ro.close()
    assert out["divergent_rate_groups"] == 0
    assert out["duplicate_timestamp_rows_last"] == []


def test_pause_surfaces_reports_each_face_with_age_and_authority(tmp_path):
    """#344/#298：无来源块的 global_state 不许参与一致性判定，但反向落盘值仍要被点名。"""
    now = time.time()
    paths = _seed_pause_files(tmp_path, now, provenance=False)
    out = pause_surfaces(now=now, paths=paths)
    assert out["pause_faces_known"] == 1 and out["pause_faces_denominator"] == 2, \
        f"无权威源的 trading.paused 仍被当成一张可比面：{out}"
    assert out["surfaces_agree"] is None
    assert any("global_state_provenance_absent" in g for g in out["gaps"]), out["gaps"]
    assert out["global_state"]["age_s"] is not None
    merged = alignment_gaps({"equity_curve": {"gaps": []}, "account_history": {},
                             "pause_surfaces": out})
    assert any("#344" in d for d in merged["divergences"]), merged


def test_pause_faces_contradict_when_the_authority_is_registered(tmp_path):
    """权威源注册后 paused=false 而 risk_status=true ⇒ 直接判「互相矛盾」，不是不可判。"""
    now = time.time()
    paths = _seed_pause_files(tmp_path, now, provenance=True, authority="registered")
    out = pause_surfaces(now=now, paths=paths)
    assert out["pause_faces_known"] == 2 and out["surfaces_agree"] is False, out
    merged = alignment_gaps({"equity_curve": {"gaps": []}, "account_history": {},
                             "pause_surfaces": out})
    assert any("互相矛盾" in d for d in merged["divergences"]), merged


def _seed_pause_files(tmp_path, now, provenance=True, authority="absent"):
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    _write(paths["risk_status"], {"is_paused": True, "pause_reason": "operator"})
    blob = {"state": {"trading.paused": False},
            "timestamp": datetime.fromtimestamp(now).isoformat()}
    if provenance:
        blob["provenance"] = {"pause_authority": authority}
    _write(paths["global_state"], blob)
    _write(paths["kill_switch"], {"enabled": True, "reason": "realtime_risk risk_margin",
                                 "enabled_by": "risk_monitor:margin"})
    return paths


def test_missing_files_are_states_not_zeros(tmp_path):
    now = time.time()
    paths = {k: str(tmp_path / f"{k}.json") for k in ("risk_status", "global_state", "kill_switch")}
    out = pause_surfaces(now=now, paths=paths)
    assert out["risk_status"]["state"] == "missing"
    assert out["pause_faces_known"] == 0, "文件不存在却被当成「知道并且是 false」"
    assert out["surfaces_agree"] is None
    assert alignment_gaps({"pause_surfaces": out})["divergences"] == []


def _write(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _budget_file(tmp_path, paths, total_equity=52.0, daily=1.56, per_trade=1.04):
    _write(os.path.join(os.path.dirname(paths["risk_status"]), "risk_budget_state.json"),
           {"enabled": True, "total_equity": total_equity, "daily_total_budget": daily,
            "max_per_trade_risk": per_trade,
            "last_update": datetime.now().isoformat()})


def test_risk_budget_basis_detects_the_config_constant_denominator(tmp_path):
    """#345 的正反两半：分母＝config 常量而账户另有其值时必须量出比值与「＝常量」两个事实。"""
    now = time.time()
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    _budget_file(tmp_path, paths)
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=29.4297,
                            configured_capital=52.0, current_equity=29.4297)
    assert out["basis_matches_account"] is False, out
    assert out["matches_configured_capital"] is True, "分母明明就是常量却没说出来"
    assert out["basis_ratio"] == pytest.approx(52.0 / 29.4297, abs=0.001)
    merged = alignment_gaps({"risk_budget_basis": out})
    assert any("#345" in d for d in merged["divergences"]), merged


def test_risk_budget_basis_agrees_with_the_account_baseline(tmp_path):
    """反证：分母就是账户实测值时不得报 #345，否则这条判据永远在响。"""
    now = time.time()
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    _budget_file(tmp_path, paths, total_equity=29.4297, daily=0.8829, per_trade=0.5886)
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=29.4297,
                            configured_capital=52.0, current_equity=29.4297)
    assert out["basis_matches_account"] is True, out
    assert out["matches_configured_capital"] is False
    assert alignment_gaps({"risk_budget_basis": out})["divergences"] == []


def test_risk_budget_basis_without_an_injected_constant_never_answers_false(tmp_path):
    """#345 的反面：分母没注入时不许印 `matches_configured_capital: false`。

    `false` 是一次断言（「不等于常量」），而当时的真相是「本轮没拿到常量」。
    11-25 实测：`alignment_report()` 不带 `config_path` 调用就会印出 false，
    看板与 CLI 于是有了两条不同的「看起来有结论」的路径。
    """
    now = time.time()
    paths = {k: str(tmp_path / f"{k}.json") for k in ("risk_status", "global_state", "kill_switch")}
    _budget_file(tmp_path, paths)
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=29.4297,
                            configured_capital=None, current_equity=29.4297)
    assert "matches_configured_capital" not in out, (
        f"分母缺席却给出布尔结论: {out.get('matches_configured_capital')}"
    )
    assert out["basis_ratio"] == pytest.approx(52.0 / 29.4297, abs=0.001),         "常量缺席不影响与账户基准的比值，那一半照样要量出来"


def test_configured_capital_without_a_path_is_a_gap_not_a_none(tmp_path):
    """路径没注入时必须是可归因的 gap，而不是 `None`——后者与「配置里真是 null」同形（#264）。"""
    from utils.account_alignment import configured_total_capital

    value, gap = configured_total_capital(None)
    assert value is None and gap and "config_path_not_supplied" in gap, (value, gap)
    value, gap = configured_total_capital(str(tmp_path / "nope.yaml"))
    assert value is None and gap and gap.startswith("configured_capital_unreadable"), (value, gap)
    good = tmp_path / "config.yaml"
    good.write_text("trading:\n  total_capital: 52\n", encoding="utf-8")
    assert configured_total_capital(str(good)) == (52.0, None)


def test_risk_budget_basis_without_a_baseline_is_a_gap_not_a_verdict(tmp_path):
    """没有账户基准时只能说「量不了」，不能拿 config 常量自己给自己当尺。"""
    now = time.time()
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    _budget_file(tmp_path, paths)
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=None,
                            configured_capital=52.0)
    assert any("no_account_equity_baseline" in g for g in out["gaps"]), out
    assert "basis_matches_account" not in out
    assert alignment_gaps({"risk_budget_basis": out})["divergences"] == []


def _recon_rows():
    """11-22 22:28 起实盘逐字采样的对账链（`pnl_reconciliation`）。

    关键是三件事同时成立：流出 −121.7269 被记下了、基准仍是事件前的 163.5233、
    于是 `okx_total_pnl` 写成 −162.99（比账户权益大 300 倍）。
    """
    return [
        ("2026-11-22 21:27:49.680269", 163.52326069808933, 122.25580176966355,
         -41.26745892842578, -163.03889684396674 * 0, 0.01603401267503557, 1),
        ("2026-11-22 22:28:13.826410", 163.52326069808933, 0.528909359571275,
         -162.99435133851804, 0.04454550544870095, -121.72689241009228, 1),
        ("2026-11-22 23:28:21.256970", 163.52326069808933, 0.5288535517427786,
         -162.99440714634656, 0.04454550544870095, -5.5807828496456935e-05, 1),
        ("2026-11-23 00:28:52.430807", 163.52326069808933, 0.5289602952328732,
         -162.99430040285645, 0.04454550544870095, 0.00010674349009465178, 1),
        # 11-23 11:27 基准自己跳了一个量级（不是资金流解释得通的）
        ("2026-11-23 11:27:50.672882", 0.5291131401065781, 0.5282864369020306,
         -0.0008267032045474743, 0.04424850544870296, 0.0002556580693291455, 0),
        # 11-24 00:13 入金 +29.4569 被吸收了（低于上限）——反证半边
        ("2026-11-24 00:13:56.089969", 29.986020798778327, 29.99896267370946,
         0.012941874931133412, 0.04424850544870296, 29.45690765867175, 0),
        ("2026-11-24 01:14:11.362351", 0.5288161220934567, 29.998035731246727,
         29.46921960915327, 0.04424850544870296, -0.0009269424627333933, 1),
    ]


def _seed_recon(conn, rows=None):
    for idx, (ts, cap, eq, pnl, realized, flow, alert) in enumerate(rows or _recon_rows()):
        conn.execute("INSERT INTO pnl_reconciliation (id, timestamp, initial_capital, "
                     "okx_equity, okx_total_pnl, db_realized_pnl, external_flow, gap_alert) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (f"r{idx}", ts, cap, eq, pnl, realized, flow, alert))
    conn.commit()


def test_fund_flow_outflow_larger_than_the_cap_is_recorded_but_never_absorbed(tmp_path):
    """#350 正半：划走的 121.7 进了台账却没进基准 ⇒ 盈亏口径含着本金。

    上限 `max(okx_equity*0.5, 100.0)` 用的是**事件后**权益（0.53），所以这笔永远超界；
    判据必须同时说出「事件量级」「上限」「基准没动」「基准原地不动多少行」。
    """
    path, conn = _db(tmp_path)
    _seed_recon(conn)
    conn.close()
    ro = open_readonly_db(str(path))
    try:
        out = fund_flow_alignment(ro)
    finally:
        ro.close()
    events = out["events"]
    big = [e for e in events if e["external_flow_usdt"] < -100]
    assert len(big) == 1, f"121.7 的流出没被当成资金流事件：{events}"
    assert big[0]["cap_usdt"] == pytest.approx(100.0), "上限不是 100 的地板，尺子读错了"
    assert big[0]["cap_basis"] == "post_event_equity", big[0]
    assert big[0]["absorbable"] is False
    assert big[0]["baseline_moved"] is False, "基准明明没动却被判成已吸收"
    assert out["unabsorbed_total_usdt"] == pytest.approx(-121.726892, abs=1e-3), out
    assert out["stale_baseline_rows_max"] == 3, \
        f"未吸收之后基准原地不动的行数没量出来：{out['stale_baseline_rows_max']}"
    merged = alignment_gaps({"fund_flow": out})
    assert any("#350" in d for d in merged["divergences"]), merged


def test_fund_flow_inflow_under_the_cap_is_absorbed_and_not_reported(tmp_path):
    """#350 反半：+29.4569 低于上限、基准随之上移 ⇒ 不许报未吸收。

    没有这一半，判据就退化成「只要有资金流就报警」，永远响。
    """
    path, conn = _db(tmp_path)
    _seed_recon(conn, [
        ("2026-11-23 23:13:43.339572", 0.5291131401065781, 0.5420550150377104,
         0.012941874931132302, 0.04424850544870296, 0.0022151330637635303, 0),
        ("2026-11-24 00:13:56.089969", 29.986020798778327, 29.99896267370946,
         0.012941874931133412, 0.04424850544870296, 29.45690765867175, 0)])
    conn.close()
    ro = open_readonly_db(str(path))
    try:
        out = fund_flow_alignment(ro)
    finally:
        ro.close()
    assert len(out["events"]) == 1, out
    assert out["events"][0]["absorbable"] is True
    assert out["events"][0]["baseline_moved"] is True, "基准从 0.5291 抬到 29.986 却没被判成动过"
    assert out["absorbed_total_usdt"] == pytest.approx(29.456908, abs=1e-4)
    assert out["unabsorbed_total_usdt"] == 0.0, out
    assert out["stale_baseline_rows_max"] == 0
    merged = alignment_gaps({"fund_flow": out})
    assert merged["divergences"] == [], merged


def test_fund_flow_single_row_cannot_claim_the_baseline_stayed(tmp_path):
    """只有一行时「基准没动」是无从判断，不能算成「未吸收」，也不能算成「已吸收」。"""
    path, conn = _db(tmp_path)
    _seed_recon(conn, [("2026-11-22 22:28:13.826410", 163.52326069808933, 0.528909359571275,
                        -162.99435133851804, 0.04454550544870095, -121.72689241009228, 1)])
    conn.close()
    ro = open_readonly_db(str(path))
    try:
        out = fund_flow_alignment(ro)
    finally:
        ro.close()
    assert out["events"][0]["baseline_moved"] is None, out
    assert out["events"][0]["absorbable"] is False, "上限判定本身不依赖前一行，仍要说得出"
    assert out["unabsorbed_total_usdt"] == 0.0 and out["absorbed_total_usdt"] == 0.0
    assert any("baseline_move_unknown" in g for g in out["gaps"]), out["gaps"]
    assert alignment_gaps({"fund_flow": out})["divergences"] == []


def test_baseline_jumps_are_carried_with_their_explanation_status(tmp_path):
    """#351：基准自己跳了 5 次，其中只有资金流解释得通的不算「无解释」。"""
    path, conn = _db(tmp_path)
    _seed_recon(conn)
    conn.close()
    ro = open_readonly_db(str(path))
    try:
        out = fund_flow_alignment(ro)
    finally:
        ro.close()
    assert out["rows_scanned"] == 7, "分母没报，读者无从判断这是几行的结论"
    assert out["baseline_jump_count"] == 3, out["baseline_jumps"]
    deltas = [j["delta"] for j in out["baseline_jumps"]]
    assert pytest.approx(deltas[2], abs=1e-6) == 0.5288161220934567 - 29.986020798778327
    unexplained = out["unexplained_baseline_jumps"]
    assert len(unexplained) == 2, f"跳变动机被全部归因给资金流了：{out['baseline_jumps']}"
    merged = alignment_gaps({"fund_flow": out})
    assert any("#351" in d for d in merged["divergences"]), merged


def test_fund_flow_absent_table_is_a_gap_not_a_zero_flow(tmp_path):
    """没有对账表时必须说「不知道」，不能报「资金流为 0」——那会把 #350 判成已闭环。"""
    path, conn = _db(tmp_path)
    conn.execute("ALTER TABLE pnl_reconciliation DROP COLUMN external_flow")
    conn.commit()
    conn.close()
    ro = open_readonly_db(str(path))
    try:
        out = fund_flow_alignment(ro)
    finally:
        ro.close()
    assert out["events"] == []
    assert any("column_absent:external_flow" in g for g in out["gaps"]), out
    assert alignment_gaps({"fund_flow": out})["divergences"] == []


def test_flow_absorbable_predicate_mirrors_the_reconciler():
    """一把尺：判据里的上限必须与写侧 `risk/pnl_reconciler.py` 逐字同源（#350）。

    门禁不得重写探针的谓词——这里反过来：探针复述写侧的常量，写侧改了而探针没跟上就红。
    """
    assert flow_absorbable(-121.7269, 0.5289)["absorbable"] is False
    assert flow_absorbable(-29.4569, 29.99)["absorbable"] is True
    assert flow_absorbable(-29.4569, 29.99)["cap_basis"] == "post_event_equity"
    assert flow_absorbable(-900.0, 4000.0)["cap_usdt"] == pytest.approx(2000.0)
    assert flow_absorbable(-900.0, 4000.0)["cap_basis"] == "equity_ratio"
    src = open(os.path.join(os.path.dirname(__file__), "..", "..",
                            "risk", "pnl_reconciler.py"), encoding="utf-8").read()
    assert "max_single_flow = max(okx_equity * 0.5, 100.0)" in src, \
        "写侧的上限改了，判据里的 SINGLE_FLOW_CAP_* 还在按旧尺复述（#350 一把尺）"


def test_capital_peak_drawdown_counts_external_withdrawal_as_loss(tmp_path):
    """#346（改写）：峰值不随划转下调 ⇒ 79% 回撤里混着被划走的本金。

    上一轮我写的前提「峰值超过全部实测权益、不可能」被自己的测量证伪：整表
    MAX(total_equity)=542.49（9 月的更大资金周期），140.0089 当时合法。真正的缺陷是
    峰值与外部资金流两套账互不知情，所以判据换成「同窗未吸收资金流 + 窗口声明」。
    """
    now = time.time()
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    _write(paths["risk_status"], {"is_paused": True, "pause_reason": "operator",
                                  "current_equity": 29.4157,
                                  "peak_equity": 140.0089, "effective_peak": 140.0089})
    db = str(tmp_path / "trading.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE equity_curve (timestamp TEXT PRIMARY KEY, total_equity REAL, "
                 "available_balance REAL, used_margin REAL)")
    conn.execute("CREATE TABLE pnl_reconciliation (id TEXT PRIMARY KEY, initial_capital REAL, "
                 "okx_equity REAL, okx_total_pnl REAL, db_realized_pnl REAL, "
                 "unrealized_pnl REAL, discrepancy REAL, unattributed REAL, timestamp TEXT, "
                 "external_flow REAL, funding_fee REAL, slippage_spread REAL, gap_alert INTEGER)")
    # 窗内两行（带 T），窗外一行更大（应当被窗口排除）
    inside = (datetime.now() - timedelta(hours=6)).isoformat()
    conn.execute("INSERT INTO equity_curve VALUES (?,?,?,?)",
                 (inside, 95.798897113879, 95.798897113879, 0.0))
    conn.execute("INSERT INTO equity_curve VALUES (?,?,?,?)",
                 ((datetime.now() - timedelta(hours=300)).isoformat(), 542.49, 500.0, 0.0))
    _seed_recon(conn)
    conn.commit()
    conn.close()
    out = capital_peak_reanchor(paths=paths, now=now, db=db)
    assert out["state"] == "ok"
    assert out["implied_drawdown_pct"] == pytest.approx(1 - 29.4157 / 140.0089, abs=1e-4)
    assert out["observed_max_equity"] == pytest.approx(95.798897, abs=1e-4), \
        "窗口没生效：542.49 那条 300h 前的行被算进来了"
    assert out["observed_max_rows_scanned"] == 1
    assert out["peak_exceeds_window_max"] is True
    assert out["unabsorbed_flow_usdt"] == pytest.approx(-121.726892, abs=1e-3)
    assert out["stale_baseline_rows"] == 3
    merged = alignment_gaps({"capital_peak": out})
    assert any("#346" in d and "划转" in d for d in merged["divergences"]), merged


def test_capital_peak_without_anchor_is_unjudgable_not_zero_drawdown(tmp_path):
    """实盘 11-25 形状：peak=effective_peak=current_equity=0 ⇒ 必须是缺口，不是 0% 回撤。"""
    now = time.time()
    paths = {"risk_status": str(tmp_path / "risk_status.json"),
             "global_state": str(tmp_path / "global_state.json"),
             "kill_switch": str(tmp_path / "kill_switch_state.json")}
    _write(paths["risk_status"], {"is_paused": True, "peak_equity": 0, "effective_peak": 0,
                                  "current_equity": 0.0, "initial_capital": 52.0})
    out = capital_peak_reanchor(paths=paths, now=now, db=str(tmp_path / "trading.db"))
    assert out["implied_drawdown_pct"] is None if "implied_drawdown_pct" in out else True
    assert any("peak_equity_zero" in g for g in out["gaps"]), out
    assert alignment_gaps({"capital_peak": out})["divergences"] == []


def test_account_history_is_a_stale_stock_while_equity_curve_keeps_moving(tmp_path):
    """#347：两张表一张冻结一张照常追加 ⇒ 冻结那张的滞后必须被量出来，不能当活数读。"""
    now = time.time()
    path, conn = _db(tmp_path)
    conn.execute("INSERT INTO account_history (id, timestamp, total_equity, available_balance, "
                 "used_margin, margin_rate) VALUES (?,?,?,?,?,?)",
                 ("2026-11-25T04:33:49.023710", LAST_EXCHANGE_TS, 29.4297, 22.118,
                  7.3117, 7.3117 / 29.4297))
    _insert_equity(conn, False)
    conn.commit()
    conn.close()
    ro = open_readonly_db(path)
    try:
        ah = account_history_writer_dedup(ro)
        eq = equity_curve_alignment(ro)
    finally:
        ro.close()
    lag = writer_lag(ah, eq)
    assert lag["seconds_behind_equity_curve"] == pytest.approx(
        (datetime.fromisoformat(DERIVED_TS) - datetime.fromisoformat(LAST_EXCHANGE_TS)
         ).total_seconds(), abs=1.0)
    assert lag["frozen"] is True
    assert any("#347" in d for d in alignment_gaps({"account_history_lag": lag})["divergences"])


def test_open_readonly_db_returns_none_for_absent_file(tmp_path):
    assert open_readonly_db(str(tmp_path / "nope.db")) is None
    assert equity_curve_alignment(None)["gaps"] == ["db_missing"], \
        "缺库必须是一句「不知道」，不能是一个空的正常读数"


# ---------------------------------------------------------------- #352/#353（11-25 午后自捕）

def _paths(tmp_path):
    return {"risk_status": str(tmp_path / "risk_status.json"),
            "global_state": str(tmp_path / "global_state.json"),
            "kill_switch": str(tmp_path / "kill_switch_state.json")}


def test_never_initialized_equity_baseline_is_a_placeholder_not_a_reading(tmp_path):
    """#352 正半：pid=78012 自 11:23:24 起 96 次账户读取失败、0 次成功，盘上仍是 0.0/0。

    `risk/global_risk.py:216-225` 在账户不可读时 return False，`__init__` 的 :50-51 默认值
    就这么被 `get_risk_status()` 打印出来——读侧必须把它叫「占位」而不是「权益为 0」。
    """
    now = time.time()
    paths = _paths(tmp_path)
    _write(paths["risk_status"], {"is_paused": True,
                                  "pause_reason": "Equity baseline unavailable; "
                                                  "trading remains paused",
                                  "current_equity": 0.0, "peak_equity": 0,
                                  "effective_peak": 0, "available_balance": None,
                                  "drawdown": None, "daily_pnl": 0.0,
                                  "initial_capital": 52.0,
                                  "last_update": datetime.fromtimestamp(now).isoformat()})
    out = equity_baseline_state(now=now, paths=paths)
    assert out["state"] == "ok", out
    assert out["baseline_established"] is False
    assert any("equity_baseline_never_established" in g for g in out["gaps"]), out
    assert "current_equity=0.0" in "".join(out["evidence"])
    assert any("#352" in d for d in alignment_gaps({"equity_baseline": out})["divergences"])


def test_genuine_zero_equity_is_not_called_placeholder(tmp_path):
    """#352 反半：peak/可用余额/暂停原因都正常时，0 就是一个读数，不许冒充「从未建立」。

    没有这一半，判据会在真爆仓那天也报「只是没读到」——那是把保护性告警拆掉。
    """
    now = time.time()
    paths = _paths(tmp_path)
    _write(paths["risk_status"], {"is_paused": True, "pause_reason": "operator",
                                  "current_equity": 0.0, "peak_equity": 140.0089,
                                  "effective_peak": 140.0089, "available_balance": 22.118,
                                  "drawdown": 1.0, "daily_pnl": -12.3,
                                  "last_update": datetime.fromtimestamp(now).isoformat()})
    out = equity_baseline_state(now=now, paths=paths)
    assert out["baseline_established"] is True, out
    assert out["gaps"] == []
    assert alignment_gaps({"equity_baseline": out})["divergences"] == []


def test_risk_budget_basis_reads_the_competing_writer_shape(tmp_path):
    """#353：文件被 `risk_budget_engine._save_state` 覆盖成 snapshots 形状时仍要取到数，
    并且必须说出「自适应写主的 streak_lock 键此刻不在盘上」。
    """
    now = time.time()
    paths = _paths(tmp_path)
    _write(os.path.join(str(tmp_path), "risk_budget_state.json"),
           {"last_updated": datetime.fromtimestamp(now).isoformat(),
            "snapshots": [{"timestamp": datetime.fromtimestamp(now).isoformat(),
                           "total_equity": 52.0, "total_budget": 1.56},
                          {"timestamp": datetime.fromtimestamp(now).isoformat(),
                           "total_equity": 52.0, "total_budget": 1.56}]})
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=29.4297,
                            configured_capital=52.0)
    assert out["file_shape"] == "risk_budget_engine_snapshots", out
    assert out["total_equity"] == 52.0 and out["daily_total_budget"] == 1.56
    assert out["snapshot_count"] == 2
    merged = alignment_gaps({"risk_budget_basis": out})
    assert any("#353" in d for d in merged["divergences"]), merged


def test_risk_budget_basis_own_shape_does_not_claim_clobber(tmp_path):
    """#353 反半：写主自己的形状在场时不许报覆盖，否则这条判据天天响。"""
    now = time.time()
    paths = _paths(tmp_path)
    _budget_file(tmp_path, paths)
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=29.4297,
                            configured_capital=52.0, current_equity=29.4297)
    assert out["file_shape"] == "adaptive_risk_budget", out
    assert out["total_equity"] == 52.0
    assert not any("#353" in d for d in alignment_gaps({"risk_budget_basis": out})["divergences"])
    assert any("#345" in d for d in alignment_gaps({"risk_budget_basis": out})["divergences"])


def test_risk_budget_basis_unknown_shape_is_a_gap_not_a_silent_none(tmp_path):
    """第三种形状：只报「认不出来」，不许报「预算为 0/没有偏差」。"""
    now = time.time()
    paths = _paths(tmp_path)
    _write(os.path.join(str(tmp_path), "risk_budget_state.json"), {"foo": 1})
    out = risk_budget_basis(now=now, paths=paths, exchange_equity=29.4297,
                            configured_capital=52.0)
    assert out["file_shape"] is None and out["total_equity"] is None
    assert any("unknown_shape" in g for g in out["gaps"]), out
    assert alignment_gaps({"risk_budget_basis": out})["divergences"] == []


# ====================================================================
# 台账#346（改写）：锚点=0 与「窗口内根本没实测」是两件事，必须分开印
# ====================================================================

def test_anchor_zero_with_plenty_of_window_readings_is_its_own_divergence(tmp_path):
    """#346 实盘形状：peak_equity=0，而 72h 窗内 4014 行交易所实测、最大 124.53。

    改前这段事实被 `capital_peak_reanchor` 的 `if not peak: return out` 提前丢掉，
    于是出口只剩 #352 的「占位 0」，没人说出「锚点本可以从盘上恢复」——
    两个已知事实被降级成 None（本轮实测踩到，`_r79_account_align_probe4.txt`）。
    """
    import sqlite3

    path = str(tmp_path / "trading.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE equity_curve (timestamp TEXT, total_equity REAL, "
                 "available_balance REAL, used_margin REAL, data_source TEXT)")
    now = time.time()
    for i in range(30):  # 30 行窗内实测，最大 124.53
        ts = datetime.fromtimestamp(now - i * 120.0).isoformat()
        conn.execute("INSERT INTO equity_curve VALUES (?,?,?,?,?)",
                     (ts, 124.53 if i == 5 else 100.0 + i * 0.1, 90.0, 10.0, "exchange"))
    conn.commit()
    conn.close()

    paths = {k: str(tmp_path / f"{k}.json") for k in ("risk_status", "global_state", "kill_switch")}
    _write(paths["risk_status"], {"peak_equity": 0, "effective_peak": 0,
                                  "current_equity": 0.0, "daily_pnl": 0.0})
    cp = capital_peak_reanchor(paths=paths, now=now, db=path)
    assert cp["peak_equity"] == 0
    assert cp["observed_max_equity"] == pytest.approx(124.53), (
        "锚点为 0 就把窗口实测一起丢掉——操作者就看不出「锚点本可从盘上恢复」"
    )
    assert cp["observed_max_rows_scanned"] == 30, cp["observed_max_rows_scanned"]
    assert cp.get("implied_drawdown_pct") is None, "没有锚点却给出回撤，就是凭空造数"
    merged = alignment_gaps({"capital_peak": cp, "fund_flow": {"events": []},
                             "risk_budget_basis": {}, "equity_curve": {}, "account_history": {},
                             "pause_surfaces": {}, "equity_baseline": {}})
    hits = [d for d in merged["divergences"] if "#346" in d]
    assert len(hits) == 1, merged["divergences"]
    assert "4014" not in hits[0] and "30 行" in hits[0], hits[0]


def test_anchor_zero_without_any_window_reading_is_only_a_gap(tmp_path):
    """反证：窗内一行实测都没有时不许喊「锚点本可恢复」——那是另一件事（无数据）。"""
    import sqlite3

    path = str(tmp_path / "trading.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE equity_curve (timestamp TEXT, total_equity REAL, "
                 "available_balance REAL, used_margin REAL, data_source TEXT)")
    old = (datetime.now() - timedelta(days=200)).isoformat()
    conn.execute("INSERT INTO equity_curve VALUES (?,?,?,?,?)", (old, 500.0, 500.0, 0.0, "exchange"))
    conn.commit()
    conn.close()

    paths = {k: str(tmp_path / f"{k}.json") for k in ("risk_status", "global_state", "kill_switch")}
    _write(paths["risk_status"], {"peak_equity": 0, "effective_peak": 0, "current_equity": 0.0})
    cp = capital_peak_reanchor(paths=paths, now=time.time(), db=path)
    assert cp["observed_max_equity"] is None
    assert any("no_rows_in_window" in g for g in cp["gaps"]), cp["gaps"]
    merged = alignment_gaps({"capital_peak": cp, "fund_flow": {"events": []},
                             "risk_budget_basis": {}, "equity_curve": {}, "account_history": {},
                             "pause_surfaces": {}, "equity_baseline": {}})
    assert not [d for d in merged["divergences"] if "#346" in d], (
        f"窗口是空的却喊出「本可从盘上恢复」：{[d for d in merged['divergences'] if '#346' in d]}"
    )


def test_flow_window_counter_is_a_real_count_not_the_whole_table(tmp_path):
    """#350 的窗口分母：118 次全表事件与 72h 窗内事件必须分开，否则「合计」没有归属期。"""
    path, conn = _db(tmp_path)
    conn.execute("DELETE FROM pnl_reconciliation")
    now = datetime.now()
    for days_ago, flow in ((200.0, -900.0), (1.0, -121.726892)):
        ts = (now - timedelta(days=days_ago)).isoformat(sep=" ")
        conn.execute("INSERT INTO pnl_reconciliation (timestamp, initial_capital, okx_equity, "
                     "okx_total_pnl, db_realized_pnl, external_flow, gap_alert) VALUES (?,?,?,?,?,?,?)",
                     (ts, 163.5233, 0.5289, -162.99, -41.27, flow, 1))
    conn.commit()
    conn.close()
    ro = open_readonly_db(path)
    try:
        out = fund_flow_alignment(ro, now=time.time())
    finally:
        ro.close()
    assert out["rows_scanned"] == 2, out["rows_scanned"]
    assert out["events_in_window"] == 1, (
        f"200 天前那次被算进了 72h 窗：{out['events_in_window']}"
    )
    assert out["window_h"] == EQUITY_WINDOW_H


# ====================================================================
# 台账#354：暂停的所有权——r80 起「基准读通了」不再等于「暂停自动解除」
# ====================================================================

def _risk_with_pause(tmp_path, reason, paused=True):
    os.makedirs(str(tmp_path), exist_ok=True)
    paths = {k: str(tmp_path / f"{k}.json") for k in ("risk_status", "global_state", "kill_switch")}
    _write(paths["risk_status"], {"is_paused": paused, "pause_reason": reason,
                                  "current_equity": 0.0, "peak_equity": 0,
                                  "effective_peak": 0, "daily_pnl": 0.0})
    return paths


def test_engine_self_pause_is_named_as_engine_owned(tmp_path):
    """`pause_reason` 是权益基准缺失的自锁串 ⇒ 所有权必须写成 engine，不是 operator。

    实盘 11-25 12:4x：`risk_status.json` 里 `is_paused=true` 而理由正是这条串，
    也就是说 11-24 17:57:35 那次操作者下令的暂停，在这一次 boot 之后**已经不再由任何
    操作者态承接**（#286：boot 不恢复 `is_paused`）。
    r80 措辞翻转：这条分歧继续报「所有权在引擎」，但不再宣称基准可用就会自动解除——
    自动解除已在 `risk/global_risk.py` 被改成须运营者显式 `global_resume`。
    """
    paths = _risk_with_pause(tmp_path, "Equity baseline unavailable; trading remains paused")
    out = equity_baseline_state(now=time.time(), paths=paths)
    assert out["pause_owner"] == "engine:equity_baseline", out
    assert out["is_paused"] is True
    merged = alignment_gaps({"equity_baseline": out, "fund_flow": {"events": []}})
    hits = [d for d in merged["divergences"] if "#354" in d]
    assert len(hits) == 1, merged["divergences"]
    assert "global_resume" in hits[0], hits[0]
    assert "自动解除" not in hits[0], f"#354 修复后措辞仍把自动解除说成现状：{hits[0]}"


def test_operator_pause_does_not_get_mislabeled_as_self_clearing(tmp_path):
    """反证：理由是操作者文案时不得喊 #354——否则这条判据永远在响，等于没有。

    裸文案（不是 `[干预·…]` 前缀）在所有权四值里归 `engine:other_reason`：看板手打的
    reason 不等于接管，接管必须走 `global_pause` 干预信号——这条区分正是 r80 的判据。
    """
    paths = _risk_with_pause(tmp_path, "operator: 保持暂停（11-24 下令）")
    out = equity_baseline_state(now=time.time(), paths=paths)
    assert out["pause_owner"] == "engine:other_reason", out
    merged = alignment_gaps({"equity_baseline": out, "fund_flow": {"events": []}})
    assert not [d for d in merged["divergences"] if "#354" in d], merged["divergences"]


def test_resume_receipt_uses_the_engine_ruler_and_says_where_it_came_from(tmp_path):
    """装载版本（r67–r78）不导出解除回执：读侧用**同一个谓词**现算，并标明来源。"""
    from utils.pause_ownership import operator_claim

    paths = _risk_with_pause(tmp_path, "Equity baseline unavailable; trading remains paused")
    out = equity_baseline_state(now=time.time(), paths=paths)
    assert out["baseline_established"] is False
    assert out["resume_receipt_if_requested"] == "rejected:baseline_unavailable", out
    assert out["resume_receipt_source"] == "read_side_same_ruler"

    # 引擎导出优先：读侧不许替引擎改结论
    paths2 = _risk_with_pause(tmp_path / "e", "Equity baseline unavailable; trading remains paused")
    _write(paths2["risk_status"], {
        "is_paused": True, "pause_reason": "Equity baseline unavailable; trading remains paused",
        "resume_receipt_if_requested": "applied:equity_self_lock",
        "current_equity": 52.0, "peak_equity": 52.0, "effective_peak": 52.0,
        "available_balance": 10.0, "daily_pnl": 0.0})
    out2 = equity_baseline_state(now=time.time(), paths=paths2)
    assert out2["resume_receipt_if_requested"] == "applied:equity_self_lock", out2
    assert out2["resume_receipt_source"] == "engine_exported"

    # 运营者接管的暂停：所有权归 operator，回执天然是 applied:intervention_claim，#354 不再喊
    paths3 = _risk_with_pause(tmp_path / "o", operator_claim("dashboard_http", "保持暂停"))
    out3 = equity_baseline_state(now=time.time(), paths=paths3)
    assert out3["pause_owner"] == "operator:intervention", out3
    assert out3["resume_receipt_if_requested"] == "applied:intervention_claim"
    merged3 = alignment_gaps({"equity_baseline": out3, "fund_flow": {"events": []}})
    assert not [d for d in merged3["divergences"] if "#354" in d], merged3["divergences"]


def test_the_auto_clear_is_gone_where_the_judgment_no_longer_claims_it():
    """判据改了口，代码就得改了形：r79 那处「基准可用即自动解除」必须已经消失。

    这不是文本匹配凑数——`alignment_gaps` 的措辞从前指着 `start()`/`_monitor_loop` 的自动
    解除；如果哪天有人把它加回来，那句话又会变成假的，而读的人无从发现。
    """
    src = open(os.path.join(REPO, "risk", "global_risk.py"), encoding="utf-8").read().splitlines()
    sentinel = 'if self._pause_reason == "Equity baseline unavailable; trading remains paused":'
    assert [i for i, l in enumerate(src) if l.strip() == sentinel] == [], (
        "自锁串又被当成「自动解除的钥匙」 ⇒ #354 的措辞必须改回去，这条闸门与那句话只能一起动")
    # 理由串只能由常量写入（手抄一份就是第二把尺），且写点各 1 处、写在 `_is_paused = True` 之后
    set_sites = [i for i, l in enumerate(src)
                 if l.strip() == "self._pause_reason = EQUITY_SELF_PAUSE_REASON"]
    assert len(set_sites) == 2, f"理由串写盘点数量漂移：{[i + 1 for i in set_sites]}"
    for i in set_sites:
        assert src[i - 1].strip() == "if not self._pause_reason:", src[i - 1]  # 不覆盖运营者接管
        assert "self._is_paused = False" not in "\n".join(src[i + 1:i + 4]), (
            f"global_risk.py:{i + 1} 之后又出现自动解除")
