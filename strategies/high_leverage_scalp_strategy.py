"""独立高杠杆短线通道（r186）：20x 封顶、5–30 分钟短持仓、模式自有仓位与退出。

Why：用户指令「增强高杠杆、短持仓能力」（选择：新建独立高杠杆短线模式 / 20x / 5–30 分钟）。
既有网格/趋势策略受聚焦分配（单一策略+单一标的+单持仓）、统一仓位器（tier 2x 封顶 +
max_order_usdt 6U）、总杠杆公式（新单杠杆 × 既有保证金）与合约风控 ≥15x 自动降到 5x
约束，无法承载 20x 短持仓。本通道以策略键 ``high_leverage_scalp`` 独立成道：
- 入口：1m 已收盘 K 线 EMA(9/21) 同向 + N 根唐奇安突破 + RSI 区间 + 量比确认；
- 仓位：权益 × margin_pct 保证金帽 × 杠杆封顶 与 权益 × risk_pct / 止损距离 风险帽取小；
- 退出：止损 / 止盈 / 成本保本后 ATR 跟踪 / max_hold 时间退出 / 停滞退出（引擎侧循环
  5s 级扫描 + 交易所条件单 SL/TP 兜底）；
- 自有配额：聚焦层/统一仓位/总杠杆/并发上限/合约风控/regime 门由 ``kernel.independent_lane``
  闸门放行，仅对显式 ``independent_lane: true`` 且 ``enabled: true`` 的策略键生效。

默认 ``mode: shadow``：只维护虚拟仓位与虚拟成交日志（不发 Redis 信号、零交易所写）；
``mode: live`` 才发布真实信号，切换须用户单独确认。
"""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
from loguru import logger

from kernel.independent_lane import lane_leverage_cap
from strategies._trend_base import TrendStrategyBase


# ════════════════════════════════════════════════════════════════════════
# 纯函数：K 线清洗 / 指标 / 入场判定 / 保护与退出 / 仓位
# ════════════════════════════════════════════════════════════════════════

def _closed_rows(rows: List[Any], require_confirm: bool = True) -> List[List[Any]]:
    """按时间升序保留已收盘、六列均为有限数的 OKX K 线；生产默认要求 confirm=1。"""
    closed = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        if require_confirm and (len(row) < 9 or str(row[8]) != "1"):
            continue
        try:
            values = np.asarray(row[:6], dtype=float)
            ts = int(float(row[0]))
        except (TypeError, ValueError):
            continue
        if not np.all(np.isfinite(values)):
            continue
        closed.append((ts, list(row)))
    closed.sort(key=lambda item: item[0])
    return [row for _, row in closed]


def _ema(values: np.ndarray, period: int) -> float:
    if period <= 0 or len(values) < period:
        return float("nan")
    alpha = 2.0 / (period + 1.0)
    ema = float(values[0])
    for value in values[1:]:
        ema = alpha * float(value) + (1.0 - alpha) * ema
    return ema


def _rsi(closes: np.ndarray, period: int = 14) -> float:
    """Wilder RSI（首段均值 + Wilder 平滑）。数据不足返回 NaN。"""
    if period <= 0 or len(closes) <= period:
        return float("nan")
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(gains[:period].mean())
    avg_loss = float(losses[:period].mean())
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + float(gains[i])) / period
        avg_loss = (avg_loss * (period - 1) + float(losses[i])) / period
    if avg_loss <= 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> float:
    """Wilder ATR。数据不足/非法返回 NaN。"""
    if period <= 0 or len(closes) <= period:
        return float("nan")
    prev_close = closes[:-1]
    tr = np.maximum(
        highs[1:] - lows[1:],
        np.maximum(np.abs(highs[1:] - prev_close), np.abs(lows[1:] - prev_close)),
    )
    atr = float(tr[:period].mean())
    for value in tr[period:]:
        atr = (atr * (period - 1) + float(value)) / period
    return atr


