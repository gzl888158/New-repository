"""分析 Epoch 基线机制单元测试。

验证：
1. _load_epoch_baseline 自适应读取 heartbeat.json
2. _load_history 累计器只算 epoch 后交易
3. reset_epoch_baseline 重算累计器
4. archive_pre_epoch_trades 归档后热表只留 epoch 后
"""
import json
import os
import tempfile
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from core.trade_journal import TradeJournal, TradeRecord
from data.sqlite_storage import SQLiteStorage


def _make_storage(db_path=":memory:"):
    """创建真实 SQLiteStorage（内存库），供 epoch 逻辑测试。"""
    config = {"sqlite": {"db_path": db_path}}
    return SQLiteStorage(config)


def _insert_trade(conn, trade_id, exit_time_str, pnl_usdt, win, strategy_name="test"):
    """向 trades 表插入一条测试交易。"""
    conn.execute(text(
        "INSERT OR REPLACE INTO trades "
        "(trade_id, symbol, strategy_name, direction, entry_price, exit_price, "
        "quantity, leverage, entry_time, exit_time, fees, pnl, pnl_usdt, win, "
        "entry_signal_type, exit_reason, slippage_cost, funding_cost, spread_cost, "
        "trace_id, created_at) "
        "VALUES (:id, 'BTC', :strat, 'long', 100, 101, 1, 1, "
        ":entry, :exit, 0.1, 1.0, :pnl, :win, 'momentum', 'take_profit', "
        "0, 0, 0, '', :created)"
    ), {
        "id": trade_id, "strat": strategy_name,
        "entry": exit_time_str, "exit": exit_time_str,
        "pnl": pnl_usdt, "win": 1 if win else 0,
        "created": exit_time_str,
    })


_TRADES_SCHEMA = '''
    CREATE TABLE IF NOT EXISTS trades (
        trade_id TEXT PRIMARY KEY, symbol TEXT, strategy_name TEXT,
        direction TEXT, entry_price REAL, exit_price REAL, quantity REAL,
        leverage INTEGER, entry_time TEXT, exit_time TEXT, fees REAL,
        pnl REAL, pnl_usdt REAL, win INTEGER, entry_signal_type TEXT,
        exit_reason TEXT, slippage_cost REAL DEFAULT 0,
        funding_cost REAL DEFAULT 0, spread_cost REAL DEFAULT 0,
        trace_id TEXT DEFAULT '', created_at TEXT
    )
'''


def _make_minimal_journal(storage, epoch_baseline=None):
    """用 object.__new__ 创建最小化 TradeJournal，绕过 __init__ 的重依赖。"""
    journal = object.__new__(TradeJournal)
    journal.sqlite_storage = storage
    journal._trades = {}
    journal._open_positions = {}
    journal._equity_curve = []
    journal._wins = 0
    journal._losses = 0
    journal._realized_pnl = 0.0
    journal._current_equity = 1000.0
    journal._total_fees_paid = 0.0
    journal._epoch_baseline = epoch_baseline
    # mock get_all_open_records 避免 _load_history 访问真实 trade_records
    storage.get_all_open_records = lambda: []
    return journal


