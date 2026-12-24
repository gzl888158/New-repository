"""r228: ledger runtime 接线/混合账单/outbox 崩溃恢复/币数口径（真实 SQLite，无网络）。"""
import asyncio
import copy
from datetime import datetime, timedelta
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import text

from core.conditional_order_manager import ConditionalOrderManager
from core.local_client import LocalOKXClient
from data.fill_ledger import AuthoritativeFillLedger, okx_fill_key
from data.fill_ledger_runtime import FillLedgerRuntime
from data.ghost_bill_ledger import apply_ghost_bills_with_ledger
from data.sqlite_storage import SQLiteStorage
from data.trade_journal import TradeJournal
from execution.order_executor import OrderExecutor
from execution.order_queue import OrderQueue
from kernel.pnl_bill_matching import build_bill_candidates_with_raw


def _cfg(db_path, min_hold=10):
    return {"sqlite": {"db_path": str(db_path)},
            "trading": {"total_capital": 100.0, "min_hold_minutes": min_hold,
                        "trend_allocation": 1.0, "max_concurrent_positions": 10}}


def _open_record(rec_id="rec-1", symbol="ARB-USDT-SWAP", side="short", qty=51.0,
                 price=0.09954, fees=0.00253827, margin=2.53725, strategy="trend",
                 leverage=2, **over):
    record = {
        "id": rec_id, "symbol": symbol, "strategy_name": strategy, "side": side,
        "order_type": "limit", "signal_type": "trend_entry", "quantity": qty,
        "price": price, "filled_price": price, "leverage": leverage, "margin": margin,
        "pnl": 0.0, "pnl_percent": 0.0, "fees": fees, "slippage_cost": 0.0,
        "funding_cost": 0.0, "spread_cost": 0.0, "status": "open",
        # 实盘 ARB TP 距入场仅4.9min（<min_hold 10min）：复现旧代码 min_hold 跳过权威成交。
        "exit_reason": "manual", "create_time": datetime.now() - timedelta(minutes=1),
        "trace_id": "trace-r228",
    }
    record.update(over)
    return record


def _setup(tmp_path, record):
    db_path = str(tmp_path / "r228.db")
    cfg = _cfg(db_path)
    storage = SQLiteStorage(cfg)
    assert storage.save_trade_record(record)
    journal = TradeJournal(cfg, storage, None)
    ledger = AuthoritativeFillLedger(db_path)
    runtime = FillLedgerRuntime(ledger, journal)
    journal.set_fill_runtime(runtime)
    return storage, journal, ledger, runtime


def _record_row(storage, symbol, rec_id):
    rows, err = storage.get_trade_records_checked(symbol=symbol, limit=200)
    assert not err
    return next(r for r in rows if str(r["id"]) == str(rec_id))


def _trade_row(storage, trade_id):
    conn = storage.get_connection()
    try:
        row = conn.execute(text("SELECT * FROM trades WHERE trade_id=:tid"),
                           {"tid": trade_id}).mappings().first()
        return dict(row) if row else None
    finally:
        conn.close()


def _manager(journal, runtime):
    mgr = ConditionalOrderManager.__new__(ConditionalOrderManager)

    class _Client:
        def contracts_to_coins(self, symbol, contracts):
            return float(contracts) * 10.0       # ARB ctVal=10 coins/contract

    mgr._okx_client = _Client()
    mgr._trade_journal = journal
    mgr._fill_runtime = runtime
    mgr._fill_quality_tracker = None
    mgr._exit_arbiter = None
    mgr._infer_strategy_for_symbol = lambda symbol: "trend"
    return mgr


async def _order_tracking_partial(runtime):
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._fill_runtime = runtime
    fill_data = {
        "trade_id": "4209690694191394819", "symbol": "ARB-USDT-SWAP",
        "strategy_name": "trend", "direction": "buy", "price": 0.09945,
        "quantity": 21.0, "leverage": 2, "fees": 0.001044225,
        "authoritative_fill": True, "signal_type": "take_profit",
        "exit_reason": "tp_tp1", "is_close": True, "trace_id": "trace-r228",
    }
    status = await ex._order_fill_via_ledger(
        runtime, "4209690694191394819",
        {"pnl": "0.00189", "accFillSz": "2.1", "tradeId": "41032tp",
         "uTime": "1797960959220"}, fill_data)
    assert status == "records_synced"


