"""对账权威源回归测试（2026-11-13 统一到 trade_records）。

历史：原实现取 TradeJournal `trades` 聚类值，实测 163 条合计 +19.183、聚类后 +6.287，
与交易所权益差 -13.03 严重背离；按账单重建后的 trade_records 为 -7.3713，明显收敛。
现约定：`trade_records` 为对账唯一权威源（可回滚、可用交易所账单复核），
Journal 仅用于策略归因（见末尾用例）。
"""

from sqlalchemy import text

from data.sqlite_storage import SQLiteStorage


def _make_storage():
    return SQLiteStorage({"sqlite": {"db_path": ":memory:"}})


def _ensure_trades_table(engine):
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS trades ("
            "trade_id VARCHAR, symbol VARCHAR, strategy_name VARCHAR, direction VARCHAR, "
            "quantity FLOAT, pnl_usdt FLOAT, entry_time VARCHAR, exit_time VARCHAR)"
        ))


def _insert_records(engine, rows):
    with engine.begin() as conn:
        for r in rows:
            conn.execute(
                text("INSERT INTO trade_records "
                     "(id, symbol, strategy_name, side, quantity, pnl, status, close_time) "
                     "VALUES (:id, :sym, :strat, :side, :qty, :pnl, :status, :ct)"),
                {"id": r[0], "sym": r[1], "strat": r[2], "side": r[3],
                 "qty": r[4], "pnl": r[5], "status": r[6], "ct": r[7]},
            )


def _insert_journal(engine, rows):
    with engine.begin() as conn:
        for r in rows:
            conn.execute(
                text("INSERT INTO trades (trade_id, symbol, strategy_name, direction, "
                     "quantity, pnl_usdt, entry_time, exit_time) "
                     "VALUES (:tid, :sym, :strat, :dir, :qty, :pnl, :et, :xt)"),
                {"tid": r[0], "sym": r[1], "strat": r[2], "dir": r[3],
                 "qty": r[4], "pnl": r[5], "et": r[6], "xt": r[7]},
            )


def test_authoritative_uses_trade_records_closed_only():
    """权威口径 = trade_records 中 closed 记录的 pnl 合计，未平仓不计。"""
    st = _make_storage()
    _insert_records(st._engine, [
        ("r1", "XRP-USDT-SWAP", "grid", "long", 1.0, 2.0, "closed", "2026-11-13 10:00:00"),
        ("r2", "ARB-USDT-SWAP", "grid", "long", 1.0, -0.5, "closed", "2026-11-13 10:05:00"),
        ("r3", "SUI-USDT-SWAP", "grid", "long", 1.0, 9.0, "open", None),
    ])
    assert round(st.get_authoritative_realized_pnl(), 4) == 1.5


def test_journal_duplicates_do_not_affect_reconciliation():
    """Journal 的重复累计快照不再参与对账，即使存在也不影响权威值。"""
    st = _make_storage()
    _ensure_trades_table(st._engine)
    _insert_journal(st._engine, [
        ("a1", "XRP-USDT-SWAP", "grid", "short", 14.8, 0.338, "2026-10-16T19:42:22", "2026-10-16T20:00:00"),
        ("a2", "XRP-USDT-SWAP", "grid", "short", 28.4, 0.675, "2026-10-16T19:42:22", "2026-10-16T20:00:00"),
        ("a3", "XRP-USDT-SWAP", "grid", "short", 94.8, 2.165, "2026-10-16T19:42:22", "2026-10-16T20:00:00"),
    ])
    assert st.get_authoritative_realized_pnl() == 0.0


def test_recent_strategy_pnl_also_deduped():
    """策略级归因仍用 Journal 口径并去重（capital_efficiency 依赖）。"""
    st = _make_storage()
    _ensure_trades_table(st._engine)
    _insert_journal(st._engine, [
        ("d1", "XRP-USDT-SWAP", "grid", "short", 14.8, 0.338, "2026-10-16T19:42:22", "2999-01-01T00:00:00"),
        ("d2", "XRP-USDT-SWAP", "grid", "short", 94.8, 2.165, "2026-10-16T19:42:22", "2999-01-01T00:00:00"),
    ])
    result = st.get_recent_strategy_pnl_authoritative(hours=24 * 365 * 100)
    assert round(result["grid"], 4) == 2.165
