"""r245: durable trade-lifecycle snapshots for terminal/closed journal state.

The r228 ghost-bill path validated its request against ``TradeJournal._open_positions``.
That dictionary is deliberately deleted when a position is fully closed (and is
rebuilt by symbol after restart), so a late ghost bill had no way to tell a
completed lifecycle from a missing one.  This module stores the journal's final
state by the stable trade-record id before the in-memory snapshot is removed.

Only ``state='terminal'`` snapshots may be used to zero-increment/validate a
fully closed record.  ``closed_unsettled`` keeps the last known state for
forced-cleanup/fallback paths which never went through a normal financial
close; ghost accounting must fail closed on those rather than invent amounts.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger
from sqlalchemy import text


SCHEMA_VERSION = 1
TERMINAL_STATE = "terminal"
CLOSED_UNSETTLED_STATE = "closed_unsettled"
ALLOWED_STATES = (TERMINAL_STATE, CLOSED_UNSETTLED_STATE)

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS trade_lifecycle_snapshots (
    record_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL DEFAULT 1,
    symbol TEXT NOT NULL,
    strategy_name TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT '',
    opened_at TEXT NOT NULL DEFAULT '',
    terminal_at TEXT NOT NULL DEFAULT '',
    closed_quantity REAL NOT NULL DEFAULT 0,
    remaining_quantity REAL NOT NULL DEFAULT 0,
    avg_cost REAL NOT NULL DEFAULT 0,
    last_exit_price REAL NOT NULL DEFAULT 0,
    last_exit_reason TEXT NOT NULL DEFAULT '',
    entry_fee REAL NOT NULL DEFAULT 0,
    exit_fees REAL NOT NULL DEFAULT 0,
    realized_pnl REAL NOT NULL DEFAULT 0,
    gross_pnl REAL NOT NULL DEFAULT 0,
    leverage INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'terminal',
    revision INTEGER NOT NULL DEFAULT 1,
    signal_type TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    snapshot_hash TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
"""
_CREATE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_trade_lifecycle_symbol_state "
    "ON trade_lifecycle_snapshots(symbol, state)"
)

_INSERT_SQL = """
INSERT INTO trade_lifecycle_snapshots
    (record_id, schema_version, symbol, strategy_name, direction, opened_at, terminal_at,
     closed_quantity, remaining_quantity, avg_cost, last_exit_price, last_exit_reason,
     entry_fee, exit_fees, realized_pnl, gross_pnl, leverage, state, revision,
     signal_type, trace_id,
     snapshot_hash, payload_json, created_at, updated_at)
VALUES
    (:record_id, :schema_version, :symbol, :strategy_name, :direction, :opened_at, :terminal_at,
     :closed_quantity, :remaining_quantity, :avg_cost, :last_exit_price, :last_exit_reason,
     :entry_fee, :exit_fees, :realized_pnl, :gross_pnl, :leverage, :state, :revision,
     :signal_type, :trace_id,
     :snapshot_hash, :payload_json, :created_at, :updated_at)
ON CONFLICT(record_id) DO NOTHING
"""

_SELECT_SQL = """
SELECT record_id, schema_version, symbol, strategy_name, direction, opened_at, terminal_at,
       closed_quantity, remaining_quantity, avg_cost, last_exit_price, last_exit_reason,
       entry_fee, exit_fees, realized_pnl, gross_pnl, leverage, state, revision,
       signal_type, trace_id,
       snapshot_hash, payload_json
FROM trade_lifecycle_snapshots WHERE record_id=:record_id
"""


def ensure_snapshot_schema_sqlite(conn: Any) -> None:
    """Create the additive snapshot table on a raw sqlite3 connection."""
    conn.execute(_CREATE_SQL)
    conn.execute(_CREATE_INDEX_SQL)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


@dataclass(frozen=True)
class TerminalPositionSnapshot:
    """Serializable snapshot of a closed lifecycle (ghost-compatible fields)."""

    record_id: str
    symbol: str
    strategy_name: str
    direction: str
    quantity: float
    closed_quantity: float
    avg_cost: float
    entry_fee: float
    total_fees: float
    realized_pnl_usdt: float
    gross_pnl_usdt: float
    leverage: int
    opened_at: str
    terminal_at: str
    exit_price: float
    exit_reason: str
    state: str = TERMINAL_STATE
    revision: int = 1
    snapshot_hash: str = ""
    signal_type: str = ""
    trace_id: str = ""

    def is_terminal(self) -> bool:
        return self.state == TERMINAL_STATE


