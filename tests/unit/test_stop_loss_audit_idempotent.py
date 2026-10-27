"""stop_loss_audit 幂等写入与 created_at 时区口径回归测试。

背景：
1. 原实现每次止损事件无条件 INSERT，同一逻辑止损被重复触发时产生重复行
   （实证：SOL/XRP 各 2 组 x2 重复）；已改为 INSERT ... WHERE NOT EXISTS 幂等。
2. created_at 表默认 CURRENT_TIMESTAMP 是 UTC，与 timestamp（本地 ISO）差 8h，
   导致按 created_at 的保留期/排序查询口径错乱；现显式写入本地时间对齐。
"""
import sqlite3
from datetime import datetime
from unittest.mock import Mock

from core.stop_loss_manager import StopLossEvent, StopLossManager


def _manager(tmp_path):
    cfg = {"sqlite": {"db_path": str(tmp_path / "sl_test.db")}}
    return StopLossManager(cfg, Mock(), Mock(), Mock(), Mock())


def _event(ts: datetime) -> StopLossEvent:
    return StopLossEvent(
        symbol="XRP-USDT-SWAP", strategy_name="trend", trigger_type="stop_loss",
        entry_price=1.6, trigger_price=1.58, exit_price=1.5886,
        quantity=13.8768, pnl=-0.4552, pnl_percent=-0.71,
        exit_reason="stop_loss", timestamp=ts,
        execution_latency_ms=12.0, slippage_pct=0.001,
    )


def _rows(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT symbol, pnl, timestamp, created_at FROM stop_loss_audit").fetchall()
    conn.close()
    return rows


def test_duplicate_event_written_once(tmp_path):
    """同一止损事件重复保存只落一行（幂等签名去重）。"""
    m = _manager(tmp_path)
    ev = _event(datetime(2026, 10, 19, 10, 30, 0))
    m._save_stop_loss_audit(ev)
    m._save_stop_loss_audit(ev)
    m._save_stop_loss_audit(ev)
    rows = _rows(m._db_path)
    assert len(rows) == 1
    assert rows[0][0] == "XRP-USDT-SWAP"


def test_created_at_aligned_with_local_timestamp(tmp_path):
    """created_at 与 timestamp 同为本地口径，不再差 8 小时。"""
    m = _manager(tmp_path)
    ts = datetime(2026, 10, 19, 10, 30, 0)  # 本地时间
    m._save_stop_loss_audit(_event(ts))
    rows = _rows(m._db_path)
    assert len(rows) == 1
    _, _, timestamp_str, created_at = rows[0]
    # created_at 写为 "YYYY-MM-DD HH:MM:SS" 本地格式，与 timestamp 同日同时
    assert created_at == ts.strftime("%Y-%m-%d %H:%M:%S")
    assert timestamp_str.startswith("2026-10-19T10:30")
    # 不再是 UTC（UTC 应为 02:30 / 前一天）
    assert "02:30" not in created_at


def test_distinct_events_all_kept(tmp_path):
    """不同签名的止损事件各自保留，幂等不误杀。"""
    m = _manager(tmp_path)
    e1 = _event(datetime(2026, 10, 19, 10, 30, 0))
    e2 = _event(datetime(2026, 10, 19, 11, 0, 0))
    e2.pnl = -0.99  # 不同 pnl → 不同签名
    m._save_stop_loss_audit(e1)
    m._save_stop_loss_audit(e2)
    assert len(_rows(m._db_path)) == 2
