"""r139（E4）外部流 v2 红证测试。

判据（对照 r135 §2 E4 / r133 §2）：
1. 全量账单 JSONL：`data/external_flows/external_flows_YYYYMM.jsonl`，逐笔
   `{bill_id, ts, type, subType, ccy, amount, direction, class, source}`；
   bill_id 去重（重复轮询零重复行）；
2. watermark 单调（新水位只增不减），重启回放水位之后流水、不重复计数；
   旧版 tracker 状态（data/external_flow_state.json）可作迁移种子；
3. `flows_since(ts)` 以 JSONL 为源重放净流（跨月分片、坏行跳过）；
4. 60s 采集节流；成功拉取间断流 >10min → `EXTERNAL_FLOW_STALE`（critical，每 episode 一次）；
5. `PeriodBaselineReanchor` 消费切换：ledger 新鲜（≤120s）→ 用 ledger 净流并清空
   tracker 待消费增量（防双计）；过期 → 告警 `EXTERNAL_FLOW_STALE` 并回退旧通道；
   无 ledger → r122 行为原样；
6. 日对账：residual = ledger 净流 −（权益差 − 交易净盈亏），SLA
   `|residual| ≤ max(1 USDT, 0.5%×权益)`；连续 3 日破约 → `EXTERNAL_FLOW_GAP`；
   未覆盖日（ledger 起始前）与今日（未完成）不计入连续破约。
"""
import asyncio
import importlib.util
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


class _Client:
    def __init__(self, bills):
        self.bills = list(bills)
        self.calls = 0

    def _make_request(self, method, path):
        self.calls += 1
        return {"code": "0", "data": list(self.bills)}


def _ledger(tmp_path, bills, legacy_state=None):
    from kernel.external_flow import ExternalFlowLedger

    legacy = None
    if legacy_state is not None:
        legacy = tmp_path / "legacy_flow.json"
        legacy.write_text(json.dumps(legacy_state), encoding="utf-8")
    return ExternalFlowLedger(
        _Client(bills),
        dir_path=str(tmp_path / "external_flows"),
        legacy_state_path=str(legacy) if legacy else None,
    )


def _poll(ledger):
    ledger._last_fetch_ts = 0.0
    asyncio.run(ledger.poll())


def _wm(tmp_path):
    p = tmp_path / "external_flows" / "watermark.json"
    return json.loads(p.read_text(encoding="utf-8"))


def _jsonl_rows(tmp_path):
    rows = []
    for fp in sorted((tmp_path / "external_flows").glob("external_flows_*.jsonl")):
        for line in fp.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _seed_wm(tmp_path, last_ts=1000, last_success_at=None, recent_ids=None):
    d = tmp_path / "external_flows"
    d.mkdir(parents=True, exist_ok=True)
    wm = {"schema": "external_flow_watermark.v1", "last_ts": last_ts,
          "last_bill_id": "", "recent_ids": list(recent_ids or []),
          "last_success_at": last_success_at if last_success_at is not None else 0.0}
    (d / "watermark.json").write_text(json.dumps(wm), encoding="utf-8")


def _bill(bid, ts, btype="130", bal="5", **kw):
    out = {"billId": str(bid), "ts": str(ts), "type": btype, "balChg": str(bal),
           "ccy": "USDT", "subType": "1"}
    out.update(kw)
    return out


# ---------------------------------------------------------------------------
# JSONL / bill_id 去重 / 水位
# ---------------------------------------------------------------------------
def test_poll_appends_full_bill_jsonl_with_dedupe(tmp_path):
    bills = [_bill("1", 1000), _bill("2", 2000, "131", "-8")]
    led = _ledger(tmp_path, bills)
    _poll(led)
    _poll(led)  # 同一批再轮询：零重复行
    rows = _jsonl_rows(tmp_path)
    assert sorted(r["bill_id"] for r in rows) == ["1", "2"]
    r = rows[0]
    for key in ("bill_id", "ts", "type", "subType", "ccy", "amount", "direction",
                "class", "source"):
        assert key in r, key
    assert r["amount"] == pytest.approx(5.0)
    assert r["source"] == "asset_bills"