def _hash_payload(payload: Dict[str, Any]) -> str:
    clean = {k: v for k, v in payload.items() if k != "snapshot_hash"}
    raw = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                     default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def snapshot_from_dict(data: Dict[str, Any]) -> TerminalPositionSnapshot:
    snap = TerminalPositionSnapshot(
        record_id=str(data.get("record_id") or ""),
        symbol=str(data.get("symbol") or ""),
        strategy_name=str(data.get("strategy_name") or ""),
        direction=str(data.get("direction") or ""),
        quantity=_num(data.get("quantity")),
        closed_quantity=_num(data.get("closed_quantity")),
        avg_cost=_num(data.get("avg_cost")),
        entry_fee=_num(data.get("entry_fee")),
        total_fees=_num(data.get("total_fees")),
        realized_pnl_usdt=_num(data.get("realized_pnl_usdt")),
        gross_pnl_usdt=_num(data.get("gross_pnl_usdt")),
        leverage=int(_num(data.get("leverage"), 0)),
        opened_at=_iso(data.get("opened_at")),
        terminal_at=_iso(data.get("terminal_at")),
        exit_price=_num(data.get("exit_price")),
        exit_reason=str(data.get("exit_reason") or ""),
        state=str(data.get("state") or TERMINAL_STATE),
        revision=max(1, int(_num(data.get("revision"), 1))),
        snapshot_hash=str(data.get("snapshot_hash") or ""),
        signal_type=str(data.get("signal_type") or ""),
        trace_id=str(data.get("trace_id") or ""),
    )
    if not snap.snapshot_hash:
        snap = replace_snapshot(snap)
    return snap


def replace_snapshot(snap: TerminalPositionSnapshot, **changes: Any) -> TerminalPositionSnapshot:
    values = asdict(snap)
    values.update(changes)
    values["snapshot_hash"] = ""
    values["schema_version"] = SCHEMA_VERSION
    digest = _hash_payload(values)
    values.pop("schema_version", None)
    values["snapshot_hash"] = digest
    return TerminalPositionSnapshot(**values)


def build_snapshot_from_position(
    snapshot: Any,
    *,
    record_id: str,
    exit_price: float,
    exit_reason: str,
    state: str = TERMINAL_STATE,
    closed_quantity: Optional[float] = None,
    terminal_at: Optional[datetime] = None,
) -> TerminalPositionSnapshot:
    """Turn a PositionSnapshot into the durable lifecycle representation."""
    if state not in ALLOWED_STATES:
        raise ValueError(f"unsupported lifecycle snapshot state: {state}")
    full_close = state == TERMINAL_STATE
    closed = _num(closed_quantity) if closed_quantity is not None else _num(
        getattr(snapshot, "closed_quantity", 0.0))
    remaining = 0.0 if full_close else max(0.0, _num(getattr(snapshot, "quantity", 0.0)))
    data = {
        "record_id": str(record_id or ""),
        "symbol": str(getattr(snapshot, "symbol", "") or ""),
        "strategy_name": str(getattr(snapshot, "strategy_name", "") or ""),
        "direction": str(getattr(snapshot, "direction", "") or ""),
        "quantity": remaining,
        "closed_quantity": closed,
        "avg_cost": _num(getattr(snapshot, "avg_cost", 0.0)),
        "entry_fee": _num(getattr(snapshot, "entry_fee", 0.0)),
        "total_fees": _num(getattr(snapshot, "total_fees", 0.0)),
        "realized_pnl_usdt": _num(getattr(snapshot, "realized_pnl_usdt", 0.0)),
        "gross_pnl_usdt": _num(getattr(snapshot, "direction_gross_pnl_usdt", 0.0)),
        "leverage": int(_num(getattr(snapshot, "leverage", 0), 0)),
        "opened_at": _iso(getattr(snapshot, "timestamp", "")),
        "terminal_at": _iso(terminal_at or datetime.now()),
        "exit_price": _num(exit_price),
        "exit_reason": str(exit_reason or ""),
        "state": state,
        "revision": 1,
        "snapshot_hash": "",
        "signal_type": str(getattr(snapshot, "signal_type", "") or ""),
        "trace_id": str(getattr(snapshot, "trace_id", "") or ""),
    }
    return replace_snapshot(TerminalPositionSnapshot(**data))


