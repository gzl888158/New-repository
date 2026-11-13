"""已实现利润落袋（ProfitSweepEngine）+ 账户间双向划转 单元测试。"""
import json
import sqlite3

from core.okx_client import OKXClient
from kernel.profit_sweep import (
    LEDGER_TABLE,
    ProfitSweepEngine,
    attach_profit_sweep,
    tighten_tradable_capital,
)


class _Okx:
    """最小 OKXClient 替身：记录划转调用；funding_delta 控制到账校验结果。"""

    def __init__(self, available=1000.0, ok=True, funding=10.0, funding_delta=None):
        self.available = available
        self.ok = ok
        self.calls = []
        self.funding = funding
        self.funding_delta = funding_delta  # None=不暴露资金账户查询；0.0=到账校验失败

    def get_spot_balance(self, ccy):
        return {"currency": ccy, "available": self.available, "frozen": 0.0, "total": self.available}

    def get_funding_balance(self, ccy):
        if self.funding_delta is None:
            raise AttributeError("funding account not queryable")
        return {"currency": ccy, "available": self.funding}

    def transfer_to_funding(self, ccy, amount):
        self.calls.append((ccy, amount))
        if self.funding_delta is not None and self.ok:
            self.funding += self.funding_delta
        return self.ok


def _db(tmp_path, rows, name="trading.db"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS trade_records (symbol TEXT, strategy_name TEXT, status TEXT, pnl REAL)"
    )
    conn.executemany("INSERT INTO trade_records VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return str(path)


def _engine(tmp_path, db_path, okx, scope="spot", **overrides):
    cfg = {
        "enabled": True,
        "scope": scope,
        "threshold_usdt": 1.0,
        "transfer_ratio": 0.5,
        "min_transfer_usdt": 0.5,
        "min_interval_seconds": 3600,
        "currency": "USDT",
        "loop_interval_seconds": 600,
    }
    cfg.update(overrides)
    storage = cfg.pop("storage", None)
    return ProfitSweepEngine(
        {"sqlite": {"db_path": db_path}, "profit_sweep": cfg},
        okx,
        state_path=str(tmp_path / "sweep_state.json"),
        sqlite_storage=storage,
    )


def _insert(db_path, row):
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO trade_records VALUES (?, ?, ?, ?)", row)
    conn.commit()
    conn.close()


def test_realized_profit_counts_closed_spot_only(tmp_path):
    db = _db(tmp_path, [
        ("BTC-USDT", "spot_grid", "closed", 3.0),
        ("ETH-USDT", "spot_martingale", "closed", -1.0),
        ("BTC-USDT-SWAP", "grid", "closed", 99.0),   # 合约不计入现货口径
        ("XRP-USDT", "spot_grid", "open", 50.0),     # 未平仓不计入
        ("SUI-USDT", "trend", "closed", 77.0),       # 非现货策略不计入
    ])
    engine = _engine(tmp_path, db, _Okx())
    assert engine.realized_profit() == 2.0


def test_scope_all_counts_every_closed_strategy(tmp_path):
    """默认口径：合约与非现货策略的已平仓 pnl 也计入（原口径实测命中 0 行，链路从未触发）。"""
    root = tmp_path / "all"
    db = _db(root, [
        ("BTC-USDT", "spot_grid", "closed", 3.0),
        ("BTC-USDT-SWAP", "grid", "closed", 99.0),
        ("XRP-USDT", "spot_grid", "open", 50.0),
    ])
    engine = _engine(root, db, _Okx(), scope="all", storage=_SumStorage(db))
    assert engine.scope == "all"
    assert engine.realized_profit() == 102.0


def test_scope_all_without_storage_is_fail_closed(tmp_path):
    """缺 sqlite_storage 时不能退回热表口径（会漏分片、凭空放大 pending）→ 本轮不动钱。"""
    root = tmp_path / "nostorage"
    db = _db(root, [("BTC-USDT-SWAP", "grid", "closed", 99.0)])
    engine = _engine(root, db, _Okx(), scope="all")
    assert engine.realized_profit() is None
    assert engine.sweep_once()["action"] == "skip"


class _SumStorage:
    """按权威口径（热表 closed+pnl 非空）汇总，模拟 SQLiteStorage.get_authoritative_realized_pnl。"""

    def __init__(self, db_path, value=None):
        self.db_path = db_path
        self.value = value
        self.calls = 0

    def get_authoritative_realized_pnl(self, since=None):
        self.calls += 1
        if self.value is not None:
            return self.value
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "SELECT COALESCE(SUM(pnl), 0) FROM trade_records "
                "WHERE status='closed' AND pnl IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()


def test_scope_all_prefers_authoritative_storage(tmp_path):
    db = _db(tmp_path, [("BTC-USDT-SWAP", "grid", "closed", 99.0)])
    storage = _SumStorage(db, value=-7.13)
    engine = ProfitSweepEngine(
        {"sqlite": {"db_path": db}, "profit_sweep": {"enabled": True}},
        _Okx(), sqlite_storage=storage,
        state_path=str(tmp_path / "sweep_state.json"),
    )
    assert engine.realized_profit() == -7.13
    assert storage.calls == 1


def test_zero_sentinel_from_storage_is_not_trusted(tmp_path):
    """get_authoritative_realized_pnl 失败时返回 0.0：与热表非零矛盾则本轮放弃判定，防止基准被写错。"""
    db = _db(tmp_path, [("BTC-USDT-SWAP", "grid", "closed", 5.5)])
    engine = ProfitSweepEngine(
        {"sqlite": {"db_path": db}, "profit_sweep": {"enabled": True}},
        _Okx(), sqlite_storage=_SumStorage(db, value=0.0),
        state_path=str(tmp_path / "sweep_state.json"),
    )
    assert engine.realized_profit() is None
    assert engine.sweep_once()["action"] == "skip"


def test_missing_db_returns_none_not_zero(tmp_path):
    engine = _engine(tmp_path, str(tmp_path / "nope.db"), _Okx())
    assert engine.realized_profit() is None
    assert engine.sweep_once()["action"] == "skip"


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


def test_scope_change_invalidates_stale_baseline(tmp_path):
    """换口径后旧 baseline 作废（旧文件里的 0.0 来自永远命中 0 行的过滤，留着会把本金当利润落袋）。"""
    root = tmp_path / "rescope"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 4.0)])
    assert _engine(root, db, _Okx()).sweep_once()["action"] == "baseline"

    swapped = _engine(root, db, _Okx(), scope="all", storage=_SumStorage(db))
    assert swapped._state["baseline_pnl"] is None
    assert swapped.sweep_once()["action"] == "baseline"
    assert swapped.sweep_once()["pending"] == 0.0

    saved = json.loads((root / "sweep_state.json").read_text(encoding="utf-8"))
    assert saved["scope"] == "all" and saved["baseline_pnl"] == 4.0


