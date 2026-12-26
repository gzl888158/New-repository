"""ArbitrageStrategy mixin — 绩效统计/健康检查/状态持久化。

由 strategies/arbitrage_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import time
import uuid
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from collections import deque
import numpy as np
from loguru import logger

from core.models import Signal
from core.enums import MarketRegime
from configs.settings import get_currency_tier
from risk.dynamic_allocator import AdaptiveKelly

from ._config import _TWAP_AVAILABLE


class ArbitrageReportingMixin:
    """绩效统计/健康检查/状态持久化。"""

    def _update_performance(self, arb_type: str, total_return: float):
        """更新性能追踪：包含夏普比率计算所需数据"""
        if arb_type not in self._arbitrage_performance:
            return

        perf = self._arbitrage_performance[arb_type]
        perf["count"] += 1
        perf["total_pnl"] += total_return

        if total_return > 0:
            perf["wins"] += 1
            perf["consecutive_wins"] = perf.get("consecutive_wins", 0) + 1
            perf["consecutive_losses"] = 0
        else:
            perf["losses"] += 1
            perf["consecutive_losses"] = perf.get("consecutive_losses", 0) + 1
            perf["consecutive_wins"] = 0

        # 追踪PnL序列用于计算夏普比率和最大回撤
        if "pnl_list" not in perf:
            perf["pnl_list"] = []
        perf["pnl_list"].append(total_return)
        if len(perf["pnl_list"]) > 200:
            perf["pnl_list"] = perf["pnl_list"][-200:]

        # 更新峰值权益和最大回撤
        if "peak_equity" not in perf:
            perf["peak_equity"] = 0
        cum_pnl = sum(perf["pnl_list"])
        if cum_pnl > perf["peak_equity"]:
            perf["peak_equity"] = cum_pnl
        drawdown = perf["peak_equity"] - cum_pnl
        if "max_drawdown" not in perf:
            perf["max_drawdown"] = 0
        if drawdown > perf["max_drawdown"]:
            perf["max_drawdown"] = drawdown

    # ============================================================
    # 统计与状态
    # ============================================================

    def get_stats(self) -> Dict[str, Any]:
        open_positions = sum(1 for p in self._positions.values() if p["status"] == "open")
        closed_positions = sum(1 for p in self._positions.values() if p["status"] == "closed")

        total_fee_earned = sum(self._total_fee_earned.values())
        total_return = sum(p.get("total_return", 0) for p in self._positions.values() if p["status"] == "closed")

        funding_positions = sum(1 for p in self._positions.values() if p.get("arbitrage_type") == "funding" and p[
            "status"] == "open")
        basis_positions = sum(1 for p in self._positions.values() if p.get("arbitrage_type") == "basis" and p[
            "status"] == "open")
        correlation_positions = sum(1 for p in self._positions.values() if p.get("arbitrage_type") == "correlation" and
                                    p["status"] == "open")

        # 计算净敞口
        total_equity = self._get_effective_capital()
        total_net_exposure = 0.0
        for symbol, pos in self._positions.items():
            if pos.get("status") != "open":
                continue
            arb_type = pos.get("arbitrage_type", "funding")
            if arb_type == "correlation":
                main_notional = float(pos.get("quantity_a", 0)) * pos.get("entry_price_a", 0)
                hedge_notional = float(pos.get("quantity_b", 0)) * pos.get("entry_price_b", 0)
            else:
                main_notional = float(pos.get("quantity", 0)) * pos.get("entry_price", 0) * self._leverage
                hedge = self._hedge_positions.get(symbol, {})
                hedge_notional = float(hedge.get("quantity", 0)) * float(hedge.get("price", 0)) * self._hedge_leverage
            total_net_exposure += abs(main_notional - hedge_notional)
        net_exposure_pct = total_net_exposure / total_equity if total_equity > 0 else 0

        # 计算夏普比率
        performance_with_sharpe = {}
        for arb_type, perf in self._arbitrage_performance.items():
            perf_copy = dict(perf)
            pnl_list = perf_copy.get("pnl_list", [])
            if len(pnl_list) >= 10:
                avg_pnl = np.mean(pnl_list)
                std_pnl = np.std(pnl_list) if len(pnl_list) > 1 else 0
                if std_pnl > 0:
                    # 年化夏普（假设平均每天1笔交易，252个交易日）
                    perf_copy["sharpe_ratio"] = round((avg_pnl / std_pnl) * np.sqrt(252), 3)
                else:
                    perf_copy["sharpe_ratio"] = 0
            else:
                perf_copy["sharpe_ratio"] = None
            performance_with_sharpe[arb_type] = perf_copy

        return {
            "strategy": "arbitrage",
            "version": "2.0",
            "is_enabled": self._enabled,
            "emergency_stop": self._emergency_stop,
            "open_positions": open_positions,
            "closed_positions": closed_positions,
            "funding_positions": funding_positions,
            "basis_positions": basis_positions,
            "correlation_positions": correlation_positions,
            "total_fee_earned": total_fee_earned,
            "total_return": total_return,
            "net_exposure": round(total_net_exposure, 2),
            "net_exposure_pct": round(net_exposure_pct, 4),
            "net_exposure_limit": self._max_net_exposure_pct,
            "arbitrage_performance": performance_with_sharpe,
            "enabled_types": self._arbitrage_types_enabled,
            "kelly_enabled": self._kelly_enabled,
            "atr_stop_enabled": self._atr_stop_enabled,
            "regime_adaptive": self._regime_adaptive,
            "batch_execution": self._batch_execution,
            "twap_available": _TWAP_AVAILABLE and self._twap_executor is not None,
            "market_regimes": self._market_regimes,
            "position_details": [{
                "symbol": s,
                "direction": p["direction"],
                "entry_price": p.get("entry_price", p.get("entry_price_a", 0)),
                "entry_rate": p.get("entry_rate", 0),
                "arbitrage_type": p.get("arbitrage_type", "funding"),
                "expected_earnings": p.get("expected_earnings", 0),
                "actual_earnings": p.get("actual_earnings", 0),
                "opportunity_score": p.get("opportunity_score", 0),
                "status": p["status"]
            } for s, p in self._positions.items() if p["status"] == "open"],
            "recent_trades": list(self._trade_history)[-10:],
        }

    def get_health(self) -> Dict[str, Any]:
        """企业级增强：暴露自适应调参状态与过滤埋点统计，供 Dashboard / 健康检查消费。"""
        return {
            "strategy": "arbitrage",
            "enabled": self._enabled,
            "emergency_stop": self._emergency_stop,
            "adaptive_params": self._adaptive_params,
            "min_opportunity_score": self._min_opportunity_score,
            "dynamic_min_opportunity_score": self._dynamic_min_opportunity_score(),
            "risk_lock_quality_boost": self._risk_lock_quality_boost,
            "adaptive_controller_injected": self._adaptive_controller is not None,
            "filter_stats": dict(self._filter_stats),
            "open_positions": sum(1 for p in self._positions.values() if p.get("status") == "open"),
            "limited_arbitrage": self._limited_arbitrage_snapshot(),
        }

    # ============================================================
    # 状态持久化
    # ============================================================

    def collect_persistent_state(self) -> Dict[str, Any]:
        return {
            "positions": self._positions,
            "hedge_positions": self._hedge_positions,
            "basis_history": self._basis_history,
            "funding_history": self._funding_history,
            "correlation_history": self._correlation_history,
            "oi_history": self._oi_history,
            "volume_history": self._volume_history,
            "total_fee_earned": self._total_fee_earned,
            "arbitrage_performance": self._arbitrage_performance,
            "rate_forecast_cache": self._rate_forecast_cache,
            "market_regimes": self._market_regimes,
            "atr_cache": self._atr_cache,
            "trade_history": list(self._trade_history),
            # v2.0 新增持久化字段
            "price_history": {k: list(v) for k, v in self._price_history.items()},
            "correlation_matrix": self._correlation_matrix,
            "correlation_cache_time": self._correlation_cache_time,
            "last_hedge_failure": self._last_hedge_failure,
            "emergency_stop": self._emergency_stop,
        }

    def restore_persistent_state(self, state: Dict[str, Any]):
        try:
            if "positions" in state and isinstance(state["positions"], dict):
                restored = {}
                for sym, pos in state["positions"].items():
                    if isinstance(pos, dict) and pos.get("status") == "open":
                        for key in ("entry_time", "close_time"):
                            if key in pos and isinstance(pos[key], str):
                                try:
                                    pos[key] = datetime.fromisoformat(pos[key])
                                except (ValueError, TypeError):
                                    pass
                        restored[sym] = pos
                self._positions = restored
                logger.info(f"Arbitrage restored {len(restored)} open positions")

            if "hedge_positions" in state and isinstance(state["hedge_positions"], dict):
                restored_hedges = {}
                for sym, h in state["hedge_positions"].items():
                    if isinstance(h, dict):
                        for key in ("timestamp",):
                            if key in h and isinstance(h[key], str):
                                try:
                                    h[key] = datetime.fromisoformat(h[key])
                                except (ValueError, TypeError):
                                    pass
                        restored_hedges[sym] = h
                self._hedge_positions = restored_hedges
                logger.info(f"Arbitrage restored {len(restored_hedges)} hedge positions")

            for key in ("basis_history", "funding_history", "correlation_history", "oi_history",
                        "volume_history", "total_fee_earned", "arbitrage_performance",
                        "rate_forecast_cache", "market_regimes", "atr_cache"):
                if key in state and isinstance(state[key], dict):
                    setattr(self, f"_{key}", state[key])

            if "trade_history" in state and isinstance(state["trade_history"], list):
                self._trade_history = deque(state["trade_history"][-200:], maxlen=200)

            # v2.0 新增字段恢复
            if "price_history" in state and isinstance(state["price_history"], dict):
                for sym, prices in state["price_history"].items():
                    if isinstance(prices, list):
                        self._price_history[sym] = deque(prices, maxlen=100)

            if "correlation_matrix" in state and isinstance(state["correlation_matrix"], dict):
                self._correlation_matrix = state["correlation_matrix"]

            if "correlation_cache_time" in state:
                self._correlation_cache_time = float(state["correlation_cache_time"])

            if "last_hedge_failure" in state and isinstance(state["last_hedge_failure"], dict):
                self._last_hedge_failure = {k: float(v) for k, v in state["last_hedge_failure"].items()}

            if "emergency_stop" in state:
                self._emergency_stop = bool(state["emergency_stop"])
        except Exception as e:
            logger.error(f"Arbitrage restore_persistent_state failed: {e}")
