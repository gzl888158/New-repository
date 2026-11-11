"""ArbitrageStrategy mixin — 持仓管理/各类平仓条件/平仓执行。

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


class ArbitragePositionMixin:
    """持仓管理/各类平仓条件/平仓执行。"""

    async def _manage_positions(self):
        for symbol in list(self._positions.keys()):
            state = self._positions[symbol]
            if state["status"] != "open":
                continue

            arb_type = state.get("arbitrage_type", "funding")

            if arb_type == "correlation":
                await self._check_correlation_stop_loss(symbol)
                await self._check_max_hold_time(symbol)
                continue

            await self._check_funding_close(symbol)
            await self._check_basis_close(symbol)
            await self._update_earnings(symbol)
            await self._check_extreme_movement(symbol)
            await self._check_stop_loss_take_profit(symbol)
            await self._check_max_hold_time(symbol)

    async def _check_funding_close(self, symbol: str):
        state = self._positions[symbol]

        if state["arbitrage_type"] != "funding":
            return

        funding_data = await self.okx_client.get_funding_rate_async(symbol)
        if not funding_data:
            return

        current_rate = self._safe_float(funding_data.get("fundingRate"), 0.0)

        # 费率反转应急
        entry_rate = state.get("entry_rate", 0)
        if entry_rate * current_rate < 0:
            logger.warning(f"Funding rate direction reversed for {symbol}: "
                          f"entry_rate={entry_rate:.6f}, current_rate={current_rate:.6f}, closing immediately")
            await self._close_position(symbol, "rate_reversed")
            return

        if abs(current_rate) <= self._close_threshold:
            await self._close_position(symbol, "rate_normalized")
            return

        forecast_rate = self._rate_forecast_cache.get(symbol, current_rate)
        if abs(forecast_rate) <= self._close_threshold * 0.5:
            await self._close_position(symbol, "rate_forecast_normalized")

    async def _check_basis_close(self, symbol: str):
        state = self._positions[symbol]

        if state["arbitrage_type"] != "basis":
            return

        futures_ticker = await self.okx_client.get_ticker_async(symbol)
        spot_symbol = symbol.replace("-SWAP", "") if symbol.endswith("-SWAP") else symbol
        spot_ticker = await self.okx_client.get_ticker_async(spot_symbol)

        if not futures_ticker or not spot_ticker:
            return

        futures_price = self._safe_float(futures_ticker.get("last"), 0.0)
        spot_price = self._safe_float(spot_ticker.get("last"), 0.0)

        if spot_price <= 0:
            return

        current_basis = (futures_price - spot_price) / spot_price
        entry_basis = state.get("entry_basis", 0)

        if entry_basis > 0 and current_basis < self._basis_reversal_threshold:
            await self._close_position(symbol, "basis_converged")
        elif entry_basis < 0 and current_basis > -self._basis_reversal_threshold:
            await self._close_position(symbol, "basis_converged")

    async def _update_earnings(self, symbol: str):
        state = self._positions[symbol]
        hours_passed = (datetime.now() - state["entry_time"]).total_seconds() / 3600

        if state["arbitrage_type"] == "funding":
            funding_data = await self.okx_client.get_funding_rate_async(symbol)
            if funding_data:
                current_rate = self._safe_float(funding_data.get("fundingRate"), 0.0)
                next_funding_ms = funding_data.get("nextFundingTime")
                settled_periods = 0
                if next_funding_ms:
                    try:
                        int(next_funding_ms) / 1000.0
                        total_secs = (datetime.now().timestamp() - state["entry_time"].timestamp())
                        settled_periods = max(0, int(total_secs / (8 * 3600)))
                    except (ValueError, TypeError):
                        settled_periods = hours_passed / 8
                else:
                    settled_periods = hours_passed / 8

                position_value = state["quantity"] * state["entry_price"]
                earnings = abs(current_rate) * position_value * settled_periods
                state["actual_earnings"] = earnings
                self._total_fee_earned[symbol] = earnings

        elif state["arbitrage_type"] == "basis":
            futures_ticker = await self.okx_client.get_ticker_async(symbol)
            spot_symbol = symbol.replace("-SWAP", "") if symbol.endswith("-SWAP") else symbol
            spot_ticker = await self.okx_client.get_ticker_async(spot_symbol)

            if futures_ticker and spot_ticker:
                futures_price = self._safe_float(futures_ticker.get("last"), 0.0)
                spot_price = self._safe_float(spot_ticker.get("last"), 0.0)

                if spot_price > 0:
                    current_basis = (futures_price - spot_price) / spot_price
                    basis_change = abs(state.get("entry_basis", 0)) - abs(current_basis)
                    earnings = max(0, basis_change * state["quantity"] * state["entry_price"])
                    state["actual_earnings"] = earnings

    async def _check_extreme_movement(self, symbol: str):
        state = self._positions[symbol]
        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = self._safe_float(ticker.get("last"), 0.0)
        entry_price = self._safe_float(state.get("entry_price"), 0.0)
        if current_price <= 0 or entry_price <= 0:
            return
        movement = abs(current_price - entry_price) / entry_price

        if movement > 0.05:
            logger.warning(f"Extreme price movement detected for {symbol}: {movement:.2%}, force closing")
            self._send_alert("warning", f"Extreme movement {movement:.2%} for {symbol}, force closing",
                            {"metric": "extreme_movement", "value": movement})
            await self._close_position(symbol, "extreme_movement")

    async def _check_stop_loss_take_profit(self, symbol: str):
        state = self._positions[symbol]
        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = self._safe_float(ticker.get("last"), 0.0)
        entry_price = self._safe_float(state.get("entry_price"), 0.0)
        direction = state["direction"]
        arb_type = state.get("arbitrage_type", "funding")
        if current_price <= 0 or entry_price <= 0:
            return

        # basis类型的止损使用basis deviation
        if arb_type == "basis":
            spot_symbol = symbol.replace("-SWAP", "") if symbol.endswith("-SWAP") else symbol
            spot_ticker = await self.okx_client.get_ticker_async(spot_symbol)
            if not spot_ticker:
                return
            spot_price = float(spot_ticker["last"])
            if spot_price <= 0:
                return

            current_basis = (current_price - spot_price) / spot_price
            entry_basis = state.get("entry_basis", 0)
            basis_std = state.get("basis_std", 0)

            basis_deviation = abs(current_basis - entry_basis)
            if basis_std > 0 and basis_deviation > 2 * basis_std:
                logger.warning(f"Basis arb stop loss: {symbol}, basis_deviation={basis_deviation:.4%} > "
                              f"2*basis_std={2*basis_std:.4%}")
                await self._close_position(symbol, "basis_stop_loss")
                return
            return

        # ATR动态止损 (优先于固定百分比)
        stop_loss_price = state.get("stop_loss")
        take_profit_price = state.get("take_profit")

        if stop_loss_price and take_profit_price:
            if direction == "long":
                if current_price <= stop_loss_price:
                    logger.warning(f"ATR stop loss: {symbol}, current={current_price:.4f}, sl={stop_loss_price:.4f}")
                    await self._close_position(symbol, "atr_stop_loss")
                    return
                if current_price >= take_profit_price:
                    logger.info(f"ATR take profit: {symbol}, current={current_price:.4f}, tp={take_profit_price:.4f}")
                    await self._close_position(symbol, "atr_take_profit")
                    return
            else:
                if current_price >= stop_loss_price:
                    logger.warning(f"ATR stop loss: {symbol}, current={current_price:.4f}, sl={stop_loss_price:.4f}")
                    await self._close_position(symbol, "atr_stop_loss")
                    return
                if current_price <= take_profit_price:
                    logger.info(f"ATR take profit: {symbol}, current={current_price:.4f}, tp={take_profit_price:.4f}")
                    await self._close_position(symbol, "atr_take_profit")
                    return

        # 固定百分比止损 (兜底)
        price_pnl = (current_price - entry_price) / entry_price if direction == "long" else (
                    entry_price - current_price) / entry_price
        total_pnl_pct = price_pnl + state.get("actual_earnings", 0) / (
                    entry_price * state["quantity"]) if state["quantity"] > 0 else price_pnl

        if total_pnl_pct <= -self._stop_loss_pct:
            logger.warning(f"Arbitrage stop loss: {symbol}, pnl={total_pnl_pct:.4%}")
            await self._close_position(symbol, "stop_loss")
            return

        if total_pnl_pct >= self._take_profit_pct:
            logger.info(f"Arbitrage take profit: {symbol}, pnl={total_pnl_pct:.4%}")
            await self._close_position(symbol, "take_profit")

    async def _check_correlation_stop_loss(self, pair_key: str):
        """相关性套利止损检查：z-score回归到0附近或进一步扩大"""
        state = self._positions[pair_key]
        sym_a, sym_b = pair_key.split(":")

        ticker_a = await self.okx_client.get_ticker_async(sym_a)
        ticker_b = await self.okx_client.get_ticker_async(sym_b)

        if not ticker_a or not ticker_b:
            return

        price_a = self._safe_float(ticker_a.get("last"), 0.0)
        price_b = self._safe_float(ticker_b.get("last"), 0.0)

        if price_a <= 0 or price_b <= 0:
            return

        current_ratio = price_a / price_b
        avg_ratio = state.get("avg_ratio", current_ratio)
        entry_z = state.get("z_score", 0)

        # 计算当前z-score
        history = self._correlation_history.get(pair_key, [])
        if len(history) >= 24:
            std_ratio = np.std(history)
            if std_ratio > 0:
                current_z = (current_ratio - avg_ratio) / std_ratio

                # 止盈：z-score回归到0附近
                if abs(current_z) < 0.5:
                    await self._close_position(pair_key, "correlation_converged")
                    return

                # 止损：z-score继续扩大（方向错误）
                if abs(current_z) > abs(entry_z) * 1.5:
                    logger.warning(f"Correlation z-score expanded: {pair_key}, entry_z={entry_z:.2f}, current_z={current_z:.2f}")
                    await self._close_position(pair_key, "correlation_expanded")
                    return

    async def _check_max_hold_time(self, symbol: str):
        state = self._positions[symbol]
        hours_passed = (datetime.now() - state["entry_time"]).total_seconds() / 3600

        if hours_passed >= self._max_hold_hours:
            logger.info(f"Arbitrage max hold time reached: {symbol}, {hours_passed:.1f}h")
            await self._close_position(symbol, "max_hold_time")

    # ============================================================
    # 平仓
    # ============================================================

    async def _close_position(self, symbol: str, reason: str):
        state = self._positions[symbol]
        arb_type = state.get("arbitrage_type", "funding")

        if arb_type == "correlation":
            await self._close_correlation_position(symbol, reason)
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        price = self._safe_float(ticker.get("last"), 0.0)
        entry_price = self._safe_float(state.get("entry_price"), 0.0)
        direction = state["direction"]
        close_direction = "sell" if direction == "long" else "buy"

        if price <= 0 or entry_price <= 0:
            logger.warning(f"[arbitrage] 平仓失败: {symbol} 价格非法 price={price} entry={entry_price}")
            return

        pnl = (price - entry_price) / entry_price if direction == "long" else (
                    entry_price - price) / entry_price
        pnl_usdt = pnl * state["quantity"] * entry_price
        total_return = pnl_usdt + state["actual_earnings"]

        signal = Signal(
            symbol=symbol,
            strategy_name="arbitrage",
            signal_type=f"arbitrage_close_{reason}",
            direction=close_direction,
            price=price,
            quantity=state["quantity"],
            leverage=self._leverage,
            confidence=0.9,
            timestamp=datetime.now()
        )

        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
                "direction": signal.direction,
                "price": signal.price,
                "quantity": signal.quantity,
                "leverage": signal.leverage,
                "stop_loss": None,
                "take_profit": None,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat(),
                "reduce_only": True,
                "close_position": True
            }
        })

        await self._close_hedge_position(symbol)

        state["status"] = "closed"
        state["close_price"] = price
        state["close_time"] = datetime.now()
        state["pnl"] = pnl
        state["pnl_usdt"] = pnl_usdt
        state["total_return"] = total_return

        # 更新性能追踪
        self._update_performance(arb_type, total_return)

        # 企业级增强：出场埋点（本地统计 + MetricsPipeline）
        self._record_metric("arbitrage_position_closed_total", 1.0,
                            {"reason": reason, "symbol": symbol, "type": arb_type, "direction": direction})
        self._record_metric("arbitrage_position_pnl", total_return,
                            {"reason": reason, "symbol": symbol, "type": arb_type})

        # 记录交易历史
        self._trade_history.append({
            "symbol": symbol,
            "type": arb_type,
            "direction": direction,
            "entry_price": state["entry_price"],
            "close_price": price,
            "pnl_usdt": pnl_usdt,
            "total_return": total_return,
            "reason": reason,
            "time": datetime.now().isoformat(),
            "hold_hours": (datetime.now() - state["entry_time"]).total_seconds() / 3600,
        })

        logger.info(f"Arbitrage closed: {symbol}, type: {arb_type}, reason: {reason}, price: {price:.4f}, "
                    f"PnL: {pnl_usdt:.2f} USDT, earned: {state['actual_earnings']:.2f} USDT, total: {total_return:.2f} USDT")

        # 跟踪止损/异常关闭告警
        if reason in ("stop_loss", "atr_stop_loss", "extreme_movement", "rate_reversed"):
            self._send_alert("warning",
                f"Arbitrage {reason}: {symbol}, PnL={total_return:.2f} USDT",
                {"metric": f"arbitrage_{reason}", "value": 1})

    async def _close_hedge_position(self, symbol: str):
        if symbol in self._hedge_positions:
            hedge_info = self._hedge_positions[symbol]
            hedge_dir = hedge_info["direction"]
            # 对冲方向以 "buy"/"sell" 存储，统一归一后计算平仓反向
            close_direction = "sell" if hedge_dir in ("long", "buy") else "buy"

            self.redis_cache.publish_signal({
                "type": "signal",
                "data": {
                    "symbol": symbol,
                    "strategy_name": "arbitrage",
                    "signal_type": "close",
                    "direction": close_direction,
                    "price": hedge_info["price"],
                    "quantity": hedge_info["quantity"],
                    "leverage": self._leverage,
                    "stop_loss": None,
                    "take_profit": None,
                    "confidence": 0.9,
                    "timestamp": datetime.now().isoformat(),
                    "reduce_only": True,
                    "close_position": True
                }
            })

            del self._hedge_positions[symbol]
            logger.info(f"Hedge position closed for {symbol}: {close_direction} {hedge_info['quantity']:.4f}")

    async def _close_correlation_position(self, pair_key: str, reason: str):
        state = self._positions[pair_key]
        sym_a, sym_b = pair_key.split(":")

        ticker_a = await self.okx_client.get_ticker_async(sym_a)
        ticker_b = await self.okx_client.get_ticker_async(sym_b)

        if not ticker_a or not ticker_b:
            return

        price_a = self._safe_float(ticker_a.get("last"), 0.0)
        price_b = self._safe_float(ticker_b.get("last"), 0.0)

        direction_a, direction_b = state["direction"].split("/")
        close_dir_a = "sell" if direction_a == "long" else "buy"
        close_dir_b = "sell" if direction_b == "long" else "buy"

        # 平仓A
        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": sym_a,
                "strategy_name": "arbitrage",
                "signal_type": f"arbitrage_close_{reason}",
                "direction": close_dir_a,
                "price": price_a,
                "quantity": state["quantity_a"],
                "leverage": self._leverage,
                "stop_loss": None,
                "take_profit": None,
                "confidence": 0.9,
                "timestamp": datetime.now().isoformat(),
                "reduce_only": True,
                "close_position": True
            }
        })

        # 平仓B
        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": sym_b,
                "strategy_name": "arbitrage",
                "signal_type": f"arbitrage_close_{reason}",
                "direction": close_dir_b,
                "price": price_b,
                "quantity": state["quantity_b"],
                "leverage": self._leverage,
                "stop_loss": None,
                "take_profit": None,
                "confidence": 0.9,
                "timestamp": datetime.now().isoformat(),
                "reduce_only": True,
                "close_position": True
            }
        })

        entry_price_a = self._safe_float(state.get("entry_price_a"), 0.0)
        entry_price_b = self._safe_float(state.get("entry_price_b"), 0.0)
        if price_a <= 0 or price_b <= 0 or entry_price_a <= 0 or entry_price_b <= 0:
            logger.warning(f"[arbitrage] 相关性平仓失败: {pair_key} 价格非法")
            return

        pnl_a = (price_a - entry_price_a) / entry_price_a if direction_a == "long" else (
                    entry_price_a - price_a) / entry_price_a
        pnl_b = (price_b - entry_price_b) / entry_price_b if direction_b == "long" else (
                    entry_price_b - price_b) / entry_price_b
        pnl_usdt = pnl_a * state["quantity_a"] * entry_price_a + pnl_b * state["quantity_b"] * entry_price_b

        state["status"] = "closed"
        state["close_price_a"] = price_a
        state["close_price_b"] = price_b
        state["close_time"] = datetime.now()
        state["pnl"] = pnl_usdt

        self._update_performance("correlation", pnl_usdt)

        # 企业级增强：相关性套利出场埋点
        self._record_metric("arbitrage_position_closed_total", 1.0,
                            {"reason": reason, "symbol": pair_key, "type": "correlation",
                             "direction": state["direction"]})
        self._record_metric("arbitrage_position_pnl", pnl_usdt,
                            {"reason": reason, "symbol": pair_key, "type": "correlation"})

        self._trade_history.append({
            "symbol": pair_key,
            "type": "correlation",
            "direction": state["direction"],
            "entry_price_a": state["entry_price_a"],
            "entry_price_b": state["entry_price_b"],
            "close_price_a": price_a,
            "close_price_b": price_b,
            "pnl_usdt": pnl_usdt,
            "reason": reason,
            "time": datetime.now().isoformat(),
            "hold_hours": (datetime.now() - state["entry_time"]).total_seconds() / 3600,
        })

        logger.info(f"Correlation arbitrage closed: {pair_key}, reason: {reason}, PnL: {pnl_usdt:.2f} USDT")
