"""Task infrastructure mixin — task registration, CPU binding, loop intervals, emergency ops."""
import asyncio
import psutil
from typing import Dict, Any
from loguru import logger
from datetime import datetime

from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol


class TaskInfraMixin:
    """Background task lifecycle, CPU pinning, loop interval management, and emergency ops."""

    def _has_live_strategy(self) -> bool:
        """探测是否有实盘策略正在运行（StrategyContainer 的 RUNNING/PAUSED 实例）。"""
        container = getattr(getattr(self, "strategy_engine", None), "_strategy_container", None)
        if container is None:
            return False
        try:
            return bool(container.get_active_instances())
        except Exception:
            return True

    def _setup_signal_routing(self):
        strategies = [
            self.grid_strategy, self.trend_strategy,
            self.scalping_strategy, self.arbitrage_strategy,
            self.spot_grid_strategy, self.spot_martingale_strategy
        ]
        self.signal_processor.setup_signal_routing(strategies, self.redis_cache)
        logger.info("Signal routing configured via SignalProcessor service")
        # #467：压测只封锁新增开仓；策略照常启动，既有持仓的止盈止损不停。
        if getattr(self, "strategy_manager", None) is not None:
            from services.signal_opening_block import install_opening_block_gate
            install_opening_block_gate(self.signal_processor, self.strategy_manager.get_opening_block_reason)
            logger.info("Stress opening-block gate installed into SignalProcessor (#467)")

    def _register_task(self, name: str, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks[name] = task

        def _on_task_done(t: asyncio.Task):
            self._tasks.pop(name, None)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.error(
                    f"Background task '{name}' raised unhandled exception: "
                    f"{type(exc).__name__}: {exc}"
                )

        task.add_done_callback(_on_task_done)
        return task

    async def _cancel_all_tasks(self) -> None:
        if not self._tasks:
            return
        logger.info(f"Canceling {len(self._tasks)} registered background tasks...")
        for name, task in list(self._tasks.items()):
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*[t for t in self._tasks.values()], return_exceptions=True)
        cancelled = sum(1 for r in results if isinstance(r, asyncio.CancelledError))
        remaining = sum(1 for r in results if not isinstance(r, asyncio.CancelledError))
        logger.info(f"Background tasks: {cancelled} cancelled, {remaining} completed normally")

    def _bind_cpu_cores(self):
        try:
            process = psutil.Process()
            high_priority_cores = self.config["hardware"]["high_priority_cores"]
            process.cpu_affinity(high_priority_cores)
            logger.info(f"Process bound to CPU cores: {high_priority_cores}")
        except Exception as e:
            logger.warning(f"Failed to bind CPU cores: {e}")

    @staticmethod
    def _has_running_loop() -> bool:
        """`_register_task` 需要运行中的循环；停栈/工作线程里没有，此时宁可不动手（#166）。"""
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def _emergency_close_all(self, reason: str) -> None:
        """一键全平（L5 熔断 / 合约风险回调）。

        #166：数量取自 `get_positions()`＝交易所**全量**持仓，实盘 2026-11-10 13:46
        网络断开 305s 就是这样真平了 19 张 SUI。所以逐仓先问归属，再问能不能派发，
        并且把结果写成一条可对账的回执，而不是「dispatched: N positions」这种虚数。
        """
        logger.critical(f"!!! EMERGENCY CLOSE ALL triggered: {reason} !!!")
        dispatched = skipped_protected = skipped_no_loop = skipped_unavailable = 0
        try:
            positions = self.okx_client.get_positions() if hasattr(self.okx_client, 'get_positions') else []
            if not positions:
                logger.warning("No positions to close in emergency")
                return
            for pos_data in positions:
                try:
                    position = self.okx_client._parse_position(pos_data)
                    if not position or float(position.quantity) == 0:
                        continue
                    if is_protected_symbol(position.symbol, "L5 紧急全平 close_all"):
                        guard_skip_receipt(position.symbol, "L5 紧急全平 close_all")
                        skipped_protected += 1
                        continue
                    if not hasattr(self.order_executor, 'handle_signal'):
                        logger.critical(f"Emergency close NOT dispatched for {position.symbol}: no order executor")
                        skipped_unavailable += 1
                        continue
                    if not self._has_running_loop():
                        logger.critical(f"Emergency close NOT dispatched for {position.symbol}: "
                                        f"no running event loop (fail-closed，不另起循环去市价平仓)")
                        skipped_no_loop += 1
                        continue
                    side = "sell" if position.side == "long" else "buy"
                    close_qty = self.okx_client.contracts_to_coins(position.symbol, abs(float(position.quantity)))
                    close_signal = {
                        "symbol": position.symbol,
                        "strategy_name": "system",
                        "signal_type": "emergency_close",
                        "direction": side,
                        "price": float(position.mark_price),
                        "quantity": close_qty,
                        "leverage": position.leverage,
                        "confidence": 1.0,
                        "reduce_only": True,
                        "pos_side": position.side,
                        "reason": f"emergency: {reason}",
                        "timestamp": datetime.now().isoformat(),
                        "priority": 999
                    }
                    self._register_task(
                        f"emergency_close_{position.symbol}",
                        self.order_executor.handle_signal(close_signal)
                    )
                    dispatched += 1
                    logger.critical(f"Emergency close dispatched: {position.symbol} qty={close_qty:.4f}")
                except Exception as e:
                    skipped_unavailable += 1
                    logger.error(f"Error closing {pos_data.get('instId', 'unknown')} in emergency: {e}")
            logger.critical(
                f"Emergency close_all receipt: dispatched={dispatched} skipped_protected={skipped_protected} "
                f"skipped_no_loop={skipped_no_loop} skipped_unavailable={skipped_unavailable} "
                f"of {len(positions)} exchange positions"
            )
        except Exception as e:
            logger.error(f"Error in emergency close_all: {e}")

    def _emergency_stop_strategies(self, reason: str) -> None:
        logger.critical(f"!!! EMERGENCY STOP ALL STRATEGIES: {reason} !!!")
        try:
            if hasattr(self, 'strategy_engine'):
                container = self.strategy_engine._strategy_container
                for instance in container.get_all_instances():
                    container.freeze_instance(instance.id, f"emergency: {reason}")
            logger.critical("All strategies frozen due to emergency")
        except Exception as e:
            logger.error(f"Error in emergency stop_strategies: {e}")

    def set_loop_intervals(self, intervals: Dict[str, int]) -> None:
        if not hasattr(self, '_loop_intervals'):
            self._loop_intervals = {}
        for k, v in intervals.items():
            if v and v > 0:
                self._loop_intervals[k] = v
        logger.debug(f"Loop intervals updated: {self._loop_intervals}")

    @staticmethod
    def _build_stress_test_engine(config: Dict[str, Any]):
        try:
            from backtest.stress_test import StressTestEngine
            return StressTestEngine(config)
        except Exception as e:
            logger.warning(f"Scheduler: failed to build StressTestEngine: {e}")
            return None

    def _get_loop_interval(self, name: str, default: int) -> int:
        base = default
        if hasattr(self, '_loop_intervals'):
            base = self._loop_intervals.get(name, default)
        cpu_overloaded = getattr(self.compute_scheduler, '_global_throttle_active', False) if hasattr(self, 'compute_scheduler') else False
        if cpu_overloaded:
            non_realtime = {'health_scoring', 'auto_recovery', 'monitoring', 'analysis',
                          'optimization', 'verification', 'learning', 'algo_orders_maintenance',
                          'intelligent_analysis', 'param_optimization'}
            if name in non_realtime:
                return base * 2
        return base
