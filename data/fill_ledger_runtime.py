"""r228: 权威成交/账单 outbox 的应用器（挂接 TradeJournal）。

状态：pending → journal_applied → records_synced（终态），或 quarantined（只告警，
不写金融金额）。记录在副作用前写入 before/expected 快照；进程在任意一步崩溃后
可凭 DB 实际状态判定“已应用/未应用/部分应用”，已应用绝不二次记账。
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from loguru import logger

from data.trade_journal import QuantityOverclaimError
from data.fill_completeness import (
    audit_recent_closing_fills,
    pending_runtime_since_default,
)


def _loads(text: Any) -> Dict[str, Any]:
    try:
        value = json.loads(text or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _f(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _close_enough(a: float, b: float) -> bool:
    return math.isclose(_f(a), _f(b), rel_tol=1e-6, abs_tol=1e-7)


def _trade_view(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    return {
        "pnl_usdt": _f(row.get("pnl_usdt")), "fees": _f(row.get("fees")),
        "quantity": _f(row.get("quantity")), "exit_reason": str(row.get("exit_reason") or ""),
    }


def _record_view(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    return {
        "status": str(row.get("status") or ""), "quantity": _f(row.get("quantity")),
        "pnl": _f(row.get("pnl")), "fees": _f(row.get("fees")),
        "filled_price": _f(row.get("filled_price")), "exit_reason": str(row.get("exit_reason") or ""),
        "slippage_cost": _f(row.get("slippage_cost")),
        "funding_cost": _f(row.get("funding_cost")), "spread_cost": _f(row.get("spread_cost")),
    }


def _part_matches(current: Optional[Dict[str, Any]], target: Optional[Dict[str, Any]]) -> bool:
    if target is None:
        return current is None
    if not isinstance(current, dict):
        return False
    for key, want in target.items():
        have = current.get(key)
        if key in ("status", "exit_reason"):
            if str(have or "") != str(want or ""):
                return False
        elif not _close_enough(have, want):
            return False
    return True


def _state_matches(current: Dict[str, Any], target: Dict[str, Any]) -> bool:
    return (_part_matches(current.get("trade"), target.get("trade"))
            and _part_matches(current.get("record"), target.get("record")))


class FillLedgerRuntime:
    """把已认领的权威成交推进到 Journal/trades/trade_records。"""

    def __init__(self, ledger, journal):
        self.ledger = ledger
        self.journal = journal
        self.storage = getattr(journal, "sqlite_storage", None)
        self._locks: Dict[Tuple[int, str], asyncio.Lock] = {}
        # r245: only audit fills observed in this process's recent horizon; older
        # historical gaps belong to the explicit W4 recovery path.
        self._fill_audit_since_ms = pending_runtime_since_default()
        self._owner_token = f"r245:{uuid.uuid4().hex}"

    # ── 公共入口 ─────────────────────────────────────────────────────────
    def _lock_for(self, key: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        lock = self._locks.get((loop_id, key))
        if lock is None:
            lock = asyncio.Lock()
            self._locks[(loop_id, key)] = lock
        return lock

    _state_matches = staticmethod(_state_matches)

    async def resume(self, key: str) -> str:
        """幂等推进一个 outbox key；返回最新状态名。"""
        async with self._lock_for(key):
            owner = ""
            acquire = getattr(self.ledger, "acquire_lease", None)
            if callable(acquire):
                owner = f"{self._owner_token}:fill:{key}"
                if not acquire(f"fill:{key}", owner, 30.0):
                    return "busy"
            try:
                return await self._resume_leased(key)
            finally:
                if owner:
                    self.ledger.release_lease(f"fill:{key}", owner)

    async def _resume_leased(self, key: str) -> str:
        row = self.ledger.get(key)
        if not row:
            return "missing"
        status = str(row.get("status") or "")
        if status in ("applied", "records_synced", "quarantined"):
            return status
        payload = _loads(row.get("payload"))
        if payload.get("op") != "fill":
            return self._quarantine(key, "unknown_outbox_op",
                                    f"source={row.get('source')} op={payload.get('op')}",
                                    symbol=row.get("symbol", ""))
        if row.get("group_id"):
            return self._quarantine(key, "unexpected_group_fill",
                                    "fill outbox row must not carry group_id",
                                    symbol=row.get("symbol", ""))
        return await self._resume_fill(row, payload)

    async def _resume_group(self, group_id: str) -> str:
        owner = f"{self._owner_token}:group:{group_id}"
        lease_key = f"group:{group_id}"
        acquire = getattr(self.ledger, "acquire_lease", None)
        if callable(acquire) and not acquire(lease_key, owner, 30.0):
            return "busy"
        try:
            plan = self.ledger.get_group_plan(group_id)
            if plan is None:
                rows = self.ledger.get_rows_by_group(group_id)
                if rows and time.time() - min(_f(r.get("created_at")) for r in rows) > 60:
                    old_keys = []
                    for row in rows:
                        old_keys.append(row["claim_key"])
                        self.ledger.quarantine(
                            f"{row['claim_key']}:orphan_ghost_group",
                            symbol=str(row.get("symbol") or ""),
                            source=str(row.get("source") or "ghost_bill"),
                            reason="orphan_ghost_group_after_crash",
                            detail=f"group={group_id} status={row.get('status')}",
                            claim_key=row["claim_key"])
                    return "quarantined"
                return "waiting_plan"
            from data.ghost_bill_ledger import resume_ghost_group_plan
            result = await resume_ghost_group_plan(
                self.ledger, self.journal, self.storage, group_id)
            status = str(result.get("status") or "error")
            return "quarantined" if status == "quarantine" else status
        finally:
            if callable(acquire):
                self.ledger.release_lease(lease_key, owner)

    async def recover_all(self, limit: int = 500) -> Dict[str, Any]:
        """启动/周期重放：pending 或 journal_applied 的成交 outbox。"""
        outcomes: Dict[str, int] = {}
        processed = 0
        seen_groups = set()
        rows = self.ledger.list_outbox(("pending", "journal_applied"), limit=limit)
        for row in rows:
            key = row["claim_key"]
            if row.get("group_id"):
                group_id = str(row.get("group_id"))
                if group_id in seen_groups:
                    continue
                seen_groups.add(group_id)
                try:
                    status = await self._resume_group(group_id)
                except Exception as exc:
                    logger.error(f"r245 group resume error {group_id}: "
                                 f"{type(exc).__name__}: {exc}")
                    status = "error"
                if status == "waiting_plan":
                    continue
                outcomes[status] = outcomes.get(status, 0) + 1
                processed += 1
                continue
            payload = _loads(row.get("payload"))
            if payload.get("op") != "fill":
                continue
            try:
                status = await self.resume(key)
            except Exception as exc:  # 不让一条坏行阻断其他 outbox
                logger.error(f"r228 outbox resume error {key}: {type(exc).__name__}: {exc}")
                self.ledger.record_error(key, f"recover:{type(exc).__name__}:{exc}")
                status = "error"
            outcomes[status] = outcomes.get(status, 0) + 1
            processed += 1
        return {"processed": processed, "outcomes": outcomes}

    async def audit_recent_fills(self, limit: int = 100,
                                 fills: Optional[Any] = None,
                                 since_ms: Optional[int] = None) -> Dict[str, int]:
        """r245 W2: reconcile recent OKX closing fills against the claim ledger."""
        return await audit_recent_closing_fills(
            self, fills=fills, limit=limit, since_ms=since_ms)

    # ── 状态读取 ─────────────────────────────────────────────────────────
    def _read_db_state(self, record_id: str) -> Dict[str, Any]:
        from sqlalchemy import text

        trade = record = None
        if not record_id or self.storage is None:
            return {"trade": None, "record": None}
        conn = self.storage.get_connection()
        try:
            row = conn.execute(
                text("SELECT trade_id,pnl_usdt,fees,quantity,exit_reason FROM trades "
                     "WHERE trade_id=:tid"), {"tid": record_id}).mappings().first()
            if row:
                trade = dict(row)
            row = conn.execute(
                text("SELECT id,status,quantity,pnl,fees,filled_price,exit_reason,"
                     "slippage_cost,funding_cost,spread_cost FROM trade_records WHERE id=:rid"),
                {"rid": record_id}).mappings().first()
            if row:
                record = dict(row)
        finally:
            conn.close()
        return {"trade": _trade_view(trade), "record": _record_view(record)}

    @staticmethod
    def _resolve_open_record(storage, symbol: str, strategy_name: str) -> Optional[Dict[str, Any]]:
        if "grid" in str(strategy_name or "").lower():
            rec = storage.get_oldest_open_record(symbol, strategy_name)
            return rec or storage.get_oldest_open_record(symbol)
        rec = storage.get_latest_open_record(symbol, strategy_name)
        return rec or storage.get_latest_open_record(symbol)

    # ── pending：校验并应用一次 ─────────────────────────────────────────
    async def _resume_fill(self, row: Dict[str, Any], payload: Dict[str, Any]) -> str:
        key = row["claim_key"]
        status = str(row.get("status") or "")
        if status == "journal_applied":
            link = self.ledger.link_get(key)
            if not link:
                return self._quarantine(key, "journal_applied_without_link", "", row=row)
            return self._finish_records(row, link)
        link = self.ledger.link_get(key)
        if link and link.get("status") == "applying" and link.get("expect_json", "{}") != "{}":
            before = _loads(link.get("before_json"))
            expected = _loads(link.get("expect_json"))
            current = self._read_db_state(link.get("trade_id") or row.get("trade_record_id") or "")
            if _state_matches(current, expected):
                self.ledger.mark_journal_applied(
                    key, link.get("trade_id") or "", applied_qty=link.get("applied_qty", 0),
                    applied_gross=link.get("applied_gross", 0), applied_fee=link.get("applied_fee", 0),
                    applied_pnl=link.get("applied_pnl", 0))
                return self._finish_records(self.ledger.get(key) or row, link)
            trade_applied = _part_matches(current.get("trade"), expected.get("trade")) and not _part_matches(
                current.get("record"), expected.get("record"))
            if trade_applied and _part_matches(current.get("record"), before.get("record")):
                # 崩溃在 trades 已落、trade_records 未落之间：由 _finish_records 补齐记录。
                self.ledger.mark_journal_applied(
                    key, link.get("trade_id") or "", applied_qty=link.get("applied_qty", 0),
                    applied_gross=link.get("applied_gross", 0), applied_fee=link.get("applied_fee", 0),
                    applied_pnl=link.get("applied_pnl", 0))
                return self._finish_records(self.ledger.get(key) or row, link)
            if not _state_matches(current, before):
                return self._quarantine(key, "recovery_state_ambiguous",
                                        f"current={current} before={before} expected={expected}", row=row)
            # DB 仍是 before：上次执行未落盘，重新计算并应用。
            link = None
        return await self._apply_new_fill(row, payload, link)

    async def _apply_new_fill(self, row: Dict[str, Any], payload: Dict[str, Any],
                              link: Optional[Dict[str, Any]] = None) -> str:
        key = row["claim_key"]
        fill_data = copy.deepcopy(payload.get("fill_data") or {})
        symbol = str(fill_data.get("symbol") or row.get("symbol") or "")
        if not symbol or not fill_data:
            return self._quarantine(key, "missing_fill_payload", "", row=row)
        if self.journal is None or self.storage is None or not hasattr(self.journal, "_open_positions"):
            return self._quarantine(key, "journal_unavailable", "", row=row)
        snapshot = self.journal._open_positions.get(symbol)
        if snapshot is None:
            return self._quarantine(key, "no_journal_snapshot",
                                    f"{symbol} snapshot missing; refuse duplicate/unbacked write", row=row)
        strategy_name = str(fill_data.get("strategy_name") or snapshot.strategy_name or "")
        record = self._resolve_open_record(self.storage, symbol, strategy_name)
        if not record or not record.get("id"):
            return self._quarantine(key, "no_open_trade_record",
                                    f"{symbol} no open record; refuse duplicate/unbacked write", row=row)
        record_id = str(record["id"])
        qty = _f(row.get("coin_qty")) or _f(fill_data.get("quantity"))
        if qty <= 0:
            return self._quarantine(key, "nonpositive_coin_qty", f"qty={qty}", row=row)
        tol = max(1e-8, abs(_f(snapshot.quantity)) * 1e-6)
        if qty > _f(snapshot.quantity) + tol:
            return self._quarantine(key, "quantity_overclaim",
                                    f"claim_qty={qty:.10f} remaining={_f(snapshot.quantity):.10f}", row=row)
        before = self._read_db_state(record_id)
        expected, applied = self._expected_after(row, snapshot, record, fill_data, qty)
        if _state_matches(before, expected):
            self.ledger.prepare_link(key, trade_id=record_id, symbol=symbol, before=before,
                                     expected=expected, **applied)
            self.ledger.mark_journal_applied(key, record_id, **applied)
            return self._finish_records(self.ledger.get(key) or row, self.ledger.link_get(key) or {})

        self.ledger.prepare_link(key, trade_id=record_id, symbol=symbol, before=before,
                                 expected=expected, **applied)
        fill_copy = copy.deepcopy(fill_data)
        fill_copy["authoritative_fill"] = True
        fill_copy.setdefault("is_close", True)
        mem_before = self._mem_backup(symbol, record_id)
        try:
            await self.journal.record_fill(fill_copy)
        except QuantityOverclaimError as exc:
            self._restore_memory(symbol, record_id, mem_before)
            return self._quarantine(key, "journal_quantity_overclaim", str(exc), row=row)
        except Exception as exc:
            current = self._read_db_state(record_id)
            if _state_matches(current, expected):
                # 异常发生在落盘之后（例如事件发布）：状态已是期望值，按已应用推进。
                self.ledger.record_error(key, f"journal_exception_after_commit:{type(exc).__name__}:{exc}")
                self.ledger.mark_journal_applied(key, record_id, **applied)
                return self._finish_records(self.ledger.get(key) or row, self.ledger.link_get(key) or {})
            if _state_matches(current, before):
                # 异常发生在落盘之前：恢复内存快照，保持 pending 供幂等重试（不丢账）。
                self._restore_memory(symbol, record_id, mem_before)
                self.ledger.record_error(key, f"journal_exception_before_commit:{type(exc).__name__}:{exc}")
                logger.warning(f"r228 fill outbox pending after transient error {key}: {type(exc).__name__}: {exc}")
                return "pending"
            return self._quarantine(key, "journal_apply_exception",
                                    f"{type(exc).__name__}:{exc}", row=row)

        if fill_copy.get("quantity_overclaim"):
            self._restore_memory(symbol, record_id, mem_before)
            return self._quarantine(key, "journal_quantity_overclaim",
                                    str(fill_copy.get("quantity_overclaim_detail") or ""), row=row)
        current = self._read_db_state(record_id)
        if _state_matches(current, expected):
            self.ledger.mark_journal_applied(key, record_id, **applied)
            return self._finish_records(self.ledger.get(key) or row, self.ledger.link_get(key) or {})
        if _state_matches(current, before):
            # 没有落盘（或 record_fill 未进入权威同步）：保持 pending，待恢复重放。
            self.ledger.record_error(key, "journal_not_applied_state_unchanged")
            return "pending"
        return self._quarantine(key, "post_apply_state_mismatch",
                                f"current={current} expected={expected}", row=row)

    @staticmethod
    def _expected_after(row: Dict[str, Any], snapshot: Any, record: Dict[str, Any],
                        fill_data: Dict[str, Any], qty: float
                        ) -> Tuple[Dict[str, Any], Dict[str, float]]:
        fee = abs(_f(fill_data.get("fees")))
        price = _f(fill_data.get("price"))
        entry = _f(getattr(snapshot, "avg_cost", 0.0))
        gross = ((price - entry) * qty if str(getattr(snapshot, "direction", "")) == "long"
                 else (entry - price) * qty)
        net = gross - fee
        exp_pnl = _f(getattr(snapshot, "realized_pnl_usdt", 0.0)) + net
        exp_exit_fees = _f(getattr(snapshot, "total_fees", 0.0)) + fee
        exp_rec_fees = _f(getattr(snapshot, "entry_fee", 0.0)) + exp_exit_fees
        closed = _f(getattr(snapshot, "closed_quantity", 0.0)) + qty
        remaining = _f(getattr(snapshot, "quantity", 0.0)) - qty
        reason = str(fill_data.get("exit_reason") or "unknown")
        rec_view = _record_view(record) or {}
        rec_view.update({
            "pnl": exp_pnl, "fees": exp_rec_fees, "slippage_cost": 0.0,
            "funding_cost": 0.0, "spread_cost": 0.0,
        })
        if remaining <= max(1e-8, abs(_f(getattr(snapshot, "quantity", 0.0))) * 1e-6):
            rec_view.update({"status": "closed", "quantity": closed,
                             "filled_price": price, "exit_reason": reason})
        else:
            rec_view.update({"status": "open", "quantity": remaining})
        expected = {
            "trade": {"pnl_usdt": exp_pnl, "fees": exp_exit_fees,
                      "quantity": closed, "exit_reason": reason},
            "record": rec_view,
        }
        applied = {"applied_qty": qty, "applied_gross": gross, "applied_fee": fee,
                   "applied_pnl": net}
        return expected, applied

    # ── journal_applied → records_synced（含 records 崩溃补齐） ───────────
    def _finish_records(self, row: Dict[str, Any], link: Dict[str, Any]) -> str:
        key = row["claim_key"]
        record_id = str(link.get("trade_id") or row.get("trade_record_id") or "")
        if not record_id:
            return self._quarantine(key, "records_sync_missing_trade_id", "", row=row)
        expected = _loads(link.get("expect_json"))
        before = _loads(link.get("before_json"))
        if not expected:
            return self._quarantine(key, "records_sync_missing_expectation", "", row=row)
        current = self._read_db_state(record_id)
        if _state_matches(current, expected):
            self.ledger.mark_records_synced(key)
            return "records_synced"
        trade_ok = _part_matches(current.get("trade"), expected.get("trade"))
        record_known = (_part_matches(current.get("record"), before.get("record"))
                        or _part_matches(current.get("record"), expected.get("record")))
        if trade_ok and record_known and isinstance(expected.get("record"), dict):
            # trades 已到 expected，trade_records 仍在 before/未落：幂等补齐 records。
            try:
                upd = dict(expected["record"])
                if upd.get("status") == "closed":
                    from datetime import datetime
                    upd["close_time"] = datetime.now().isoformat()
                self.storage.update_trade_record(record_id, upd)
                current = self._read_db_state(record_id)
                if _state_matches(current, expected):
                    self.ledger.mark_records_synced(key)
                    return "records_synced"
            except Exception as exc:
                logger.error(f"r228 records repair failed {key}: {type(exc).__name__}: {exc}")
        return self._quarantine(key, "records_state_mismatch",
                                f"current={current} expected={expected}", row=row)

    # ── 故障恢复辅助 ─────────────────────────────────────────────────────
    def _mem_backup(self, symbol: str, record_id: str) -> Dict[str, Any]:
        j = self.journal
        return {
            "snapshot": copy.deepcopy(getattr(j, "_open_positions", {}).get(symbol)),
            "trade": copy.deepcopy(getattr(j, "_trades", {}).get(record_id)),
            "counts": {k: getattr(j, k, 0) for k in (
                "_realized_pnl", "_current_equity", "_total_fees_paid", "_wins", "_losses")},
            "used_capital": copy.deepcopy(getattr(j, "_strategy_used_capital", {})),
        }

    def _restore_memory(self, symbol: str, record_id: str, backup: Dict[str, Any]) -> None:
        j = self.journal
        try:
            snap = backup.get("snapshot")
            if snap is None:
                getattr(j, "_open_positions", {}).pop(symbol, None)
            else:
                j._open_positions[symbol] = snap
            trade = backup.get("trade")
            if trade is None:
                getattr(j, "_trades", {}).pop(record_id, None)
            else:
                j._trades[record_id] = trade
            for k, v in (backup.get("counts") or {}).items():
                setattr(j, k, v)
            if isinstance(getattr(j, "_strategy_used_capital", None), dict):
                j._strategy_used_capital.clear()
                j._strategy_used_capital.update(backup.get("used_capital") or {})
        except Exception as exc:
            logger.error(f"r228 journal memory restore skipped: {type(exc).__name__}: {exc}")

    def _handle_apply_exception(self, key: str, row: Dict[str, Any], record_id: str, symbol: str,
                                before: Dict[str, Any], expected: Dict[str, Any],
                                mem_before: Dict[str, Any], exc: Exception) -> None:
        try:
            current = self._read_db_state(record_id)
            if _state_matches(current, before):
                self._restore_memory(symbol, record_id, mem_before)
                self.ledger.record_error(key, f"journal_exception_before_commit:{type(exc).__name__}:{exc}")
            elif _state_matches(current, expected):
                self.ledger.record_error(key, f"journal_exception_after_commit:{type(exc).__name__}:{exc}")
            else:
                logger.error(f"r228 ambiguous post-exception state {key}: {type(exc).__name__}: {exc}")
        except Exception as inner:
            logger.error(f"r228 exception-state check failed {key}: {inner}")

    def _quarantine(self, key: str, reason: str, detail: str,
                    row: Optional[Dict[str, Any]] = None,
                    symbol: str = "") -> str:
        row = row or self.ledger.get(key) or {}
        symbol = symbol or str(row.get("symbol") or "")
        source = str(row.get("source") or "fill")
        qkey = f"{key}:{reason}"
        try:
            self.ledger.quarantine(qkey, symbol=symbol, source=source, reason=reason,
                                   detail=detail, claim_key=key)
        except Exception as exc:
            logger.error(f"r228 ledger quarantine write failed {key}: {exc}")
        logger.error(f"r228 LEDGER QUARANTINE [{reason}] {symbol} {key}: {detail[:600]}")
        return "quarantined"
