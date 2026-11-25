"""#75：两个 ops 工具的覆盖——WAL 备份回归（#74）与漂移探测的 fail-closed 口径（#73）。

全用临时目录 + 假 REST：不碰 data/、不碰交易所、不下单不撤单。
"""
import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "scripts" / "ops" / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bs = _load("backup_state", "backup_state.py")
dc = _load("exchange_drift_check", "exchange_drift_check.py")


# --------------------------------------------------------------------------
# A) backup_state：#74 的根因是「WAL 里未 checkpoint 的帧被整份复制丢掉」
# --------------------------------------------------------------------------
def _wal_db(tmp_path, n_committed=10, n_in_wal=5, checkpoint=True):
    """建一个 WAL 库：前 n_committed 行已 checkpoint 进主库，后 n_in_wal 行只在 -wal 里。"""
    path = tmp_path / "trading.db"
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (x INTEGER)")
    con.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(n_committed)])
    con.commit()
    if checkpoint:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.executemany("INSERT INTO t VALUES (?)",
                    [(i,) for i in range(n_committed, n_committed + n_in_wal)])
    con.commit()
    return path, con


def test_online_backup_keeps_wal_rows_while_plain_copy_loses_them(tmp_path, monkeypatch):
    src, writer = _wal_db(tmp_path)
    total = 15
    try:
        assert bs._table_counts(src)["t"] == total          # 读侧穿透 WAL 才看得见
        import shutil
        naive = tmp_path / "naive.db"
        shutil.copy2(src, naive)
        assert bs._table_counts(naive).get("t", 0) < total, "复制法若已能取全，本回归前提已变，须重写"

        monkeypatch.setattr(bs, "DATA", tmp_path)
        monkeypatch.setattr(bs, "DEFAULT_DBS", ("trading.db",))
        dest = tmp_path / "bk"
        assert bs.run("unit", dest=str(dest), only_db=True) == 0
        assert bs._table_counts(dest / "trading.db")["t"] == total
    finally:
        writer.close()


def test_copy_based_backup_loses_everything_before_the_first_checkpoint(tmp_path):
    """库里连建表语句都还在 -wal 时，整份复制出来的备份是空库：#74 的极端形态。"""
    src, writer = _wal_db(tmp_path, n_committed=0, checkpoint=False)
    try:
        import shutil
        naive = tmp_path / "naive.db"
        shutil.copy2(src, naive)
        assert bs._table_counts(naive) == {}
        assert bs._table_counts(src) == {"t": 5}
    finally:
        writer.close()


def test_row_count_mismatch_is_a_failed_verification(tmp_path, monkeypatch):
    src, writer = _wal_db(tmp_path, n_in_wal=0)
    calls = {"n": 0}
    real = bs._table_counts

    def fake(path):
        calls["n"] += 1
        counts = real(path)
        return counts if calls["n"] == 1 else {"t": counts["t"] - 1}

    monkeypatch.setattr(bs, "DATA", tmp_path)
    monkeypatch.setattr(bs, "DEFAULT_DBS", ("trading.db",))
    monkeypatch.setattr(bs, "_table_counts", fake)
    try:
        rc = bs.run("unit", dest=str(tmp_path / "bk"), only_db=True)
        assert rc == 1
        manifest = json.loads((tmp_path / "bk" / "manifest.json").read_text(encoding="utf-8"))
        assert any("row counts differ" in p for p in manifest["problems"])
    finally:
        writer.close()


def test_integrity_check_failure_is_a_failed_verification(tmp_path, monkeypatch):
    src, writer = _wal_db(tmp_path, n_in_wal=0)
    monkeypatch.setattr(bs, "DATA", tmp_path)
    monkeypatch.setattr(bs, "DEFAULT_DBS", ("trading.db",))
    monkeypatch.setattr(bs, "_integrity", lambda p: "*** in database")
    try:
        assert bs.run("unit", dest=str(tmp_path / "bk"), only_db=True) == 1
    finally:
        writer.close()