async def _algo_sl(mgr):
    algo = {"algoId": "4209681287810363393", "side": "buy", "posSide": "short",
            "actualSide": "sl", "slTriggerPx": "0.10272"}
    detail = {"ordId": "4210037261544960001", "side": "buy", "posSide": "short",
              "accFillSz": "3", "avgPx": "0.10272", "fee": "-0.0015408",
              "pnl": "-0.0954", "tradeId": "410327515", "lever": "2",
              "ordType": "market", "fillTime": "1797980887733"}
    task = mgr._persist_algo_fill("ARB-USDT-SWAP", algo, detail)
    assert task is not None
    await task


@pytest.mark.asyncio
async def test_r228_real_arb_fault_replay_is_truth_and_ghost_rebook_is_noop(tmp_path):
    """ARB420968：TP21 后 SL30（4 fills→1 笔 order fill）必须得到 truth −.096095025，
    且再投递 algo / ghost 账单不得二次计损。"""
    rec = _open_record()
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    await _order_tracking_partial(runtime)          # 旧代码 min_hold 跳过→snapshot 停在51
    snap = journal._open_positions["ARB-USDT-SWAP"]
    assert snap.quantity == pytest.approx(30.0)
    assert snap.closed_quantity == pytest.approx(21.0)
    assert snap.realized_pnl_usdt == pytest.approx(0.000845775)
    assert snap.total_fees == pytest.approx(0.001044225)
    r1 = _record_row(storage, "ARB-USDT-SWAP", rec["id"])
    assert r1["quantity"] == pytest.approx(30.0)
    assert r1["fees"] == pytest.approx(0.00253827 + 0.001044225)

    mgr = _manager(journal, runtime)
    await _algo_sl(mgr)
    snap = journal._open_positions.get("ARB-USDT-SWAP")
    assert snap is None
    r2 = _record_row(storage, "ARB-USDT-SWAP", rec["id"])
    assert r2["status"] == "closed" and r2["quantity"] == pytest.approx(51.0)
    assert r2["pnl"] == pytest.approx(-0.096095025)
    assert r2["fees"] == pytest.approx(0.005123295)
    assert r2["filled_price"] == pytest.approx(0.10272)
    tr = _trade_row(storage, rec["id"])
    assert tr["quantity"] == pytest.approx(51.0)
    assert tr["pnl_usdt"] == pytest.approx(-0.096095025)
    assert tr["fees"] == pytest.approx(0.002585025), "trades.fees 只含 exit 腿"
    rows = ledger.list_outbox(("records_synced",))
    assert len(rows) == 2

    # 重复 algo 投递（重启后内存去重已失，靠 ledger）
    t2 = mgr._persist_algo_fill(
        "ARB-USDT-SWAP",
        {"algoId": "x", "side": "buy", "posSide": "short", "actualSide": "sl",
         "slTriggerPx": "0.10272"},
        {"ordId": "4210037261544960001", "side": "buy", "accFillSz": "3",
         "avgPx": "0.10272", "fee": "-0.0015408", "pnl": "-0.0954",
         "tradeId": "410327515", "lever": "2"})
    assert t2 is None
    assert _record_row(storage, "ARB-USDT-SWAP", rec["id"])["pnl"] == pytest.approx(-0.096095025)
    assert len(ledger.list_outbox(("records_synced",))) == 2

    # ghost 对 stale 快照重扫：fresh DB 已 closed，必须直接跳过；即便直接调 ledger helper，
    # 4 笔 SL 账单也会因同 ordId 的 algo fill 已 records_synced 而零增量/不重复。
    raw_bills = [
        {"billId": "arb-b1", "instId": "ARB-USDT-SWAP", "side": "buy", "posSide": "short",
         "subType": "5", "pnl": "-0.08586", "fee": "-0.00138672", "sz": "2.7",
         "px": "0.10272", "ts": "1797980887733", "ordId": "4210037261544960001",
         "tradeId": "410327515"},
        *[{"billId": f"arb-b{2 + i}", "instId": "ARB-USDT-SWAP", "side": "buy",
           "posSide": "short", "subType": "5", "pnl": "-0.00318", "fee": "-0.00005136",
           "sz": "0.1", "px": "0.10272", "ts": "1797980887733",
           "ordId": "4210037261544960001", "tradeId": "410327515"} for i in range(3)],
    ]
    cands = build_bill_candidates_with_raw(raw_bills)
    # r245：record 已关且内存 snapshot 已删，但持久化终态快照可供 ghost 校验；
    # 对账一致时只允许零增量 covered（旧代码此处会因 journal_snapshot_missing 隔离），
    # 不得写任何金额。若快照/账目不符，helper 仍必须 quarantine/skip。
    res = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=r2, candidates=cands,
        indices=[0, 1, 2, 3], rate=0.1)
    assert res["status"] in ("covered", "quarantine", "skip")
    if res["status"] == "covered":
        assert res["delta_pnl"] == res["delta_fee"] == res["delta_qty"] == 0.0
    assert _record_row(storage, "ARB-USDT-SWAP", rec["id"])["pnl"] == pytest.approx(-0.096095025)
    assert len(ledger.list_outbox(("records_synced",))) == 2


