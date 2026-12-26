"""有限套利约束混入（r265）。

把有限套利的配置解析、预算/净收益门禁、候选排序执行与健康快照从既有信号/监控
主流程抽离到独立新文件，避免继续膨胀存量模块。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from ._limited import (
    estimate_basis_net,
    estimate_funding_net,
    evaluate_position_budget,
    limited_budget_snapshot,
    rank_limited_candidates,
)


class LimitedArbitrageMixin:
    """有限套利（Limits to Arbitrage）约束层。"""

    def _init_limited_config(self, arb_cfg: Dict[str, Any]) -> None:
        self._max_symbol_notional_pct = max(0.01, min(1.0, self._safe_float(
            arb_cfg.get("max_symbol_notional_pct", 0.25), 0.25)))
        self._max_total_notional_pct = max(0.05, min(2.0, self._safe_float(
            arb_cfg.get("max_total_notional_pct", 0.60), 0.60)))
        self._limited_slippage_pct = max(0.0, self._safe_float(
            arb_cfg.get("limited_slippage_pct", 0.0005), 0.0005))
        self._limited_basis_convergence_ratio = max(0.1, min(1.0, self._safe_float(
            arb_cfg.get("limited_basis_convergence_ratio", 0.7), 0.7)))
        self._limited_min_notional = max(1.0, self._safe_float(
            arb_cfg.get("limited_min_notional", 5.0), 5.0))

    def _limited_budget_or_filter(self, symbol: str, base_position: float,
                                  total_capital: float) -> Optional[float]:
        """有限资金/有限槽位约束；被拦截时记录过滤原因并返回 None。"""
        limited = evaluate_position_budget(
            base_position,
            total_capital=total_capital,
            positions=self._positions,
            max_symbol_notional_pct=getattr(self, "_max_symbol_notional_pct", 0.25),
            max_total_notional_pct=getattr(self, "_max_total_notional_pct", 0.60),
            max_concurrent=getattr(self, "_max_concurrent_arbitrage", 5),
            min_notional=getattr(self, "_limited_min_notional", 5.0),
        )
        blocked = limited.get("blocked_reason")
        if blocked:
            self._record_filter(symbol, str(blocked))
            return None
        return float(limited["position"])

    def _funding_net_or_filter(self, symbol: str, rate: float, forecast_rate: float,
                               position_value: float) -> Optional[Dict[str, Any]]:
        """资金费率套利净收益门槛；不达标记录过滤并返回 None。"""
        net_est = estimate_funding_net(
            rate, forecast_rate, position_value,
            taker_fee=self._taker_fee,
            slippage_pct=getattr(self, "_limited_slippage_pct", 0.0005),
            max_hold_hours=getattr(self, "_max_hold_hours", 16),
            min_net_profit_pct=getattr(self, "_min_net_profit_pct", 0.0),
        )
        if not net_est["passes"]:
            self._record_filter(symbol, "net_earnings_insufficient")
            return None
        return net_est

    def _basis_net_or_filter(self, symbol: str, basis: float,
                             base_position: float) -> Optional[Dict[str, Any]]:
        """基差套利净收益门槛；不达标记录过滤并返回 None。"""
        net_est = estimate_basis_net(
            basis, base_position,
            taker_fee=self._taker_fee,
            slippage_pct=getattr(self, "_limited_slippage_pct", 0.0005),
            min_net_profit_pct=getattr(self, "_min_net_profit_pct", 0.0),
            convergence_ratio=getattr(self, "_limited_basis_convergence_ratio", 0.7),
        )
        if not net_est["passes"]:
            self._record_filter(symbol, "net_earnings_insufficient")
            return None
        return net_est

    async def _open_limited_funding_candidates(self, candidates: Any, target_slots: int) -> int:
        """有限槽位下按净收益率排序依次尝试开仓，返回实际新增持仓数。"""
        ranked = rank_limited_candidates(candidates, len(candidates) if isinstance(candidates, (list, tuple)) else 0)
        opened = 0
        for candidate in ranked:
            if opened >= target_slots:
                break
            before = sum(1 for p in self._positions.values() if p.get("status") == "open")
            await self._generate_arbitrage_signal(
                candidate["symbol"], candidate["rate"], candidate["opportunity_score"])
            after = sum(1 for p in self._positions.values() if p.get("status") == "open")
            if after > before:
                opened += 1
        return opened

    def _limited_arbitrage_snapshot(self) -> Dict[str, Any]:
        try:
            return limited_budget_snapshot(
                total_capital=self._get_effective_capital(),
                positions=self._positions,
                max_symbol_notional_pct=getattr(self, "_max_symbol_notional_pct", 0.25),
                max_total_notional_pct=getattr(self, "_max_total_notional_pct", 0.60),
                max_concurrent=getattr(self, "_max_concurrent_arbitrage", 5),
                min_net_profit_pct=getattr(self, "_min_net_profit_pct", 0.0015),
                slippage_pct=getattr(self, "_limited_slippage_pct", 0.0005),
                basis_convergence_ratio=getattr(self, "_limited_basis_convergence_ratio", 0.7),
            )
        except Exception:
            return {}
