"""P0-2 / 台账 #422：执行器侧资金锁定记账与持有者解析。

注入到执行器的是 core.capital_manager.CapitalManager，它本身没有 lock_funds /
unlock_funds / convert_locked_to_used / reconcile_locked_capital；这四个方法属于它
持有的 capital_pool（CapitalPoolController）。历史上这里直接在 manager 上调用
⇒ 每笔锁资金必抛 AttributeError，且被降级成一行 DEBUG：_order_locked_amounts 恒空
⇒ reconcile_locked_capital() 恒早退 ⇒ 整套 P0-2 锁定资金机制从未在实盘运行
（账实不符的源头；实盘 2026-11-27 00:05 注资后首次真实出单才暴露）。

本模块把持有者解析、账本登记、成交转换、撤单解锁集中到一处，并把失败抬到可见
级别（节流 WARNING）。账本 _order_locked_amounts 是执行器侧对「哪些挂单占着钱」
的唯一权威记录：订单已在交易所挂着就是既成事实，池侧拒锁或解析失败都不能让账本
失明；是否真的加锁记在 pool_locked，保证加/解锁严格对称、池侧永不转负。

资金面定性（第 95 轮取证）：本模块只写 CapitalPoolController 的账，而实盘下单额度
与开仓门径全部走 AccountManager.get_available_capital / can_open_position、
capital_adaptive_allocator.evaluate_open 与交易所 availBal——grep 证明
allocate_capital / get_symbol_capital / get_capital_allocation / update_capital /
assign_leverage 在 tests 之外**零调用方**，故本接线为纯记账，不改变下单尺寸与门闸。
"""
import asyncio
import time
from typing import Any, Dict
from loguru import logger


