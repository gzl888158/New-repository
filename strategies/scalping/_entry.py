"""ScalpingStrategy mixin — 订单号/待确认开仓清理/信号生成。

由 strategies/scalping_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import math
import threading
import time
import numpy as np
from collections import deque
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_risk_reward_ratio, calculate_trailing_stop, calculate_scaled_take_profit, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, adjust_signal_thresholds, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from risk.dynamic_allocator import AdaptiveKelly

class ScalpingEntryMixin:
    """订单号/待确认开仓清理/信号生成。"""

    def _generate_clordid(self, symbol: str, direction: str, signal_type: str) -> str:
        """生成合规 clOrdId（纯字母+数字，≤32位，无特殊字符），用于成交回执关联。

        与 order_executor._generate_idempotency_key 保持同一约束，但由策略侧生成，
        以便在 on_order_filled 中通过 clOrdId 精确匹配 pending intent。
        """
        import re
        ts_ms = int(time.time() * 1000)
        short_symbol = re.sub(r'[^a-zA-Z0-9]', '', symbol.replace("-USDT", ""))[:6]
        short_type = re.sub(r'[^a-zA-Z0-9]', '', str(signal_type or ""))[:6]
        dir_flag = "L" if direction in ("long", "buy") else "S"
        clordid = f"scal{short_symbol}{dir_flag}{ts_ms}{short_type}"
        if len(clordid) > 32:
            clordid = clordid[:32]
        return clordid

    def _cleanup_expired_pending_entries(self) -> int:
        """ghost_close 专项：清理超时未成交的 pending intent（限价单 TTL 后仍未成交）。

        独立于交易所仓位获取——verify_exchange_positions 依赖 get_positions 成功，
        网络故障时 get_positions 返回 None 导致 TTL 清理不执行，pending_entry_exists
        会在网络抖动期间无限期阻塞新开仓。本方法每次信号生成前兜底清理。
        """
        pending_ttl = self.config["strategies"]["scalping"].get("pending_ttl_seconds", 15)
        now_ts = time.time()
        cleaned = 0
        for symbol in list(self._pending_entries.keys()):
            entry = self._pending_entries[symbol]
            try:
                age = now_ts - float(entry.get("timestamp", 0))
            except (TypeError, ValueError):
                age = float("inf")
            if age > pending_ttl:
                logger.warning(
                    f"Pending entry expired for {symbol} (age={age:.0f}s > {pending_ttl}s), dropping"
                )
                del self._pending_entries[symbol]
                self._pending_timeout_cleaned += 1
                cleaned += 1
        return cleaned

    def _entry_ev_gate(self, symbol: str, strategy_name: str = "scalping"):
        """r144（B3-P4）成本前置期望门槛：返回 EvVerdict；关闭/异常返回 None（fail-open）。

        与 trend 同一门槛（core.roundtrip_cost：14d 中位净期望 vs p90 已实现成本），
        拒绝 → 不开仓；降档 → 仓位 ×factor（在滑点降权之后叠加，双重衰减取积）。
        """
        try:
            block = ((getattr(self, "config", {}) or {}).get("anti_harvest", {}) or {}).get("ev_gate", {}) or {}
            if not block.get("enabled", False):
                return None
            from core.roundtrip_cost import get_roundtrip_cost_model
            return get_roundtrip_cost_model(self.config).ev_verdict(symbol, strategy_name)
        except Exception as e:
            logger.debug(f"EV gate skipped for {symbol}: {e}")
            return None

    async def _generate_signal(self, symbol: str, direction: str, price: float, confidence: float):
        # 企业级：参数前置校验，非法输入直接拒绝并埋点
        if not self._validate_symbol(symbol) or not self._validate_direction(direction) \
                or not self._validate_price(price) or not self._validate_confidence(confidence):
            logger.warning(
                f"Scalping signal rejected: invalid params "
                f"symbol={symbol!r} direction={direction!r} price={price!r} confidence={confidence!r}"
            )
            self._increment_metric("scalping_signal_rejected_total", 1.0, {"reason": "invalid_params", "symbol": symbol})
            return

        # ghost_close 专项：先清理过期 pending，避免网络故障时 TTL 清理失效阻塞开仓
        if self._pending_entries:
            self._cleanup_expired_pending_entries()

        if symbol in self._positions and self._positions[symbol]["status"] == "open":
            self._record_filter(symbol, "position_already_open")
            return
        # ghost_close 专项 Phase 2: 待确认开仓意图同样阻塞同 symbol 新开仓，避免重复下单
        if symbol in self._pending_entries:
            self._record_filter(symbol, "pending_entry_exists")
            return

        # P32: 日内交易次数限制（max_daily_trades<=0 表示不限制）
        today = datetime.now().date()
        with self._daily_trade_lock:
            if self._daily_trade_reset_date != today:
                self._daily_trade_count = 0
                self._daily_trade_reset_date = today
            if self._max_daily_trades > 0 and self._daily_trade_count >= self._max_daily_trades:
                logger.debug(f"P32: Scalping daily trade limit reached ({self._max_daily_trades}), skipping {symbol}")
                self._record_filter(symbol, "daily_trade_limit")
                return

        # P1-Fix: 信号TTL过期机制 - ticker缓存超过3秒则丢弃信号
        now = datetime.now()
        ticker_cache_age = self._ticker_cache_time.get(symbol)
        if ticker_cache_age and (now - ticker_cache_age).total_seconds() > 3:
            logger.debug(f"Scalping signal TTL expired for {symbol}: ticker cache age={((now - ticker_cache_age).total_seconds()):.1f}s > 3s")
            self._record_filter(symbol, "signal_ttl_expired")
            return

        # P1-Fix: 盘口价差检查 - spread > 0.2% 则跳过
        try:
            order_book = await self.okx_client.get_order_book_async(symbol, 3)
            if order_book:
                bids = order_book.get("bids", [])
                asks = order_book.get("asks", [])
                if bids and asks and len(bids) > 0 and len(asks) > 0:
                    best_bid = float(bids[0][0]) if bids[0] else 0
                    best_ask = float(asks[0][0]) if asks[0] else 0
                    if best_bid > 0 and best_ask > 0:
                        spread = (best_ask - best_bid) / best_bid
                        if spread > 0.002:
                            logger.debug(f"Scalping signal skipped for {symbol}: spread={spread:.4%} > 0.2%")
                            self._record_filter(symbol, "spread_too_wide")
                            return
        except Exception as e:
            logger.debug(f"Scalping spread check failed for {symbol}: {e}")

        # P1-Fix: 盘口拦截改为必要条件 - 非动量型信号必须通过盘口检查
        signal_type = self._position_signal_type.get(symbol, "momentum")
        if signal_type == "mean_reversion":
            # 均值回归依赖价格偏离（RSI/布林带/VWAP）而非盘口方向偏斜，仅需盘口流动性充足
            if not await self._check_order_book_liquidity(symbol):
                logger.debug(f"Scalping signal rejected for {symbol}: order book liquidity insufficient ({signal_type})")
                self._record_filter(symbol, "order_book_liquidity_insufficient")
                return
        elif signal_type != "momentum":
            if not await self._check_order_book_strength(symbol, direction):
                logger.debug(f"Scalping signal rejected for {symbol}: order book strength insufficient ({signal_type})")
                self._record_filter(symbol, "order_book_strength_insufficient")
                return

        # P0-4: 临近 funding 结算暂停开仓（避免结算瞬间价格剧烈波动）
        try:
            funding_data = await self.okx_client.get_funding_rate_async(symbol)
            if funding_data:
                next_funding_ms = funding_data.get("nextFundingTime")
                funding_rate = float(funding_data.get("fundingRate", 0))
                if next_funding_ms:
                    next_funding_ts = int(next_funding_ms) / 1000.0
                    seconds_to_funding = next_funding_ts - datetime.now().timestamp()
                    # 距 nextFundingTime < 5 分钟且 |rate| > 0.0003 (0.03%) 时跳过
                    if seconds_to_funding < 300 and abs(funding_rate) > 0.0003:
                        logger.debug(
                            f"Scalping signal skipped for {symbol}: near funding settlement "
                            f"(seconds_to_funding={seconds_to_funding:.0f}s, rate={funding_rate:.4%})"
                        )
                        self._record_filter(symbol, "near_funding_settlement")
                        return
        except Exception as e:
            logger.debug(f"Scalping funding rate check failed for {symbol}: {e}")

        if not await self._check_entry_filter(symbol, price, direction):
            self._record_filter(symbol, "entry_filter_failed")
            return

        # P33: 趋势确认 + 等位入场 — 趋势确认后才入场，等回踩/反弹到合理位置
        # mean_reversion / range 均内建等位入场（RSI超卖/布林带下轨/VWAP偏离 或 区间上下沿高抛低吸），
        # 且两者都需震荡市（低 ADX），与 ADX≥20 趋势门禁矛盾，故跳过；momentum/breakout 保留趋势确认
        if signal_type not in ("mean_reversion", "range"):
            if not await self._check_trend_ready_for_entry(symbol, direction, price):
                self._record_filter(symbol, "trend_not_ready")
                return

        if self._adaptive_enabled:
            market_state = self._market_state.get(symbol, {"state": "unknown", "volatility": "normal"})
            adjusted_thresholds = self._adjusted_thresholds.get(symbol, self._base_thresholds)

            # 修复：键名映射 - _momentum_cache 的键名与 evaluate_signal_quality 期望不一致
            # momentum_cache 用 rsi_1m/macd_hist/bb_upper 等，evaluate_signal_quality 期望 rsi/macd_histogram/bb_position
            raw = self._momentum_cache.get(symbol, {})
            indicators = self._map_indicators_for_quality(raw, price)
            signal_quality = evaluate_signal_quality(indicators, market_state, direction)

            if signal_quality < self._dynamic_min_quality():
                logger.debug(f"Signal quality {signal_quality:.2f} below threshold {self._dynamic_min_quality()} for {symbol}")
                self._record_filter(symbol, "signal_quality_low")
                return

            confidence = confidence * (0.8 + signal_quality * 0.2)

        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]
        leverage = min(tier_settings["leverage_max"], 8)

        total_capital = await asyncio.to_thread(self._get_effective_capital)
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = tier_settings["position_limit"]

        len(self._scalping_symbols)
        if tier == "tier1":
            len(self.config["currencies"]["tier1_symbols"])
        elif tier == "tier2":
            len(self.config["currencies"]["tier2_symbols"])
        elif tier == "tier3":
            len(self.config["currencies"]["tier3_symbols"])

        if self._position_sizing_mode == "confidence":
            base_position = trading_capital * min(allocation, position_limit) * confidence
        elif self._position_sizing_mode == "aggressive":
            base_position = trading_capital * min(allocation, position_limit) * 2.0
        else:
            base_position = trading_capital * min(allocation, position_limit)

        price_factor = 1.0
        if tier == "tier2":
            price_factor = 1.3
        elif tier == "tier3":
            price_factor = 1.6

        base_position *= price_factor

        if self._adaptive_enabled:
            market_state = self._market_state.get(symbol, {"state": "range", "volatility": "normal", "volume_ratio": 1.0})
            base_position = calculate_adaptive_position_size(base_position, market_state, "scalping")

        # P0: 企业级凯利仓位调整（在静态自适应之上叠加数据驱动的凯利）
        base_position = self._calculate_kelly_position(base_position, symbol)

        # P-复盘修复：单仓保证金硬上限，防止仓位累积导致保证金超过账户权益
        # （历史事故：AVAX 单仓保证金 102 USDT 超过 46 USDT 账户权益，单笔亏损 -12.70 USDT）
        max_single_margin_pct = self.config["strategies"]["scalping"].get("max_single_position_margin_pct", 0.20)
        base_position = min(base_position, trading_capital * max_single_margin_pct)

        # 注入空闲资金放大乘数（来自 AdaptiveController，受 adaptive_enabled 门控）
        # 在硬上限之后应用，确保 boost 不会被上限抵消；但 boost 后仍受 2x 硬顶保护
        if self._adaptive_enabled and self._adaptive_controller:
            try:
                boost = self._adaptive_controller.get_position_boost()
                if boost > 1.0:
                    boosted = base_position * boost
                    cap = trading_capital * max_single_margin_pct * 2.0
                    base_position = min(boosted, cap)
            except Exception as e:
                logger.debug(f"[scalping] get_position_boost failed: {e}")

        # 措施5: 高滑点币降权/禁用 — 滑点成本翻转治理
        # 当有效滑点相对最小止盈目标(tp1)占比过高时，单边成交成本吃掉大部分盈利，导致成本翻转。
        # 占比 >= max_slippage_ratio 直接禁用；介于 downgrade_ratio~max_slippage_ratio 之间降权减仓。
        if self._slippage_filter_enabled:
            tier_slippage = tier_settings.get("slippage", 0.001)
            effective_slippage = max(float(tier_slippage), float(self._symbol_slippage_overrides.get(symbol, 0.0)))
            min_profit_target = self._tp1_pct if (self._take_profit_enabled and self._tp1_ratio > 0 and self._tp1_pct > 0) else self._profit_target_min
            if min_profit_target > 0:
                slippage_ratio = effective_slippage / min_profit_target
                if slippage_ratio >= self._max_slippage_ratio:
                    logger.warning(
                        f"Scalping signal disabled for {symbol}: effective slippage {effective_slippage:.4%} "
                        f"= {slippage_ratio:.0%} of min profit target {min_profit_target:.4%} (cost reversal risk)"
                    )
                    self._record_filter(symbol, "slippage_cost_reversal")
                    return
                if slippage_ratio >= self._high_slippage_downgrade_ratio:
                    base_position *= self._high_slippage_downgrade_factor
                    logger.info(
                        f"Scalping position downgraded for {symbol}: slippage ratio {slippage_ratio:.2f} "
                        f"-> position scaled x{self._high_slippage_downgrade_factor}"
                    )

        # r144（B3-P4）：成本前置期望门槛（14d 期望 vs p90 已实现成本；与滑点降权叠加取积）
        ev = self._entry_ev_gate(symbol, "scalping")
        if ev is not None:
            if ev.action == "reject":
                logger.warning(
                    f"Scalping signal disabled for {symbol}: 成本前置EV门槛拒绝 - 期望 {ev.edge_bps:.1f}bp "
                    f"未覆盖成本p90 {ev.cost_bps:.1f}bp (ratio {ev.ratio:.2f}, n={ev.samples})"
                )
                self._record_filter(symbol, "ev_cost_gate")
                return
            if ev.action == "degrade":
                base_position *= ev.degrade_factor
                logger.info(
                    f"Scalping position downgraded for {symbol}: EV门槛降档 - 期望 {ev.edge_bps:.1f}bp vs "
                    f"成本p90 {ev.cost_bps:.1f}bp (ratio {ev.ratio:.2f})，仓位 ×{ev.degrade_factor}"
                )

        # 单笔名义额上限对齐 L1 事前风控（risk.max_single_order_usd），
        # 否则 margin×leverage 会超过硬顶被 L1 直接拒绝（生产实据 108.12 > 100 反复拦单）
        max_single_order_usd = self._safe_float(self.config.get("risk", {}).get("max_single_order_usd", 0.0), 0.0)
        if max_single_order_usd > 0 and leverage > 0:
            base_position = min(base_position, max_single_order_usd / leverage * 0.98)

        quantity = base_position * leverage / price

        min_lot_size = self._safe_float((await self.okx_client.get_instrument_info_async(symbol) or {}).get("lotSz", "1"), 1.0)
        margin_needed_for_min_lot = price * min_lot_size / leverage

        if base_position < margin_needed_for_min_lot:
            logger.warning(f"Insufficient capital for scalping {symbol}: need {margin_needed_for_min_lot:.2f} USDT, have {base_position:.2f} USDT. Skipping.")
            self._record_filter(symbol, "insufficient_capital_min_lot")
            return

        if quantity < self._min_quantity_threshold:
            logger.debug(f"Quantity {quantity} below threshold for {symbol}")
            self._record_filter(symbol, "quantity_below_threshold")
            return

        vwap = self._momentum_cache.get(symbol, {}).get("vwap_1m", price)
        precision = get_price_precision(symbol)

        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]
        slippage = tier_settings.get("slippage", 0.001)

        if self._adaptive_enabled:
            adjusted_thresholds = self._adjusted_thresholds.get(symbol, self._base_thresholds)
            profit_target = adjusted_thresholds.get("profit_target_min", self._profit_target_min) + \
                           (self._profit_target_max - adjusted_thresholds.get("profit_target_min", self._profit_target_min)) * confidence
            stop_loss_pct = adjusted_thresholds.get("stop_loss", self._stop_loss)
        else:
            profit_target = self._profit_target_min + (self._profit_target_max - self._profit_target_min) * confidence
            stop_loss_pct = self._stop_loss

        take_profit = calculate_take_profit(price, direction, profit_target, slippage, precision)

        if direction == "long":
            sl_calculated = calculate_stop_loss(price, direction, stop_loss_pct, slippage, precision)
            vwap_distance = (price - vwap) / vwap if vwap > 0 else 0
            if vwap_distance < -0.003:
                vwap_bound = round(vwap * (1 - stop_loss_pct * 1.5), precision)
                # 确保 VWAP 边界止损不高于入场价（长仓止损必须在入场价下方）
                stop_loss = max(sl_calculated, min(vwap_bound, price - price * max(slippage, 0.0005)))
            else:
                stop_loss = sl_calculated
        else:
            sl_calculated = calculate_stop_loss(price, direction, stop_loss_pct, slippage, precision)
            vwap_distance = (price - vwap) / vwap if vwap > 0 else 0
            if vwap_distance > 0.003:
                vwap_bound = round(vwap * (1 + stop_loss_pct * 1.5), precision)
                # 确保 VWAP 边界止损不低于入场价（短仓止损必须在入场价上方）
                stop_loss = min(sl_calculated, max(vwap_bound, price + price * max(slippage, 0.0005)))
            else:
                stop_loss = sl_calculated

        validation = validate_tp_sl_prices(price, direction, take_profit, stop_loss, price)
        if not validation["valid"]:
            logger.error(f"TP/SL validation failed for {symbol}: {validation['errors']}")
            self._record_filter(symbol, "tp_sl_validation_failed")
            return

        for warning in validation["warnings"]:
            logger.warning(f"TP/SL warning for {symbol}: {warning}")

        risk_reward = calculate_risk_reward_ratio(price, take_profit, stop_loss, direction)
        if risk_reward < 1.0:
            logger.warning(f"Low risk-reward ratio ({risk_reward:.2f}) for {symbol}, skipping signal")
            self._record_filter(symbol, "risk_reward_low")
            return

        # P1-Fix: 限价单内侧挂单 - 使用bid价(买单)或ask价(卖单)减少滑点
        limit_price = price
        try:
            ob = await self.okx_client.get_order_book_async(symbol, 3)
            if ob:
                ob_bids = ob.get("bids", [])
                ob_asks = ob.get("asks", [])
                if ob_bids and ob_asks and len(ob_bids) > 0 and len(ob_asks) > 0:
                    best_bid = float(ob_bids[0][0])
                    best_ask = float(ob_asks[0][0])
                    if direction == "long":
                        limit_price = best_bid
                    else:
                        limit_price = best_ask
        except Exception:
            pass

        # P32: 日内计数改在成交回执(on_order_filled)中递增，信号生成阶段不计数，
        # 避免信号被 RegimeGate/Agent 拒绝或限价单未成交时白白空烧日内额度。
        logger.info(f"P32: Scalping signal generated for {symbol} {direction}")

        # 信号子类型（momentum/mean_reversion/breakout/range）编码进 signal_type，落库供复盘
        signal_subtype = self._position_signal_type.get(symbol, "momentum")
        signal = Signal(
            symbol=symbol,
            strategy_name="scalping",
            signal_type=f"scalping_entry_{signal_subtype}",
            direction=direction,
            price=limit_price,
            quantity=quantity,
            leverage=leverage,
            stop_loss=stop_loss,
            take_profit=take_profit,
            confidence=confidence,
            timestamp=datetime.now()
        )

        clordid = self._generate_clordid(symbol, direction, signal.signal_type)

        self.redis_cache.publish_signal({
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
                "direction": signal.direction,
                "price": signal.price,
                "quantity": signal.quantity,
                "clOrdId": clordid,
                "leverage": signal.leverage,
                "stop_loss": signal.stop_loss,
                "take_profit": signal.take_profit,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat(),
                # P0-3: 剥头皮开仓使用限价单挂在 bid/ask 内侧减少滑价（GTT + 10s TTL）
                "order_type": "limit",
                "time_in_force": "GTT",
                "ttl_seconds": 10
            }
        })

        if self._use_fill_driven_position:
            # ghost_close 专项 Phase 2: 记录待确认开仓意图，等成交回执再物化 _positions
            self._pending_entries[symbol] = {
                "direction": direction,
                "entry_price": limit_price,
                "quantity": quantity,
                "leverage": leverage,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "vwap_entry": vwap,
                "clOrdId": clordid,
                "signal_type": signal.signal_type,
                "timestamp": time.time(),
            }
            logger.info(f"Scalping pending entry recorded: {symbol} {direction} clOrdId={clordid}")
        else:
            self._positions[symbol] = {
                "direction": direction,
                "entry_price": limit_price,
                "quantity": quantity,
                "leverage": leverage,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "entry_time": datetime.now(),
                "status": "open",
                "peak_price": limit_price if direction == "long" else 0,
                "trough_price": limit_price,
                "trailing_stop_initial": stop_loss,
                "vwap_entry": vwap,
                "current_profit": 0.0,
                "partial_closes": []
            }

        # P2: 记录信号时间戳用于全局频率控制
        self._recent_signals_list.append({"timestamp": datetime.now(), "symbol": symbol, "direction": direction})

        self._record_metric("scalping_signal_generated_total", 1.0, {"symbol": symbol, "direction": direction})
        self._record_metric("scalping_signal_confidence", confidence, {"symbol": symbol, "direction": direction})

        logger.info(f"Scalping signal: {direction} {symbol} @ {limit_price:.4f}, qty: {quantity:.4f}, TP: {take_profit:.4f}, SL: {stop_loss:.4f}, conf: {confidence:.2f}")
