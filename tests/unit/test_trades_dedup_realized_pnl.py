"""get_authoritative_realized_pnl 去重口径回归测试。

背景（2026-10-19）：TradeJournal 对同一逻辑仓位会分步/多套 trade_id 重复写入
（网格加仓逐步放大 quantity，每步记一次累计 pnl）。直接 SUM(pnl_usdt) 会成倍高估
已实现盈亏（实测 16.69 vs 账户实际 3.38），制造对账缺口。

修复：按 (symbol, direction, entry_time) 聚类，仅取 quantity 最大（最终快照）那一行求和。
本测试用内存库复现重复簇，验证去重后的口径等于真实口径。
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


def _insert(engine, rows):
    with engine.begin() as conn:
        for r in rows:
            conn.execute(
                text("INSERT INTO trades (trade_id, symbol, strategy_name, direction, "
                     "quantity, pnl_usdt, entry_time, exit_time) "
                     "VALUES (:tid, :sym, :strat, :dir, :qty, :pnl, :et, :xt)"),
                {"tid": r[0], "sym": r[1], "strat": r[2], "dir": r[3],
                 "qty": r[4], "pnl": r[5], "et": r[6], "xt": r[7]},
            )


def test_duplicate_snapshots_deduped():
    """同一 entry_time 的重复累计快照，只计 qty 最大行，不重复求和。"""
    st = _make_storage()
    _ensure_trades_table(st._engine)
    # 复现 XRP 10-16 簇：qty 递增、pnl 累计，总量被重复计入
    _insert(st._engine, [
        ("a1", "XRP-USDT-SWAP", "grid", "short", 14.8, 0.338, "2026-10-16T19:42:22", "2026-10-16T20:00:00"),
        ("a2", "XRP-USDT-SWAP", "grid", "short", 28.4, 0.675, "2026-10-16T19:42:22", "2026-10-16T20:00:00"),
        ("a3", "XRP-USDT-SWAP", "grid", "short", 94.8, 2.165, "2026-10-16T19:42:22", "2026-10-16T20:00:00"),
    ])
    # 原始 SUM=3.178，去重后应取 qty=94.8 那一行 = 2.165
    assert st.get_authoritative_realized_pnl() == 2.165


def test_distinct_entry_times_all_counted():
    """不同 entry_time 的独立成交应全部计入。"""
    st = _make_storage()
    _ensure_trades_table(st._engine)
    _insert(st._engine, [
        ("b1", "ARB-USDT-SWAP", "grid", "long", 383.0, -1.5237, "2026-10-18T21:34:17", "2026-10-18T21:40:00"),
        ("b2", "ARB-USDT-SWAP", "grid", "long", 413.2, 1.1820, "2026-10-19T03:56:35", "2026-10-19T04:10:00"),
    ])
    assert round(st.get_authoritative_realized_pnl(), 4) == round(-1.5237 + 1.1820, 4)


def test_same_entry_time_different_symbol_kept_separate():
    """同 entry_time 但不同 symbol/direction 属不同逻辑仓位，各自计数。"""
    st = _make_storage()
    _ensure_trades_table(st._engine)
    _insert(st._engine, [
        ("c1", "ETH-USDT-SWAP", "grid", "short", 0.0336, 1.12, "2026-10-18T21:14:53", "2026-10-18T21:20:00"),
        ("c2", "XRP-USDT-SWAP", "grid", "short", 5.6, 0.10, "2026-10-18T21:14:53", "2026-10-18T21:20:00"),
    ])
    assert round(st.get_authoritative_realized_pnl(), 4) == round(1.12 + 0.10, 4)


def test_recent_strategy_pnl_also_deduped():
    """策略级权威口径同样去重（capital_efficiency 依赖）。"""
    st = _make_storage()
    _ensure_trades_table(st._engine)
    _insert(st._engine, [
        ("d1", "XRP-USDT-SWAP", "grid", "short", 14.8, 0.338, "2026-10-16T19:42:22", "2999-01-01T00:00:00"),
        ("d2", "XRP-USDT-SWAP", "grid", "short", 94.8, 2.165, "2026-10-16T19:42:22", "2999-01-01T00:00:00"),
    ])
    result = st.get_recent_strategy_pnl_authoritative(hours=24 * 365 * 100)
    assert round(result["grid"], 4) == 2.165
