"""Risk gate sync mixin — account/position sync, manual overrides, blacklist close, exchange position checks."""
import asyncio
import time
from datetime import datetime
from typing import Dict, Optional
from loguru import logger

from kernel.manual_override_publish import note_publish_failure, note_publish_ok
from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol, set_protected_symbols
from ._override_liveness import ensure_liveness_task, published_symbols


class RiskGateSyncMixin:
        """Risk gate account/position synchronization, manual override, blacklist position close, exchange position checks."""

        def _manual_override_symbols(self) -> set:
            """返回手动开单（manual_override）白名单涉及的 symbol 集合。

            供全局利润锁定循环（ProfitLock）与 RiskGate L3 复用，确保手动单不会被
            自动减仓/平仓（历史事故：手动单被误判自动清仓）。
            """
            try:
                executor = getattr(self, "order_executor", None)
                if executor is None or not hasattr(executor, "get_manual_override_symbols"):
                    return set()
                return executor.get_manual_override_symbols() or set()
            except Exception as e:
                logger.debug(f"Failed to fetch manual_override symbols: {e}")
                return set()

        def _sync_manual_override_to_risk_gate(self) -> None:
            """把手动开单白名单写进进程级豁免表，并同步给 RiskGate L3 / GlobalRiskControl。

            豁免表（`kernel/manual_override_scope`）是所有自动持仓处置共用的归属判据：
            孤儿止损循环、账户杠杆减仓、回撤逐档减仓、条件单心跳补挂、自适应孤儿保护单、
            相关性减仓、黑天鹅全平、全局风控。历史上这些循环各自 `get_positions()` 遍历
            全部持仓且不查归属，2026-11-16 实盘曾把用户手动 AZTEC 多单从 527 张吃到 503 张。
            """
            try:
                symbols = self._manual_override_symbols()
                # #129 正解A：只摘掉「交易所连续确认已无持仓」的 symbol；未上膛时恒为原集合
                symbols = published_symbols(self, symbols)
                ensure_liveness_task(self)
                set_protected_symbols(symbols)
                risk_gate = getattr(self, "risk_gate", None)
                if risk_gate is not None and hasattr(risk_gate, "set_manual_override_symbols"):
                    risk_gate.set_manual_override_symbols(symbols)
                global_risk = getattr(self, "global_risk", None)
                if global_risk is not None and hasattr(global_risk, "set_manual_override_symbols"):
                    global_risk.set_manual_override_symbols(symbols)
                note_publish_ok(self)
            except Exception as e:
                logger.debug(f"Failed to sync manual_override symbols to risk gate: {e}")
                note_publish_failure(self, e)

        async def _sync_risk_gate_positions(self) -> None:
            """同步持仓状态到五层风控拦截器（L3持仓实时风控 + L1单币种仓位上限）"""
            try:
                positions = await self.okx_client.get_positions_async()
                if not positions:
                    positions = []

                active_symbols = set()
                # 构建全量持仓映射（用于替换而非增量更新，防止残留数据）
                positions_map: Dict[str, float] = {}

                for pos_data in positions:
                    try:
                        position = self.okx_client._parse_position(pos_data)
                        if not position or float(position.quantity) == 0:
                            continue

                        symbol = position.symbol
                        size = abs(float(position.quantity))
                        entry_price = float(position.avg_cost)
                        current_price = float(position.mark_price)
                        leverage = int(position.leverage) if position.leverage > 0 else 1
                        side = position.side  # "long" / "short"
                        # L1仓位限制使用保证金（margin），而非名义价值（notionalUsd）
                        # 因为L1限制 equit * max_symbol_position_ratio 是保证金层面的约束
                        margin_val = float(position.margin)
                        if margin_val <= 0 and position.notional_usd > 0:
                            margin_val = float(position.notional_usd) / leverage
                        elif margin_val <= 0:
                            margin_val = (size * current_price) / leverage

                        active_symbols.add(symbol)

                        # L1: 单币种持仓保证金（累积同一symbol的多方向持仓）
                        positions_map[symbol] = positions_map.get(symbol, 0) + margin_val

                        # L3: 持仓明细（爆仓价预警、阶梯减仓、资金费率）
                        self.risk_gate.update_position(
                            symbol=symbol,
                            entry_price=entry_price,
                            current_price=current_price,
                            size=size,
                            leverage=leverage,
                            side=side,
                            liquidation_price=float(getattr(position, "liquidation_price", 0) or 0),
                            funding_rate=0
                        )

                        # L5: 价格更新（极端行情检测）
                        self.risk_gate.update_price(symbol, current_price)
                    except Exception as e:
                        logger.debug(f"RiskGate position sync error for one position: {e}")

                # L1: 全量替换持仓价值（替换而非增量更新，防止已平仓币种数据残留）
                self.risk_gate.sync_positions_from_exchange(positions_map)

                # 清理已平仓的残留持仓（size=0 触发 risk_gate 移除）
                stale = self.risk_gate._l3._position_states.keys() - active_symbols
                for symbol in stale:
                    self.risk_gate.update_position(
                        symbol=symbol, entry_price=0, current_price=0,
                        size=0, leverage=1, side="long"
                    )
                    logger.info(f"RiskGate: removed stale position {symbol} (no longer on OKX)")
            except Exception as e:
                logger.debug(f"RiskGate positions sync error: {e}")

        def _has_exchange_position(self, symbol: str, pos_side: str) -> bool:
            """确认交易所在指定方向存在非零持仓（防止 51169 幽灵平仓）。

            L3 风控循环基于 risk_gate 本地缓存 _position_states 判断，可能残留已平仓
            或方向已变化的仓位。平仓/减仓前用交易所实时数据二次确认，避免反复对无持仓
            合约发 reduce-only 平仓单。
            """
            try:
                positions = self.okx_client.get_positions() or []
                for p in positions:
                    if p.get("instId") != symbol:
                        continue
                    if pos_side and p.get("posSide") != pos_side:
                        continue
                    try:
                        if abs(float(p.get("pos", 0) or 0)) > 0:
                            return True
                    except (ValueError, TypeError):
                        continue
                return False
            except Exception as e:
                logger.debug(f"_has_exchange_position error for {symbol}: {e}")
                return False

        def _resolve_position_strategy(self, symbol: str, pos_side: str) -> Optional[str]:
            """根据持仓 symbol+side 推断其归属策略（用于复合黑名单平仓）。

            OKX 仓位对象不含 strategy_name，需回查 SQLite 未平仓记录按 side 匹配；
            无法确定时返回 None（保守不处理，避免误平其他策略的盈利仓位）。
            """
            try:
                if not hasattr(self, 'sqlite_storage') or not self.sqlite_storage:
                    return None
                records = self.sqlite_storage.get_all_open_records(symbol)
                if not records:
                    return None
                want = "long" if pos_side in ("long", "buy") else "short"
                for rec in records:
                    rside = rec.get("side", "")
                    if rside in ("long", "buy"):
                        rside = "long"
                    elif rside in ("short", "sell"):
                        rside = "short"
                    if rside == want:
                        return rec.get("strategy_name") or None
                # 无 side 匹配时，回退到最新未平仓记录的策略
                return records[0].get("strategy_name") or None
            except Exception as e:
                logger.debug(f"_resolve_position_strategy error for {symbol}: {e}")
                return None

        async def _close_blacklisted_positions(self) -> None:
            """平仓黑名单币种持仓，释放被锁死的保证金。

            黑名单币种不应持有任何仓位：智能体将其拉黑后，现存仓位应被强制平仓，
            否则会持续锁死保证金并可能扩大亏损（如 AVAX/POL 已拉黑但仍有浮亏持仓）。
            在持仓风控循环中每 5 秒调用，带 60 秒冷却避免平仓失败后重复下单。

            归属边界：黑名单只约束本系统自己开的仓。手动开单白名单币种直接跳过——
            智能体周期性拉黑的正是"近期亏损的币种"，与用户手动持仓高度重叠，5s 一轮
            的循环没有归属判定就会把用户的仓市价平掉（#96 同族越权）。
            """
            try:
                if not hasattr(self, 'intelligent_agent') or not self.intelligent_agent:
                    return

                try:
                    blacklist = self.intelligent_agent.get_blacklist()
                    # P0: 复合维度黑名单拆分——全局币种键（无条件平仓）与 币种×策略 键（按持仓策略匹配）
                    global_symbols = self.intelligent_agent.get_global_blacklisted_symbols()
                    blacklisted_pairs = self.intelligent_agent.get_blacklisted_strategy_pairs()
                except Exception:
                    blacklist = {}
                    global_symbols = set()
                    blacklisted_pairs = set()
                if not blacklist:
                    return

                positions = await asyncio.to_thread(self.okx_client.get_positions)
                if not positions:
                    return

                now = time.time()
                for pos_data in positions:
                    try:
                        position = self.okx_client._parse_position(pos_data)
                    except Exception:
                        continue
                    if not position or float(position.quantity) == 0:
                        continue

                    symbol = position.symbol
                    pos_side = position.side  # "long" / "short"

                    # P0: 复合维度黑名单匹配
                    # 1) 全局币种键 → 无条件平仓
                    # 2) 币种×策略键 → 仅当持仓归属策略命中时才平仓
                    if symbol in global_symbols:
                        blacklist_key = symbol
                    elif blacklisted_pairs:
                        position_strategy = self._resolve_position_strategy(symbol, pos_side)
                        if position_strategy and (symbol, position_strategy) in blacklisted_pairs:
                            blacklist_key = self.intelligent_agent._make_blacklist_key(
                                symbol, position_strategy
                            )
                        else:
                            continue
                    else:
                        continue

                    # #207：归属门禁必须排在命中判定之后。排在前面时，凡是在豁免表里的持仓
                    # ——哪怕根本没被拉黑——都会先留一条「黑名单强制平仓 已跳过」CRITICAL。
                    # 2026-11-20 实盘 ETH-USDT-SWAP 一天 10 条就是这么来的（黑名单里只有
                    # UNI/AVAX/IOST/MINA，ETH 从未上榜），假 CRITICAL 既进告警面（#149 家族），
                    # 又会被操作者读成"引擎想平我的仓被挡住了"。跳过语义一字未动。
                    if is_protected_symbol(symbol, "黑名单强制平仓"):
                        guard_skip_receipt(symbol, "黑名单强制平仓")
                        continue  # 手动开单仓不替用户平：黑名单只约束本系统自己开的仓

                    # 冷却检查：避免平仓信号发出后仓位尚未成交而重复下单
                    if now - self._blacklist_close_ts.get(symbol, 0) < self._blacklist_close_cooldown:
                        continue

                    size_contracts = abs(float(position.quantity))
                    # position.quantity 是合约张数，place_order 期望币数（会再 coin_to_contracts），需先转换
                    size = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, size_contracts)
                    close_direction = "sell" if pos_side == "long" else "buy"
                    current_price = float(position.mark_price)
                    leverage = int(position.leverage) if position.leverage > 0 else 1
                    reason = blacklist.get(blacklist_key, {}).get("reason", "blacklisted")

                    close_signal = {
                        "signal_type": "stop_loss",
                        "symbol": symbol,
                        "direction": close_direction,
                        "pos_side": pos_side,
                        "reduce_only": True,
                        "close_position": True,
                        "price": current_price,
                        "quantity": size,
                        "leverage": leverage,
                        "strategy_name": "blacklist",
                        "reason": f"blacklist position close: {reason}",
                        "priority": 998,
                        "timestamp": datetime.now().isoformat(),
                    }

                    self._blacklist_close_ts[symbol] = now
                    logger.warning(
                        f"Closing blacklisted position {symbol} ({pos_side}, size={size}) "
                        f"to release locked margin: {reason}"
                    )
                    await self.order_executor.handle_signal(close_signal)
            except Exception as e:
                logger.error(f"Error closing blacklisted positions: {e}")