class LedgerSnapshotStore:
    """Additive SQLite store; never updates or overwrites an existing snapshot."""

    def __init__(self, storage: Any):
        self._storage = storage

    @staticmethod
    def ensure_schema(conn: Any) -> None:
        conn.execute(text(_CREATE_SQL))
        conn.execute(text(_CREATE_INDEX_SQL))

    def load(self, record_id: str) -> Optional[TerminalPositionSnapshot]:
        if not record_id:
            return None
        conn = self._storage.get_connection()
        try:
            row = conn.execute(text(_SELECT_SQL), {"record_id": str(record_id)}).mappings().first()
        finally:
            conn.close()
        if not row:
            return None
        data = dict(row)
        data["remaining_quantity"] = data.get("remaining_quantity", 0.0)
        snap = snapshot_from_dict({
            "record_id": data.get("record_id"),
            "symbol": data.get("symbol"),
            "strategy_name": data.get("strategy_name"),
            "direction": data.get("direction"),
            "quantity": data.get("remaining_quantity"),
            "closed_quantity": data.get("closed_quantity"),
            "avg_cost": data.get("avg_cost"),
            "entry_fee": data.get("entry_fee"),
            "total_fees": data.get("exit_fees"),
            "realized_pnl_usdt": data.get("realized_pnl"),
            "gross_pnl_usdt": data.get("gross_pnl"),
            "leverage": data.get("leverage"),
            "opened_at": data.get("opened_at"),
            "terminal_at": data.get("terminal_at"),
            "exit_price": data.get("last_exit_price"),
            "exit_reason": data.get("last_exit_reason"),
            "state": data.get("state"),
            "revision": data.get("revision"),
            "snapshot_hash": data.get("snapshot_hash"),
            "signal_type": data.get("signal_type") or "",
            "trace_id": data.get("trace_id") or "",
        })
        verified = replace_snapshot(snap)
        if (verified.snapshot_hash != str(data.get("snapshot_hash") or "")
                or snap.snapshot_hash != verified.snapshot_hash):
            logger.error(f"r245 snapshot hash mismatch for {record_id}")
            return None
        return verified

    def save(self, snap: TerminalPositionSnapshot) -> str:
        """Insert immutable snapshot; return inserted/existing/conflict.

        An existing record with a different state/hash is never overwritten.
        Conflict is surfaced to the caller as a data-integrity error.
        """
        if not snap.record_id or not snap.symbol:
            raise ValueError("snapshot record_id and symbol are required")
        if snap.state not in ALLOWED_STATES:
            raise ValueError(f"unsupported lifecycle snapshot state: {snap.state}")
        existing = self.load(snap.record_id)
        if existing is not None:
            return "existing" if existing.snapshot_hash == snap.snapshot_hash else "conflict"
        now = time.time()
        payload = asdict(snap)
        payload["schema_version"] = SCHEMA_VERSION
        params = {
            "record_id": snap.record_id,
            "schema_version": SCHEMA_VERSION,
            "symbol": snap.symbol,
            "strategy_name": snap.strategy_name,
            "direction": snap.direction,
            "opened_at": snap.opened_at,
            "terminal_at": snap.terminal_at,
            "closed_quantity": snap.closed_quantity,
            "remaining_quantity": snap.quantity,
            "avg_cost": snap.avg_cost,
            "last_exit_price": snap.exit_price,
            "last_exit_reason": snap.exit_reason,
            "entry_fee": snap.entry_fee,
            "exit_fees": snap.total_fees,
            "realized_pnl": snap.realized_pnl_usdt,
            "gross_pnl": snap.gross_pnl_usdt,
            "leverage": snap.leverage,
            "state": snap.state,
            "revision": snap.revision,
            "signal_type": snap.signal_type,
            "trace_id": snap.trace_id,
            "snapshot_hash": snap.snapshot_hash,
            "payload_json": json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
            "created_at": now,
            "updated_at": now,
        }
        conn = self._storage.get_connection()
        try:
            cur = conn.execute(text(_INSERT_SQL), params)
            conn.commit()
            inserted = bool(getattr(cur, "rowcount", 0) == 1)
        finally:
            conn.close()
        if inserted:
            return "inserted"
        existing = self.load(snap.record_id)
        if existing is not None and existing.snapshot_hash == snap.snapshot_hash:
            return "existing"
        logger.error(f"r245 terminal snapshot conflict for {snap.record_id}")
        return "conflict"