def test_first_install_baselines_only_but_records_rows(tmp_path):
    led = _ledger(tmp_path, [_bill("9", 5000)])
    _poll(led)
    assert led.consume_delta() == pytest.approx(0.0)
    assert len(_jsonl_rows(tmp_path)) == 1
    assert _wm(tmp_path)["last_ts"] == 5000


def test_legacy_tracker_state_seeds_watermark_and_replays_downtime_flow(tmp_path):
    """迁移种子：无 v2 水位但存在 r122 状态 → 按旧水位回放停机期间提现。"""
    led = _ledger(tmp_path, [_bill("1", 1000), _bill("2", 2000, bal="298.95")],
                  legacy_state={"last_bill_ts": 1000, "recent_ids": ["1"]})
    _poll(led)
    assert led.consume_delta() == pytest.approx(-298.95)
    assert _wm(tmp_path)["last_ts"] == 2000


def test_zero_watermark_defers_to_legacy_seed(tmp_path):
    """装载面加固（live 发现）：v2 水位存在但 last_ts=0（无账单信息）时，
    必须让位 r122 legacy 种子——否则首次轮询只建基线，reanchor 又因子弹新鲜
    清空 tracker 增量 → 停机提现丢失（12-06 事故类）。"""
    _seed_wm(tmp_path, last_ts=0, last_success_at=time.time())
    led = _ledger(tmp_path, [_bill("1", 1000), _bill("2", 2000, bal="298.95")],
                  legacy_state={"last_bill_ts": 1000, "recent_ids": ["1"]})
    _poll(led)
    assert led.consume_delta() == pytest.approx(-298.95)
    assert _wm(tmp_path)["last_ts"] == 2000


def test_watermark_is_monotonic_and_old_bill_not_counted(tmp_path):
    _seed_wm(tmp_path, last_ts=2000)
    led = _ledger(tmp_path, [_bill("8", 1500, "131", "-5")])
    _poll(led)
    assert led.consume_delta() == pytest.approx(0.0)   # 水位之前：只留痕不计账
    assert _wm(tmp_path)["last_ts"] == 2000            # 水位不倒退
    assert len(_jsonl_rows(tmp_path)) == 1


def test_inflow_type_131_delta_positive(tmp_path):
    _seed_wm(tmp_path, last_ts=1000)
    led = _ledger(tmp_path, [_bill("8", 2000, "131", "-8")])
    _poll(led)
    assert led.consume_delta() == pytest.approx(8.0)


def test_non_transfer_bill_recorded_with_zero_delta(tmp_path):
    _seed_wm(tmp_path, last_ts=1000)
    led = _ledger(tmp_path, [_bill("7", 2000, "1", "12.3")])
    _poll(led)
    assert led.consume_delta() == pytest.approx(0.0)
    row = _jsonl_rows(tmp_path)[0]
    assert row["class"] == "other"


def test_restart_replay_no_double_count(tmp_path):
    bills = [_bill("2", 2000, bal="298.95")]
    _seed_wm(tmp_path, last_ts=1000, recent_ids=["1"])
    _poll(_ledger(tmp_path, bills))
    assert len(_jsonl_rows(tmp_path)) == 1
    _poll(_ledger(tmp_path, bills))  # 新实例（重启）
    assert len(_jsonl_rows(tmp_path)) == 1


