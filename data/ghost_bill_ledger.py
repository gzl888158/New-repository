"""r228: ghost-bill 回填接入持久幂等 ledger。

核心语义：
- 每个匹配到的 OKX 账单先按唯一 key / ordId 查 ledger；
- 已 applied 的账单只做状态收口（零增量），未 applied 的才进入 Journal；
- 混合组只追加未入账差额；任何歧义（挂起中的同单、已记到别的记录、数量/金额
  对不上 Journal 剩余）一律 quarantine 只告警，不改金额。
"""
from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from loguru import logger

from data.fill_ledger import fill_fact_kind, okx_bill_key
from data.trade_journal import QuantityOverclaimError


def _f(v: Any) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _close(a: float, b: float) -> bool:
    return math.isclose(_f(a), _f(b), rel_tol=1e-6, abs_tol=1e-7)


def _raw_bill(candidate: Sequence[Any]) -> Optional[Dict[str, Any]]:
    if len(candidate) > 7 and isinstance(candidate[7], dict):
        return candidate[7]
    return None


def bill_identity(candidate: Sequence[Any]) -> tuple:
    """返回 (ledger key, ordId)。生产候选尾部带原始 bill；旧 7 元组退化为稳定字段键。"""
    raw = _raw_bill(candidate)
    if raw is not None:
        return okx_bill_key(raw), str(raw.get("ordId") or raw.get("ord_id") or "")
    inst, _close_side, dt, pnl, fee, _px, sz = candidate[:7]
    ts = int(dt.timestamp() * 1000) if hasattr(dt, "timestamp") else 0
    key = (f"ghost_tuple:{inst}:{ts}:{_f(pnl):.12g}:{_f(fee):.12g}:{_f(sz):.12g}")
    return key, ""


def candidate_covered_by_ledger(ledger, candidate: Sequence[Any]) -> bool:
    """r228：该账单是否已在 ledger（唯一 key 或同 ordId）出现过（任何状态都算已覆盖）。"""
    key, ord_id = bill_identity(candidate)
    if ledger.get(key) is not None:
        return True
    if ord_id:
        return bool(ledger.get_rows_by_ord(str(candidate[0]), ord_id))
    return False


def _row_trade_id(ledger, row: Dict[str, Any]) -> str:
    rid = str(row.get("applied_trade_id") or "")
    if not rid:
        link = ledger.link_get(row.get("claim_key", ""))
        if link:
            rid = str(link.get("trade_id") or "")
    return rid


def _bucket_existing_row(plan: Dict[str, Any], idx: int, ledger, row: Dict[str, Any],
                         record_id: str) -> None:
    status = str(row.get("status") or "")
    if status in ("applied", "records_synced"):
        rid = _row_trade_id(ledger, row)
        plan["applied_for_this" if rid == str(record_id) else "applied_for_other"].append(idx)
    elif status == "quarantined":
        plan["quarantined"].append(idx)
    else:
        plan["pending"].append(idx)


def classify_matched_bills(ledger, record_id: str, symbol: str,
                           candidates: Sequence[Any], indices: Sequence[int]) -> Dict[str, Any]:
    """把已匹配的账单分成 applied_for_this/unapplied/pending/conflict 等桶。"""
    plan = {"applied_for_this": [], "applied_for_other": [], "unapplied": [],
            "pending": [], "quarantined": [], "duplicate": [], "indices": list(indices)}
    seen = set()
    for idx in indices:
        candidate = candidates[idx]
        key, ord_id = bill_identity(candidate)
        if key in seen:
            plan["duplicate"].append(idx)
            continue
        seen.add(key)
        row = ledger.get(key)
        if row is not None:
            _bucket_existing_row(plan, idx, ledger, row, record_id)
            continue
        # 同订单（ordId）的 aggregate 由 algo/order_tracking 建行，覆盖整单；
        # detail 行（ghost_bill/fills）可同 ordId 多笔，只按 tradeId/key 判同一笔。
        if ord_id:
            rows = ledger.get_rows_by_ord(symbol, ord_id)
            if rows:
                aggregates = [r for r in rows
                              if fill_fact_kind(r.get("source", "")) == "aggregate"]
                details = [r for r in rows
                           if fill_fact_kind(r.get("source", "")) == "detail"]
                raw = _raw_bill(candidate) or {}
                trade_id = str(raw.get("tradeId") or raw.get("trade_id") or "")
                same_fill = next(
                    (r for r in details
                     if trade_id and str(r.get("trade_id") or "") == trade_id), None)
                if same_fill is not None:
                    _bucket_existing_row(plan, idx, ledger, same_fill, record_id)
                elif aggregates:
                    terminal = [r for r in aggregates
                                if r.get("status") in ("applied", "records_synced")]
                    active = [r for r in aggregates
                              if r.get("status") in ("pending", "journal_applied")]
                    bad = [r for r in aggregates if r.get("status") == "quarantined"]
                    rids = {_row_trade_id(ledger, r) for r in terminal}
                    if terminal and active:
                        plan["pending"].append(idx)
                    elif active:
                        plan["pending"].append(idx)
                    elif terminal:
                        if rids == {str(record_id)} or (
                                str(record_id) in rids and len(rids) == 1):
                            plan["applied_for_this"].append(idx)
                        else:
                            plan["applied_for_other"].append(idx)
                    elif bad:
                        plan["quarantined"].append(idx)
                    else:
                        plan["unapplied"].append(idx)
                else:
                    plan["unapplied"].append(idx)
            else:
                plan["unapplied"].append(idx)
        else:
            plan["unapplied"].append(idx)
    return plan


