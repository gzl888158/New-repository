"""r245 W2: authoritative fill normalization and closing-fill completeness sweep.

Reads OKX `/trade/fills` (via the injected client), converts contract size to
coin quantity, and compares each closing fill with the claim ledger before
claiming it. A missing leg is applied through the same FillLedgerRuntime outbox
as an ordinary fill; it is never synthesized from order-tracking estimates.

No claim is made for an already-closed lifecycle without a live snapshot or
terminal projection: that case is surfaced as an unresolved quarantine case for
the explicit recovery path (W4) instead of guessing amounts.
"""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from loguru import logger

from data.fill_ledger import fill_fact_kind
from kernel.exit_reason_attribution import resolve_algo_exit_reason
from kernel.r272_guards import exit_attribution_tag


RECOVERY_EXIT_REASON = "authoritative_fill_recovery"
# Exchange/local clock can put a genuine immediate close a few seconds before
# the journal snapshot is finalized. Anything older than this belongs to an
# earlier position lifecycle and must never be used to close the live snapshot.
_SNAPSHOT_CLOSE_TOLERANCE_MS = 5_000


def _f(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


@dataclass(frozen=True)
class ClosingFillFact:
    symbol: str
    ord_id: str
    trade_id: str
    bill_id: str
    ts_ms: int
    contracts: float
    coin_qty: float
    price: float
    gross_pnl: float
    fee: float
    fee_ccy: str
    side: str
    pos_side: str

    @property
    def claim_key(self) -> str:
        return f"okx_fill:{self.ord_id}:{self.trade_id}"


def normalize_okx_fill(raw: Dict[str, Any], okx_client: Any) -> Optional[ClosingFillFact]:
    """Normalize one OKX fills row to coin-denominated fact; None if malformed."""
    symbol = str(raw.get("instId") or raw.get("symbol") or "")
    ord_id = str(raw.get("ordId") or raw.get("ord_id") or "")
    trade_id = str(raw.get("tradeId") or raw.get("trade_id") or raw.get("ts") or "")
    contracts = _f(raw.get("fillSz") or raw.get("accFillSz") or 0.0)
    price = _f(raw.get("fillPx") or raw.get("avgPx") or 0.0)
    if not symbol or not ord_id or not trade_id or contracts <= 0 or price <= 0:
        return None
    coin_qty = contracts
    converter = getattr(okx_client, "contracts_to_coins", None)
    if callable(converter):
        try:
            coin_qty = float(converter(symbol, contracts))
        except Exception as exc:
            logger.warning(f"r245 fill completeness ctVal conversion failed {symbol}: {exc}")
            return None
    if not math.isfinite(coin_qty) or coin_qty <= 0:
        return None
    return ClosingFillFact(
        symbol=symbol, ord_id=ord_id, trade_id=trade_id,
        bill_id=str(raw.get("billId") or raw.get("bill_id") or ""),
        ts_ms=int(_f(raw.get("ts") or raw.get("fillTime") or 0)),
        contracts=contracts, coin_qty=coin_qty, price=price,
        gross_pnl=_f(raw.get("fillPnl") or raw.get("pnl") or 0.0),
        fee=abs(_f(raw.get("fee") or 0.0)),
        fee_ccy=str(raw.get("feeCcy") or ""),
        side=str(raw.get("side") or "").lower(),
        pos_side=str(raw.get("posSide") or raw.get("pos_side") or "").lower(),
    )


def _is_closing_side(position_direction: str, fill_side: str) -> bool:
    direction = str(position_direction or "").lower()
    side = str(fill_side or "").lower()
    return ((direction == "long" and side == "sell")
            or (direction == "short" and side == "buy"))


def _is_post_snapshot_closing_fill(snapshot: Any, fact: ClosingFillFact) -> bool:
    """r254: a closing fill must be at/after this position snapshot opened.

    Direction reversal is common (long closes then short opens seconds later).
    Fill history still contains the old long's BUY entry; for the new SHORT a
    BUY looks like a closing side. Without a lifecycle time boundary that old
    entry was applied as a close, removed the live snapshot, and the real exit
    fills were later quarantined as no_journal_snapshot.
    """
    started = getattr(snapshot, "timestamp", None)
    if not isinstance(started, datetime):
        return False  # fail closed: no opening boundary means no synthetic close
    try:
        started_ms = int(started.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return False
    return _is_closing_side(getattr(snapshot, "direction", ""), fact.side) and (
        fact.ts_ms >= started_ms - _SNAPSHOT_CLOSE_TOLERANCE_MS
    )


def _closing_like_without_snapshot(raw: Dict[str, Any], fact: ClosingFillFact) -> bool:
    """Without a live snapshot only nonzero closing PnL is safe evidence of a close."""
    return "fillPnl" in raw and abs(fact.gross_pnl) > 0.0


def _explicitly_external_fill(raw: Dict[str, Any]) -> bool:
    """r256: OKX UI/manual fills have an explicit empty clOrdId.

    Engine orders/algo children always carry a client id. Missing key is treated
    as unknown legacy fixture, not external. Never let an external operator fill
    close/account a bot snapshot or raise an engine ledger gap merely because
    the same symbol also has an engine position.
    """
    return "clOrdId" in raw and not str(raw.get("clOrdId") or "").strip()


def _fact_covered(ledger: Any, fact: ClosingFillFact) -> bool:
    """Exact key or an aggregate row for this order covers the fact."""
    row = ledger.get(fact.claim_key)
    if row is not None:
        return True
    rows = ledger.get_rows_by_ord(fact.symbol, fact.ord_id)
    if any(fill_fact_kind(r.get("source", "")) == "aggregate" for r in rows):
        return True
    return any(fill_fact_kind(r.get("source", "")) == "detail"
               and str(r.get("trade_id") or "") == fact.trade_id for r in rows)


def _build_fill_data(fact: ClosingFillFact, snapshot: Any,
                     exit_reason: str = RECOVERY_EXIT_REASON) -> Dict[str, Any]:
    return {
        "trade_id": fact.trade_id, "symbol": fact.symbol,
        "strategy_name": str(getattr(snapshot, "strategy_name", "") or ""),
        "direction": fact.side, "price": fact.price, "quantity": fact.coin_qty,
        "leverage": int(getattr(snapshot, "leverage", 1) or 1),
        "fees": fact.fee, "signal_type": RECOVERY_EXIT_REASON,
        "exit_reason": exit_reason, "authoritative_fill": True,
        "is_close": True, "trace_id": str(getattr(snapshot, "trace_id", "") or ""),
    }


def _record_gap(ledger: Any, fact: ClosingFillFact, detail: str) -> None:
    qkey = (f"fill_completeness:{fact.symbol}:{fact.ord_id}:"
            f"{fact.trade_id}:uncovered_closing_fill")
    try:
        ledger.quarantine(
            qkey, symbol=fact.symbol, source="fills",
            reason="uncovered_closing_fill_without_snapshot",
            detail=detail[:4000], claim_key="")
    except Exception as exc:
        logger.error(f"r245 fill completeness quarantine write failed {qkey}: {exc}")


async def audit_recent_closing_fills(runtime: Any, *, fills: Optional[Sequence[Dict[str, Any]]] = None,
                                     limit: int = 100,
                                     since_ms: Optional[int] = None) -> Dict[str, int]:
    """Idempotently find and apply closing fills missing from the ledger."""
    result = {"checked": 0, "covered": 0, "applied": 0, "pending": 0,
              "gaps": 0, "quarantined": 0, "invalid": 0, "skipped": 0,
              "entry_fee_mismatch": 0}
    journal = getattr(runtime, "journal", None)
    ledger = getattr(runtime, "ledger", None)
    if journal is None or ledger is None:
        return result
    if fills is None:
        client = getattr(journal, "_okx_client", None)
        getter = getattr(client, "get_fills", None)
        if not callable(getter):
            return result
        try:
            fills = await asyncio.to_thread(getter, limit=limit)
        except Exception as exc:
            logger.warning(f"r245 fill completeness get_fills failed: {type(exc).__name__}: {exc}")
            return result
        if fills is None:
            logger.warning("r245 fill completeness get_fills returned None (fail-closed skip)")
            return result
    if not fills:
        return result
    client = getattr(journal, "_okx_client", None)
    if since_ms is None:
        since_ms = int(getattr(runtime, "_fill_audit_since_ms", 0) or 0)
    raw_sorted = sorted(
        (r for r in fills if isinstance(r, dict)), key=lambda r: _f(r.get("ts"), 0.0))
    seen = set()
    exit_reason_cache: Dict[Any, str] = {}
    entry_fees: Dict[str, Dict[str, float]] = {}
    for raw in raw_sorted:
        fact = normalize_okx_fill(raw, client)
        if fact is None:
            result["invalid"] += 1
            continue
        if fact.claim_key in seen:
            result["skipped"] += 1
            continue
        seen.add(fact.claim_key)
        if since_ms and fact.ts_ms and fact.ts_ms < since_ms:
            result["skipped"] += 1
            continue
        if _explicitly_external_fill(raw):
            result["skipped"] += 1
            continue
        result["checked"] += 1
        snapshot = journal._open_positions.get(fact.symbol)
        closing = snapshot is not None and _is_post_snapshot_closing_fill(snapshot, fact)
        if snapshot is not None and not closing:
            # Entry/add-to-position fill: read-only fee audit, never re-open or add.
            same_record = fact.ord_id == str(getattr(snapshot, "record_id", "") or "")
            if same_record and fact.fee > 0:
                bucket = entry_fees.setdefault(snapshot.record_id, {"fee": 0.0})
                bucket["fee"] += fact.fee
            result["skipped"] += 1
            continue
        if _fact_covered(ledger, fact):
            result["covered"] += 1
            continue
        if snapshot is None:
            if not _closing_like_without_snapshot(raw, fact):
                result["skipped"] += 1
                continue
            detail = (
                f"{fact.symbol} ord={fact.ord_id} trade={fact.trade_id} "
                f"qty={fact.coin_qty:g} px={fact.price:g} gross={fact.gross_pnl:g} "
                f"fee={fact.fee:g} ts={fact.ts_ms}; no live snapshot and no ledger coverage")
            _record_gap(ledger, fact, detail)
            logger.error(f"r245 FILL GAP {detail}")
            result["gaps"] += 1
            continue
        if not closing:
            result["skipped"] += 1
            continue
        exit_reason = await asyncio.to_thread(
            resolve_algo_exit_reason, journal, fact.symbol, fact.ord_id,
            RECOVERY_EXIT_REASON, exit_reason_cache)
        fill_data = _build_fill_data(fact, snapshot, exit_reason=exit_reason)
        fill_data["exit_attribution"] = exit_attribution_tag(exit_reason)
        if fill_data["exit_attribution"] == "unresolved":
            # r272：未能归因到算法单/TP/SL 的恢复成交显式打标，避免与真实策略退出混淆。
            logger.warning(
                f"r272 exit attribution unresolved: {fact.symbol} ord={fact.ord_id} "
                f"trade={fact.trade_id} strategy={getattr(snapshot, 'strategy_name', '')}"
            )
        try:
            created, row = ledger.enqueue_claim(
                fact.claim_key, symbol=fact.symbol, source="fills",
                gross=fact.gross_pnl, fee=fact.fee, size=fact.contracts,
                px=fact.price, ord_id=fact.ord_id, trade_id=fact.trade_id,
                bill_ts_ms=fact.ts_ms, coin_qty=fact.coin_qty,
                payload={"op": "fill", "fill_data": fill_data},
                strategy_name=str(getattr(snapshot, "strategy_name", "") or ""),
                direction=fact.side, exit_reason=exit_reason)
        except Exception as exc:
            logger.error(f"r245 fill completeness claim failed {fact.claim_key}: "
                         f"{type(exc).__name__}: {exc}")
            result["pending"] += 1
            continue
        if not created:
            if row.get("_coverage_conflict"):
                result["pending"] += 1
                continue
            status = str(row.get("status") or "")
            if status in ("pending", "journal_applied"):
                result["pending"] += 1
                continue
            result["quarantined" if status == "quarantined" else "covered"] += 1
            continue
        try:
            status = await runtime.resume(fact.claim_key)
        except Exception as exc:
            logger.error(f"r245 fill completeness resume failed {fact.claim_key}: "
                         f"{type(exc).__name__}: {exc}")
            result["pending"] += 1
            continue
        if status in ("records_synced", "applied"):
            result["applied"] += 1
            logger.warning(
                f"r245 FILL COMPLETENESS recovered missing closing leg: "
                f"{fact.symbol} ord={fact.ord_id} trade={fact.trade_id} "
                f"qty={fact.coin_qty:g} gross={fact.gross_pnl:g} fee={fact.fee:g}")
        elif status == "quarantined":
            result["quarantined"] += 1
        else:
            result["pending"] += 1
    for record_id, bucket in entry_fees.items():
        snap = next((s for s in journal._open_positions.values()
                     if str(getattr(s, "record_id", "") or "") == str(record_id)), None)
        if snap is None:
            continue
        expected = _f(getattr(snap, "entry_fee", 0.0))
        tol = max(1e-7, abs(expected) * 1e-6)
        if abs(bucket["fee"] - expected) > tol:
            result["entry_fee_mismatch"] += 1
            logger.warning(
                f"r245 entry fee observation mismatch {snap.symbol} record={record_id}: "
                f"fills_fee={bucket['fee']:.10f} snapshot_entry_fee={expected:.10f}")
    return result


def pending_runtime_since_default() -> int:
    """Runtime default audit horizon: recent 15 minutes at process start."""
    return int((time.time() - 15 * 60) * 1000)
