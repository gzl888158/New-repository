"""
多周期 EMA 趋势跟踪策略（主策略 A）

入场：短 EMA 上穿长 EMA 做多；短 EMA 下穿长 EMA 做空。
过滤：波动率阈值（ATR%）过滤震荡行情 + 波动率突破过滤器（D）增强。
出场：反向均线信号 / 移动止盈 / 固定止损。

标的：仅 BTC/ETH 主流永续合约。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from loguru import logger

from analysis.trend_phase import TrendPhase
from strategies._ema_trend_filter import ema_profit_gate, ema_signal_filter
from strategies._trend_base import TrendStrategyBase
from strategies._trend_indicators import classify_entry_phase
from strategies.trend_sub_strategies import evaluate_ema_trend


class EmaTrendStrategy(TrendStrategyBase):
    STRATEGY_KEY = "ema_trend"
    DISPLAY_NAME = "EMA趋势跟踪"
    SYMBOL_SCOPE = "tier1"
    DEFAULT_BAR = "15m"
    ENTRY_SIGNAL_TYPE = "ema_trend_entry"
    EXIT_SIGNAL_TYPE = "ema_trend_exit"

    def __init__(self, config, okx_client, redis_cache):
        super().__init__(config, okx_client, redis_cache)
        self._ema_fast = self._safe_int(self._cfg.get("ema_fast", 9), 9)
        self._ema_slow = self._safe_int(self._cfg.get("ema_slow", 21), 21)
        self._atr_pct_threshold = self._safe_float(self._cfg.get("atr_pct_threshold", 0.003), 0.003)
        self._atr_sl_mult = self._safe_float(self._cfg.get("atr_sl_mult", 2.0), 2.0)
        self._atr_tp_mult = self._safe_float(self._cfg.get("atr_tp_mult", 3.0), 3.0)
        # P126: 趋势相位过滤 — 衰竭期（ADX 拐头 + RSI 背离）拒绝追单（只收紧，fail-open）
        self._phase_filter_enabled = bool(self._cfg.get("phase_filter_enabled", True))
        self._phase_reject_count = 0

        # r266: 信号过滤与最小盈利门槛（默认不改变既有行为，生产收紧由 config.yaml 显式配置）
        self._require_fresh_cross = bool(self._cfg.get("require_fresh_cross", False))
        self._min_adx = max(0.0, self._safe_float(self._cfg.get("min_adx", 0.0), 0.0))
        self._adx_period = max(2, self._safe_int(self._cfg.get("adx_period", 14), 14))
        self._require_di_alignment = bool(self._cfg.get("require_di_alignment", False))
        self._min_ema_spread_pct = max(0.0, self._safe_float(self._cfg.get("min_ema_spread_pct", 0.0), 0.0))
        self._min_net_profit_pct = max(0.0, self._safe_float(self._cfg.get("min_net_profit_pct", 0.0), 0.0))
        self._min_fee_coverage = max(1.0, self._safe_float(self._cfg.get("min_fee_coverage", 1.5), 1.5))
        self._slippage_pct = max(0.0, self._safe_float(self._cfg.get("slippage_pct", 0.0), 0.0))
        self._min_reward_risk = max(0.0, self._safe_float(self._cfg.get("min_reward_risk", 0.0), 0.0))
        # r272: 方向确认 + 动量确认（过滤回调段逆势追单/假交叉）
        self._require_price_side = bool(self._cfg.get("require_price_side", False))
        self._require_impulse_confirmation = bool(self._cfg.get("require_impulse_confirmation", False))
        self._impulse_lookback = max(1, self._safe_int(self._cfg.get("impulse_lookback", 3), 3))
        self._filter_stats: Dict[str, int] = {}

    def _signal_filter_params(self) -> Dict[str, Any]:
        return {
            "require_fresh_cross": self._require_fresh_cross,
            "min_adx": self._min_adx,
            "adx_period": self._adx_period,
            "require_di_alignment": self._require_di_alignment,
            "min_ema_spread_pct": self._min_ema_spread_pct,
            "require_price_side": self._require_price_side,
            "require_impulse_confirmation": self._require_impulse_confirmation,
            "impulse_lookback": self._impulse_lookback,
        }

    def _profit_gate_params(self) -> Dict[str, Any]:
        return {
            "taker_fee_rate": self._taker_fee_rate,
            "slippage_pct": self._slippage_pct,
            "min_net_profit_pct": self._min_net_profit_pct,
            "min_fee_coverage": self._min_fee_coverage,
            "min_reward_risk": self._min_reward_risk,
        }

    def _record_filter(self, symbol: str, reason: str) -> None:
        self._filter_stats[reason] = self._filter_stats.get(reason, 0) + 1
        try:
            self._increment_metric(f"{self._strategy_name}_filter_total", 1.0,
                                   {"reason": reason, "symbol": symbol})
        except Exception:
            pass

    def _ema_params(self) -> Dict[str, Any]:
        return {
            "ema_fast": self._ema_fast,
            "ema_slow": self._ema_slow,
            "atr_pct_threshold": self._atr_pct_threshold,
            "atr_sl_mult": self._atr_sl_mult,
            "atr_tp_mult": self._atr_tp_mult,
        }

    async def _check_signals(self):
        open_count = sum(1 for p in self._position_state.values() if p.get("status") == "open")
        if open_count >= self._max_concurrent_positions:
            return

        for symbol in self._symbols:
            if self._position_state.get(symbol, {}).get("status") == "open":
                continue
            if symbol in self._last_signal_time:
                # 简单冷却，避免同一周期重复开仓
                if (__import__("datetime").datetime.now() - self._last_signal_time[symbol]).total_seconds() < self._loop_interval:
                    continue

            # P33: 退出后冷却检查 — 防止止损后立即追入
            _last_exit = self._last_exit_time.get(symbol, 0)
            _cooldown_remaining = self._post_exit_cooldown - (__import__("time").time() - _last_exit)
            if _cooldown_remaining > 0:
                logger.debug(
                    f"P33: [{self._strategy_name}] {symbol} entry rejected — "
                    f"post-exit cooldown {_cooldown_remaining:.0f}s remaining"
                )
                continue

            klines = await self._fetch_klines(symbol, limit=120)
            if len(klines) < self._ema_slow + 2:
                continue
            _, highs, lows, closes, volumes = self._klines_to_arrays(klines)

            result = evaluate_ema_trend(closes, highs, lows, self._ema_params())
            direction = result.get("signal")
            if direction not in ("long", "short"):
                continue

            confidence = self._safe_float(result.get("confidence"), 0.0)
            if confidence < self._min_signal_quality:
                logger.debug(f"[{self._strategy_name}] {symbol} confidence {confidence:.2f} "
                             f"< {self._min_signal_quality}, 跳过")
                continue

            # r266: 信号过滤（新鲜交叉/EMA 分离度/ADX+DI 方向），只收紧入场
            sig_filter = ema_signal_filter(
                closes, highs, lows, direction, result, self._signal_filter_params())
            if not sig_filter.get("allowed"):
                reason = str(sig_filter.get("reason") or "signal_filter")
                self._record_filter(symbol, reason)
                logger.info(
                    f"[{self._strategy_name}] {symbol} r266 信号过滤拒绝: {reason} "
                    f"(adx={sig_filter.get('adx')}, spread={sig_filter.get('ema_spread_pct')})"
                )
                continue

            # 波动率突破过滤器（D）增强：启用且要求确认时，未确认则跳过
            filt = self._vol_breakout_filter.evaluate(closes, highs, lows, volumes, direction)
            if self._vol_breakout_filter.enabled and self._vol_breakout_filter.require_confirmation \
                    and not filt.get("confirmed"):
                logger.debug(f"[{self._strategy_name}] {symbol} 波动率突破未确认，跳过")
                continue

            # 资金费率增强：调整置信度
            confidence = await self._funding_enhancer.adjust_entry_confidence(symbol, direction, confidence)
            if confidence < self._min_signal_quality:
                continue

            # P126: 趋势相位过滤 — 衰竭期（ADX 拐头 + RSI 背离）拒绝追单（只收紧，fail-open）
            if self._phase_filter_enabled:
                phase_info = classify_entry_phase(highs, lows, closes, direction)
                if phase_info["phase"] == TrendPhase.EXHAUSTING:
                    self._phase_reject_count += 1
                    try:
                        self._increment_metric(f"{self._strategy_name}_filter_total", 1.0,
                                               {"reason": "phase_exhausting", "symbol": symbol})
                    except Exception:
                        pass
                    logger.info(f"[{self._strategy_name}] {symbol} P126 相位过滤：EXHAUSTING "
                                f"(ADX {phase_info['adx']:.1f}↓, RSI {phase_info['rsi']:.1f})，拒绝追单")
                    continue

            price = float(closes[-1])
            stop_loss = self._round_price(symbol, result.get("stop_loss"))
            take_profit = self._round_price(symbol, result.get("take_profit"))
            if not self._validate_tp_sl(price, direction, stop_loss, take_profit):
                continue

            quantity, base_position = await asyncio.to_thread(self._calculate_quantity, symbol, price)  # #417 _get_effective_capital→get_account_info
            if quantity <= 0:
                logger.debug(f"[{self._strategy_name}] {symbol} 数量不足，跳过")
                continue

            # r266: 最小盈利门槛（扣除往返手续费+滑点后的净收益率/手续费覆盖/盈亏比）
            profit_detail = ema_profit_gate(
                price, direction, quantity, take_profit, stop_loss,
                self._profit_gate_params())
            if not profit_detail.get("allowed"):
                reason = str(profit_detail.get("reason") or "profit_gate")
                self._record_filter(symbol, reason)
                logger.info(
                    f"[{self._strategy_name}] {symbol} r266 盈利门槛拒绝: {reason} "
                    f"(gross={profit_detail.get('gross_pct')}, net={profit_detail.get('net_pct')}, "
                    f"coverage={profit_detail.get('fee_coverage')}, rr={profit_detail.get('reward_risk')})"
                )
                continue

            self._publish_entry_signal(symbol, direction, price, quantity,
                                       stop_loss, take_profit, confidence)

    async def _manage_positions(self):
        """反向均线信号出场。"""
        for symbol, pos in list(self._position_state.items()):
            if pos.get("status") != "open":
                continue
            direction = pos.get("direction")
            klines = await self._fetch_klines(symbol, limit=120)
            if len(klines) < self._ema_slow + 2:
                continue
            _, highs, lows, closes, _ = self._klines_to_arrays(klines)
            result = evaluate_ema_trend(closes, highs, lows, self._ema_params())
            signal = result.get("signal")
            reverse = (direction == "long" and signal == "short") or \
                      (direction == "short" and signal == "long")
            if not reverse:
                continue
            price = float(closes[-1])
            self._publish_exit_signal(symbol, direction, price,
                                      self._safe_float(pos.get("current_quantity"), 0.0),
                                      reason="exit")

    # ------------------------------------------------------------------
    # 校验辅助
    # ------------------------------------------------------------------
    def _validate_tp_sl(self, price: float, direction: str,
                        stop_loss, take_profit) -> bool:
        if direction == "long":
            if stop_loss is not None and stop_loss >= price:
                return False
            if take_profit is not None and take_profit <= price:
                return False
        else:
            if stop_loss is not None and stop_loss <= price:
                return False
            if take_profit is not None and take_profit >= price:
                return False
        return True

    def _profit_covers_fees(self, price: float, direction: str,
                            quantity: float, take_profit, stop_loss=None) -> bool:
        """兼容旧调用：委托 r266 ema_profit_gate（默认参数保持 1.5×手续费旧口径）。"""
        detail = ema_profit_gate(
            price, direction, quantity, take_profit, stop_loss, self._profit_gate_params())
        return bool(detail.get("allowed"))

    def get_health(self) -> Dict[str, Any]:
        health = super().get_health()
        health.update({
            "filter_stats": dict(self._filter_stats),
            "phase_reject_count": self._phase_reject_count,
            "ema_filter": {
                "require_fresh_cross": self._require_fresh_cross,
                "min_adx": self._min_adx,
                "require_di_alignment": self._require_di_alignment,
                "min_ema_spread_pct": self._min_ema_spread_pct,
                "min_net_profit_pct": self._min_net_profit_pct,
                "min_fee_coverage": self._min_fee_coverage,
                "slippage_pct": self._slippage_pct,
                "min_reward_risk": self._min_reward_risk,
                "require_price_side": self._require_price_side,
                "require_impulse_confirmation": self._require_impulse_confirmation,
                "impulse_lookback": self._impulse_lookback,
            },
        })
        return health
