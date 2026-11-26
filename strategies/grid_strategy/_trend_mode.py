"""Mixin module for GridStrategy decomposition."""
import asyncio
import time
import numpy as np
from datetime import datetime
from loguru import logger

from core.models import Signal
from configs.settings import get_symbol_config
from utils.helpers import (
    calculate_take_profit, calculate_stop_loss, validate_tp_sl_prices,
    calculate_tp_sl_from_atr, get_price_precision,
)


class TrendModeMixin:
    """TrendModeMixin — extracted from monolithic GridStrategy."""

    async def _switch_to_trend_mode(self, symbol: str):
        now = time.time()
        last_switch = self._trend_mode_last_switch.get(symbol, 0)
        if now - last_switch < self._trend_mode_cooldown:
            logger.debug(f"Grid {symbol}: trend mode switch blocked by cooldown ({now - last_switch:.0f}s < {self._trend_mode_cooldown:.0f}s)")
            return
        self._trend_mode[symbol] = True
        self._trend_mode_last_switch[symbol] = now

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])
        pos_side = self._position_side.get(symbol)
        if pos_side is None:
            # _position_side为空时用ticker数据推断方向：比较当前价与24h开盘价
            open_24h = float(ticker.get("open24h", 0))
            pos_side = "buy" if (open_24h > 0 and current_price >= open_24h) else "sell"
        # P0-1: long_only 模式下趋势切换也只做多，禁止开空
        if self._long_only:
            pos_side = "buy"
        direction = "long" if pos_side == "buy" else "short"

        tier_settings = get_symbol_config(symbol, self.config)
        leverage = tier_settings["leverage_max"]

        precision = get_price_precision(symbol)
        slippage = tier_settings.get("slippage", 0.001)

        atr = self._get_fresh_atr(symbol, 0)

        if atr > 0:
            take_profit, stop_loss = calculate_tp_sl_from_atr(current_price, direction, atr,
                                                               tp_multiplier=3.0, sl_multiplier=2.0,
                                                               slippage_pct=slippage, precision=precision)
        else:
            stop_loss_pct = tier_settings["grid_spacing_max"] * self._martingale_layers
            stop_loss = calculate_stop_loss(current_price, direction, stop_loss_pct, slippage, precision)
            take_profit = calculate_take_profit(current_price, direction, stop_loss_pct * 3, slippage, precision)

        validation = validate_tp_sl_prices(current_price, direction, take_profit, stop_loss, current_price)
        if not validation["valid"]:
            logger.error(f"TP/SL validation failed for {symbol}: {validation['errors']}")
            return

        min_lot_size = self._safe_float((await self.okx_client.get_instrument_info_async(symbol) or {}).get("lotSz", "1"), 1.0)
        margin_needed_for_min_lot = current_price * min_lot_size / leverage

        effective_capital = await asyncio.to_thread(self._get_effective_capital)  # #415 get_account_info 同步 REST
        if margin_needed_for_min_lot > effective_capital * self.config["trading"]["trading_capital_ratio"] * 0.1:
            logger.warning(f"Insufficient capital for trend switch {symbol}: need {margin_needed_for_min_lot:.2f} USDT. Skipping.")
            return

        signal = Signal(
            symbol=symbol,
            strategy_name="grid",
            signal_type="grid_trend_switch",
            direction=direction,
            price=current_price,
            quantity=0,
            leverage=leverage,
            stop_loss=stop_loss,
            take_profit=take_profit,
            confidence=0.6,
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
                "stop_loss": signal.stop_loss,
                "take_profit": signal.take_profit,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat()
            }
        })

        logger.info(f"Grid -> Trend mode for {symbol}, direction: {direction}, SL: {stop_loss:.4f}, TP: {take_profit:.4f}")

        # 生产级：记录生命周期事件
        self._log_coin_lifecycle_event(symbol, "trend_mode_entered", {
            "direction": direction,
            "stop_loss": round(stop_loss, 4),
            "take_profit": round(take_profit, 4),
            "leverage": leverage,
        })


    async def _trend_monitor_loop(self):
        while True:
            for symbol in self._all_symbols:
                if self._trend_mode.get(symbol, False):
                    await self._check_trend_exit(symbol)
                    await self._check_reversal_take_profit(symbol)
            await asyncio.sleep(5)


    async def _check_reversal_take_profit(self, symbol: str):
        """趋势模式持仓的行情反转落袋（HMM 为主 + 指标兜底）。

        检测到反转落袋信号（已盈利 + 反转评分达标，含冷却去重）时退出趋势模式，
        回到网格模式，锁住趋势利润。
        """
        slm = self._stop_loss_manager
        if slm is None or not hasattr(slm, 'compute_reversal_take_profit'):
            return

        pos_side = self._position_side.get(symbol)
        if not pos_side:
            return
        direction = "long" if pos_side == "buy" else "short"

        trailing = self._trailing_state.get(symbol, {})
        entry_price = float(trailing.get("entry_price", 0) or 0)
        if entry_price <= 0:
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return
        current_price = float(ticker["last"])

        result = await slm.compute_reversal_take_profit(
            symbol=symbol,
            strategy_name="grid",
            direction=direction,
            entry_price=entry_price,
            current_price=current_price,
        )
        if result is None or result.exit_action == "none":
            return

        logger.warning(
            f"[REVERSAL_TAKE_PROFIT] grid {symbol}: action={result.exit_action}, "
            f"score={result.reversal_score:.2f}, source={result.reversal_source}, "
            f"pnl={result.details.get('pnl_pct', 0):.2%}"
        )
        await self._exit_trend_mode(symbol)


    async def _check_trend_exit(self, symbol: str):
        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        float(ticker["last"])

        klines = await self.okx_client.get_kline_async(symbol, "1H", limit=12)
        if len(klines) < 6:
            return

        closes = np.array([float(kline[4]) for kline in klines])
        highs = np.array([float(kline[2]) for kline in klines])
        lows = np.array([float(kline[3]) for kline in klines])

        recent_avg = np.mean(closes[-3:])
        prev_avg = np.mean(closes[-6:-3])

        rsi = self._calculate_rsi(closes)

        adx, plus_di, minus_di = self._calculate_adx(highs, lows, closes, symbol)

        if self._position_side.get(symbol) == "long":
            if recent_avg < prev_avg * 0.99 or rsi > 70 or (minus_di > plus_di and adx > 20):
                await self._exit_trend_mode(symbol)
        else:
            if recent_avg > prev_avg * 1.01 or rsi < 30 or (plus_di > minus_di and adx > 20):
                await self._exit_trend_mode(symbol)


    async def _exit_trend_mode(self, symbol: str):
        now = time.time()
        last_switch = self._trend_mode_last_switch.get(symbol, 0)
        if now - last_switch < self._trend_mode_cooldown:
            logger.debug(f"Grid {symbol}: trend mode exit blocked by cooldown ({now - last_switch:.0f}s < {self._trend_mode_cooldown:.0f}s)")
            return
        self._trend_mode[symbol] = False
        self._trend_mode_last_switch[symbol] = now
        self._martingale_state[symbol] = 0
        self._trailing_state.pop(symbol, None)
        self._position_entry_time.pop(symbol, None)

        await self._build_grid(symbol)
        logger.info(f"Exited trend mode for {symbol}, grid rebuilt")

        # 生产级：记录生命周期事件
        self._log_coin_lifecycle_event(symbol, "trend_mode_exited", {
            "reason": "trend_exit_signal",
        })


    def _calculate_rsi(self, prices: np.ndarray) -> float:
        if len(prices) < 14:
            return 50

        if np.any(np.isnan(prices)) or np.any(np.isinf(prices)):
            return 50

        deltas = np.diff(prices)
        gains = np.where(deltas > 0, deltas, 0)
        losses = np.where(deltas < 0, -deltas, 0)

        avg_gain = np.mean(gains[-14:])
        avg_loss = np.mean(losses[-14:])

        if np.isnan(avg_gain) or np.isinf(avg_gain):
            avg_gain = 0
        if np.isnan(avg_loss) or np.isinf(avg_loss):
            avg_loss = 0

        if avg_loss == 0:
            return 100
        if avg_gain == 0:
            return 0

        rs = avg_gain / avg_loss
        if np.isnan(rs) or np.isinf(rs):
            return 50

        rsi = 100 - (100 / (1 + rs))

        return max(0, min(100, rsi))


    def _calculate_adx(self, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, symbol: str = "") -> tuple:
        if len(highs) < 14:
            return 20, 25, 25

        if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or \
           np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or \
           np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
            return 20, 25, 25

        tr_values = []
        plus_di_values = []
        minus_di_values = []

        for i in range(1, len(highs)):
            try:
                # P34: True Range 归一化——DI 必须除以 TR，否则随币价刻度漂移
                # （高价币 DM×100 饱和到 100，低价币退化到 0，方向判断失效）
                tr = max(highs[i] - lows[i],
                         abs(highs[i] - closes[i-1]),
                         abs(lows[i] - closes[i-1]))
                tr_values.append(tr)

                plus_dm = highs[i] - highs[i-1]
                minus_dm = lows[i-1] - lows[i]

                plus_di_values.append(plus_dm if (plus_dm > minus_dm and plus_dm > 0) else 0.0)
                minus_di_values.append(minus_dm if (minus_dm > plus_dm and minus_dm > 0) else 0.0)
            except (ValueError, TypeError):
                continue

        if len(tr_values) < 14:
            return 20, 25, 25

        tr_smooth = np.mean(tr_values[-14:])
        plus_di_smooth = np.mean(plus_di_values[-14:])
        minus_di_smooth = np.mean(minus_di_values[-14:])

        if np.isnan(tr_smooth) or np.isinf(tr_smooth) or tr_smooth == 0:
            plus_di = 0
            minus_di = 0
        else:
            plus_di = (plus_di_smooth / tr_smooth) * 100
            minus_di = (minus_di_smooth / tr_smooth) * 100

        if np.isnan(plus_di) or np.isinf(plus_di):
            plus_di = 0
        if np.isnan(minus_di) or np.isinf(minus_di):
            minus_di = 0

        if plus_di + minus_di == 0:
            dx = 0
        else:
            dx = (abs(plus_di - minus_di) / (plus_di + minus_di)) * 100

        if np.isnan(dx) or np.isinf(dx):
            dx = 0

        if symbol:
            if symbol not in self._dx_history:
                self._dx_history[symbol] = []
            self._dx_history[symbol].append(dx)
            if len(self._dx_history[symbol]) > 14:
                self._dx_history[symbol] = self._dx_history[symbol][-14:]
            adx = np.mean(self._dx_history[symbol])
        else:
            adx = dx

        if np.isnan(adx) or np.isinf(adx):
            adx = 20

        return max(0, min(100, adx)), max(0, min(100, plus_di)), max(0, min(100, minus_di))