def test_history_json_is_verified_line_by_line(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "DATA", tmp_path)
    monkeypatch.setattr(bs, "DEFAULT_DBS", ())
    (tmp_path / "ledger.history.json").write_text(
        '{"a":1}\n{"a":2}\n', encoding="utf-8")
    assert bs.run("unit", dest=str(tmp_path / "bk"), only_db=False) == 0
    manifest = json.loads((tmp_path / "bk" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["json"]["ledger.history.json"]["form"] == "jsonl"

    (tmp_path / "ledger.history.json").write_text('{"a":1}\n{"a":2\n', encoding="utf-8")
    assert bs.run("unit", dest=str(tmp_path / "bk2"), only_db=False) == 1


def test_oversized_append_file_is_skipped_not_copied(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "DATA", tmp_path)
    monkeypatch.setattr(bs, "DEFAULT_DBS", ())
    monkeypatch.setattr(bs, "MAX_JSON_BYTES", 16)
    (tmp_path / "big.json").write_text("x" * 64, encoding="utf-8")
    assert bs.run("unit", dest=str(tmp_path / "bk"), only_db=False) == 0
    manifest = json.loads((tmp_path / "bk" / "manifest.json").read_text(encoding="utf-8"))
    assert "skipped_large" in manifest["json"]["big.json"]
    assert not (tmp_path / "bk" / "big.json").exists()


def test_dry_run_touches_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "DATA", tmp_path)
    dest = tmp_path / "never"
    assert bs.run("unit", dest=str(dest), dry_run=True) == 0
    assert not dest.exists()


def test_missing_source_db_is_reported(tmp_path, monkeypatch):
    """注意：docstring 宣称「源不可用 → 2」，实现走的是 problems → 1。"""
    monkeypatch.setattr(bs, "DATA", tmp_path)
    monkeypatch.setattr(bs, "DEFAULT_DBS", ("absent.db",))
    assert bs.run("unit", dest=str(tmp_path / "bk"), only_db=True) == 1
    manifest = json.loads((tmp_path / "bk" / "manifest.json").read_text(encoding="utf-8"))
    assert any("missing source" in p for p in manifest["problems"])


# --------------------------------------------------------------------------
# B) exchange_drift_check：纯函数口径
# --------------------------------------------------------------------------
def test_env_placeholder_expansion(monkeypatch):
    monkeypatch.setenv("DRIFT_TEST_KEY", "abc123")
    monkeypatch.delenv("DRIFT_TEST_MISSING", raising=False)
    assert dc._resolve_env("${DRIFT_TEST_KEY}") == "abc123"
    assert dc._resolve_env("${DRIFT_TEST_MISSING}") == ""
    assert dc._resolve_env("plain") == "plain"
    assert dc._resolve_env(None) is None


def test_load_settings_never_treats_a_placeholder_as_a_credential(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "okx:\n"
        "  base_url: https://www.okx.com\n"
        "  is_testnet: false\n"
        "  proxy: ${DRIFT_TEST_PROXY}\n"
        "  api_key: ${DRIFT_TEST_API}\n"
        "  secret_key: ${DRIFT_TEST_SECRET}\n"
        "  passphrase: ${DRIFT_TEST_PASS}\n"
        "execution:\n"
        "  idempotency_prefix: okxqt\n",
        encoding="utf-8")
    monkeypatch.setattr(dc, "ROOT", tmp_path)
    monkeypatch.setenv("DRIFT_TEST_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("DRIFT_TEST_API", "apikey-from-env")
    monkeypatch.setenv("OKX_SECRET_KEY", "secret-from-env")
    monkeypatch.setenv("OKX_PASSPHRASE", "pass-from-env")
    st = dc._load_settings()
    assert st["proxy"] == "http://127.0.0.1:7897"
    assert st["api_key"] == "apikey-from-env"
    assert st["secret"] == "secret-from-env"
    assert st["passphrase"] == "pass-from-env"
    assert st["is_testnet"] is False
    assert st["clord_prefix"] == "okxqt"
    assert not any(str(v).startswith("${") for v in st.values()), "占位符未展开就当成凭证用了"


def test_ownership_prefix_semantics():
    assert dc._own("okxqtriskMMTSWA1794907244578redu", "okxqt") is True
    assert dc._own("", "okxqt") is False
    assert dc._own(None, "okxqt") is False
    assert dc._own("OKXQTupperETH1", "okxqt") is False
    assert dc._own("aztec3456789", "okxqt") is False


def test_to_ms_handles_three_local_encodings():
    from datetime import datetime
    sec = 1794907242
    assert dc._to_ms(sec) == sec * 1000                      # epoch 秒
    assert dc._to_ms(sec + 0.5) == sec * 1000 + 500          # epoch 秒（带小数）
    assert dc._to_ms(sec * 1000) == sec * 1000               # epoch 毫秒
    assert dc._to_ms(float(sec * 1000)) == sec * 1000        # epoch 毫秒（float 列）
    iso = "2026-11-17T17:20:42.330703"
    assert dc._to_ms(iso) == int(datetime.fromisoformat(iso).timestamp() * 1000)
    assert dc._to_ms("not-a-time") is None
    assert dc._to_ms(None) is None


# --------------------------------------------------------------------------
# C) exchange_drift_check：不可达/查询失败必须比「一切正常」更响
# --------------------------------------------------------------------------
class FakeOkx:
    """按 path 前缀应答；None 值表示该查询失败。"""

    def __init__(self, st, payloads, fail=()):
        self.st = st
        self.payloads = payloads
        self.fail = fail
        self.proxies = None

    def public_time_ms(self, use_proxy=True, timeout=10):
        if "time" in self.fail:
            raise OSError("proxy refused")
        now = time.time()
        return int(now * 1000), now, now + 0.02, 200

    def get(self, path, auth=True, timeout=20.0):
        if path in self.fail:
            raise RuntimeError(f"OKX {path} -> code=50111 msg=invalid key")
        # 最长前缀优先：/account/positions 与 /account/positions-history 是两条不同查询
        for key in sorted(self.payloads, key=len, reverse=True):
            if path.startswith(key):
                return {"code": "0", "data": self.payloads[key]}
        raise AssertionError(f"未预置的查询: {path}")


def _st():
    return {"base_url": "https://www.okx.com", "proxy": "", "is_testnet": True,
            "api_key": "k", "secret": "s", "passphrase": "p", "clord_prefix": "okxqt"}


@pytest.fixture
def drift_env(monkeypatch):
    now_ms = int(time.time() * 1000)
    monkeypatch.setattr(dc, "_load_settings", _st)
    monkeypatch.setattr(dc, "_local_baseline",
                        lambda: {"since_ms": now_ms - 60_000, "equity": 100.0,
                                 "sources": ["unit-test"]})
    return now_ms


_BALANCE = [{"totalEq": "100.0", "isoEq": "0", "upl": "0",
             "details": [{"ccy": "USDT", "availBal": "90", "cashBal": "100",
                          "frozenBal": "10", "ordFrozen": "10", "imr": "1"}]}]


def _payloads(pending, bills, hist):
    return {"/api/v5/account/balance": _BALANCE,
            "/api/v5/account/positions": [],
            "/api/v5/trade/orders-pending": pending,
            "/api/v5/account/bills": bills,
            "/api/v5/account/positions-history": hist}


def _pending(inst, clord):
    return {"instId": inst, "ordId": "1", "side": "buy", "ordType": "post_only",
            "sz": "1", "px": "1.0", "lever": "", "tdMode": "cash", "state": "live",
            "clOrdId": clord, "cTime": "1794907242000"}


def test_proxy_down_report_carries_no_reassuring_empty_fields(monkeypatch, drift_env):
    st = _st()
    st["proxy"] = "http://127.0.0.1:1"
    monkeypatch.setattr(dc, "_load_settings", lambda: st)

    def _closed(addr, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(dc.socket, "create_connection", _closed)
    monkeypatch.setattr(dc, "Okx", lambda s: FakeOkx(s, {}, fail=("time",)))
    r = dc.check()
    assert r["proxy_reachable"] is False
    assert {"PROXY_DOWN", "PROXY_PORT_CLOSED"} <= set(r["flags"])
    for key in ("positions", "pending_orders", "equity", "fills_since_baseline"):
        assert key not in r, f"{key} 缺席时不得凭空生成——空表会被读成安全"
    monkeypatch.setattr(sys, "argv", ["exchange_drift_check.py"])
    assert dc.main() == 2


def test_authed_query_failure_raises_instead_of_returning_partial_green(monkeypatch, drift_env):
    monkeypatch.setattr(dc, "Okx",
                        lambda st: FakeOkx(st, _payloads([], [], []),
                                           fail=("/api/v5/account/balance",)))
    with pytest.raises(RuntimeError, match="50111"):
        dc.check()

    monkeypatch.setattr(sys, "argv", ["exchange_drift_check.py"])
    assert dc.main() == 2


def test_external_orders_and_fills_are_flagged_and_attributed(monkeypatch, drift_env):
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    payloads = _payloads(
        [_pending("SUI-USDT", ""), _pending("SUI-USDT", "okxqtgridSUI1")],
        [{"ts": str(drift_env + 1000), "instId": "SUI-USDT", "pnl": "-0.3",
          "fee": "-0.01", "clOrdId": ""}],
        [{"uTime": str(drift_env + 2000), "instId": "SUI-USDT", "realizedPnl": "1.5",
          "pnl": "0", "clOrdId": "okxqtprofSUI1"}])
    payloads["/api/v5/market/ticker"] = [{"last": "0.8"}]
    monkeypatch.setattr(dc, "Okx", lambda st: FakeOkx(st, payloads))
    r = dc.check()
    flags = set(r["flags"])
    assert "EXTERNAL_PENDING_ORDER" in flags
    assert "EXTERNAL_FILLS_WHILE_STOPPED" in flags
    own = [o["own"] for o in r["pending_orders"]]
    assert own == [False, True]
    assert r["fills_since_baseline"]["external"] == 1
    assert r["net_realized_since_baseline"] == 1.5
    assert r["closed_positions_since_baseline"][0]["attributed"] == "本系统"
    # 交易所 100.0 −（基线 100.0 + 净已实现 1.5）＝ −1.5 → 残差超阈值
    assert "EQUITY_RESIDUAL" in flags
    text = dc._text(r)
    assert "代理可达" in text and "本系统" in text and "外部" in text


def test_clean_account_exits_zero(monkeypatch, drift_env):
    payloads = _payloads([_pending("SUI-USDT", "okxqtgridSUI1")], [], [])
    payloads["/api/v5/market/ticker"] = [{"last": "1.0"}]
    monkeypatch.setattr(dc, "Okx", lambda st: FakeOkx(st, payloads))
    r = dc.check()
    assert r["flags"] == []
    assert r["equity_bridge"]["unexplained_residual"] == 0.0
    import sys
    monkeypatch.setattr(sys, "argv", ["exchange_drift_check.py"])
    assert dc.main() == 0


# ── 台账#338（第 78 轮自捕）：本文件的 check() 用例就是事故现场 ──────────────
# FakeOkx.public_time_ms 的往返中点比交易所快 ≈10ms，所以第 78 轮之前的每一轮
# `dc.check()` 都会走 `record_exchange_skew(...)`（不带 path）→ 默认路径解析到
# **仓库绝对 data/** → 单测在实盘目录里造出 `clock_skew_status.json`。
# 物证（改前实测）：pid 83840 / recorded_at 2026-11-25T08:38:19 / skew_ms=10，
# conftest 守护同一会话报 `clock_skew_status.json<-created_not_removed`。
# 「只读探测工具」的副作用写进实盘目录，且**没有任何一条断言会因此变红**——
# 这正是 台账#211/#301/#304 一族的复发形态：路径不可注入 ⇒ 测试会话写实盘。
def test_338_check_reaches_the_persist_call_but_refuses_the_live_data_dir(monkeypatch, drift_env):
    """「没写实盘」必须有分母——所以本用例自己拥有那份盘态，而不是假定它不存在。

    第 80 轮回归实测（`docs/ops/_regression_20261125_142218.txt`）撞红的那条前置
    `assert not os.path.exists(live)` 读的是环境态：`data/clock_skew_status.json` 从 r78 起
    有了合法写入者（运维在测试会话之外跑 `exchange_drift_check.py` 就会留下读数，
    11-25 14:08:03 实测 pid 84412 / skew_ms 11730）。按第 77 轮立的规矩
    「判读环境态的测试必须自己拥有该态或还原它」，改成**前后对比**：
    字节内容与 mtime_ns 都必须一动不动，无论进来时它在不在。
    """
    import os
    import sys

    payloads = _payloads([_pending("SUI-USDT", "okxqtgridSUI1")], [], [])
    payloads["/api/v5/market/ticker"] = [{"last": "1.0"}]
    monkeypatch.setattr(dc, "Okx", lambda st: FakeOkx(st, payloads))
    live = os.path.join(dc.ROOT, "data", "clock_skew_status.json")

    def _state():
        if not os.path.exists(live):
            return (None, None)
        with open(live, "rb") as fh:
            return (fh.read(), os.stat(live).st_mtime_ns)

    before = _state()
    try:
        r = dc.check()
        # 正证 1：确实走到了落盘这一步（否则「没写」只是因为没执行到）
        assert "clock_skew_ms" in r, r
        assert r["clock_skew_persisted"] is False, (
            f"偏移读数应当被拒绝落盘，实际 persisted={r['clock_skew_persisted']}（台账#338）"
        )
        # 正证 2：拒绝的代价是「这条记录不落盘」，不是「工具报错」——只读探针不该因写失败退 2
        monkeypatch.setattr(sys, "argv", ["exchange_drift_check.py"])
        assert dc.main() == 0, "落盘被拒不得改变工具退出码：判据面与取证面要分开"
        assert _state() == before, (
            f"check()/main() 在实盘 data/ 里改写了偏移状态文件（进来时 "
            f"{'存在' if before[0] is not None else '不存在'}，台账#338）"
        )
    finally:
        # 还原：若本次真造出了文件（退让谓词失效），把它请回去，别把事故留给下一条判据
        if before[0] is None and os.path.exists(live):
            os.remove(live)