def test_flows_since_replays_across_month_files_and_skips_garbage(tmp_path):
    _seed_wm(tmp_path, last_ts=0)
    bill_nov = _bill("n1", int(datetime(2026, 11, 30, 23, 0).timestamp() * 1000), bal="10")
    bill_dec = _bill("d1", int(datetime(2026, 12, 1, 1, 0).timestamp() * 1000), "131", "-20")
    led = _ledger(tmp_path, [bill_nov, bill_dec])
    _poll(led)
    files = sorted((tmp_path / "external_flows").glob("external_flows_*.jsonl"))
    assert [f.name for f in files] == ["external_flows_202611.jsonl",
                                       "external_flows_202612.jsonl"]
    (tmp_path / "external_flows" / "external_flows_202612.jsonl").open(
        "a", encoding="utf-8").write("{not-json\n")
    nov_ts = int(datetime(2026, 11, 30, 23, 30).timestamp() * 1000)
    # 130 流出 10 → 权益 −10；131 流入 20 → 权益 +20；净 +10
    assert led.flows_since(0) == pytest.approx(10.0)
    assert led.flows_since(nov_ts) == pytest.approx(20.0)  # 只含 12 月转入


def test_watermark_atomic_write_and_recent_ids(tmp_path):
    led = _ledger(tmp_path, [_bill("1", 1000), _bill("2", 2000)])
    _poll(led)
    wm = _wm(tmp_path)
    assert wm["schema"] == "external_flow_watermark.v1"
    assert set(wm["recent_ids"]) >= {"1", "2"}
    assert not list((tmp_path / "external_flows").glob("*.tmp"))


# ---------------------------------------------------------------------------
# 新鲜度 / 断流告警
# ---------------------------------------------------------------------------
def test_is_fresh_window(tmp_path):
    _seed_wm(tmp_path, last_ts=1000, last_success_at=datetime.now().timestamp())
    assert _ledger(tmp_path, []).is_fresh() is True
    _seed_wm(tmp_path, last_ts=1000,
             last_success_at=datetime.now().timestamp() - 200)
    assert _ledger(tmp_path, []).is_fresh() is False


