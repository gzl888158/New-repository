"""
PnL对账模块
定期从OKX拉取账单(bills)和已实现盈亏历史，校正数据库中的pnl记录
解决历史PnL=0的假数据问题
"""
import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from kernel.pnl_bill_matching import (
    TIME_BUFFER,
    build_bill_candidates,
    build_bill_candidates_with_raw,
    build_updates,
    contracts_per_coin,
    match_bills,
    summarize_unmatched,
)
from kernel.pnl_bill_matching import (
    finite as _finite,
)
from kernel.exit_reason_attribution import resolve_bill_exit_reason
from kernel.spot_holdings import (
    fetch_spot_holdings,
    is_spot_symbol,
    spot_quantity_held,
)


class PnLReconciler:
    """PnL对账器：数据库 vs OKX实际账单"""

    # 从未成交的终态记录不得用账单回填：窗口内同向账单属于别人（r120 实证 cancelled 43 条/30 天）。
    _NEVER_FILLED_EXIT_REASONS = frozenset({"cancelled", "failed", "superseded_sync_placeholder"})

    def __init__(self, config: Dict[str, Any], okx_client, sqlite_storage):
        self.config = config
        self.okx_client = okx_client
        self.sqlite_storage = sqlite_storage
        self._fill_ledger = None

        # 对账周期：持仓对账15分钟，完整对账1小时（P2: 6h→1h，缩短手动平仓后 pnl 显示 0 的窗口）
        self._position_reconcile_interval = 15 * 60  # 15 min
        self._full_reconcile_interval = 1 * 3600  # 1 h
        self._reconcile_interval = self._position_reconcile_interval
        self._last_full_reconcile: Optional[datetime] = None
        # 最近一次对账时间
        self._last_reconcile: Optional[datetime] = None
        # 数量漂移确认计数：key=(symbol,side)，连续两轮对账确认后才清理超额
        self._qty_drift_cycles = {}
        # 跨轮次已消费的平仓账单键，防止同一账单重复回填到多条分层记录： (inst_id, dt_iso, round(pnl,8), round(fee,8))
        self._consumed_bill_keys: set = set()
        # 对账统计
        self._stats = {
            "total_reconciled": 0,
            "corrected_records": 0,
            "failed_corrections": 0,
            "last_run": None
        }

    @staticmethod
    def _norm_side(side) -> str:
        """统一方向口径：buy/long -> long，sell/short -> short，其余原样返回。"""
        s = (side or "").strip().lower()
        if s in ("buy", "long"):
            return "long"
        if s in ("sell", "short"):
            return "short"
        return s

    async def start(self):
        """启动对账循环"""
        logger.info("PnLReconciler started, position_interval=15min, full_interval=1h")
        await asyncio.sleep(300)  # 启动后先等5分钟再首次执行（避开系统启动高峰）
        while True:
            try:
                now = datetime.now()
                # 完整对账：1小时一次
                if (self._last_full_reconcile is None or
                    (now - self._last_full_reconcile).total_seconds() >= self._full_reconcile_interval):
                    await self.reconcile_all()
                    self._last_full_reconcile = now
                else:
                    # 持仓对账：15分钟一次（轻量版）
                    await self._reconcile_open_positions()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"PnL reconciliation loop error: {e}")
            await asyncio.sleep(self._reconcile_interval)

    async def reconcile_all(self) -> Dict[str, Any]:
        """执行完整对账流程"""
        logger.info("=" * 50)
        logger.info("Starting PnL reconciliation with OKX...")
        start_time = datetime.now()

        # 1. 先对账 open 记录与 OKX 实际持仓：幽灵持仓标 closed（pnl 暂空）
        open_result = await self._reconcile_open_positions()

        # 2. 再回填已平仓记录 pnl/fees（含刚标记的幽灵仓：7 天账单窗内可当周期立即回填，避免漏配）
        closed_result = await self._reconcile_closed_records()

        # 3. 对账账户总盈亏
        account_result = await self._reconcile_account_pnl()

        self._last_full_reconcile = self._last_reconcile = datetime.now()
        self._stats["last_run"] = self._last_reconcile.isoformat()
        self._stats["total_reconciled"] += 1

        duration = (datetime.now() - start_time).total_seconds()
        result = {
            "duration_seconds": duration,
            "closed_reconciled": closed_result,
            "open_reconciled": open_result,
            "account_reconciled": account_result,
            "timestamp": self._last_reconcile.isoformat()
        }
        logger.info(f"PnL reconciliation completed in {duration:.1f}s: "
                    f"corrected={closed_result['corrected']}, failed={closed_result['failed']}")
        logger.info("=" * 50)
        return result

    async def _bill_size_target(self, symbol: str, quantity: float) -> Optional[float]:
        """该记录应认领的平仓账单张数上限（quantity 币数经 ctVal 换算；换算不出返回 None 不设上限）。"""
        if quantity <= 0:
            return None
        # get_instrument_info 自带 1h 缓存，逐条换算不会再发 REST
        rate = await asyncio.to_thread(contracts_per_coin, self.okx_client, symbol)
        return quantity * rate if rate > 0 else None

    async def _spot_holdings_for(self, groups: Dict[tuple, list]) -> Optional[Dict[str, float]]:
        """仅当存在现货 open 记录时才查现金余额（REST 走 to_thread）；无现货返回 None。"""
        if not any(is_spot_symbol(symbol) for symbol, _side in groups):
            return None
        return await asyncio.to_thread(fetch_spot_holdings, self.okx_client)

    def _exchange_side_quantity(self, key: tuple, okx_qty: Dict[tuple, float],
                                spot_holdings: Optional[Dict[str, float]]) -> Optional[float]:
        """该 (symbol, side) 组交易所侧数量；None=不可核验不动库（现货只能用钱包现金代表多头）。"""
        symbol, side = key
        if not is_spot_symbol(symbol):
            return okx_qty.get(key, 0.0)
        if side != "long":
            logger.warning(f"Spot group {key} is not long-side cash, skipping drift cleanup")
            return None
        held = spot_quantity_held(spot_holdings, symbol)
        if held is None:
            logger.warning(f"Spot cash balance unavailable for {symbol}, skipping drift cleanup")
            return None
        return held

    async def _reconcile_closed_records(self) -> Dict[str, Any]:
        """对账已平仓记录：从 OKX 平仓账单回填 pnl/filled_price/fees（方向语义见 risk/pnl_bill_matching）。"""
        corrected = 0
        checked = 0
        failures: Dict[str, int] = {}
        try:
            records = self.sqlite_storage.get_closed_records_missing_pnl(limit=500)
            # 从未成交的终态记录不参与回填——它们没有真实平仓，窗口内任何同向账单都不属于它们。
            skipped_unfilled = [r for r in records
                                if str(r.get("exit_reason") or "").strip().lower()
                                in self._NEVER_FILLED_EXIT_REASONS]
            if skipped_unfilled:
                records = [r for r in records
                           if str(r.get("exit_reason") or "").strip().lower()
                           not in self._NEVER_FILLED_EXIT_REASONS]
                logger.info(f"Skipped {len(skipped_unfilled)} never-filled records "
                            f"(cancelled/failed/superseded) from bill backfill")
            logger.info(f"Found {len(records)} closed records with pnl=0/null")

            # bills API 仅留 7 天账单，超窗历史无法回填，反复尝试只累积 failed，过滤避免噪音
            bills_window = datetime.now() - timedelta(days=7)
            recoverable = [r for r in records
                           if r.get("close_time") and r["close_time"] >= bills_window]
            skipped = len(records) - len(recoverable)
            if skipped:
                logger.info(f"Skipped {skipped} closed records older than 7 days "
                            f"(unrecoverable from bills API)")
            records = recoverable
            if not records:
                return {"checked": 0, "corrected": 0, "failed": 0}

            # 分页拉取交易账单(type=2 交易，含开平仓)，后续由方向语义筛出平仓账单
            okx_bills = await asyncio.to_thread(
                self.okx_client.get_all_bills_paginated,
                bill_type="2", earliest_ts_ms=None, max_pages=10)
            if not okx_bills:
                logger.warning("No bills returned from OKX")
                return {"checked": len(records), "corrected": 0, "failed": len(records)}
            _ledger = getattr(self, "_fill_ledger", None)
            if _ledger is not None:
                # r228: 已在持久ledger 出现过的账单（任意状态）不得由旧 DB-only 回填再记一次。
                candidates = [c for c in build_bill_candidates_with_raw(okx_bills)
                              if not _ledger.bill_candidate_covered(c)]
            else:
                candidates = build_bill_candidates(okx_bills)
            logger.info(f"Filtered {len(candidates)} close bills from {len(okx_bills)} trade bills")

            # close_time 升序 + 账单消费去重：同一账单不被多条分层记录重复入账
            records.sort(key=lambda r: str(r.get("close_time") or ""))
            consumed: set = set()
            _key_to_idx = {(_c[0], _c[2].isoformat(), round(_c[3], 8), round(_c[4], 8)): _i
                           for _i, _c in enumerate(candidates)}
            for _k in self._consumed_bill_keys:
                if _k in _key_to_idx:
                    consumed.add(_key_to_idx[_k])
            if len(self._consumed_bill_keys) > 50000:  # 集合上限保护
                self._consumed_bill_keys = set()
            reason_cache: Dict[Any, str] = {}
            for rec in records:
                checked += 1
                try:
                    idxs: List[int] = []
                    rec_side = self._norm_side(rec.get("side"))
                    if not rec.get("close_time"):
                        reason = "no_close_time"
                    elif rec_side not in ("long", "short"):
                        reason = "unknown_side"
                    else:
                        lower = (rec["create_time"] - TIME_BUFFER) if rec.get("create_time") else None
                        idxs, reason = match_bills(
                            candidates, consumed, rec["symbol"], rec_side, lower,
                            rec["close_time"] + TIME_BUFFER,
                            target_sz=await self._bill_size_target(
                                rec["symbol"], _finite(rec.get("quantity", 0), 0.0)),
                            anchor=rec["close_time"])
                    if not idxs:
                        failures[reason] = failures.get(reason, 0) + 1
                        continue
                    consumed.update(idxs)
                    for _idx in idxs:  # 记录跨轮次已消费账单，防下一轮重复回填给其他分层记录
                        _c = candidates[_idx]
                        self._consumed_bill_keys.add(
                            (_c[0], _c[2].isoformat(), round(_c[3], 8), round(_c[4], 8))
                        )
                    updates, total_pnl, total_fee, px, n_bills = build_updates(rec, candidates, idxs)
                    if str(updates.get("exit_reason") or "") == "recovered_close":
                        updates["exit_reason"] = await asyncio.to_thread(
                            resolve_bill_exit_reason, self.okx_client, rec.get("symbol", ""),
                            candidates, idxs, "recovered_close", reason_cache)
                    if px <= 0:
                        # 有 pnl 但 px=0：疑似 OKX 数据缺失或账单错位，告警但不阻断回填
                        logger.warning(f"Suspicious bill for {rec['symbol']} {rec['id'][:16]}...: "
                                       f"matched {n_bills} bill(s) px=0 pnl={total_pnl:.4f} fee={total_fee:.4f}")
                    # 记录可能在热表或月份分片，原地回写对应分片
                    self.sqlite_storage.update_trade_in_shard(
                        rec.get("_shard", "trade_records"), rec["id"], updates)
                    corrected += 1
                    if corrected <= 10:
                        logger.info(f"Corrected {rec['symbol']} {rec['id'][:16]}...: "
                                    f"pnl={updates['pnl']:.4f}, px={px:.4f}, "
                                    f"fee={total_fee:.4f} (aggregated {n_bills} bills)")
                except Exception as e:
                    key = f"exception:{type(e).__name__}"
                    failures[key] = failures.get(key, 0) + 1
                    logger.debug(f"Failed to reconcile record {rec['id'][:16]}...: {e}")

        except Exception as e:
            logger.error(f"Error in _reconcile_closed_records: {e}")

        failed = sum(failures.values())
        if failed:
            logger.warning(f"Reconciler unmatched {failed} records: {summarize_unmatched(failures)}")
        self._stats["corrected_records"] += corrected
        self._stats["failed_corrections"] += failed
        return {"checked": checked, "corrected": corrected, "failed": failed}

    async def _reconcile_open_positions(self) -> Dict[str, Any]:
        """对账 open 记录与 OKX 持仓：以交易所 (symbol, side) 净持仓聚合数量为准（两轮确认后动库）。"""
        ghost_count = 0
        recovered_count = 0
        trimmed_count = 0
        try:
            # fail-closed：API 失败/None 时绝不动库，否则空结果会把 open 记录误判为幽灵仓
            checked_query = getattr(self.okx_client, "get_positions_checked", None)
            okx_positions = (await asyncio.to_thread(checked_query) if callable(checked_query)
                             else await asyncio.to_thread(self.okx_client.get_positions))
            if okx_positions is None:
                logger.error("Failed to fetch OKX positions for reconciliation, abort ghost cleanup")
                return {"ghost_positions_cleaned": 0, "error": "okx_positions_none"}
            # 交易所净持仓 (symbol, side) -> 币数（pos 为张数按 ctVal 换算；缺 ctVal 时原值兜底）
            okx_qty: Dict[tuple, float] = {}
            for pos in okx_positions:
                qty, side = abs(_finite(pos.get("pos", 0), 0.0)), self._norm_side(pos.get("posSide"))
                if qty > 0 and side in ("long", "short"):
                    key = (pos.get("instId", ""), side)
                    # to_thread：ctVal 换算可能触发 instrument REST 查询，不得阻塞事件循环
                    coins = await asyncio.to_thread(self.okx_client.contracts_to_coins, key[0], qty)
                    okx_qty[key] = okx_qty.get(key, 0.0) + coins
            # 本地 open 按 (symbol, side) 聚合；manual_close 不入账也不清理
            groups: Dict[tuple, list] = {}
            for rec in self.sqlite_storage.get_all_open_records():
                if (rec.get("exit_reason") or "").strip() != "manual_close":
                    groups.setdefault((rec.get("symbol", ""), self._norm_side(rec.get("side"))), []).append(rec)

            # 一次性拉取近期平仓账单候选供 ghost_close 回填（与 _ghost_bill_backfill.py 同一口径）
            ghost_candidates: List[Any] = []
            ghost_consumed: set = set()
            if groups:
                try:
                    def _as_dt(v):
                        if isinstance(v, datetime):
                            return v
                        if isinstance(v, str):
                            try:
                                return datetime.fromisoformat(v)
                            except (ValueError, TypeError):
                                return None
                        return None
                    _dts = [dt for recs in groups.values() for r in recs
                            if (dt := _as_dt(r.get("create_time"))) is not None]
                    earliest = min(_dts) if _dts else None
                    if earliest is not None:
                        bills = await asyncio.to_thread(
                            self.okx_client.get_all_bills_paginated,
                            bill_type="2",
                            earliest_ts_ms=str(int(earliest.timestamp() * 1000)),
                            max_pages=3,
                        )
                        ghost_candidates = build_bill_candidates_with_raw(bills or [])
                except Exception as e:
                    logger.debug(f"Ghost bill candidates fetch skipped: {e}")

            # 现货记录在 /account/positions 里天然不存在，唯一可信凭证是现金余额
            spot_holdings = await self._spot_holdings_for(groups)
            reason_cache: Dict[Any, str] = {}

            for key, recs in groups.items():
                local = sum(_finite(r.get("quantity", 0), 0.0) for r in recs)
                exch = self._exchange_side_quantity(key, okx_qty, spot_holdings)
                if exch is None:
                    continue
                tol = max(1e-6, abs(exch) * 1e-6)
                if local <= exch + tol:
                    self._qty_drift_cycles.pop(key, None)
                    if exch > 0 and local < exch - tol:
                        logger.warning(f"Qty drift {key}: local={local:.4f} < exchange={exch:.4f}（本地欠账，不动库，需人工核对）")
                    continue
                if self._qty_drift_cycles.get(key, 0) < 1:  # 首轮仅记录告警，下轮确认后才动库
                    self._qty_drift_cycles[key] = self._qty_drift_cycles.get(key, 0) + 1
                    logger.warning(f"Qty drift {key}: local={local:.4f} > exchange={exch:.4f}，下轮确认后清理超额")
                    continue
                excess = local - exch
                recs.sort(key=lambda r: str(r.get("create_time") or ""))
                for rec in recs:  # FIFO 清理超额；边界单条按剩余超额裁剪 quantity/margin，不再整条跳过
                    qty = _finite(rec.get("quantity", 0), 0.0)
                    if excess <= tol:
                        break
                    if qty <= 0:
                        continue
                    if qty > excess + tol:
                        new_qty = qty - excess
                        upd = {"quantity": new_qty}
                        entry_px = _finite(rec.get("filled_price") or rec.get("price") or 0, 0.0)
                        lev = int(float(rec.get("leverage") or 1) or 1)
                        if entry_px > 0 and lev > 0:
                            upd["margin"] = new_qty * entry_px / lev
                        self.sqlite_storage.update_trade_record(rec["id"], upd)
                        trimmed_count += 1
                        logger.warning(
                            f"Ghost excess partially trimmed: {rec['symbol']} {key[1]} "
                            f"qty={qty}->{new_qty} excess={excess:.4f} (id={rec['id'][:16]}...)"
                        )
                        excess = 0.0
                        break
                    if getattr(self, "_fill_ledger", None) is not None:
                        logger.info(
                            f"r228 ledger active: defer full ghost close {rec['symbol']} "
                            f"{str(rec.get('id', ''))[:16]}... to OrderExecutor ledger path")
                        break
                    ghost_count += 1
                    logger.warning(f"Ghost position detected: {rec['symbol']} {key[1]} qty={qty} (id={rec['id'][:16]}...)")
                    # 判幽灵前先尝试用真实平仓账单回填 pnl；未命中才落 pnl=0 交 _reconcile_closed_records 兜底
                    matched_ghost = self._match_ghost_close_bill(
                        rec, key[1], ghost_candidates, ghost_consumed,
                        await self._bill_size_target(key[0], qty)
                    ) if ghost_candidates else None
                    if matched_ghost:
                        bill_updates, ghost_idxs = matched_ghost
                        bill_updates["exit_reason"] = await asyncio.to_thread(
                            resolve_bill_exit_reason, self.okx_client, key[0],
                            ghost_candidates, ghost_idxs,
                            str(bill_updates.get("exit_reason") or "recovered_close"),
                            reason_cache)
                        bill_updates.setdefault("close_time", datetime.now().isoformat())
                        self.sqlite_storage.update_trade_record(rec["id"], {
                            "status": "closed", **bill_updates,
                        })
                        recovered_count += 1
                    else:
                        self.sqlite_storage.update_trade_record(rec["id"], {"status": "closed",
                            "close_time": datetime.now().isoformat(), "exit_reason": "ghost_close"})
                    excess -= qty
                if excess <= tol:
                    self._qty_drift_cycles.pop(key, None)
                else:
                    logger.warning(f"Qty drift {key}: 残余超额 {excess:.4f} 未清，保留确认计数待下轮")
                    self._qty_drift_cycles[key] = 1
        except Exception as e:
            logger.error(f"Error in _reconcile_open_positions: {e}")

        if ghost_count > 0 or trimmed_count > 0:
            logger.warning(
                f"Cleaned excess positions: ghost_closed={ghost_count} "
                f"({recovered_count} bill-recovered, {ghost_count - recovered_count} fallback), "
                f"partially_trimmed={trimmed_count}"
            )
        return {
            "ghost_positions_cleaned": ghost_count,
            "bill_recovered": recovered_count,
            "qty_trimmed": trimmed_count,
        }

    def _match_ghost_close_bill(self, rec: Dict[str, Any], norm_side: str,
                                candidates: List[Any], consumed: set,
                                target_sz: Optional[float] = None
                                ) -> Optional[Tuple[Dict[str, Any], List[int]]]:
        """判幽灵前用近期平仓账单尝试回填（命中返回 (updates, 账单索引)，未命中 None）；
        与 _ghost_bill_backfill.py 语义一致，consumed 集合去重避免多条 open 记录抢同一次账单。"""
        if norm_side not in ("long", "short"):
            return None
        created = rec.get("create_time")
        if isinstance(created, str):
            try:
                created = datetime.fromisoformat(created)
            except (ValueError, TypeError):
                created = None
        lower = (created - TIME_BUFFER) if isinstance(created, datetime) else None
        try:
            idxs, _reason = match_bills(
                candidates, consumed, rec.get("symbol", ""), norm_side,
                lower, datetime.now() + TIME_BUFFER, target_sz=target_sz,
            )
            if not idxs:
                return None
            consumed.update(idxs)
            updates, total_pnl, _fee, _px, n_bills = build_updates(
                {**rec, "exit_reason": "ghost_close"}, candidates, idxs
            )
            logger.info(
                f"Ghost close backfilled inline from bills: {rec.get('symbol')} "
                f"{str(rec.get('id', ''))[:16]}... pnl={total_pnl:.4f} ({n_bills} bill(s))"
            )
            return updates, idxs
        except Exception as e:
            logger.debug(f"Inline ghost bill match failed for {rec.get('id')}: {e}")
            return None

    def _fetch_funding_fee(self) -> float:
        """OKX 资金费账单(type=8)净额（负=支出）；无独立滑点账单，fail-open 返回 0.0。"""
        try:
            bills = self.okx_client.get_all_bills_paginated(bill_type="8", max_pages=3)
            if not isinstance(bills, list) or not bills:
                return 0.0
            total = 0.0
            for b in bills:
                if not isinstance(b, dict):
                    continue
                # 实测：type=8 资金费账单的金额记在 pnl 字段，fee 恒为 "0"。
                # 原实现求和 fee，导致资金费永远归零、残差被系统性高估。
                try:
                    total += float(b.get("pnl", 0) or 0)
                except (TypeError, ValueError):
                    continue
            return total
        except Exception as e:
            logger.debug(f"Failed to fetch funding fee for reconciliation: {e}")
            return 0.0

    async def _reconcile_account_pnl(self) -> Dict[str, Any]:
        """对账账户总盈亏：DB 累计已实现 pnl vs OKX 权益变化。discrepancy 拆未实现盈亏与未归因残差并持久化。"""
        try:
            # 权威已实现 pnl：trade_records（热表+分片），按对账链起点窗口汇总
            db_total_pnl = self.sqlite_storage.get_authoritative_realized_pnl(since=self.sqlite_storage.get_first_reconciliation_ts())

            # OKX账户权益 - 动态基准 = 实际总盈亏（含未实现）
            account = await asyncio.to_thread(self.okx_client.get_account_info)
            if not account:
                logger.error("Failed to fetch OKX account info for reconciliation, abort account PnL reconcile")
                return {"error": "account_info_none"}
            okx_equity = _finite(account.get("totalEq", 0), 0.0)
            # 未实现盈亏：顶层 upl 实测常为空串，无效时回退 details[*].upl 求和
            unrealized_pnl = _finite(account.get("upl", 0), 0.0)
            if unrealized_pnl == 0.0:
                unrealized_pnl = sum(
                    _finite(d.get("upl", 0), 0.0)
                    for d in (account.get("details") or []) if isinstance(d, dict)
                )

            # 动态基准：静态 total_capital 会把出入金误计入盈亏；用持久化基准并随外部资金流调整
            config_capital = _finite(self.config.get("trading", {}).get("total_capital", 100) or 0, 0.0)
            prev = self.sqlite_storage.get_latest_pnl_reconciliation()
            baseline = (prev.get("initial_capital") if prev else None) or config_capital

            # 防漂移护栏：baseline 偏离配置 total_capital 超 50% 或为负即重置（历史曾漂到 -672）
            if baseline < 0 or (config_capital > 0 and
                                abs(baseline - config_capital) > config_capital * 0.5):
                logger.warning(
                    f"baseline 异常 ({baseline:.4f}) 与配置 total_capital({config_capital:.4f}) "
                    f"偏差过大，判定为历史 external_flow 漂移，重置为配置值"
                )
                baseline = config_capital

            external_flow = 0.0
            if prev and prev.get("okx_equity") is not None:
                equity_delta = okx_equity - prev["okx_equity"]
                realized_delta = db_total_pnl - (prev.get("db_realized_pnl") or 0.0)
                unrealized_delta = unrealized_pnl - (prev.get("unrealized_pnl") or 0.0)
                # 出入金 = 权益变化 - 已实现盈亏变化 - 未实现盈亏变化
                external_flow = equity_delta - realized_delta - unrealized_delta
                # 阈值：超过 1 USDT 且占权益 0.5% 以上才视为出入金（过滤噪声/费率残差）
                threshold = max(1.0, okx_equity * 0.005)
                # E3：真实出入金必与 equity_delta 同阶；db 口径修正会凭空放大 realized_delta，
                # 反推的 external_flow 是记账残差（曾把 -12.9 修正当充值 +12.6）。fail-closed 拒绝。
                if abs(external_flow) > 2 * abs(equity_delta) + threshold:
                    logger.warning(
                        f"external_flow={external_flow:+.4f} 与权益变化 equity_delta="
                        f"{equity_delta:+.4f} 量级不匹配（疑似 db 已实现盈亏口径修正），"
                        f"拒绝归为出入金，baseline 保持 {baseline:.4f} 不动，需人工核对。"
                    )
                    external_flow = 0.0
                # E2：db realized 与权益变化方向相悖且量级显著 = 记账失真（幻影单/重复计数），fail-closed
                elif (abs(realized_delta) > threshold and abs(equity_delta) > threshold
                        and (realized_delta * equity_delta) < 0):
                    logger.warning(
                        f"db realized 变化({realized_delta:+.4f})与账户权益变化({equity_delta:+.4f})"
                        f"方向相悖，判定 db 记账失真。拒绝将 external_flow={external_flow:+.4f} "
                        f"归为出入金，baseline 保持 {baseline:.4f} 不动，需人工核对后处理。"
                    )
                    external_flow = 0.0
                elif abs(external_flow) > threshold:
                    # 单次出入金不超过权益 50%（100U 兜底），超过视为 db 失真误判，告警不调整
                    max_single_flow = max(okx_equity * 0.5, 100.0)
                    if abs(external_flow) > max_single_flow:
                        logger.warning(
                            f"external_flow {external_flow:+.4f} 超过单次上限 {max_single_flow:.2f}，"
                            f"疑似 db 已实现盈亏口径失真，拒绝自动调整 baseline，需人工核对出入金"
                        )
                    else:
                        baseline += external_flow
                        if baseline < 0:
                            logger.warning(f"baseline 漂移到负数 {baseline:.4f}，clamp 到 0（需人工核对）")
                            baseline = 0.0
                        logger.info(f"External capital flow detected: {external_flow:+.4f} USDT, "
                                    f"baseline adjusted to {baseline:.4f}")

            okx_total_pnl = okx_equity - baseline

            discrepancy = okx_total_pnl - db_total_pnl
            unattributed = discrepancy - unrealized_pnl

            # 残差入账：资金费从 OKX 资金费账单精确入账，剩余归入滑点+点差+记录噪声残差
            funding_fee = await asyncio.to_thread(self._fetch_funding_fee)
            slippage_spread = unattributed - funding_fee

            # 缺口告警：残差超权益 2%(且≥1U) 显式告警而非静默吞入 slippage_spread，避免掩盖 P&L 失真
            gap_alert = False
            alert_threshold = max(1.0, okx_equity * 0.02)
            if abs(slippage_spread) > alert_threshold:
                gap_alert = True
                logger.warning(
                    f"PnL 对账缺口异常: slippage_spread={slippage_spread:+.4f} 超过阈值"
                    f"{alert_threshold:.2f} (DB realized={db_total_pnl:+.4f} vs "
                    f"OKX total={okx_total_pnl:+.4f}, funding_fee={funding_fee:+.4f}, "
                    f"unrealized={unrealized_pnl:+.4f})。缺口疑为 db 记账失真或未入账成本，"
                    f"禁止静默归因，需人工核对 trades/trade_records 与 OKX 账单。"
                )

            recon = {
                "initial_capital": baseline,
                "okx_equity": okx_equity,
                "okx_total_pnl": okx_total_pnl,
                "db_realized_pnl": db_total_pnl,
                "unrealized_pnl": unrealized_pnl,
                "discrepancy": discrepancy,
                "unattributed": unattributed,
                "funding_fee": funding_fee,
                "slippage_spread": slippage_spread,
                "external_flow": external_flow,
                "gap_alert": gap_alert,
            }
            self.sqlite_storage.save_pnl_reconciliation(recon)

            logger.info(f"Account PnL reconciliation: DB={db_total_pnl:.4f}, OKX={okx_total_pnl:.4f}, "
                        f"unrealized={unrealized_pnl:.4f}, discrepancy={discrepancy:.4f}, "
                        f"unattributed={unattributed:.4f} (funding_fee={funding_fee:.4f}, "
                        f"slippage_spread={slippage_spread:.4f})")

            return {**recon}
        except Exception as e:
            logger.error(f"Error in _reconcile_account_pnl: {e}")
            return {"error": str(e)}

    def get_stats(self) -> Dict[str, Any]:
        """获取对账统计"""
        return {
            **self._stats,
            "last_reconcile": self._last_reconcile.isoformat() if self._last_reconcile else None
        }