def _ledger_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            f"SELECT amount, pending, currency, scope, verified FROM {LEDGER_TABLE} ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_transfer_writes_durable_ledger_and_tightens_capital(tmp_path):
    db = _db(tmp_path, [("BTC-USDT", "spot_grid", "closed", 2.0)])
    okx = _Okx()
    engine = _engine(tmp_path, db, okx)
    config = engine._config
    config["trading"] = {"total_capital": 100.0}
    engine.sweep_once()  # baseline

    _insert(db, ("ETH-USDT", "spot_grid", "closed", 3.5))
    result = engine.sweep_once()
    assert result["action"] == "transferred" and result["transferred"] == 1.75
    assert okx.calls == [("USDT", 1.75)]
    assert _ledger_rows(db) == [(1.75, 3.5, "USDT", "spot", 1)]
    assert engine.banked_total() == 1.75
    assert config["trading"]["total_capital"] == 98.25  # 出账利润不再算作可投本金


def test_ledger_survives_state_json_loss(tmp_path):
    """状态文件丢失也不能把已划走的利润再划一次：pending 按账本与 JSON 的较大值扣减。"""
    root = tmp_path / "durable"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 2.0)])
    engine = _engine(root, db, _Okx())
    assert engine.sweep_once()["action"] == "baseline"
    _insert(db, ("ETH-USDT", "spot_grid", "closed", 4.0))
    assert engine.sweep_once()["transferred"] == 2.0
    assert engine.banked_total() == 2.0

    orphan = _engine(root / "orphan", db, _Okx(), threshold_usdt=100.0)
    orphan._state["baseline_pnl"] = 2.0  # 基准尚在，仅 swept_total 归零
    assert orphan._resolve_banked() == 2.0
    result = orphan.sweep_once()
    assert result["action"] == "skip"
    assert result["pending"] == 2.0  # 6.0 - 2.0(基准) - 2.0(账本) ；若只信 JSON 会虚报 4.0


def test_ledger_json_drift_uses_larger_record(tmp_path):
    db = _db(tmp_path, [("BTC-USDT", "spot_grid", "closed", 0.0)])
    engine = _engine(tmp_path, db, _Okx())
    engine._state["swept_total"] = 5.0  # JSON 比账本多（账本写入曾失败）
    assert engine.banked_total() is None
    assert engine._resolve_banked() == 5.0

    conn = sqlite3.connect(db)
    conn.execute(
        f"CREATE TABLE {LEDGER_TABLE} (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, amount REAL, "
        "pending REAL, currency TEXT, scope TEXT, verified INTEGER DEFAULT 1, note TEXT)"
    )
    conn.execute(f"INSERT INTO {LEDGER_TABLE} (ts, amount, currency, scope, verified) "
                 "VALUES ('2026-11-13T00:00:00', 8.0, 'USDT', 'all', 1)")
    conn.commit()
    conn.close()
    assert engine.banked_total() == 8.0
    assert engine._resolve_banked() == 8.0  # 账本比 JSON 多 → 仍以已出账金额为准