class CapitalLockMixin:
    """资金锁定 API 的持有者解析 + 执行器侧锁定账本（P0-2/#422）。"""

    _CAPITAL_LOCK_METHODS = ("lock_funds", "unlock_funds", "convert_locked_to_used")
    _CAPITAL_LOCK_WARN_INTERVAL = 300.0

    def _warn_capital_lock(self, action: str, detail: Any) -> None:
        """接线/池侧失败必须可见（#422：静默 DEBUG 让缺陷活了整个 P0-2 生命周期）。"""
        now = time.time()
        if now - getattr(self, "_capital_lock_last_warn", 0.0) < self._CAPITAL_LOCK_WARN_INTERVAL:
            return
        self._capital_lock_last_warn = now
        manager = getattr(self, "_capital_manager", None)
        kind = type(detail).__name__ + " " if isinstance(detail, BaseException) else ""
        logger.warning(
            f"[CAPITAL_LOCK_WIRING] {action} failed on {type(manager).__name__}: {kind}{detail}"
        )

    def _capital_lock_api(self):
        """返回真正持有 lock/unlock/convert 的对象；无法解析时返回 None（并告警）。"""
        manager = getattr(self, "_capital_manager", None)
        if manager is None:
            return None
        candidates = [manager]
        pool = getattr(manager, "capital_pool", None)
        if pool is not None:
            candidates.append(pool)
        for candidate in candidates:
            if all(callable(getattr(candidate, name, None)) for name in self._CAPITAL_LOCK_METHODS):
                return candidate
        self._warn_capital_lock(
            "resolve_owner",
            f"neither {type(manager).__name__} nor capital_pool exposes {self._CAPITAL_LOCK_METHODS}",
        )
        return None

    def _capital_reconcile_api(self):
        """返回真正持有 reconcile_locked_capital 的对象。"""
        manager = getattr(self, "_capital_manager", None)
        if manager is None:
            return None
        if callable(getattr(manager, "reconcile_locked_capital", None)):
            return manager
        pool = getattr(manager, "capital_pool", None)
        if callable(getattr(pool, "reconcile_locked_capital", None)):
            return pool
        self._warn_capital_lock("resolve_reconcile_owner", "no reconcile_locked_capital owner")
        return None

    def _pool_locked_snapshot(self) -> Dict[str, float]:
        """池侧锁定读数（走公开 to_dict，避免 execution→core 的枚举依赖）。"""
        manager = getattr(self, "_capital_manager", None)
        pool = getattr(manager, "capital_pool", None) if manager is not None else None
        to_dict = getattr(pool, "to_dict", None)
        if not callable(to_dict):
            return {}
        try:
            pools = (to_dict() or {}).get("pools") or {}
            snapshot: Dict[str, float] = {}
            for name, data in pools.items():
                try:
                    snapshot[str(name)] = float((data or {}).get("locked", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
            return snapshot
        except Exception as err:
            self._warn_capital_lock("pool_locked_snapshot", err)
            return {}

    def _record_order_lock(self, symbol: str, amount: float, exchange_order_id: str) -> bool:
        """P0-2: 登记挂单占用（账本必记，池侧按 pool_locked 对称加解锁）。"""
        try:
            amt = float(amount or 0.0)
        except (TypeError, ValueError):
            return False
        if amt <= 0 or not exchange_order_id:
            return False

        pool_locked = False
        api = self._capital_lock_api()
        if api is not None:
            try:
                pool_locked = bool(api.lock_funds(symbol, amt))
                if not pool_locked:
                    self._warn_capital_lock(
                        "lock_funds_refused", "pool available < amount while order is live"
                    )
            except Exception as lock_err:
                self._warn_capital_lock("lock_funds", lock_err)

        entry = self._order_locked_amounts.setdefault(exchange_order_id, {})
        entry.update({"amount": amt, "symbol": symbol, "pool_locked": pool_locked})
        return True

    def _settle_order_lock_on_fill(self, exchange_order_id: str, symbol: str) -> bool:
        """P0-2: 成交后把锁定转为已用（仅当池侧确实加过锁）。"""
        entry = self._order_locked_amounts.pop(exchange_order_id, None)
        if entry is None:
            return False
        locked_amt = float(entry.get("amount", 0.0) or 0.0)
        sym = symbol or entry.get("symbol", "")
        if locked_amt <= 0 or not sym or not entry.get("pool_locked"):
            return False
        api = self._capital_lock_api()
        if api is None:
            return False
        try:
            api.convert_locked_to_used(sym, locked_amt)
        except Exception as conv_err:
            self._warn_capital_lock("convert_locked_to_used", conv_err)
            return False
        return True

    def _unlock_order_locked_funds(self, exchange_order_id: str, symbol: str = "") -> None:
        """P0-2: 撤单/过期时解锁锁定资金。"""
        entry = self._order_locked_amounts.pop(exchange_order_id, None)
        if entry is None:
            return
        locked_amt = float(entry.get("amount", 0.0) or 0.0)
        sym = symbol or entry.get("symbol", "")
        if locked_amt <= 0 or not sym or not entry.get("pool_locked"):
            return
        api = self._capital_lock_api()
        if api is None:
            return
        try:
            api.unlock_funds(sym, locked_amt)
        except Exception as unlock_err:
            self._warn_capital_lock("unlock_funds", unlock_err)

    async def reconcile_locked_capital(self) -> Dict[str, float]:
        """P0-2: 对账锁定资金 — 比较内部跟踪 vs 交易所实际挂单保证金。

        清理不再活跃的订单锁定记录，并用交易所实际挂单保证金修正内部偏差。
        触发条件不能只看账本：重启后账本清空而池侧仍有锁定（#422 之前池侧恒 0，
        所以这一层从未暴露）。两边都空才无需打扰交易所。
        """
        if getattr(self, "_capital_manager", None) is None:
            return {}
        if not self._order_locked_amounts and sum(self._pool_locked_snapshot().values()) <= 0.0:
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
            logger.warning(f"reconcile_locked_capital: exchange query failed: {e}")
            return {}

        reconcile_api = self._capital_reconcile_api()
        if reconcile_api is None:
            return {}
        return await asyncio.to_thread(reconcile_api.reconcile_locked_capital, actual_by_pool)