class _CoinsEtc:
    def contracts_to_coins(self, symbol, contracts):
        return float(contracts)


@pytest.mark.asyncio
async def test_r228_real_sui421045_replay_truth_incremental_and_duplicate_noop(tmp_path):
    """SUI421045：entry10@.5777；两次 order_tracking 平仓 4+6（旧代码第一次被 min_hold
    跳过）最终必须 gross−.069 / exitfee.002854 / 增量−.071854 / records总费.0057425。"""
    rec = _open_record(rec_id="4210459049814896641", symbol="SUI-USDT-SWAP", side="long",
                       qty=10.0, price=0.5777, fees=0.0028885, margin=2.892,
                       leverage=2)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._fill_runtime = runtime
    f1 = {"trade_id": "4210466503965519873", "symbol": "SUI-USDT-SWAP",
          "strategy_name": "trend", "direction": "sell", "price": 0.5777,
          "quantity": 4.0, "leverage": 2, "fees": 0.0011554,
          "authoritative_fill": True, "signal_type": "take_profit",
          "exit_reason": "tp_tp1", "is_close": True, "trace_id": "trace-r228"}
    s1 = await ex._order_fill_via_ledger(
        runtime, "4210466503965519873",
        {"pnl": "0.0", "accFillSz": "4", "tradeId": "sui-t1", "uTime": "1"}, f1)
    assert s1 == "records_synced"
    snap = journal._open_positions["SUI-USDT-SWAP"]
    assert snap.quantity == pytest.approx(6.0)
    assert snap.realized_pnl_usdt == pytest.approx(-0.0011554)
    assert snap.total_fees == pytest.approx(0.0011554)

    f2 = {"trade_id": "4210599437062090753", "symbol": "SUI-USDT-SWAP",
          "strategy_name": "trend", "direction": "sell", "price": 0.5662,
          "quantity": 6.0, "leverage": 2, "fees": 0.0016986,
          "authoritative_fill": True, "signal_type": "stop_loss",
          "exit_reason": "stop_loss", "is_close": True, "trace_id": "trace-r228"}
    s2 = await ex._order_fill_via_ledger(
        runtime, "4210599437062090753",
        {"pnl": "-0.069", "accFillSz": "6", "tradeId": "sui-t2", "uTime": "2"}, f2)
    assert s2 == "records_synced"
    assert "SUI-USDT-SWAP" not in journal._open_positions
    r = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    assert r["status"] == "closed" and r["quantity"] == pytest.approx(10.0)
    assert r["pnl"] == pytest.approx(-0.071854)
    assert r["fees"] == pytest.approx(0.0057425)
    assert r["filled_price"] == pytest.approx(0.5662)
    tr = _trade_row(storage, rec["id"])
    assert tr["quantity"] == pytest.approx(10.0)
    assert tr["pnl_usdt"] == pytest.approx(-0.071854)
    assert tr["fees"] == pytest.approx(0.002854)

    # 重复投递同一 second fill：ledger 终态，不再调用 Journal / 不改金额。
    s3 = await ex._order_fill_via_ledger(
        runtime, "4210599437062090753",
        {"pnl": "-0.069", "accFillSz": "6", "tradeId": "sui-t2", "uTime": "2"}, f2)
    assert s3 == "records_synced"
    assert _record_row(storage, "SUI-USDT-SWAP", rec["id"])["pnl"] == pytest.approx(-0.071854)
    assert _trade_row(storage, rec["id"])["pnl_usdt"] == pytest.approx(-0.071854)
    assert len(ledger.list_outbox(("records_synced",))) == 2


