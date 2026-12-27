"""
AdaptiveSizingMixin（从 risk/adaptive_controller.py 提取）
仅依赖 self.* 状态（AdaptiveController.__init__ 初始化），不单独实例化。
"""
from datetime import datetime
from typing import Any, Dict
import numpy as np
from loguru import logger


class AdaptiveSizingMixin:

    # ===================== 强化：风险平价资金分配 =====================

    def _calculate_risk_parity_allocation(self, strategy_perf: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
        """风险平价分配：让每个策略贡献相等的风险
        风险 = 波动率 * 仓位占比，目标是让各策略的风险贡献相等
        """
        risks = {}
        for strategy, perf in strategy_perf.items():
            max_dd = perf.get("max_drawdown", 0.05)
            avg_loss = perf.get("avg_loss", 0.01)
            win_rate = perf.get("win_rate", 0.5)
            total_trades = perf.get("total_trades", 0)

            if total_trades < 5:
                risks[strategy] = 0.02
                continue

            volatility = max_dd * 0.7 + avg_loss * win_rate * 0.3
            risks[strategy] = max(0.005, volatility)

        total_risk_budget = sum(1.0 / r for r in risks.values()) if risks else 1.0

        allocations = {}
        for strategy, risk in risks.items():
            allocations[strategy] = (1.0 / risk) / total_risk_budget if total_risk_budget > 0 else 0.2

        return allocations

    def _blend_allocation_methods(self,
                                   performance_alloc: Dict[str, float],
                                   risk_parity_alloc: Dict[str, float]) -> Dict[str, float]:
        """混合多种分配方法：性能40% + 风险平价30% + 基准30%"""
        blended = {}
        all_strategies = set(performance_alloc.keys()) | set(risk_parity_alloc.keys()) | set(self._base_allocations.keys())

        for strategy in all_strategies:
            perf_weight = performance_alloc.get(strategy, 0)
            rp_weight = risk_parity_alloc.get(strategy, 0)
            base_weight = self._base_allocations.get(strategy, 0)

            blended[strategy] = (
                perf_weight * 0.40 +
                rp_weight * 0.30 +
                base_weight * 0.30
            )

        total = sum(blended.values())
        if total > 0:
            for s in blended:
                blended[s] /= total

        return blended

    # ===================== P2-3: 增强凯利公式 =====================

    def _get_enhanced_kelly_factor(self, strategy_name: str) -> float:
        """P2-3: 获取增强凯利仓位因子（纯乘数，1.0=无变化）

        融合：贝叶斯先验胜率 + 分数凯利(0.25) + 波动率惩罚 + 回撤惩罚
        返回因子：0.3~2.0，默认1.0
        """
        try:
            perf = self._analyze_strategy_performance()
            strat_perf = perf.get(strategy_name, {})
            total_trades = strat_perf.get("total_trades", 0)
            win_rate = strat_perf.get("win_rate", 0.5)
            profit_factor = strat_perf.get("profit_factor", 1.0)
            max_dd = strat_perf.get("max_drawdown", 0.1)

            if total_trades < 5:
                return 1.0  # 数据不足，保持原始仓位

            # 贝叶斯后验胜率（先验Beta(15,15) → 50%胜率，等效30次交易经验）
            prior_alpha = 15.0
            prior_beta = 15.0
            wins = int(total_trades * win_rate)
            total_trades - wins
            bayesian_win_rate = (prior_alpha + wins) / (prior_alpha + prior_beta + total_trades)

            # 赔率（profit_factor = 总盈利/总亏损）
            b = max(0.5, profit_factor)
            q = 1.0 - bayesian_win_rate

            # 标准凯利: f* = (p*b - q) / b
            kelly_fraction = (bayesian_win_rate * b - q) / b if b > 0 else 0
            kelly_fraction = max(0.0, min(1.0, kelly_fraction))

            # 分数凯利：使用25%以降低波动
            fractional_kelly = kelly_fraction * 0.50  # R56: 0.25→0.50（贝叶斯调整已提供保守性，不再叠加25%分数Kelly）

            # 波动率惩罚：回撤越大，仓位越小
            vol_penalty = max(0.3, 1.0 - max_dd * 3)
            fractional_kelly *= vol_penalty

            if fractional_kelly <= 0:
                return 0.5  # 负凯利 → 最小仓位

            # 归一化到合理范围：以0.15为基准
            kelly_multiplier = fractional_kelly / 0.15
            kelly_multiplier = max(0.3, min(2.0, kelly_multiplier))

            logger.debug(
                f"P2-3: Enhanced Kelly for {strategy_name}: "
                f"bayes_wr={bayesian_win_rate:.3f}, pf={profit_factor:.2f}, "
                f"kelly_raw={kelly_fraction:.4f}, frac={fractional_kelly:.4f}, "
                f"vol_pen={vol_penalty:.2f}, factor={kelly_multiplier:.3f}"
            )

            return kelly_multiplier
        except Exception as e:
            logger.debug(f"Enhanced kelly factor calc error: {e}")
            return 1.0

    def _calculate_enhanced_kelly(self, strategy_name: str, base_size: float) -> float:
        """增强凯利公式：融合贝叶斯先验 + 分数凯利 + 波动率调整
        f* = (p*b - q) / b  (标准凯利)
        增强: 贝叶斯胜率 + 分数凯利(0.3-0.5) + 波动率惩罚

        NOTE: 此方法已由 _get_enhanced_kelly_factor 替代，保留用于向后兼容
        """
        return base_size * self._get_enhanced_kelly_factor(strategy_name)

    # ===================== 强化：动态杠杆调整 =====================

    def _calculate_dynamic_leverage(self) -> float:
        """动态杠杆：基于当前回撤、波动率、胜率自动调整杠杆
        - 回撤越深，杠杆越低
        - 波动率越高，杠杆越低
        - 胜率越高，杠杆越高
        """
        try:
            if not self._dynamic_leverage_enabled:
                return self._base_leverage

            stats = self.profit_optimizer.get_stats() if self.profit_optimizer else {}
            drawdown = stats.get("drawdown", 0)
            win_rate = stats.get("win_rate", 0.5)

            perf = self._analyze_strategy_performance()
            total_trades = sum(p.get("total_trades", 0) for p in perf.values())

            drawdown_factor = max(0.3, 1.0 - drawdown * 4)

            if total_trades >= 10:
                win_rate_factor = 0.7 + win_rate * 0.6
            else:
                win_rate_factor = 1.0

            vol_factor = 1.0
            if self._equity_history and len(self._equity_history) >= 10:
                equities = [e["equity"] for e in self._equity_history[-20:]]
                if len(equities) >= 5:
                    returns = np.diff(equities) / equities[:-1]
                    volatility = np.std(returns) if len(returns) > 1 else 0
                    if volatility > 0:
                        vol_factor = max(0.5, min(1.5, 0.02 / (volatility * 100 + 0.01)))

            dynamic_lev = self._base_leverage * drawdown_factor * win_rate_factor * vol_factor
            dynamic_lev = max(1.0, min(self._base_leverage * 1.5, dynamic_lev))

            return round(dynamic_lev, 1)
        except Exception as e:
            logger.debug(f"Dynamic leverage calc error: {e}")
            return self._base_leverage

    def get_dynamic_leverage(self) -> float:
        """获取当前动态杠杆倍数"""
        return self._calculate_dynamic_leverage()

    # ===================== 强化：波动率加权资金分配 =====================

    def _calculate_volatility_adjusted_allocations(self,
                                                    base_allocations: Dict[str, float]) -> Dict[str, float]:
        """波动率调整分配：高波动策略降低权重，低波动策略提高权重"""
        try:
            perf = self._analyze_strategy_performance()
            adjusted = dict(base_allocations)

            for strategy in base_allocations:
                strat_perf = perf.get(strategy, {})
                max_dd = strat_perf.get("max_drawdown", 0.05)
                total_trades = strat_perf.get("total_trades", 0)

                if total_trades < 10:
                    continue

                if max_dd > 0.15:
                    adjustment = max(0.6, 1.0 - (max_dd - 0.15) * 3)
                    adjusted[strategy] *= adjustment
                elif max_dd < 0.05:
                    adjustment = min(1.3, 1.0 + (0.05 - max_dd) * 4)
                    adjusted[strategy] *= adjustment

            total = sum(adjusted.values())
            if total > 0:
                for s in adjusted:
                    adjusted[s] /= total

            return adjusted
        except Exception as e:
            logger.debug(f"Volatility adjusted allocation error: {e}")
            return base_allocations

    # ===================== 强化：综合增强分配 =====================

    async def _enhanced_rebalance_allocations(self):
        """增强版再平衡：风险平价 + 波动率调整 + 市场状态"""
        try:
            strategy_perf = self._analyze_strategy_performance()
            if not strategy_perf:
                return

            # 禁用策略不参与再平衡（避免 trend/arbitrage 等被重新拉起权重）
            strategy_perf = {
                s: p for s, p in strategy_perf.items()
                if self._is_strategy_enabled(s)
            }
            if not strategy_perf:
                return

            performance_scores = self._calculate_performance_scores(strategy_perf)
            perf_total = sum(performance_scores.values())
            perf_alloc = {s: performance_scores[s] / perf_total if perf_total > 0 else 0.25
                         for s in performance_scores}

            rp_alloc = self._calculate_risk_parity_allocation(strategy_perf)

            blended = self._blend_allocation_methods(perf_alloc, rp_alloc)

            vol_adjusted = self._calculate_volatility_adjusted_allocations(blended)

            regime_scores = self._calculate_regime_scores()
            final_alloc = {}
            deployability = {}
            for s in vol_adjusted:
                regime_factor = regime_scores.get(s, 0.5)
                deployability[s] = self._strategy_deployability(s)
                # 可部署性感知：无法开单的策略目标权重向 0 收缩
                final_alloc[s] = vol_adjusted[s] * (0.7 + regime_factor * 0.6) * deployability[s]

            final_total = sum(final_alloc.values())
            if final_total > 0:
                for s in final_alloc:
                    final_alloc[s] /= final_total

            old_alloc = dict(self._dynamic_allocations)
            new_weight = self._allocation_smoothing_new_weight
            smoothed = {}
            for s in final_alloc:
                # 硬阻断（可部署性 0）直接归零，不平滑，避免旧权重残留
                if deployability.get(s, 1.0) <= 0.0:
                    smoothed[s] = 0.0
                    continue
                old = old_alloc.get(s, self._base_allocations.get(s, 0.2))
                smoothed[s] = old * (1 - new_weight) + final_alloc[s] * new_weight

            smoothed_total = sum(smoothed.values())
            if smoothed_total > 0:
                for s in smoothed:
                    smoothed[s] /= smoothed_total

            # 禁用策略强制归零并保留 key（避免从 _dynamic_allocations 丢失结构）
            rebalanced = {
                s: (smoothed.get(s, 0.0) if self._is_strategy_enabled(s) else 0.0)
                for s in self._base_allocations
            }
            # r279: 增强再平衡同样遵守 AGI 目标权重棘轮，避免绕过同步路径回拉 AGI 减配
            enabled_names = [s for s in rebalanced if self._is_strategy_enabled(s)]
            ratchet = getattr(self, "_apply_agi_allocation_ratchet", None)
            if callable(ratchet):
                ratchet(rebalanced, enabled_names)
            self._dynamic_allocations = rebalanced

            # ── EquityMonitor 自适应修正：紧急/衰退模式下降低高风险策略权重 ──
            if self._equity_monitor is not None:
                eq_params = self._equity_monitor.get_adaptive_params()
                position_mult = eq_params.get("position_multiplier", 1.0)
                strategy_mod = eq_params.get("strategy_allocation_modifier", {})
                eq_mode = eq_params.get("mode", "normal")

                if eq_mode == "emergency":
                    # 紧急模式：所有策略权重归零
                    self._dynamic_allocations = {s: 0.0 for s in self._dynamic_allocations}
                    logger.warning("EquityMonitor EMERGENCY: all strategy allocations zeroed")
                elif eq_mode == "decline":
                    # 衰退模式：高风险策略（trend/scalping）降权
                    for s in self._dynamic_allocations:
                        if s in ("trend", "scalping"):
                            self._dynamic_allocations[s] *= max(0.3, position_mult)
                        else:
                            self._dynamic_allocations[s] *= max(0.5, position_mult)
                elif strategy_mod:
                    for s, mod in strategy_mod.items():
                        if s in self._dynamic_allocations:
                            self._dynamic_allocations[s] *= mod

                # 重新归一化
                alloc_total = sum(self._dynamic_allocations.values())
                if alloc_total > 0:
                    for s in self._dynamic_allocations:
                        self._dynamic_allocations[s] /= alloc_total

            if old_alloc != self._dynamic_allocations:
                logger.info(f"Enhanced rebalance completed: {old_alloc} -> {self._dynamic_allocations}")
                self._allocation_history.append({
                    "timestamp": datetime.now().isoformat(),
                    "old": old_alloc,
                    "new": dict(self._dynamic_allocations),
                    "reason": "enhanced_risk_parity",
                    "method": "performance+risk_parity+volatility+regime"
                })
                persist = getattr(self, "_persist_dynamic_allocations", None)
                if callable(persist):
                    persist()
        except Exception as e:
            logger.error(f"Enhanced rebalance error: {e}")
