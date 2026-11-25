"""台账#172 改前红证：看板进程把「DB 回退快照」再插回 account_history，且极性相反。

实盘形状（11-24 与 11-25 各复现一次，docs/ops/_r79_account_align_probe.txt）：
主进程 ~15s 一笔写 margin_rate=0.0（真保证金率 used/equity），看板进程 300s 一笔
写 margin_rate=1.0（dashboard/engine.py:459 的 margin_ratio = (equity-margin)/equity，
即「未用比率」）。两行 timestamp 微秒级完全相同 ⇒ 看板那一行的来源就是刚读回来的
快照（:467 fallback），复制回去时既没去重也没换算，而 risk/global_risk.py:238 等
多个 `ORDER BY timestamp DESC LIMIT 1` 读点在同刻两行之间取哪条是不确定的。
"""
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from dashboard.engine import AccountSnapshot, DashboardEngine  # noqa: E402


class _FakeConn:
    """只记录 SQL 的假连接；existing_ts 用来模拟「这一刻主进程已写过」。"""

    def __init__(self, existing_ts=()):
        self.calls = []
        self._existing = set(existing_ts)

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), params))
        return _FakeCursor("select" in str(sql).lower(), self._existing, params)

    def commit(self):
        pass

    def close(self):
        pass

    def inserts(self):
        return [c for c in self.calls if c[0].strip().upper().startswith("INSERT")]


class _FakeCursor:
    def __init__(self, is_select, existing, params):
        self._is_select = is_select
        self._existing = existing
        self._params = params or ()

    def fetchone(self):
        if not self._is_select:
            return None
        ts = self._params[0] if self._params else None
        return (ts,) if ts in self._existing else None


def _engine(conn):
    eng = DashboardEngine.__new__(DashboardEngine)
    eng._last_snapshot_persist = 0.0
    eng._get_db = lambda: conn
    return eng


def _fresh_snapshot(ts):
    s = AccountSnapshot(timestamp=ts)
    s.total_equity = 29.4297
    s.available_balance = 22.1180
    s.used_margin = 7.3117
    s.unrealized_pnl = 0.0
    # 看板自己算的「未用比率」——极性正好与主进程相反（:459）
    s.margin_ratio = (s.total_equity - s.used_margin) / s.total_equity
    s.is_stale = False
    return s


def test_stale_fallback_snapshot_is_not_reinserted():
    """回退快照是从 account_history 读回来的，再写一次就是自我复制（#172 未修）。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    conn = _FakeConn()
    eng = _engine(conn)
    snap = _fresh_snapshot(ts)
    snap.is_stale = True  # 来自 _load_latest_snapshot_from_db（:2015）
    eng._maybe_persist_snapshot(snap)
    assert conn.inserts() == [], "看板把 DB 回退快照又插回了主进程账本表（#172 未修）"


def test_margin_rate_polarity_matches_main_process():
    """margin_rate 列必须是 used_margin/total_equity，与主进程同一把尺。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    conn = _FakeConn()
    eng = _engine(conn)
    eng._maybe_persist_snapshot(_fresh_snapshot(ts))
    assert len(conn.inserts()) == 1, "判据不可用：本轮根本没有写入发生"
    params = conn.inserts()[0][1]
    written = params[-1] if isinstance(params, tuple) else params.get("margin_rate")
    assert written == pytest.approx(7.3117 / 29.4297, abs=1e-6), (
        f"写出的 margin_rate={written} 是反极性未用比率（#172 未修）")


def test_existing_timestamp_is_not_duplicated():
    """同刻已有行就不再补一行，读侧 LIMIT 1 才不会随机翻面。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    conn = _FakeConn(existing_ts={ts})
    eng = _engine(conn)
    eng._maybe_persist_snapshot(_fresh_snapshot(ts))
    assert conn.inserts() == [], \
        f"同 timestamp {ts} 已存在仍重复 INSERT（#172 去重未修）"