def test_funding_arrival_verified(tmp_path):
    root = tmp_path / "arrived"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 0.0)])
    okx = _Okx(funding=10.0, funding_delta=1.0)
    engine = _engine(root, db, okx)
    engine.sweep_once()  # baseline = 0.0
    _insert(db, ("BTC-USDT", "spot_grid", "closed", 2.0))

    assert engine.sweep_once()["verified"] is True
    assert okx.calls == [("USDT", 1.0)]
    assert _ledger_rows(db) == [(1.0, 2.0, "USDT", "spot", 1)]
    assert engine.unverified_total() == 0.0


def test_funding_arrival_missing_is_recorded_but_flagged(tmp_path):
    root = tmp_path / "missing"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 0.0)])
    okx = _Okx(funding=10.0, funding_delta=0.0)  # 接口成功但资金账户没动
    engine = _engine(root, db, okx)
    engine.sweep_once()
    _insert(db, ("BTC-USDT", "spot_grid", "closed", 2.0))

    result = engine.sweep_once()
    assert result["action"] == "transferred" and result["verified"] is False
    assert _ledger_rows(db)[0][4] == 0        # 已出账但未到账：记账但不算验证通过
    assert engine.unverified_total() == 1.0
    assert engine.status()["banked_total"] == 1.0


def test_funding_arrival_unjudgeable_is_none(tmp_path):
    root = tmp_path / "unknown"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 0.0)])
    engine = _engine(root, db, _Okx())  # 替身不暴露资金账户查询
    engine.sweep_once()
    _insert(db, ("BTC-USDT", "spot_grid", "closed", 2.0))
    assert engine.sweep_once()["verified"] is None
    assert _ledger_rows(db)[0][4] == 1  # 无法判定不降级为未验证


def test_verify_funding_disabled_skips_balance_read(tmp_path):
    root = tmp_path / "noverify"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 0.0)])
    okx = _Okx(funding=10.0, funding_delta=0.0)
    engine = _engine(root, db, okx, verify_funding=False)
    engine.sweep_once()
    _insert(db, ("BTC-USDT", "spot_grid", "closed", 2.0))
    assert engine.sweep_once()["verified"] is None
    assert okx.funding == 10.0


def test_tighten_tradable_capital_guards():
    assert tighten_tradable_capital({"trading": {"total_capital": 10.0}}, 2.5) is True
    cfg = {"trading": {"total_capital": 10.0}}
    assert tighten_tradable_capital(cfg, 0.0) is False and cfg["trading"]["total_capital"] == 10.0
    assert tighten_tradable_capital(cfg, 11.0) is False and cfg["trading"]["total_capital"] == 10.0
    assert tighten_tradable_capital({}, 1.0) is False
    assert tighten_tradable_capital({"trading": {}}, 1.0) is False


def test_attach_profit_sweep_injects_storage(tmp_path):
    class _Scheduler:
        def __init__(self):
            self.config = {"sqlite": {"db_path": str(tmp_path / "trading.db")},
                           "profit_sweep": {"enabled": False}}
            self.okx_client = _Okx()
            self.sqlite_storage = object()

    scheduler = _Scheduler()
    loop_coro = attach_profit_sweep(scheduler)
    loop_coro.close()  # 后台协程只登记不调度，显式关闭避免 RuntimeWarning
    assert scheduler.profit_sweep._storage is scheduler.sqlite_storage
    assert scheduler.profit_sweep.sweep_once()["action"] == "skip"


def test_status_snapshot_reports_whole_chain(tmp_path):
    root = tmp_path / "status"
    db = _db(root, [("BTC-USDT", "spot_grid", "closed", 4.0)])
    engine = _engine(root, db, _Okx())
    engine.sweep_once()  # baseline = 4.0
    _insert(db, ("ETH-USDT", "spot_grid", "closed", 3.0))
    engine.sweep_once()  # pending 3.0 → 落袋 1.5

    status = engine.status()
    assert status["scope"] == "spot"
    assert status["realized_profit"] == 7.0
    assert status["baseline_pnl"] == 4.0
    assert status["banked_ledger"] == status["banked_state"] == status["banked_total"] == 1.5
    assert status["pending"] == 1.5
    assert status["unverified_total"] == 0.0
    assert status["transfers"] == 1
    assert status["last_transfer_ts"] > 0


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