@pytest.mark.asyncio
async def test_r228_ghost_mixed_bills_only_appends_unbooked_delta(tmp_path):
    rec = _open_record(rec_id="ghost-mixed", symbol="SUI-USDT-SWAP", side="long",
                       qty=10.0, price=1.0, fees=0.01, margin=5.0)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    bills = [
        {"billId": "mix-b1", "instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long",
         "subType": "5", "pnl": "0.50", "fee": "-0.02", "sz": "4", "px": "1.05",
         "ts": str(int((datetime.now() - timedelta(minutes=2)).timestamp() * 1000)),
         "ordId": "mix-o1"},
        {"billId": "mix-b2", "instId": "SUI-USDT-SWAP", "side": "sell", "posSide": "long",
         "subType": "5", "pnl": "-0.20", "fee": "-0.03", "sz": "6", "px": "0.99",
         "ts": str(int((datetime.now() - timedelta(minutes=1)).timestamp() * 1000)),
         "ordId": "mix-o2"},
    ]
    cands = build_bill_candidates_with_raw(bills)

    first = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec, candidates=cands,
        indices=[0], rate=1.0)
    assert first["status"] == "applied_partial"
    assert journal._open_positions["SUI-USDT-SWAP"].quantity == pytest.approx(6.0)
    r1 = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    assert r1["pnl"] == pytest.approx(0.48) and r1["fees"] == pytest.approx(0.03)
    assert r1["quantity"] == pytest.approx(6.0) and r1["status"] == "open"

    # 混合组：第一笔已入账（applied_for_this），第二笔未入账→只能追加第二笔差额。
    mixed = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=r1, candidates=cands,
        indices=[0, 1], rate=1.0)
    assert mixed["status"] == "applied"
    assert mixed["delta_qty"] == pytest.approx(6.0)
    assert mixed["delta_pnl"] == pytest.approx(-0.23)
    assert mixed["delta_gross"] == pytest.approx(-0.20)
    assert mixed["delta_fee"] == pytest.approx(0.03)
    snap = journal._open_positions.get("SUI-USDT-SWAP")
    assert snap is None
    r2 = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    assert r2["status"] == "closed" and r2["quantity"] == pytest.approx(10.0)
    assert r2["pnl"] == pytest.approx(0.25), "不能把已入账的 first 再加一次"
    assert r2["fees"] == pytest.approx(0.06)
    trade = _trade_row(storage, rec["id"])
    assert trade["quantity"] == pytest.approx(10.0)
    assert trade["pnl_usdt"] == pytest.approx(0.25)
    assert trade["fees"] == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_r228_ghost_all_applied_only_zero_increment_finalize(tmp_path):
    rec = _open_record(rec_id="ghost-zero", symbol="SUI-USDT-SWAP", side="long",
                       qty=10.0, price=1.0, fees=0.01, margin=5.0)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    bill = {"billId": "zero-b1", "instId": "SUI-USDT-SWAP", "side": "sell",
            "posSide": "long", "subType": "5", "pnl": "0.50", "fee": "-0.02",
            "sz": "4", "px": "1.05", "ordId": "zero-o1",
            "ts": str(int((datetime.now() - timedelta(minutes=2)).timestamp() * 1000))}
    cands = build_bill_candidates_with_raw([bill])
    first = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec, candidates=cands,
        indices=[0], rate=1.0)
    assert first["status"] == "applied_partial"
    r1 = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    # 同一已入账账单再次被 ghost 扫到：只允许零增量状态收口，不得继续累加 0.48。
    covered = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=r1, candidates=cands,
        indices=[0], rate=1.0)
    assert covered["status"] == "covered"
    assert covered["delta_pnl"] == covered["delta_fee"] == covered["delta_gross"] == 0.0
    r2 = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    assert r2["status"] == "closed"
    assert r2["pnl"] == pytest.approx(0.48)
    assert r2["fees"] == pytest.approx(0.03)
    assert r2["quantity"] == pytest.approx(10.0)
    assert len(ledger.list_outbox(("records_synced",))) == 1


