"""Stop loss state reconciliation, managed position symbols."""
from loguru import logger
from kernel.capital_attrition_analyzer import CapitalAttritionAnalyzer


class StopLossReconcileMixin:
    """Stop loss state reconciliation, managed position symbols."""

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

    def _get_managed_position_symbols(self) -> set:
        """获取策略主动管理的 symbol 集合，异常或未注入时返回空集合。"""
        try:
            if self._managed_position_symbols_provider is None:
                return set()
            return set(self._managed_position_symbols_provider() or [])
        except Exception:
            return set()

    def reconcile_stop_loss_states(self, active_symbols: set) -> int:
        """启动时按交易所真实持仓对账清理所有策略的止损状态。

        active_symbols 为真实持仓的 instId 集合；遍历全部策略的 EnhancedStopLoss，
        清除已无真实持仓的幽灵止损/止盈状态（平仓时未走 remove_position 的残留）。
        返回清理总数。
        """
        total = 0
        for strategy, manager in self._stop_managers.items():
            try:
                total += manager.reconcile_with_active_positions(active_symbols)
            except Exception as e:
                logger.warning(f"Failed to reconcile stop-loss state for strategy={strategy}: {e}")
        return total

    async def get_cached_atr(self, symbol: str) -> float:
        """公开读取缓存 ATR（供利润锁定循环做波动自适应缩放，异常返回 0）。"""
        try:
            return float(await self._get_cached_atr(symbol) or 0.0)
        except Exception as e:
            logger.debug(f"Failed to read cached ATR for {symbol}: {e}")
            return 0.0

    def notify_partial_close(self, symbol: str, quantity: float, strategy_name: str = "") -> None:
        """外部落袋部分平仓后联动策略止盈状态（缩放未触发 TP 数量，防重复减仓）。"""
        try:
            quantity = float(quantity)
        except (TypeError, ValueError):
            return
        if quantity <= 0 or not symbol:
            return

        name = strategy_name or self._position_strategy_map.get(symbol)
        manager = self._stop_managers.get(name) if name else None
        managers = [manager] if manager is not None else [
            m for m in self._stop_managers.values() if m.get_stop_info(symbol) is not None
        ]
        for manager in managers:
            try:
                manager.record_partial_close(symbol, quantity, rebalance_tp=True)
            except Exception as e:
                logger.warning(f"Failed to rebalance TP quantities for {symbol}: {e}")

    def is_stop_loss_trailing_active(self, symbol: str) -> bool:
        """S4: 查询是否有策略的保命移动止损（EnhancedStopLoss）已进入 trailing 态。

        供 Scheduler 的利润锁定循环做「止损优先」仲裁：当止损侧已进入移动止损保护，
        利润锁的紧追踪全平（落袋）应让位，避免同一持仓被两条 trailing 路径先后平仓。
        """
        for manager in self._stop_managers.values():
            try:
                info = manager.get_stop_info(symbol)
                if info and info.get("trailing_activated"):
                    return True
            except Exception:
                continue
        return False

    def get_sl_trailing_stop_price(self, symbol: str) -> float:
        """返回当前 SL 追踪止损价（仅当 trailing_activated 且 current_stop 有效时）。

        供利润锁定引擎做「紧者优先」仲裁：比较 SL 追踪止损价与利润锁追踪触发价，
        只有当 SL 追踪止损更靠近当前价（更紧、能锁定更多利润）时，利润锁才让位；
        否则利润锁的紧追踪全平应优先生效，避免盈利回吐。
        返回 0.0 表示无有效 SL 追踪止损（利润锁不应让位）。
        """
        best_stop = 0.0
        for manager in self._stop_managers.values():
            try:
                info = manager.get_stop_info(symbol)
                if not info or not info.get("trailing_activated"):
                    continue
                stop = float(info.get("current_stop") or 0.0)
                if stop > 0:
                    # 多个策略管理器时取最靠近 0 的（long 取最小止损=最紧，short 取最大止损=最紧）
                    if best_stop == 0.0:
                        best_stop = stop
                    else:
                        # 无法在无方向信息下判断谁更紧，取第一个有效值即可（通常只有一个 manager 持有该 symbol）
                        pass
            except Exception:
                continue
        return best_stop