def _atr_from_rows(rows: List[List[Any]], period: int = 14) -> float:
    """从已收盘 K 线行计算 ATR（数据不足/异常返回 0.0）。"""
    if len(rows) <= period:
        return 0.0
    try:
        highs = np.asarray([float(r[2]) for r in rows], dtype=float)
        lows = np.asarray([float(r[3]) for r in rows], dtype=float)
        closes = np.asarray([float(r[4]) for r in rows], dtype=float)
    except (TypeError, ValueError):
        return 0.0
    if not (np.all(np.isfinite(highs)) and np.all(np.isfinite(lows)) and np.all(np.isfinite(closes))):
        return 0.0
    atr = _atr(highs, lows, closes, period)
    return atr if math.isfinite(atr) and atr > 0 else 0.0


def _num(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clamp(value: float, lower: Any, upper: Any) -> float:
    lo, hi = _num(lower, value), _num(upper, value)
    if lo > hi:
        lo, hi = hi, lo
    return min(max(value, lo), hi)


def _reject(reason: str) -> Dict[str, Any]:
    return {"accepted": False, "reason": reason}


def evaluate_scalp_setup(klines: List[Any], params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """纯决策核（仅已收盘 K 线）：EMA 同向 + 唐奇安突破 + RSI 区间 + 量比，ATR 定 SL/TP。"""
    cfg = dict(params or {})
    rows = _closed_rows(klines, bool(cfg.get("require_confirm", True)))
    if len(rows) < int(cfg.get("min_bars", 40)):
        return _reject("insufficient_closed_klines")
    highs = np.asarray([float(r[2]) for r in rows], dtype=float)
    lows = np.asarray([float(r[3]) for r in rows], dtype=float)
    closes = np.asarray([float(r[4]) for r in rows], dtype=float)
    volumes = np.asarray([float(r[5]) for r in rows], dtype=float)
    price = float(closes[-1])
    if price <= 0 or not np.isfinite(price):
        return _reject("invalid_price")
    atr = _atr(highs, lows, closes, int(cfg.get("atr_period", 14)))
    if not math.isfinite(atr) or atr <= 0:
        return _reject("invalid_atr")
    atr_pct = atr / price
    if atr_pct < _num(cfg.get("min_atr_pct"), 0.0006):
        return _reject("atr_below_floor")
    if atr_pct > _num(cfg.get("max_atr_pct"), 0.01):
        return _reject("atr_above_ceiling")
    ema_fast = _ema(closes, int(cfg.get("ema_fast", 9)))
    ema_slow = _ema(closes, int(cfg.get("ema_slow", 21)))
    rsi = _rsi(closes, int(cfg.get("rsi_period", 14)))
    if not (math.isfinite(ema_fast) and math.isfinite(ema_slow) and math.isfinite(rsi)):
        return _reject("indicator_unavailable")
    lookback = int(cfg.get("lookback", 20))
    if len(rows) < lookback + 1:
        return _reject("insufficient_lookback")
    upper = float(np.max(highs[-lookback - 1:-1]))
    lower = float(np.min(lows[-lookback - 1:-1]))
    volume_period = int(cfg.get("volume_period", 20))
    prev_volume = volumes[-volume_period - 1:-1]
    volume_median = float(np.median(prev_volume)) if len(prev_volume) else 0.0
    if volume_median <= 0:
        return _reject("volume_median_zero")
    volume_ratio = float(volumes[-1] / volume_median)
    vol_floor = _num(cfg.get("volume_ratio_floor"), 1.3)
    if volume_ratio < vol_floor:
        return _reject("volume_below_floor")
    direction = None
    if price > ema_slow and ema_fast > ema_slow and price > upper:
        direction = "long"
    elif price < ema_slow and ema_fast < ema_slow and price < lower:
        direction = "short"
    if direction is None:
        return _reject("no_setup")
    if direction == "long":
        if not (_num(cfg.get("rsi_long_min"), 50.0) <= rsi <= _num(cfg.get("rsi_long_max"), 80.0)):
            return _reject("rsi_out_of_band")
        breakout_atr = (price - upper) / atr
    else:
        if not (_num(cfg.get("rsi_short_min"), 20.0) <= rsi <= _num(cfg.get("rsi_short_max"), 50.0)):
            return _reject("rsi_out_of_band")
        breakout_atr = (lower - price) / atr
    sl_pct = _clamp(atr * _num(cfg.get("atr_sl_mult"), 1.2) / price,
                    cfg.get("min_sl_pct", 0.0018), cfg.get("max_sl_pct", 0.0045))
    tp_pct = _clamp(atr * _num(cfg.get("atr_tp_mult"), 2.0) / price,
                    cfg.get("min_tp_pct", 0.0040), cfg.get("max_tp_pct", 0.0090))
    min_rr = _num(cfg.get("min_reward_risk"), 1.5)
    if tp_pct < sl_pct * min_rr:
        tp_pct = min(_num(cfg.get("max_tp_pct"), 0.0090), sl_pct * min_rr)
    if tp_pct + 1e-12 < sl_pct * min_rr:
        return _reject("reward_risk_below_floor")
    if direction == "long":
        stop_loss, take_profit = price * (1.0 - sl_pct), price * (1.0 + tp_pct)
    else:
        stop_loss, take_profit = price * (1.0 + sl_pct), price * (1.0 - tp_pct)
    confidence = 0.55 \
        + min(0.10, max(0.0, volume_ratio - vol_floor) * 0.05) \
        + min(0.12, max(0.0, breakout_atr) * 0.10) \
        + min(0.08, max(0.0, abs(rsi - 50.0) / 250.0)) \
        + min(0.06, max(0.0, atr_pct / _num(cfg.get("target_atr_pct"), 0.0015)) * 0.03)
    return {
        "accepted": True,
        "direction": direction,
        "price": price,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "atr": atr,
        "atr_pct": atr_pct,
        "sl_pct": sl_pct,
        "tp_pct": tp_pct,
        "rsi": rsi,
        "ema_fast": ema_fast,
        "ema_slow": ema_slow,
        "upper": upper,
        "lower": lower,
        "volume_ratio": volume_ratio,
        "breakout_atr": breakout_atr,
        "confidence": round(min(0.92, max(0.50, confidence)), 4),
    }


def update_scalp_protection(position: Dict[str, Any], price: float, atr: float,
                            breakeven_trigger_r: float = 1.0, trail_atr_mult: float = 1.0,
                            cost_rate: float = 0.0015) -> Dict[str, Any]:
    """+breakeven_trigger_r×R 后止损移到成本上方并 1×ATR 跟踪；只收紧，永不改宽。"""
    direction = position.get("direction")
    entry = _num(position.get("entry_price"), 0.0)
    initial_risk = _num(position.get("initial_risk"), 0.0)
    old_stop = _num(position.get("stop_loss"), 0.0)
    highest = max(_num(position.get("highest_price"), entry), entry)
    lowest = min(_num(position.get("lowest_price"), entry), entry)
    old_kind = str(position.get("stop_kind") or "initial")
    out = {"stop_loss": old_stop, "highest_price": highest, "lowest_price": lowest, "stop_kind": old_kind}
    if entry <= 0 or initial_risk <= 0 or price <= 0 or direction not in ("long", "short"):
        return out
    cost_buffer = entry * max(0.0, cost_rate)
    trigger = initial_risk * breakeven_trigger_r - 1e-9 * max(1.0, entry)  # 浮点边界容差
    if direction == "long":
        highest = max(highest, price)
        out["highest_price"] = highest
        if highest - entry >= trigger:
            candidate = entry + cost_buffer
            if atr > 0 and trail_atr_mult > 0:
                candidate = max(candidate, highest - atr * trail_atr_mult)
            if candidate > old_stop:
                out["stop_loss"] = candidate
                out["stop_kind"] = "trailing_stop" if candidate > entry + cost_buffer + 1e-12 else "breakeven_stop"
    else:
        lowest = min(lowest, price)
        out["lowest_price"] = lowest
        if entry - lowest >= trigger:
            candidate = entry - cost_buffer
            if atr > 0 and trail_atr_mult > 0:
                candidate = min(candidate, lowest + atr * trail_atr_mult)
            if old_stop <= 0 or candidate < old_stop:
                out["stop_loss"] = candidate
                out["stop_kind"] = "trailing_stop" if candidate < entry - cost_buffer - 1e-12 else "breakeven_stop"
    return out


def scalp_exit_reason(position: Dict[str, Any], price: float, now: datetime,
                      max_hold_minutes: float = 30.0, stagnation_minutes: float = 10.0,
                      stagnation_r: float = 0.3) -> Optional[str]:
    """退出判据（优先级：止损 → 止盈 → 时间退出 → 停滞退出）。返回 None 表示继续持有。

    退出原因词表与 trade_journal 早平豁免关键词对齐：initial→``stop_loss``，
    保本/跟踪→``breakeven_stop``/``trailing_stop``，时间类→``dynamic_*``（含 dynamic）。
    """
    direction = position.get("direction")
    if direction not in ("long", "short") or price <= 0:
        return None
    stop = _num(position.get("stop_loss"), 0.0)
    if stop > 0 and ((direction == "long" and price <= stop) or (direction == "short" and price >= stop)):
        kind = str(position.get("stop_kind") or "initial")
        if kind in ("breakeven_stop", "trailing_stop"):
            return kind
        return "stop_loss"
    take_profit = _num(position.get("take_profit"), 0.0)
    if take_profit > 0 and ((direction == "long" and price >= take_profit)
                            or (direction == "short" and price <= take_profit)):
        return "take_profit"
    entry_time = position.get("entry_time")
    if isinstance(entry_time, str):
        try:
            entry_time = datetime.fromisoformat(entry_time)
        except (TypeError, ValueError):
            entry_time = None
    if not isinstance(entry_time, datetime) or now is None:
        return None
    held_minutes = (now - entry_time).total_seconds() / 60.0
    if held_minutes >= max_hold_minutes:
        return "dynamic_time_exit"
    if held_minutes >= stagnation_minutes:
        entry = _num(position.get("entry_price"), 0.0)
        initial_risk = _num(position.get("initial_risk"), 0.0)
        move = (price - entry) if direction == "long" else (entry - price)
        if entry > 0 and initial_risk > 0 and move < stagnation_r * initial_risk:
            return "dynamic_stagnation_exit"
    return None


def compute_scalp_quantity(equity: float, price: float, stop_loss: float, leverage: float,
                           margin_pct: float = 0.015, risk_pct: float = 0.001,
                           max_notional: float = 160.0, min_notional: float = 5.0) -> Dict[str, float]:
    """模式自有 sizing：保证金帽（权益×margin_pct×杠杆）与止损风险帽（权益×risk_pct/止损距离×价）取小。"""
    zero = {"quantity": 0.0, "notional": 0.0, "margin": 0.0}
    try:
        equity, price, stop_loss, leverage = float(equity), float(price), float(stop_loss), float(leverage)
    except (TypeError, ValueError):
        return zero
    if not all(math.isfinite(v) for v in (equity, price, stop_loss, leverage)):
        return zero
    if equity <= 0 or price <= 0 or leverage <= 0:
        return zero
    stop_distance = abs(price - stop_loss)
    if stop_distance <= 0:
        return zero
    by_margin = equity * max(0.0, float(margin_pct)) * leverage
    by_risk = equity * max(0.0, float(risk_pct)) / stop_distance * price
    notional = min(by_margin, by_risk)
    if max_notional and max_notional > 0:
        notional = min(notional, float(max_notional))
    if notional <= 0 or notional < float(min_notional or 0.0):
        return zero
    return {"quantity": notional / price, "notional": notional, "margin": notional / leverage}


# ════════════════════════════════════════════════════════════════════════
# 策略类（StrategyDiscovery 自动发现 → 名称 high_leverage_scalp）
# ════════════════════════════════════════════════════════════════════════

class HighLeverageScalpStrategy(TrendStrategyBase):
    STRATEGY_KEY = "high_leverage_scalp"
    DISPLAY_NAME = "高杠杆短线(20x)"
    SYMBOL_SCOPE = "tier1_tier2"
    DEFAULT_BAR = "1m"
    ENTRY_SIGNAL_TYPE = "high_leverage_scalp_entry"
    EXIT_SIGNAL_TYPE = "high_leverage_scalp_exit"

    _SETUP_KEYS = (
        "min_bars", "lookback", "ema_fast", "ema_slow", "rsi_period", "rsi_long_min", "rsi_long_max",
        "rsi_short_min", "rsi_short_max", "atr_period", "atr_sl_mult", "atr_tp_mult", "min_sl_pct",
        "max_sl_pct", "min_tp_pct", "max_tp_pct", "min_reward_risk", "min_atr_pct", "max_atr_pct",
        "volume_period", "volume_ratio_floor", "target_atr_pct",
    )

    def __init__(self, config, okx_client, redis_cache):
        super().__init__(config, okx_client, redis_cache)
        cfg = self._cfg
        self._mode = str(cfg.get("mode", "shadow")).strip().lower()
        self._leverage_cap = lane_leverage_cap(config, self.STRATEGY_KEY)
        self._margin_pct = self._safe_float(cfg.get("margin_pct", 0.015), 0.015)
        self._risk_pct = self._safe_float(cfg.get("risk_pct", 0.001), 0.001)
        self._max_notional = self._safe_float(cfg.get("max_notional_usdt", 160.0), 160.0)
        self._min_notional = self._safe_float(cfg.get("min_notional_usdt", 5.0), 5.0)
        self._max_hold_minutes = self._safe_float(cfg.get("max_hold_minutes", 30.0), 30.0)
        self._stagnation_minutes = self._safe_float(cfg.get("stagnation_minutes", 10.0), 10.0)
        self._stagnation_r = self._safe_float(cfg.get("stagnation_r", 0.3), 0.3)
        self._breakeven_trigger_r = self._safe_float(cfg.get("breakeven_trigger_r", 1.0), 1.0)
        self._trail_atr_mult = self._safe_float(cfg.get("trail_atr_mult", 1.0), 1.0)
        self._round_trip_cost_rate = 2 * self._taker_fee_rate + 0.0005
        self._setup_cfg = {k: cfg[k] for k in self._SETUP_KEYS if k in cfg}
        self._setup_cfg["require_confirm"] = bool(cfg.get("require_confirm", True))
        self._min_hold_minutes = self._safe_float(cfg.get("min_hold_minutes", 0.0), 0.0)
        self._shadow_events: List[Dict[str, Any]] = []

    def _build_symbols(self) -> List[str]:
        raw = self._cfg.get("symbols") or []
        symbols: List[str] = []
        for item in raw if isinstance(raw, (list, tuple)) else []:
            sym = str(item or "").strip().upper()
            if not sym:
                continue
            if not sym.endswith("-USDT-SWAP") and not sym.endswith("-USDT"):
                sym = f"{sym}-USDT-SWAP"
            if sym not in symbols:
                symbols.append(sym)
        return symbols

    def _get_leverage(self, symbol: str) -> int:
        return int(self._leverage_cap)

    def _record_shadow_event(self, event: Dict[str, Any]) -> None:
        payload = dict(event)
        payload.setdefault("timestamp", datetime.now().isoformat())
        self._shadow_events.append(payload)
        if len(self._shadow_events) > 200:
            self._shadow_events = self._shadow_events[-200:]

    @staticmethod
    def _hold_minutes(position: Dict[str, Any]) -> float:
        entry_time = position.get("entry_time")
        if not isinstance(entry_time, datetime):
            return 0.0
        return max(0.0, (datetime.now() - entry_time).total_seconds() / 60.0)

    def _profit_covers_costs(self, price: float, take_profit: float, quantity: float) -> bool:
        expected = abs(float(take_profit) - float(price)) * float(quantity)
        costs = float(price) * float(quantity) * self._round_trip_cost_rate
        return costs > 0 and expected >= costs * 2.0

    def _size_position(self, symbol: str, price: float, stop_loss: float) -> Dict[str, float]:
        """可用权益 fail-closed；保证金/风险/最大名义三帽取小，按 lot 向下取整（同步，to_thread 调用）。"""
        zero = {"quantity": 0.0, "notional": 0.0, "margin": 0.0}
        try:
            account = self.okx_client.get_account_info() or {}
            detail = next((d for d in account.get("details", []) if d.get("ccy") == "USDT"), {})
            equity = self._safe_float(detail.get("eq"), self._safe_float(account.get("totalEq"), 0.0))
            available = self._safe_float(detail.get("availEq"), 0.0)
            if available > 0 and available < equity:
                equity = available
            leverage = self._get_leverage(symbol)
            if equity <= 0:
                return zero
            sized = compute_scalp_quantity(
                equity, price, stop_loss, leverage,
                margin_pct=self._margin_pct, risk_pct=self._risk_pct,
                max_notional=self._max_notional, min_notional=self._min_notional)
            quantity = self._safe_float(sized.get("quantity"), 0.0)
            if quantity <= 0:
                return zero
            contracts = self.okx_client.coin_to_contracts(symbol, quantity)
            contracts = self.okx_client.round_quantity_to_lot(symbol, contracts, round_up=False)
            final_quantity = self.okx_client.contracts_to_coins(symbol, contracts)
            notional = final_quantity * price
            if final_quantity <= 0 or notional < self._min_notional:
                return zero
            return {"quantity": final_quantity, "notional": notional, "margin": notional / leverage}
        except Exception as exc:
            logger.warning(f"[{self._strategy_name}] {symbol} 通道仓位计算失败，跳过: {exc}")
            return zero

    async def _check_signals(self):
        if self._mode not in ("live", "shadow") or not self._symbols:
            return
        open_count = sum(1 for p in self._position_state.values() if p.get("status") == "open")
        if open_count >= self._max_concurrent_positions:
            return
        for symbol in self._symbols:
            if self._position_state.get(symbol, {}).get("status") == "open":
                continue
            if time.time() - self._last_exit_time.get(symbol, 0.0) < self._post_exit_cooldown:
                continue
            limit = int(self._setup_cfg.get("min_bars", 40)) + 10
            klines = await self._fetch_klines(symbol, limit=limit)
            setup = evaluate_scalp_setup(klines, self._setup_cfg)
            if not setup.get("accepted") or setup["confidence"] < self._min_signal_quality:
                continue
            direction = setup["direction"]
            if self._check_cross_strategy_conflict(symbol, direction):
                continue
            price = float(self._round_price(symbol, setup["price"]) or setup["price"])
            stop_loss = float(self._round_price(symbol, setup["stop_loss"]) or setup["stop_loss"])
            take_profit = float(self._round_price(symbol, setup["take_profit"]) or setup["take_profit"])
            sized = await asyncio.to_thread(self._size_position, symbol, price, stop_loss)
            if sized["quantity"] <= 0 or not self._profit_covers_costs(price, take_profit, sized["quantity"]):
                continue
            self._publish_entry_signal(
                symbol, direction, price, sized["quantity"], stop_loss, take_profit, setup["confidence"],
                meta={"atr": setup["atr"], "reason": f"breakout_atr={setup['breakout_atr']:.2f}"})
            # 同轮循环内重新计数：live 发布失败不留本地仓位，不得多开超过通道并发上限
            open_count = sum(1 for p in self._position_state.values() if p.get("status") == "open")
            if open_count >= self._max_concurrent_positions:
                break

    async def _manage_positions(self):
        for symbol, position in list(self._position_state.items()):
            if position.get("status") != "open":
                continue
            price = await self._get_current_price(symbol)
            if price <= 0:
                continue
            direction = position.get("direction")
            quantity = self._safe_float(position.get("current_quantity"), 0.0)
            reason = scalp_exit_reason(
                position, price, datetime.now(), self._max_hold_minutes,
                self._stagnation_minutes, self._stagnation_r)
            if reason:
                self._publish_exit_signal(symbol, direction, price, quantity, reason=reason)
                continue
            atr_period = int(self._setup_cfg.get("atr_period", 14))
            rows = _closed_rows(await self._fetch_klines(symbol, limit=atr_period + 25))
            atr = _atr_from_rows(rows, atr_period)
            if atr <= 0:
                continue
            position.update(update_scalp_protection(
                position, price, atr, self._breakeven_trigger_r,
                self._trail_atr_mult, self._round_trip_cost_rate))

    async def _sync_positions_with_exchange(self):
        # shadow 是独立虚拟仓位，不得因交易所没有该仓位而被同步清除（同 atr_trend_runner 口径）。
        if self._mode != "shadow":
            await super()._sync_positions_with_exchange()

    def _publish_entry_signal(self, symbol: str, direction: str, price: float, quantity: float,
                              stop_loss, take_profit, confidence: float, meta: Optional[Dict[str, Any]] = None):
        extra = {
            "initial_risk": abs(price - float(stop_loss or price)),
            "highest_price": price,
            "lowest_price": price,
            "stop_kind": "initial",
            "atr": _num((meta or {}).get("atr"), 0.0),
        }
        if self._mode == "shadow":
            self._position_state[symbol] = {
                "direction": direction, "entry_price": price, "current_quantity": quantity,
                "stop_loss": stop_loss, "take_profit": take_profit, "status": "open",
                "entry_time": datetime.now(), "mode": "shadow", **extra,
            }
            self._last_signal_time[symbol] = datetime.now()
            self._record_shadow_event({
                "type": "entry", "symbol": symbol, "direction": direction, "price": price,
                "quantity": quantity, "leverage": self._get_leverage(symbol),
                "stop_loss": stop_loss, "take_profit": take_profit, "confidence": confidence,
                "reason": (meta or {}).get("reason", ""),
            })
            logger.info(f"[{self._strategy_name}][SHADOW] entry {direction} {symbol} @ {price:.6f} "
                        f"qty={quantity} lev={self._get_leverage(symbol)}x SL={stop_loss} TP={take_profit} "
                        f"conf={confidence:.2f}")
            return None
        result = super()._publish_entry_signal(symbol, direction, price, quantity, stop_loss, take_profit, confidence)
        position = self._position_state.get(symbol)
        if position and position.get("status") == "open":
            position.update(extra)
        return result

    def _publish_exit_signal(self, symbol: str, direction: str, price: float,
                             quantity: float, reason: str = "exit"):
        if self._mode != "shadow":
            return super()._publish_exit_signal(symbol, direction, price, quantity, reason)
        position = self._position_state.get(symbol) or {}
        entry = self._safe_float(position.get("entry_price"), 0.0)
        gross = ((price - entry) if direction == "long" else (entry - price)) * quantity
        fees = price * quantity * self._round_trip_cost_rate
        self._record_shadow_event({
            "type": "exit", "symbol": symbol, "direction": direction, "price": price,
            "quantity": quantity, "entry_price": entry, "gross": gross, "fees": fees,
            "pnl_net": gross - fees, "reason": reason, "hold_minutes": round(self._hold_minutes(position), 2),
        })
        self._position_state.pop(symbol, None)
        self._last_signal_time[symbol] = datetime.now()
        self._last_exit_time[symbol] = time.time()
        logger.info(f"[{self._strategy_name}][SHADOW] exit {direction} {symbol} @ {price:.6f} "
                    f"net={gross - fees:.4f} reason={reason}")
        return None

    def get_health(self) -> Dict[str, Any]:
        health = super().get_health()
        health.update({
            "mode": self._mode,
            "leverage_cap": self._leverage_cap,
            "max_hold_minutes": self._max_hold_minutes,
            "margin_pct": self._margin_pct,
            "risk_pct": self._risk_pct,
            "shadow_events": len(self._shadow_events),
        })
        return health

    def collect_persistent_state(self) -> Dict[str, Any]:
        state = super().collect_persistent_state()
        state["_shadow_events"] = self._shadow_events[-200:]
        return state

    def restore_persistent_state(self, state: Dict[str, Any]):
        super().restore_persistent_state(state)
        self._shadow_events = list(state.get("_shadow_events") or [])[-200:]
