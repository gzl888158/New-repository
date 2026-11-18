"""#134：现货名义被当作保证金对账的取证工具覆盖。

全用临时目录 + 假账户快照：不碰 data/、不碰交易所、不下单不撤单。

A 组是**缺陷 characterization**：它现在必须绿（证明生产口径确实把现货名义算成保证金），
将来谁改 `risk/margin_attribution.py` 的口径，这两条会红——那是故意的，因为解除这个
永久 fail-closed 必须同时让现货部署计入资金占用，否则闲置资金加仓会把已部署的现货当空仓。
"""
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "scripts" / "ops" / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mac = _load("margin_attribution_check", "margin_attribution_check.py")

from risk.margin_attribution import split_margin_attribution  # noqa: E402

# 实盘那一行（trade_records id=4107990812968325120，2026-11-17 23:41:25）
SUI_SPOT = {"id": "4107990812968325120", "symbol": "SUI-USDT", "side": "long",
            "strategy_name": "spot_grid", "status": "open", "quantity": 12.62,
            "margin": 9.0864, "filled_price": 0.72, "leverage": 1}
SUI_SWAP = {**SUI_SPOT, "symbol": "SUI-USDT-SWAP"}

# 实盘账户快照形状：USDT eq==availBal（现货市值不在 USDT 明细里），0 个衍生品仓
LIVE_BALANCE = {"totalEq": "121.64506217680176", "details": [
    {"ccy": "USDT", "eq": "112.43427165140635", "availBal": "112.43427165140635",
     "frozenBal": "0", "cashBal": "112.43427165140635"},
    {"ccy": "SUI", "eq": "9.2107", "availBal": "12.62", "cashBal": "12.62", "frozenBal": "0"},
]}


# ---------------------------------------------------------------- A) 缺陷本体
def test_production_counts_spot_notional_as_margin_and_fails_closed():
    """现货不占保证金，但生产口径把 9.0864 记成 strategy_used_margin ⇒ delta 超容差。"""
    split = split_margin_attribution([SUI_SPOT], 0.0)
    assert split.strategy_used_margin == pytest.approx(9.0864)
    assert split.framework_external_margin == 0.0
    assert split.delta == pytest.approx(9.0864)
    assert split.ok is False, "容差 max(5,0,0.909)=5 < 9.0864，必须 fail-closed"
    assert split.strategy_usage == {"spot_grid": pytest.approx(9.0864)}


def test_same_notional_on_swap_reconciles():
    """同一笔名义挂在合约上就对得上 ⇒ 差异只来自 instType，不是金额或容差。"""
    split = split_margin_attribution([SUI_SWAP], 9.0864)
    assert split.delta == pytest.approx(0.0)
    assert split.ok is True


def test_unfilled_spot_order_is_not_counted():
    """未成交挂单不得塞进任何桶（沿用 #111 口径 1）。"""
    unfilled = {**SUI_SPOT, "filled_price": None}
    split = split_margin_attribution([unfilled], 0.0)
    assert split.strategy_used_margin == 0.0
    assert split.ok is True


# ---------------------------------------------------------------- B) 账户侧算式
def test_account_side_replicates_live_zero_used_margin():
    acct = mac.account_side(LIVE_BALANCE, [])
    assert acct["used_margin"] == 0.0
    assert acct["usdt_eq"] == pytest.approx(112.43427165140635)
    assert acct["available"] == pytest.approx(112.43427165140635)
    assert acct["account_total_eq"] == pytest.approx(121.64506217680176)
    assert acct["account_total_eq"] - acct["usdt_eq"] == pytest.approx(9.2107905, abs=1e-4)


def test_account_side_takes_positions_margin_when_larger():
    positions = [{"pos": "1", "margin": "", "imr": "16.12", "lever": "10",
                  "notionalUsd": "161.2"}]
    acct = mac.account_side(LIVE_BALANCE, positions)
    assert acct["positions_margin"] == pytest.approx(16.12)
    assert acct["used_margin"] == pytest.approx(16.12)


def test_account_side_frozen_order_balance_counts_as_used():
    bal = json.loads(json.dumps(LIVE_BALANCE))
    bal["details"][0]["frozenBal"] = "7.2"
    assert mac.account_side(bal, [])["used_margin"] == pytest.approx(7.2)


def test_account_side_zero_pos_rows_are_skipped():
    assert mac.account_side(LIVE_BALANCE, [{"pos": "0", "imr": "99"}])["used_margin"] == 0.0


