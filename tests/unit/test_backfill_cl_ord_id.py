"""#82 回填工具的单测：全用临时库 + 假 REST，绝不碰 data/orders.db 与交易所。"""
import importlib.util
import sqlite3
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "backfill_cl_ord_id", _ROOT / "scripts" / "ops" / "backfill_cl_ord_id.py")
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)


def _db(tmp_path):
    path = tmp_path / "orders.db"
    con = sqlite3.connect(str(path))
    con.execute("""CREATE TABLE orders (
        trace_id TEXT PRIMARY KEY, exchange_order_id TEXT, cl_ord_id TEXT, algo_id TEXT,
        symbol TEXT NOT NULL, side TEXT, pos_side TEXT, order_type TEXT, price REAL,
        quantity REAL, filled_quantity REAL DEFAULT 0, status TEXT NOT NULL, strategy TEXT,
        create_time REAL, update_time REAL, raw_json TEXT)""")
    now = time.time()
    con.executemany(
        "INSERT INTO orders (trace_id, exchange_order_id, cl_ord_id, symbol, status,"
        " create_time, price, quantity) VALUES (?,?,?,?,?,?,?,?)",
        [
            ("t_filled", "1001", None, "ETH-USDT-SWAP", "filled", now - 3600, 3000.0, 1.0),
            ("t_cancel", "1002", "", "ETH-USDT-SWAP", "cancelled", now - 7200, 3000.0, 1.0),
            ("t_done", "1003", "okxqtexistETH1", "ETH-USDT-SWAP", "filled", now - 3600, 1.0, 1.0),
            ("t_reject", "", None, "ETH-USDT-SWAP", "rejected", now - 3600, 1.0, 1.0),
            ("t_ancient", "1004", None, "BTC-USDT-SWAP", "filled", now - 40 * 86400, 1.0, 1.0),
        ],
    )
    con.commit()
    con.close()
    return path


def _read(path, trace_id):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT * FROM orders WHERE trace_id=?", (trace_id,)).fetchone())
    finally:
        con.close()


class _FakeApi:
    def __init__(self, pages):
        self.pages = list(pages)
        self.paths = []

    def get(self, path, timeout=20.0):
        self.paths.append(path)
        return self.pages.pop(0) if self.pages else []


def test_fetch_missing_only_takes_accepted_rows_without_client_id(tmp_path):
    con = sqlite3.connect(str(_db(tmp_path)))
    con.row_factory = sqlite3.Row
    try:
        rows = bf.fetch_missing(con, time.time() - 7 * 86400)
    finally:
        con.close()
    assert [r["trace_id"] for r in rows] == ["t_cancel", "t_filled"], \
        "已有 cl_ord_id / 未受理 / 超窗口的行都不该进候选"


def test_pull_client_ids_pages_back_and_drops_empty_ids():
    page1 = [{"ordId": str(1000 + i), "clOrdId": f"clid{i}", "cTime": str(1760000100000 - i)}
             for i in range(bf.PAGE_LIMIT)]
    page1[-1] = {"ordId": "manual", "clOrdId": "", "cTime": page1[-1]["cTime"]}
    page2 = [{"ordId": "1001", "clOrdId": "clidTail", "cTime": "1760000000000"}]
    api = _FakeApi([page1, page2])
    ids, pages = bf.pull_client_ids(api, "ETH-USDT-SWAP", 1, 2, 5, 0.0)
    assert pages == 2
    assert "manual" not in ids, "交易所没有 clOrdId 的行不得进入映射"
    assert ids["1001"] == "clidTail"
    assert f"&after={1760000100000 - (bf.PAGE_LIMIT - 1)}" in api.paths[1], \
        "翻页必须向更早时间游标前进"