@pytest.mark.asyncio
async def test_r228_ghost_overclaim_and_pending_conflict_quarantine_no_write(tmp_path):
    rec = _open_record(rec_id="ghost-bad", symbol="SUI-USDT-SWAP", side="long",
                       qty=5.0, price=1.0, fees=0.01, margin=2.5)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    big = {"billId": "bad-b1", "instId": "SUI-USDT-SWAP", "side": "sell",
           "posSide": "long", "subType": "5", "pnl": "0.50", "fee": "-0.02",
           "sz": "10", "px": "1.05", "ordId": "bad-o1",
           "ts": str(int((datetime.now() - timedelta(minutes=2)).timestamp() * 1000))}
    cands = build_bill_candidates_with_raw([big])
    bad = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec, candidates=cands,
        indices=[0], rate=1.0)
    assert bad["status"] == "quarantine" and bad["reason"] == "quantity_overclaim"
    snap = journal._open_positions["SUI-USDT-SWAP"]
    assert snap.quantity == pytest.approx(5.0) and snap.realized_pnl_usdt == pytest.approx(0.0)
    assert _record_row(storage, "SUI-USDT-SWAP", rec["id"])["status"] == "open"
    assert _trade_row(storage, rec["id"]) is None
    assert ledger.stats().get("quarantined", 0) == 0, "overclaim 在认领前拒绝，不应产生 ledger 行"
    assert ledger.list_quarantine()

    # 同 ordId 的 fill 行还在 pending：ghost 必须隔离等待，不得抢记
    ledger.enqueue_claim("okx_fill:bad-o1:t1", symbol="SUI-USDT-SWAP", source="algo",
                         gross=0.5, fee=0.02, size=10, px=1.05, ord_id="bad-o1",
                         trade_id="t1", coin_qty=10,
                         payload={"op": "fill", "fill_data": {"symbol": "SUI-USDT-SWAP"}})
    cands2 = build_bill_candidates_with_raw([{**big, "billId": "bad-b2", "ts": str(
        int((datetime.now() - timedelta(minutes=1)).timestamp() * 1000))}])
    pending = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec, candidates=cands2,
        indices=[0], rate=1.0)
    assert pending["status"] == "quarantine" and pending["reason"] == "pending_ledger_conflict"
    assert journal._open_positions["SUI-USDT-SWAP"].quantity == pytest.approx(5.0)
    assert _trade_row(storage, rec["id"]) is None


@pytest.mark.asyncio
async def test_r228_journal_overclaim_rejected_no_mutation(tmp_path):
    rec = _open_record(rec_id="over-j", symbol="XRP-USDT-SWAP", side="long",
                       qty=3.0, price=1.0, fees=0.01, margin=1.5)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    fd = {"trade_id": "over-fill", "symbol": "XRP-USDT-SWAP", "strategy_name": "trend",
          "direction": "sell", "price": 1.1, "quantity": 5.0, "leverage": 2,
          "fees": 0.01, "authoritative_fill": True, "is_close": True,
          "signal_type": "take_profit", "exit_reason": "take_profit"}
    await journal.record_fill(fd)
    assert fd.get("quantity_overclaim") is True
    assert journal._open_positions["XRP-USDT-SWAP"].quantity == pytest.approx(3.0)
    assert journal._open_positions["XRP-USDT-SWAP"].closed_quantity == pytest.approx(0.0)
    assert _trade_row(storage, rec["id"]) is None
    assert _record_row(storage, "XRP-USDT-SWAP", rec["id"])["status"] == "open"


# ── outbox / 崩溃恢复 ─────────────────────────────────────────────────────
def _enqueue_fill(ledger, key, symbol, fill_data, qty, gross=0.21, fee=0.005,
                  ord_id="ord-r", trade_id="tr-r"):
    created, row = ledger.enqueue_claim(
        key, symbol=symbol, source="algo", gross=gross, fee=fee, size=qty,
        px=fill_data["price"], ord_id=ord_id, trade_id=trade_id, coin_qty=qty,
        payload={"op": "fill", "fill_data": copy.deepcopy(fill_data)},
        strategy_name="trend", direction="buy", exit_reason="take_profit")
    assert created and row["status"] == "pending"
    return row


def _fill_data(symbol="XRP-USDT-SWAP", qty=3.0, price=0.74, fees=0.005):
    return {"trade_id": "tr-r", "symbol": symbol, "strategy_name": "trend",
            "direction": "buy", "price": price, "quantity": qty, "leverage": 2,
            "fees": fees, "authoritative_fill": True, "is_close": True,
            "signal_type": "take_profit", "exit_reason": "take_profit",
            "trace_id": "trace-r228"}


def _prepare_crash(runtime, ledger, key, row, fill_data, qty):
    storage = runtime.storage
    snap = runtime.journal._open_positions[fill_data["symbol"]]
    record = runtime._resolve_open_record(storage, fill_data["symbol"], "trend")
    expected, applied = runtime._expected_after(row, snap, record, fill_data, qty)
    before = runtime._read_db_state(record["id"])
    ledger.prepare_link(key, trade_id=record["id"], symbol=fill_data["symbol"],
                        before=before, expected=expected, **applied)
    return record["id"], before, expected, applied