def test_account_side_unqueryable_is_zero_not_a_pass():
    acct = mac.account_side(None, None)
    assert acct["used_margin"] == 0.0
    assert acct["account_total_eq"] == 0.0


# ---------------------------------------------------------------- C) 现货桶
def test_spot_deployment_separates_spot_from_swap():
    rows = [SUI_SPOT, SUI_SWAP, {**SUI_SPOT, "symbol": "ETH-USDT", "strategy_name": "trend",
                                "margin": 0.0, "quantity": 2.0, "filled_price": 3.0}]
    spot = mac.spot_deployment(rows)
    assert spot["by_symbol"] == {"SUI-USDT": pytest.approx(9.0864), "ETH-USDT": pytest.approx(6.0)}
    assert spot["by_strategy"] == {"spot_grid": pytest.approx(9.0864), "trend": pytest.approx(6.0)}
    assert spot["total"] == pytest.approx(15.0864)
    assert all(r["symbol"].endswith("-USDT") for r in spot["rows"])


def test_spot_deployment_ignores_unfilled():
    assert mac.spot_deployment([{**SUI_SPOT, "filled_price": 0}])["total"] == 0.0


# ---------------------------------------------------------------- D) 判定与渲染
def test_diagnose_attributes_failure_to_spot_and_whatif_passes():
    rep = mac.diagnose([SUI_SPOT], LIVE_BALANCE, [])
    assert rep["live"]["ok"] is False
    assert rep["whatif_excluding_spot"]["ok"] is True
    assert rep["spot"]["total"] == pytest.approx(9.0864)
    text = mac.render(rep)
    assert "现货名义误计入保证金" in text
    assert "试算·未接线" in text
    assert "待用户签字" in text
    assert "✅" not in text


def test_diagnose_refuses_to_blame_spot_when_gap_survives_removal():
    """合约缺口不是现货口径能解释的，不得借本工具洗白。"""
    rep = mac.diagnose([SUI_SPOT, {**SUI_SWAP, "margin": 40.0}], LIVE_BALANCE, [])
    assert rep["live"]["ok"] is False
    assert rep["whatif_excluding_spot"]["ok"] is False
    text = mac.render(rep)
    assert "另有缺口" in text
    assert "现货名义误计入保证金" not in text


def test_diagnose_passes_when_no_spot_rows():
    rep = mac.diagnose([SUI_SWAP], {**LIVE_BALANCE, "details": [
        {**LIVE_BALANCE["details"][0], "eq": "121.645", "availBal": "112.5586"}]}, [])
    assert rep["live"]["ok"] is True
    assert "对账通过" in mac.render(rep)


def test_spot_coverage_three_states_never_fakes_a_pass():
    rep = mac.diagnose([SUI_SPOT], LIVE_BALANCE, [])
    cov = rep["spot_coverage"][0]
    assert cov["cashBal"] == pytest.approx(12.62)
    assert cov["covered"] is True
    assert "余额覆盖" in mac.render(rep)

    short = json.loads(json.dumps(LIVE_BALANCE))
    short["details"][1]["cashBal"] = "1.0"
    cov2 = mac.diagnose([SUI_SPOT], short, [])["spot_coverage"][0]
    assert cov2["covered"] is False
    assert "余额不足" in mac.render(mac.diagnose([SUI_SPOT], short, []))

    blind = {"totalEq": "121.6", "details": [LIVE_BALANCE["details"][0]]}
    cov3 = mac.diagnose([SUI_SPOT], blind, [])["spot_coverage"][0]
    assert cov3["cashBal"] is None and cov3["covered"] is None
    text = mac.render(mac.diagnose([SUI_SPOT], blind, []))
    assert "无法核验" in text and "问不到" in text
    assert "余额覆盖" not in text


# ---------------------------------------------------------------- E) 只读与离线
def _tmp_db(tmp_path, rows):
    path = tmp_path / "trading.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE trade_records (id TEXT, symbol TEXT, side TEXT, "
                "strategy_name TEXT, status TEXT, quantity REAL, margin REAL, filled_price REAL)")
    for r in rows:
        con.execute("INSERT INTO trade_records VALUES (?,?,?,?,?,?,?,?)",
                    (r["id"], r["symbol"], r["side"], r["strategy_name"], r["status"],
                     r["quantity"], r["margin"], r["filled_price"]))
    con.commit()
    con.close()
    return path


def test_read_open_records_is_read_only_and_filters_status(tmp_path):
    closed = {**SUI_SPOT, "id": "x", "status": "closed"}
    path = _tmp_db(tmp_path, [SUI_SPOT, closed])
    before = path.read_bytes()
    rows = mac.read_open_records(path)
    assert [r["id"] for r in rows] == [SUI_SPOT["id"]]
    assert path.read_bytes() == before, "只读诊断不得改动账本一个字节"


