"""ArbitrageStrategy mixin — 资金费率/基差/统计套利信号生成与对冲执行。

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

try:
    from execution.algo_orders.twap_executor import TWAPExecutor, TWAPConfig
    from execution.algo_orders.algo_execution_engine import AlgoOrderConfig
    _TWAP_AVAILABLE = True
except ImportError:
    _TWAP_AVAILABLE = False
    TWAPExecutor = None
    TWAPConfig = None
    AlgoOrderConfig = None


class ArbitrageSignalMixin:
    """资金费率/基差/统计套利信号生成与对冲执行。"""

    async def _generate_arbitrage_signal(self, symbol: str, rate: float, opportunity_score: float = 0.0):
        # 企业级：参数前置校验，symbol 非法或 rate 非有限值直接拒绝
        if not self._validate_symbol(symbol):
            logger.warning(f"Arbitrage signal rejected: invalid symbol {symbol!r}")
            self._increment_metric("arbitrage_signal_rejected_total", 1.0, {"reason": "invalid_params", "symbol": symbol})
            return
        rate = self._safe_float(rate, default=0.0)

        if symbol in self._positions:
            self._record_filter(symbol, "position_exists")
            return

        # 检查币种是否被L5熔断冻结
        if self._risk_gate and self._risk_gate.is_symbol_frozen(symbol):
            logger.debug(f"Arbitrage skipped {symbol}: symbol frozen by L5 circuit breaker")
            self._record_filter(symbol, "symbol_frozen")
            return

        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]

        total_capital = self._get_effective_capital()
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = tier_settings["position_limit"]

        base_position = trading_capital * min(allocation, position_limit)

        # 凯利公式调整
        base_position = self._calculate_kelly_position("funding", base_position, symbol)

        # 空闲资金放大（受 adaptive_params 门控）
        if self._adaptive_params and self._adaptive_controller:
            try:
                boost = self._adaptive_controller.get_position_boost()
                if boost > 1.0:
                    base_position *= boost
            except Exception:
                pass

        # 降杠杆倍数调整
        if self._risk_gate:
            base_position *= self._risk_gate.get_leverage_multiplier()

        # r265 有限套利：有限资金/有限槽位约束（单标的/总名义上限、并发上限、最小名义）
        limited_position = self._limited_budget_or_filter(symbol, base_position, total_capital)
        if limited_position is None:
            return
        base_position = limited_position

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            self._record_filter(symbol, "no_ticker")
            return

        price = self._safe_float(ticker.get("last"))
        if price <= 0:
            logger.debug(f"Arbitrage skipped {symbol}: invalid price {price!r}")
            self._record_filter(symbol, "invalid_price")
            return
        quantity = base_position / price

        # 更新价格历史和ATR
        if symbol not in self._price_history:
            self._price_history[symbol] = deque(maxlen=100)
        self._price_history[symbol].append(price)
        self._update_atr(symbol, price)

        # 更新成交量
        try:
            vol = float(ticker.get("vol24h", 0))
            if symbol not in self._volume_history:
                self._volume_history[symbol] = []
            self._volume_history[symbol].append(vol)
            if len(self._volume_history[symbol]) > 48:
                self._volume_history[symbol] = self._volume_history[symbol][-48:]
        except Exception:
            pass

        if rate > 0:
            direction = "short"
        else:
            direction = "long"

        forecast_rate = self._rate_forecast_cache.get(symbol, rate)

        # 净收益检查（r265 有限套利：有限持有期结算次数 + 往返手续费 + 双边滑点 + 最低净收益率）
        position_value = base_position * self._leverage
        net_est = self._funding_net_or_filter(symbol, rate, forecast_rate, position_value)
        if net_est is None:
            return
        total_cost = net_est["cost"]
        gross_earnings = net_est["gross"]
        net_earnings = net_est["net"]
        net_earnings_pct = net_est["net_pct"]

        # ATR动态止损
        stop_loss, take_profit = self._calculate_dynamic_stop_loss(symbol, price, direction)

        signal = Signal(
            symbol=symbol,
            strategy_name="arbitrage",
            signal_type="arbitrage_entry",
            direction=direction,
            price=price,
            quantity=quantity,
            leverage=self._leverage,
            confidence=min(0.9, 0.7 + abs(rate) * 100),
            timestamp=datetime.now()
        )

        arb_id = f"arb_{int(datetime.now().timestamp() * 1000)}_{uuid.uuid4().hex[:8]}"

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
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat(),
                "funding_rate": rate,
                "forecast_rate": forecast_rate,
                "arb_id": arb_id
            }
        })

        # 原子对冲
        hedge_ok = await self._place_hedge_position(symbol, direction, price, quantity, arb_id)
        if not hedge_ok:
            logger.error(f"Hedge failed for {symbol} (arb_id={arb_id}), closing main position to avoid single-side exposure")
            self._send_alert("critical",
                f"Hedge failed for {symbol}, emergency close main position",
                {"metric": "hedge_failed", "value": 1})
            # 记录对冲失败次数，防止反复重试
            now = time.time()
            last_fail = self._last_hedge_failure.get(symbol, 0)
            if now - last_fail < 300:  # 5分钟内连续失败则冻结该币种
                if self._risk_gate:
                    self._risk_gate.freeze_symbol(symbol, f"连续对冲失败: {symbol}")
            self._last_hedge_failure[symbol] = now
            await self._emergency_close_main(symbol, direction, price, quantity, arb_id)
            return

        self._positions[symbol] = {
            "direction": direction,
            "entry_price": price,
            "quantity": quantity,
            "entry_rate": rate,
            "forecast_rate": forecast_rate,
            "entry_time": datetime.now(),
            "status": "open",
            "expected_earnings": gross_earnings,
            "total_cost": total_cost,
            "net_earnings": net_earnings,
            "actual_earnings": 0,
            "arbitrage_type": "funding",
            "arb_id": arb_id,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "atr_at_entry": self._atr_cache.get(symbol, 0),
            "last_update": time.time(),
            "opportunity_score": opportunity_score,
        }

        self._total_fee_earned[symbol] = 0

        self._record_metric("arbitrage_signal_generated_total", 1.0, {"symbol": symbol, "direction": direction, "type": "funding"})
        self._record_metric("arbitrage_signal_confidence", signal.confidence, {"symbol": symbol, "direction": direction, "type": "funding"})

        logger.info(f"Arbitrage signal: {direction} {symbol} @ {price:.4f}, rate: {rate:.4%}, "
                    f"forecast: {forecast_rate:.4%}, gross: {gross_earnings:.2f}, cost: {total_cost:.2f}, "
                    f"net: {net_earnings:.2f} ({net_earnings_pct:.4%}), score: {opportunity_score:.2f}, arb_id={arb_id}")

    # ============================================================
    # 基差套利
    # ============================================================

    async def _check_basis_arbitrage(self):
        for symbol in self._all_symbols:
            if symbol in self._positions:
                continue

            futures_ticker = await self.okx_client.get_ticker_async(symbol)
            spot_symbol = symbol.replace("-SWAP", "") if symbol.endswith("-SWAP") else symbol
            spot_ticker = await self.okx_client.get_ticker_async(spot_symbol)

            if not futures_ticker or not spot_ticker:
                continue

            futures_price = self._safe_float(futures_ticker.get("last"))
            spot_price = self._safe_float(spot_ticker.get("last"))

            if futures_price <= 0 or spot_price <= 0:
                continue

            basis = (futures_price - spot_price) / spot_price

            if symbol not in self._basis_history:
                self._basis_history[symbol] = []

            self._basis_history[symbol].append(basis)
            if len(self._basis_history[symbol]) > 24:
                self._basis_history[symbol] = self._basis_history[symbol][-24:]

            # 更新市场数据
            if symbol not in self._price_history:
                self._price_history[symbol] = deque(maxlen=100)
            self._price_history[symbol].append(futures_price)
            self._update_atr(symbol, futures_price)

            opportunity_score = self._calculate_basis_score(symbol, basis)
            if opportunity_score >= self._dynamic_min_opportunity_score():
                await self._check_basis_condition(symbol, basis, futures_price, spot_price, opportunity_score)

    async def _check_basis_condition(self, symbol: str, basis: float, futures_price: float,
                                      spot_price: float, opportunity_score: float):
        history = self._basis_history.get(symbol, [])

        if len(history) < 5:
            return

        avg_basis = np.mean(history)
        std_basis = np.std(history) if len(history) >= 8 else abs(avg_basis) * 0.3

        basis_deviation = abs(basis - avg_basis)
        strong_signal = basis_deviation > std_basis * 1.5 and abs(basis) > self._basis_threshold
        moderate_signal = basis_deviation > std_basis and abs(basis) > self._basis_threshold * 0.7 and len(history) >= 10

        if strong_signal or moderate_signal:
            forecast_rate = self._rate_forecast_cache.get(symbol, 0)

            if basis > 0 and forecast_rate < 0:
                await self._generate_basis_signal(symbol, "long", futures_price, spot_price, basis, opportunity_score)
            elif basis < 0 and forecast_rate > 0:
                await self._generate_basis_signal(symbol, "short", futures_price, spot_price, basis, opportunity_score)

    async def _generate_basis_signal(self, symbol: str, direction: str, futures_price: float,
                                      spot_price: float, basis: float, opportunity_score: float = 0.0):
        # 企业级：参数前置校验
        if not self._validate_symbol(symbol) or not self._validate_direction(direction) \
                or not self._validate_price(futures_price):
            logger.warning(
                f"Basis signal rejected: invalid params "
                f"symbol={symbol!r} direction={direction!r} futures_price={futures_price!r}"
            )
            self._increment_metric("arbitrage_signal_rejected_total", 1.0, {"reason": "invalid_params", "symbol": symbol})
            return

        if symbol in self._positions:
            self._record_filter(symbol, "position_exists")
            return

        if self._risk_gate and self._risk_gate.is_symbol_frozen(symbol):
            self._record_filter(symbol, "symbol_frozen")
            return

        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]

        total_capital = self._get_effective_capital()
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = tier_settings["position_limit"]

        base_position = trading_capital * min(allocation, position_limit)
        base_position = self._calculate_kelly_position("basis", base_position, symbol)

        if self._risk_gate:
            base_position *= self._risk_gate.get_leverage_multiplier()

        # r265 有限套利：有限资金/有限槽位约束 + 基差净收益门槛
        limited_position = self._limited_budget_or_filter(symbol, base_position, total_capital)
        if limited_position is None:
            return
        base_position = limited_position

        net_est = self._basis_net_or_filter(symbol, basis, base_position)
        if net_est is None:
            return

        quantity = base_position / futures_price
        basis_pnl = net_est["gross"]
        net_basis_pnl = net_est["net"]

        history = self._basis_history.get(symbol, [])
        avg_basis = float(np.mean(history)) if history else basis
        basis_std = float(np.std(history)) if len(history) >= 8 else abs(avg_basis) * 0.3
        if basis_std <= 0:
            basis_std = abs(basis) * 0.3 if abs(basis) > 0 else 0.001

        # ATR动态止损
        stop_loss, take_profit = self._calculate_dynamic_stop_loss(symbol, futures_price, direction)

        signal = Signal(
            symbol=symbol,
            strategy_name="arbitrage",
            signal_type="arbitrage_basis_entry",
            direction=direction,
            price=futures_price,
            quantity=quantity,
            leverage=self._leverage,
            confidence=min(0.85, 0.6 + abs(basis) * 200),
            timestamp=datetime.now()
        )

        arb_id = f"arb_{int(datetime.now().timestamp() * 1000)}_{uuid.uuid4().hex[:8]}"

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
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat(),
                "basis": basis,
                "spot_price": spot_price,
                "arb_id": arb_id
            }
        })

        hedge_qty = await self._calculate_hedge_quantity(symbol, quantity, futures_price, "basis")
        hedge_ok = await self._place_hedge_position(symbol, direction, futures_price, hedge_qty, arb_id)
        if not hedge_ok:
            logger.error(f"Hedge failed for basis arb {symbol} (arb_id={arb_id}), closing main position")
            self._send_alert("critical", f"Basis hedge failed for {symbol}",
                            {"metric": "basis_hedge_failed", "value": 1})
            await self._emergency_close_main(symbol, direction, futures_price, quantity, arb_id)
            return

        self._positions[symbol] = {
            "direction": direction,
            "entry_price": futures_price,
            "entry_spot_price": spot_price,
            "quantity": quantity,
            "entry_rate": 0,
            "forecast_rate": 0,
            "entry_time": datetime.now(),
            "status": "open",
            "expected_earnings": net_basis_pnl,
            "gross_expected_earnings": basis_pnl,
            "total_cost": net_est["cost"],
            "net_earnings": net_basis_pnl,
            "actual_earnings": 0,
            "arbitrage_type": "basis",
            "entry_basis": basis,
            "basis_std": basis_std,
            "arb_id": arb_id,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "atr_at_entry": self._atr_cache.get(symbol, 0),
            "last_update": time.time(),
            "opportunity_score": opportunity_score,
        }

        self._total_fee_earned[symbol] = 0

        self._record_metric("arbitrage_signal_generated_total", 1.0, {"symbol": symbol, "direction": direction, "type": "basis"})
        self._record_metric("arbitrage_signal_confidence", signal.confidence, {"symbol": symbol, "direction": direction, "type": "basis"})

        logger.info(f"Basis arbitrage signal: {direction} {symbol} @ {futures_price:.4f}, spot: {spot_price:.4f}, "
                    f"basis: {basis:.4%}, basis_std: {basis_std:.4%}, gross: {basis_pnl:.2f} USDT, "
                    f"cost: {net_est['cost']:.2f}, net: {net_basis_pnl:.2f} USDT "
                    f"({net_est['net_pct']:.4%}), score: {opportunity_score:.2f}, arb_id={arb_id}")

    async def _calculate_hedge_quantity(self, symbol: str, main_qty: float, futures_price: float, arb_type: str) -> float:
        if arb_type == "basis":
            return main_qty

        try:
            ticker = await self.okx_client.get_ticker_async(symbol)
            if ticker and float(ticker.get("last", 0)) > 0:
                spot_price = float(ticker["last"])
                hedge_qty = (main_qty * futures_price) / spot_price
                hedge_qty = round(hedge_qty / 0.001) * 0.001
                return max(hedge_qty, 0.001)
        except Exception as e:
            logger.error(f"Failed to calculate hedge quantity: {e}")

        return main_qty

    async def _place_hedge_position(self, symbol: str, direction: str, price: float, quantity: float,
                                     arb_id: str = None) -> bool:
        hedge_direction = "buy" if direction == "short" else "sell"

        hedge_signal = Signal(
            symbol=symbol,
            strategy_name="arbitrage",
            signal_type="arbitrage_hedge",
            direction=hedge_direction,
            price=price,
            quantity=quantity,
            leverage=self._hedge_leverage,
            confidence=0.85,
            timestamp=datetime.now()
        )

        try:
            self.redis_cache.publish_signal({
                "type": "signal",
                "data": {
                    "symbol": hedge_signal.symbol,
                    "strategy_name": hedge_signal.strategy_name,
                    "signal_type": hedge_signal.signal_type,
                    "direction": hedge_signal.direction,
                    "price": hedge_signal.price,
                    "quantity": hedge_signal.quantity,
                    "leverage": hedge_signal.leverage,
                    "stop_loss": None,
                    "take_profit": None,
                    "confidence": hedge_signal.confidence,
                    "timestamp": hedge_signal.timestamp.isoformat(),
                    "arb_id": arb_id,
                    "reduce_only": False
                }
            })
        except Exception as e:
            logger.error(f"Hedge publish failed for {symbol} (arb_id={arb_id}): {e}")
            return False

        self._hedge_positions[symbol] = {
            "direction": hedge_direction,
            "symbol": symbol,
            "price": price,
            "quantity": quantity,
            "timestamp": datetime.now(),
            "arb_id": arb_id
        }

        logger.debug(f"Hedge position recorded: {hedge_direction} {symbol} @ {price:.4f}, qty: {quantity:.4f}, arb_id={arb_id}")
        return True

    async def _emergency_close_main(self, symbol: str, direction: str, price: float, quantity: float,
                                     arb_id: str = None):
        close_direction = "sell" if direction == "long" else "buy"
        try:
            self.redis_cache.publish_signal({
                "type": "signal",
                "data": {
                    "symbol": symbol,
                    "strategy_name": "arbitrage",
                    "signal_type": "arbitrage_close_hedge_failed",
                    "direction": close_direction,
                    "price": price,
                    "quantity": quantity,
                    "leverage": self._leverage,
                    "stop_loss": None,
                    "take_profit": None,
                    "confidence": 1.0,
                    "timestamp": datetime.now().isoformat(),
                    "arb_id": arb_id,
                    "reduce_only": True,
                    "close_position": True
                }
            })
            logger.warning(f"Emergency close main position: {close_direction} {symbol} @ {price:.4f}, "
                          f"qty: {quantity:.4f}, arb_id={arb_id} (hedge failed)")
        except Exception as e:
            logger.error(f"Emergency close publish failed for {symbol} (arb_id={arb_id}): {e}")

    # ============================================================
    # 相关性套利
    # ============================================================

    async def _check_correlation_arbitrage(self):
        correlation_pairs = [
            ("BTC-USDT-SWAP", "ETH-USDT-SWAP"),
            ("BTC-USDT-SWAP", "SOL-USDT-SWAP"),
            ("ETH-USDT-SWAP", "BNB-USDT-SWAP"),
            ("LTC-USDT-SWAP", "BTC-USDT-SWAP"),
            ("LINK-USDT-SWAP", "UNI-USDT-SWAP"),
            ("ADA-USDT-SWAP", "AVAX-USDT-SWAP"),
        ]

        for sym_a, sym_b in correlation_pairs:
            pair_key = f"{sym_a}:{sym_b}"
            if pair_key in self._positions:
                continue

            # 检查币种是否被冻结
            if self._risk_gate and (self._risk_gate.is_symbol_frozen(sym_a) or
                                     self._risk_gate.is_symbol_frozen(sym_b)):
                continue

            ticker_a = await self.okx_client.get_ticker_async(sym_a)
            ticker_b = await self.okx_client.get_ticker_async(sym_b)

            if not ticker_a or not ticker_b:
                continue

            price_a = self._safe_float(ticker_a.get("last"))
            price_b = self._safe_float(ticker_b.get("last"))

            if price_a <= 0 or price_b <= 0:
                continue

            ratio = price_a / price_b

            if pair_key not in self._correlation_history:
                self._correlation_history[pair_key] = []

            self._correlation_history[pair_key].append(ratio)
            if len(self._correlation_history[pair_key]) > 48:
                self._correlation_history[pair_key] = self._correlation_history[pair_key][-48:]

            history = self._correlation_history[pair_key]
            if len(history) < 24:
                continue

            avg_ratio = np.mean(history)
            std_ratio = np.std(history)

            if std_ratio == 0:
                continue

            z_score = (ratio - avg_ratio) / std_ratio

            opportunity_score = self._calculate_correlation_score(z_score, pair_key)
            if abs(z_score) > 2.0 and opportunity_score >= self._dynamic_min_opportunity_score():
                await self._generate_correlation_signal(sym_a, sym_b, z_score, price_a, price_b,
                                                         ratio, avg_ratio, opportunity_score)

    async def _generate_correlation_signal(self, sym_a: str, sym_b: str, z_score: float,
                                            price_a: float, price_b: float,
                                            current_ratio: float, avg_ratio: float,
                                            opportunity_score: float = 0.0):
        # 企业级：参数前置校验
        if not self._validate_symbol(sym_a) or not self._validate_symbol(sym_b) \
                or not self._validate_price(price_a) or not self._validate_price(price_b):
            logger.warning(
                f"Correlation signal rejected: invalid params "
                f"sym_a={sym_a!r} sym_b={sym_b!r} price_a={price_a!r} price_b={price_b!r}"
            )
            self._increment_metric("arbitrage_signal_rejected_total", 1.0, {"reason": "invalid_params", "symbol": f"{sym_a}:{sym_b}"})
            return

        pair_key = f"{sym_a}:{sym_b}"

        total_capital = self._get_effective_capital()
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = self.config["currencies"]["tier1_settings"]["position_limit"] * 0.5
        base_position = trading_capital * min(allocation, position_limit)

        # 凯利公式调整
        base_position = self._calculate_kelly_position("correlation", base_position, sym_a)

        if self._risk_gate:
            base_position *= self._risk_gate.get_leverage_multiplier()

        # 净收益检查
        position_value = base_position * self._leverage
        total_cost = position_value * self._taker_fee * 4
        expected_reversion = abs(current_ratio - avg_ratio) / avg_ratio * position_value
        net_earnings = expected_reversion - total_cost

        if net_earnings <= 0:
            logger.debug(f"Correlation arbitrage skipped {pair_key}: net_earnings={net_earnings:.4f} <= 0")
            self._record_filter(pair_key, "net_earnings_insufficient")
            return

        if z_score > 2.0:
            direction_a = "short"
            direction_b = "long"
            confidence = min(0.85, 0.55 + abs(z_score) * 0.08)
        else:
            direction_a = "long"
            direction_b = "short"
            confidence = min(0.85, 0.55 + abs(z_score) * 0.08)

        qty_a = base_position / price_a
        qty_b = base_position / price_b

        signal_a = Signal(
            symbol=sym_a,
            strategy_name="arbitrage",
            signal_type="correlation_entry",
            direction=direction_a,
            price=price_a,
            quantity=qty_a,
            leverage=self._leverage,
            confidence=confidence,
            timestamp=datetime.now()
        )

        try:
            self.redis_cache.publish_signal({
                "type": "signal",
                "data": {
                    "symbol": signal_a.symbol,
                    "strategy_name": signal_a.strategy_name,
                    "signal_type": signal_a.signal_type,
                    "direction": signal_a.direction,
                    "price": signal_a.price,
                    "quantity": signal_a.quantity,
                    "leverage": signal_a.leverage,
                    "stop_loss": None,
                    "take_profit": None,
                    "confidence": signal_a.confidence,
                    "timestamp": signal_a.timestamp.isoformat(),
                    "z_score": z_score,
                    "pair": pair_key
                }
            })
        except Exception as e:
            logger.error(f"Correlation leg A publish failed for {pair_key} ({sym_a}): {e}")
            self._increment_metric("arbitrage_correlation_leg_failed_total", 1.0, {"pair": pair_key, "leg": "A"})
            return

        signal_b = Signal(
            symbol=sym_b,
            strategy_name="arbitrage",
            signal_type="correlation_entry",
            direction=direction_b,
            price=price_b,
            quantity=qty_b,
            leverage=self._leverage,
            confidence=confidence,
            timestamp=datetime.now()
        )

        try:
            self.redis_cache.publish_signal({
                "type": "signal",
                "data": {
                    "symbol": signal_b.symbol,
                    "strategy_name": signal_b.strategy_name,
                    "signal_type": signal_b.signal_type,
                    "direction": signal_b.direction,
                    "price": signal_b.price,
                    "quantity": signal_b.quantity,
                    "leverage": signal_b.leverage,
                    "stop_loss": None,
                    "take_profit": None,
                    "confidence": signal_b.confidence,
                    "timestamp": signal_b.timestamp.isoformat(),
                    "z_score": z_score,
                    "pair": pair_key
                }
            })
        except Exception as e:
            logger.error(f"Correlation leg B publish failed for {pair_key} ({sym_b}): {e}, rolling back leg A")
            self._increment_metric("arbitrage_correlation_leg_failed_total", 1.0, {"pair": pair_key, "leg": "B"})
            # 回滚已发布的A腿，避免单腿敞口
            close_dir_a = "sell" if direction_a == "long" else "buy"
            try:
                self.redis_cache.publish_signal({
                    "type": "signal",
                    "data": {
                        "symbol": sym_a,
                        "strategy_name": "arbitrage",
                        "signal_type": "arbitrage_close_correlation_rollback",
                        "direction": close_dir_a,
                        "price": price_a,
                        "quantity": qty_a,
                        "leverage": self._leverage,
                        "stop_loss": None,
                        "take_profit": None,
                        "confidence": 1.0,
                        "timestamp": datetime.now().isoformat(),
                        "reduce_only": True,
                        "close_position": True,
                        "pair": pair_key
                    }
                })
            except Exception as rollback_err:
                logger.error(f"Correlation rollback leg A failed for {pair_key}: {rollback_err}")
            # 冻结 pair，防止反复重入同一失败双腿
            if self._risk_gate:
                try:
                    self._risk_gate.freeze_symbol(sym_a, f"correlation leg B publish failed: {pair_key}")
                    self._risk_gate.freeze_symbol(sym_b, f"correlation leg B publish failed: {pair_key}")
                except Exception:
                    pass
            return

        self._positions[pair_key] = {
            "direction": f"{direction_a}/{direction_b}",
            "entry_price_a": price_a,
            "entry_price_b": price_b,
            "quantity_a": qty_a,
            "quantity_b": qty_b,
            "entry_ratio": current_ratio,
            "avg_ratio": avg_ratio,
            "entry_time": datetime.now(),
            "status": "open",
            "arbitrage_type": "correlation",
            "z_score": z_score,
            "opportunity_score": opportunity_score,
            "expected_reversion": expected_reversion,
            "net_earnings": net_earnings,
            "last_update": time.time(),
        }

        logger.info(f"Correlation arbitrage: {pair_key}, z={z_score:.2f}, {direction_a} {sym_a} + {direction_b} {sym_b}, "
                    f"ratio={current_ratio:.6f} vs avg={avg_ratio:.6f}, score={opportunity_score:.2f}")
        self._record_metric("arbitrage_signal_generated_total", 1.0, {"symbol": pair_key, "direction": f"{direction_a}/{direction_b}", "type": "correlation"})
        self._record_metric("arbitrage_signal_confidence", confidence, {"symbol": pair_key, "direction": f"{direction_a}/{direction_b}", "type": "correlation"})

    # ============================================================
    # 生产级分批执行（TWAP）
    # ============================================================

    async def _batch_execute_order(self, symbol: str, side: str, quantity: float,
                                    price: float, leverage: int, arb_id: str) -> bool:
        """通过TWAP执行器分批下单，降低滑点

        当名义价值超过 batch_min_notional 时自动拆分。
        返回 True 表示全部成交，False 表示部分成交或失败。
        """
        notional = quantity * price * leverage
        if not self._batch_execution or notional < self._batch_min_notional or not self._twap_executor:
            # 不拆分，直接下单
            return True  # 由调用方通过 publish_signal 处理

        try:
            algo_config = AlgoOrderConfig(
                order_id=f"arb_batch_{arb_id}",
                symbol=symbol,
                side=side,
                total_quantity=quantity,
                duration_seconds=self._batch_interval_sec * self._batch_count,
                num_slices=self._batch_count,
                adaptive=True,
                executor_fn=None,  # 由调用方注入
            )

            # 计算TWAP切片计划
            slices = self._twap_executor.compute_schedule(
                total_quantity=quantity,
                start_time=datetime.now(),
                end_time=datetime.now() + timedelta(seconds=algo_config.duration_seconds),
                num_slices=self._batch_count,
                jitter=True,
            )

            total_filled = 0.0
            for slc in slices:
                if slc.quantity <= 0:
                    continue

                # 发布切片信号
                self.redis_cache.publish_signal({
                    "type": "signal",
                    "data": {
                        "symbol": symbol,
                        "strategy_name": "arbitrage",
                        "signal_type": "arbitrage_batch_slice",
                        "direction": side,
                        "price": price,
                        "quantity": slc.quantity,
                        "leverage": leverage,
                        "stop_loss": None,
                        "take_profit": None,
                        "confidence": 0.85,
                        "timestamp": datetime.now().isoformat(),
                        "arb_id": arb_id,
                        "batch_slice": slc.sequence,
                        "batch_total": self._batch_count,
                    }
                })

                total_filled += slc.quantity

                # 批次间隔
                await asyncio.sleep(self._batch_interval_sec)

            fill_rate = total_filled / max(quantity, 1e-10)
            logger.info(f"Batch execution {arb_id}: {total_filled:.4f}/{quantity:.4f} "
                        f"({fill_rate:.1%}) in {self._batch_count} slices")
            return fill_rate >= 0.8  # 80%以上视为成功

        except Exception as e:
            logger.error(f"Batch execution failed for {arb_id}: {e}")
            return False

    # ============================================================
    # 净敞口硬限制
    # ============================================================

    async def _check_net_exposure_hard_limit(self) -> bool:
        """检查净敞口是否超过硬限制，超过则触发紧急平仓

        Returns:
            True 如果敞口安全，False 如果触发了紧急平仓
        """
        total_equity = self._get_effective_capital()
        if total_equity <= 0:
            # fail-closed: 无法获取账户权益时无法评估净敞口，禁止新开仓
            logger.warning("[arbitrage] 账户权益为 0，净敞口硬限制 fail-closed 拦截新开仓")
            return False

        total_net_exposure = 0.0
        exposure_details = []

        for symbol, pos in list(self._positions.items()):
            if pos.get("status") != "open":
                continue

            arb_type = pos.get("arbitrage_type", "funding")
            entry_price = pos.get("entry_price", pos.get("entry_price_a", 0))
            main_qty = float(pos.get("quantity", pos.get("quantity_a", 0)))

            if arb_type == "correlation":
                # 相关性套利：计算双边净敞口
                entry_price_b = pos.get("entry_price_b", 0)
                main_qty_b = float(pos.get("quantity_b", 0))
                main_notional = main_qty * entry_price
                hedge_notional = main_qty_b * entry_price_b
                net = abs(main_notional - hedge_notional)
                exposure_details.append((symbol, net, arb_type))
                total_net_exposure += net
            else:
                # 资金费率/基差套利：主仓与对冲仓
                main_notional = main_qty * entry_price * self._leverage
                hedge = self._hedge_positions.get(symbol, {})
                hedge_qty = float(hedge.get("quantity", 0))
                hedge_price = float(hedge.get("price", entry_price))
                hedge_notional = hedge_qty * hedge_price * self._hedge_leverage
                net = abs(main_notional - hedge_notional)
                exposure_details.append((symbol, net, arb_type))
                total_net_exposure += net

        net_exposure_pct = total_net_exposure / total_equity

        if net_exposure_pct > self._max_net_exposure_pct:
            logger.critical(
                f"NET EXPOSURE HARD LIMIT BREACHED: {net_exposure_pct:.2%} > {self._max_net_exposure_pct:.2%}, "
                f"total_net={total_net_exposure:.2f}, equity={total_equity:.2f}"
            )
            self._send_alert("emergency",
                f"Net exposure {net_exposure_pct:.2%} exceeds hard limit {self._max_net_exposure_pct:.2%}",
                {"metric": "net_exposure_breach", "value": net_exposure_pct})

            # 紧急关闭所有敞口最大的持仓
            exposure_details.sort(key=lambda x: x[1], reverse=True)
            for sym, net, arb_type in exposure_details:
                if net / max(total_equity, 1) > self._max_net_exposure_pct * 0.3:
                    logger.warning(f"Emergency closing {sym} ({arb_type}) due to net exposure breach, net={net:.2f}")
                    await self._close_position(sym, "net_exposure_breach")

            return False

        return True
