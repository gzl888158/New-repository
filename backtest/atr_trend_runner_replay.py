"""ATR Trend Runner 历史回放：与生产共用决策核，下一根开盘成交。

不使用 BacktestEngine 的 MA-cross 简化信号；仅复用其历史 K 线加载与统一成本模型。
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np

from backtest.backtest_engine import BacktestEngine
from execution.cost_model import CostModel
from strategies.atr_trend_runner_strategy import (
    base_risk_quantity,
    evaluate_setup,
    funding_allows,
    next_protection,
    time_exit_reason,
)
from strategies.trend_sub_strategies import evaluate_donchian


def _interval_ms(candles: List[Dict[str, Any]]) -> int:
    """由相邻 K 线时间戳推断周期毫秒数。"""
    stamps = [int(row["timestamp"].timestamp() * 1000) for row in (candles or [])[:3]]
    return stamps[1] - stamps[0] if len(stamps) >= 2 and stamps[1] > stamps[0] else 0


def _raw(candles: List[Dict[str, Any]]) -> List[List[Any]]:
    """BacktestEngine 字典 K 线 → 已收盘 OKX 原始结构。"""
    return [[int(row["timestamp"].timestamp() * 1000), row["open"], row["high"],
             row["low"], row["close"], row["volume"], "0", "0", "1"]
            for row in candles]


def _metrics(equity_curve: List[float], trades: List[Dict[str, Any]],
             initial_capital: float, symbol: str) -> Dict[str, Any]:
    pnls = [trade["net_pnl"] for trade in trades]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    peak = initial_capital
    max_drawdown = 0.0
    for equity in equity_curve:
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
    losing_streak = max_losing_streak = 0
    for value in pnls:
        losing_streak = losing_streak + 1 if value < 0 else 0
        max_losing_streak = max(max_losing_streak, losing_streak)
    final_equity = equity_curve[-1] if equity_curve else initial_capital
    return {
        "symbol": symbol,
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
        "net_pnl": round(sum(pnls), 4),
        "total_return_pct": round((final_equity / initial_capital - 1) * 100, 2),
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "max_drawdown_pct": round(max_drawdown * 100, 2),
        "max_losing_streak": max_losing_streak,
        "final_equity": round(final_equity, 4),
    }


class AtrTrendRunnerReplay:
    """单品种 15m+4H 逐 bar 回放；固定参数，不在样本内自动寻优。"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.cost = CostModel.from_config(config)
        self.params = (config.get("strategies", {}).get("atr_trend_runner") or {}).copy()
        self.params.setdefault("min_bars", 60)

    def fetch(self, symbol: str, days: int = 90, entry_bar: str = "15m",
              regime_bar: str = "4H"):
        """复用统一历史加载；返回 (入场周期, regime 周期) 已收盘字典 K 线。"""
        engine = BacktestEngine(self.config)
        return (engine.fetch_historical_klines(symbol, entry_bar, days),
                engine.fetch_historical_klines(symbol, regime_bar, days))

    def run(self, candles_15m: List[Dict[str, Any]], candles_4h: List[Dict[str, Any]],
            symbol: str, initial_capital: float = 858.0,
            trade_start: Optional[datetime] = None) -> Dict[str, Any]:
        entry = sorted(candles_15m or [], key=lambda row: row["timestamp"])
        regime = sorted(candles_4h or [], key=lambda row: row["timestamp"])
        min_bars = int(self.params.get("min_bars", 60))
        if len(entry) < min_bars + 2 or len(regime) < min_bars:
            return {"ok": False, "error": "insufficient_candles"}
        entry_rows, regime_rows = _raw(entry), _raw(regime)
        cash = initial_capital
        position: Optional[Dict[str, Any]] = None
        pending: Optional[Dict[str, Any]] = None
        trades: List[Dict[str, Any]] = []
        curve: List[float] = []
        regime_count = 0
        bar_ms = _interval_ms(entry)
        regime_ms = _interval_ms(regime) or 4 * 60 * 60 * 1000

        for index in range(min_bars, len(entry)):
            candle = entry[index]
            now_ms = int(candle["timestamp"].timestamp() * 1000)
            while (regime_count < len(regime)
                   and int(regime[regime_count]["timestamp"].timestamp() * 1000) + regime_ms
                   <= now_ms + bar_ms):
                regime_count += 1

            if pending is not None and position is None:
                position = self._open_position(pending, candle, cash)
                if position is not None:
                    cash -= position["entry_fee"]
                pending = None

            exit_order = self._exit_order(position, candle) if position else None
            if exit_order is None and position:
                protection = next_protection(
                    position, candle["close"], self._current_atr(entry_rows[:index + 1]),
                    float(self.params.get("atr_sl_mult", 2.0)),
                    2 * (self.cost.taker_fee + self.cost.slippage_pct))
                position.update(protection)
                reason = self._close_exit_reason(position, entry_rows[:index + 1], candle)
                if reason:
                    exit_order = (candle["close"], reason)
            if exit_order is not None and position:
                cash += self._close_position(position, candle, exit_order[0], exit_order[1], trades)
                position = None
            elif position:
                curve.append(max(0.0, cash + self._mark_pnl(position, candle)))
            else:
                curve.append(cash)

            if (position is None and pending is None and index + 1 < len(entry)
                    and (trade_start is None or candle["timestamp"] >= trade_start)):
                setup = evaluate_setup(entry_rows[:index + 1], regime_rows[:regime_count], self.params)
                if setup.get("accepted") and funding_allows(
                        setup["direction"], self.cost.funding_rate):
                    if setup["confidence"] >= float(self.params.get("min_signal_quality", 0.65)):
                        setup = dict(setup)
                        setup["symbol"] = symbol
                        pending = setup

        if position is not None:
            last = entry[-1]
            cash += self._close_position(position, last, last["close"], "end_of_replay", trades)
            curve[-1] = cash
        return {"ok": True, **_metrics(curve, trades, initial_capital, symbol),
                "trade_log": trades, "equity_curve": curve}

    def _open_position(self, setup: Dict[str, Any], candle: Dict[str, Any], cash: float):
        direction = setup["direction"]
        slip = self.cost.slippage_pct
        entry = candle["open"] * (1 + slip if direction == "long" else 1 - slip)
        stop = float(setup["stop_loss"])
        if entry <= 0 or (direction == "long" and stop >= entry) or (direction == "short" and stop <= entry):
            return None
        risk = abs(entry - stop)
        quantity = base_risk_quantity(
            cash, entry, stop, float(self.params.get("risk_per_trade", 0.005)),
            int(self.params.get("leverage", 2)), float(self.params.get("margin_fraction", 0.10)), cash)
        if quantity <= 0 or not math.isfinite(quantity):
            return None
        take_profit = entry + risk * float(self.params.get("reward_r", 3.0)) * (1 if direction == "long" else -1)
        return {
            **setup, "entry_price": entry, "entry_time": candle["timestamp"],
            "entry_ts": int(candle["timestamp"].timestamp() * 1000),
            "initial_risk": risk, "stop_loss": stop, "take_profit": take_profit,
            "quantity": quantity, "entry_fee": entry * quantity * self.cost.taker_fee,
            "highest_price": entry, "lowest_price": entry,
        }

    @staticmethod
    def _exit_order(position: Dict[str, Any], candle: Dict[str, Any]):
        direction, stop, target = position["direction"], position["stop_loss"], position["take_profit"]
        if direction == "long":
            if candle["open"] <= stop:
                return candle["open"], "stop_gap"
            if candle["low"] <= stop:
                return stop, "stop_loss"
            if candle["open"] >= target:
                return candle["open"], "take_profit_gap"
            if candle["high"] >= target:
                return target, "take_profit"
        else:
            if candle["open"] >= stop:
                return candle["open"], "stop_gap"
            if candle["high"] >= stop:
                return stop, "stop_loss"
            if candle["open"] <= target:
                return candle["open"], "take_profit_gap"
            if candle["low"] <= target:
                return target, "take_profit"
        return None

    def _current_atr(self, rows: List[List[Any]]) -> float:
        if len(rows) < 16:
            return 0.0
        result = evaluate_donchian(
            np.asarray([row[2] for row in rows], dtype=float),
            np.asarray([row[3] for row in rows], dtype=float),
            np.asarray([row[4] for row in rows], dtype=float),
            {"donchian_period": int(self.params.get("donchian_period", 20))})
        return float(result.get("atr") or 0.0)

    def _close_exit_reason(self, position: Dict[str, Any], rows: List[List[Any]],
                           candle: Dict[str, Any]) -> Optional[str]:
        data_high = np.asarray([row[2] for row in rows], dtype=float)
        data_high = np.asarray([row[2] for row in rows], dtype=float)
        data_low = np.asarray([row[3] for row in rows], dtype=float)
        data_close = np.asarray([row[4] for row in rows], dtype=float)
        result = evaluate_donchian(data_high, data_low, data_close, {
            "donchian_period": int(self.params.get("donchian_period", 20))})
        reverse = ((position["direction"] == "long" and result.get("signal") == "short")
                   or (position["direction"] == "short" and result.get("signal") == "long"))
        if reverse:
            return "trend_reverse"
        return time_exit_reason(
            position, candle["close"], candle["timestamp"],
            float(self.params.get("stagnation_hours", 24.0)),
            float(self.params.get("max_hold_hours", 96.0)))

    def _funding_cash(self, position: Dict[str, Any], now_ms: int) -> float:
        periods = max(0, int((now_ms - position["entry_ts"])
                             / (self.cost.funding_interval_hours * 3600 * 1000)))
        notional = position["entry_price"] * position["quantity"]
        signed = notional * self.cost.funding_rate * periods
        return signed if position["direction"] == "short" else -signed

    def _mark_pnl(self, position: Dict[str, Any], candle: Dict[str, Any]) -> float:
        price = candle["close"]
        raw = ((price - position["entry_price"]) if position["direction"] == "long"
               else (position["entry_price"] - price)) * position["quantity"]
        now_ms = int(candle["timestamp"].timestamp() * 1000)
        return raw + self._funding_cash(position, now_ms)

    def _close_position(self, position: Dict[str, Any], candle: Dict[str, Any],
                        price: float, reason: str, trades: List[Dict[str, Any]]) -> float:
        direction = position["direction"]
        price = price * (1 - self.cost.slippage_pct if direction == "long" else 1 + self.cost.slippage_pct)
        quantity = position["quantity"]
        raw = ((price - position["entry_price"]) if direction == "long"
               else (position["entry_price"] - price)) * quantity
        exit_fee = price * quantity * self.cost.taker_fee
        now_ms = int(candle["timestamp"].timestamp() * 1000)
        funding = self._funding_cash(position, now_ms)
        net = raw - position["entry_fee"] - exit_fee + funding
        trades.append({"symbol": position.get("symbol"), "direction": direction,
                       "entry_time": position["entry_time"].isoformat(),
                       "exit_time": candle["timestamp"].isoformat(), "reason": reason,
                       "entry_price": position["entry_price"], "exit_price": price,
                       "quantity": quantity, "net_pnl": net})
        # entry_fee 已在开仓时扣除，这里不能把最终现金重复扣一次。
        return raw - exit_fee + funding