def test_paging_cursor_uses_c_time_not_ts():
    """orders-history 回执没有 ts 字段；按 ts 取游标会退化成只拉一页（首跑实测 852/1167 漏配）。"""
    page1 = [{"ordId": str(i), "clOrdId": f"c{i}", "cTime": str(1760000100000 - i)}
             for i in range(bf.PAGE_LIMIT)]
    page2 = [{"ordId": "tail", "clOrdId": "cTail", "cTime": "1760000000000"}]
    api = _FakeApi([page1, page2])
    ids, _ = bf.pull_client_ids(api, "BTC-USDT-SWAP", 1, 2, 5, 0.0)
    assert len(api.paths) == 2 and ids["tail"] == "cTail"
    assert bf._order_ms({"fillTime": "5"}) == 5 and bf._order_ms({}) == 0


def test_build_plan_counts_matchable_and_unmatched(tmp_path):
    con = sqlite3.connect(str(_db(tmp_path)))
    con.row_factory = sqlite3.Row
    try:
        rows = bf.fetch_missing(con, time.time() - 7 * 86400)
    finally:
        con.close()
    api = _FakeApi([[{"ordId": "1001", "clOrdId": "okxqtgridETHA", "ts": "1760000000000"}]])
    matches, stats = bf.build_plan(rows, api, 3, 5, 0.0)
    assert stats["candidates"] == 2 and stats["matchable"] == 1 and stats["unmatched"] == 1
    assert [(m["trace_id"], m["cl_ord_id"]) for m in matches] == [("t_filled", "okxqtgridETHA")]


def test_apply_matches_never_overwrites_existing_value(tmp_path):
    path = _db(tmp_path)
    changed = bf.apply_matches(path, [
        {"trace_id": "t_filled", "cl_ord_id": "okxqtgridETHA"},
        {"trace_id": "t_cancel", "cl_ord_id": "okxqtgridETHB"},
        {"trace_id": "t_done", "cl_ord_id": "hacker"},
    ])
    assert changed == 2
    assert _read(path, "t_filled")["cl_ord_id"] == "okxqtgridETHA"
    assert _read(path, "t_cancel")["cl_ord_id"] == "okxqtgridETHB"
    keep = _read(path, "t_done")
    assert keep["cl_ord_id"] == "okxqtexistETH1", "已有 cl_ord_id 的行必须原样保留"
    assert (keep["status"], keep["price"], keep["quantity"]) == ("filled", 1.0, 1.0), \
        "回填只允许动 cl_ord_id 一列"


def test_main_defaults_to_dry_run(tmp_path, monkeypatch, capsys):
    path = _db(tmp_path)
    applied = []
    monkeypatch.setattr(bf, "apply_matches",
                        lambda db, matches: applied.append(db) or 0)
    monkeypatch.setattr(bf, "backup_db", lambda db: tmp_path / "backup.db")
    api = _FakeApi([[{"ordId": "1001", "clOrdId": "okxqtgridETHA", "ts": "1760000000000"}]])
    monkeypatch.setattr(bf, "Okx", lambda st: api)
    monkeypatch.setattr(bf, "_load_settings", lambda: {})

    assert bf.main(["--days", "7", "--db", str(path), "--sleep", "0"]) == 0
    out = capsys.readouterr().out
    assert "可回填=1" in out and "dry-run" in out
    assert applied == [], "不带 --apply 绝不能写库"
    assert _read(path, "t_filled")["cl_ord_id"] is None

    assert bf.main(["--days", "7", "--db", str(path), "--sleep", "0", "--apply"]) == 0
    assert applied == [str(path)]


def test_rest_failure_exits_2(tmp_path, monkeypatch, capsys):
    path = _db(tmp_path)

    class _Boom:
        def get(self, path_, timeout=20.0):
            raise RuntimeError("proxy unreachable")

    monkeypatch.setattr(bf, "Okx", lambda st: _Boom())
    monkeypatch.setattr(bf, "_load_settings", lambda: {})
    assert bf.main(["--days", "7", "--db", str(path), "--sleep", "0"]) == 2
    assert "交易所查询失败" in capsys.readouterr().out