def _quarantine(ledger, rec: Dict[str, Any], reason: str, detail: str,
                keys: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    rid = str(rec.get("id") or "")
    keys = list(keys or [])
    try:
        if keys:
            for key in keys:
                ledger.quarantine(f"{key}:{reason}", symbol=str(rec.get("symbol") or ""),
                                  source="ghost_bill", reason=reason, detail=detail,
                                  claim_key=key)
        else:
            ledger.quarantine(f"ghost:{rid}:{reason}", symbol=str(rec.get("symbol") or ""),
                              source="ghost_bill", reason=reason, detail=detail)
    except Exception as exc:
        logger.error(f"r228 ghost quarantine write failed for {rid}: {exc}")
    logger.error(f"r228 GHOST QUARANTINE [{reason}] {rec.get('symbol')} {rid}: {detail[:700]}")
    return {"status": "quarantine", "reason": reason, "detail": detail}


def _validate_snapshot(rec: Dict[str, Any], snapshot: Any) -> Optional[str]:
    if snapshot is None:
        return "journal_snapshot_missing"
    tol = max(1e-8, abs(_f(rec.get("quantity"))) * 1e-6)
    if abs(_f(rec.get("quantity")) - _f(snapshot.quantity)) > tol:
        return "record_journal_quantity_mismatch"
    if not _close(rec.get("pnl"), snapshot.realized_pnl_usdt):
        return "record_journal_pnl_mismatch"
    snap_fees = _f(snapshot.entry_fee) + _f(snapshot.total_fees)
    if not _close(rec.get("fees"), snap_fees):
        return "record_journal_fees_mismatch"
    return None


def _validate_terminal_snapshot(rec: Dict[str, Any], snapshot: Any) -> Optional[str]:
    """A terminal snapshot can only zero-cover a closed record with identical totals."""
    if str(rec.get("status") or "").lower() != "closed":
        return "terminal_record_not_closed"
    tol = max(1e-8, abs(_f(getattr(snapshot, "closed_quantity", 0.0))) * 1e-6)
    if abs(_f(rec.get("quantity")) - _f(getattr(snapshot, "closed_quantity", 0.0))) > tol:
        return "terminal_record_quantity_mismatch"
    if not _close(rec.get("pnl"), getattr(snapshot, "realized_pnl_usdt", 0.0)):
        return "terminal_record_pnl_mismatch"
    snap_fees = _f(getattr(snapshot, "entry_fee", 0.0)) + _f(getattr(snapshot, "total_fees", 0.0))
    if not _close(rec.get("fees"), snap_fees):
        return "terminal_record_fees_mismatch"
    rec_reason = str(rec.get("exit_reason") or "")
    snap_reason = str(getattr(snapshot, "exit_reason", "") or "")
    if snap_reason and rec_reason != snap_reason:
        return "terminal_record_exit_reason_mismatch"
    return None


def _resolve_snapshot(journal: Any, symbol: str, record_id: str):
    """Prefer record-id-scoped snapshot; fall back only to legacy memory lookup."""
    resolver = getattr(journal, "resolve_position_snapshot", None)
    if callable(resolver):
        try:
            return resolver(symbol, record_id)
        except Exception as exc:
            logger.error(f"r245 journal snapshot resolve failed {record_id}: {exc}")
            return None, "error"
    snap = getattr(journal, "_open_positions", {}).get(symbol)
    return snap, ("open" if snap is not None else "missing")


def _record_updates_for_snapshot(rec: Dict[str, Any], snapshot: Any, *, price: float,
                                 exit_reason: str, close: bool) -> Dict[str, Any]:
    pnl = _f(snapshot.realized_pnl_usdt)
    updates: Dict[str, Any] = {"pnl": pnl,
                               "fees": _f(snapshot.entry_fee) + _f(snapshot.total_fees)}
    if close:
        updates.update({"status": "closed", "quantity": _f(snapshot.closed_quantity),
                        "close_time": datetime.now().isoformat(), "exit_reason": exit_reason})
        if price > 0:
            updates["filled_price"] = price
        margin = _f(rec.get("margin"))
        if margin > 0:
            updates["pnl_percent"] = pnl / margin * 100.0
    else:
        updates["quantity"] = _f(snapshot.quantity)
    return updates


async def _zero_increment_close(ledger, journal, storage, rec: Dict[str, Any], snapshot: Any,
                                price: float) -> Dict[str, Any]:
    symbol = str(rec.get("symbol") or "")
    exit_reason = "recovered_close"
    qty = _f(snapshot.quantity)
    try:
        moved = await journal.record_external_close(
            symbol, exit_price=price or _f(snapshot.avg_cost), quantity=qty, fees=0.0,
            pnl_usdt=0.0, gross_pnl_usdt=0.0, exit_reason=exit_reason,
            trace_id=str(rec.get("trace_id") or ""))
    except Exception as exc:
        return _quarantine(ledger, rec, "zero_finalize_failed", f"{type(exc).__name__}: {exc}")
    if not moved:
        return _quarantine(ledger, rec, "zero_finalize_failed", "journal returned falsy")
    still_open = getattr(journal, "_open_positions", {}).get(symbol)
    is_flat = still_open is None or _f(getattr(still_open, "quantity", 0)) <= 1e-8
    if not is_flat:
        return _quarantine(ledger, rec, "zero_finalize_not_flat", f"remaining={snapshot.quantity}")
    upd = _record_updates_for_snapshot(rec, snapshot, price=price, exit_reason=exit_reason,
                                       close=True)
    try:
        ok = storage.update_trade_record(rec["id"], upd)
    except Exception as exc:
        return _quarantine(ledger, rec, "zero_finalize_record_failed",
                           f"{type(exc).__name__}: {exc}")
    if not ok:
        return _quarantine(ledger, rec, "zero_finalize_record_failed", "update_trade_record false")
    return {"status": "covered", "delta_pnl": 0.0, "delta_fee": 0.0, "delta_gross": 0.0,
            "delta_qty": 0.0}


async def _apply_delta_group(ledger, journal, storage, rec: Dict[str, Any], snapshot: Any,
                             symbol: str, candidates: Sequence[Any], plan: Dict[str, Any],
                             rate: float) -> Dict[str, Any]:
    indices = list(plan["unapplied"])
    raw_bills = [_raw_bill(candidates[i]) for i in indices]
    total_sz = sum(_f(candidates[i][6]) for i in indices)
    if rate <= 0 or not math.isfinite(rate) or total_sz <= 0:
        return _quarantine(ledger, rec, "contract_conversion_unavailable",
                           f"rate={rate} total_sz={total_sz}")
    delta_qty = total_sz / rate
    remaining = _f(snapshot.quantity)
    tol = max(1e-8, abs(remaining) * 1e-6)
    if delta_qty > remaining + tol:
        return _quarantine(ledger, rec, "quantity_overclaim",
                           f"delta_coins={delta_qty:.10f} remaining={remaining:.10f}")
    delta_gross = sum(_f(candidates[i][3]) for i in indices)
    delta_fee_signed = sum(_f(candidates[i][4]) for i in indices)
    delta_net = delta_gross + delta_fee_signed
    delta_fee_abs = abs(delta_fee_signed)
    px = (sum(_f(candidates[i][5]) * _f(candidates[i][6]) for i in indices) / total_sz
          if total_sz > 0 else 0.0)
    group_id = f"ghost:{rec['id']}:{uuid.uuid4().hex[:12]}"
    common = {"op": "ghost_delta", "record_id": str(rec.get("id") or ""),
              "group_id": group_id, "delta_qty": delta_qty, "delta_pnl": delta_net,
              "delta_gross": delta_gross, "delta_fee": delta_fee_abs, "exit_price": px}
    entries: List[Dict[str, Any]] = []
    for idx in indices:
        c = candidates[idx]
        raw = _raw_bill(c)
        key, ord_id = bill_identity(c)
        entries.append({
            "claim_key": key, "symbol": symbol, "ord_id": ord_id,
            "trade_id": str((raw or {}).get("tradeId") or ""),
            "bill_ts_ms": int(_f((raw or {}).get("ts")) or c[2].timestamp() * 1000),
            "gross": _f(c[3]), "fee": abs(_f(c[4])), "size": _f(c[6]), "px": _f(c[5]),
            "coin_qty": _f(c[6]) / rate, "payload": common,
            "strategy_name": str(rec.get("strategy_name") or ""),
            "direction": str(rec.get("side") or ""), "exit_reason": "recovered_close",
            "trade_record_id": str(rec.get("id") or ""),
        })
    created, rows, conflict = ledger.enqueue_ghost_group(entries, group_id=group_id)
    if not created:
        return _quarantine(ledger, rec, "group_claim_conflict",
                           f"conflict={conflict} entries={[e['claim_key'] for e in entries]}")
    keys = [e["claim_key"] for e in entries]
    primary = keys[0]
    ledger.prepare_link(primary, trade_id=str(rec.get("id") or ""), symbol=symbol,
                        before={}, expected={}, applied_qty=delta_qty,
                        applied_gross=delta_gross, applied_fee=delta_fee_abs,
                        applied_pnl=delta_net)
    try:
        moved = await journal.record_external_close(
            symbol, exit_price=px or _f(snapshot.avg_cost), quantity=delta_qty,
            fees=delta_fee_abs, pnl_usdt=delta_net, gross_pnl_usdt=delta_gross,
            exit_reason="recovered_close", trace_id=str(rec.get("trace_id") or ""))
    except QuantityOverclaimError as exc:
        return _quarantine(ledger, rec, "journal_quantity_overclaim", str(exc), keys)
    except Exception as exc:
        return _quarantine(ledger, rec, "journal_apply_exception",
                           f"{type(exc).__name__}: {exc}", keys)
    if not moved:
        return _quarantine(ledger, rec, "journal_apply_failed", "record_external_close falsy", keys)
    closed = delta_qty >= remaining - max(1e-8, abs(remaining) * 1e-6)
    upd = _record_updates_for_snapshot(rec, snapshot, price=px, exit_reason="recovered_close",
                                       close=closed)
    try:
        ok = storage.update_trade_record(rec["id"], upd)
    except Exception as exc:
        ok = False
        logger.error(f"r228 ghost record update failed {rec.get('id')}: {exc}")
    if not ok:
        return _quarantine(ledger, rec, "record_sync_failed", "update_trade_record false", keys)
    # 先逐 key 进入 journal_applied，再统一进入 records_synced（可从断点重放）。
    for pos, (entry, row) in enumerate(zip(entries, rows)):
        if pos == 0:
            ledger.mark_journal_applied(primary, str(rec.get("id") or ""),
                                        applied_qty=delta_qty, applied_gross=delta_gross,
                                        applied_fee=delta_fee_abs, applied_pnl=delta_net)
        else:
            net_i = _f(entry["gross"]) - _f(entry["fee"])
            ledger.mark_journal_applied(entry["claim_key"], str(rec.get("id") or ""),
                                        applied_qty=_f(entry["coin_qty"]),
                                        applied_gross=_f(entry["gross"]),
                                        applied_fee=_f(entry["fee"]), applied_pnl=net_i)
    for key in keys:
        ledger.mark_records_synced(key)
    return {"status": "applied" if closed else "applied_partial",
            "delta_pnl": delta_net, "delta_fee": delta_fee_abs, "delta_gross": delta_gross,
            "delta_qty": delta_qty, "exit_price": px, "group_id": group_id,
            "ledger_keys": keys}


async def apply_ghost_bills_with_ledger(*, ledger, journal, storage, rec: Dict[str, Any],
                                        candidates: Sequence[Any], indices: Sequence[int],
                                        rate: float) -> Dict[str, Any]:
    """r228 ghost 回填主入口：返回 status=applied/covered/quarantine/skip。"""
    symbol = str(rec.get("symbol") or "")
    if journal is None or storage is None:
        return _quarantine(ledger, rec, "journal_unavailable", "")
    record_id = str(rec.get("id") or "")
    snapshot, snapshot_state = _resolve_snapshot(journal, symbol, record_id)
    plan = classify_matched_bills(ledger, str(rec.get("id") or ""), symbol, candidates, indices)
    plan_keys = [bill_identity(candidates[i])[0] for i in indices]
    if plan["duplicate"]:
        return _quarantine(ledger, rec, "duplicate_candidate_in_group",
                           f"duplicate indices={plan['duplicate']}")
    if plan["pending"]:
        return _quarantine(ledger, rec, "pending_ledger_conflict",
                           f"pending indices={plan['pending']}")
    if plan["quarantined"]:
        return _quarantine(ledger, rec, "bill_already_quarantined",
                           f"quarantined indices={plan['quarantined']}")
    if plan["applied_for_other"]:
        return _quarantine(ledger, rec, "applied_to_other_trade",
                           f"other indices={plan['applied_for_other']}")
    if snapshot is None:
        return _quarantine(ledger, rec, "journal_snapshot_missing", f"{symbol} no snapshot")
    if snapshot_state == "terminal":
        # r245: a full close destroyed the live snapshot in the old code. A durable
        # terminal snapshot now lets a late repeated bill be verified as a true
        # zero-increment no-op. New unapplied bills are never guessed onto a
        # terminal lifecycle here; they wait for the explicit recovery path.
        if plan["unapplied"]:
            return _quarantine(
                ledger, rec, "terminal_snapshot_has_unapplied_bills",
                f"unapplied indices={plan['unapplied']}; no amounts written")
        bad = _validate_terminal_snapshot(rec, snapshot)
        if bad:
            return _quarantine(
                ledger, rec, bad,
                f"record qty={rec.get('quantity')} pnl={rec.get('pnl')} fees={rec.get('fees')} "
                f"status={rec.get('status')} reason={rec.get('exit_reason')}; "
                f"snapshot closed_qty={_f(getattr(snapshot, 'closed_quantity', 0.0))} "
                f"pnl={_f(getattr(snapshot, 'realized_pnl_usdt', 0.0))} "
                f"fees={_f(getattr(snapshot, 'entry_fee', 0.0)) + _f(getattr(snapshot, 'total_fees', 0.0))} "
                f"reason={getattr(snapshot, 'exit_reason', '')}")
        return {"status": "covered", "delta_pnl": 0.0, "delta_fee": 0.0,
                "delta_gross": 0.0, "delta_qty": 0.0,
                "snapshot_state": "terminal"}
    if snapshot_state != "open":
        return _quarantine(ledger, rec, "journal_snapshot_not_terminal",
                           f"{symbol} snapshot_state={snapshot_state}")
    bad = _validate_snapshot(rec, snapshot)
    if bad:
        return _quarantine(ledger, rec, bad,
                           f"record qty={rec.get('quantity')} pnl={rec.get('pnl')} fees={rec.get('fees')} "
                           f"snap qty={_f(snapshot.quantity)} pnl={_f(snapshot.realized_pnl_usdt)} "
                           f"fees={_f(snapshot.entry_fee) + _f(snapshot.total_fees)}")

    if not plan["unapplied"]:
        # 匹配账单全部已入账：只做零增量状态收口。
        px = max((_f(candidates[i][5]) for i in indices), default=0.0)
        if _f(snapshot.quantity) <= 1e-8:
            return {"status": "skip", "reason": "already_flat"}
        # 无新增金额/成交：保留既有最终均价（若已写），避免用已入账旧账单价格覆盖。
        return await _zero_increment_close(
            ledger, journal, storage, rec, snapshot, _f(rec.get("filled_price")) or px)
    return await _apply_delta_group(ledger, journal, storage, rec, snapshot, symbol,
                                    candidates, plan, rate)
