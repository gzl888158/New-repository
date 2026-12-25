"""O3/r174: 判 ghost_close 之前先用平仓账单回填真实 pnl，并收口账本。

根因：本地先写 open 记录、交易所侧已平仓时，对账先落 pnl=0 的 ghost_close，
15 分钟后 PnLReconciler 再用账单回填成 recovered_close——归因两段跳、绩效统计错乱。
本模块在写入 ghost_close 前匹配近期平仓账单：命中即按净额累加已有部分平仓值
（exit_reason=recovered_close），并优先收口 journal 的 trades 聚合行；
未命中才保留已有累计值落 ghost_close，交由 PnLReconciler 兜底。
账单匹配语义复用 kernel/pnl_bill_matching（与 PnLReconciler 同一套口径）。
"""
import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loguru import logger

from kernel.pnl_bill_matching import (
    TIME_BUFFER,
    build_bill_candidates,
    build_bill_candidates_with_raw,
    build_updates,
    contracts_per_coin,
    finite as _finite,
    match_bills,
)
from data.ghost_bill_ledger import apply_ghost_bills_with_ledger
from kernel.exit_reason_attribution import resolve_bill_exit_reason

BILL_CACHE_TTL_SEC = 120
BILL_MAX_PAGES = 3


class GhostBillBackfillMixin:
    """幽灵判定前置的账单回填与关闭写入（O3/r174）。"""

    async def _close_ghosts_with_bill_backfill(self, ghost_groups: Dict[str, List[Dict[str, Any]]]) -> int:
        """按组关闭幽灵记录：能匹配真实平仓账单的先累加真实 pnl，否则保留已有值落 ghost_close。"""
        if not ghost_groups:
            # r229: OrderExecutor reconciliation calls this every cycle even when no ghost
            # exists; old min(empty) fell into the debug "lookup skipped" noise path.
            return 0
        candidates: List[Any] = []
        try:
            lower_dt = min((r.get("create_time") or datetime.now())
                           for recs in ghost_groups.values() for r in recs)
            candidates = await self._load_recent_close_bills(lower_dt)
        except Exception as e:
            logger.debug(f"Ghost bill backfill lookup skipped: {e}")
        # 跨 reconcile 轮次的 bill 去重：同一笔 OKX 平仓账单只能回填给一条 open 记录。
        # Candidate 无 bill_id，用 (symbol, dt, pnl, fee) 作为唯一键；已消费的 bill 存入
        # self._consumed_ghost_bill_keys，避免不同轮次/不同 open 记录重复匹配同一笔 bill
        # （历史事故：SUI -9.55 USDT 被回填 3 次 → 虚增亏损 -17.29 USDT）。
        consumed_persistent: set = getattr(self, "_consumed_ghost_bill_keys", None)
        if consumed_persistent is None:
            consumed_persistent = set()
            self._consumed_ghost_bill_keys = consumed_persistent
        consumed: set = set()
        ghost_closed = recovered = quarantined = 0
        reason_cache: Dict[Any, str] = {}
        ledger = self._get_ghost_fill_ledger()
        for key, recs in ghost_groups.items():
            for rec in recs:
                matched = None
                if ledger is not None:
                    fresh = self._fresh_ghost_record(rec)
                    if fresh is None:
                        continue
                    rec = fresh
                target_sz = await self._bill_size_target(
                    rec.get("symbol", ""), _finite(rec.get("quantity", 0), 0.0))
                if candidates:
                    matched = self._match_ghost_bill(
                        rec, key.rsplit(":", 1)[-1], candidates, consumed, consumed_persistent,
                        target_sz=target_sz,
                    )
                if matched:
                    bill_updates, bill_gross, bill_fee, bill_px, _n_bills, matched_indices = matched
                    exit_reason = await asyncio.to_thread(
                        resolve_bill_exit_reason, getattr(self, "okx_client", None),
                        str(rec.get("symbol") or ""), candidates, matched_indices,
                        str(bill_updates.get("exit_reason") or "recovered_close"), reason_cache)
                    if ledger is not None:
                        _qty = _finite(rec.get("quantity", 0), 0.0)
                        rate = (target_sz / _qty) if target_sz and _qty > 0 else 0.0
                        try:
                            _res = await apply_ghost_bills_with_ledger(
                                ledger=ledger, journal=getattr(self, "_trade_journal", None),
                                storage=self.sqlite_storage, rec=rec, candidates=candidates,
                                indices=matched_indices, rate=rate, exit_reason=exit_reason)
                        except Exception as _ledger_err:
                            logger.error(f"r228 ghost ledger apply exception: {type(_ledger_err).__name__}: {_ledger_err}")
                            _res = {"status": "quarantine", "reason": "ghost_ledger_exception",
                                    "detail": str(_ledger_err)}
                        if _res.get("status") in ("applied", "covered"):
                            recovered += 1
                            logger.info(
                                f"r228 ghost ledger {'zero' if _res.get('status') == 'covered' else 'delta'}: "
                                f"{rec.get('symbol')} {str(rec.get('id', ''))[:16]}... "
                                f"delta_pnl={_res.get('delta_pnl', 0.0):.8f} "
                                f"delta_fee={_res.get('delta_fee', 0.0):.8f} "
                                f"delta_qty={_res.get('delta_qty', 0.0):.8f}")
                        elif _res.get("status") == "quarantine":
                            quarantined += 1
                            await self._notify_ghost_quarantine(rec, _res)
                        continue
                    bill_net = _finite(bill_updates.get("pnl"), 0.0)
                    # r224: ghost候选来自扫描开始时的open快照。若期间r218/algo权威部分平已经
                    # 更新了同id记录，绝不能用旧快照的pnl/fees再加整组bills（会把已入账的SL
                    # 再计一次）。请求的账单已在本轮由_match_ghost_bill标记消费，故只无增量收口
                    # journal剩余并把最新DB累计原样保留，不重写金额。
                    fresh = None
                    try:
                        checked = getattr(self.sqlite_storage, "get_trade_records_checked", None)
                        if checked is not None:
                            records, read_err = checked(symbol=rec.get("symbol", ""), limit=200)
                            if read_err:
                                logger.warning(f"r224 ghost fresh record read failed: {read_err}")
                            else:
                                fresh = next((r for r in (records or [])
                                              if str(r.get("id")) == str(rec.get("id"))), None)
                    except Exception as read_exc:
                        logger.warning(f"r224 ghost fresh record read failed: {read_exc}")
                    if fresh is not None and fresh.get("status") == "closed":
                        logger.info(f"r224 ghost skipped already-closed {rec.get('symbol')} {rec.get('id')}")
                        continue
                    if fresh is not None:
                        changed = any(
                            abs(_finite(fresh.get(k, 0), 0.0) - _finite(rec.get(k, 0), 0.0)) > 1e-9
                            for k in ("pnl", "fees", "quantity", "filled_price")
                        )
                        if changed:
                            logger.warning(
                                f"r224 ghost stale snapshot detected {rec.get('symbol')} {rec.get('id')}: "
                                f"keep latest DB pnl={_finite(fresh.get('pnl', 0), 0.0):.6f} "
                                f"fees={_finite(fresh.get('fees', 0), 0.0):.6f}; skip bill accumulation"
                            )
                            # 关闭journal剩余量，但本段增量全部为零；金额沿用最新权威record。
                            await self._writeback_ghost_journal(
                                rec, bill_px, 0.0, 0.0, 0.0, exit_reason)
                            fresh_pnl = _finite(fresh.get("pnl", 0), 0.0)
                            margin = _finite(fresh.get("margin", 0), 0.0)
                            updates = {
                                "status": "closed", "pnl": fresh_pnl,
                                "fees": _finite(fresh.get("fees", 0), 0.0),
                                "close_time": datetime.now().isoformat(),
                                "exit_reason": exit_reason,
                            }
                            if margin > 0:
                                updates["pnl_percent"] = fresh_pnl / margin * 100.0
                            if fresh.get("filled_price"):
                                updates["filled_price"] = fresh["filled_price"]
                            self.sqlite_storage.update_trade_record(rec.get("id"), updates)
                            recovered += 1
                            continue
                    # 先收口 journal（此时 trade_records 必须仍是 open，stable trade_id
                    # 才取得到），再累加写回 trade_records；顺序反了会写出第二条 trades。
                    await self._writeback_ghost_journal(
                        rec, bill_px, abs(bill_fee), bill_net, bill_gross, exit_reason)
                    existing_pnl = _finite(rec.get("pnl", 0), 0.0)
                    existing_fees = _finite(rec.get("fees", 0), 0.0)
                    accumulated_pnl = existing_pnl + bill_net
                    accumulated_fees = existing_fees + abs(bill_fee)
                    updates: Dict[str, Any] = {
                        "status": "closed",
                        "pnl": accumulated_pnl,
                        "fees": accumulated_fees,
                    }
                    # 与 r173 algo 全平回写同口径：保证金口径百分比，
                    # 否则 record 会停在部分平仓时的旧值，绩效统计继续失真。
                    margin = _finite(rec.get("margin", 0), 0.0)
                    if margin > 0:
                        updates["pnl_percent"] = accumulated_pnl / margin * 100
                    for field in ("close_time", "filled_price"):
                        if bill_updates.get(field):
                            updates[field] = bill_updates[field]
                    updates["exit_reason"] = exit_reason
                    # 账单的 slippage_cost 只是本段价差，不是新增滑点；累计成本
                    # 已由历史部分平仓写入，重复叠加会二次扣减净额。
                    self.sqlite_storage.update_trade_record(rec.get("id"), updates)
                    logger.info(
                        f"Ghost close accumulated: {rec.get('symbol')} "
                        f"{str(rec.get('id', ''))[:16]}... pnl {existing_pnl:.4f} + "
                        f"{bill_net:.4f} = {accumulated_pnl:.4f}, "
                        f"fees {existing_fees:.4f} + {abs(bill_fee):.4f} = "
                        f"{accumulated_fees:.4f}"
                    )
                    recovered += 1
                    continue
                # 无账单兜底：不得把已有部分平仓损益/费用清零；pnl 保持累计值，
                # 交给 PnLReconciler 后续用账单校正。
                await self._writeback_ghost_journal(
                    rec, _finite(rec.get("filled_price") or rec.get("price"), 0.0),
                    0.0, 0.0, 0.0, "ghost_close")
                self.sqlite_storage.update_trade_record(rec.get("id"), {
                    "status": "closed",
                    "close_time": datetime.now().isoformat(),
                    "exit_reason": "ghost_close",
                    "pnl": _finite(rec.get("pnl", 0), 0.0),
                    "fees": _finite(rec.get("fees", 0), 0.0),
                })
                ghost_closed += 1
        if recovered:
            logger.info(f"Reconciliation: {recovered} ghost record(s) backfilled from close bills (O3)")
        if quarantined:
            logger.warning(f"r228 ghost ledger quarantined {quarantined} record(s); no amounts written")
        if ghost_closed > 0:
            logger.info(f"Reconciliation: cleaned {ghost_closed} ghost positions")
            # P1-11: 对账漂移事件化——幽灵持仓清理必须可观测（告警+可追溯），不能只写日志
            if getattr(self, "_alert_manager", None) is not None:
                try:
                    await self._alert_manager.send_alert(
                        "ghost_close",
                        f"对账清理幽灵持仓 {ghost_closed} 个（本地 open 记录在交易所无对应持仓）",
                        severity="WARNING",
                        symbol="SYSTEM",
                    )
                except Exception as alert_err:
                    logger.debug(f"ghost_close alert failed: {alert_err}")
        return ghost_closed

    async def _load_recent_close_bills(self, lower_dt: datetime) -> List[Any]:
        """拉取近期平仓账单候选；120s 缓存 + earliest_ts 限窗，避免每轮全量分页。"""
        now = datetime.now()
        cache = getattr(self, "_ghost_bill_cache", None)
        if cache and (now - cache[0]).total_seconds() < BILL_CACHE_TTL_SEC and cache[1] <= lower_dt:
            return cache[2]
        bills = await asyncio.to_thread(
            self.okx_client.get_all_bills_paginated,
            bill_type="2",
            earliest_ts_ms=str(int(lower_dt.timestamp() * 1000)),
            max_pages=BILL_MAX_PAGES,
        )
        # r228: 保留原始 bill 在候选尾部，供 ledger 唯一键/ordId 跨路径去重；前 7 项口径不变。
        candidates = build_bill_candidates_with_raw(bills or [])
        self._ghost_bill_cache = (now, lower_dt, candidates)
        return candidates

    async def _bill_size_target(self, symbol: str, quantity: float) -> Optional[float]:
        """本条记录应认领的平仓账单张数上限（quantity 是币数、账单 sz 是张数）。

        换算不出（instrument 缺失或数量为 0）返回 None，即不设上限、保持窗口内全收。
        """
        if quantity <= 0:
            return None
        rate = await asyncio.to_thread(contracts_per_coin, self.okx_client, symbol)
        return quantity * rate if rate > 0 else None

    def _match_ghost_bill(self, rec: Dict[str, Any], norm_side: str,
                          candidates: Sequence[Any], consumed: set,
                          consumed_persistent: set,
                          target_sz: Optional[float] = None
                          ) -> Optional[Tuple[Dict[str, Any], float, float, float, int, List[int]]]:
        """匹配该 open 记录对应的真实平仓账单；命中返回回填字段（exit_reason=recovered_close）。

        同时维护 consumed_persistent：以 (inst_id, dt, pnl, fee) 作为 bill 唯一键，
        跨 reconcile 轮次防止同一笔 OKX 平仓账单被多条 open 记录重复回填。
        """
        if norm_side not in ("long", "short"):
            return None
        created = rec.get("create_time")
        lower = (created - TIME_BUFFER) if isinstance(created, datetime) else None
        # 过滤已被持久化消费的 bill（用唯一键 (inst_id, dt, pnl, fee)）
        unique_keys: Dict[int, tuple] = {}
        for idx, (inst_id, close_side, b_dt, b_pnl, b_fee, *_rest) in enumerate(candidates):
            if idx in consumed:
                continue
            ukey = (inst_id, b_dt, b_pnl, b_fee)
            if ukey in consumed_persistent:
                continue
            unique_keys[idx] = ukey
        # 在剩余候选里匹配
        filtered = [candidates[i] for i in unique_keys]
        idxs, _reason = match_bills(filtered, set(), rec.get("symbol", ""), norm_side,
                                    lower, datetime.now() + TIME_BUFFER, target_sz=target_sz)
        if not idxs:
            return None
        # idxs 是 filtered 的索引，映射回 candidates 的原始索引
        orig_indices = list(unique_keys.keys())
        real_indices = [orig_indices[i] for i in idxs]
        consumed.update(real_indices)
        # 持久化消费标记
        for ri in real_indices:
            consumed_persistent.add(unique_keys[ri])
        updates, total_pnl, total_fee, px, n_bills = build_updates(
            {**rec, "exit_reason": "ghost_close"}, candidates, real_indices
        )
        logger.info(
            f"Ghost close backfilled from bills: {rec.get('symbol')} "
            f"{str(rec.get('id', ''))[:16]}... pnl={total_pnl:.4f} ({n_bills} bill(s))"
        )
        return updates, total_pnl, total_fee, px, n_bills, real_indices

    def _get_ghost_fill_ledger(self):
        ledger = getattr(self, "_fill_ledger", None)
        if ledger is not None:
            return ledger
        journal = getattr(self, "_trade_journal", None)
        runtime = getattr(journal, "_fill_runtime", None) if journal is not None else None
        return getattr(runtime, "ledger", None) or getattr(journal, "_fill_ledger", None)

    def _fresh_ghost_record(self, rec: Dict[str, Any]):
        """ledger 路径只按最新 DB open 行做计划；读失败/已关单 fail-closed 跳过。"""
        checked = getattr(self.sqlite_storage, "get_trade_records_checked", None)
        if not callable(checked):
            return rec
        try:
            records, err = checked(symbol=rec.get("symbol", ""), limit=200)
        except Exception as read_exc:
            logger.warning(f"r228 ghost fresh record read failed: {read_exc}")
            return None
        if err:
            logger.warning(f"r228 ghost fresh record read failed: {err}")
            return None
        fresh = next((r for r in (records or []) if str(r.get("id")) == str(rec.get("id"))), None)
        if fresh is None:
            logger.warning(f"r228 ghost fresh record missing: {rec.get('symbol')} {rec.get('id')}")
            return None
        if fresh.get("status") == "closed":
            logger.info(f"r228 ghost skipped already-closed {fresh.get('symbol')} {fresh.get('id')}")
            return None
        return fresh

    async def _notify_ghost_quarantine(self, rec: Dict[str, Any], result: Dict[str, Any]) -> None:
        logger.warning(
            f"r228 ghost ledger quarantine {rec.get('symbol')} {rec.get('id')}: "
            f"{result.get('reason')} {str(result.get('detail') or '')[:300]}")
        alert_manager = getattr(self, "_alert_manager", None)
        if alert_manager is not None:
            try:
                await alert_manager.send_alert(
                    "ledger_quarantine",
                    f"r228 ghost账本隔离 {rec.get('symbol')} {result.get('reason')}；未写任何金额",
                    severity="WARNING", symbol=str(rec.get("symbol") or "SYSTEM"))
            except Exception as alert_err:
                logger.debug(f"r228 ghost quarantine alert failed: {alert_err}")

    async def _writeback_ghost_journal(self, rec: Dict[str, Any], exit_price: float,
                                       fees: float, pnl_usdt: float, gross_pnl_usdt: float,
                                       exit_reason: str) -> None:
        """把幽灵平仓写入 journal 聚合行；缺失 journal/快照时保持只读跳过。"""
        journal = getattr(self, "_trade_journal", None)
        if journal is None:
            return
        try:
            await journal.record_external_close(
                rec.get("symbol", ""), exit_price=exit_price, quantity=0.0,
                fees=fees, pnl_usdt=pnl_usdt, gross_pnl_usdt=gross_pnl_usdt,
                exit_reason=exit_reason, trace_id=str(rec.get("trace_id") or ""))
        except Exception as e:
            logger.warning(
                f"Ghost close journal writeback failed for {rec.get('symbol')} "
                f"{str(rec.get('id', ''))[:16]}: {type(e).__name__}: {e}"
            )
