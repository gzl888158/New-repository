"""ATR Trend Runner：榜单研究优点的本地化趋势策略。

4H 趋势 regime + 15m Donchian 突破 + 量能/资金费率过滤；
ATR 止损、盈利保护与时间退出。首版不加仓、不补量、不读取带单员仓位。
默认关闭；shadow 模式只维护虚拟状态与日志，不发布 Redis 交易信号。
"""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
from loguru import logger

from services.trend_vote import compute_trend_vote
from strategies._trend_base import TrendStrategyBase
from strategies.trend_sub_strategies import evaluate_donchian


def _finite_array(values: Any) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if not np.all(np.isfinite(array)):
        raise ValueError("non_finite_kline")
    return array


def _closed_rows(rows: List[List[Any]], require_confirm: bool = True) -> List[List[Any]]:
    """按时间升序保留已收盘 OKX K 线；生产默认要求 confirm=1。"""
    closed = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        if require_confirm and (len(row) < 9 or str(row[8]) != "1"):
            continue
        try:
            _finite_array(row[:6])
        except (TypeError, ValueError):
            continue
        closed.append(list(row))
    return sorted(closed, key=lambda item: int(item[0]))


def _arrays(rows: List[List[Any]]) -> Dict[str, np.ndarray]:
    return {
        "high": _finite_array([row[2] for row in rows]),
        "low": _finite_array([row[3] for row in rows]),
        "close": _finite_array([row[4] for row in rows]),
        "volume": _finite_array([row[5] for row in rows]),
    }


def _no_setup(reason: str) -> Dict[str, Any]:
    return {"accepted": False, "reason": reason}