@pytest.mark.asyncio
async def test_r228_outbox_crash_after_journal_commit_recovers_without_double(tmp_path):
    rec = _open_record(rec_id="recover-1", symbol="XRP-USDT-SWAP", side="short",
                       qty=7.0, price=0.7513, fees=0.0026, margin=2.63)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    fd = _fill_data(qty=3.0, price=0.74, fees=0.005)
    key = okx_fill_key({"ordId": "ord-r", "tradeId": "tr-r"})
    row = _enqueue_fill(ledger, key, "XRP-USDT-SWAP", fd, 3.0)
    rec_id, before, expected, applied = _prepare_crash(runtime, ledger, key, row, fd, 3.0)

    # 模拟崩溃窗口：Journal 已提交（trades+records+snapshot），ledger 仍 pending。
    fd_copy = copy.deepcopy(fd)
    await journal.record_fill(fd_copy)
    assert fd_copy.get("authoritative_record_synced") is True
    assert ledger.get(key)["status"] == "pending"
    assert runtime._state_matches(runtime._read_db_state(rec_id), expected)

    result = await runtime.resume(key)
    assert result == "records_synced"
    row2 = ledger.get(key)
    assert row2["status"] == "records_synced" and row2["applied_trade_id"] == rec_id
    assert ledger.link_get(key)["status"] == "records_synced"
    snap = journal._open_positions["XRP-USDT-SWAP"]
    assert snap.quantity == pytest.approx(4.0), "不能重复减仓"
    assert snap.closed_quantity == pytest.approx(3.0)
    tr = _trade_row(storage, rec_id)
    assert tr["quantity"] == pytest.approx(3.0)
    expected_net = (0.7513 - 0.74) * 3.0 - 0.005
    assert tr["pnl_usdt"] == pytest.approx(expected_net)


@pytest.mark.asyncio
async def test_r228_outbox_crash_between_trades_and_records_repairs_record(tmp_path):
    rec = _open_record(rec_id="recover-2", symbol="XRP-USDT-SWAP", side="short",
                       qty=7.0, price=0.7513, fees=0.0026, margin=2.63)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    fd = _fill_data(qty=7.0, price=0.72, fees=0.004)
    key = okx_fill_key({"ordId": "ord-r2", "tradeId": "tr-r2"})
    row = _enqueue_fill(ledger, key, "XRP-USDT-SWAP", fd, 7.0, gross=0.2191, fee=0.004,
                        ord_id="ord-r2", trade_id="tr-r2")
    rec_id, before, expected, applied = _prepare_crash(runtime, ledger, key, row, fd, 7.0)
    fd_copy = copy.deepcopy(fd)
    await journal.record_fill(fd_copy)
    # 把 records 模拟回“trades 已写、records 未写”的 before 状态（同一崩溃窗口）
    b = before["record"]
    storage.update_trade_record(rec_id, {"status": b["status"], "quantity": b["quantity"],
                                         "pnl": b["pnl"], "fees": b["fees"],
                                         "filled_price": b["filled_price"],
                                         "exit_reason": b["exit_reason"],
                                         "slippage_cost": b["slippage_cost"],
                                         "funding_cost": b["funding_cost"],
                                         "spread_cost": b["spread_cost"]})
    assert runtime._state_matches(runtime._read_db_state(rec_id), expected) is False
    _cur_trade = runtime._read_db_state(rec_id)["trade"]
    assert _cur_trade["quantity"] == pytest.approx(expected["trade"]["quantity"])
    assert _cur_trade["fees"] == pytest.approx(expected["trade"]["fees"])
    assert _cur_trade["pnl_usdt"] == pytest.approx(expected["trade"]["pnl_usdt"])

    result = await runtime.resume(key)
    assert result == "records_synced"
    row2 = _record_row(storage, "XRP-USDT-SWAP", rec_id)
    assert row2["status"] == "closed" and row2["quantity"] == pytest.approx(7.0)
    tr = _trade_row(storage, rec_id)
    assert tr["pnl_usdt"] == pytest.approx(expected["trade"]["pnl_usdt"])
    assert tr["quantity"] == pytest.approx(7.0)


