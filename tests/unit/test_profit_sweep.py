"""现货利润落袋（ProfitSweepEngine）+ 账户间双向划转 单元测试。"""
import json
import sqlite3

from core.okx_client import OKXClient
from kernel.profit_sweep import ProfitSweepEngine


class _Okx:
    """最小 OKXClient 替身：记录划转调用。"""

    def __init__(self, available=1000.0, ok=True):
        self.available = available
        self.ok = ok
        self.calls = []

    def get_spot_balance(self, ccy):
        return {"currency": ccy, "available": self.available, "frozen": 0.0, "total": self.available}

    def transfer_to_funding(self, ccy, amount):
        self.calls.append((ccy, amount))
        return self.ok


def _db(tmp_path, rows):
    path = tmp_path / "trading.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE trade_records (symbol TEXT, strategy_name TEXT, status TEXT, pnl REAL)"
    )
    conn.executemany("INSERT INTO trade_records VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return str(path)


def _engine(tmp_path, db_path, okx, **overrides):
    cfg = {
        "enabled": True,
        "threshold_usdt": 1.0,
        "transfer_ratio": 0.5,
        "min_transfer_usdt": 0.5,
        "min_interval_seconds": 3600,
        "currency": "USDT",
        "loop_interval_seconds": 600,
    }
    cfg.update(overrides)
    return ProfitSweepEngine(
        {"sqlite": {"db_path": db_path}, "profit_sweep": cfg},
        okx,
        state_path=str(tmp_path / "sweep_state.json"),
    )


def test_realized_profit_counts_closed_spot_only(tmp_path):
    db = _db(tmp_path, [
        ("BTC-USDT", "spot_grid", "closed", 3.0),
        ("ETH-USDT", "spot_martingale", "closed", -1.0),
        ("BTC-USDT-SWAP", "grid", "closed", 99.0),   # 合约不计入
        ("XRP-USDT", "spot_grid", "open", 50.0),     # 未平仓不计入
        ("SUI-USDT", "trend", "closed", 77.0),       # 非现货策略不计入
    ])
    engine = _engine(tmp_path, db, _Okx())
    assert engine.realized_spot_profit() == 2.0


def test_baseline_captured_then_transfer_ratio(tmp_path):
    db = _db(tmp_path, [("BTC-USDT", "spot_grid", "closed", 2.0)])
    okx = _Okx()
    engine = _engine(tmp_path, db, okx)

    first = engine.sweep_once()
    assert first["action"] == "baseline"
    assert okx.calls == []  # 存量盈亏不落袋

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO trade_records VALUES ('ETH-USDT', 'spot_grid', 'closed', 3.5)")
    conn.commit()
    conn.close()

    second = engine.sweep_once()
    assert second["action"] == "transferred"
    assert second["pending"] == 3.5
    assert okx.calls == [("USDT", 1.75)]  # pending * 0.5
    saved = json.loads((tmp_path / "sweep_state.json").read_text(encoding="utf-8"))
    assert saved["swept_total"] == 1.75


def test_cooldown_blocks_second_transfer(tmp_path):
    db = _db(tmp_path, [("BTC-USDT", "spot_grid", "closed", 2.0)])
    okx = _Okx()
    engine = _engine(tmp_path, db, okx)
    engine.sweep_once()  # baseline

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO trade_records VALUES ('BTC-USDT', 'spot_grid', 'closed', 4.0)")
    conn.commit()
    conn.close()
    assert engine.sweep_once()["action"] == "transferred"

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO trade_records VALUES ('BTC-USDT', 'spot_grid', 'closed', 4.0)")
    conn.commit()
    conn.close()
    assert engine.sweep_once()["action"] == "cooldown"  # 冷却期内不再划转
    assert len(okx.calls) == 1


def test_below_min_and_available_cap(tmp_path):
    db = _db(tmp_path, [("BTC-USDT", "spot_grid", "closed", 0.0)])
    okx = _Okx(available=0.6)
    engine = _engine(tmp_path, db, okx)
    engine.sweep_once()

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO trade_records VALUES ('BTC-USDT', 'spot_grid', 'closed', 1.2)")
    conn.commit()
    conn.close()
    # pending=1.2 → 50% = 0.6，可用仅 0.6，恰好可划转
    assert engine.sweep_once()["transferred"] == 0.6

    okx2 = _Okx(available=0.2)
    engine2 = _engine(tmp_path / "second", db, okx2)
    engine2.sweep_once()
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO trade_records VALUES ('BTC-USDT', 'spot_grid', 'closed', 4.0)")
    conn.commit()
    conn.close()
    assert engine2.sweep_once()["action"] == "below_min"
    assert okx2.calls == []


def test_unsupported_and_disabled_clients(tmp_path):
    db = _db(tmp_path, [("BTC-USDT", "spot_grid", "closed", 0.0)])

    class _NoTransfer(_Okx):
        transfer_to_funding = None

    assert _engine(tmp_path, db, _NoTransfer()).sweep_once()["action"] == "unsupported"
    disabled = _engine(tmp_path / "d", db, _Okx(), enabled=False)
    assert disabled.sweep_once()["action"] == "skip"


def _client(captured, balance, code="0"):
    client = object.__new__(OKXClient)
    client.get_spot_balance = lambda ccy: {"available": balance}
    client.get_funding_balance = lambda ccy: {"available": balance}
    client._make_request = lambda method, path, body=None: captured.update(
        path=path, body=json.loads(body)
    ) or {"code": code}
    return client


def test_transfer_directions():
    captured = {}
    ok = _client(captured, balance=100.0).transfer_to_funding("USDT", 1.25)
    assert ok is True
    assert captured["path"] == "/api/v5/asset/transfer"
    assert captured["body"]["from"] == "18" and captured["body"]["to"] == "6"
    assert captured["body"]["amt"] == "1.25"

    captured.clear()
    assert _client(captured, balance=100.0).transfer_to_trading("USDT", 2.0) is True
    assert captured["body"]["from"] == "6" and captured["body"]["to"] == "18"


def test_transfer_caps_to_available_and_degrades_58350():
    captured = {}
    assert _client(captured, balance=0.5).transfer_to_funding("USDT", 3.0) is True
    assert captured["body"]["amt"] == "0.5"  # 超出可用部分被截断

    assert _client({}, balance=10.0, code="58350").transfer_to_funding("USDT", 1.0) is False
    assert _client({}, balance=0.0).transfer_to_funding("USDT", 1.0) is False