def evaluate_setup(entry_klines: List[List[Any]], regime_klines: List[List[Any]],
                   params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """纯决策核：4H 同向 regime + 15m 突破 + 量能；仅使用已收盘数据。"""
    cfg = params or {}
    entry = _closed_rows(entry_klines, bool(cfg.get("require_confirm", True)))
    regime = _closed_rows(regime_klines, bool(cfg.get("require_confirm", True)))
    min_bars = int(cfg.get("min_bars", 60))
    if len(entry) < min_bars or len(regime) < min_bars:
        return _no_setup("insufficient_closed_klines")
    try:
        entry_data = _arrays(entry)
        regime_data = _arrays(regime)
    except ValueError:
        return _no_setup("non_finite_kline")

    adx_floor = float(cfg.get("adx_floor", 25.0))
    trend = compute_trend_vote(
        regime_data["close"], regime_data["high"], regime_data["low"],
        adx_floor=adx_floor, adx_saturation=float(cfg.get("adx_saturation", 40.0)),
    )
    regime_score = float(trend.get("direction", 0.0))
    regime_adx = float(trend.get("adx", 0.0))
    direction_floor = float(cfg.get("regime_direction_floor", 0.35))
    if regime_adx < adx_floor:
        return _no_setup("adx_below_floor")
    if abs(regime_score) < direction_floor:
        return _no_setup("regime_direction_weak")
    regime_direction = "long" if regime_score > 0 else "short"

    sl_mult = float(cfg.get("atr_sl_mult", 2.0))
    reward_r = float(cfg.get("reward_r", 3.0))
    breakout = evaluate_donchian(
        entry_data["high"], entry_data["low"], entry_data["close"],
        {"donchian_period": int(cfg.get("donchian_period", 20)),
         "atr_sl_multiplier": sl_mult, "atr_tp_multiplier": sl_mult * reward_r},
    )
    direction = breakout.get("signal")
    if direction not in ("long", "short") or not breakout.get("breakout"):
        return _no_setup("no_breakout")
    if direction != regime_direction:
        return _no_setup("regime_direction_mismatch")

    volume_period = int(cfg.get("volume_period", 20))
    previous = entry_data["volume"][-volume_period - 1:-1]
    volume_median = float(np.median(previous)) if len(previous) else 0.0
    if volume_median <= 0:
        return _no_setup("volume_median_zero")
    volume_ratio = float(entry_data["volume"][-1] / volume_median)
    volume_floor = float(cfg.get("volume_ratio_floor", 1.2))
    if volume_ratio < volume_floor:
        return _no_setup("volume_below_floor")

    price = float(entry_data["close"][-1])
    atr = float(breakout.get("atr") or 0.0)
    stop_loss = breakout.get("stop_loss")
    take_profit = breakout.get("take_profit")
    if price <= 0 or atr <= 0 or stop_loss is None or take_profit is None:
        return _no_setup("invalid_atr_or_price")
    risk_distance = abs(price - float(stop_loss))
    if risk_distance <= 0 or abs(float(take_profit) - price) < risk_distance * reward_r * 0.999:
        return _no_setup("invalid_risk_reward")

    confidence = min(
        0.95,
        float(breakout.get("confidence", 0.0))
        + min(0.10, float(trend.get("adx_strength", 0.0)) * 0.10)
        + min(0.05, max(0.0, volume_ratio - volume_floor) * 0.05),
    )
    return {
        "accepted": True,
        "direction": direction,
        "price": price,
        "stop_loss": float(stop_loss),
        "take_profit": float(take_profit),
        "atr": atr,
        "risk_distance": risk_distance,
        "confidence": confidence,
        "regime_adx": regime_adx,
        "regime_score": regime_score,
        "volume_ratio": volume_ratio,
    }


def funding_allows(direction: str, rate: Optional[float], long_high: float = 0.0008,
                   short_high: float = -0.0008) -> bool:
    """新策略费率 fail-closed：缺失/非有限值或逆向拥挤均拒绝。"""
    if rate is None:
        return False
    try:
        value = float(rate)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(value):
        return False
    if direction == "long" and value >= long_high:
        return False
    if direction == "short" and value <= short_high:
        return False
    return True


def base_risk_quantity(equity: float, price: float, stop_loss: float,
                       risk_fraction: float = 0.005, leverage: int = 2,
                       margin_fraction: float = 0.10,
                       available_margin: Optional[float] = None) -> float:
    """止损距离定风险，再受杠杆、保证金帽和实际可用保证金约束。"""
    distance = abs(float(price) - float(stop_loss))
    if equity <= 0 or price <= 0 or distance <= 0 or leverage <= 0:
        return 0.0
    available = equity if available_margin is None else max(0.0, available_margin)
    margin_cap = min(equity * margin_fraction, available)
    by_risk = equity * risk_fraction / distance
    by_margin = margin_cap * leverage / price
    return max(0.0, min(by_risk, by_margin))


def next_protection(position: Dict[str, Any], price: float, atr: float,
                    atr_mult: float = 2.0, round_trip_cost_rate: float = 0.0012) -> Dict[str, Any]:
    """+1R 后覆盖成本，随后 2ATR 跟踪；返回只收紧的新保护状态。"""
    direction = position["direction"]
    entry = float(position["entry_price"])
    initial_risk = float(position["initial_risk"])
    old_stop = float(position.get("stop_loss") or 0.0)
    if initial_risk <= 0 or atr <= 0 or price <= 0:
        return {"stop_loss": old_stop,
                "highest_price": position.get("highest_price", entry),
                "lowest_price": position.get("lowest_price", entry)}
    cost_offset = entry * max(0.0, round_trip_cost_rate)
    if direction == "long":
        highest = max(float(position.get("highest_price") or entry), price)
        candidate = highest - atr * atr_mult
        if highest - entry >= initial_risk:
            candidate = max(candidate, entry + cost_offset)
        new_stop = max(old_stop, candidate)
        return {"stop_loss": new_stop, "highest_price": highest,
                "lowest_price": float(position.get("lowest_price") or entry)}
    lowest = min(float(position.get("lowest_price") or entry), price)
    candidate = lowest + atr * atr_mult
    if entry - lowest >= initial_risk:
        candidate = min(candidate, entry - cost_offset)
    new_stop = min(old_stop, candidate) if old_stop > 0 else candidate
    return {"stop_loss": new_stop, "highest_price": float(position.get("highest_price") or entry),
            "lowest_price": lowest}


def time_exit_reason(position: Dict[str, Any], price: float, now: datetime,
                     stagnation_hours: float = 24.0, max_hours: float = 96.0,
                     stagnation_r: float = 0.5) -> Optional[str]:
    entry_time = position.get("entry_time")
    if not isinstance(entry_time, datetime):
        return None
    hours = (now - entry_time).total_seconds() / 3600.0
    if hours >= max_hours:
        return "max_hold_time"
    if hours >= stagnation_hours:
        entry = float(position.get("entry_price") or 0.0)
        risk = float(position.get("initial_risk") or 0.0)
        if entry > 0 and risk > 0:
            move = (price - entry) if position.get("direction") == "long" else (entry - price)
            if move / risk < stagnation_r:
                return "stagnation_time"
    return None


class AtrTrendRunnerStrategy(TrendStrategyBase):
    STRATEGY_KEY = "atr_trend_runner"
    DISPLAY_NAME = "ATR趋势Runner"
    SYMBOL_SCOPE = "tier1"
    DEFAULT_BAR = "15m"
    ENTRY_SIGNAL_TYPE = "atr_trend_runner_entry"
    EXIT_SIGNAL_TYPE = "atr_trend_runner_exit"

    def __init__(self, config, okx_client, redis_cache):
        super().__init__(config, okx_client, redis_cache)
        self._mode = str(self._cfg.get("mode", "live")).lower()
        self._regime_bar = str(self._cfg.get("regime_bar", "4H"))
        self._leverage_cap = min(2, max(1, self._safe_int(self._cfg.get("leverage", 2), 2)))
        self._risk_fraction = self._safe_float(self._cfg.get("risk_per_trade", 0.005), 0.005)
        self._margin_fraction = self._safe_float(self._cfg.get("margin_fraction", 0.10), 0.10)
        self._atr_sl_mult = self._safe_float(self._cfg.get("atr_sl_mult", 2.0), 2.0)
        self._slippage_rate = self._safe_float(self._cfg.get("slippage_rate", 0.0002), 0.0002)
        self._shadow_events: List[Dict[str, Any]] = []

    def _get_leverage(self, symbol: str) -> int:
        return min(super()._get_leverage(symbol), self._leverage_cap)

    def _setup_params(self) -> Dict[str, Any]:
        keys = ("min_bars", "adx_floor", "adx_saturation", "regime_direction_floor",
                "donchian_period", "volume_period", "volume_ratio_floor", "reward_r")
        params = {key: self._cfg[key] for key in keys if key in self._cfg}
        params["atr_sl_mult"] = self._atr_sl_mult
        return params

    async def _fetch_bar(self, symbol: str, bar: str, limit: int = 120):
        try:
            rows = await self.okx_client.get_kline_async(symbol, bar, limit=limit)
            return sorted(rows or [], key=lambda row: int(row[0]))
        except Exception as exc:
            logger.debug(f"[{self._strategy_name}] {symbol} {bar} K线失败: {exc}")
            return []

    async def _check_signals(self):
        if sum(p.get("status") == "open" for p in self._position_state.values()) >= self._max_concurrent_positions:
            return
        for symbol in self._symbols:
            if self._position_state.get(symbol, {}).get("status") == "open":
                continue
            if time.time() - self._last_exit_time.get(symbol, 0.0) < self._post_exit_cooldown:
                continue
            entry, regime = await asyncio.gather(
                self._fetch_bar(symbol, self._bar), self._fetch_bar(symbol, self._regime_bar))
            setup = evaluate_setup(entry, regime, self._setup_params())
            if not setup.get("accepted"):
                continue
            direction = setup["direction"]
            rate = await self._funding_enhancer.get_funding_rate(symbol)
            if not funding_allows(direction, rate):
                continue
            confidence = await self._funding_enhancer.adjust_entry_confidence(
                symbol, direction, setup["confidence"])
            if confidence < self._min_signal_quality:
                continue
            if self._check_cross_strategy_conflict(symbol, direction):
                continue
            quantity, _ = await asyncio.to_thread(
                self._risk_quantity, symbol, setup["price"], setup["stop_loss"])
            if quantity <= 0 or not self._profit_covers_fees(setup, quantity):
                continue
            self._publish_entry_signal(
                symbol, direction, setup["price"], quantity,
                self._round_price(symbol, setup["stop_loss"]),
                self._round_price(symbol, setup["take_profit"]), confidence)

    def _risk_quantity(self, symbol: str, price: float, stop_loss: float):
        """可用权益 fail-closed；合约张数向下取整，最小名义不足直接返回零。"""
        try:
            account = self.okx_client.get_account_info() or {}
            detail = next((d for d in account.get("details", []) if d.get("ccy") == "USDT"), {})
            equity = self._safe_float(detail.get("eq"), self._safe_float(account.get("totalEq"), 0.0))
            available = self._safe_float(detail.get("availEq"), 0.0)
            leverage = self._get_leverage(symbol)
            quantity = base_risk_quantity(equity, price, stop_loss, self._risk_fraction,
                                          leverage, self._margin_fraction, available)
            if quantity <= 0:
                return 0.0, 0.0
            info = self.okx_client.get_instrument_info(symbol) or {}
            contracts = self.okx_client.coin_to_contracts(symbol, quantity)
            contracts = self.okx_client.round_quantity_to_lot(symbol, contracts, round_up=False)
            final_quantity = self.okx_client.contracts_to_coins(symbol, contracts)
            min_notional = self._safe_float(info.get("minSz"), 0.0) * self._safe_float(info.get("ctVal"), 0.0) * price
            notional = final_quantity * price
            if final_quantity <= 0 or notional <= 0 or notional + 1e-12 < min_notional:
                return 0.0, 0.0
            if final_quantity * abs(price - stop_loss) > equity * self._risk_fraction + 1e-9:
                return 0.0, 0.0
            return final_quantity, notional / leverage
        except Exception as exc:
            logger.warning(f"[{self._strategy_name}] {symbol} 风险仓位计算失败，跳过: {exc}")
            return 0.0, 0.0

    def _profit_covers_fees(self, setup: Dict[str, Any], quantity: float) -> bool:
        expected = abs(setup["take_profit"] - setup["price"]) * quantity
        costs = setup["price"] * quantity * (2 * self._taker_fee_rate + 2 * self._slippage_rate)
        return expected > costs * 1.5

    async def _manage_positions(self):
        for symbol, position in list(self._position_state.items()):
            if position.get("status") != "open":
                continue
            rows = _closed_rows(await self._fetch_bar(symbol, self._bar), require_confirm=True)
            if len(rows) < 30:
                continue
            data = _arrays(rows)
            result = evaluate_donchian(data["high"], data["low"], data["close"], {
                "donchian_period": int(self._cfg.get("donchian_period", 20)),
                "atr_sl_multiplier": self._atr_sl_mult,
                "atr_tp_multiplier": self._atr_sl_mult * float(self._cfg.get("reward_r", 3.0)),
            })
            price = float(data["close"][-1])
            direction = position["direction"]
            quantity = self._safe_float(position.get("current_quantity"), 0.0)
            reverse = ((direction == "long" and result.get("signal") == "short")
                       or (direction == "short" and result.get("signal") == "long"))
            reason = "trend_reverse" if reverse else time_exit_reason(
                position, price, datetime.now(),
                float(self._cfg.get("stagnation_hours", 24.0)),
                float(self._cfg.get("max_hold_hours", 96.0)))
            take_profit = self._safe_float(position.get("take_profit"), 0.0)
            if reason is None and take_profit > 0:
                if ((direction == "long" and price >= take_profit)
                        or (direction == "short" and price <= take_profit)):
                    reason = "take_profit"
            if reason:
                self._publish_exit_signal(symbol, direction, price, quantity, reason=reason)
                continue
            protection = next_protection(
                position, price, self._safe_float(result.get("atr"), 0.0), self._atr_sl_mult,
                2 * (self._taker_fee_rate + self._slippage_rate))
            position.update(protection)
            stop = self._safe_float(position.get("stop_loss"), 0.0)
            if stop > 0 and ((direction == "long" and price <= stop)
                             or (direction == "short" and price >= stop)):
                self._publish_exit_signal(symbol, direction, price, quantity, reason="stop_loss")

    async def _sync_positions_with_exchange(self):
        # shadow 是独立虚拟仓位，不得因交易所没有该仓位而被同步清除。
        if self._mode != "shadow":
            await super()._sync_positions_with_exchange()

    def _publish_entry_signal(self, symbol: str, direction: str, price: float,
                              quantity: float, stop_loss, take_profit, confidence: float):
        if self._mode != "shadow":
            result = super()._publish_entry_signal(symbol, direction, price, quantity,
                                                   stop_loss, take_profit, confidence)
            position = self._position_state.get(symbol)
            if position and position.get("status") == "open":
                position.update({"initial_risk": abs(price - stop_loss),
                                 "highest_price": price, "lowest_price": price})
            return result
        self._position_state[symbol] = {
            "direction": direction, "entry_price": price, "current_quantity": quantity,
            "stop_loss": stop_loss, "take_profit": take_profit,
            "initial_risk": abs(price - stop_loss), "highest_price": price,
            "lowest_price": price, "status": "open", "entry_time": datetime.now(),
            "mode": "shadow",
        }
        self._last_signal_time[symbol] = datetime.now()
        self._shadow_events.append({"type": "entry", "symbol": symbol, "direction": direction,
                                    "price": price, "quantity": quantity,
                                    "timestamp": datetime.now().isoformat()})
        logger.info(f"[{self._strategy_name}][SHADOW] entry {direction} {symbol} "
                    f"@ {price:.4f} qty={quantity} conf={confidence:.2f}")

    def _publish_exit_signal(self, symbol: str, direction: str, price: float,
                             quantity: float, reason: str = "exit"):
        if self._mode != "shadow":
            return super()._publish_exit_signal(symbol, direction, price, quantity, reason)
        position = self._position_state.get(symbol) or {}
        entry = self._safe_float(position.get("entry_price"), 0.0)
        pnl = ((price - entry) if direction == "long" else (entry - price)) * quantity
        self._shadow_events.append({"type": "exit", "symbol": symbol, "direction": direction,
                                    "price": price, "quantity": quantity, "pnl": pnl,
                                    "reason": reason, "timestamp": datetime.now().isoformat()})
        self._position_state.pop(symbol, None)
        self._last_signal_time[symbol] = datetime.now()
        self._last_exit_time[symbol] = time.time()
        logger.info(f"[{self._strategy_name}][SHADOW] exit {direction} {symbol} "
                    f"@ {price:.4f} pnl={pnl:.4f} reason={reason}")

    def get_health(self) -> Dict[str, Any]:
        health = super().get_health()
        health.update({"mode": self._mode, "leverage_cap": self._leverage_cap,
                       "risk_per_trade": self._risk_fraction,
                       "regime_bar": self._regime_bar,
                       "shadow_events": len(self._shadow_events)})
        return health

    def collect_persistent_state(self) -> Dict[str, Any]:
        state = super().collect_persistent_state()
        state["_shadow_events"] = self._shadow_events[-200:]
        return state

    def restore_persistent_state(self, state: Dict[str, Any]):
        super().restore_persistent_state(state)
        self._shadow_events = list(state.get("_shadow_events") or [])[-200:]