@pytest.mark.asyncio
async def test_r228_outbox_crash_before_apply_retries_once_and_journal_applied_resumes(tmp_path):
    rec = _open_record(rec_id="recover-3", symbol="XRP-USDT-SWAP", side="short",
                       qty=7.0, price=0.7513, fees=0.0026, margin=2.63)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    fd = _fill_data(qty=2.0, price=0.74, fees=0.004)
    key = okx_fill_key({"ordId": "ord-r3", "tradeId": "tr-r3"})
    row = _enqueue_fill(ledger, key, "XRP-USDT-SWAP", fd, 2.0)
    _prepare_crash(runtime, ledger, key, row, fd, 2.0)
    # DB 仍是 before（进程在Journal之前死亡）→ resume 安全重放一次
    assert (await runtime.resume(key)) == "records_synced"
    assert journal._open_positions["XRP-USDT-SWAP"].quantity == pytest.approx(5.0)
    tr = _trade_row(storage, rec["id"])
    assert tr["quantity"] == pytest.approx(2.0)

    # 另一笔：ledger 已 journal_applied、records 尚未标 synced → resume 只做终态推进
    fd2 = _fill_data(qty=1.0, price=0.73, fees=0.002)
    key2 = okx_fill_key({"ordId": "ord-r3b", "tradeId": "tr-r3b"})
    row2 = _enqueue_fill(ledger, key2, "XRP-USDT-SWAP", fd2, 1.0, gross=0.03, fee=0.002,
                         ord_id="ord-r3b", trade_id="tr-r3b")
    rec_id2, before2, expected2, applied2 = _prepare_crash(runtime, ledger, key2, row2, fd2, 1.0)
    await journal.record_fill(copy.deepcopy(fd2))
    assert expected2 == runtime._read_db_state(rec_id2)
    assert ledger.mark_journal_applied(key2, rec_id2, **applied2) is True
    assert ledger.get(key2)["status"] == "journal_applied"
    assert (await runtime.resume(key2)) == "records_synced"
    assert _trade_row(storage, rec_id2)["quantity"] == pytest.approx(3.0), "没有第二次减仓"


@pytest.mark.asyncio
async def test_r228_outbox_concurrent_resume_applies_exactly_once(tmp_path):
    rec = _open_record(rec_id="recover-c", symbol="XRP-USDT-SWAP", side="short",
                       qty=7.0, price=0.7513, fees=0.0026, margin=2.63)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    fd = _fill_data(qty=3.0, price=0.74, fees=0.005)
    key = okx_fill_key({"ordId": "ord-c", "tradeId": "tr-c"})
    _enqueue_fill(ledger, key, "XRP-USDT-SWAP", fd, 3.0, ord_id="ord-c", trade_id="tr-c")
    results = await asyncio.gather(*[runtime.resume(key) for _ in range(6)])
    assert set(results) == {"records_synced"}
    assert journal._open_positions["XRP-USDT-SWAP"].quantity == pytest.approx(4.0)
    assert journal._open_positions["XRP-USDT-SWAP"].closed_quantity == pytest.approx(3.0)
    tr = _trade_row(storage, rec["id"])
    assert tr["quantity"] == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_r228_full_order_tracking_path_claims_ledger_and_skips_legacy(tmp_path):
    """实际 _track_active_orders filled 分支（非仅 helper）：第一次TP被min_hold跳过的问题消解。"""
    db = str(tmp_path / "track.db")
    cfg = {"sqlite": {"db_path": db},
           "trading": {"total_capital": 100.0, "min_hold_minutes": 10,
                       "trend_allocation": 1.0, "max_concurrent_positions": 12,
                       "taker_fee_rate": 0.0005},
           "execution": {"rate_limit": {"rest_requests_per_second": 10},
                         "retry_attempts": 2, "slippage_tolerance": 0.01,
                         "idempotency_enabled": False,
                         "dead_letter_persistence": {"enabled": False}},
           "adaptive_tp_sl": {"enabled": False}}
    storage = SQLiteStorage(cfg)
    rec = _open_record(rec_id="track-full", symbol="SUI-USDT-SWAP", side="long",
                       qty=10.0, price=0.5777, fees=0.0028885, margin=2.892)
    assert storage.save_trade_record(rec)
    journal = TradeJournal(cfg, storage, None)
    ledger = AuthoritativeFillLedger(db)
    runtime = FillLedgerRuntime(ledger, journal)
    journal.set_fill_runtime(runtime)
    client = LocalOKXClient({"symbols": ["SUI-USDT-SWAP"], "seed": 1}, seed=1)
    client.contracts_to_coins = lambda symbol, contracts: float(contracts)
    client.get_order = Mock(return_value={
        "state": "filled", "avgPx": "0.5777", "accFillSz": "4",
        "fee": "-0.0011554", "pnl": "0.0", "tradeId": "full-t1", "uTime": "1"})
    ex = OrderExecutor(cfg, client, MagicMock(), storage, None, journal)
    ex.set_order_queue(OrderQueue(cfg))
    ex._fill_runtime = runtime
    ex._active_orders["4210466503965519873"] = {
        "symbol": "SUI-USDT-SWAP", "direction": "sell", "side": "sell",
        "pos_side": "long", "price": 0.5777, "quantity": 4.0, "leverage": 2,
        "strategy_name": "trend", "signal_type": "take_profit",
        "order_type": "market", "order_id": "4210466503965519873",
        "trace_id": "trace-r228", "reduce_only": True,
        "exit_reason": "take_profit", "clOrdId": "cid-r228",
        "create_time": datetime.now(),
    }
    await ex._track_active_orders()
    assert "4210466503965519873" not in ex._active_orders
    # 旧代码在此处被 min_hold 跳过，只剩 legacy 写 records；r228必须调用 Journal 权威同步
    assert journal._open_positions["SUI-USDT-SWAP"].quantity == pytest.approx(6.0)
    r = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    assert r["quantity"] == pytest.approx(6.0)
    assert r["pnl"] == pytest.approx(-0.0011554)
    assert r["fees"] == pytest.approx(0.0028885 + 0.0011554)
    tr = _trade_row(storage, rec["id"])
    assert tr["quantity"] == pytest.approx(4.0)
    rows = ledger.list_outbox(("records_synced",))
    assert len(rows) == 1 and rows[0]["source"] == "order_tracking"


