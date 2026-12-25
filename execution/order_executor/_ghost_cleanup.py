"""幽灵持仓清理：本地 open 记录在交易所无对应持仓时按 ghost_close 关闭。

O2 根因修复：判定前先拉取交易所未完结挂单（orders-pending），
仍有活动挂单的 open 记录不得判 ghost_close——post_only 挂单在途、
重启后本地追踪丢失，是 ghost_close 假数据的主要来源。
二次确认（重试 get_positions）避免瞬时缺数误关真实持仓。
"""
import asyncio
from typing import Any, Dict, List, Set

from loguru import logger

from kernel.ghost_close_guard import collect_closing_targets, has_inflight_close
from kernel.position_scope import position_key
from kernel.spot_holdings import (
    fetch_spot_holdings,
    filter_spot_ghost_groups,
    is_spot_ghost_key,
)


class GhostCleanupMixin:
    """幽灵持仓清理（从 _reconciliation 拆出，避免超长函数继续膨胀）。"""

    async def _cleanup_ghost_positions(self, positions: List[Any], okx_pos_keys: Set[str]) -> None:
        try:
            # O2: 交易所未完结挂单 → 对应 open 记录不得判幽灵
            pending_orders = await asyncio.to_thread(self.okx_client.get_orders) or []
            live_order_ids = {
                str(o.get(k))
                for o in pending_orders
                for k in ("ordId", "orderId", "clOrdId") if o.get(k)
            }
            # r200：引擎自己的 reduce-only 平仓单在途（成交回报尚未处理完）时，
            # 交易所持仓先消失不是幽灵仓，必须等真实回执平账，禁止抢跑 ghost_close。
            closing_targets = collect_closing_targets(
                getattr(self, "_active_orders", {}), pending_orders)
            db_open = self.sqlite_storage.get_trade_records_by_status("open")
            # P-复盘修复：按 symbol:side 分组，避免同一 symbol 多条 open 记录被写入同一个 pnl（均摊/同值 bug）
            ghost_groups: Dict[str, List[Dict[str, Any]]] = {}
            for rec in db_open:
                # P2: 跳过仍处于挂单中(active order)的 open 记录，避免把尚未成交的限价单误判为幽灵仓。
                rec_id = rec.get("id", "")
                if rec_id and rec_id in self._active_orders:
                    continue
                if rec_id and rec_id in live_order_ids:
                    continue
                symbol = rec.get("symbol", "")
                # 键口径与查询侧共用 position_key（#81）：净持仓未归一时方向由数量符号还原，
                # 否则 DB 侧 `SYMBOL:long` 对不上交易所侧 `SYMBOL:net`，真实持仓会被判 ghost_close
                key = position_key(symbol, rec.get("side", ""), rec.get("quantity", 0))
                # r205：持仓仍在本轮就不会判幽灵，不查在途平仓单、也不打日志（实测 XRP 网格
                # 挂单把该行 DEBUG 连刷 530+ 条）；持仓缺失且平仓单在途时照旧延后（r200 语义不变）。
                if key not in okx_pos_keys and has_inflight_close(rec, closing_targets):
                    logger.debug(f"Ghost close deferred: in-flight closing order for {symbol} "
                                 f"side={rec.get('side')} id={rec_id}")
                    continue
                if key not in okx_pos_keys:
                    ghost_groups.setdefault(key, []).append(rec)

            # 修复3：ghost_close 加固——OKX 首次返回非空但缺某 symbol 时，做二次确认（重试 get_positions），
            # 避免瞬时数据缺失/单点误判把真实持仓误标为 ghost_close（历史事故：持仓被误关导致孤儿仓）。
            if ghost_groups:
                retry_positions = await asyncio.to_thread(self._get_positions_checked)
                if retry_positions is None:
                    logger.error(
                        f"Ghost close check deferred: retry position query failed "
                        f"(candidates={list(ghost_groups.keys())})"
                    )
                    ghost_groups = {}
                elif positions and not retry_positions:
                    # 首次非空但重试为空：判定为瞬时异常（fail-closed），本轮不判 ghost_close，
                    # 保留 open 记录待下一轮对账重试，避免误关。
                    logger.warning(
                        f"Ghost close check deferred: first get_positions non-empty but retry empty "
                        f"(candidates={list(ghost_groups.keys())})"
                    )
                    ghost_groups = {}
                else:
                    retry_pos_keys: Set[str] | None = set()
                    for pos_data in retry_positions:
                        position = self.okx_client._parse_position(pos_data)
                        if position is None:
                            logger.error(
                                "Ghost close check deferred: retry position record "
                                "could not be parsed"
                            )
                            retry_pos_keys = None
                            break
                        if abs(position.quantity) > 0:
                            retry_pos_keys.add(
                                position_key(position.symbol, position.side, position.quantity))
                    if retry_pos_keys is None:
                        ghost_groups = {}
                    else:
                        confirmed = {k: v for k, v in ghost_groups.items() if k not in retry_pos_keys}
                        recovered = len(ghost_groups) - len(confirmed)
                        if recovered > 0:
                            logger.info(
                                f"Ghost close retry recovered {recovered} position(s), skipping ghost_close for them"
                            )
                        ghost_groups = confirmed

            # 现货在 /account/positions 里没有对应条目，判幽灵前按钱包现金余额复核
            if ghost_groups and any(is_spot_ghost_key(key) for key in ghost_groups):
                holdings = await asyncio.to_thread(fetch_spot_holdings, self.okx_client)
                ghost_groups = filter_spot_ghost_groups(ghost_groups, holdings)

            # 写入 ghost_close（O3: 先尝试用近期平仓账单回填真实 pnl，命中则不落假 pnl=0）
            await self._close_ghosts_with_bill_backfill(ghost_groups)
        except Exception as e:
            logger.debug(f"DB position sync failed: {e}")
