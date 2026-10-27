"""Position checks, capital reconciliation, margin validation, symbol blocking."""
import asyncio
import time
from typing import Dict, Any, Optional, List
from loguru import logger


class CapitalChecksMixin:
    """Position checks, capital reconciliation, margin validation, symbol blocking."""

    def _get_positions_checked(self) -> Optional[List[Dict[str, Any]]]:
        """查询交易所持仓；None 表示失败，空列表仅表示确认空仓。

        P0-9: 2秒内重复调用直接返回缓存，避免同一执行路径多次 REST API。
        """
        cache = getattr(self, "_positions_cache", None)
        cache_time = getattr(self, "_positions_cache_time", 0.0)
        cache_ttl = getattr(self, "_positions_cache_ttl", 2.0)

        now = time.perf_counter()
        if cache is not None and (now - cache_time) < cache_ttl:
            return cache

        checked_query = getattr(self.okx_client, "get_positions_checked", None)
        positions = (
            checked_query()
            if callable(checked_query)
            else self.okx_client.get_positions()
        )
        if positions is None:
            self._positions_cache = None
            self._positions_cache_time = now
            return None
        if not isinstance(positions, list) or any(
            not isinstance(position, dict) for position in positions
        ):
            logger.error("Invalid exchange positions response; refusing position-dependent action")
            self._positions_cache = None
            self._positions_cache_time = now
            return None

        self._positions_cache = positions
        self._positions_cache_time = now
        return positions

    def _unlock_order_locked_funds(self, exchange_order_id: str, symbol: str = ""):
        """P0-2: 撤单/过期时解锁锁定资金"""
        if self._capital_manager is None:
            return
        entry = self._order_locked_amounts.pop(exchange_order_id, None)
        if entry is None:
            return
        locked_amt = entry.get("amount", 0.0)
        sym = symbol or entry.get("symbol", "")
        if locked_amt > 0 and sym:
            try:
                self._capital_manager.unlock_funds(sym, locked_amt)
            except Exception as _unlock_err:
                logger.debug(f"unlock_funds error for {exchange_order_id}: {_unlock_err}")

    async def reconcile_locked_capital(self) -> Dict[str, float]:
        """P0-2: 对账锁定资金 — 比较内部跟踪 vs 交易所实际挂单保证金。

        清理不再活跃的订单锁定记录，并用交易所实际挂单保证金修正内部偏差。
        """
        if self._capital_manager is None or not self._order_locked_amounts:
            return {}

        # 清理已不在活跃订单中的锁定记录（防止泄漏）
        stale_ids = [
            oid for oid in self._order_locked_amounts
            if oid not in self._active_orders
        ]
        for oid in stale_ids:
            self._unlock_order_locked_funds(oid)

        # 查询交易所实际挂单保证金
        actual_by_pool = {"base": 0.0}
        try:
            open_orders = await asyncio.wait_for(
                asyncio.to_thread(self.okx_client.get_open_orders),
                timeout=self._exchange_api_timeout
            )
            if isinstance(open_orders, list):
                for order in open_orders:
                    sz = float(order.get("sz", 0) or 0)
                    px = float(order.get("px", 0) or 0)
                    lev = max(1.0, float(order.get("lever", 1) or 1))
                    if sz > 0 and px > 0:
                        actual_by_pool["base"] += sz * px / lev
        except Exception as e:
            logger.debug(f"reconcile_locked_capital: exchange query failed: {e}")
            return {}

        return await asyncio.to_thread(self._capital_manager.reconcile_locked_capital, actual_by_pool)

    def _invalidate_positions_cache(self):
        """P0-9: 持仓变更后清除缓存，确保下次查询获取最新数据。"""
        self._positions_cache = None
        self._positions_cache_time = 0.0

    async def _confirm_lifecycle_timeout(self, order: Dict[str, Any]) -> bool:
        """只有交易所确认订单已撤销后，生命周期管理器才可终结超时订单。"""
        symbol = str(order.get("symbol", ""))
        exchange_order_id = str(order.get("exchange_order_id") or "")
        clordid = str(order.get("clOrdId") or "")

        if not symbol:
            logger.error(f"Cannot resolve timed-out order: symbol is empty")
            return False

        # exchange_order_id 为空：下单请求可能尚未到达交易所或未被响应。
        # 先尝试用 clOrdId 在挂单中查找；找不到说明交易所侧无此单，直接放行终结。
        if not exchange_order_id:
            if clordid:
                found_id = await self._find_pending_order_by_clordid(symbol, clordid)
                if found_id:
                    logger.info(
                        f"Timeout order had no exchange_order_id but found in pending "
                        f"via clOrdId={clordid}: exchange_id={found_id}"
                    )
                    order["exchange_order_id"] = found_id
                    exchange_order_id = found_id
                else:
                    logger.warning(
                        f"Timeout order not found at exchange (no exchange_order_id, "
                        f"clOrdId={clordid} not in pending). Allowing clean terminal."
                    )
                    return True
            else:
                logger.warning(
                    f"Timeout order has no exchange_order_id and no clOrdId. "
                    f"Allowing clean terminal for symbol={symbol}."
                )
                return True

        try:
            status = await asyncio.wait_for(
                asyncio.to_thread(
                    self.okx_client.get_order, symbol, exchange_order_id
                ),
                timeout=self._exchange_api_timeout
            )
            if not isinstance(status, dict):
                logger.error(
                    f"Cannot confirm exchange order status for timeout: "
                    f"{symbol} {exchange_order_id}"
                )
                return False

            state = str(status.get("state", "")).lower()
            if state in {"canceled", "cancelled", "mmp_canceled"}:
                return True
            if state not in {"live", "partially_filled"}:
                logger.warning(
                    f"Timed-out order is not safely cancellable yet: "
                    f"{symbol} {exchange_order_id} state={state!r}"
                )
                return False

            cancelled = await self._cancel_remaining_order(
                symbol,
                exchange_order_id,
                str(order.get("clOrdId", "")),
                str(order.get("trace_id", "")),
            )
            if not cancelled:
                return False

            confirmation = await asyncio.wait_for(
                asyncio.to_thread(
                    self.okx_client.get_order, symbol, exchange_order_id
                ),
                timeout=self._exchange_api_timeout
            )
            return (
                isinstance(confirmation, dict)
                and str(confirmation.get("state", "")).lower()
                in {"canceled", "cancelled", "mmp_canceled"}
            )
        except Exception as e:
            logger.error(
                f"Failed to reconcile timed-out order {symbol} "
                f"{exchange_order_id}: {e}"
            )
            return False

    async def _find_pending_order_by_clordid(self, symbol: str, clordid: str) -> str:
        """在交易所挂单列表中按 clOrdId 查找，返回 exchange_order_id；未找到返回空串。"""
        # P17: instType 需按 symbol 推导 —— 硬编码 "SWAP" 会漏查现货挂单
        # （spot_grid/spot_martingale 策略），与 manual_intervention 约定一致
        inst_type = "SPOT" if "-SWAP" not in symbol else "SWAP"
        try:
            pending = await asyncio.wait_for(
                asyncio.to_thread(self.okx_client.get_orders, inst_type),
                timeout=self._exchange_api_timeout
            )
            for ord_item in pending:
                if str(ord_item.get("clOrdId", "")) == clordid:
                    return str(ord_item.get("ordId", ""))
        except Exception as e:
            logger.warning(f"Failed to search pending orders by clOrdId={clordid}: {e}")
        return ""

    # ═══════════════════════════════════════════════════════════════
    # 生产级部分成交处理
    # ═══════════════════════════════════════════════════════════════

    def _is_symbol_blocked(self, symbol: str, strategy_name: str = "") -> bool:
        """检查 symbol+strategy 是否在退避期内（连续失败后暂时停止下单）。
        P2-细化退避维度：按 symbol+strategy 隔离，避免一个策略亏损阻塞同 symbol 其他策略。"""
        key = f"{symbol}:{strategy_name}" if strategy_name else symbol
        state = self._symbol_fail_state.get(key)
        if not state:
            return False
        now = time.time()
        # 退避期已过，清理状态
        if "blocked_until" in state and now >= state["blocked_until"]:
            self._symbol_fail_state.pop(key, None)
            return False
        if "blocked_until" in state:
            return True
        # 失败窗口外，重置计数
        if now - state.get("last_fail_time", 0) > self._fail_window:
            self._symbol_fail_state.pop(key, None)
            return False
        return False

    def _record_symbol_fail(self, symbol: str, reason: str = "", strategy_name: str = ""):
        """记录 symbol+strategy 下单失败，达到阈值后进入退避"""
        key = f"{symbol}:{strategy_name}" if strategy_name else symbol
        now = time.time()
        state = self._symbol_fail_state.get(key, {"fail_count": 0, "last_fail_time": 0})
        # 窗口外重置
        if now - state.get("last_fail_time", 0) > self._fail_window:
            state = {"fail_count": 0, "last_fail_time": 0}
        state["fail_count"] = state.get("fail_count", 0) + 1
        state["last_fail_time"] = now
        if state["fail_count"] >= self._max_fail_before_block:
            state["blocked_until"] = now + self._block_duration
            logger.warning(
                f"{key} blocked for {self._block_duration}s after "
                f"{state['fail_count']} consecutive failures (reason: {reason})"
            )
        self._symbol_fail_state[key] = state

    def _reset_symbol_fail(self, symbol: str, strategy_name: str = ""):
        """symbol+strategy 下单成功或持仓变化时重置失败计数"""
        key = f"{symbol}:{strategy_name}" if strategy_name else symbol
        self._symbol_fail_state.pop(key, None)

    def _check_margin_sufficient(self, symbol: str, quantity: float, price: float, leverage: int) -> bool:
        """预检保证金是否足够，避免直接发51008错误单"""
        try:
            if quantity <= 0 or price <= 0 or leverage <= 0:
                return False
            required_margin = quantity * price / leverage
            # 一次 REST 查询同时用于最低保证金校验 + 可用余额校验
            account_info = self.okx_client.get_account_info()
            if not account_info:
                logger.warning(f"Margin pre-check: account info unavailable for {symbol}, fail-closed (block order)")
                return False  # fail-closed：查询失败阻塞下单，避免保证金裸奔
            min_margin = self._get_effective_min_margin(account_info=account_info)
            if required_margin < min_margin:
                return False
            avail_bal = 0.0
            details = account_info.get("details", [])
            for detail in details:
                if detail.get("ccy") == "USDT":
                    avail_bal = float(detail.get("availBal", 0) or detail.get("availBal", "0"))
                    break
            if avail_bal <= 0:
                # 兜底用 totalEq - frozenBal
                total_eq = float(account_info.get("totalEq", 0))
                if total_eq > 0:
                    avail_bal = total_eq * 0.5  # 保守估计
            if avail_bal <= 0:
                return False
            # 可用余额必须大于所需保证金（留10%缓冲）
            return avail_bal >= required_margin * 1.1
        except Exception as e:
            logger.error(f"Margin pre-check exception for {symbol}: {e}, fail-closed (block order)")
            return False  # fail-closed：异常阻塞下单

    def _get_effective_min_margin(self, account_info=None) -> float:
        """获取有效的最小保证金：根据实际账户资金动态调整，小资金降低门槛"""
        base_min = self.config.get("trading", {}).get("min_margin_per_trade", 0.5)
        try:
            if account_info is None:
                account_info = self.okx_client.get_account_info()
            if account_info:
                total_equity = 0.0
                details = account_info.get("details", [])
                for detail in details:
                    if detail.get("ccy") == "USDT":
                        total_equity = float(detail.get("eq", 0))
                        break
                if total_equity <= 0:
                    total_equity = float(account_info.get("totalEq", 0))
                if total_equity > 0:
                    if total_equity >= 1000:
                        return base_min
                    elif total_equity >= 500:
                        return max(0.5, base_min * 0.7)
                    elif total_equity >= 200:
                        return max(0.2, base_min * 0.4)
                    elif total_equity >= 100:
                        return max(0.1, base_min * 0.2)
                    else:
                        return max(0.05, base_min * 0.1)
        except Exception as e:
            logger.debug(f"_get_effective_min_margin fallback to base_min: {e}")
        return base_min

    async def _ensure_trading_balance(self, required_margin: float) -> bool:
        """确保交易账户有足够余额，不足时从资金账户划转。

        S-await 深化：get_account_info / transfer_to_trading 均为同步 REST 阻塞调用，
        在 async 链路中直接调用会阻塞事件循环；挂起时还会卡死下单 worker。
        通过 to_thread 卸载到线程池 + wait_for 超时保护，超时则 fail-closed。
        """
        try:
            # 首次下单前：尝试划转资金到交易账户
            # 注意：统一账户模式下不需要划转（资金池共享），但标准账户需要
            if not self._funds_transferred:
                self._funds_transferred = True
                # S-await: 同步 REST 阻塞调用走 to_thread + 超时保护
                try:
                    account_info = await asyncio.wait_for(
                        asyncio.to_thread(self.okx_client.get_account_info),
                        timeout=self._ensure_balance_timeout,
                    )
                except asyncio.TimeoutError:
                    logger.error(
                        f"get_account_info TIMEOUT after {self._ensure_balance_timeout}s "
                        f"during funds transfer check, fail-closed (block order)"
                    )
                    return False
                if not account_info:
                    # fail-closed：账户查询失败时不得放行开仓
                    logger.error("Account info unavailable during funds transfer check, fail-closed (block order)")
                    return False
                try:
                    total_eq = float(account_info.get("totalEq") or 0)
                except (TypeError, ValueError):
                    total_eq = 0.0
                if total_eq > 0:
                    # 尝试划转，失败不阻塞（统一账户模式可能报58350）
                    transfer_amount = min(5.0, round(total_eq * 0.9, 2))
                    # S-await: 划转走 to_thread + 超时保护，挂起时 fail-closed
                    try:
                        success = await asyncio.wait_for(
                            asyncio.to_thread(
                                self.okx_client.transfer_to_trading, "USDT", transfer_amount
                            ),
                            timeout=self._ensure_balance_timeout,
                        )
                    except asyncio.TimeoutError:
                        logger.error(
                            f"transfer_to_trading TIMEOUT after {self._ensure_balance_timeout}s "
                            f"(amount={transfer_amount} USDT), skipping transfer (unified account fallback)"
                        )
                        # 划转超时不阻塞：统一账户模式资金池共享，跳过划转继续下单
                        success = False
                    if success:
                        await asyncio.sleep(0.5)
                        logger.info(f"Funds transferred: {transfer_amount} USDT (total_eq={total_eq:.2f})")
                    else:
                        logger.debug(f"Fund transfer skipped (unified account or already in trading)")
                return True

            # 后续检查
            return True
        except Exception as e:
            logger.error(f"Error ensuring trading balance: {e}, fail-closed (block order)")
            return False  # fail-closed：确保余额异常时阻塞下单

    def _get_effective_profit_cost_ratio(self, strategy_name: str = "", account_info=None) -> float:
        """获取有效的收益成本比：小资金适当降低要求

        P0-2 修复：删除 grid/spot_grid/spot_martingale 特殊通道（原 0.225 放行微利单，
        导致大量"赚不到手续费"的磨损交易）。统一使用 base_ratio 并按账户规模分档。
        """
        base_ratio = self.config.get("trading", {}).get("min_profit_cost_ratio", 2.0)

        try:
            if account_info is None:
                account_info = self.okx_client.get_account_info()
            if account_info:
                total_equity = 0.0
                details = account_info.get("details", [])
                for detail in details:
                    if detail.get("ccy") == "USDT":
                        total_equity = float(detail.get("eq", 0))
                        break
                if total_equity <= 0:
                    total_equity = float(account_info.get("totalEq", 0))
                if total_equity > 0:
                    if total_equity >= 1000:
                        return base_ratio
                    elif total_equity >= 200:
                        return max(1.5, base_ratio * 0.85)  # P0-2: 0.7→0.85 中账户也保持1.5+
                    else:
                        return max(1.5, base_ratio)  # P0-2: 0.5→1.0 小账户也需1.5倍覆盖成本
        except Exception as e:
            logger.debug(f"_get_leverage_safety_ratio fallback to base_ratio: {e}")
        return base_ratio

