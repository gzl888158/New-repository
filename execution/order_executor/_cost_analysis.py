"""Expected profit/hold derivation, market volatility, cost reason classification."""
import math
from typing import Dict, Any, Optional
from loguru import logger


class CostAnalysisMixin:
    """Expected profit/hold derivation, market volatility, cost reason classification."""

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