class TestEpochBaseline:
    """epoch 基线自适应读取与持久化。"""

    def test_load_epoch_baseline_first_time_from_heartbeat(self, tmp_path):
        """首次部署：learning_state 无基线 → 从 heartbeat.json start_time 自适应读取。"""
        storage = _make_storage()
        # 建表（trade_journal._initialize_tables 的子集）
        conn = storage.get_connection()
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS trades (
                trade_id TEXT PRIMARY KEY, symbol TEXT, strategy_name TEXT,
                direction TEXT, entry_price REAL, exit_price REAL, quantity REAL,
                leverage INTEGER, entry_time TEXT, exit_time TEXT, fees REAL,
                pnl REAL, pnl_usdt REAL, win INTEGER, entry_signal_type TEXT,
                exit_reason TEXT, created_at TEXT
            )
        '''))
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS learning_state (
                key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
            )
        '''))
        conn.commit()
        conn.close()

        # 模拟 heartbeat.json
        hb_time = datetime(2026, 10, 12, 11, 42, 10)
        hb_path = os.path.join(tmp_path, "heartbeat.json")
        with open(hb_path, "w") as f:
            json.dump({"pid": 12345, "start_time": hb_time.isoformat()}, f)

        journal = _make_minimal_journal(storage)
        with patch.object(TradeJournal, '_read_heartbeat_start_time',
                          return_value=hb_time):
            journal._load_epoch_baseline()

        assert journal._epoch_baseline == hb_time

        # 验证已持久化到 learning_state
        conn = storage.get_connection()
        row = conn.execute(text(
            "SELECT value FROM learning_state WHERE key = 'analysis_epoch_baseline'"
        )).fetchone()
        conn.close()
        assert row is not None
        assert json.loads(row[0])["baseline"] == hb_time.isoformat()

    def test_load_epoch_baseline_persisted_across_restart(self):
        """已有基线 → 沿用，不覆盖（跨重启稳定）。"""
        storage = _make_storage()
        conn = storage.get_connection()
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS learning_state (
                key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
            )
        '''))
        old_time = datetime(2026, 10, 1, 0, 0, 0)
        conn.execute(text(
            "INSERT INTO learning_state (key, value, updated_at) "
            "VALUES ('analysis_epoch_baseline', :val, :ts)"
        ), {"val": json.dumps({"baseline": old_time.isoformat()}), "ts": old_time.isoformat()})
        conn.commit()
        conn.close()

        journal = _make_minimal_journal(storage)
        journal._load_epoch_baseline()

        assert journal._epoch_baseline == old_time


class TestLoadHistoryEpochFilter:
    """_load_history 累计器只算 epoch 后交易。"""

    def _setup_trades_table(self, storage):
        conn = storage.get_connection()
        conn.execute(text(_TRADES_SCHEMA))
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS equity_curve (
                timestamp TEXT PRIMARY KEY, total_equity REAL,
                available_balance REAL, used_margin REAL,
                unrealized_pnl REAL, realized_pnl REAL,
                win_rate REAL, total_trades INTEGER
            )
        '''))
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS learning_state (
                key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
            )
        '''))
        conn.commit()
        conn.close()

    def test_accumulators_only_count_post_epoch(self):
        """pre-epoch 交易不计入 _realized_pnl/_wins/_losses。"""
        storage = _make_storage()
        self._setup_trades_table(storage)

        epoch = datetime(2026, 10, 12, 11, 42, 0)
        pre_time = epoch - timedelta(hours=2)
        post_time = epoch + timedelta(hours=1)

        conn = storage.get_connection()
        # pre-epoch: 3 笔（2 亏 1 赢，pnl=-10）
        _insert_trade(conn, "pre1", pre_time.isoformat(), -5.0, False)
        _insert_trade(conn, "pre2", pre_time.isoformat(), -3.0, False)
        _insert_trade(conn, "pre3", pre_time.isoformat(), 2.0, True)
        # post-epoch: 2 笔（1 赢 1 亏，pnl=7）
        _insert_trade(conn, "post1", post_time.isoformat(), 10.0, True)
        _insert_trade(conn, "post2", post_time.isoformat(), -3.0, False)
        conn.commit()
        conn.close()

        journal = _make_minimal_journal(storage, epoch_baseline=epoch)
        journal._load_history()

        # 累计器只算 post-epoch
        assert journal._wins == 1   # post1
        assert journal._losses == 1  # post2
        assert journal._realized_pnl == pytest.approx(7.0)  # 10 - 3
        # _trades dict 保留全量（5 笔）
        assert len(journal._trades) == 5

    def test_no_epoch_baseline_all_counted(self):
        """无 epoch 基线 → 全量累计（向后兼容）。"""
        storage = _make_storage()
        self._setup_trades_table(storage)

        t1 = datetime(2026, 9, 1, 10, 0, 0)
        t2 = datetime(2026, 10, 20, 10, 0, 0)
        conn = storage.get_connection()
        _insert_trade(conn, "t1", t1.isoformat(), -5.0, False)
        _insert_trade(conn, "t2", t2.isoformat(), 8.0, True)
        conn.commit()
        conn.close()

        journal = _make_minimal_journal(storage, epoch_baseline=None)
        journal._load_history()

        assert journal._wins == 1
        assert journal._losses == 1
        assert journal._realized_pnl == pytest.approx(3.0)


class TestResetEpochBaseline:
    """reset_epoch_baseline 重算累计器。"""

    def test_reset_recomputes_accumulators(self):
        """重置基线后，累计器只反映新 epoch 后的交易。"""
        storage = _make_storage()
        conn = storage.get_connection()
        conn.execute(text('''
            CREATE TABLE IF NOT EXISTS learning_state (
                key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
            )
        '''))
        conn.commit()
        conn.close()

        old_epoch = datetime(2026, 10, 1, 0, 0, 0)
        journal = _make_minimal_journal(storage, epoch_baseline=old_epoch)

        # 模拟内存中有 3 笔交易（2 笔在 old_epoch 后，1 笔在 old_epoch 前）
        t_pre = TradeRecord(
            trade_id="pre", symbol="BTC", strategy_name="test", direction="long",
            entry_price=100, exit_price=101, quantity=1, leverage=1,
            entry_time=old_epoch - timedelta(days=1),
            exit_time=old_epoch - timedelta(days=1),
            fees=0, pnl_pct=1.0, pnl_usdt=-5.0, win=False,
            entry_signal_type="momentum", exit_reason="stop_loss",
        )
        t_post1 = TradeRecord(
            trade_id="post1", symbol="BTC", strategy_name="test", direction="long",
            entry_price=100, exit_price=101, quantity=1, leverage=1,
            entry_time=old_epoch + timedelta(days=1),
            exit_time=old_epoch + timedelta(days=1),
            fees=0, pnl_pct=1.0, pnl_usdt=10.0, win=True,
            entry_signal_type="momentum", exit_reason="take_profit",
        )
        t_post2 = TradeRecord(
            trade_id="post2", symbol="BTC", strategy_name="test", direction="long",
            entry_price=100, exit_price=101, quantity=1, leverage=1,
            entry_time=old_epoch + timedelta(days=2),
            exit_time=old_epoch + timedelta(days=2),
            fees=0, pnl_pct=1.0, pnl_usdt=-3.0, win=False,
            entry_signal_type="momentum", exit_reason="stop_loss",
        )
        journal._trades = {"pre": t_pre, "post1": t_post1, "post2": t_post2}
        journal._wins = 1
        journal._losses = 1
        journal._realized_pnl = 7.0

        # 重置基线到 now（t_post1 和 t_post2 都在 now 之前 → 会被排除）
        with patch('core.trade_journal.datetime') as mock_dt:
            new_epoch = datetime(2026, 10, 20, 0, 0, 0)
            mock_dt.now.return_value = new_epoch
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            journal.reset_epoch_baseline()

        assert journal._epoch_baseline == new_epoch
        # 所有交易都在 new_epoch 之前 → 累计器归零
        assert journal._wins == 0
        assert journal._losses == 0
        assert journal._realized_pnl == pytest.approx(0.0)


class TestArchivePreEpoch:
    """archive_pre_epoch_trades 归档测试。"""

    def test_archive_moves_pre_epoch_trades(self):
        """归档后 trades 热表只留 epoch 后交易，trades_archive 存旧数据。"""
        storage = _make_storage()
        # 触发 _migrate_schema 建 trades_archive 表
        storage._migrate_schema()

        epoch = datetime(2026, 10, 12, 11, 42, 0)
        pre_time = epoch - timedelta(hours=2)
        post_time = epoch + timedelta(hours=1)

        conn = storage.get_connection()
        conn.execute(text(_TRADES_SCHEMA))
        _insert_trade(conn, "pre1", pre_time.isoformat(), -5.0, False)
        _insert_trade(conn, "pre2", pre_time.isoformat(), 2.0, True)
        _insert_trade(conn, "post1", post_time.isoformat(), 8.0, True)
        conn.commit()
        conn.close()

        # 归档前：3 笔在热表
        assert storage.get_pre_epoch_trade_count(epoch) == 2

        result = storage.archive_pre_epoch_trades(epoch)
        assert result["archived"] == 2
        assert result["remaining"] == 0

        # 归档后热表只剩 1 笔 post-epoch
        conn = storage.get_connection()
        hot_count = conn.execute(text("SELECT COUNT(*) FROM trades")).scalar()
        arch_count = conn.execute(text("SELECT COUNT(*) FROM trades_archive")).scalar()
        archived_pnl = storage.get_archived_trades_pnl()
        conn.close()

        assert hot_count == 1
        assert arch_count == 2
        assert archived_pnl == pytest.approx(-3.0)  # -5 + 2

    def test_archive_none_baseline_noop(self):
        """epoch_baseline=None → 不归档。"""
        storage = _make_storage()
        result = storage.archive_pre_epoch_trades(None)
        assert result["archived"] == 0
        assert result["remaining"] == 0