@pytest.mark.asyncio
async def test_r228_full_ghost_mixin_path_uses_ledger_and_fresh_record(tmp_path):
    rec = _open_record(rec_id="ghost-full", symbol="SUI-USDT-SWAP", side="long",
                       qty=10.0, price=1.0, fees=0.01, margin=5.0)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    b1 = {"billId": "full-b1", "instId": "SUI-USDT-SWAP", "side": "sell",
          "posSide": "long", "subType": "5", "pnl": "0.50", "fee": "-0.02",
          "sz": "4", "px": "1.05", "ordId": "full-ghost-o1",
          "ts": str(int((datetime.now() - timedelta(minutes=2)).timestamp() * 1000))}
    first = await apply_ghost_bills_with_ledger(
        ledger=ledger, journal=journal, storage=storage, rec=rec,
        candidates=build_bill_candidates_with_raw([b1]), indices=[0], rate=1.0)
    assert first["status"] == "applied_partial"
    fresh = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    b2 = {"billId": "full-b2", "instId": "SUI-USDT-SWAP", "side": "sell",
          "posSide": "long", "subType": "5", "pnl": "-0.20", "fee": "-0.03",
          "sz": "6", "px": "0.99", "ordId": "full-ghost-o2",
          "ts": str(int((datetime.now() - timedelta(minutes=1)).timestamp() * 1000))}

    class _BillClient:
        def get_all_bills_paginated(self, **kwargs):
            return [dict(b2)]

        def coin_to_contracts(self, symbol, coins):
            return float(coins)

    ex = OrderExecutor.__new__(OrderExecutor)
    ex.okx_client = _BillClient()
    ex.sqlite_storage = storage
    ex._trade_journal = journal
    ex._fill_runtime = runtime
    ex._consumed_ghost_bill_keys = set()
    await ex._close_ghosts_with_bill_backfill({"SUI-USDT-SWAP:long": [fresh]})
    assert "SUI-USDT-SWAP" not in journal._open_positions
    r2 = _record_row(storage, "SUI-USDT-SWAP", rec["id"])
    assert r2["status"] == "closed" and r2["quantity"] == pytest.approx(10.0)
    assert r2["pnl"] == pytest.approx(0.25)
    assert r2["fees"] == pytest.approx(0.06)
    assert len(ledger.list_outbox(("records_synced",))) == 2


@pytest.mark.asyncio
async def test_r228_outbox_transient_error_stays_pending_and_retries_once(tmp_path, monkeypatch):
    rec = _open_record(rec_id="recover-retry", symbol="XRP-USDT-SWAP", side="short",
                       qty=7.0, price=0.7513, fees=0.0026, margin=2.63)
    storage, journal, ledger, runtime = _setup(tmp_path, rec)
    fd = _fill_data(qty=3.0, price=0.74, fees=0.005)
    key = okx_fill_key({"ordId": "ord-retry", "tradeId": "tr-retry"})
    _enqueue_fill(ledger, key, "XRP-USDT-SWAP", fd, 3.0,
                  ord_id="ord-retry", trade_id="tr-retry")
    original = journal.record_fill
    calls = {"n": 0}

    async def flaky(fill_data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient sqlite busy")
        return await original(fill_data)

    monkeypatch.setattr(journal, "record_fill", flaky)
    assert (await runtime.resume(key)) == "pending"
    assert ledger.get(key)["status"] == "pending"
    assert journal._open_positions["XRP-USDT-SWAP"].quantity == pytest.approx(7.0)
    assert _trade_row(storage, rec["id"]) is None
    assert (await runtime.resume(key)) == "records_synced"
    assert calls["n"] == 2
    assert journal._open_positions["XRP-USDT-SWAP"].quantity == pytest.approx(4.0)
    assert _trade_row(storage, rec["id"])["quantity"] == pytest.approx(3.0)
