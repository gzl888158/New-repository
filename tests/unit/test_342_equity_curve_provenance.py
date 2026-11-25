"""台账#342 改前红证：断连期 equity_curve 伪造 available_balance 且无来源列。

实盘形状（2026-11-25 断连窗，docs/ops/_r79_account_align_probe.txt）：
交易所最后一次真读 totalEq=29.4297 / availBal=22.1180，而 data/trade_journal.py:1233-1238
的回退分支此后每 ~60s 仍追加一行 available_balance == total_equity == 29.3925——
与真值差 7.31 USDT，且表里没有任何列能说明「这一行是测得的还是推导的」。
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from data.trade_journal import TradeJournal  # noqa: E402


def _journal(okx_client):
    storage = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = []
    storage.get_connection.return_value = conn
    storage.get_all_open_records.return_value = []
    storage.get_latest_open_record.return_value = None
    config = {"trading": {
        "total_capital": 30.0, "trading_capital_ratio": 0.95,
        "grid_allocation": 1.0, "trend_allocation": 0.0, "min_hold_minutes": 0,
    }}
    journal = TradeJournal(config, storage, MagicMock(), okx_client=okx_client)
    return journal, conn


def _equity_rows(conn):
    """从 mock 连接里摘出写入 equity_curve 的参数行（含 SQL 文本，供来源列断言）。"""
    rows = []
    for call in conn.execute.call_args_list:
        if len(call.args) < 2:
            continue
        sql, params = call.args[0], call.args[1]
        if "equity_curve" in str(sql) and isinstance(params, dict):
            rows.append((str(sql), params))
    return rows


def _live_account(total_eq="29.4297", avail="22.1180", frozen="7.31"):
    client = MagicMock()
    client.get_account_info.return_value = {
        "totalEq": total_eq,
        "details": [{"ccy": "USDT", "availBal": avail, "frozenBal": frozen}],
    }
    client.get_positions.return_value = []
    return client


@pytest.mark.asyncio
async def test_exchange_read_is_tagged_as_measured():
    """真读到交易所的周末点必须自证来源，不能与推导值同形。"""
    client = _live_account()
    journal, conn = _journal(client)
    await journal._update_equity_curve()
    rows = _equity_rows(conn)
    assert rows, "equity_curve 写入未发生（判据不可用）"
    sql, params = rows[-1]
    assert "data_source" in sql, "落盘 SQL 不带来源列（#342 未修）"
    assert params.get("data_source") == "exchange"


@pytest.mark.asyncio
async def test_fallback_carries_last_known_avail_not_a_derivation():
    """断连回退：可用余额必须沿用最后一次真读值，并标记来源。"""
    client = _live_account()
    journal, conn = _journal(client)
    await journal._update_equity_curve()
    # 断连：账户查询不再返回数据，且绕过 5s 缓存
    client.get_account_info.return_value = None
    setattr(journal, "_okx_equity_cache_ts", 0)
    journal._current_equity = 29.3925
    await journal._update_equity_curve()
    sql, params = _equity_rows(conn)[-1]
    assert params["available_balance"] == pytest.approx(22.1180), (
        f"回退行把可用余额推导成了 {params['available_balance']}"
        "（与最后真读 22.1180 差 7.31，#342 未修）")
    assert params.get("data_source", "exchange") != "exchange", \
        "回退行仍自称交易所数据（#342 未修）"


def test_schema_adds_data_source_column():
    """旧库升级必须补 data_source 列（幂等 ALTER）。"""
    journal, conn = _journal(MagicMock())
    conn.execute.reset_mock()
    journal._initialize_tables()
    alters = [str(c.args[0]) for c in conn.execute.call_args_list
              if "ALTER TABLE equity_curve" in str(c.args[0])]
    assert any("data_source" in a for a in alters), \
        "equity_curve 无 data_source 迁移，历史行永远无法区分来源（#342 未修）"
