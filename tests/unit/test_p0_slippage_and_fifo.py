"""P0 修复回归测试：slippage_cost/spread_cost 落库 + 网格 FIFO open 记录匹配。

覆盖本轮三处修复：
1. execution/order_executor/_order_tracking.py — 平仓回写 slippage/spread cost
2. kernel/pnl_bill_matching.py — ghost bill 回填 slippage_cost
3. data/sqlite_storage.py + execution/order_executor/_order_tracking.py + data/trade_journal.py —
   网格策略使用 get_oldest_open_record（FIFO），其他策略保持 get_latest_open_record（LIFO）

任何后续 refactor 都不得移除这些字段回写或把 grid 匹配退回 LIFO，否则
未归属的滑点/点差会再次堆积成 PnL 对账缺口，且旧 open 记录沦为 ghost_close。
"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from execution.order_executor import OrderExecutor
from kernel.pnl_bill_matching import build_updates


# ─────────────────────────── P0-2: slippage/spread cost 回写 ───────────────────────────


def test_ghost_bill_backfill_includes_slippage_cost():
    """build_updates 从 entry price vs 加权 px 计算 slippage_cost 并写入 updates。"""
    rec = {
        "id": "trade-1",
        "price": 100.0,
        "quantity": 2.0,
        "leverage": 3,
        "margin": 66.67,
        "exit_reason": "ghost_close",
    }
    # candidate tuple: (inst_id, side, dt, pnl, fee, px, sz)
    dt = datetime(2026, 11, 3, 10, 0, 0)
    candidates = [("BTC-USDT-SWAP", "sell", dt, 5.0, -0.02, 101.5, 2.0)]

    updates, total_pnl, total_fee, px, n_bills = build_updates(rec, candidates, [0])

    assert n_bills == 1
    assert px == pytest.approx(101.5)
    # |101.5 - 100| × 2 = 3.0 USDT
    assert updates["slippage_cost"] == pytest.approx(3.0)
    # PnL net = 5.0 + (-0.02) = 4.98
    assert updates["pnl"] == pytest.approx(4.98)


def test_ghost_bill_backfill_skips_slippage_when_entry_missing():
    """entry price 缺失时不应抛异常，也不应写入 slippage_cost。"""
    rec = {"id": "trade-2", "quantity": 1.0, "leverage": 3, "margin": 100.0}
    dt = datetime(2026, 11, 3, 10, 0, 0)
    candidates = [("XRP-USDT-SWAP", "sell", dt, 1.0, -0.01, 1.30, 1.0)]

    updates, *_ = build_updates(rec, candidates, [0])

    assert "slippage_cost" not in updates


# ─────────────────────────── P0-3: grid 使用 FIFO 匹配 open 记录 ───────────────────────────


class _FakeQuery:
    """构造链式 filter/order_by/first 用于校验 sqlite_storage 的选择。"""

    def __init__(self, records):
        self._records = list(records)
        self._order_asc = None

    def filter(self, *args, **kwargs):
        # 桩：不做实际过滤，测试用例保证 records 已是期望集合
        return self

    def order_by(self, clause):
        # 仅记录排序方向，由 first() 应用
        # clause 的字符串表示包含 desc/asc 关键字
        text = str(clause).lower()
        self._order_asc = "asc" in text or "asc()" in text
        return self

    def first(self):
        if not self._records:
            return None
        if self._order_asc:
            return self._records[0]
        return self._records[-1]


class _FakeSession:
    """捕获 storage 层调用的查询顺序，验证 asc/desc 是否被正确应用。"""

    def __init__(self, records_oldest_first):
        self._records = records_oldest_first  # 按 create_time 升序排列
        self.query_calls = []

    def query(self, model):
        q = _FakeQuery(self._records)
        self.query_calls.append(q)
        return q

    def close(self):
        pass


class _FakeTradeRecord:
    """ORM 桩：只需可被 _trade_to_dict 转换。"""

    def __init__(self, rec_id, create_time, symbol, strategy_name):
        self.id = rec_id
        self.create_time = create_time
        self.symbol = symbol
        self.strategy_name = strategy_name


def _make_storage_with_open_records(records_oldest_first):
    """构造一个 sqlite_storage 实例，覆盖 _Session 与 _trade_to_dict。"""
    from data.sqlite_storage import SQLiteStorage

    storage = SQLiteStorage.__new__(SQLiteStorage)
    session = _FakeSession(records_oldest_first)
    storage._Session = lambda: session
    storage._trade_to_dict = lambda r: {
        "id": r.id, "create_time": r.create_time,
        "symbol": r.symbol, "strategy_name": r.strategy_name,
    }
    return storage, session


def test_get_oldest_open_record_returns_earliest():
    """get_oldest_open_record 必须以 create_time asc 取到最早的一条。"""
    t0 = datetime(2026, 11, 3, 10, 0, 0)
    records = [
        _FakeTradeRecord("oldest", t0, "SUI-USDT-SWAP", "grid"),
        _FakeTradeRecord("middle", t0 + timedelta(minutes=5), "SUI-USDT-SWAP", "grid"),
        _FakeTradeRecord("newest", t0 + timedelta(minutes=10), "SUI-USDT-SWAP", "grid"),
    ]
    storage, session = _make_storage_with_open_records(records)

    result = storage.get_oldest_open_record("SUI-USDT-SWAP", "grid")

    assert result is not None
    assert result["id"] == "oldest"
    assert session.query_calls[0]._order_asc is True


def test_get_latest_open_record_returns_newest():
    """get_latest_open_record 仍必须以 create_time desc 取到最新的一条（非 grid 策略保留 LIFO）。"""
    t0 = datetime(2026, 11, 3, 10, 0, 0)
    records = [
        _FakeTradeRecord("oldest", t0, "ARB-USDT-SWAP", "trend"),
        _FakeTradeRecord("middle", t0 + timedelta(minutes=5), "ARB-USDT-SWAP", "trend"),
        _FakeTradeRecord("newest", t0 + timedelta(minutes=10), "ARB-USDT-SWAP", "trend"),
    ]
    storage, session = _make_storage_with_open_records(records)

    result = storage.get_latest_open_record("ARB-USDT-SWAP", "trend")

    assert result is not None
    assert result["id"] == "newest"
    assert session.query_calls[0]._order_asc is False


# ─────────────────────────── 集成：_determine_order_type 对 close 信号仍返回 market ───────────────────────────


def test_reduce_only_close_still_resolves_to_market():
    """P0-1 澄清：close 信号即使 order_type 空也走 market，不是 bug。"""
    ex = object.__new__(OrderExecutor)
    ex.config = {"strategies": {"grid": {}}, "paper_trading": {}}

    order_data = {
        "strategy_name": "trend",
        "signal_type": "take_profit",
        "symbol": "SUI-USDT-SWAP",
        "side": "sell",
        "price": 0.17,
        "quantity": 100,
        "reduce_only": True,
        "order_type": "",  # 空，交由 _determine_order_type 判断
    }

    assert asyncio.run(ex._determine_order_type(order_data)) == "market"


def test_grid_open_signal_resolves_to_post_only():
    """grid 非平仓仍走 post_only（P0-3 修复不改变该行为）。"""
    ex = object.__new__(OrderExecutor)
    ex.config = {
        "strategies": {"grid": {"entry_post_only": True}},
        "paper_trading": {},
    }

    order_data = {
        "strategy_name": "grid",
        "signal_type": "grid_trade",
        "symbol": "ARB-USDT-SWAP",
        "side": "buy",
        "price": 0.16,
        "quantity": 100,
        "reduce_only": False,
        "order_type": "",
    }

    assert asyncio.run(ex._determine_order_type(order_data)) == "post_only"


# ─────────────────────────── Task #28: 历史 slippage_cost 回填 ───────────────────────────


import sqlite3 as _sqlite3

from scripts.backfill_trade_records import (
    backfill_slippage_from_prices,
    backfill_slippage_into_trades,
)


_SCHEMA_TRADE_RECORDS = """
CREATE TABLE trade_records (
    id TEXT PRIMARY KEY,
    symbol TEXT, side TEXT, strategy_name TEXT,
    price REAL, filled_price REAL, quantity REAL,
    status TEXT, close_time TEXT, create_time TEXT,
    pnl REAL, fees REAL, slippage_cost REAL, spread_cost REAL, funding_cost REAL,
    exit_reason TEXT
)
"""
_SCHEMA_TRADES = """
CREATE TABLE trades (
    trade_id TEXT PRIMARY KEY,
    symbol TEXT, direction TEXT, strategy_name TEXT,
    entry_price REAL, exit_price REAL, quantity REAL,
    entry_time TEXT, exit_time TEXT,
    pnl REAL, pnl_usdt REAL, slippage_cost REAL,
    exit_reason TEXT
)
"""


def _conn_with(records, trades):
    conn = _sqlite3.connect(":memory:")
    conn.execute(_SCHEMA_TRADE_RECORDS)
    conn.execute(_SCHEMA_TRADES)
    for r in records:
        conn.execute(
            "INSERT INTO trade_records (id,symbol,side,strategy_name,price,filled_price,quantity,"
            "status,close_time,create_time,pnl,fees,slippage_cost,spread_cost,funding_cost,exit_reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", r
        )
    for t in trades:
        conn.execute(
            "INSERT INTO trades (trade_id,symbol,direction,strategy_name,entry_price,exit_price,"
            "quantity,entry_time,exit_time,pnl,pnl_usdt,slippage_cost,exit_reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", t
        )
    conn.commit()
    return conn


def _rec(rec_id, price, filled, qty, slip=None, status="closed"):
    return (rec_id, "SUI-USDT-SWAP", "long", "grid", price, filled, qty, status,
            "2026-11-03T10:00:00", "2026-11-03T09:00:00",
            1.0, 0.02, slip, 0.0, 0.0, "grid_close")


def test_backfill_slippage_uses_local_prices_and_skips_completed():
    """本地已回填 slippage 的记录不动；候选记录写 |filled-price|*qty。"""
    conn = _conn_with(
        [
            _rec("a", 100.0, 101.5, 2.0),        # 应回填 3.0
            _rec("b", 100.0, 100.0, 5.0),        # 无滑点，slip=0 不写
            _rec("c", 50.0, 55.0, 1.0, slip=9.9),  # 已有非零值，跳过
            _rec("d", 0.0, 55.0, 1.0),           # price 缺失，跳过
            _rec("e", 100.0, 0.0, 1.0),          # filled_price 缺失，跳过
        ],
        [],
    )

    result = backfill_slippage_from_prices(conn, dry_run=False)

    assert result["written"] == 1
    assert result["candidates"] == 2  # a, b 齐全且 slippage 缺失；c 已有非零值故排除
    row = conn.execute("SELECT slippage_cost FROM trade_records WHERE id='a'").fetchone()
    assert row[0] == pytest.approx(3.0)
    # 已有非零值不覆盖
    row = conn.execute("SELECT slippage_cost FROM trade_records WHERE id='c'").fetchone()
    assert row[0] == pytest.approx(9.9)


def test_backfill_slippage_dry_run_does_not_write():
    conn = _conn_with([_rec("a", 100.0, 101.5, 2.0)], [])

    result = backfill_slippage_from_prices(conn, dry_run=True)

    assert result["written"] == 1  # 统计命中数
    row = conn.execute("SELECT slippage_cost FROM trade_records WHERE id='a'").fetchone()
    assert row[0] is None


def test_backfill_slippage_into_trades_syncs_missing_only():
    """trades.slippage_cost=0 的行按 (symbol,direction,分钟粒度 exit_time) 从 trade_records 回灌；
    已非零的 trades 行不覆盖。"""
    records = [
        _rec("a", 100.0, 101.5, 2.0, slip=None),
    ]
    records[0] = list(records[0])
    records[0][12] = 3.0  # slippage_cost=3.0 已回填
    records[0] = tuple(records[0])
    trades = [
        ("t-missing", "SUI-USDT-SWAP", "long", "grid", 100.0, 101.5, 2.0,
         "2026-11-03T09:00:00", "2026-11-03T10:00:00", 1.0, 1.0, 0.0, "grid_close"),
        ("t-existing", "SUI-USDT-SWAP", "long", "grid", 100.0, 101.5, 2.0,
         "2026-11-03T09:00:00", "2026-11-03T10:00:00", 1.0, 1.0, 2.5, "grid_close"),
    ]
    conn = _conn_with(records, trades)

    result = backfill_slippage_into_trades(conn, dry_run=False)

    # 两条 trades 都 join 到同一 record；但 t-existing 已经非零，SQL 只回灌 t-missing。
    assert result["written"] == 1
    row = conn.execute("SELECT slippage_cost FROM trades WHERE trade_id='t-missing'").fetchone()
    assert row[0] == pytest.approx(3.0)
    row = conn.execute("SELECT slippage_cost FROM trades WHERE trade_id='t-existing'").fetchone()
    assert row[0] == pytest.approx(2.5)
