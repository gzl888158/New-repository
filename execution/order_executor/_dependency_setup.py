"""Dependency injection setters for OrderExecutor components."""
import asyncio
import math
import time
from typing import Dict, Any, Optional
from loguru import logger
from kernel.capital_attrition_analyzer import CapitalAttritionAnalyzer
from kernel.direction_unifier import DirectionUnifier
from kernel.order_fingerprint_masker import OrderFingerprintMasker
from execution.order_lifecycle_manager import OrderStatus
from kernel.profit_optimizer import ProfitOptimizer
from ..slippage_optimizer import SlippageOptimizer
from ..order_persistence import OrderStore, PersistedOrderStatus, TradingGate


class DependencySetupMixin:
    """Dependency injection setters for OrderExecutor components."""


    def set_order_queue(self, order_queue):
        self._order_queue = order_queue

    def set_order_store(self, order_store: "OrderStore"):
        """注入订单持久化存储（重启挂单丢失修复）。"""
        self._order_store = order_store

    def set_trading_gate(self, gate: "TradingGate"):
        """注入下单闸门（同步/巡检未通过时阻止新委托）。"""
        self._trading_gate = gate

    # ── 订单持久化落盘（重启挂单丢失修复） ──────────────────

    def _persist_order_init(self, order_data: Dict[str, Any]):
        """订单创建（INIT）立即落盘，保证重启后能识别「已创建未受理」的订单。

        r152/L3：返回 True/False 供串行落盘链识别失败（失败补写判据）。
        """
        if self._order_store is None:
            return True
        try:
            # 归一化方向字段：策略层常只传 direction（long/short），需推导标准 side(buy/sell)/pos_side(long/short)。
            # 否则 orders 表（历史委托）的 side/pos_side 会存脏数据（side=long、pos_side=""），污染对账与后续分析。
            direction = str(order_data.get("direction", "") or "").strip().lower()
            pos_side = str(order_data.get("pos_side", "") or "").strip().lower()
            side = str(order_data.get("side", "") or "").strip().lower()

            # 平仓信号判定：与 _execute_order_impl 的 is_close_signal 保持一致。
            # 平仓信号的 direction 是「平仓 side」的归一化值（buy→long、sell→short），
            # 与持仓方向相反；若按开仓语义 normalize 会落反 pos_side。
            is_close = bool(order_data.get("reduce_only", False)) or bool(order_data.get("close_position", False))
            if not is_close:
                signal_type = str(order_data.get("signal_type", "") or "").strip().lower()
                is_close = any(st in signal_type for st in (
                    "stop_loss", "stop", "take_profit", "close", "reduce",
                    "liquidation", "margin_call", "exit", "trailing", "tp",
                ))

            # pos_side：显式值优先；否则按开仓/平仓语义从 direction 推导。
            if pos_side not in ("long", "short") and direction in ("long", "short", "buy", "sell"):
                normalized = DirectionUnifier.normalize(direction)
                pos_side = DirectionUnifier.opposite(normalized) if is_close else normalized

            # side：开仓与持仓同向、平仓反向（统一由 pos_side 推导，保证一致性）。
            if side not in ("buy", "sell") and pos_side in ("long", "short"):
                side = DirectionUnifier.to_side(
                    DirectionUnifier.opposite(pos_side) if is_close else pos_side
                )

            self._order_store.create_order({
                "trace_id": order_data.get("trace_id", ""),
                "symbol": order_data.get("symbol", ""),
                "side": side,
                "pos_side": pos_side,
                "order_type": order_data.get("order_type", ""),
                "price": order_data.get("price", 0),
                "quantity": order_data.get("quantity", 0),
                "strategy": order_data.get("strategy_name", ""),
                "cl_ord_id": order_data.get("clOrdId", ""),
                "raw_json": order_data,
            })
            return True
        except Exception as e:
            logger.warning(f"[order_persistence] init persist failed: {e}")
            return False

    def _persist_order_client_id(self, order_data: Dict[str, Any]):
        """回填 clOrdId：INIT 落盘时它还没生成，生成后必须补写。

        丢回执窗口（已提交交易所、尚未受理落盘）里，巡检只能靠 cl_ord_id 认出这笔
        INIT 残留单其实还在交易所活着；缺该字段则被无条件判成 REJECTED（账本与实盘背离）。
        """
        if self._order_store is None:
            return
        try:
            trace_id = order_data.get("trace_id", "")
            cl_ord_id = str(order_data.get("clOrdId", "") or "")
            if not trace_id or not cl_ord_id:
                return
            self._order_store.set_cl_ord_id(trace_id, cl_ord_id)
        except Exception as e:
            logger.warning(f"[order_persistence] client id persist failed: {e}")

    def _persist_order_pending(self, order_data: Dict[str, Any], exchange_order_id: str, quantity: float = None):
        """下单受理（INIT → PENDING）立即落盘，回填交易所 order_id。"""
        if self._order_store is None:
            return
        try:
            trace_id = order_data.get("trace_id", "")
            if not trace_id:
                return
            self._order_store.set_exchange_order_id(trace_id, exchange_order_id)
            self._order_store.transition_status(
                trace_id, PersistedOrderStatus.PENDING,
                exchange_order_id=exchange_order_id, quantity=quantity,
                # 回填归一化后的方向/订单类型/实发量（#206：INIT 落的是策略请求量，裁剪·混淆·复检都在其后且无人再改写 quantity）
                side=order_data.get("side", ""),
                pos_side=order_data.get("pos_side", ""),
                order_type=order_data.get("order_type", ""),
            )
        except Exception as e:
            logger.warning(f"[order_persistence] pending persist failed: {e}")

    def _persist_order_terminal(self, exchange_order_id: str, order_info: Dict[str, Any]):
        """订单终态（成交/撤单/失败）落盘。"""
        if self._order_store is None:
            return
        try:
            trace_id = order_info.get("trace_id", "")
            if not trace_id:
                return
            status_str = str(order_info.get("status", "")).lower()
            if status_str == "filled":
                new_status = PersistedOrderStatus.FILLED
            else:
                new_status = PersistedOrderStatus.CANCELLED
            filled_qty = order_info.get("filled_quantity")
            if filled_qty is None:
                filled_qty = order_info.get("filled_qty")
            if filled_qty is not None:
                filled_qty = float(filled_qty)
            # #426/#206：未知成交量保持 None（本次不携带，不覆盖已有值），不得塌成 0
            self._order_store.transition_status(
                trace_id, new_status, filled_quantity=filled_qty,
            )
        except Exception as e:
            logger.warning(f"[order_persistence] terminal persist failed: {e}")

    def _persist_order_rejected(self, order_data: Dict[str, Any], reject_reason: str = ""):
        """订单被风控/智能体/审计等拒绝（未受理，INIT → REJECTED）立即落盘。

        #142：同时落 reject_reason（调用方已有的 reason 字符串），使 364 笔/日拒单可归因。
        """
        if self._order_store is None:
            return
        try:
            trace_id = order_data.get("trace_id", "")
            if not trace_id:
                return
            self._order_store.transition_status(
                trace_id, PersistedOrderStatus.REJECTED, reject_reason=reject_reason)
        except Exception as e:
            logger.warning(f"[order_persistence] rejected persist failed: {e}")

    # ── r152/L3：per-trace 串行落盘链（门禁期零 SQLite 阻塞） ──────────

    def _enqueue_persist(self, trace_id: str, fn, *args):
        """把一次同步落盘追加到该 trace 的串行链，SQLite 永不跑在事件循环线程。

        同 trace 严格 FIFO（节点先 await 前驱）：transition_status 撞「行不存在」
        直接丢状态（#206 语义），INIT 未落地时后续落盘必须先排队。
        无运行中事件循环（脚本/同步测试）退化为直接调用，保持旧语义。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return fn(*args)
        chains = getattr(self, "_persist_chains", None)
        if chains is None:
            chains = self._persist_chains = {}
        key = str(trace_id or "")
        task = loop.create_task(self._run_persist_node(chains.get(key), key, fn, args))
        chains[key] = task
        return task

    async def _run_persist_node(self, prev, key: str, fn, args):
        """串行链节点：await 前驱 → to_thread 落盘 → 失败补写一次 → 链尾自清理。"""
        try:
            if prev is not None:
                try:
                    await prev
                except Exception:
                    pass
            ok = await asyncio.to_thread(fn, *args)
            if ok is False:
                logger.warning(
                    f"[order_persistence] persist failed, retrying once: {getattr(fn, '__name__', '?')}"
                )
                await asyncio.sleep(0.2)
                await asyncio.to_thread(fn, *args)
        except Exception as e:
            logger.warning(f"[order_persistence] async persist node failed: {e}")
        finally:
            chains = getattr(self, "_persist_chains", None)
            if chains is not None and chains.get(key) is asyncio.current_task():
                chains.pop(key, None)

    def _persist_order_init_async(self, order_data: Dict[str, Any]):
        """r152/L3：INIT 落盘入队即返（与内存生命周期解耦）；返回链任务供观测/测试。"""
        return self._enqueue_persist(
            order_data.get("trace_id", ""), self._persist_order_init, order_data
        )

    async def _persist_order_pending_async(self, order_data: Dict[str, Any],
                                          exchange_order_id: str, quantity: float = None):
        """PENDING 落盘走链并等待节点完成（不阻塞循环；同 trace 排在 INIT 之后）。"""
        task = self._enqueue_persist(
            order_data.get("trace_id", ""), self._persist_order_pending,
            order_data, exchange_order_id, quantity,
        )
        if asyncio.isfuture(task):
            await task

    async def _persist_order_terminal_async(self, exchange_order_id: str,
                                           order_info: Dict[str, Any]):
        """终态落盘走链并等待节点完成（排在 PENDING/REJECTED 之后）。"""
        task = self._enqueue_persist(
            order_info.get("trace_id", ""), self._persist_order_terminal,
            exchange_order_id, order_info,
        )
        if asyncio.isfuture(task):
            await task

    async def _persist_order_rejected_async(self, order_data: Dict[str, Any],
                                           reject_reason: str = ""):
        """拒单落盘走链并等待节点完成（排在 INIT 之后，避免撞「行不存在」）。"""
        if reject_reason:
            task = self._enqueue_persist(
                order_data.get("trace_id", ""), self._persist_order_rejected,
                order_data, reject_reason,
            )
        else:
            task = self._enqueue_persist(
                order_data.get("trace_id", ""), self._persist_order_rejected, order_data
            )
        if asyncio.isfuture(task):
            await task

    async def drain_persist_chains(self) -> None:
        """排空所有 trace 的落盘链（优雅停机/测试取证用）；单节点失败不阻断。"""
        for task in list(getattr(self, "_persist_chains", {}).values()):
            try:
                await task
            except Exception:
                pass

    def _record_close_reject_event(self, symbol: str, strategy_name: str, signal_type: str):
        """#234: 平仓拒绝事件落 JSONL，供策略侧 _sync_positions_with_exchange 读取。

        策略持仓同步发现交易所仍报持仓、但执行器连续无法平仓时，
        按此文件的累计计数强制清理 _position_state 中的幽灵仓，终结无限重试。
        """
        import json
        from pathlib import Path
        try:
            path = Path("data/close_reject_events.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            from datetime import datetime
            event = {
                "symbol": symbol,
                "strategy": strategy_name,
                "signal_type": signal_type,
                "ts": datetime.now().isoformat(),
            }
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.debug(f"[close_reject_event] write failed: {e}")

    async def _reject_order_async(
        self,
        order_id: Optional[str],
        order_data: Dict[str, Any],
        status: str = "failed",
    ) -> None:
        """统一异步拒绝路径 — 链路 await 模式深化。

        将 order_queue 状态更新、SQLite 拒绝落盘、生命周期 FAILED 三步聚合为
        单一异步入口，所有同步 I/O（SQLite transition_status 等）走 per-trace
        串行落盘链（to_thread 执行），避免在 _execute_order_impl 的 await 链路中
        阻塞事件循环，并保证同 trace 排在 INIT 落盘之后。

        与 _persist_order_rejected 的关系：本方法是它的 async 包装 + 队列/生命周期
        状态联动；调用方无需再单独调用 _persist_order_rejected。
        """
        if order_id:
            await self._order_queue.update_order_status(order_id, status)
        # #142：status 即拒因（rejected_by_cost/agent/auditor/duplicate_intent 等），一并落库
        await self._persist_order_rejected_async(order_data, status)
        await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)

    def _get_min_notional(self, symbol: str, price: float, strategy_name: str = "") -> float:
        """获取最低名义价值：确保每笔交易利润能覆盖手续费且有实际意义

        手续费来回 0.1%(taker*2)，要求利润 >= 手续费*3，按最低可接受利润率 0.5% 反算。
        网格/抢单/马丁策略：最低利润率 0.3%, 趋势/套利：最低利润率 0.5%
        """
        try:
            taker_fee = self.config.get("trading", {}).get("taker_fee_rate", 0.0005)
            round_trip_fee = taker_fee * 2  # 开平各一次

            # 按策略类型选择最低目标利润率
            low_margin_strategies = {"grid", "scalping", "spot_grid", "spot_martingale"}
            min_target_profit_pct = 0.003 if strategy_name in low_margin_strategies else 0.005

            # 安全利润 = 手续费 * 3 / 目标利润率 = 最低名义价值
            safe_profit_needed = round_trip_fee * 3
            min_notional = safe_profit_needed / min_target_profit_pct

            # 根据账户资金动态调整下限（P0-5: 缓存2秒，避免每笔订单REST调用）
            now = time.time()
            total_eq = 0.0
            if self._account_equity_cache and (now - self._account_equity_cache[1]) < self._account_equity_cache_ttl:
                total_eq = self._account_equity_cache[0]
            else:
                account_info = self.okx_client.get_account_info()
                if account_info:
                    total_eq = float(account_info.get("totalEq", 0))
                    self._account_equity_cache = (total_eq, now)

            if total_eq > 0:
                # 每笔交易占用不超过总资金的 25%（小资金场景放宽）
                max_per_trade = total_eq * 0.25
                # 但不低于 5 USDT（全链路统一开仓下限）
                local_floor = max(min(min_notional, max_per_trade), 5.0)
            else:
                local_floor = max(min_notional, 5.0)  # 统一 5.0 下限
            # 与欧易最小下单量对齐：minSz 换算的名义可能高于本地下限（如 BTC-USDT-SWAP≈5.95）
            info = self.okx_client.get_instrument_info(symbol) or {}
            min_sz = self._to_float_safe(info.get("minSz"))
            ct_val = self._to_float_safe(info.get("ctVal")) if info.get("instType") == "SWAP" else 1.0
            return max(local_floor, min_sz * ct_val * (price or 0.0))
        except Exception:
            return 5.0  # 统一 5.0 下限

    @staticmethod
    def _to_float_safe(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def set_profit_optimizer(self, profit_optimizer: ProfitOptimizer):
        self._profit_optimizer = profit_optimizer

    def set_fill_quality_tracker(self, tracker):
        """注入成交质量追踪器"""
        self._fill_quality_tracker = tracker

    def set_execution_quality_monitor(self, monitor):
        """注入算法执行质量监控器"""
        self._execution_quality_monitor = monitor

    def set_slippage_optimizer(self, optimizer: SlippageOptimizer):
        """注入滑点优化器，用于动态限价偏移和成交率优化"""
        self._slippage_optimizer = optimizer

    def set_fingerprint_masker(self, masker: OrderFingerprintMasker):
        """P1: 注入订单指纹混淆器（防针对量化第二层防护）"""
        self._fingerprint_masker = masker

    def set_risk_gate(self, risk_gate):
        """注入五层风控拦截器（用于L4单日开仓次数/连续亏损跟踪）"""
        self._risk_gate = risk_gate

    def set_capital_manager(self, capital_manager):
        """注入资金管理器（挂单锁定/成交转用/撤单解锁）"""
        self._capital_manager = capital_manager

    def set_risk_adjudicator(self, adjudicator):
        """P2: 注入独立风控裁决器（下单前最终裁决 + traceID 全链路串联）。"""
        self._risk_adjudicator = adjudicator

    def set_conditional_manager(self, conditional_manager):
        """注入条件单管理器（用于止盈后止损上移等联动操作）"""
        self._conditional_manager = conditional_manager

    def set_trade_cost_analyzer(self, analyzer):
        """注入精准交易成本分析器 - 杜绝磨损型交易"""
        self._trade_cost_analyzer = analyzer

    def _derive_expected_profit_pct(self, order_data: Dict[str, Any], price: float) -> float:
        """从策略止盈价推导真实预期盈利百分比，缺失时回退默认 1%。

        策略信号携带 take_profit（止盈价）而非 expected_profit_pct；若固定用默认
        1% 会让 TradeCostAnalyzer 高估微利/震荡交易的盈利能力，导致磨损交易逃逸。
        优先显式字段，其次由 |take_profit - price| / price 推导。
        """
        explicit = order_data.get("expected_profit_pct")
        if explicit:
            try:
                return max(0.0, float(explicit))
            except (TypeError, ValueError):
                pass
        tp = order_data.get("take_profit")
        if tp is not None and price:
            try:
                return abs(float(tp) - float(price)) / float(price)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        return 0.01

    def _derive_expected_hold_hours(self, order_data: Dict[str, Any]) -> float:
        """解析预期持仓期限；计划退出时点优先于最长持仓上限。"""
        strategy_name = str(order_data.get("strategy_name", "") or "")
        config = getattr(self, "config", {}) or {}
        strategy_config = (config.get("strategies", {}) or {}).get(strategy_name, {})
        candidates = (
            order_data.get("expected_hold_hours"),
            strategy_config.get("expected_hold_hours"),
            strategy_config.get("time_exit_after_hours"),
            strategy_config.get("max_hold_hours"),
            24.0,
        )
        for value in candidates:
            try:
                hours = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(hours) and hours > 0:
                return max(0.25, min(hours, 24.0 * 7))
        return 24.0

    def _get_market_volatility(self, symbol: str) -> Optional[float]:
        """获取币种真实 24h 振幅，供 TradeCostAnalyzer 震荡磨损校验；不可得返回 None。"""
        agent = getattr(self, "_intelligent_agent", None)
        if agent is not None and hasattr(agent, "get_symbol_volatility_amplitude"):
            try:
                return agent.get_symbol_volatility_amplitude(symbol)
            except Exception as e:
                logger.debug(f"_get_symbol_volatility_amplitude failed for {symbol}: {e}")
        return None

    @staticmethod
    def _classify_cost_reason(reason: str) -> str:
        """将 TradeCostAnalyzer 拦截原因归一化为细粒度 reason_code，便于事件聚合统计。

        原先统一归为 cost_blocked，导致「震荡空间不足」（企业级震荡磨损事前防护）
        与其它成本拦截在 /api/rejections/stats 中无法区分；此处按 reason 前缀细分，
        使新防护的拦截次数可被精确观测。
        """
        r = reason or ""
        mapping = [
            ("震荡空间不足", "insufficient_volatility"),
            ("预期盈利不足以覆盖成本", "profit_below_cost"),
            ("名义价值过低", "notional_too_low"),
            ("所需价格变动过大", "move_too_large"),
        ]
        for prefix, code in mapping:
            if r.startswith(prefix):
                return code
        return "cost_blocked"

    def set_trade_auditor(self, auditor):
        """注入交易审核器 - 全链路审核"""
        self._trade_auditor = auditor

    def set_adaptive_tp_sl_engine(self, engine):
        """注入统一自适应止损止盈引擎，用于下单兜底重算时自适应计算 SL/TP"""
        self._adaptive_tp_sl_engine = engine

    def set_intelligent_agent(self, agent):
        """注入智能交易体 - 自适应判断 + 成长性学习"""
        self._intelligent_agent = agent
        for sm in self._stop_managers.values():
            sm.set_regime_engine(agent)

    def set_rl_agent(self, rl_agent):
        """注入强化学习 Agent，用于交易反馈闭环（reward 计算 + MAB 策略评分更新）"""
        self._rl_agent = rl_agent

    def set_attrition_analyzer(self, analyzer: CapitalAttritionAnalyzer):
        """注入资金磨损分析器，用于记录交易手续费、滑点等磨损数据"""
        self._attrition_analyzer = analyzer

    def set_alert_manager(self, alert_manager):
        """注入告警管理器，用于框架外持仓(strategy=unknown)兜底告警"""
        self._alert_manager = alert_manager
        self._lifecycle_manager.set_alert_manager(alert_manager)

    def set_managed_position_symbols_provider(self, provider):
        """注入策略主动管理持仓 symbol 提供器（返回 set[str]，惰性求值）。

        用于重启对账区分框架外 orphan 与策略管理持仓（DB 记录可能被 P7-4 sync 污染）。
        """
        self._managed_position_symbols_provider = provider
