"""Risk monitor mixin — position sizing, profit lock, trailing TP, risk monitoring loops."""
import asyncio
from datetime import datetime
from typing import Dict, Any, NamedTuple, Optional
from loguru import logger

from core.risk_gate import RiskAction
from ._profit_lock_guard import (
    hold_verdict, probe_sl_trailing, probe_volatility_pct, prune_core_floors,
)


# r140（E3）：动态资金占比分层预算——优先级显式声明（旧实现为两段静默覆盖）。
#   focused_allocation：nano 专一模式（CapitalAdaptiveAllocator，聚焦 1.0 / 其余 0.0）
#   tier_budget：币种档位预算（AdaptivePositionSizer currencies.{tier}_settings.position_limit）
#   portfolio_allocator：组合分配器（AdaptiveController.get_allocation 三级池）
ALLOCATION_LAYER_PRECEDENCE = ("focused_allocation", "tier_budget", "portfolio_allocator")


class AllocationResolution(NamedTuple):
    """r140（E3）：动态资金占比解析结果——层级/理由可审计。"""
    allocation: Optional[float]
    layer: str
    reason: str


class RiskMonitorMixin:
        """Position risk monitoring, trailing TP, profit lock state, symbol freeze, unified position sizing."""

        def _reanchor_profit_optimizer_if_verified(self, account_equity: float) -> bool:
            """Align sizing with a verified zero-drawdown EquityMonitor baseline.

            A confirmed deposit, withdrawal, or transfer re-anchors EquityMonitor.
            In that state an older ProfitOptimizer peak is not comparable and would
            otherwise impose a stale position-size reduction. Any nonzero monitor
            drawdown or mismatched snapshot deliberately leaves the optimizer intact.
            """
            try:
                if not self.equity_monitor:
                    return False
                status = self.equity_monitor.get_equity_status()
                monitored_equity = float(status.get("current_equity", 0) or 0)
                monitored_drawdown = float(status.get("max_drawdown_pct", 0) or 0)
                if (
                    monitored_equity <= 0
                    or monitored_drawdown != 0.0
                    or abs(monitored_equity - account_equity)
                    > max(1.0, abs(account_equity) * 0.02)
                ):
                    return False
                return self.profit_optimizer.reanchor_equity_baseline(account_equity)
            except (AttributeError, TypeError, ValueError) as exc:
                logger.warning(f"ProfitOptimizer baseline alignment skipped: {exc}")
                return False

        def _get_current_drawdown(self) -> float:
            """P5: 获取当前回撤比例，用于自适应阈值调整"""
            try:
                if hasattr(self, 'profit_optimizer') and self.profit_optimizer:
                    return self.profit_optimizer.get_current_drawdown()
                if hasattr(self, 'trade_journal') and self.trade_journal:
                    return self.trade_journal.get_current_drawdown()
            except Exception:
                pass
            return 0.0

        def resolve_dynamic_allocation(self, strategy_name: str, symbol: str = "") -> "AllocationResolution":
            """r140（E3）：动态资金占比命名解析器——删除静默覆盖，优先级显式声明。

            优先级：focused_allocation > tier 档位预算 > portfolio_allocator。
              1) focused_allocation：nano 专一模式生效时，聚焦策略 1.0 / 其余 0.0；
                 本层直接胜出，组合分配器不再被调用（旧实现「先取值再覆写」的实质删除）。
              2) portfolio_allocator：未进入专一模式时取 AdaptiveController 动态占比
                 （DynamicAllocator 三级池 / allocation_shift 结果）。
              3) tier_budget：无任何动态占比来源时 allocation=None，由 AdaptivePositionSizer
                 按 currencies.{tier}_settings.position_limit 的币种档位预算下游裁剪
                 （与旧实现传入 None 的下游语义逐值等价）。
            组件异常按旧语义降级（聚焦层炸→组合层；组合层炸→tier 默认）；返回值与
            旧两段式实现行为等价（tests/unit/test_r140 等价矩阵逐例核对）。
            """
            try:
                ca = getattr(self, "capital_adaptive_allocator", None)
                if ca is not None and ca.is_focused_mode():
                    allocation = ca.get_strategy_allocation(strategy_name)
                    reason = "focused_strategy" if allocation == 1.0 else "focused_non_strategy"
                    return AllocationResolution(allocation=allocation,
                                                layer="focused_allocation", reason=reason)
            except Exception as e:
                logger.debug(f"resolve_dynamic_allocation focused layer error (fallback): {e}")
            try:
                ac = getattr(self, "adaptive_controller", None)
                if ac is not None and hasattr(ac, "get_allocation"):
                    allocation = ac.get_allocation(strategy_name, symbol=symbol)
                    if allocation is not None:
                        return AllocationResolution(allocation=allocation,
                                                    layer="portfolio_allocator",
                                                    reason="portfolio_dynamic")
            except Exception as e:
                logger.debug(f"resolve_dynamic_allocation portfolio layer error (fallback): {e}")
            return AllocationResolution(allocation=None, layer="tier_budget",
                                        reason="tier_position_limit_default")

        def _compute_unified_position_size(self, signal_dict: Dict[str, Any]):
            """统一自适应仓位计算（下单链路仓位口径收敛，供 SignalProcessor 注入调用）。

            把分散在各策略的仓位计算收敛为 AdaptivePositionSizer 单一口径，
            仅针对开仓信号（平仓/减仓由 SignalProcessor 的 is_close_sig 分流跳过）。

            数据源（均为同步读缓存/内存状态）：
              - 权益       account_manager.get_total_equity()
              - 策略表现   trade_journal.get_strategy_stats()
              - 权益乘数   equity_monitor.get_position_multiplier()
              - 市场状态   market_regime_engine.get_regime()
              - 回撤       _get_current_drawdown()

            返回 quantity（>0）或 None；None 表示 fail-open，调用方保持原 quantity。
            """
            try:
                cfg = self.config.get("adaptive_position_sizing", {})
                if not cfg.get("force_order_chain", True):
                    return None

                symbol = signal_dict.get("symbol", "")
                strategy_name = signal_dict.get("strategy_name", "") or "grid"
                price = float(signal_dict.get("price", 0) or 0)
                direction = signal_dict.get("direction", "long") or "long"
                if not symbol or price <= 0:
                    return None

                # 账户权益（回退 config total_capital）
                account_balance = 0.0
                try:
                    account_balance = float(getattr(self.account_manager, 'get_total_equity', lambda: 0)() or 0)
                except Exception:
                    account_balance = 0.0
                if account_balance <= 0:
                    account_balance = float(self.config.get("trading", {}).get("total_capital", 0) or 0)
                if account_balance <= 0:
                    return None

                # 策略历史表现
                stats: Dict[str, Any] = {}
                try:
                    stats = self.trade_journal.get_strategy_stats(strategy_name) or {}
                except Exception:
                    stats = {}

                # 权益模式乘数
                equity_multiplier = None
                try:
                    em = getattr(self, "equity_monitor", None)
                    if em is not None and hasattr(em, "get_position_multiplier"):
                        equity_multiplier = em.get_position_multiplier()
                except Exception:
                    equity_multiplier = None

                # 市场状态 regime + 波动率
                regime = "unknown"
                volatility = 0.0
                try:
                    me = getattr(self, "market_regime_engine", None)
                    if me is not None:
                        ro = me.get_regime()
                        if isinstance(ro, dict):
                            regime = ro.get("regime", "unknown") or "unknown"
                            volatility = float(ro.get("volatility", 0) or 0)
                except Exception:
                    pass

                # 信号强度（confidence 优先，其次 signal_quality.overall_score）
                signal_strength = float(signal_dict.get("confidence", 0.5) or 0.5)
                sq = signal_dict.get("signal_quality")
                if isinstance(sq, dict) and sq.get("overall_score"):
                    try:
                        signal_strength = float(sq["overall_score"])
                    except (ValueError, TypeError):
                        pass

                # 回撤
                drawdown = float(self._get_current_drawdown() or 0)

                # 止损距离（从 signal 的 stop_loss_price 推导）
                stop_distance = 0.0
                try:
                    sl_price = signal_dict.get("stop_loss_price")
                    if sl_price:
                        sl = float(sl_price)
                        if direction in ("short", "sell"):
                            stop_distance = sl - price if sl > price else 0.0
                        else:
                            stop_distance = price - sl if price > sl else 0.0
                except (ValueError, TypeError):
                    stop_distance = 0.0

                # r140（E3）：动态策略资金占比改经命名解析器（删除两段静默覆盖）。
                # 显式优先级 focused_allocation > tier 档位预算 > portfolio_allocator；
                # 旧行为（组合分配器取值→聚焦模式覆写）由解析器逐值等价承接。
                allocation_resolution = self.resolve_dynamic_allocation(strategy_name, symbol=symbol)
                dynamic_allocation = allocation_resolution.allocation
                # r160：聚焦层对非聚焦策略返回 0.0 → risk_fraction=kelly×乘数×0 恒零名义，
                # 统一仓位器恒 fail-open 回策略内部 sizing（单笔 2.9~3.2U 全被 5U 微单门拦）。
                # 此类情形回退配置口径 trading.{strategy}_allocation，由 min_risk_fraction
                # 地板（0.18）与 max_order_usdt（6.0）收口到 5.55~6.00U；聚焦门控不在此处改动。
                if allocation_resolution.layer == "focused_allocation" and float(dynamic_allocation or 0.0) <= 0.0:
                    logger.debug(
                        f"Unified sizing allocation fallback: {strategy_name} "
                        f"focused alloc=0.0 -> config trading.{strategy_name}_allocation"
                    )
                    dynamic_allocation = None

                # 资金利用率引擎仓位放大（boost_aggressive 时 > 1.0），
                # 解决小账户占用不足问题——把 idle-cash boost 传导进统一仓位口径。
                position_boost = 1.0
                try:
                    ac = getattr(self, "adaptive_controller", None)
                    if ac is not None and hasattr(ac, "get_position_boost"):
                        position_boost = float(ac.get_position_boost() or 1.0)
                except Exception:
                    position_boost = 1.0

                result = self.adaptive_position_sizer.compute(
                    symbol=symbol,
                    price=price,
                    account_balance=account_balance,
                    strategy_name=strategy_name,
                    win_rate=float(stats.get("win_rate", 0.5) or 0.5),
                    avg_win=float(stats.get("avg_win", 0) or 0),
                    avg_loss=float(stats.get("avg_loss", 0) or 0),
                    trade_count=int(stats.get("total_trades", 0) or 0),
                    regime=regime,
                    drawdown=drawdown,
                    signal_strength=signal_strength,
                    volatility=volatility,
                    equity_multiplier=equity_multiplier,
                    stop_distance=stop_distance,
                    allocation=dynamic_allocation,
                    direction=direction,
                    position_boost=position_boost,
                )

                if result.allowed and result.quantity > 0:
                    logger.info(
                        f"Unified sizing OK: {symbol} {strategy_name} boost={position_boost:.2f} "
                        f"qty={result.quantity:.6f} notional={result.notional:.2f} margin={result.margin:.2f}"
                    )
                    return result.quantity
                # #475：判词必须带入参，否则「零名义」无法区分焦点配额 0／余额 0／价格 0
                logger.debug(f"Unified sizing rejected for {symbol}: {result.reject_reason} [inputs] "
                             f"strategy={strategy_name} dir={direction} px={price:.8f} bal={account_balance:.4f} "
                             f"alloc={dynamic_allocation} alloc_layer={allocation_resolution.layer} "
                             f"alloc_reason={allocation_resolution.reason} boost={position_boost:.2f} "
                             f"notional={result.notional:.4f} qty={result.quantity:.8f}")
                return None
            except Exception as e:
                logger.debug(f"Unified position sizing provider error (fail-open): {e}")
                return None

        # ---- 复盘迭代回调 ----

        def _persist_quality_monitor_state(self):
            """持久化执行质量监控状态到文件"""
            import json
            import os
            try:
                path = os.path.join(os.path.dirname(__file__), "..", "data", "algo_orders",
                                   "quality_monitor.json")
                path = os.path.normpath(path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                data = {
                    "timestamp": datetime.now().isoformat(),
                    "status": self.execution_quality_monitor.get_status(),
                }
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            except Exception as e:
                logger.debug(f"Failed to persist quality monitor state: {e}")

        def _freeze_symbol(self, symbol: str, reason: str) -> None:
            """
            币种隔离：冻结单个币种的所有策略（不影响其他币种运行）

            1. 对支持 _extreme_vol_until 的策略：设置该 symbol 的暂停时间戳
            2. 冻结策略容器中该 symbol 的所有实例
            3. 该 symbol 的开仓信号在 signal_processor 层被拒绝（通过 risk_gate.is_symbol_frozen）
            4. 平仓信号仍然允许通过（冻结的币种仍可平仓止损）
            """
            logger.warning(f"⛔ Freezing symbol {symbol}: {reason}")
            try:
                import time as _time
                freeze_until = _time.time() + 600  # 冻结10分钟

                # 对所有策略设置 per-symbol 冻结
                strategies = [
                    self.grid_strategy, self.trend_strategy,
                    self.scalping_strategy, self.arbitrage_strategy,
                    self.spot_grid_strategy, self.spot_martingale_strategy
                ]
                for strategy in strategies:
                    if strategy and hasattr(strategy, '_extreme_vol_until'):
                        strategy._extreme_vol_until[symbol] = freeze_until
                        logger.debug(f"Froze {symbol} in {type(strategy).__name__}")

                # 冻结策略容器中该 symbol 的实例
                if hasattr(self, 'strategy_engine'):
                    container = self.strategy_engine._strategy_container
                    for instance in container.get_instances_by_symbol(symbol):
                        container.freeze_instance(instance.id, f"symbol_freeze: {reason}")

                logger.info(f"Symbol {symbol} frozen across all strategies (reason: {reason})")
            except Exception as e:
                logger.error(f"Error freezing symbol {symbol}: {e}")

        async def _position_risk_monitor_loop(self) -> None:
            """
            持仓风控监控循环（每5秒执行）

            统一职责：
            1. 同步账户/持仓/价格状态到五层风控拦截器（L1/L3/L4/L5 依赖这些状态）
            2. 执行 L3 持仓实时风控检查（爆仓预警、阶梯减仓、资金费率减仓）
            3. 执行 L5 紧急熔断检查（极端行情、网络断连）
            4. 触发动态减仓 / 止损全平 / 熔断平仓，循环持续运行
            """
            logger.info("Position risk monitor loop started (5s interval, unified RiskGate state sync)")
            while True:
                try:
                    await asyncio.sleep(self._get_loop_interval("position_risk_monitor", 5))

                    # ============ 1. 同步账户状态到 RiskGate（L1事前风控 + L4单日风控依赖）============
                    await self._sync_risk_gate_account_status()

                    # ============ 2. 同步持仓状态到 RiskGate（L3持仓实时风控 + L1单币种仓位上限依赖）============
                    await self._sync_risk_gate_positions()

                    # ============ 2.1 同步总敞口到 PortfolioRebalancer（P1: 总敞口硬限制）============
                    try:
                        positions = await asyncio.to_thread(self.okx_client.get_positions) or []
                        gross_notional = 0.0
                        for pos_data in positions:
                            pos = self.okx_client._parse_position(pos_data)
                            if pos and float(pos.quantity) != 0:
                                gross_notional += abs(float(pos.notional_usd) or (abs(float(pos.quantity)) * float(pos.mark_price)))
                        self.portfolio_rebalancer.update_gross_exposure(gross_notional)
                    except Exception as e:
                        logger.debug(f"Sync gross exposure failed (non-blocking): {e}")

                    # ============ 2.5 平仓黑名单币种持仓（释放被锁保证金）============
                    await self._close_blacklisted_positions()

                    # ============ 2.6 同步手动开单白名单到 L3，避免手动持仓被自动减仓 ============
                    self._sync_manual_override_to_risk_gate()

                    # ============ 3. 执行 L3 持仓实时风控检查 ============
                    results = self.risk_gate.check_positions()

                    for result in results:
                        if not result.passed:
                            logger.warning(f"L3 Position Risk: {result.reason}")

                            # 触发动态减仓 / 止损全平 / 熔断平仓
                            if result.action == RiskAction.CLOSE_ALL:
                                symbol = result.details.get("symbol", "")
                                logger.critical(f"L3 critical: closing {symbol}")

                                # 从 risk_gate 获取持仓详情用于构建平仓信号
                                pos_state = self.risk_gate._l3._position_states.get(symbol, {})
                                pos_side = pos_state.get("side", "long")
                                close_direction = "sell" if pos_side == "long" else "buy"

                                # 51169 防护：平仓前确认交易所实际存在对应方向持仓
                                if not self._has_exchange_position(symbol, pos_side):
                                    logger.warning(
                                        f"L3 skip closing {symbol} ({pos_side}): no matching exchange position"
                                    )
                                    self.risk_gate.update_position(
                                        symbol=symbol, entry_price=0, current_price=0,
                                        size=0, leverage=1, side=pos_side
                                    )
                                    continue

                                close_signal = {
                                    "signal_type": "stop_loss",
                                    "symbol": symbol,
                                    "direction": close_direction,
                                    "pos_side": pos_side,
                                    "reduce_only": True,
                                    "close_position": True,
                                    "price": pos_state.get("current_price", 0),
                                    "quantity": await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, pos_state.get("size", 0)),
                                    "leverage": pos_state.get("leverage", 1),
                                    "strategy_name": "risk_l3",
                                    "reason": result.reason,
                                    "priority": 999,
                                    "timestamp": datetime.now().isoformat()
                                }
                                try:
                                    await self.order_executor.handle_signal(close_signal)
                                except Exception as e:
                                    logger.error(f"Error executing L3 close: {e}")

                            elif result.action == RiskAction.REDUCE:
                                symbol = result.details.get("symbol", "")
                                action = result.details.get("action", "")
                                reduce_pct = 0.5
                                if "reduce_30" in action:
                                    reduce_pct = 0.3
                                elif "reduce_50" in action:
                                    reduce_pct = 0.5
                                elif "reduce_100" in action:
                                    reduce_pct = 1.0

                                # 从 risk_gate 获取持仓状态以构建完整的 reduce 信号
                                pos_state = self.risk_gate._l3._position_states.get(symbol, {})
                                pos_side = pos_state.get("side", "long")
                                current_price = pos_state.get("current_price", 0)
                                pos_size = pos_state.get("size", 0)
                                pos_leverage = pos_state.get("leverage", 1)

                                # 51169 防护：减仓前确认交易所实际存在对应方向持仓
                                if not self._has_exchange_position(symbol, pos_side):
                                    logger.warning(
                                        f"L3 skip reducing {symbol} ({pos_side}): no matching exchange position"
                                    )
                                    self.risk_gate.update_position(
                                        symbol=symbol, entry_price=0, current_price=0,
                                        size=0, leverage=1, side=pos_side
                                    )
                                    continue

                                reduce_qty = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, pos_size * reduce_pct)
                                close_direction = "sell" if pos_side == "long" else "buy"

                                reduce_signal = {
                                    "signal_type": "reduce_position",
                                    "symbol": symbol,
                                    "direction": close_direction,
                                    "pos_side": pos_side,
                                    "reduce_only": True,
                                    "reduce_ratio": reduce_pct,
                                    "price": current_price,
                                    "quantity": reduce_qty,
                                    "leverage": pos_leverage,
                                    "strategy_name": "risk_l3",
                                    "reason": result.reason,
                                    "priority": 500,
                                    "timestamp": datetime.now().isoformat()
                                }
                                try:
                                    await self.order_executor.handle_signal(reduce_signal)
                                except Exception as e:
                                    logger.error(f"Error executing L3 reduce: {e}")

                    # ============ 4. 执行 L5 紧急熔断检查 ============
                    l5_result = self.risk_gate._l5.check()
                    if not l5_result.passed and l5_result.action == RiskAction.CLOSE_ALL:
                        logger.critical(f"L5 Emergency: {l5_result.reason}")

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Error in position risk monitor: {e}")
                    await asyncio.sleep(self._get_loop_interval("position_risk_monitor", 5) * 2)

        async def _trailing_tp_monitor_loop(self) -> None:
            """统一利润锁定梯度监控循环。

            覆盖手工仓（OKX 网页/App 开的仓，无 strategy_name / 无开仓记录）与策略仓：
            对每个非零持仓按 symbol+posSide 逐 tick 输入梯度引擎，按「保本位移 →
            部分落袋 → 紧追踪」三级梯度逐步锁利，防止盈利回吐导致资金磨损。
            反转落袋统一由 ReversalTakeProfitEngine 处理；manual_override 持仓在本循环跳过。
            """
            if not self._tp_lock_enabled:
                logger.info("Profit lock engine disabled, loop not started")
                return

            interval = self._get_loop_interval("trailing_tp_monitor", self._tp_lock_check_interval)
            logger.info(f"Profit lock monitor started (interval={interval}s)")
            while True:
                try:
                    await asyncio.sleep(interval)
                    await self._check_trailing_take_profit()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Error in profit lock monitor: {e}")
                    await asyncio.sleep(interval * 2)

        def _init_profit_lock_audit_table(self) -> None:
            """初始化利润锁定审计表（记录每次锁利的动作、阶段、价格、pnl 等，供复盘）。"""
            import sqlite3
            conn = None
            try:
                conn = sqlite3.connect(self._profit_lock_db_path)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS profit_lock_audit (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        symbol VARCHAR(50),
                        pos_side VARCHAR(10),
                        action VARCHAR(10),
                        exit_reason VARCHAR(50),
                        phase VARCHAR(20),
                        entry_price FLOAT,
                        close_price FLOAT,
                        pnl_pct FLOAT,
                        peak_price FLOAT,
                        retrace_pct FLOAT,
                        quantity FLOAT,
                        notional FLOAT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.commit()
            except Exception as e:
                logger.warning(f"Failed to init profit_lock_audit table: {e}")
            finally:
                if conn:
                    conn.close()

        def _save_profit_lock_audit(
            self,
            symbol: str,
            pos_side: str,
            action: str,
            exit_reason: str,
            phase: str,
            entry_price: float,
            close_price: float,
            pnl_pct: float,
            peak_price: float,
            retrace_pct: float,
            quantity: float,
            notional: float,
        ) -> None:
            """落库单次利润锁定动作（失败不影响主下单流程）。"""
            import sqlite3
            conn = None
            try:
                conn = sqlite3.connect(self._profit_lock_db_path)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("""
                    INSERT INTO profit_lock_audit
                    (symbol, pos_side, action, exit_reason, phase, entry_price, close_price,
                     pnl_pct, peak_price, retrace_pct, quantity, notional)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    symbol, pos_side, action, exit_reason, phase, entry_price, close_price,
                    pnl_pct, peak_price, retrace_pct, quantity, notional,
                ))
                conn.commit()
            except Exception as e:
                logger.error(f"Failed to save profit_lock_audit: {e}")
            finally:
                if conn:
                    conn.close()

        def _init_profit_lock_state_table(self) -> None:
            """初始化利润锁定状态持久化表（symbol+pos_side 为唯一键）。"""
            import sqlite3
            conn = None
            try:
                conn = sqlite3.connect(self._profit_lock_db_path)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS profit_lock_state (
                        symbol VARCHAR(50),
                        pos_side VARCHAR(10),
                        state_json TEXT,
                        updated_at DATETIME,
                        PRIMARY KEY (symbol, pos_side)
                    )
                """)
                conn.commit()
            except Exception as e:
                logger.warning(f"Failed to init profit_lock_state table: {e}")
            finally:
                if conn:
                    conn.close()

        def _load_profit_lock_states(self) -> None:
            """启动时从 SQLite 恢复利润锁定梯度状态（跨重启续用）。"""
            import sqlite3
            conn = None
            try:
                conn = sqlite3.connect(self._profit_lock_db_path)
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT symbol, pos_side, state_json FROM profit_lock_state"
                ).fetchall()
            except Exception as e:
                logger.debug(f"No persisted profit_lock state: {e}")
                return
            finally:
                if conn:
                    conn.close()

            state_map: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                try:
                    import json
                    data = json.loads(row["state_json"])
                    state_map[f"{row['symbol']}:{row['pos_side']}"] = data
                except Exception as e:
                    logger.warning(f"Failed to parse profit_lock state for {row['symbol']}: {e}")
            if state_map:
                self.profit_lock_engine.restore_state(state_map)

        def _sync_profit_lock_state(self, active_keys: set) -> None:
            """把当前活跃持仓的锁利状态 upsert 到 SQLite，并清理已消失持仓的残留状态。

            active_keys 为 `symbol:pos_side` 集合；仅活跃仓位才落库，DB 中不再活跃的 key
            一并删除，避免重启后恢复幽灵锁利状态（例如已平仓仓位的保本/追踪进度）。
            """
            import sqlite3, json
            conn = None
            try:
                conn = sqlite3.connect(self._profit_lock_db_path)
                conn.execute("PRAGMA journal_mode=WAL")
                states = self.profit_lock_engine.dump_state()
                now = datetime.now().isoformat()
                # 1. upsert 活跃仓位状态
                for key, st in states.items():
                    if key not in active_keys:
                        continue
                    symbol, _, pos_side = key.partition(":")
                    conn.execute(
                        "INSERT OR REPLACE INTO profit_lock_state "
                        "(symbol, pos_side, state_json, updated_at) VALUES (?, ?, ?, ?)",
                        (symbol, pos_side, json.dumps(st, ensure_ascii=False), now),
                    )
                # 2. 删除 DB 中已无活跃持仓的残留状态
                try:
                    rows = conn.execute(
                        "SELECT symbol, pos_side FROM profit_lock_state"
                    ).fetchall()
                except Exception:
                    rows = []
                for symbol, pos_side in rows:
                    if f"{symbol}:{pos_side}" not in active_keys:
                        conn.execute(
                            "DELETE FROM profit_lock_state WHERE symbol = ? AND pos_side = ?",
                            (symbol, pos_side),
                        )
                conn.commit()
            except Exception as e:
                logger.warning(f"Failed to sync profit_lock state: {e}")
            finally:
                if conn:
                    conn.close()

        async def _check_trailing_take_profit(self) -> None:
            """单次利润锁定梯度检查：遍历所有非零持仓，按梯度引擎判定锁利动作并执行。"""
            try:
                positions = await asyncio.to_thread(self.okx_client.get_positions)
                if not positions:
                    positions = []

                active_keys = set()
                manual_symbols = self._manual_override_symbols()

                for pos_data in positions:
                    try:
                        position = self.okx_client._parse_position(pos_data)
                    except Exception:
                        continue
                    if not position or float(position.quantity) == 0:
                        continue

                    symbol = position.symbol
                    pos_side = position.side  # "long" / "short"
                    if pos_side not in ("long", "short"):
                        continue

                    # S6: 手动开单（manual_override）由用户自行管理，跳过自动锁利平仓
                    if symbol in manual_symbols:
                        continue

                    size_contracts = abs(float(position.quantity))
                    entry = float(position.avg_cost)
                    mark = float(position.mark_price)
                    leverage = int(position.leverage) if position.leverage > 0 else 1
                    notional = float(position.notional_usd)

                    # 忽略名义价值过小的零碎仓位（避免对无意义的小仓反复平仓）
                    if 0 < notional < self._tp_lock_min_notional:
                        continue

                    if entry <= 0 or mark <= 0:
                        continue

                    key = f"{symbol}:{pos_side}"
                    active_keys.add(key)

                    # 反转评分不再由本循环计算（S2 收敛：反转落袋统一走 ReversalTakeProfitEngine）
                    # S4: 止损优先仲裁 — 止损侧（保命移动止损）追踪态与止损价由旁路模块探测，
                    #     「紧者优先」：只有 SL 更紧时利润锁全平才让位，避免双信号重复平仓。
                    sl_trailing_active, sl_trailing_stop_price = probe_sl_trailing(
                        self.order_executor, symbol)

                    # 波动自适应：ATR/价格 用于把落袋梯度缩放到该标的真实波动幅度
                    volatility_pct = await probe_volatility_pct(self.order_executor, symbol, mark)

                    decision = self.profit_lock_engine.compute(
                        symbol=symbol,
                        pos_side=pos_side,
                        entry_price=entry,
                        current_price=mark,
                        breakeven_buffer=self.tp_sl_monitor.breakeven_buffer(),
                        sl_trailing_active=sl_trailing_active,
                        volatility_pct=volatility_pct,
                        sl_trailing_stop_price=sl_trailing_stop_price,
                    )

                    if decision.action == "none":
                        continue

                    # 51169 防护：确认交易所实际仍持有该方向仓位
                    if not self._has_exchange_position(symbol, pos_side):
                        self.profit_lock_engine.reset_position(symbol, pos_side)
                        continue

                    size = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, size_contracts)
                    close_direction = "sell" if pos_side == "long" else "buy"
                    is_full = decision.action == "full"
                    # 长线持仓深化：强趋势里的盈利多头不被强制落袋清光底仓，只释放非底仓部分；
                    # 释放比例低于 min_release_ratio 时整笔跳过（尘埃量不值得付一次全额往返成本）
                    hold = hold_verdict(getattr(self, "market_regime_engine", None), self.config,
                                        symbol, pos_side, decision.pnl_pct,
                                        1.0 if is_full else decision.partial_ratio, size)
                    close_qty = hold.released_quantity(size)
                    if hold.suppress or close_qty <= 0:
                        continue

                    close_signal = {
                        "signal_type": "take_profit",
                        "symbol": symbol,
                        "direction": close_direction,
                        "pos_side": pos_side,
                        "reduce_only": True,
                        "close_position": is_full,
                        "price": mark,
                        "quantity": close_qty,
                        "leverage": leverage,
                        "strategy_name": "profit_lock",
                        "exit_reason": decision.exit_reason,
                        "reason": (
                            f"{decision.exit_reason}: pnl={decision.pnl_pct:.2%}, "
                            f"peak={decision.peak_price}, action={decision.action}"
                        ),
                        "priority": 700,
                        "timestamp": datetime.now().isoformat(),
                    }

                    logger.warning(
                        f"Profit lock {decision.action} {symbol} {pos_side}: "
                        f"pnl={decision.pnl_pct:.2%}, reason={decision.exit_reason}, "
                        f"qty={close_qty:.6f}"
                    )
                    self._save_profit_lock_audit(
                        symbol=symbol,
                        pos_side=pos_side,
                        action=decision.action,
                        exit_reason=decision.exit_reason,
                        phase=decision.phase,
                        entry_price=entry,
                        close_price=mark,
                        pnl_pct=decision.pnl_pct,
                        peak_price=decision.peak_price,
                        retrace_pct=decision.retrace_pct,
                        quantity=close_qty,
                        notional=notional,
                    )
                    await self.order_executor.handle_signal(close_signal)

                    # 部分落袋后联动缩减策略层未触发的 TP 数量，防止后续 TP 重复减仓
                    if not is_full and hasattr(self.order_executor, "notify_partial_close"):
                        self.order_executor.notify_partial_close(symbol, close_qty)
                    # 外部落袋立即联动：剩余仓位止损上移到保本位（网格仓走策略层联动，
                    # 非网格仓由 EnhancedStopLoss.record_partial_close 同步完成）
                    if not is_full:
                        await self._uplift_sl_after_partial(symbol, entry)

                # 清理已平仓/消失仓位的梯度状态（防止残留导致误判）
                self.profit_lock_engine.prune(active_keys)
                prune_core_floors(self.config, active_keys)  # 底仓下限同样只跟随现存持仓
                # 同步持久化锁利状态（跨重启恢复 + 清理幽灵状态）
                self._sync_profit_lock_state(active_keys)
            except Exception as e:
                logger.error(f"Error in profit lock check: {e}")

        async def _uplift_sl_after_partial(self, symbol: str, entry_price: float) -> None:
            """外部落袋（利润锁定 partial）后立即联动剩余仓位止损上移到保本位。

            防止落袋后剩余仓位仍挂原始止损，行情反转把已落袋利润反噬为全额止损亏损。
            """
            try:
                pos_strategy = str(
                    getattr(getattr(self, "order_executor", None), "_position_strategy_map", {}).get(symbol, "") or ""
                )
            except Exception:
                pos_strategy = ""
            grid_strategy = getattr(self, "grid_strategy", None)
            if (
                pos_strategy == "grid"
                and grid_strategy is not None
                and hasattr(grid_strategy, "uplift_stop_loss_to_breakeven")
            ):
                try:
                    await grid_strategy.uplift_stop_loss_to_breakeven(symbol, entry_price=entry_price)
                except Exception as e:
                    logger.debug(f"Grid SL breakeven uplift failed for {symbol}: {e}")

        async def _sync_risk_gate_account_status(self) -> None:
            """同步账户状态到五层风控拦截器（equity / available_margin / daily_pnl / daily_start_equity）"""
            try:
                account = None
                # 优先使用 account_manager 缓存的最近有效账户数据
                if hasattr(self.account_manager, '_last_valid_account') and self.account_manager._last_valid_account:
                    account = self.account_manager._last_valid_account

                if account is None:
                    # 兜底：直接查询OKX
                    account_info = await self.okx_client.get_account_info_async()
                    if account_info:
                        account = self.okx_client._parse_account_info(account_info)

                if account is None or account.total_equity <= 0:
                    return

                equity = float(account.total_equity)
                available_margin = float(account.available_balance)
                # 日内盈亏：用浮动手盈近似（更精确的日初权益由 global_risk 跟踪）
                daily_pnl = float(account.unrealized_pnl)
                daily_start_equity = equity - daily_pnl  # 近似日初权益

                self.risk_gate.update_account_status(
                    equity=equity,
                    available_margin=available_margin,
                    daily_pnl=daily_pnl,
                    daily_start_equity=daily_start_equity
                )
                # 更新 L5 心跳，防止无持仓时误触发网络断开熔断
                self.risk_gate._l5.update_heartbeat()
            except Exception as e:
                logger.debug(f"RiskGate account status sync error: {e}")

