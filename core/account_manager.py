"""账户与保证金管理模块，负责账户信息查询、策略资金分配、杠杆与风险敞口的实时监控和再平衡。"""
import asyncio
import math
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from loguru import logger

from kernel.external_flow import ExternalFlowLedger, ExternalTransferTracker
from kernel.external_trade_flow import is_foreign_position
from utils.helpers import safe_float
from kernel.manual_override_scope import (
    guard_skip_receipt,
    is_protected_symbol,
    protected_symbols,
)
from kernel.order_ownership import build_own_clordid


class AccountManager:
    def __init__(self, config: Dict[str, Any], okx_client, redis_cache, equity_monitor=None):
        self.config = config
        self.okx_client = okx_client
        self.redis_cache = redis_cache
        self.equity_monitor = equity_monitor
        self._capital_manager = None

        self._total_capital = config["trading"]["total_capital"]
        # #486：config 里的 total_capital 只是**种子**，不是账户读数。首次真实同步成功前，
        # 风控不得用它与磁盘恢复的回撤峰值相减（18:15:05 假回撤 71.8% → 真实平仓现场）。
        self._equity_verified = False
        # r117（#500）：圈存跟单权益，未知时为 0（不隔离，与旧行为一致）。
        self._ringfenced_strategy_equity = 0.0
        # r117d（#503）：引擎归属权益的账户级快照。foreign_upl 与 raw/ring 在同一个
        # 30s 同步段内算出——绝不让 5s 持仓环的 foreign 和 30s 的 raw 混搭，
        # 那是 18:06–18:11 幻影 10~30 USDT（engine 577→545）的来源。
        self._engine_book_provider = None
        self._foreign_unrealized_pnl = 0.0
        self._engine_equity = 0.0
        # r185（#503 配对）：ext 提供者（GlobalRisk.external_realized_since_boot）。
        # 注入后 ext 与 raw/ring/foreign_upl 在同一个 30s 快照段内一并扣除（配对）；
        # GlobalRisk 见 engine_equity_includes_external()=True 就不再减新 ext
        # （13:10 手动平仓 +3.02 被「旧快照 − 新 ext」扣两次 → 伪 −0.83% 时亏暂停）。
        self._external_realized_provider = None
        self._external_realized_at_snapshot = 0.0
        self._engine_snapshot_includes_ext = False
        self._equity_tick = 0
        self._trading_capital_ratio = config["trading"]["trading_capital_ratio"]
        self._max_total_leverage = config["trading"]["max_total_leverage"]
        self._strategy_allocations = {
            "grid": config["trading"].get("grid_allocation", 0.30),
            "trend": config["trading"].get("trend_allocation", 0.30),
            "scalping": config["trading"].get("scalping_allocation", 0.20),
            "arbitrage": config["trading"].get("arbitrage_allocation", 0.20),
            # 补全现货策略分配（之前缺失导致 can_open_position 对现货策略返回 False）
            "spot_grid": config["trading"].get("spot_grid_allocation", 0.12),
            "spot_martingale": config["trading"].get("spot_martingale_allocation", 0.10),
        }
        self._strategy_margin: Dict[str, float] = {}
        self._strategy_equity: Dict[str, float] = {}
        self._available_capital: Dict[str, float] = {}
        self._total_margin_used = 0.0
        self._total_unrealized_pnl = 0.0
        self._current_total_leverage = 0.0
        self._open_position_count = 0
        self._pending_orders: Dict[str, Dict[str, Any]] = {}

        # 交易所 API 超时保护
        self._exchange_api_timeout = config.get("execution", {}).get("exchange_api_timeout", 10.0)
        self._pending_orders_margin = 0.0

        # symbol -> strategy 精确映射（由策略实例注册，优先于 tier 启发式）
        # 用于区分 arbitrage/spot_grid/spot_martingale 等无法靠 symbol 后缀区分的策略
        self._symbol_strategy_map: Dict[str, str] = {}
        self._long_exposure = 0.0
        self._short_exposure = 0.0
        self._net_exposure = 0.0

        # 逐币种未实现盈亏（供 AGI 逐币种精细杠杆/间距守卫使用）
        self._symbol_unrealized_pnl: Dict[str, float] = {}

        # 逐币种现货持币余额（供 AGI 现货持有守卫使用）
        self._spot_holdings: Dict[str, float] = {}
        self._last_rebalance_time = datetime.now()
        self._rebalance_interval = timedelta(hours=4)
        self._monitor_task = None

        # 账户间划转流水识别（资金账户 ↔ 交易账户），逻辑见 kernel/external_flow.py
        # r122：水位落盘路径（跨停机回放提现/入金）；配置缺失时不做持久化（旧行为）。
        _ef_cfg = (config.get("risk", {}) or {}).get("external_flow", {}) or {}
        self._external_flow_tracker = ExternalTransferTracker(
            okx_client, state_path=_ef_cfg.get("state_path") or None)
        # r139（E4）：外部流 v2 账本（JSONL＋单调 watermark＋flows_since）。
        # 装载后 reanchor 以本账本为独家账单通道；legacy tracker 状态作迁移种子
        # （保证首次轮询仍回放停机期间流水，12-06 事故语义不变）。
        self._external_flow_ledger = ExternalFlowLedger(
            okx_client,
            dir_path=_ef_cfg.get("dir_path") or None,
            legacy_state_path=_ef_cfg.get("state_path") or None,
        )

    def consume_external_flow_delta(self) -> float:
        """取走并清零待消费的划转权益增量（供 GlobalRisk 平移日/时/周起始权益）。"""
        return self._external_flow_tracker.consume_risk_delta()

    def set_capital_manager(self, capital_manager) -> None:
        """r182: 注入 CapitalManager，外部资金流后同步资金池基座。"""
        self._capital_manager = capital_manager

    def get_external_flow_ledger(self):
        """r139（E4）：外部流 v2 账本（PeriodBaselineReanchor 消费切换用）。"""
        return self._external_flow_ledger

    def is_external_flow_baseline_ready(self) -> bool:
        """r122：首次轮询（含跨停机流水回放）是否完成，供风控启动宽限解除。"""
        return self._external_flow_tracker.baseline_ready

    def get_account_info(self) -> Optional[Dict[str, Any]]:
        """获取账户信息（供 signal_processor 等调用）"""
        try:
            info = self.okx_client.get_account_info()
            # 源头告警：查询返回空（不抛异常），下游 fail-closed；r234 本地鉴权门闩短路时已限频告警，不每轮刷 WARNING。
            if info is None and getattr(self.okx_client, "private_auth_blocked", False) is not True:
                logger.warning("Account info query returned None (empty response)")
            return info
        except Exception as e:
            logger.warning(f"Failed to get account info: {e}")
            return None

    async def start(self):
        if self._monitor_task is None:
            self._monitor_task = asyncio.create_task(self._monitor_loop())
            logger.info("AccountManager started")

    async def _monitor_loop(self):
        while True:
            await self._update_account_status()
            await self._update_pending_orders()
            await self._check_leverage_exposure()
            await asyncio.sleep(30)

    async def _update_account_status(self):
        try:
            account_info = await self.okx_client.get_account_info_async()
            account = None
            if account_info:
                account = self.okx_client._parse_account_info(account_info)
                self._spot_holdings = self._extract_spot_holdings(account_info)
            positions = await self.okx_client.get_positions_async()
            if not positions:
                positions = []

            # 降级方案：API返回的账户信息不完整或失败时，用持仓数据估算
            if not account or account.used_margin == 0 or account.total_equity == 0:
                account = self._estimate_account_from_positions(positions, account)
            self._total_unrealized_pnl = account.unrealized_pnl
            self._total_margin_used = account.used_margin

            # 用真实账户权益同步资金基准（#491：只认原始载荷 totalEq>0 的真读数，种子不许升格 verified）
            equity_write_ok = False
            if account.total_equity > 0 and safe_float((account_info or {}).get("totalEq")) > 0:
                self._total_capital = float(account.total_equity)
                self._equity_verified = True
                equity_write_ok = True

            # r117（#500/r117c）：跟单/策略圈存权益（smtSyncEq/spotCopyTradingEq）。
            # ⚠ 必须与 `_total_capital` 写点同处一个同步段（中间不得有 await）：
            # 若在 get_positions_async 之前写 ring，每次 30s 刷新都有一段
            # 「新 ring + 旧 raw」窗口，风险环读到会造出 ±Δring（实测 5.4 USDT
            # ≈0.93%）的幻影引擎权益——正对着 1% 的 hourly 门与 rapid_drawdown。
            # 只认原始载荷；载荷缺失时保留上一次读数（0 = 未知，按旧行为不隔离）。
            if account_info:
                try:
                    from core.account_equity import parse_equity_breakdown
                    self._ringfenced_strategy_equity = float(
                        parse_equity_breakdown(account_info).ringfenced_equity)
                except Exception as e:
                    logger.debug(f"ringfenced equity parse failed: {e}")
            self._strategy_margin = {}
            self._strategy_equity = {}
            self._long_exposure = 0.0
            self._short_exposure = 0.0
            self._symbol_unrealized_pnl = {}
            open_count = 0

            # r117d（#503）：foreign_upl 与 raw/ring 同一同步段计算。
            book = self.get_engine_book_symbols()
            protected = protected_symbols()
            foreign_upl = 0.0
            for pos_data in positions:
                position = self.okx_client._parse_position(pos_data)
                if position:
                    if (is_foreign_position(position.symbol, book)
                            or position.symbol in protected):
                        foreign_upl += float(position.unrealized_pnl)
                    if abs(float(position.quantity)) > 0:
                        open_count += 1
                    strategy = self._infer_strategy_from_symbol(position.symbol)
                    if strategy not in self._strategy_margin:
                        self._strategy_margin[strategy] = 0.0
                        self._strategy_equity[strategy] = 0.0

                    self._strategy_margin[strategy] += position.margin
                    self._strategy_equity[strategy] += position.unrealized_pnl
                    self._symbol_unrealized_pnl[position.symbol] = (
                        self._symbol_unrealized_pnl.get(position.symbol, 0.0)
                        + float(position.unrealized_pnl)
                    )

                    position_value = float(position.quantity) * position.mark_price
                    if position.side == "long":
                        self._long_exposure += position_value
                    else:
                        self._short_exposure += position_value

            self._open_position_count = open_count
            self._net_exposure = abs(self._long_exposure - self._short_exposure)

            # r117d（#503）：引擎归属权益快照与 raw/ring 同段提交（无 await）。
            # 5s 持仓环的 foreign 只做诊断与回退，不再混入本快照的算术。
            # r185：ext（框架外已实现）也在此同段读取并扣除——四项同段配对提交。
            if equity_write_ok:
                self._foreign_unrealized_pnl = foreign_upl
                ext_at_snapshot, ext_applied = self._read_external_realized()
                self._external_realized_at_snapshot = ext_at_snapshot
                self._engine_snapshot_includes_ext = ext_applied
                self._engine_equity = max(
                    0.0,
                    self._total_capital - self._ringfenced_strategy_equity
                    - foreign_upl - ext_at_snapshot,
                )
                self._equity_tick += 1

            trading_capital = self._total_capital * self._trading_capital_ratio
            for strategy, allocation in self._strategy_allocations.items():
                allocated = trading_capital * allocation
                used = self._strategy_margin.get(strategy, 0)
                self._available_capital[strategy] = max(0, allocated - used)

            if account.total_equity > 0:
                self._current_total_leverage = (self._total_margin_used + abs(self._total_unrealized_pnl)) / account.total_equity

            self.redis_cache.set_account_info(account)
            self._last_valid_account = account

            # ── 账户间划转流水：小额划转低于百分比阈值时的精确识别 ──
            await self._external_flow_tracker.poll()
            # r139（E4）：v2 全量账单账本（60s 节流轮询，只读 asset/bills）
            await self._external_flow_ledger.poll()

            # ── 喂入 EquityMonitor：企业级资金变动自适应检测（#491：种子不许喂，12:10:53 假提现即此来）──
            if self.equity_monitor is not None and account.total_equity > 0 and safe_float((account_info or {}).get("totalEq")) > 0:
                flow = self._external_flow_tracker.consume_equity_delta()
                engine_feed = self.get_engine_equity() if equity_write_ok else 0.0
                if engine_feed > 0:
                    # r117d：监视器直接吃引擎口径，自身不再做外部减法（旧调整量退役）。
                    # 与 GlobalRisk 的 push(0) 保持同一裁决：engine 模式调整量恒为 0。
                    try:
                        self.equity_monitor.set_equity_adjustment(0.0)
                    except Exception as e:
                        logger.debug(f"equity monitor adjustment reset failed: {e}")
                    feed_equity = engine_feed
                    feed_upl = account.unrealized_pnl - self.get_foreign_unrealized_pnl()
                else:
                    feed_equity = account.total_equity
                    feed_upl = account.unrealized_pnl
                event = self.equity_monitor.feed(
                    equity=feed_equity,
                    available=account.available_balance if hasattr(account, 'available_balance') else 0.0,
                    margin=account.used_margin,
                    upl=feed_upl,
                    external_flow=flow,
                )
                if event:
                    logger.info(f"EquityMonitor event: {event.event_type.value} "
                                f"(equity={feed_equity:.2f}, change={event.change_pct:.2%})")
                    if event.event_type.value in ("deposit", "withdrawal"):
                        old_cap = self.config.setdefault("trading", {}).get("total_capital", 0.0)
                        self.config["trading"]["total_capital"] = self._total_capital
                        logger.warning(f"[CapitalBaseSync] {event.event_type.value}: config total_capital "
                                       f"{safe_float(old_cap, 0.0):.2f} -> {self._total_capital:.2f} (in-memory only)")
                        if self._capital_manager is not None:
                            self._capital_manager.update_capital(self._total_capital)

            logger.debug(f"Account updated: margin={self._total_margin_used:.2f}, PnL={self._total_unrealized_pnl:.2f}, "
                        f"leverage={self._current_total_leverage:.2f}x, net_exposure={self._net_exposure:.2f}")
        except Exception as e:
            logger.error(f"Failed to update account status: {e}")

    def _estimate_account_from_positions(self, positions, partial_account=None):
        """降级方案：用持仓数据估算账户信息"""
        from core.models import AccountInfo

        total_equity = 0.0
        used_margin = 0.0
        unrealized_pnl = 0.0

        if partial_account:
            total_equity = partial_account.total_equity
            unrealized_pnl = partial_account.unrealized_pnl
            if partial_account.used_margin > 0:
                used_margin = partial_account.used_margin

        # 从持仓数据计算已用保证金和未实现盈亏
        pos_used_margin = 0.0
        pos_upl = 0.0
        for pos_data in positions:
            position = self.okx_client._parse_position(pos_data)
            if position:
                pos_used_margin += position.margin
                pos_upl += position.unrealized_pnl

        if used_margin == 0 and pos_used_margin > 0:
            used_margin = pos_used_margin

        if unrealized_pnl == 0 and pos_upl != 0:
            unrealized_pnl = pos_upl

        # 如果总权益为0，使用上次有效账户数据
        if total_equity == 0 and hasattr(self, '_last_valid_account') and self._last_valid_account:
            total_equity = self._last_valid_account.total_equity
            if used_margin == 0:
                used_margin = self._last_valid_account.used_margin

        # 最终降级：使用配置的总资金
        if total_equity == 0:
            total_equity = self._total_capital

        margin_rate = used_margin / total_equity if total_equity > 0 else 0.0

        return AccountInfo(
            total_equity=total_equity,
            available_balance=max(0, total_equity - used_margin),  # equity已含unrealized_pnl，不应再减
            used_margin=used_margin,
            unrealized_pnl=unrealized_pnl,
            margin_rate=margin_rate,
            timestamp=datetime.now()
        )

    async def _update_pending_orders(self):
        try:
            orders = await asyncio.wait_for(
                asyncio.to_thread(self.okx_client.get_orders),
                timeout=self._exchange_api_timeout
            )
            if not orders:
                self._pending_orders = {}
                self._pending_orders_margin = 0.0
                return

            pending_margin = 0.0
            new_pending_orders = {}

            for order_data in orders:
                order_id = order_data.get("ordId", "")
                if not order_id:
                    continue

                state = order_data.get("state", "")
                if state not in ("live", "pending"):
                    continue

                symbol = order_data.get("instId", "")
                side = order_data.get("side", "")
                order_type = order_data.get("ordType", "")
                quantity = float(order_data.get("sz", "0"))
                price = float(order_data.get("px", "0"))
                leverage = int(order_data.get("lever", "1"))

                margin = quantity * price / leverage if leverage > 0 else 0
                pending_margin += margin

                new_pending_orders[order_id] = {
                    "symbol": symbol,
                    "side": side,
                    "type": order_type,
                    "quantity": quantity,
                    "price": price,
                    "leverage": leverage,
                    "margin": margin,
                    "state": state,
                    "strategy": self._infer_strategy_from_symbol(symbol)
                }

            self._pending_orders = new_pending_orders
            self._pending_orders_margin = pending_margin

            logger.debug(f"Pending orders: {len(self._pending_orders)} orders, margin={pending_margin:.2f}")
        except Exception as e:
            # #157：str(asyncio.TimeoutError()) 是空串，只打 {e} 会让实盘每天 52 条 ERROR 无归因
            logger.error(f"Failed to update pending orders: {type(e).__name__}: {e}")

    def register_symbol_strategy(self, symbol: str, strategy_name: str) -> None:
        """注册 symbol -> strategy 精确映射，优先于 tier 启发式推断。

        用于区分 arbitrage/spot_grid/spot_martingale 等无法仅靠 symbol 后缀区分的策略。
        """
        self._symbol_strategy_map[symbol] = strategy_name

    def _infer_strategy_from_symbol(self, symbol: str) -> str:
        # 1) 显式映射优先（由策略实例在启动时注册）
        if symbol in self._symbol_strategy_map:
            return self._symbol_strategy_map[symbol]

        # 2) 现货标的（-USDT 且非 -USDT-SWAP）：按启用的现货策略兜底，避免误判为 trend/grid/scalping
        if symbol.endswith("-USDT") and not symbol.endswith("-USDT-SWAP"):
            strategies = self.config.get("strategies", {})
            if strategies.get("spot_grid", {}).get("enabled", False):
                return "spot_grid"
            if strategies.get("spot_martingale", {}).get("enabled", False):
                return "spot_martingale"
            return "spot_grid"

        # 3) 合约标的：保留 tier 启发式
        tier = self._get_tier_from_symbol(symbol)
        if tier == "tier1":
            return "trend"
        elif tier == "tier2":
            return "grid"
        elif tier == "tier3":
            return "scalping"
        return "grid"

    def _get_tier_from_symbol(self, symbol: str) -> str:
        base = symbol.replace("-USDT", "")
        for tier in ["tier1", "tier2", "tier3"]:
            if base in self.config["currencies"].get(f"{tier}_symbols", []):
                return tier
        return "tier2"

    async def _check_leverage_exposure(self):
        total_leverage_with_pending = (self._total_margin_used + self._pending_orders_margin + abs(self._total_unrealized_pnl)) / max(self._total_capital * self._trading_capital_ratio, 1)

        if total_leverage_with_pending >= self._max_total_leverage:
            logger.warning(f"Total leverage (with pending) {total_leverage_with_pending:.2f}x exceeds max {self._max_total_leverage}x")
            await self._reduce_exposure()

    async def _reduce_exposure(self):
        positions = await self.okx_client.get_positions_async()
        if not positions:
            return

        position_list = []
        for pos_data in positions:
            position = self.okx_client._parse_position(pos_data)
            if position:
                pnl_ratio = position.unrealized_pnl / position.margin if position.margin > 0 else 0
                position_list.append({
                    "position": position,
                    "pnl_ratio": pnl_ratio,
                    "leverage": position.leverage
                })

        position_list.sort(key=lambda x: (x["pnl_ratio"], -x["leverage"]))

        target_leverage = self._max_total_leverage * 0.9
        while self._current_total_leverage > target_leverage and position_list:
            item = position_list.pop(0)
            position = item["position"]
            if is_protected_symbol(position.symbol, "账户总杠杆超限减仓"):
                guard_skip_receipt(position.symbol, "账户总杠杆超限减仓")
                continue  # 手动开单仓不碰；杠杆只能靠本系统自己的仓压下来

            side = "sell" if position.side == "long" else "buy"
            pos_contracts = abs(float(position.quantity))
            reduce_quantity = pos_contracts * 0.3

            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        # #202: 原实现把交易所**张数**直接喂给 `place_order(quantity=)`
                        # （该入口对 SWAP 期望**币数**），下单量放大 1/ctVal；且不传
                        # reduce_only ⇒ 双向持仓模式会朝反方向**开新仓**、净模式会把仓位
                        # 翻向。改走减仓量纲正门，并补上可归因 clOrdId（#190 同族）。
                        self.okx_client.place_reduce_market,
                        position.symbol,
                        side,
                        position_contracts=pos_contracts,
                        target_contracts=reduce_quantity,
                        leverage=position.leverage,
                        clOrdId=build_own_clordid(self.config, position.symbol,
                                                  tag="lev", strategy="account_risk"),
                        reason="账户总杠杆超限减仓",
                    ),
                    timeout=self._exchange_api_timeout
                )
                if result and not result.get("_failed"):
                    logger.info(f"Reduced exposure: {position.symbol}, reduced {reduce_quantity:.4f} 张")
                else:
                    logger.error(
                        f"[#202] 杠杆减仓未成交 {position.symbol}: "
                        f"sCode={(result or {}).get('sCode') or 'None'} "
                        f"sMsg={(result or {}).get('sMsg') or ''}"
                    )
            except Exception as e:
                logger.error(f"Failed to reduce exposure: {e}")

            await self._update_account_status()

    def get_available_capital(self, strategy_name: str) -> float:
        available = self._available_capital.get(strategy_name, 0.0)
        pending_for_strategy = sum(
            order["margin"] for order in self._pending_orders.values()
            if order["strategy"] == strategy_name
        )
        return max(0, available - pending_for_strategy)

    def get_strategy_margin(self, strategy_name: str) -> float:
        return self._strategy_margin.get(strategy_name, 0.0)

    def get_strategy_equity(self, strategy_name: str) -> float:
        return self._strategy_equity.get(strategy_name, 0.0)

    def get_total_margin_used(self) -> float:
        return self._total_margin_used

    def get_total_unrealized_pnl(self) -> float:
        return self._total_unrealized_pnl

    def get_symbol_unrealized_pnl(self) -> Dict[str, float]:
        """返回逐币种未实现盈亏 {symbol: upl}，供 AGI 逐币种精细杠杆/间距守卫使用。"""
        return dict(self._symbol_unrealized_pnl)

    @staticmethod
    def _extract_spot_holdings(account_info: Dict[str, Any]) -> Dict[str, float]:
        """从 /account/balance 的 details 中提取逐币种现货持币余额（非 USDT、cashBal>0）。

        - 现货持有 = 非 USDT 币种的现货现金余额（cashBal，回退 availBal）。
        - 逐币种余额为各币种本位数量（BTC/ETH 等），AGI 侧用「持币种类数」做
          过度分散收敛，不依赖估值（避免引入实时价格与换算复杂度）。
        """
        holdings: Dict[str, float] = {}
        details = account_info.get("details", []) if isinstance(account_info, dict) else []
        for d in details:
            if not isinstance(d, dict):
                continue
            ccy = str(d.get("ccy", "") or "")
            if not ccy or ccy == "USDT":
                continue
            cash = safe_float(d.get("cashBal"), safe_float(d.get("availBal"), 0.0))
            if cash > 0:
                holdings[ccy] = cash
        return holdings

    def get_spot_holdings(self) -> Dict[str, float]:
        """返回逐币种现货持币余额 {ccy: 余额}，供 AGI 现货持有守卫使用。"""
        return dict(self._spot_holdings)

    def get_current_leverage(self) -> float:
        return self._current_total_leverage

    def get_pending_orders(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._pending_orders)

    def get_pending_margin(self) -> float:
        return self._pending_orders_margin

    def get_net_exposure(self) -> float:
        return self._net_exposure

    def get_long_exposure(self) -> float:
        return self._long_exposure

    def get_short_exposure(self) -> float:
        return self._short_exposure

    def get_total_equity(self) -> float:
        """返回真实账户权益（USDT）。资金自适应分配引擎与下单链路的权益来源。"""
        return float(self._total_capital)

    def get_total_capital(self) -> float:
        """别名：真实账户权益（USDT），与 get_total_equity 同源。"""
        return float(self._total_capital)

    def update_total_capital(self, equity: float):
        """用真实权益更新资金基准（供外部同步）。"""
        if equity and equity > 0:
            self._total_capital = float(equity)
            self._equity_verified = True

    def is_equity_verified(self) -> bool:
        """#486：权益是否已由真实账户读数确认；False = 仍是 config 种子，风控不得据此处置。"""
        return bool(getattr(self, "_equity_verified", False))

    def get_ringfenced_strategy_equity(self) -> float:
        """r117（#500）：交易所侧圈存的跟单/策略权益（smtSyncEq+spotCopyTradingEq）。

        这是跟单盈亏的唯一权威通道：圈存权益按市价重估、不进 /trade/fills，
        也不出现在 /account/positions——frozenBal==smtSyncEq 现场见
        core.account_equity 模块注释。读不到（0）⇒ 调用方退回旧口径（fail-safe）。
        """
        return float(getattr(self, "_ringfenced_strategy_equity", 0.0) or 0.0)

    def set_engine_book_provider(self, provider) -> None:
        """r117d：注入引擎持仓台账读取器（GlobalRisk.engine_book_symbols，带 TTL）。

        台账判据与风险环共用同一份数据源（kernel.manual_override_scope /
        external_trade_flow），避免两处各读一盘产生口径分裂。
        """
        self._engine_book_provider = provider

    def get_engine_book_symbols(self):
        provider = getattr(self, "_engine_book_provider", None)
        if not callable(provider):
            return None
        try:
            return provider()
        except Exception:
            return None

    def get_foreign_unrealized_pnl(self) -> float:
        """r117d：最近一次账户 tick 内计算的框架外未实现盈亏（同一快照段）。"""
        return float(getattr(self, "_foreign_unrealized_pnl", 0.0) or 0.0)

    def get_engine_equity(self) -> float:
        """r117d：引擎归属权益（raw − ring − foreign_upl，30s 同段快照）。

        r185：已注入 ext provider 时再 − ext（同段读取，配对快照，见
        engine_equity_includes_external()）。0 = 尚无有效快照（首次 tick 前/
        账户读取失败），调用方回退旧口径。
        """
        return float(getattr(self, "_engine_equity", 0.0) or 0.0)

    def set_external_realized_provider(self, provider) -> None:
        """r185（#503 配对）：注入框架外已实现盈亏读数（无参可调用，返回 float）。"""
        self._external_realized_provider = provider

    def _read_external_realized(self):
        """r185：同段读 ext（provider 缺失/异常/非有限数 ⇒ (0.0, False)，不丢旧隔离）。"""
        provider = getattr(self, "_external_realized_provider", None)
        if not callable(provider):
            return 0.0, False
        try:
            val = float(provider() or 0.0)
            return (val, True) if math.isfinite(val) else (0.0, False)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"external realized provider failed: {e}")
            return 0.0, False

    def get_external_realized_at_snapshot(self) -> float:
        """r185：最近一次账户 tick 内与 raw/ring/foreign_upl 同段扣除的 ext。"""
        return float(getattr(self, "_external_realized_at_snapshot", 0.0) or 0.0)

    def engine_equity_includes_external(self) -> bool:
        """r185：当前 get_engine_equity() 是否已在同段扣除 ext（False=未配对，旧口径）。"""
        return bool(getattr(self, "_engine_snapshot_includes_ext", False))

    def get_equity_tick(self) -> int:
        """r117d：权益快照序号（每次 raw/ring/foreign 同段提交 +1），供跨源校验。"""
        return int(getattr(self, "_equity_tick", 0) or 0)

    def get_open_position_count(self) -> int:
        """当前未平仓持仓数量（专一分配「单持仓」门控依据）。"""
        return int(self._open_position_count)

    def can_open_position(self, strategy_name: str, margin_required: float) -> bool:
        available = self.get_available_capital(strategy_name)
        total_available = self._total_capital * self._trading_capital_ratio - (self._total_margin_used + self._pending_orders_margin)

        if available >= margin_required:
            return True

        if total_available >= margin_required * 0.5:
            logger.info(f"Cross-strategy capital transfer possible for {strategy_name}")
            return True

        return False

    def notify_order_placed(self, strategy_name: str, margin_used: float):
        if strategy_name in self._strategy_margin:
            self._strategy_margin[strategy_name] += margin_used
            self._total_margin_used += margin_used

            trading_capital = self._total_capital * self._trading_capital_ratio
            allocated = trading_capital * self._strategy_allocations.get(strategy_name, 0)
            used = self._strategy_margin.get(strategy_name, 0)
            self._available_capital[strategy_name] = max(0, allocated - used)

        logger.debug(f"Order placed: {strategy_name}, margin_used={margin_used:.2f}")

    def notify_order_filled(self, strategy_name: str, margin_used: float):
        self.notify_order_placed(strategy_name, margin_used)

    def notify_order_canceled(self, strategy_name: str, margin_released: float):
        if strategy_name in self._strategy_margin:
            self._strategy_margin[strategy_name] = max(0, self._strategy_margin[strategy_name] - margin_released)
            self._total_margin_used = max(0, self._total_margin_used - margin_released)

            trading_capital = self._total_capital * self._trading_capital_ratio
            allocated = trading_capital * self._strategy_allocations.get(strategy_name, 0)
            used = self._strategy_margin.get(strategy_name, 0)
            self._available_capital[strategy_name] = max(0, allocated - used)

        logger.debug(f"Order canceled: {strategy_name}, margin_released={margin_released:.2f}")

    async def rebalance(self):
        now = datetime.now()
        if (now - self._last_rebalance_time) < self._rebalance_interval:
            return

        logger.info("Starting account rebalancing...")

        trading_capital = self._total_capital * self._trading_capital_ratio

        for strategy, allocation in self._strategy_allocations.items():
            target_margin = trading_capital * allocation
            current_margin = self._strategy_margin.get(strategy, 0)
            diff = target_margin - current_margin

            if abs(diff) / target_margin > 0.20:
                logger.info(f"Rebalancing {strategy}: current={current_margin:.2f}, target={target_margin:.2f}, diff={diff:.2f}")

                if diff > 0:
                    pass
                else:
                    await self._reduce_strategy_margin(strategy, abs(diff))

        self._last_rebalance_time = now
        logger.info("Account rebalancing completed")

    async def _reduce_strategy_margin(self, strategy_name: str, amount: float):
        positions = await self.okx_client.get_positions_async()
        strategy_positions = []

        for pos_data in positions:
            position = self.okx_client._parse_position(pos_data)
            if position:
                if self._infer_strategy_from_symbol(position.symbol) == strategy_name:
                    strategy_positions.append(position)

        strategy_positions.sort(key=lambda p: abs(p.unrealized_pnl) / p.margin if p.margin > 0 else 0)

        reduced_amount = 0.0
        for position in strategy_positions:
            if reduced_amount >= amount:
                break

            reduce_ratio = min(1.0, (amount - reduced_amount) / position.margin)
            pos_contracts = abs(float(position.quantity))
            reduce_quantity = pos_contracts * reduce_ratio

            side = "sell" if position.side == "long" else "buy"

            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        # #202: 同 `_reduce_exposure` 的张数/币数错配；本方法当前无生产
                        # 调用方（`rebalance()` 未接线），但留着一个消雷一处就少一颗雷。
                        self.okx_client.place_reduce_market,
                        position.symbol,
                        side,
                        position_contracts=pos_contracts,
                        target_contracts=reduce_quantity,
                        leverage=position.leverage,
                        clOrdId=build_own_clordid(self.config, position.symbol,
                                                  tag="rebal", strategy="account_risk"),
                        reason="策略保证金再平衡减仓",
                    ),
                    timeout=self._exchange_api_timeout
                )
                if result and not result.get("_failed"):
                    reduced_amount += position.margin * reduce_ratio
                    logger.info(f"Rebalance: reduced {strategy_name} {position.symbol} by {reduce_quantity:.4f} 张")
                else:
                    logger.error(
                        f"[#202] 再平衡减仓未成交 {position.symbol}: "
                        f"sCode={(result or {}).get('sCode') or 'None'} "
                        f"sMsg={(result or {}).get('sMsg') or ''}"
                    )
            except asyncio.TimeoutError:
                logger.error(f"Timeout reducing {strategy_name} margin on {position.symbol} after {self._exchange_api_timeout}s")
            except Exception as e:
                logger.error(f"Failed to reduce {strategy_name} margin: {e}")

    def get_account_summary(self) -> Dict[str, Any]:
        trading_capital = self._total_capital * self._trading_capital_ratio

        return {
            "total_capital": self._total_capital,
            "trading_capital": trading_capital,
            "total_margin_used": self._total_margin_used,
            "pending_margin": self._pending_orders_margin,
            "total_unrealized_pnl": self._total_unrealized_pnl,
            "current_leverage": self._current_total_leverage,
            "max_leverage": self._max_total_leverage,
            "long_exposure": self._long_exposure,
            "short_exposure": self._short_exposure,
            "net_exposure": self._net_exposure,
            "strategy_allocation": {
                strategy: {
                    "allocation": allocation,
                    "margin_used": self._strategy_margin.get(strategy, 0),
                    "equity": self._strategy_equity.get(strategy, 0),
                    "available": self.get_available_capital(strategy)
                }
                for strategy, allocation in self._strategy_allocations.items()
            },
            "pending_orders_count": len(self._pending_orders)
        }

    def update_strategy_allocation(self, strategy_name: str, new_allocation: float):
        if strategy_name in self._strategy_allocations:
            total_allocation = sum(
                v for k, v in self._strategy_allocations.items()
                if k != strategy_name
            )

            if total_allocation + new_allocation <= 1.0:
                self._strategy_allocations[strategy_name] = new_allocation
                logger.info(f"Updated {strategy_name} allocation to {new_allocation:.2%}")
            else:
                logger.warning(f"Cannot update allocation: total would exceed 100%")

    def set_strategy_allocations(self, weights: Dict[str, float]) -> None:
        """单一写入口：批量更新策略资金分配百分比。

        企业级修复（P1-④）：AllocationAgent 再平衡后的最终归一化权重统一经由此方法写入，
        同时同步到 config，使 AccountManager / AdaptivePositionSizer / AllocationAgent
        三处读取同一数据源，消除「初始化快照永不更新」导致的分配值分歧。
        """
        trading_cfg = self.config.get("trading", {})
        for strategy, weight in weights.items():
            if strategy in self._strategy_allocations:
                self._strategy_allocations[strategy] = float(weight)
            trading_cfg[f"{strategy}_allocation"] = round(float(weight), 6)
        logger.info(f"Strategy allocations updated via single write entry: "
                    f"{ {k: round(v, 4) for k, v in self._strategy_allocations.items()} }")