def test_offline_inputs_mark_cashbal_unqueryable(tmp_path, monkeypatch):
    (tmp_path / "capital_utilization_state.json").write_text(json.dumps(
        {"total_used": 0.0, "total_available": 112.4343, "total_equity": 112.4343,
         "timestamp": "2026-11-18T09:32:41"}), encoding="utf-8")
    (tmp_path / "position_state.json").write_text(json.dumps(
        {"account_risk": {"total_equity": 121.645}}), encoding="utf-8")
    monkeypatch.setattr(mac, "DATA", tmp_path)
    src = mac._offline_inputs()
    assert "问不到" in src["note"]
    rep = mac.diagnose([SUI_SPOT], src["account_info"], src["positions"])
    assert rep["spot_coverage"][0]["covered"] is None
    assert rep["live"]["ok"] is False


def test_main_offline_json_and_text(tmp_path, monkeypatch, capsys):
    (tmp_path / "capital_utilization_state.json").write_text(json.dumps(
        {"total_used": 0.0, "total_available": 112.4343, "total_equity": 112.4343,
         "timestamp": "t"}), encoding="utf-8")
    (tmp_path / "position_state.json").write_text(json.dumps(
        {"account_risk": {"total_equity": 121.645}}), encoding="utf-8")
    db = _tmp_db(tmp_path, [SUI_SPOT])
    monkeypatch.setattr(mac, "DATA", tmp_path)
    assert mac.main(["--offline", "--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["live"]["ok"] is False
    assert payload["spot"]["total"] == pytest.approx(9.0864)
    assert mac.main(["--offline", "--db", str(db)]) == 0
    assert "现货名义误计入保证金" in capsys.readouterr().out


def test_main_rest_failure_exits_2_without_verdict(tmp_path, monkeypatch, capsys):
    db = _tmp_db(tmp_path, [SUI_SPOT])
    monkeypatch.setattr(mac, "DATA", tmp_path)

    class _Dead:
        def get(self, *a, **k):
            return None

    monkeypatch.setattr(mac, "_load_ops", lambda *a, **k: type(
        "M", (), {"Okx": staticmethod(lambda st: _Dead()),
                  "_load_settings": staticmethod(lambda: {})})())
    assert mac.main(["--db", str(db)]) == 2
    out = capsys.readouterr().out
    assert "问不到" in out and "✅" not in out and "对账通过" not in out


def _fake_okx(balance, positions):
    class _Okx:
        def get(self, path, auth=True, **k):
            if "balance" in path:
                return balance
            return positions
    return type("M", (), {"Okx": staticmethod(lambda st: _Okx()),
                          "_load_settings": staticmethod(lambda: {})})()


def test_main_unwraps_okx_data_envelope(tmp_path, monkeypatch, capsys):
    """OKX 把账户对象放在 data[0]；把信封当账户用会读出一排 0，那是假数据不是空仓。"""
    db = _tmp_db(tmp_path, [SUI_SPOT])
    monkeypatch.setattr(mac, "DATA", tmp_path)
    monkeypatch.setattr(mac, "_load_ops", lambda *a, **k: _fake_okx(
        {"code": "0", "data": [LIVE_BALANCE]}, {"code": "0", "data": []}))
    assert mac.main(["--db", str(db), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["account"]["usdt_eq"] == pytest.approx(112.43427165140635)
    assert rep["account"]["account_total_eq"] == pytest.approx(121.64506217680176)
    assert rep["spot_coverage"][0]["covered"] is True


@pytest.mark.parametrize("balance", [
    {"code": "0", "data": []},
    {"code": "50011", "msg": "Rate limit"},
    {"code": "0", "data": [{"totalEq": "", "details": []}]},
])
def test_main_empty_or_error_envelope_is_unqueryable_not_zero_equity(
        tmp_path, monkeypatch, capsys, balance):
    db = _tmp_db(tmp_path, [SUI_SPOT])
    monkeypatch.setattr(mac, "DATA", tmp_path)
    monkeypatch.setattr(mac, "_load_ops", lambda *a, **k: _fake_okx(
        balance, {"code": "0", "data": []}))
    assert mac.main(["--db", str(db)]) == 2
    out = capsys.readouterr().out
    assert "问不到" in out
    assert "used_margin=0.0000" not in out
    assert "对账通过" not in out and "现货名义误计入保证金" not in out