"""r228: 交易所真实成交/账单的持久化幂等认领账本（不参与交易放行）。

先落唯一键再记账；同一 fill 被 algo/order_tracking/ghost 重复看到时只认领一次。
表只做持久化/状态机/outbox，不改变交易/风控放行。运行时接入由
``data.fill_ledger_runtime.FillLedgerRuntime`` 完成。
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple


_ACTIVE_STATES = ("pending", "journal_applied")
_DONE_STATES = ("applied", "records_synced")
# r245: order_tracking/algo callers persist the exchange's order-level aggregate.
# A ghost bill or /trade/fills row is a single fill detail. The old "any row with
# the same ordId is a duplicate" rule silently swallowed a later leg of a
# multi-fill order. Aggregate sources keep order-level dedupe; detail sources may
# coexist for the same ordId as long as the fill identity differs.
_AGGREGATE_SOURCES = frozenset({"algo", "order_tracking"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS authoritative_fill_ledger (
    claim_key TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    ord_id TEXT DEFAULT '',
    trade_id TEXT DEFAULT '',
    bill_ts_ms INTEGER DEFAULT 0,
    gross_pnl REAL NOT NULL DEFAULT 0,
    fee REAL NOT NULL DEFAULT 0,
    size REAL NOT NULL DEFAULT 0,
    px REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    applied_trade_id TEXT DEFAULT '',
    created_at REAL NOT NULL,
    applied_at REAL,
    payload TEXT DEFAULT '{}',
    coin_qty REAL DEFAULT 0,
    contracts REAL DEFAULT 0,
    strategy_name TEXT DEFAULT '',
    direction TEXT DEFAULT '',
    exit_reason TEXT DEFAULT '',
    trade_record_id TEXT DEFAULT '',
    journal_applied_at REAL,
    records_synced_at REAL,
    last_error TEXT DEFAULT '',
    attempts INTEGER DEFAULT 0,
    updated_at REAL,
    quarantine_reason TEXT DEFAULT '',
    group_id TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_fill_ledger_ord
    ON authoritative_fill_ledger(symbol, ord_id);
CREATE INDEX IF NOT EXISTS idx_fill_ledger_status
    ON authoritative_fill_ledger(status);
CREATE TABLE IF NOT EXISTS ledger_trade_links (
    claim_key TEXT PRIMARY KEY,
    trade_id TEXT NOT NULL DEFAULT '',
    symbol TEXT NOT NULL DEFAULT '',
    applied_qty REAL NOT NULL DEFAULT 0,
    applied_gross REAL NOT NULL DEFAULT 0,
    applied_fee REAL NOT NULL DEFAULT 0,
    applied_pnl REAL NOT NULL DEFAULT 0,
    before_json TEXT NOT NULL DEFAULT '{}',
    expect_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'applying',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_link_trade
    ON ledger_trade_links(trade_id);
CREATE TABLE IF NOT EXISTS ledger_quarantine (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quarantine_key TEXT NOT NULL UNIQUE,
    symbol TEXT DEFAULT '',
    source TEXT DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    detail TEXT DEFAULT '',
    claim_key TEXT DEFAULT '',
    created_at REAL NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolved_at REAL,
    resolution_code TEXT NOT NULL DEFAULT '',
    resolution_ref TEXT NOT NULL DEFAULT '',
    resolved_by TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS ledger_runtime_leases (
    lease_key TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    lease_until REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_apply_plans (
    plan_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'ghost_group',
    symbol TEXT NOT NULL DEFAULT '',
    trade_id TEXT NOT NULL DEFAULT '',
    primary_key TEXT NOT NULL DEFAULT '',
    before_json TEXT NOT NULL DEFAULT '{}',
    expect_json TEXT NOT NULL DEFAULT '{}',
    applied_qty REAL NOT NULL DEFAULT 0,
    applied_gross REAL NOT NULL DEFAULT 0,
    applied_fee REAL NOT NULL DEFAULT 0,
    applied_pnl REAL NOT NULL DEFAULT 0,
    delta_price REAL NOT NULL DEFAULT 0,
    exit_reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'prepared',
    revision INTEGER NOT NULL DEFAULT 1,
    owner TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""

_LEDGER_EXTRA_COLUMNS = (
    ("payload", "TEXT DEFAULT '{}'"),
    ("coin_qty", "REAL DEFAULT 0"),
    ("contracts", "REAL DEFAULT 0"),
    ("strategy_name", "TEXT DEFAULT ''"),
    ("direction", "TEXT DEFAULT ''"),
    ("exit_reason", "TEXT DEFAULT ''"),
    ("trade_record_id", "TEXT DEFAULT ''"),
    ("journal_applied_at", "REAL"),
    ("records_synced_at", "REAL"),
    ("last_error", "TEXT DEFAULT ''"),
    ("attempts", "INTEGER DEFAULT 0"),
    ("updated_at", "REAL"),
    ("quarantine_reason", "TEXT DEFAULT ''"),
    ("group_id", "TEXT DEFAULT ''"),
)

_QUARANTINE_EXTRA_COLUMNS = (
    ("resolved_at", "REAL"),
    ("resolution_code", "TEXT NOT NULL DEFAULT ''"),
    ("resolution_ref", "TEXT NOT NULL DEFAULT ''"),
    ("resolved_by", "TEXT NOT NULL DEFAULT ''"),
    ("evidence_json", "TEXT NOT NULL DEFAULT '{}'"),
)


def _dump(value: Any) -> str:
    return json.dumps(value or {}, ensure_ascii=False, default=str, sort_keys=True)


def okx_fill_key(fill: Dict[str, Any]) -> str:
    """OKX fills 中一个 fill 由 ordId+tradeId（或fillTime）唯一标识。"""
    ord_id = str(fill.get("ordId") or fill.get("ord_id") or "")
    trade_id = str(fill.get("tradeId") or fill.get("trade_id") or "")
    if not trade_id:
        trade_id = str(fill.get("fillTime") or fill.get("ts") or "")
    return f"okx_fill:{ord_id}:{trade_id}"


def okx_bill_key(bill: Dict[str, Any]) -> str:
    """平仓账单优先billId；旧候选无billId时使用资产/时间/净额/费/量的完整组合。"""
    bill_id = str(bill.get("billId") or bill.get("bill_id") or "")
    if bill_id:
        return f"okx_bill_id:{bill_id}"
    return "okx_bill:" + ":".join(str(bill.get(k, "")) for k in
                                  ("instId", "ts", "pnl", "fee", "sz", "ordId"))


def _fee_abs(bill: Dict[str, Any]) -> float:
    fee = bill.get("fee")
    try:
        return abs(float(fee))
    except (TypeError, ValueError):
        return abs(float(str(fee or "0").split(" ")[0]))


def fill_fact_kind(source: str) -> str:
    """Return aggregate/detail for a ledger source (existing rows need no migration)."""
    return "aggregate" if str(source or "") in _AGGREGATE_SOURCES else "detail"


def _details_cover_aggregate(rows: Sequence[Dict[str, Any]], *, coin_qty: float,
                             gross: float, fee: float) -> Tuple[bool, str]:
    """Whether persisted detail facts economically equal the incoming aggregate."""
    if not rows or float(coin_qty or 0.0) <= 0:
        return False, "missing_detail_or_aggregate_quantity"
    qty = sum(float(r.get("coin_qty") or 0.0) for r in rows)
    gross_sum = sum(float(r.get("gross_pnl") or 0.0) for r in rows)
    fee_sum = sum(float(r.get("fee") or 0.0) for r in rows)
    qty_tol = max(1e-8, abs(float(coin_qty)) * 1e-6)
    money_tol = max(1e-7, abs(float(gross or 0.0)) * 1e-6, abs(float(fee or 0.0)) * 1e-6)
    if abs(qty - float(coin_qty)) > qty_tol:
        return False, f"detail_qty={qty:.10f} aggregate_qty={float(coin_qty):.10f}"
    if abs(gross_sum - float(gross or 0.0)) > money_tol:
        return False, f"detail_gross={gross_sum:.10f} aggregate_gross={float(gross or 0.0):.10f}"
    if abs(fee_sum - float(fee or 0.0)) > money_tol:
        return False, f"detail_fee={fee_sum:.10f} aggregate_fee={float(fee or 0.0):.10f}"
    return True, ""


class AuthoritativeFillLedger:
    """单事务幂等认领；API fail-closed，未认领不得进入权威财务写入。"""

    def __init__(self, path: str):
        self.path = path
        con = self._connect()
        try:
            con.executescript(_SCHEMA)
            self._migrate(con)
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=10000")
        return con

    @staticmethod
    def _migrate(con: sqlite3.Connection) -> None:
        cols = {r[1] for r in con.execute("PRAGMA table_info(authoritative_fill_ledger)")}
        for name, decl in _LEDGER_EXTRA_COLUMNS:
            if name not in cols:
                try:
                    con.execute(f"ALTER TABLE authoritative_fill_ledger ADD COLUMN {name} {decl}")
                except sqlite3.OperationalError:
                    # 并发启动另一个进程已完成同一 ALTER；列存在即可。
                    pass
        qcols = {r[1] for r in con.execute("PRAGMA table_info(ledger_quarantine)")}
        for name, decl in _QUARANTINE_EXTRA_COLUMNS:
            if name not in qcols:
                try:
                    con.execute(f"ALTER TABLE ledger_quarantine ADD COLUMN {name} {decl}")
                except sqlite3.OperationalError:
                    pass

    # ── 基础 claim（保留 r228 初版 API，供旧单测/兼容调用） ───────────────
    def claim(self, key: str, *, symbol: str, source: str, gross: float = 0.0,
              fee: float = 0.0, size: float = 0.0, px: float = 0.0,
              ord_id: str = "", trade_id: str = "", bill_ts_ms: int = 0) -> bool:
        """INSERT OR IGNORE原子认领；True=首次认领，False=重复（不得再记账）。"""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                "INSERT OR IGNORE INTO authoritative_fill_ledger"
                "(claim_key,symbol,source,ord_id,trade_id,bill_ts_ms,gross_pnl,fee,size,px,status,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                (key, symbol, source, ord_id, trade_id, int(bill_ts_ms or 0),
                 float(gross), float(fee), float(size), float(px), time.time(), time.time()))
            con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    # ── r228 outbox 入口：原子认领 + 持久 payload ─────────────────────────
    def enqueue_claim(self, key: str, *, symbol: str, source: str, gross: float = 0.0,
                      fee: float = 0.0, size: float = 0.0, px: float = 0.0,
                      ord_id: str = "", trade_id: str = "", bill_ts_ms: int = 0,
                      coin_qty: float = 0.0, payload: Optional[Dict[str, Any]] = None,
                      strategy_name: str = "", direction: str = "", exit_reason: str = "",
                      trade_record_id: str = "", group_id: str = "") -> Tuple[bool, Dict[str, Any]]:
        """先持久认领再记账；r245 区分订单聚合事实与逐笔 detail 事实。

        返回 (created, row)。created=False 时 row 可能是精确 key 的既有行，
        也可能是同一 ordId 已覆盖的 aggregate/detail 行（``_duplicate_of``
        指向它的 claim_key）。仅按 ordId 的旧去重仍用于 aggregate 来源；
        detail 来源允许多笔不同 tradeId 的 fill 共存。aggregate 与已有 detail
        不能对平时 row 带 ``_coverage_conflict``，调用方不得再按估算入账。
        """
        if not key or not symbol:
            raise ValueError("claim key and symbol are required")
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM authoritative_fill_ledger WHERE claim_key=?",
                              (key,)).fetchone()
            if row:
                con.execute("COMMIT")
                return False, dict(row)
            if ord_id:
                siblings = [dict(r) for r in con.execute(
                    "SELECT * FROM authoritative_fill_ledger WHERE symbol=? AND ord_id=? "
                    "AND claim_key<>? ORDER BY created_at",
                    (symbol, ord_id, key)).fetchall()]
                aggregates = [r for r in siblings
                              if fill_fact_kind(r.get("source", "")) == "aggregate"]
                details = [r for r in siblings
                           if fill_fact_kind(r.get("source", "")) == "detail"]
                incoming_kind = fill_fact_kind(source)
                duplicate = None
                conflict = None
                if incoming_kind == "aggregate":
                    if aggregates:
                        duplicate = aggregates[0]
                    elif details:
                        covered, why = _details_cover_aggregate(
                            details, coin_qty=coin_qty, gross=gross, fee=fee)
                        if covered:
                            duplicate = details[0]
                            duplicate["_covered_by_details"] = len(details)
                        else:
                            conflict = details[0]
                            conflict["_coverage_conflict"] = why
                else:
                    if aggregates:
                        duplicate = aggregates[0]
                    elif trade_id:
                        same_trade = [r for r in details
                                      if str(r.get("trade_id") or "") == str(trade_id)]
                        if same_trade:
                            duplicate = same_trade[0]
                if duplicate is not None or conflict is not None:
                    con.execute("COMMIT")
                    out = dict(duplicate if duplicate is not None else conflict)
                    out["_duplicate_of"] = out["claim_key"]
                    return False, out
            con.execute(
                "INSERT INTO authoritative_fill_ledger"
                "(claim_key,symbol,source,ord_id,trade_id,bill_ts_ms,gross_pnl,fee,size,px,status,"
                "created_at,payload,coin_qty,contracts,strategy_name,direction,exit_reason,"
                "trade_record_id,updated_at,group_id) VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?,?,?)",
                (key, symbol, source, ord_id, trade_id, int(bill_ts_ms or 0), float(gross),
                 float(fee), float(size), float(px), now, _dump(payload), float(coin_qty or 0),
                 float(size or 0), strategy_name, direction, exit_reason, trade_record_id,
                 now, group_id))
            con.execute("COMMIT")
            return True, self.get(key) or {}
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def enqueue_ghost_group(self, entries: Sequence[Dict[str, Any]], *, group_id: str,
                            source: str = "ghost_bill"
                            ) -> Tuple[bool, List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """原子认领一组 ghost 账单；任一 key/ordId 冲突则整组不落（避免半组入账）。"""
        if not entries or not group_id:
            return False, [], {"reason": "empty_group"}
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            seen: set = set()
            seen_ord_trade: set = set()
            keys = []
            for e in entries:
                key = str(e.get("claim_key") or "")
                if not key or not e.get("symbol"):
                    con.execute("ROLLBACK")
                    return False, [], {"reason": "missing_key", "claim_key": key}
                if key in seen:
                    con.execute("ROLLBACK")
                    return False, [], {"reason": "duplicate_in_group", "claim_key": key}
                seen.add(key)
                ord_trade = (str(e.get("ord_id") or ""), str(e.get("trade_id") or ""))
                if ord_trade[0] and ord_trade[1] and ord_trade in seen_ord_trade:
                    con.execute("ROLLBACK")
                    return False, [], {"reason": "duplicate_fill_in_group",
                                       "ord_id": ord_trade[0], "trade_id": ord_trade[1]}
                if ord_trade[0] and ord_trade[1]:
                    seen_ord_trade.add(ord_trade)
                row = con.execute("SELECT * FROM authoritative_fill_ledger WHERE claim_key=?",
                                  (key,)).fetchone()
                if row:
                    con.execute("ROLLBACK")
                    return False, [], dict(row)
                if e.get("ord_id"):
                    siblings = [dict(r) for r in con.execute(
                        "SELECT * FROM authoritative_fill_ledger WHERE symbol=? AND ord_id=? "
                        "AND claim_key<>?", (e["symbol"], e["ord_id"], key)).fetchall()]
                    aggregate = next((r for r in siblings
                                      if fill_fact_kind(r.get("source", "")) == "aggregate"), None)
                    if aggregate is not None:
                        con.execute("ROLLBACK")
                        return False, [], aggregate
                    if e.get("trade_id"):
                        same_trade = next(
                            (r for r in siblings
                             if fill_fact_kind(r.get("source", "")) == "detail"
                             and str(r.get("trade_id") or "") == str(e.get("trade_id"))),
                            None)
                        if same_trade is not None:
                            con.execute("ROLLBACK")
                            return False, [], same_trade
                keys.append(key)
            for e in entries:
                con.execute(
                    "INSERT INTO authoritative_fill_ledger"
                    "(claim_key,symbol,source,ord_id,trade_id,bill_ts_ms,gross_pnl,fee,size,px,"
                    "status,created_at,payload,coin_qty,contracts,strategy_name,direction,"
                    "exit_reason,trade_record_id,updated_at,group_id)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?,?,?)",
                    (e["claim_key"], e["symbol"], source, e.get("ord_id", ""),
                     e.get("trade_id", ""), int(e.get("bill_ts_ms") or 0),
                     float(e.get("gross", 0) or 0), float(e.get("fee", 0) or 0),
                     float(e.get("size", 0) or 0), float(e.get("px", 0) or 0), now,
                     _dump(e.get("payload")), float(e.get("coin_qty", 0) or 0),
                     float(e.get("size", 0) or 0), e.get("strategy_name", ""),
                     e.get("direction", ""), e.get("exit_reason", ""), e.get("trade_record_id", ""),
                     now, group_id))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()
        rows = [self.get(k) or {} for k in keys]
        return True, rows, None

    # ── 状态机与 outbox link ─────────────────────────────────────────────
    def prepare_link(self, key: str, *, trade_id: str, symbol: str,
                     before: Optional[Dict[str, Any]] = None,
                     expected: Optional[Dict[str, Any]] = None,
                     applied_qty: float = 0.0, applied_gross: float = 0.0,
                     applied_fee: float = 0.0, applied_pnl: float = 0.0) -> None:
        """在副作用前持久化 before/expected，供崩溃后判定“已应用还是可重试”。"""
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO ledger_trade_links"
                "(claim_key,trade_id,symbol,applied_qty,applied_gross,applied_fee,applied_pnl,"
                "before_json,expect_json,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,'applying',?,?) "
                "ON CONFLICT(claim_key) DO UPDATE SET trade_id=excluded.trade_id,"
                "symbol=excluded.symbol,applied_qty=excluded.applied_qty,"
                "applied_gross=excluded.applied_gross,applied_fee=excluded.applied_fee,"
                "applied_pnl=excluded.applied_pnl,before_json=excluded.before_json,"
                "expect_json=excluded.expect_json,updated_at=excluded.updated_at",
                (key, trade_id, symbol, float(applied_qty), float(applied_gross),
                 float(applied_fee), float(applied_pnl), _dump(before), _dump(expected),
                 now, now))
            con.execute("UPDATE authoritative_fill_ledger SET updated_at=?,trade_record_id=? "
                        "WHERE claim_key=? AND status='pending'", (now, trade_id, key))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def mark_journal_applied(self, key: str, trade_id: str, *, applied_qty: float = 0.0,
                             applied_gross: float = 0.0, applied_fee: float = 0.0,
                             applied_pnl: float = 0.0) -> bool:
        """pending→journal_applied；重复调用幂等。返回是否前进到中间态。"""
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT status FROM authoritative_fill_ledger WHERE claim_key=?",
                              (key,)).fetchone()
            if not row:
                con.execute("ROLLBACK")
                return False
            status = row["status"]
            if status in ("journal_applied", "applied", "records_synced"):
                con.execute("COMMIT")
                return status == "journal_applied"
            con.execute(
                "UPDATE authoritative_fill_ledger SET status='journal_applied',"
                "applied_trade_id=CASE WHEN applied_trade_id='' THEN ? ELSE applied_trade_id END,"
                "journal_applied_at=COALESCE(journal_applied_at,?),applied_at=COALESCE(applied_at,?),"
                "updated_at=?,last_error='' WHERE claim_key=? AND status='pending'",
                (str(trade_id), now, now, now, key))
            con.execute(
                "UPDATE ledger_trade_links SET status='journal_applied',trade_id=?,"
                "applied_qty=?,applied_gross=?,applied_fee=?,applied_pnl=?,updated_at=? "
                "WHERE claim_key=?", (str(trade_id), float(applied_qty), float(applied_gross),
                                      float(applied_fee), float(applied_pnl), now, key))
            con.execute("COMMIT")
            return True
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def mark_records_synced(self, key: str) -> bool:
        """journal_applied→records_synced（终态）；缺 link 时也允许，表示无 trade 行的纯状态收口。"""
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT status FROM authoritative_fill_ledger WHERE claim_key=?",
                              (key,)).fetchone()
            if not row:
                con.execute("ROLLBACK")
                return False
            if row["status"] == "records_synced":
                con.execute("COMMIT")
                return True
            if row["status"] not in ("journal_applied", "pending", "applied"):
                con.execute("COMMIT")
                return False
            con.execute(
                "UPDATE authoritative_fill_ledger SET status='records_synced',"
                "records_synced_at=COALESCE(records_synced_at,?),applied_at=COALESCE(applied_at,?),"
                "updated_at=?,last_error='' WHERE claim_key=?",
                (now, now, now, key))
            con.execute("UPDATE ledger_trade_links SET status='records_synced',updated_at=? "
                        "WHERE claim_key=?", (now, key))
            con.execute("COMMIT")
            return True
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def quarantine(self, quarantine_key: str, *, symbol: str = "", source: str = "",
                   reason: str, detail: str = "", claim_key: str = "") -> bool:
        """只告警隔离，绝不改任何金融金额。返回是否首次插入。"""
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                "INSERT OR IGNORE INTO ledger_quarantine"
                "(quarantine_key,symbol,source,reason,detail,claim_key,created_at,resolved) "
                "VALUES(?,?,?,?,?,?,?,0)",
                (quarantine_key, symbol, source, reason, detail[:4000], claim_key, now))
            if claim_key:
                con.execute("UPDATE authoritative_fill_ledger SET status='quarantined',"
                            "quarantine_reason=?,last_error=?,updated_at=? "
                            "WHERE claim_key=? AND status IN ('pending','journal_applied')",
                            (reason, detail[:4000], now, claim_key))
            con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def record_error(self, key: str, error: str) -> None:
        con = self._connect()
        try:
            con.execute("UPDATE authoritative_fill_ledger SET attempts=attempts+1,"
                        "last_error=?,updated_at=? WHERE claim_key=?",
                        (str(error)[:2000], time.time(), key))
        finally:
            con.close()

    # ── 查询 ─────────────────────────────────────────────────────────────
    def get(self, key: str) -> Optional[Dict[str, Any]]:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM authoritative_fill_ledger WHERE claim_key=?",
                              (key,)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def get_rows_by_ord(self, symbol: str, ord_id: str) -> List[Dict[str, Any]]:
        if not ord_id:
            return []
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT * FROM authoritative_fill_ledger WHERE symbol=? AND ord_id=? "
                "ORDER BY created_at", (symbol, ord_id)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def bill_candidate_covered(self, candidate: Sequence[Any]) -> bool:
        """r228：账单候选是否已在 ledger（唯一 key 或同 ordId，任何状态都算覆盖）。

        供 risk/PnLReconciler 在无 data 包依赖的情况下复用同一去重口径。
        """
        raw = candidate[7] if len(candidate) > 7 and isinstance(candidate[7], dict) else None
        if raw is not None:
            key = okx_bill_key(raw)
            ord_id = str(raw.get("ordId") or raw.get("ord_id") or "")
        else:
            inst, _side, dt, pnl, fee, _px, sz = candidate[:7]
            ts = int(dt.timestamp() * 1000) if hasattr(dt, "timestamp") else 0
            key = f"ghost_tuple:{inst}:{ts}:{float(pnl or 0):.12g}:{float(fee or 0):.12g}:{float(sz or 0):.12g}"
            ord_id = ""
        if self.get(key) is not None:
            return True
        if ord_id:
            return bool(self.get_rows_by_ord(str(candidate[0]), ord_id))
        return False
    def get_rows_by_group(self, group_id: str) -> List[Dict[str, Any]]:
        if not group_id:
            return []
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT * FROM authoritative_fill_ledger WHERE group_id=? ORDER BY created_at",
                (group_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def list_outbox(self, statuses: Sequence[str] = _ACTIVE_STATES,
                    limit: int = 500) -> List[Dict[str, Any]]:
        marks = ",".join("?" for _ in statuses)
        con = self._connect()
        try:
            rows = con.execute(
                f"SELECT * FROM authoritative_fill_ledger WHERE status IN ({marks}) "
                "ORDER BY created_at LIMIT ?", (*statuses, int(limit))).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def link_get(self, key: str) -> Optional[Dict[str, Any]]:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM ledger_trade_links WHERE claim_key=?",
                              (key,)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def list_quarantine(self, limit: int = 100) -> List[Dict[str, Any]]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT * FROM ledger_quarantine WHERE resolved=0 ORDER BY id DESC LIMIT ?",
                (int(limit),)).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def resolve_quarantine(self, quarantine_key: str, *, resolution_code: str,
                           resolution_ref: str = "", evidence: Optional[Dict[str, Any]] = None,
                           resolved_by: str = "recovery") -> bool:
        """Explicit recovery only: never clears a case without code + evidence ref."""
        if not str(quarantine_key or "") or not str(resolution_code or "").strip():
            return False
        if not str(resolution_ref or "").strip() and not evidence:
            return False
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                "UPDATE ledger_quarantine SET resolved=1,resolved_at=?,resolution_code=?,"
                "resolution_ref=?,resolved_by=?,evidence_json=? "
                "WHERE quarantine_key=? AND resolved=0",
                (now, str(resolution_code), str(resolution_ref), str(resolved_by),
                 _dump(evidence), str(quarantine_key)))
            con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    # ── r245 W3: runtime lease + durable group plans ─────────────────────────
    def acquire_lease(self, key: str, owner: str, ttl: float = 30.0) -> bool:
        """Cross-process advisory lease; expired/dead lease can be taken over."""
        if not key or not owner:
            return False
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT owner,lease_until FROM ledger_runtime_leases WHERE lease_key=?",
                (key,)).fetchone()
            if row is not None and row["owner"] != owner and float(row["lease_until"]) > now:
                con.execute("COMMIT")
                return False
            con.execute(
                "INSERT INTO ledger_runtime_leases(lease_key,owner,lease_until,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(lease_key) DO UPDATE SET owner=excluded.owner,"
                "lease_until=excluded.lease_until,updated_at=excluded.updated_at",
                (key, owner, now + max(1.0, float(ttl)), now))
            con.execute("COMMIT")
            return True
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def release_lease(self, key: str, owner: str) -> None:
        con = self._connect()
        try:
            con.execute("DELETE FROM ledger_runtime_leases WHERE lease_key=? AND owner=?",
                        (key, owner))
        finally:
            con.close()

    def prepare_group_plan(self, plan_key: str, *, symbol: str, trade_id: str,
                           primary_key: str, before: Dict[str, Any],
                           expected: Dict[str, Any], applied_qty: float,
                           applied_gross: float, applied_fee: float,
                           applied_pnl: float, delta_price: float,
                           exit_reason: str = "recovered_close") -> bool:
        """Persist the complete group before any Journal side effect (idempotent)."""
        if not plan_key or not trade_id or not primary_key:
            raise ValueError("group plan requires plan_key/trade_id/primary_key")
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                "INSERT OR IGNORE INTO ledger_apply_plans"
                "(plan_key,kind,symbol,trade_id,primary_key,before_json,expect_json,"
                "applied_qty,applied_gross,applied_fee,applied_pnl,delta_price,exit_reason,"
                "status,revision,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'prepared',1,?,?)",
                (plan_key, "ghost_group", symbol, str(trade_id), primary_key,
                 _dump(before), _dump(expected), float(applied_qty), float(applied_gross),
                 float(applied_fee), float(applied_pnl), float(delta_price),
                 str(exit_reason), now, now))
            con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def get_group_plan(self, plan_key: str) -> Optional[Dict[str, Any]]:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT * FROM ledger_apply_plans WHERE plan_key=?",
                (str(plan_key or ""),)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def transition_group_plan(self, plan_key: str, *, from_status: str, to_status: str,
                               error: str = "") -> bool:
        """CAS by status + revision; only the winning writer advances the plan."""
        now = time.time()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT status,revision FROM ledger_apply_plans WHERE plan_key=?",
                (plan_key,)).fetchone()
            if row is None or str(row["status"]) != str(from_status):
                con.execute("COMMIT")
                return False
            cur = con.execute(
                "UPDATE ledger_apply_plans SET status=?,revision=revision+1,"
                "last_error=?,updated_at=? WHERE plan_key=? AND status=? AND revision=?",
                (str(to_status), str(error)[:2000], now, plan_key,
                 str(from_status), int(row["revision"])))
            con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def record_group_attempt(self, plan_key: str, error: str = "") -> None:
        con = self._connect()
        try:
            con.execute(
                "UPDATE ledger_apply_plans SET attempts=attempts+1,last_error=?,updated_at=? "
                "WHERE plan_key=?", (str(error)[:2000], time.time(), str(plan_key)))
        finally:
            con.close()

    def stats(self) -> Dict[str, int]:
        con = self._connect()
        try:
            out = {str(r[0]): int(r[1]) for r in con.execute(
                "SELECT status,COUNT(*) FROM authoritative_fill_ledger GROUP BY status")}
            out["quarantine"] = int(con.execute(
                "SELECT COUNT(*) FROM ledger_quarantine WHERE resolved=0").fetchone()[0])
            return out
        finally:
            con.close()

    # ── 兼容 r228 初版：直接 applied 状态（旧单测/诊断用） ────────────────
    def mark_applied(self, key: str, trade_id: str) -> None:
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE authoritative_fill_ledger SET status='applied',applied_trade_id=?,"
                        "applied_at=COALESCE(applied_at,?),updated_at=? "
                        "WHERE claim_key=? AND status='pending'",
                        (str(trade_id), time.time(), time.time(), key))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    # ── OKX 原始记录认领适配（保留原签名与行为） ─────────────────────────
    def claim_okx_fill(self, fill: Dict[str, Any], source: str = "algo") -> bool:
        """认领OKX fills原始记录；调用方仅在True时允许进入权威财务写入。"""
        key = okx_fill_key(fill)
        return self.claim(
            key, symbol=str(fill.get("instId") or fill.get("symbol") or ""), source=source,
            gross=float(fill.get("fillPnl") or 0), fee=abs(float(fill.get("fee") or 0)),
            size=float(fill.get("fillSz") or 0), px=float(fill.get("fillPx") or 0),
            ord_id=str(fill.get("ordId") or ""), trade_id=str(fill.get("tradeId") or ""),
            bill_ts_ms=int(fill.get("ts") or fill.get("fillTime") or 0),
        )

    def claim_okx_bill(self, bill: Dict[str, Any], source: str = "ghost_bill") -> bool:
        """认领平仓账单候选；重复返回False，ghost不得追加金额。"""
        key = okx_bill_key(bill)
        return self.claim(
            key, symbol=str(bill.get("instId") or bill.get("symbol") or ""), source=source,
            gross=float(bill.get("pnl") or 0), fee=_fee_abs(bill),
            size=float(bill.get("sz") or 0), px=float(bill.get("px") or 0),
            ord_id=str(bill.get("ordId") or ""), bill_ts_ms=int(bill.get("ts") or 0))