def test_fetch_gap_over_10min_emits_stale_alarm_once(tmp_path):
    old = datetime.now().timestamp() - 700
    _seed_wm(tmp_path, last_ts=1000, last_success_at=old)
    led = _ledger(tmp_path, [_bill("3", 3000)])
    _poll(led)
    alarms = [json.loads(x) for x in
              (tmp_path / "external_flows" / "alarms.jsonl").read_text(
                  encoding="utf-8").splitlines() if x.strip()]
    gap = [a for a in alarms if a["code"] == "EXTERNAL_FLOW_STALE"
           and a.get("reason") == "fetch_gap"]
    assert len(gap) == 1
    assert gap[0]["severity"] == "critical"
    _poll(led)  # 成功恢复后同 episode 不再重复
    alarms2 = (tmp_path / "external_flows" / "alarms.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(alarms2) == 1


# ---------------------------------------------------------------------------
# PeriodBaselineReanchor 消费切换
# ---------------------------------------------------------------------------
class _LedgerStub:
    def __init__(self, delta, fresh=True):
        self._delta = delta
        self._fresh = fresh
        self.alarms = []

    def is_fresh(self, max_age_s=120.0):
        return self._fresh

    def consume_delta(self):
        d, self._delta = self._delta, 0.0
        return d

    def emit_stale_alarm(self, reason, severity="warning", detail=""):
        self.alarms.append((reason, severity))


class _AM:
    def __init__(self, tracker_delta=0.0, ledger=None):
        self.tracker_delta = tracker_delta
        self.ledger = ledger
        self.drained = 0

    def consume_external_flow_delta(self):
        d, self.tracker_delta = self.tracker_delta, 0.0
        self.drained += 1
        return d

    def get_external_flow_ledger(self):
        return self.ledger


class _LegacyAM:
    """r122 时期的 AM（无 ledger 接口）——行为必须原样。"""

    def __init__(self, delta):
        self.delta = delta

    def consume_external_flow_delta(self):
        return self.delta


class _Risk:
    def __init__(self, am):
        self._account_manager = am
        self._peak_equity = 700.0
        self._effective_peak = 700.0
        self._engine_peak_equity = 700.0
        self._engine_equity = 600.0
        self._last_known_equity = 700.0
        self._last_known_upl = 0.0
        self._daily_start_equity = 700.0
        self._hourly_start_equity = 700.0
        self._weekly_start_equity = 700.0


def test_reanchor_prefers_fresh_ledger_and_drains_tracker_no_double_count(tmp_path):
    from kernel.external_flow import PeriodBaselineReanchor

    stub = _LedgerStub(-90.0, fresh=True)
    am = _AM(tracker_delta=-150.0, ledger=stub)  # 旧通道残留：若被采用即双计/旧值
    risk = _Risk(am)
    PeriodBaselineReanchor(0.05).apply(risk, equity=550.0, upl=0.0)
    assert risk._peak_equity == pytest.approx(610.0)  # 只按 ledger 的 −90 下移
    assert risk._peak_equity != pytest.approx(550.0)  # 证明未走旧 tracker 增量
    assert am.drained >= 1                             # tracker 增量被清空（防双计）
    assert stub.alarms == []


class _TruthyLedgerStub:
    """鸭子类型垃圾接口：is_fresh() 返回真值但非 bool（MagicMock 同族）。"""

    def __init__(self, delta):
        self._delta = delta
        self.alarms = []

    def is_fresh(self, max_age_s=120.0):
        return "yes"  # 非 bool 真值 —— 必须 fail-closed

    def consume_delta(self):
        d, self._delta = self._delta, 0.0
        return d

    def emit_stale_alarm(self, reason, severity="warning", detail=""):
        self.alarms.append((reason, severity))


def test_reanchor_garbage_ledger_interface_fails_closed_to_legacy(tmp_path):
    """r231 面回归钉：非 bool 的 is_fresh() 真值不得劫持通道（MagicMock 场景）。
    修复前该套件唯一新红即此路径：mock ledger 被当新鲜，tracker 8.44 增量被清空。"""
    from kernel.external_flow import PeriodBaselineReanchor

    stub = _TruthyLedgerStub(-5.0)
    am = _AM(tracker_delta=-150.0, ledger=stub)
    risk = _Risk(am)
    PeriodBaselineReanchor(0.05).apply(risk, equity=550.0, upl=0.0)
    assert risk._peak_equity == pytest.approx(550.0)   # 回退 tracker 的 −150
    assert stub.alarms and stub.alarms[0][0] == "reanchor_fallback"


def test_reanchor_stale_ledger_alarms_and_falls_back(tmp_path):
    from kernel.external_flow import PeriodBaselineReanchor

    stub = _LedgerStub(0.0, fresh=False)
    am = _AM(tracker_delta=-150.0, ledger=stub)
    risk = _Risk(am)
    PeriodBaselineReanchor(0.05).apply(risk, equity=550.0, upl=0.0)
    assert risk._peak_equity == pytest.approx(550.0)   # 回退旧通道
    assert stub.alarms and stub.alarms[0][0] == "reanchor_fallback"


def test_reanchor_without_ledger_keeps_r122_behavior():
    from kernel.external_flow import PeriodBaselineReanchor

    risk = _Risk(_LegacyAM(-150.0))
    PeriodBaselineReanchor(0.05).apply(risk, equity=550.0, upl=0.0)
    assert risk._peak_equity == pytest.approx(550.0)
    assert risk._daily_start_equity == pytest.approx(550.0)


# ---------------------------------------------------------------------------
# 日对账 SLA / EXTERNAL_FLOW_GAP
# ---------------------------------------------------------------------------
def _load_reconcile():
    path = ROOT / "scripts" / "ops" / "external_flow_reconcile.py"
    spec = importlib.util.spec_from_file_location("external_flow_reconcile", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["external_flow_reconcile"] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_db(tmp_path, equity_points, trade_rows):
    db = tmp_path / "trading.db"
    conn = sqlite3.connect(str(db))
    cur = conn.cursor()
    cur.execute("CREATE TABLE account_history (id TEXT, total_equity REAL, timestamp TEXT)")
    cur.execute("CREATE TABLE trades (exit_time TEXT, pnl REAL, pnl_usdt REAL)")
    for i, (ts, eq) in enumerate(equity_points):
        cur.execute("INSERT INTO account_history VALUES (?,?,?)", (str(i), eq, ts))
    for exit_time, pnl, pnl_usdt in trade_rows:
        cur.execute("INSERT INTO trades VALUES (?,?,?)", (exit_time, pnl, pnl_usdt))
    conn.commit()
    conn.close()
    return db


def _write_ledger_rows(flow_dir, rows):
    flow_dir.mkdir(parents=True, exist_ok=True)
    by_month = {}
    for r in rows:
        month = datetime.fromtimestamp(r["ts"] / 1000).strftime("%Y%m")
        by_month.setdefault(month, []).append(r)
    for month, rs in by_month.items():
        with open(flow_dir / f"external_flows_{month}.jsonl", "a",
                  encoding="utf-8") as f:
            for r in rs:
                f.write(json.dumps(r) + "\n")


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _day_equity(days, base_eq=100.0, step=5.0):
    """每天三条快照：日初 level、日中小涨 0.5、日终 level+1；日间台阶 step−1。"""
    pts = []
    for i, d in enumerate(days):
        level = base_eq + step * i
        pts.append((f"{d} 00:00:05", level))
        pts.append((f"{d} 12:00:00", level + 0.5))
        pts.append((f"{d} 23:59:50", level + 1.0))
    return pts


def test_daily_table_residual_math_and_sla(tmp_path):
    mod = _load_reconcile()
    days = ["2026-12-01", "2026-12-02"]
    equity = [("2026-12-01 00:00:05", 100.0), ("2026-12-01 23:59:50", 101.0),
              ("2026-12-02 00:00:05", 101.0), ("2026-12-02 23:59:50", 104.0)]
    trades = [("2026-12-01T10:00:00", 1.6)]
    flow_dir = tmp_path / "flows"
    _write_ledger_rows(flow_dir, [{
        "bill_id": "a", "ts": _ms(datetime(2026, 12, 1, 9, 0)), "type": "130",
        "subType": "1", "ccy": "USDT", "amount": 0.6, "direction": "out",
        "class": "internal_transfer_out", "source": "asset_bills"}])
    rows = mod.build_daily_table(days, equity, trades,
                                 mod.load_ledger_rows(flow_dir))
    d1 = next(r for r in rows if r["date"] == "2026-12-01")
    # Δequity=1.0；pnl=1.6；ledger 净流=−0.6 → residual = −0.6 − (1.0−1.6) = 0.0
    assert d1["residual"] == pytest.approx(0.0, abs=1e-6)
    assert d1["pass"] is True
    d2 = next(r for r in rows if r["date"] == "2026-12-02")
    # Δequity=3.0；无 pnl/ledger 流 → residual = 0 − 3.0 = −3.0 > sla
    assert d2["residual"] == pytest.approx(-3.0)
    assert d2["sla"] == pytest.approx(max(1.0, 0.005 * d2["equity_end"]))
    assert d2["pass"] is False


def test_three_consecutive_breach_days_emit_gap_alarm(tmp_path):
    mod = _load_reconcile()
    days = ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]
    # 首日 Δ=1.0（pass 边界），其后每日台阶 5 → residual −5 破约，连续 3 日
    equity = _day_equity(days, 100.0)
    db = _make_db(tmp_path, equity, [])
    flow_dir = tmp_path / "flows"
    _write_ledger_rows(flow_dir, [{
        "bill_id": "seed", "ts": _ms(datetime(2026, 12, 2, 0, 0, 1)), "type": "130",
        "subType": "1", "ccy": "USDT", "amount": 0.0, "direction": "out",
        "class": "internal_transfer_out", "source": "asset_bills"}])
    report = mod.run_once(days=4, db_path=db, flow_dir=flow_dir,
                          now=datetime(2026, 12, 6, 12, 0))
    assert report["breach_streak"] == 3
    assert report["gap_active"] is True
    assert report["rc"] == 1
    alarms = [json.loads(x) for x in
              (flow_dir / "alarms.jsonl").read_text(encoding="utf-8").splitlines()
              if x.strip()]
    assert [a["code"] for a in alarms] == ["EXTERNAL_FLOW_GAP"]
    state = json.loads((flow_dir / "reconcile_state.json").read_text(encoding="utf-8"))
    assert state["gap_active"] is True


def test_two_breach_days_no_gap_alarm(tmp_path):
    mod = _load_reconcile()
    days = ["2026-12-02", "2026-12-03"]
    equity = _day_equity(days, 100.0)
    db = _make_db(tmp_path, equity, [])
    flow_dir = tmp_path / "flows"
    _write_ledger_rows(flow_dir, [{
        "bill_id": "seed", "ts": _ms(datetime(2026, 12, 2, 0, 0, 1)), "type": "130",
        "subType": "1", "ccy": "USDT", "amount": 0.0, "direction": "out",
        "class": "internal_transfer_out", "source": "asset_bills"}])
    report = mod.run_once(days=2, db_path=db, flow_dir=flow_dir,
                          now=datetime(2026, 12, 4, 12, 0))
    # 首日 Δ=1.0 恰在 SLA 边界内 → pass；12-03 破约 → streak 1 < 3
    assert report["breach_streak"] == 1
    assert report["gap_active"] is False
    assert report["rc"] == 0


def test_pre_ledger_days_uncovered_not_counted(tmp_path):
    mod = _load_reconcile()
    days = ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]
    equity = _day_equity(days, 100.0)
    db = _make_db(tmp_path, equity, [])
    flow_dir = tmp_path / "flows"
    # ledger 从 12-05 才开始 → 12-02..12-04 未覆盖，不计入连续破约
    _write_ledger_rows(flow_dir, [{
        "bill_id": "s1", "ts": _ms(datetime(2026, 12, 5, 0, 0, 1)), "type": "130",
        "subType": "1", "ccy": "USDT", "amount": 0.0, "direction": "out",
        "class": "internal_transfer_out", "source": "asset_bills"}])
    report = mod.run_once(days=4, db_path=db, flow_dir=flow_dir,
                          now=datetime(2026, 12, 6, 12, 0))
    statuses = {r["date"]: r.get("status") for r in report["table"]}
    assert statuses["2026-12-02"] == "uncovered"
    # 12-05 覆盖日 Δ=5 破约 → streak 1，但未覆盖日不计入 → 无 GAP
    assert report["breach_streak"] == 1
    assert report["gap_active"] is False


def test_today_partial_day_excluded(tmp_path):
    mod = _load_reconcile()
    days = ["2026-12-04", "2026-12-05"]
    equity = _day_equity(days, 100.0)
    equity += [("2026-12-06 00:00:05", 200.0), ("2026-12-06 06:00:00", 260.0)]
    db = _make_db(tmp_path, equity, [])
    flow_dir = tmp_path / "flows"
    _write_ledger_rows(flow_dir, [{
        "bill_id": "s1", "ts": _ms(datetime(2026, 12, 4, 0, 0, 1)), "type": "130",
        "subType": "1", "ccy": "USDT", "amount": 0.0, "direction": "out",
        "class": "internal_transfer_out", "source": "asset_bills"}])
    report = mod.run_once(days=7, db_path=db, flow_dir=flow_dir,
                          now=datetime(2026, 12, 6, 12, 0))
    dates = [r["date"] for r in report["table"]]
    assert "2026-12-06" not in dates
    assert dates[-1] == "2026-12-05"
