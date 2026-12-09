"""TrendStrategy mixin — 信号生成与成交回执处理。

由 strategies/trend_strategy.py 拆分而来（方法体原样迁移）。
"""
import asyncio
import time
import numpy as np
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple
from loguru import logger

from core.models import Signal
from configs.settings import get_currency_tier
from utils.helpers import calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices, calculate_trailing_stop, adjust_stop_loss_for_volatility, check_profit_protection, detect_market_state, calculate_adaptive_position_size, evaluate_signal_quality, get_price_precision, map_market_state_to_regime
from risk.dynamic_allocator import AdaptiveKelly
from strategies.trend_sub_strategies import (
    evaluate_ma_trend,
    evaluate_donchian,
    macd_zero_axis,
    rolling_return,
)
from strategies.funding_rate_enhancer import FundingRateEnhancer
from services.trend_vote import compute_trend_vote


class TrendEntryMixin:
    """信号生成与成交回执处理。"""

    def _generate_clordid(self, symbol: str, direction: str, signal_type: str) -> str:
        """生成合规 clOrdId（纯字母+数字，≤32位），用于成交回执关联（ghost_close 专项 Phase 4）。"""
        import re
        ts_ms = int(time.time() * 1000)
        short_symbol = re.sub(r'[^a-zA-Z0-9]', '', symbol.replace("-USDT", ""))[:6]
        short_type = re.sub(r'[^a-zA-Z0-9]', '', str(signal_type or ""))[:6]
        dir_flag = "L" if direction in ("long", "buy") else "S"
        clordid = f"trd{short_symbol}{dir_flag}{ts_ms}{short_type}"
        if len(clordid) > 32:
            clordid = clordid[:32]
        return clordid

    def _entry_ev_gate(self, symbol: str, strategy_name: str = "trend"):
        """r144（B3-P4）成本前置期望门槛：返回 EvVerdict；关闭/异常返回 None（fail-open）。

        门槛数据与 min_tp_cost_mult 同源（core.roundtrip_cost 已实现往返成本），
        期望窗 14d、成本取 p90 口径。只作用于开仓链路。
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

    async def _generate_trend_signal(self, symbol: str, direction: str, confidence: float):
        if not self._validate_symbol(symbol) or not self._validate_direction(direction) or not self._validate_confidence(confidence):
            logger.warning(
                f"Trend signal rejected: invalid params "
                f"symbol={symbol!r} direction={direction!r} confidence={confidence!r}"
            )
            self._increment_metric("trend_signal_rejected_total", 1.0, {"reason": "invalid_params", "symbol": symbol})
            return
        # P-资金费率: 统一由 FundingRateEnhancer 调整开仓置信度（择时开仓，失败默认放行）
        confidence = await self._funding_enhancer.adjust_entry_confidence(symbol, direction, confidence)

        if self._adaptive_enabled:
            market_state = self._market_state.get(symbol, {"state": "unknown", "volatility": "normal"})

            if market_state["state"] == "range" and market_state.get("confidence", 0) > 0.75:
                logger.debug(f"Strong range market state, skipping trend signal for {symbol}")
                return

            timeframe = self.config["strategies"]["trend"]["timeframe"]
            ind = self._indicator_cache.get(symbol, {}).get(timeframe.upper(), {})
            # 修复：补充 evaluate_signal_quality 期望的所有字段（之前仅5个，缺失6个导致评分系统性偏低）
            relevant_close = ind.get("recent_close", 0)
            relevant_atr = ind.get("atr", 0)
            indicators = {
                "rsi": ind.get("rsi", 50),
                "adx": ind.get("adx", 0),
                "volume_delta": ind.get("recent_volume", 0) / max(ind.get("volume_ma20", 1), 1) - 1,
                "vwap_distance": (relevant_close - ind.get("vwma20", 0)) / max(ind.get("vwma20", 1), 1) if relevant_close > 0 else 0,
                "momentum": ind.get("macd", 0) - ind.get("signal_line", 0),
                "macd_histogram": ind.get("histogram", 0),
                "bb_position": (relevant_close - ind.get("bb_lower", relevant_close)) / max(ind.get("bb_upper", 1) - ind.get("bb_lower", 0), 1) if relevant_close > 0 else 0.5,
                "stoch_k": ind.get("stoch_k", 50),
                "stoch_d": ind.get("stoch_d", 50),
                "atr_ratio": relevant_atr / max(relevant_close, 1) if relevant_close > 0 else 0,
            }

            signal_quality = evaluate_signal_quality(indicators, market_state, direction)

            adaptive_threshold = self._min_signal_quality
            # P1: 低波动/震荡市应提高门槛（趋势难形成），而非降低门槛
            if market_state.get("volatility") == "low":
                adaptive_threshold = min(0.35, self._min_signal_quality + 0.10)
            elif market_state.get("state") == "range":
                adaptive_threshold = min(0.32, self._min_signal_quality + 0.08)
            elif market_state.get("volatility") == "high":
                adaptive_threshold = max(0.15, self._min_signal_quality - 0.05)  # 高波动更易形成趋势

            if signal_quality < adaptive_threshold:
                logger.debug(f"Signal quality {signal_quality:.2f} below threshold {adaptive_threshold:.2f} for {symbol}")
                return

            confidence = confidence * (0.8 + signal_quality * 0.2)

        tier = get_currency_tier(symbol, self.config)
        tier_settings = self.config["currencies"][f"{tier}_settings"]
        leverage = tier_settings["leverage_max"]

        # P0: 首仓杠杆上限检查——防止小账户使用过高杠杆（与加仓逻辑一致）
        abs_max_leverage = self.config.get("leverage_tiers", {}).get("absolute_max", 5)
        if leverage > abs_max_leverage:
            logger.warning(f"Trend {symbol}: leverage {leverage}x capped to absolute max {abs_max_leverage}x")
            leverage = abs_max_leverage

        total_capital = await asyncio.to_thread(self._get_effective_capital)
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = tier_settings["position_limit"]

        base_position = trading_capital * min(allocation, position_limit)

        # 注入空闲资金放大乘数（来自 AdaptiveController）
        if self._adaptive_controller:
            try:
                boost = self._adaptive_controller.get_position_boost()
                if boost > 1.0:
                    base_position *= boost
            except Exception as e:
                logger.debug(f"[trend] get_position_boost failed: {e}")

        price_factor = 1.0
        if tier == "tier2":
            price_factor = 1.2
        elif tier == "tier3":
            price_factor = 1.4

        base_position *= price_factor

        if total_capital < 500:
            small_cap_multiplier = self._get_small_cap_multiplier(total_capital)
            base_position *= small_cap_multiplier

        if self._adaptive_enabled:
            market_state = self._market_state.get(symbol, {"state": "range", "volatility": "normal", "volume_ratio": 1.0})
            base_position = calculate_adaptive_position_size(base_position, market_state, "trend")

        # P33: 企业级凯利仓位调整（在静态自适应之上叠加数据驱动的凯利）
        base_position = self._calculate_kelly_position(base_position, symbol)

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        price = float(ticker["last"])
        atr = self._get_atr(symbol)
        init_ratio = self._initial_position_ratio if total_capital >= 1500 else min(1.0, self._initial_position_ratio * 1.5)

        # P1-Fix: 波动率目标仓位 - 使用日ATR归一化仓位，控制目标日波动率1%
        daily_atr_pct = (atr * np.sqrt(24)) / price if price > 0 else 0  # 1H ATR转日ATR
        target_vol = 0.01  # 目标日波动1%
        vol_adjustment = min(2.0, max(0.3, target_vol / daily_atr_pct)) if daily_atr_pct > 0 else 1.0
        init_ratio *= vol_adjustment

        # P1-Fix: 单笔仓位保证金上限（防止单笔过大，0 表示不限制）
        max_position_usdt = self.config.get("strategies", {}).get("trend", {}).get("max_position_usdt", 0)
        if max_position_usdt and max_position_usdt > 0 and base_position > max_position_usdt:
            logger.info(f"Trend {symbol}: base_position {base_position:.2f} capped to {max_position_usdt} USDT")
            base_position = max_position_usdt

        quantity = base_position * init_ratio * leverage / price

        # P0: 入场价格合理性检查 - 验证价格在近期K线范围内
        try:
            klines_1h = await self.okx_client.get_kline_async(symbol, "1H", limit=4)
            if klines_1h and len(klines_1h) >= 3:
                recent_highs = [float(k[2]) for k in klines_1h]  # high
                recent_lows = [float(k[3]) for k in klines_1h]    # low
                range_high = max(recent_highs)
                range_low = min(recent_lows)
                range_width = (range_high - range_low) / range_low if range_low > 0 else 0
                # 允许价格在近期范围的+-1.5%内（容忍突破/跳空）
                if price > range_high * 1.015 or price < range_low * 0.985:
                    logger.warning(f"Trend {symbol}: price {price:.4f} outside recent range "
                                  f"[{range_low:.4f}-{range_high:.4f}] (width={range_width:.2%}), "
                                  f"possible data anomaly, skipping")
                    return
        except Exception:
            pass  # 数据获取失败时不阻塞，正常流程继续

        # P0: quantity 有效性检查
        if quantity <= 0 or np.isnan(quantity) or np.isinf(quantity):
            logger.warning(f"Trend {symbol}: invalid quantity={quantity}, skipping")
            return

        min_lot_size = self._safe_float((await self.okx_client.get_instrument_info_async(symbol) or {}).get("lotSz", "1"), 1.0)
        margin_needed_for_min_lot = price * min_lot_size / leverage

        if base_position < margin_needed_for_min_lot:
            # 小账户适配：若 base_position 不足最小手数保证金，提升至最小手数所需金额
            # 但不超过策略可用资金的 80%，避免单仓占用全部资金
            strategy_cap = trading_capital * allocation
            if total_capital < 1500:
                adjusted = min(margin_needed_for_min_lot, strategy_cap * 0.8)
                if adjusted >= margin_needed_for_min_lot:
                    logger.debug(f"Trend {symbol}: small-cap adjusted margin {base_position:.2f} -> {adjusted:.2f}")
                    base_position = adjusted
                    quantity = base_position / price
                else:
                    logger.debug(f"Trend {symbol}: margin {base_position:.2f} < min lot margin {margin_needed_for_min_lot:.2f}, skip")
                    return
            else:
                logger.warning(f"Insufficient capital for trend {symbol}: need {margin_needed_for_min_lot:.2f} USDT, have {base_position:.2f} USDT. Skipping.")
                return

        # 追单铁则硬拦截（文档 5.2.3）：1.5×ATR 偏离 + 单根K线涨跌幅超限 → 拒绝追单，等待回踩/反弹
        # r144（B3-P4）：新增 mild 衰减档（0.6×K线阈值 / 1.0×ATR），仓位 ×factor 而非全开
        pending_price = 0.0
        try:
            klines_chase = await self.okx_client.get_kline_async(symbol, "1H", limit=30)
            # OKX history-candles 返回降序（最新在前），升序后 klines[-1] 才是最新K线
            if klines_chase:
                klines_chase = sorted(klines_chase, key=lambda k: int(k[0]))
            chase_level, chase_reason = self._detect_chase_level(symbol, direction, price, atr, tier, klines_chase)
            if chase_level == "hard":
                logger.warning(f"Trend {symbol}: 追单拦截 - {chase_reason}")
                self._increment_metric("trend_chase_intercepted_total", 1.0, {"symbol": symbol, "direction": direction})
                return
            if chase_level == "mild":
                att = ((self.config.get("strategies", {}) or {}).get("trend", {}) or {}).get("chase_attenuation", {}) or {}
                chase_factor = float(att.get("factor", 0.5) or 0.5)
                quantity *= chase_factor
                logger.info(f"Trend {symbol}: 追单衰减 - {chase_reason}，仓位 ×{chase_factor}")
                self._increment_metric("trend_chase_attenuated_total", 1.0, {"symbol": symbol, "direction": direction})
            # 等位挂单锚点：post_only 开启时计算支撑/压力位，作为执行层分档挂单基准
            if self._post_only:
                pending_price = self._compute_pending_anchor(symbol, direction, price, klines_chase)
        except Exception:
            pass  # 追单/锚点检测数据获取失败时不阻塞正常下单链路

        # 震荡期抑制门控（文档 5.4）：4 条件识别震荡市
        # score>=3 禁开新仓；score==2 挂单间距翻倍（更保守等更深回踩）
        pending_spread_multiplier = 1.0
        osc_score, osc_reasons = self._detect_oscillation(symbol)
        if osc_score >= 3:
            logger.warning(
                f"Trend {symbol}: 震荡期抑制 - {osc_score}/4 条件命中({'; '.join(osc_reasons)})，禁开新仓"
            )
            self._increment_metric("trend_oscillation_blocked_total", 1.0, {"symbol": symbol, "direction": direction})
            return
        if osc_score >= 2:
            pending_spread_multiplier = 2.0
            logger.info(f"Trend {symbol}: 震荡期边缘({osc_score}/4: {'; '.join(osc_reasons)})，挂单间距翻倍")

        stop_loss = self._calculate_stop_loss(symbol, price, direction, atr)
        take_profit = self._calculate_take_profit(symbol, price, direction, atr)

        # P0: 验证止盈止损价格有效性（方向正确 + 不立即触发 + 符合最小距离）
        tp_sl_valid = validate_tp_sl_prices(price, direction, take_profit, stop_loss, price)
        if not tp_sl_valid.get("valid", False):
            logger.warning(f"Trend {symbol}: TP/SL validation failed for {direction} - "
                          f"errors={tp_sl_valid.get('errors', [])}")
            return

        # 止盈覆盖手续费检查：预期收益必须 > 3倍手续费（从config读取，避免硬编码）
        taker_fee = self.config.get("trading", {}).get("taker_fee_rate", 0.0005)
        round_trip_fee = taker_fee * 2  # 开仓+平仓各一次
        position_value = price * quantity
        total_fee_cost = position_value * round_trip_fee
        if direction == "long":
            expected_profit = (take_profit - price) * quantity
        else:
            expected_profit = (price - take_profit) * quantity
        if expected_profit <= total_fee_cost * 1.5:
            logger.debug(f"Trend {symbol}: expected profit {expected_profit:.4f} <= 1.5x fee cost {total_fee_cost*1.5:.4f}, skipping")
            return

        # r144（B3-P4）：成本前置期望门槛（与 min_tp_cost_mult 同源已实现成本；14d 期望 vs p90 成本）
        ev = self._entry_ev_gate(symbol, "trend")
        if ev is not None:
            if ev.action == "reject":
                logger.warning(
                    f"Trend {symbol}: 成本前置EV门槛拒绝 - 期望 {ev.edge_bps:.1f}bp 未覆盖成本p90 "
                    f"{ev.cost_bps:.1f}bp (ratio {ev.ratio:.2f}, n={ev.samples})"
                )
                self._increment_metric("trend_ev_gate_rejected_total", 1.0, {"symbol": symbol})
                return
            if ev.action == "degrade":
                quantity *= ev.degrade_factor
                logger.info(
                    f"Trend {symbol}: EV门槛降档 - 期望 {ev.edge_bps:.1f}bp vs 成本p90 "
                    f"{ev.cost_bps:.1f}bp (ratio {ev.ratio:.2f})，仓位 ×{ev.degrade_factor}"
                )
                self._increment_metric("trend_ev_gate_degraded_total", 1.0, {"symbol": symbol})

        signal = Signal(
            symbol=symbol,
            strategy_name="trend",
            signal_type="trend_entry",
            direction=direction,
            price=price,
            quantity=quantity,
            leverage=leverage,
            stop_loss=stop_loss,
            take_profit=take_profit,
            confidence=confidence,
            order_type="post_only" if self._post_only else "",
            pending_price=pending_price,
            pending_spread_multiplier=pending_spread_multiplier,
            timestamp=datetime.now()
        )

        clordid = self._generate_clordid(symbol, direction, signal.signal_type)

        # ghost_close 专项 Phase 4: 待确认开仓意图阻塞同 symbol 新开仓，避免重复下单
        if self._use_fill_driven_position and symbol in self._pending_entries:
            logger.debug(f"Skipping signal: {symbol} has a pending entry awaiting fill")
            return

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
                "order_type": signal.order_type,
                "pending_price": signal.pending_price,
                "pending_spread_multiplier": signal.pending_spread_multiplier,
                "timestamp": signal.timestamp.isoformat()
            }
        })

        # 防止覆盖已有开仓
        if symbol in self._position_state and self._position_state[symbol].get("status") == "open":
            logger.warning(f"Skipping signal: {symbol} already has an open position")
            return

        entry_time = datetime.now()
        position_record = {
            "direction": direction,
            "entry_price": price,
            "peak_price": price,
            "trough_price": price,
            "initial_quantity": quantity,
            "current_quantity": quantity,
            "additions": 0,
            "status": "open",
            "profit_taken": 0,
            "atr": atr,
            "initial_stop_loss": stop_loss,
            "current_profit": 0.0,
            "dynamic_stop_loss": stop_loss,
            "adjusted_stop_loss": stop_loss,
            "entry_time": entry_time,
            "tp1_triggered": False,
            "tp2_triggered": False,
            "tp3_triggered": False,
        }
        if self._use_fill_driven_position:
            # ghost_close 专项 Phase 4: 记录待确认开仓意图，等成交回执再物化 _position_state
            self._pending_entries[symbol] = {
                "position": position_record,
                "clOrdId": clordid,
                "timestamp": time.time(),
            }
            logger.info(f"Trend pending entry recorded: {symbol} {direction} clOrdId={clordid}")
        else:
            self._position_state[symbol] = position_record
            self._position_entry_times[symbol] = entry_time

        self._last_signal_time[symbol] = datetime.now()
        self._record_metric("trend_signal_generated_total", 1.0, {"symbol": symbol, "direction": direction})
        self._record_metric("trend_signal_confidence", confidence, {"symbol": symbol, "direction": direction})
        logger.info(f"Trend signal: {direction} {symbol} @ {price:.4f}, qty: {quantity:.4f}, conf: {confidence:.2f}, ATR: {atr:.4f}")

    def on_order_filled(self, fill_payload: Dict[str, Any]):
        """成交回执回调（ghost_close 专项 Phase 4）：匹配 pending intent 并物化仓位。"""
        try:
            strategy_name = fill_payload.get("strategy_name", "")
            if strategy_name != "trend":
                return
            if not self._use_fill_driven_position:
                return

            symbol = fill_payload.get("symbol", "")
            clordid = fill_payload.get("clOrdId", "")
            try:
                filled_qty = float(fill_payload.get("filled_qty", 0) or 0)
            except (TypeError, ValueError):
                filled_qty = 0.0
            try:
                avg_price = float(fill_payload.get("avg_price", 0) or 0)
            except (TypeError, ValueError):
                avg_price = 0.0

            pending = self._pending_entries.pop(symbol, None)
            if pending is None:
                return
            if clordid and pending.get("clOrdId") and clordid != pending.get("clOrdId"):
                self._pending_entries[symbol] = pending
                return

            pos = pending.get("position", {})
            direction = pos.get("direction", fill_payload.get("direction", ""))
            if filled_qty > 0:
                pos["current_quantity"] = filled_qty
                pos["initial_quantity"] = filled_qty
            if avg_price > 0:
                pos["entry_price"] = avg_price
                if direction == "long":
                    pos["peak_price"] = avg_price
                else:
                    pos["trough_price"] = avg_price

            self._position_state[symbol] = pos
            self._position_entry_times[symbol] = pos.get("entry_time")
            self._fill_callback_hits += 1
            logger.info(
                f"[ghost_close-P4] trend position materialized: {symbol} {direction} "
                f"qty={pos.get('current_quantity')} avg_px={pos.get('entry_price')} clOrdId={clordid}"
            )
        except Exception as e:
            logger.debug(f"on_order_filled error: {e}")
