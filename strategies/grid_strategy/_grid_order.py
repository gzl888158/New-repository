"""Mixin module for GridStrategy decomposition."""
import asyncio
import math
import time
import numpy as np
from datetime import datetime
from typing import Dict, Any, Optional, List
from loguru import logger

from core.models import Signal
from configs.settings import get_symbol_config
from utils.helpers import (
    get_price_precision,
)


def _positive_float(value) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed > 0 else 0.0


def resolve_grid_order_notional_cap(config: Dict[str, Any]) -> float:
    """r171: 解析网格单笔绝对名义上限（USDT）。

    优先级：
      1. `strategies.grid.max_order_notional_usdt`（显式覆盖，>0 生效）
      2. `adaptive_position_sizing.max_order_usdt`（r160 签字的 5–6U 共享带）
      3. 0.0 = 未配置，保持旧行为（仅受权益比例上限约束）

    背景：`risk.max_symbol_position_ratio=0.3` 是权益比例上限，权益 21U 时恰好
    得到 ~6U；充值到 50U 后同一公式会把单笔推到 ~14.3U，偏离签字带。该绝对帽
    跨权益保持恒定，直到用户显式调高。
    """
    strategies = config.get("strategies", {}) or {}
    grid_cfg = strategies.get("grid", {}) or {}
    explicit = _positive_float(grid_cfg.get("max_order_notional_usdt"))
    if explicit > 0:
        return explicit
    aps_cfg = config.get("adaptive_position_sizing", {}) or {}
    return _positive_float(aps_cfg.get("max_order_usdt"))


def cap_quantity_to_notional(quantity: float, price: float, min_lot_size: float,
                             cap: float, min_notional: float):
    """按绝对名义上限裁剪数量，向下取整到最小手数，绝不越过上限。

    返回 (quantity, status)：
      - ("no_cap"/"within_cap") quantity 原样
      - ("capped") 向下取整后的 quantity
      - ("below_min", 0.0) 裁剪后不足一手或不足最小名义 → 调用方应跳过
    """
    if cap <= 0 or quantity <= 0 or price <= 0 or min_lot_size <= 0:
        return quantity, "no_cap"
    if quantity * price <= cap:
        return quantity, "within_cap"
    capped_qty = math.floor((cap / price) / min_lot_size) * min_lot_size
    capped_qty = round(capped_qty, 12)  # 防浮点尾差越过上限
    capped_nominal = capped_qty * price
    if capped_qty < min_lot_size or capped_nominal < min_notional:
        return 0.0, "below_min"
    return capped_qty, "capped"


class GridOrderMixin:
    """GridOrderMixin — extracted from monolithic GridStrategy."""

    async def _trigger_grid_order(self, symbol: str, side: str, price: float, layer: int, grid_index: int = None, quality_score: float = None):
        # 企业级：参数前置校验，非法输入直接拒绝并埋点
        if not self._validate_symbol(symbol) or not self._validate_direction(side) or not self._validate_price(price):
            logger.warning( f"Grid order rejected: invalid params " f"symbol={symbol!r} side={side!r} price={price!r}" )
            self._increment_metric("grid_signal_rejected_total", 1.0, {"reason": "invalid_params", "symbol": symbol})
            return

        # R1: 跨策略持仓冲突检查 — 同 symbol 同方向已被其他策略持有时拒绝开仓
        if self._check_cross_strategy_conflict(symbol, side):
            logger.info(f"R1: Grid {symbol} {side} rejected - cross-strategy position conflict")
            self._increment_metric("grid_signal_rejected_total", 1.0, {"reason": "cross_strategy_conflict", "symbol": symbol})
            return

        # P32: 网格最小间距保护 - 前置检查，避免无效信号消耗资源
        # 数据分析：62.1%交易在-0.01~0 USDT区间，手续费蚕食利润
        # 强制间距 >= 双边手续费 * 4（0.4%），确保每格至少有利润空间
        taker_fee = float(self.config.get("trading", {}).get("taker_fee_rate", 0.0005) or 0.0005)
        actual_spacing = self._actual_grid_spacing.get(symbol, 0)
        min_profitable_spacing = taker_fee * 2 * 4  # 双边手续费 * 4 = 0.4%
        if actual_spacing <= 0 or actual_spacing <= min_profitable_spacing:
            logger.info(
                f"P32: Grid {symbol} {side} rejected - spacing {actual_spacing:.4%} <= "
                f"min_profitable {min_profitable_spacing:.4%} (fee*2*4), "
                f"insufficient profit per grid to cover fees"
            )
            return

        # AGI-Enh1: 成本生存力门禁 — 近期已实现成本（滑点+价差+手续费）超过网格期望利润时拒绝开仓
        # 根因：亏损交易波幅仅 0.02-0.10%，但总成本率 0.05-0.11%，利润空间为负
        if not self._check_cost_viability(symbol, price, actual_spacing):
            return

        # P1: 磨损型交易过滤器 - 历史平均净利为负的币种停止开新网格（避免手续费蚕食）
        # 仅拦截开仓，不影响平仓；样本不足 5 笔不做判断，防止过早停用
        perf = self._grid_performance.get(symbol, {})
        wear_trades = perf.get("total_trades", 0)
        wear_pnl = perf.get("total_pnl", 0)
        if wear_trades >= 5 and wear_pnl < 0:
            avg_net_profit = wear_pnl / wear_trades
            logger.info(
                f"P1: Grid {symbol} {side} rejected - avg net profit {avg_net_profit:.4f} USDT < 0 "
                f"({wear_trades} trades, {wear_pnl:.4f} USDT), wear-type loss protection"
            )
            return

        # 信号去重和节流检查
        now = time.time()

        # 同币种最小信号间隔检查
        last_signal = self._last_signal_time.get(symbol, 0)
        if now - last_signal < self._min_signal_interval:
            logger.debug(f"Grid {symbol}: signal throttled (interval={now-last_signal:.2f}s < {self._min_signal_interval}s)")
            return

        # R37: 滑动窗口频率限制已移除（与min_signal_interval重叠，3s间隔已足够限频）

        # 同层同方向信号去重（基于指纹）
        fingerprint = f"{symbol}:{side}:{layer}:{round(price, 4)}"
        last_fingerprint_ts = self._signal_fingerprints.get(fingerprint, 0)
        if now - last_fingerprint_ts < self._signal_cooldown:
            logger.debug(f"Grid {symbol}: signal deduplicated (fingerprint={fingerprint}, cooldown={now-last_fingerprint_ts:.2f}s)")
            return

        # 更新时间戳
        self._last_signal_time[symbol] = now
        self._signal_fingerprints[fingerprint] = now

        # R6: 趋势模式下不再完全阻断信号，由 _trigger_grid_order 做顺势过滤

        # P0-3: 极端波动暂停期检查
        until = self._extreme_vol_until.get(symbol)
        if until and time.time() < until:
            logger.debug(f"Grid {symbol}: in extreme volatility pause, skip grid entry")
            return

        # P28: 最终价格验证 - 在下单前重新验证网格价格与当前市价的距离
        # 防止网格重建冷却期间、or validation pass但实际价格已偏离的情况下放置无效订单
        try:
            ticker = await self.okx_client.get_ticker_async(symbol)
            if ticker:
                current_price = float(ticker.get("last", 0))
                if current_price > 0 and price > 0:
                    distance = abs(price - current_price) / current_price
                    # P28: 网格价格偏离超过10%直接拒绝并触发重建
                    MAX_ORDER_PRICE_DEVIATION = 0.10
                    if distance > MAX_ORDER_PRICE_DEVIATION:
                        logger.warning(
                            f"P28: Grid order rejected for {symbol}: grid_price={price:.4f} "
                            f"vs market={current_price:.4f} (distance={distance:.4%} > {MAX_ORDER_PRICE_DEVIATION:.0%}), "
                            f"triggering grid rebuild"
                        )
                        # 触发异步重建
                        asyncio.create_task(self._rebuild_stale_grid(symbol, current_price=current_price))
                        return
                    # P28: 偏离5-10%之间记录警告但仍允许（可能是快速波动中的正常情况）
                    elif distance > 0.05:
                        logger.warning(
                            f"P28: Grid order large deviation for {symbol}: grid_price={price:.4f} "
                            f"vs market={current_price:.4f} (distance={distance:.4%}), proceeding with caution"
                        )
        except Exception as e:
            logger.debug(f"P28: Grid price re-validation failed for {symbol}: {e}, proceeding")

        # StoplossGuard: 连续止损锁定检查 —— 窗口内多次止损后的长冷却，优先级高于单次退出冷却
        _guard_until = self._stoploss_guard_until.get(symbol, 0)
        if math.isfinite(_guard_until) and _guard_until > 0 and time.time() < _guard_until:
            logger.info(
                f"StoplossGuard: Grid {symbol} {side} 连续止损锁定拒绝开仓 — "
                f"{_guard_until - time.time():.0f}s remaining"
            )
            return

        # LowProfitPairs: 逐币滚动期望值熔断 —— 样本足够且每笔期望为负的币种暂停开新仓
        if self._is_symbol_low_profit_locked(symbol, side):
            return

        # P33: 退出后冷却检查 — 防止止损/手动平仓后立即追入
        _last_exit = self._last_exit_time.get(symbol, 0)
        # 数据层：NaN/Inf 防护
        if not math.isfinite(_last_exit):
            _last_exit = 0
        # R12: 按波动率差异化冷却期 — 高波动长冷却（避免反复止损），低波动短冷却（加速再部署）
        _effective_cooldown = self._post_exit_cooldown
        atr = self._get_fresh_atr(symbol, 0)
        if atr > 0 and price > 0:
            atr_ratio = atr / price
            if atr_ratio > 0.03:
                _effective_cooldown = self._post_exit_cooldown * 2.0
            elif atr_ratio < 0.01:
                _effective_cooldown = self._post_exit_cooldown * 0.5
        _cooldown_remaining = _effective_cooldown - (time.time() - _last_exit)
        if _cooldown_remaining > 0:
            # P0-2: 提级到 info —— 止损后硬冷却必须在日志中可审计（此前 debug 级无法验证冷却是否生效）
            logger.info(
                f"P0-2: Grid {symbol} {side} 被止损后冷却拒绝 — "
                f"{_cooldown_remaining:.0f}s remaining (base={self._post_exit_cooldown:.0f}s effective={_effective_cooldown:.0f}s)"
            )
            return

        # P33: 趋势确认门禁 — ADX > 20 且 DI 方向对齐才允许开仓
        if not await self._check_trend_ready_for_entry(symbol, side, price):
            return

        # P0-3: 浮亏同向加仓两级门禁 —— 网格低位加格摊平是利润机制本身, 全禁=只留亏损敞口
        # (复盘: 24h 4 笔大亏 -4.49U 全是浮亏格被动态止损砍掉)。劣化 ≤ block_pct 放行(原逻辑);
        # (block_pct, hard_pct] 视为正常网格加格放行(总量 cap 仍生效); > hard_pct 单边失控仍拒。
        #
        # P0-A (2026-11-04)：此前用 `_get_symbol_net_position` 取"多空占优方"，
        # 对冲/双持仓腿场景下，新方向那条腿可能因另一腿占优被遮蔽，门禁跳过。
        # 20:16 逆势空单放行根因正是 residual long 腿遮蔽了 short 腿劣化判定。
        # 现在改用 `_get_symbol_side_position(symbol, _new_pos_side)`，只对同方向腿判劣化。
        try:
            _new_pos_side = "short" if side == "sell" else "long"
            _same_leg = await asyncio.to_thread(
                self._get_symbol_side_position, symbol, _new_pos_side
            )
            if _same_leg:
                _avg_px = _same_leg["avg_px"]
                if _new_pos_side == "short":
                    _adverse_move = (price - _avg_px) / _avg_px
                else:
                    _adverse_move = (_avg_px - price) / _avg_px
                _grid_cfg = self.config.get("strategies", {}).get("grid", {})
                _block_pct = float(_grid_cfg.get("floating_loss_add_block_pct", 0.005))
                _hard_pct = float(_grid_cfg.get("floating_loss_add_hard_pct", 0.05))
                if math.isfinite(_adverse_move) and _adverse_move > _block_pct:
                    logger.info(
                        f"P0-3: Grid {symbol} {side} 浮亏加仓被拒绝 — 同方向腿 {_new_pos_side} 均价 {_avg_px:.4f}，"
                        f"新价 {price:.4f} 劣化 {_adverse_move:.2%} > 加仓阈值 {_block_pct:.2%}（硬上限 {_hard_pct:.2%}）"
                    )
                    return
        except Exception as e:
            logger.debug(f"P0-3 floating-loss add-on check failed for {symbol}: {e}, proceeding")

        tier_settings = get_symbol_config(symbol, self.config)
        leverage = tier_settings["leverage_default"]

        total_capital = await asyncio.to_thread(self._get_effective_capital)
        trading_capital = total_capital * self.config["trading"]["trading_capital_ratio"]
        allocation = self._get_allocation()
        position_limit = tier_settings["position_limit"]

        # position_limit 是单币种仓位上限（封顶），与 allocation 是独立维度，
        # 不应相乘导致双重折价；取 min 保留封顶语义即可。
        base_position = trading_capital * min(allocation, position_limit)

        # P32: 中风险时段仓位减半
        if self._medium_risk_reduce:
            base_position *= 0.5
            logger.debug(
                f"P32: Grid {symbol} position reduced 50% due to medium risk hour "
                f"(UTC {datetime.utcnow().hour:02d}:00)"
            )

        # 注入空闲资金放大乘数（来自 AdaptiveController）
        if self._adaptive_controller:
            try:
                boost = self._adaptive_controller.get_position_boost()
                if boost > 1.0:
                    base_position *= boost
            except Exception:
                pass

        # P0: 企业级凯利仓位调整（基于逐币种网格绩效）
        base_position = self._calculate_kelly_position(base_position, symbol)

        # 企业级：Grid 自适应利用率乘数（正收益币种逐步提升资金利用率）
        if self._grid_adaptive_engine:
            try:
                multiplier = self._grid_adaptive_engine.get_multiplier(symbol)
                if multiplier != 1.0:
                    base_position *= multiplier
                    logger.debug(f"Grid {symbol}: adaptive multiplier {multiplier:.2f}x, margin={base_position:.2f}")
            except Exception as e:
                logger.debug(f"Grid adaptive multiplier error: {e}")

        instrument_info = await self.okx_client.get_instrument_info_async(symbol)
        if not instrument_info:
            logger.debug(f"Grid {symbol}: instrument info unavailable, skip")
            return
        min_lot_size = self._safe_float(instrument_info.get("lotSz"), 0.0)
        if min_lot_size <= 0 or leverage <= 0 or price <= 0:
            logger.debug(
                f"Grid {symbol}: invalid lot/leverage/price "
                f"(lotSz={min_lot_size}, leverage={leverage}, price={price}), skip"
            )
            return
        margin_needed_for_min_lot = price * min_lot_size / leverage

        strategy_cap = trading_capital * allocation

        # R16: 跨策略资金协调 — 扣除本策略已在其他币种占用的保证金
        if self._position_manager is not None:
            try:
                used_margin = self._position_manager.get_strategy_used_margin("grid")
                remaining_cap = max(0.0, strategy_cap - used_margin)
                if remaining_cap < strategy_cap * 0.1:
                    logger.debug(f"Grid {symbol}: cross-strategy coord — used {used_margin:.2f}/{strategy_cap:.2f}, skip")
                    return
                if base_position > remaining_cap:
                    logger.info(f"Grid {symbol}: cross-strategy coord — clip margin {base_position:.2f} -> {remaining_cap:.2f} (used {used_margin:.2f})")
                    base_position = remaining_cap
            except Exception as e:
                logger.debug(f"Grid {symbol}: cross-strategy margin check failed: {e}")
        if base_position < margin_needed_for_min_lot:
            adjusted = min(margin_needed_for_min_lot, strategy_cap)
            if adjusted >= margin_needed_for_min_lot:
                logger.info(f"Grid {symbol}: adjusted margin {base_position:.2f} -> {adjusted:.2f} for min lot (strategy_cap={strategy_cap:.2f})")
                base_position = adjusted
            else:
                logger.debug(f"Grid {symbol}: margin {base_position:.2f} < min lot margin {margin_needed_for_min_lot:.2f}, skip (strategy_cap {strategy_cap:.2f} too small)")
                return

        # P33: 单币种累计仓位上限 - 防止多层网格叠加突破单币种风控阈值
        # （阈值与 risk/global_risk.py 的 0.25 保持一致，从源头封顶，不增加风险）
        single_symbol_ratio = 0.25
        cumulative_margin_cap = total_capital * single_symbol_ratio
        existing_margin = await asyncio.to_thread(self._get_existing_symbol_margin, symbol)  # #415 跨 mixin 同步 REST（定义在 _config_init.py，规则 D 看不见）
        if existing_margin is None:
            logger.warning(f"Grid {symbol}: current position margin unavailable, skip new layer")
            return
        available_margin = max(0.0, cumulative_margin_cap - existing_margin)
        if base_position > available_margin:
            logger.info(
                f"Grid {symbol}: cumulative cap - existing margin {existing_margin:.2f} + "
                f"new {base_position:.2f} > cap {cumulative_margin_cap:.2f}, "
                f"clip new layer to {available_margin:.2f}"
            )
            base_position = available_margin
            if base_position < margin_needed_for_min_lot:
                logger.debug(f"Grid {symbol}: available margin {base_position:.2f} < min lot margin {margin_needed_for_min_lot:.2f}, skip")
                return

        quantity = base_position * leverage / price

        # 数量校验：取整后必须 >= 最小合约面额
        qty_rounded = round(quantity / min_lot_size) * min_lot_size
        if qty_rounded < min_lot_size:
            # R13: 计算量不足一手时，尝试用最小手数开仓（利用零散资金而非闲置）
            qty_rounded = min_lot_size
            min_lot_margin = min_lot_size * price / leverage
            if min_lot_margin > base_position * 1.2:
                logger.debug(f"Grid {symbol}: min lot margin {min_lot_margin:.4f} > budget {base_position:.4f}*1.2, skip")
                return
            logger.info(f"Grid {symbol}: qty {quantity:.6f} < min_lot, using min lot {min_lot_size} (R13 fallback)")
        quantity = qty_rounded

        # P0: 名义价值上限保护 - 防止小资金时 AdaptiveController boost 导致仓位过大
        nominal_value = quantity * price
        # P15: 小账户自适应上限系数 - 资金越少，单仓位占比可越高以提升利用率
        if total_capital < 100:
            cap_factor = 0.95  # 小账户：允许单仓占权益66.5%
        elif total_capital < 500:
            cap_factor = 0.85
        else:
            cap_factor = 0.80
        max_nominal = total_capital * self.config["risk"].get("max_symbol_position_ratio", 1.0) * cap_factor
        min_notional = self.config["trading"].get("min_notional_usd", 1.0)
        if nominal_value > max_nominal:
            capped_qty = round((max_nominal * 0.9) / (price * min_lot_size)) * min_lot_size
            capped_nominal = capped_qty * price
            if capped_qty >= min_lot_size and capped_nominal >= min_notional:
                logger.info(f"Grid {symbol}: capped qty {quantity:.4f}->{capped_qty:.4f} "
                          f"(nominal {nominal_value:.2f}>{max_nominal:.2f})")
                quantity = capped_qty
            elif capped_qty >= min_lot_size:
                # 裁剪后不满足最小名义价值，适当放大到 min_notional
                min_qty = round((min_notional * 1.1) / (price * min_lot_size)) * min_lot_size
                if min_qty * price <= max_nominal * 1.2:
                    logger.info(f"Grid {symbol}: boosted to min_notional {quantity:.4f}->{min_qty:.4f}")
                    quantity = min_qty
                else:
                    logger.debug(f"Grid {symbol}: capped qty {capped_qty:.4f} below min_notional {min_notional}, skip")
                    return
            else:
                logger.debug(f"Grid {symbol}: capped qty {capped_qty:.4f} < min_lot {min_lot_size}, skip")
                return

        # r171: 绝对单笔名义上限（默认沿用 adaptive_position_sizing.max_order_usdt=6U）。
        # 比例上限会随权益放大：21U 时 0.3×21×0.95≈6U，50U 时≈14.3U；本帽跨权益恒定，
        # 避免充值后网格单笔无声放大到 2.4 倍，突破 r160 签字的 5–6U 目标带。
        nominal_value = quantity * price
        per_order_cap = resolve_grid_order_notional_cap(self.config)
        capped_qty, cap_status = cap_quantity_to_notional(
            quantity, price, min_lot_size, per_order_cap, min_notional)
        if cap_status == "below_min":
            logger.info(
                f"Grid {symbol}: per-order cap {per_order_cap:.2f} below min lot/notional "
                f"(qty {quantity:.6f}, nominal {nominal_value:.2f}), skip"
            )
            return
        if cap_status == "capped":
            logger.info(
                f"Grid {symbol}: per-order notional cap {nominal_value:.2f}->"
                f"{capped_qty * price:.2f} (cap {per_order_cap:.2f})"
            )
            quantity = capped_qty

        # R6: 趋势模式下只允许顺势网格（顺势方向开仓），逆势方向跳过
        if self._trend_mode.get(symbol, False):
            bias = self._get_fresh_trend_bias(symbol)
            trend_dir = bias.get("direction", 0) if bias else 0
            if trend_dir == 1 and side == "sell":
                logger.debug(f"Grid {symbol}: trend-up mode, skip counter-trend sell")
                return
            elif trend_dir == -1 and side == "buy":
                logger.debug(f"Grid {symbol}: trend-down mode, skip counter-trend buy")
                return
            # 顺势方向：放行（无 bias 信息时也放行，由后续质量门槛兜底）

        # 移除马丁格尔：小账户使用马丁格尔必然爆仓
        # 固定仓位：每层同样大小，不放大

        # P0-2: 资金费率检查 - 距结算 <5min 或 费率吃掉 >50% 预期利润时跳过开仓
        # 注：okx_client.get_funding_rate 为同步 REST 接口，try/except 包裹保证失败时默认放行
        try:
            funding_data = await self.okx_client.get_funding_rate_async(symbol)
            if funding_data:
                rate_str = funding_data.get("fundingRate")
                next_funding_str = funding_data.get("nextFundingTime")
                if rate_str:
                    funding_rate = float(rate_str)
                    position_value = quantity * price
                    expected_funding_cost = abs(funding_rate) * position_value
                    # 资金费率吃掉一半预期利润（base_position 视为预期利润上限）则跳过
                    if base_position > 0 and expected_funding_cost > base_position * 0.5:
                        logger.info(
                            f"Grid skip {symbol}: funding cost {expected_funding_cost:.4f} > 50% of "
                            f"expected profit {base_position:.4f} (rate={funding_rate:.6f})"
                        )
                        return
                    # 距离 nextFundingTime < 5 分钟则跳过开仓（避免结算前开仓）
                    if next_funding_str:
                        try:
                            next_funding_ts = int(next_funding_str) / 1000.0  # OKX 返回毫秒
                            seconds_to_funding = next_funding_ts - time.time()
                            if 0 < seconds_to_funding < 300:
                                logger.info( f"Grid skip {symbol}: funding in {seconds_to_funding:.0f}s < 5min, skip entry" )
                                return
                        except (ValueError, TypeError):
                            pass
        except Exception as e:
            logger.debug(f"Funding rate check failed for {symbol}: {e}, proceeding with grid entry")

        # P32: 间距检查已前置到函数头部，此处不再重复检查

        take_profit_levels = self._calculate_multiple_take_profit(symbol, side, price, layer)

        # 计算止损：使用配置的止损百分比
        grid_cfg = self.config.get("strategies", {}).get("grid", {})
        stop_loss_pct = grid_cfg.get("stop_loss_pct", 0.025)
        # 硬性最大止损上限：止损百分比不超过max_stop_loss_pct
        max_stop_loss_pct = grid_cfg.get("max_stop_loss_pct", 0.04)
        stop_loss_pct = min(stop_loss_pct, max_stop_loss_pct)
        slippage = tier_settings.get("slippage", 0.001)
        precision = get_price_precision(symbol)

        if side == "buy":
            stop_loss = price * (1 - stop_loss_pct) - price * slippage
            # 硬性下限：止损不得低于 price * (1 - max_stop_loss_pct)
            hard_floor = price * (1 - max_stop_loss_pct)
            if stop_loss < hard_floor:
                stop_loss = hard_floor
        else:
            stop_loss = price * (1 + stop_loss_pct) + price * slippage
            # 硬性上限：止损不得高于 price * (1 + max_stop_loss_pct)
            hard_cap = price * (1 + max_stop_loss_pct)
            if stop_loss > hard_cap:
                stop_loss = hard_cap
        stop_loss = round(stop_loss, precision)

        signal = Signal(
            symbol=symbol,
            strategy_name="grid",
            signal_type="grid_trade",
            direction=side,
            price=price,
            quantity=quantity,
            leverage=leverage,
            # AGI-Enh2: 使用实际质量评分作为置信度（回退到旧的层级公式）
            confidence=quality_score if quality_score is not None else (0.7 + layer * 0.05),
            timestamp=datetime.now()
        )

        # ghost_close 专项 Phase 4: 生成 clOrdId 用于成交回执关联
        clordid = self._generate_clordid(symbol, side, "grid") if self._use_fill_driven_position else ""

        signal_data = {
            "type": "signal",
            "data": {
                "symbol": signal.symbol,
                "strategy_name": signal.strategy_name,
                "signal_type": signal.signal_type,
                "direction": signal.direction,
                "price": signal.price,
                "quantity": signal.quantity,
                "leverage": signal.leverage,
                "clOrdId": clordid,
                "stop_loss": stop_loss,
                "take_profit": take_profit_levels[0] if take_profit_levels else None,
                "confidence": signal.confidence,
                "timestamp": signal.timestamp.isoformat(),
                "take_profit_levels": take_profit_levels
            }
        }

        self._last_publish_ok[symbol] = self.redis_cache.publish_signal(signal_data)  # False=信号被丢弃

        # ghost_close 专项 Phase 4: 将 clOrdId 记录到对应网格层，供成交回执精确匹配
        if clordid and grid_index is not None:
            grids = self._grids.get(symbol, [])
            if 0 <= grid_index < len(grids):
                grids[grid_index]["clOrdId"] = clordid

        self._record_metric("grid_signal_generated_total", 1.0, {"symbol": symbol, "direction": side, "layer": str(layer)})
        self._record_metric("grid_signal_confidence", signal.confidence, {"symbol": symbol, "direction": side})

        self._record_trade(symbol, side, price, quantity, layer)
        self._position_side[symbol] = side

        # 记录入场时间和初始化移动止损追踪
        self._position_entry_time[symbol] = time.time()
        self._trailing_state[symbol] = {
            "entry_price": price,
            "highest_price": price if side == "buy" else None,
            "lowest_price": price if side == "sell" else None,
            "trailing_activated": False,
            "trailing_sl": stop_loss,
        }

        logger.info(f"Grid signal: {side} {symbol} @ {price:.4f}, qty: {quantity:.4f}, layer: {layer}, SL: {stop_loss:.4f}, TP levels: {len(take_profit_levels)}")


    def _generate_clordid(self, symbol: str, side: str, signal_type: str = "grid") -> str:
        """生成合规 clOrdId（纯字母+数字，≤32位），用于成交回执关联（ghost_close 专项 Phase 4）。"""
        import re
        ts_ms = int(time.time() * 1000)
        short_symbol = re.sub(r'[^a-zA-Z0-9]', '', symbol.replace("-USDT", ""))[:6]
        short_type = re.sub(r'[^a-zA-Z0-9]', '', str(signal_type or ""))[:6]
        dir_flag = "L" if side in ("long", "buy") else "S"
        clordid = f"grd{short_symbol}{dir_flag}{ts_ms}{short_type}"
        if len(clordid) > 32:
            clordid = clordid[:32]
        return clordid


    def _calculate_multiple_take_profit(self, symbol: str, side: str, price: float, layer: int) -> List[float]:
        tier = self._get_tier_from_symbol(symbol)

        atr = self._get_fresh_atr(symbol, 0)
        if atr > 0:
            grid_spacing = atr * self._atr_multiplier / price
        else:
            grid_spacing = self.config["currencies"].get(f"{tier}_settings", {}).get("grid_spacing_min", 0.005)

        take_profit_levels = []

        # 使用配置的多级止盈比例（tp1_pct, tp2_pct），回退到基于网格间距的计算
        # 配置值为百分比（如0.8=0.8%），需除以100转为小数
        raw_tp1 = (self._tp1_pct / 100.0) if self._tp1_pct > 0 else grid_spacing
        raw_tp2 = (self._tp2_pct / 100.0) if self._tp2_pct > 0 else grid_spacing * 2.5

        # 波动率自适应止盈上限：低波动市中固定 TP（如 4%）可能超出市场日内振幅，
        # 导致 TradeCostAnalyzer 以「震荡空间不足」拦截全部开单。
        # 将 TP 上限锚定到 ATR 衍生的 grid_spacing，确保止盈在可达范围内。
        tp1_vol_cap = grid_spacing * 1.5
        tp2_vol_cap = grid_spacing * 3.0
        tp1_pct = min(raw_tp1, tp1_vol_cap) if tp1_vol_cap > 0 else raw_tp1
        tp2_pct = min(raw_tp2, tp2_vol_cap) if tp2_vol_cap > 0 else raw_tp2

        # 最小盈亏比保底：波动率上限可能将 TP 压缩到远低于止损距离，
        # 导致风险/收益倒挂（如 TP=0.75% vs SL=2%，R:R 仅 0.375:1）。
        # 确保 TP 至少维持 min_rr_ratio * SL 距离，否则交易期望值为负。
        grid_cfg = self.config.get("strategies", {}).get("grid", {})
        sl_pct = grid_cfg.get("stop_loss_pct", 0.02)
        min_rr_ratio = grid_cfg.get("min_rr_ratio", 0.75)
        tp1_floor = sl_pct * min_rr_ratio
        tp2_floor = sl_pct * min_rr_ratio * 2
        tp1_pct = max(tp1_pct, tp1_floor)
        tp2_pct = max(tp2_pct, tp2_floor)

        if tp1_pct != raw_tp1:
            logger.debug(
                f"[grid] {symbol} TP1 adjusted: {raw_tp1:.4%} -> {tp1_pct:.4%} "
                f"(grid_spacing={grid_spacing:.4%}, sl={sl_pct:.2%}, min_rr={min_rr_ratio})"
            )

        if layer == 0:
            take_profit_levels = [
                price * (1 + tp1_pct) if side == "buy" else price * (1 - tp1_pct),
                price * (1 + tp2_pct) if side == "buy" else price * (1 - tp2_pct)
            ]
        elif layer == 1:
            take_profit_levels = [
                price * (1 + tp1_pct) if side == "buy" else price * (1 - tp1_pct),
                price * (1 + tp2_pct) if side == "buy" else price * (1 - tp2_pct),
                price * (1 + grid_spacing * 4) if side == "buy" else price * (1 - grid_spacing * 4)
            ]
        else:
            vp = self._volume_profile_cache.get(symbol)
            if vp:
                target_price = vp["poc_price"] if side == "buy" else vp["vwap_price"]
                if side == "buy" and target_price > price:
                    take_profit_levels.append(target_price)
                elif side == "sell" and target_price < price:
                    take_profit_levels.append(target_price)

            take_profit_levels.extend([
                price * (1 + tp1_pct) if side == "buy" else price * (1 - tp1_pct),
                price * (1 + tp2_pct) if side == "buy" else price * (1 - tp2_pct),
                price * (1 + grid_spacing * 5) if side == "buy" else price * (1 - grid_spacing * 5),
                price * (1 + grid_spacing * 8) if side == "buy" else price * (1 - grid_spacing * 8)
            ])

        return [round(level, 4) for level in take_profit_levels]


    def _record_trade(self, symbol: str, side: str, price: float, quantity: float, layer: int):
        if symbol not in self._trade_history:
            self._trade_history[symbol] = []

        self._trade_history[symbol].append({
            "time": datetime.now(),
            "side": side,
            "price": price,
            "quantity": quantity,
            "layer": layer,
            "martingale": self._martingale_state.get(symbol, 0)
        })

        if len(self._trade_history[symbol]) > 50:
            self._trade_history[symbol] = self._trade_history[symbol][-50:]


    def _validate_grid_signal(self, symbol: str, side: str, price: float, grid: Dict[str, Any]) -> tuple:
        """验证网格信号是否合理
        
        Returns:
            (is_valid: bool, reason: str)
        检查项：
        1. 网格价格在合理范围内（不过远偏离当前价格）
        2. 网格层近期未被触发（冷却检查）
        3. 网格方向与当前市场趋势兼容
        """
        try:
            # 1. 网格价格合理范围检查
            atr = self._get_fresh_atr(symbol, 0)
            if atr > 0 and price > 0:
                grid_price = grid.get("price", 0)
                if grid_price > 0:
                    distance = abs(grid_price - price) / price
                    max_reasonable = atr * 6 / price  # 6倍ATR为合理范围上限
                    if distance > max_reasonable:
                        # P10: 跟踪连续"too far"拒绝，超过阈值自动重建网格
                        stale_count = self._grid_stale_count.get(symbol, 0) + 1
                        self._grid_stale_count[symbol] = stale_count

                        # P28: 极端偏离(>10%)立即重建，不等待stale_count累积
                        # 防止网格价格严重偏离导致无效交易（如ADA 13%偏离仍触发订单）
                        EXTREME_DEVIATION_THRESHOLD = 0.10  # 10%偏离立即重建
                        if distance > EXTREME_DEVIATION_THRESHOLD:
                            # P6: 添加冷却期检查，防止频繁重建
                            last_rebuild = self._grid_rebuild_cooldown.get(symbol, 0)
                            if time.time() - last_rebuild < self._grid_rebuild_cooldown_seconds:
                                logger.debug( f"P6 grid rebuild cooldown: {symbol} " f"(last_rebuild={time.time() - last_rebuild:.0f}s ago, "
                                    f"cooldown={self._grid_rebuild_cooldown_seconds}s)"
                                )
                            else:
                                if self._check_rebuild_rate_limit(symbol):
                                    logger.warning(
                                        f"P19 grid extreme deviation: {symbol} grid_price={grid_price:.4f} "
                                        f"vs current={price:.4f} (distance={distance:.4%}), "
                                        f"triggering immediate rebuild"
                                    )
                                    self._grid_stale_count[symbol] = 0
                                    self._record_rebuild(symbol)
                                    asyncio.create_task(self._rebuild_stale_grid(symbol, current_price=price))
                        elif stale_count >= 5:
                            if self._check_rebuild_rate_limit(symbol):
                                logger.warning(
                                    f"P28 grid auto-reset: {symbol} grid stale {stale_count} times "
                                    f"(grid_price={grid_price:.4f}, current={price:.4f}, distance={distance:.4%}), "
                                    f"rebuilding grids..."
                                )
                                self._grid_stale_count[symbol] = 0
                                self._record_rebuild(symbol)
                                asyncio.create_task(self._rebuild_stale_grid(symbol, current_price=price))
                        return False, f"grid price {grid_price:.4f} too far from current {price:.4f} (distance={distance:.4%} > max={max_reasonable:.4%})"
                    else:
                        # 网格价格在合理范围内，重置stale计数
                        if symbol in self._grid_stale_count:
                            self._grid_stale_count[symbol] = 0

            # 2. 网格层冷却检查
            grids = self._grids.get(symbol, [])
            if grids:
                grid_index = next((i for i, g in enumerate(grids) if g is grid), None)
                if grid_index is not None:
                    # 检查回滚冷却
                    cooldown = self._grid_rollback_cooldown.get(symbol, {}).get(grid_index)
                    if cooldown and time.time() < cooldown:
                        return False, f"grid layer {grid_index} in rollback cooldown"
                    # 检查重试次数
                    retry_count = self._grid_retry_count.get(symbol, {}).get(grid_index, 0)
                    if retry_count >= 6:
                        return False, f"grid layer {grid_index} exceeded max retries ({retry_count})"

            # 3. 网格方向与市场趋势兼容
            bias = self._get_fresh_trend_bias(symbol)
            if bias and bias.get("strength", 0) > 0.015:
                trend_dir = bias.get("direction", 0)
                if trend_dir == 1 and side == "sell":
                    return False, f"strong uptrend, sell grid incompatible"
                elif trend_dir == -1 and side == "buy":
                    return False, f"strong downtrend, buy grid incompatible"

            return True, "ok"
        except Exception as e:
            logger.debug(f"Grid signal validation error for {symbol}: {e}")
            return False, f"validation_error: {e}"  # 出错时拒绝（fail-closed）


    async def _calculate_grid_signal_quality(self, symbol: str, side: str, price: float, grid: Dict[str, Any]) -> float:
        """计算网格信号质量评分 0-1
        
        基于以下维度：
        1. 成交量确认 (0-0.25): 当前量 > 24h均值 * 0.5
        2. 价格动量对齐 (0-0.25): 价格在网格方向移动
        3. 价差检查 (0-0.25): spread < 0.1% of price
        4. 市场状态兼容 (0-0.15): 不在极端波动中
        5. 近期成交率 (0-0.10): 最近N个网格实际成交比例
        """
        try:
            score = 0.0

            # 预取 ticker（成交量 + 价差共用，避免重复 REST 调用）
            ticker = None
            try:
                ticker = await self.okx_client.get_ticker_async(symbol)
            except Exception:
                pass

            # 1. 成交量确认 (0-0.25)
            # P1-1 修复：缺数据兜底分从 0.125 降到 0.05（20%），防止"数据不全就放行"
            if hasattr(self, '_trade_history') and symbol in self._trade_history:
                vol_history = self._trade_history.get(symbol, [])
                if len(vol_history) >= 5:
                    recent_vols = [t.get("volume", 0) for t in vol_history[-5:]]
                    avg_vol = sum(recent_vols) / len(recent_vols) if recent_vols else 0
                    if avg_vol > 0:
                        if ticker:
                            vol_24h = float(ticker.get("vol24h", 0))
                            if vol_24h > avg_vol * 0.5:
                                vol_ratio = min(1.0, vol_24h / (avg_vol * 2))
                                score += 0.25 * vol_ratio
                            else:
                                score += 0.05  # P1-1: 0.125→0.05 量不足降权
                        else:
                            score += 0.05  # P1-1: 0.125→0.05 缺数据降权
                    else:
                        score += 0.05  # P1-1: 0.125→0.05
                else:
                    score += 0.05  # P1-1: 0.125→0.05 历史不足降权
            else:
                score += 0.05  # P1-1: 0.125→0.05

            # 2. 价格动量对齐 (0-0.25)
            last_price = self._last_tick_price.get(symbol, 0)
            if last_price > 0 and price > 0:
                momentum = (price - last_price) / last_price if last_price > 0 else 0
                if side == "buy" and momentum < 0:
                    # 价格下跌，买入网格方向一致
                    momentum_score = min(0.25, abs(momentum) * 50)
                    score += momentum_score
                elif side == "sell" and momentum > 0:
                    # 价格上涨，卖出网格方向一致
                    momentum_score = min(0.25, momentum * 50)
                    score += momentum_score
                elif abs(momentum) < 0.0001:
                    score += 0.15  # 价格平稳，中性
                else:
                    score += 0.05  # 价格逆向，低分
            else:
                score += 0.05  # P1-1: 0.125→0.05 缺价格数据降权

            # 3. 价差检查 (0-0.25) — 复用预取 ticker
            # P1-1: 缺数据兜底分从 0.125 降到 0.05
            if ticker:
                bid = float(ticker.get("bidPx", 0))
                ask = float(ticker.get("askPx", 0))
                if bid > 0 and ask > 0 and price > 0:
                    spread = (ask - bid) / price
                    if spread < 0.001:  # < 0.1%
                        score += 0.25
                    elif spread < 0.002:  # < 0.2%
                        score += 0.15
                    elif spread < 0.005:  # < 0.5%
                        score += 0.08
                    else:
                        score += 0.02
                else:
                    score += 0.05  # P1-1: 0.125→0.05
            else:
                score += 0.05  # P1-1: 0.125→0.05

            # 4. 市场状态兼容 (0-0.15)
            # P1-1: 无状态信息时给中性偏低分而非满分
            if hasattr(self, '_extreme_vol_until'):
                until = self._extreme_vol_until.get(symbol)
                if until and time.time() < until:
                    score += 0.0  # 极端波动中，零分
                else:
                    score += 0.15
            else:
                score += 0.08  # P1-1: 0.15→0.08 无状态信息降权

            # 5. 近期成交率 (0-0.10)
            grids = self._grids.get(symbol, [])
            if grids:
                total = len(grids)
                filled = sum(1 for g in grids if g.get("filled") is True or g.get("filled") == "pending")
                fill_rate = filled / total if total > 0 else 0
                score += 0.10 * fill_rate
            else:
                score += 0.02  # P1-1: 0.05→0.02 无网格数据降权

            # 6. 趋势确认（统一 ADX/DI 方向对齐，0 上下浮动 ±0.10）
            # 复用 MarketRegimeEngine.get_symbol_trend_detail 的统一口径（与框架层
            # TrendConfirmationFilter 同源），替代/补充策略内自算 EMA20/50 的单因子趋势判断：
            # 顺势均值回归（上涨趋势买回调 / 下跌趋势卖反弹）加分，逆势（接飞刀）减分。
            # 引擎未注入或明细缺失时保持中性（0），不改变原有评分行为。
            detail = self._get_unified_trend_detail(symbol)
            if detail:
                try:
                    direction = float(detail.get("direction", 0.0))
                    adx_strength = float(detail.get("adx_strength", 0.0))
                    if math.isfinite(direction) and math.isfinite(adx_strength):
                        aligned = (side == "buy" and direction > 0) or (side == "sell" and direction < 0)
                        opposing = (side == "buy" and direction < 0) or (side == "sell" and direction > 0)
                        weight = max(0.0, min(1.0, adx_strength))
                        if aligned:
                            score += 0.10 * weight
                        elif opposing:
                            score -= 0.10 * weight
                except (TypeError, ValueError):
                    pass

            return min(1.0, max(0.0, score))
        except Exception as e:
            logger.debug(f"Grid signal quality calculation error for {symbol}: {e}")
            return 0.5  # 出错时返回中性分数，不阻塞


    def handle_trade_completion(self, symbol: str, is_profitable: bool):
        if is_profitable:
            self._martingale_state[symbol] = 0
            for grid in self._grids.get(symbol, []):
                grid["filled"] = False
            # 清理移动止损追踪和入场时间
            self._trailing_state.pop(symbol, None)
            self._position_entry_time.pop(symbol, None)
        else:
            # R11: 动态层数上限 — 高波动行情允许多层加仓
            effective_max = self._get_effective_martingale_layers(symbol)
            self._martingale_state[symbol] = min(self._martingale_state.get(symbol, 0) + 1, effective_max)


    def on_order_filled(self, fill_payload: Dict[str, Any]):
        """成交回执回调（ghost_close 专项 Phase 4）：匹配网格层 clOrdId 并提前确认成交。

        网格采用逐层 pending（`_grid_pending_at` + `grid["filled"]="pending"`），
        本回调在订单 FILLED 时立即物化该层为 `filled=True`，无需等待 60s 的
        `_reconcile_pending_grids` 对账循环；`_reconcile_pending_grids` 仍作为兜底。
        """
        try:
            if fill_payload.get("strategy_name", "") != "grid":
                return
            if not self._use_fill_driven_position:
                return

            symbol = fill_payload.get("symbol", "")
            clordid = fill_payload.get("clOrdId", "")
            if not symbol or not clordid:
                return

            grids = self._grids.get(symbol, [])
            for idx, grid in enumerate(grids):
                if grid.get("clOrdId") != clordid or grid.get("filled") != "pending":
                    continue

                grid["filled"] = True
                grid.pop("clOrdId", None)
                pending_at = self._grid_pending_at.get(symbol, {})
                pending_at.pop(idx, None)
                if not pending_at:
                    self._grid_pending_at.pop(symbol, None)
                # 成交成功，清除该层重试/冷却记录
                self._grid_retry_count.get(symbol, {}).pop(idx, None)
                self._grid_retry_first_ts.get(symbol, {}).pop(idx, None)
                self._grid_rollback_cooldown.get(symbol, {}).pop(idx, None)
                self._fill_callback_hits += 1
                logger.info(
                    f"[ghost_close-P4] grid layer filled: {symbol}[{idx}] "
                    f"layer={grid.get('layer')} clOrdId={clordid}"
                )
                return
        except Exception as e:
            logger.debug(f"on_order_filled error: {e}")


    async def _confirm_grid_entry(self, symbol: str, side: str, price: float, tick) -> float:
        """R7: 扣分制入场确认 — 返回质量惩罚值（0.0=无惩罚，>0=扣分）。
        -1.0 表示硬性否决（熔断），调用方应直接拒绝。
        原一票否决过滤器改为扣分，只有最终质量分低于阈值才拒绝。"""
        # P34: 单方向连续止损熔断 — 硬性否决（安全底线，不改为扣分）
        if self._is_side_circuit_broken(symbol, side):
            now = time.time()
            key = f"{symbol}_{side}"
            if now - self._last_grid_skip_log.get(key, 0) > 30:
                logger.warning(
                    f"Grid circuit-breaker: {symbol} {side} 开仓被熔断拦截 "
                    f"(观察窗口 {self._sl_circuit_breaker_window}s 内连续止损 >= "
                    f"{self._sl_circuit_breaker_threshold} 次)"
                )
                self._last_grid_skip_log[key] = now
            return -1.0

        penalty = 0.0

        # R8: 趋势方向过滤 — 从一票否决改为扣分（强趋势逆势扣更多）
        bias = self._get_fresh_trend_bias(symbol)
        if bias:
            strength = bias.get("strength", 0)
            trend_dir = bias.get("direction", 0)
            if strength > 0.05:
                is_counter = (trend_dir == 1 and side == "sell") or (trend_dir == -1 and side == "buy")
                if is_counter:
                    # 强趋势逆势：扣分与强度成正比，strength=0.05→0.08, strength=0.2→0.15
                    penalty += min(0.15, 0.08 + strength * 0.35)

        # P36: 分钟级反转 — 从一票否决改为扣分
        if await self._check_minute_rebound(symbol, side, price):
            penalty += 0.08

        # 成交量确认 — 从一票否决改为扣分
        if tick.volume and tick.volume > 0:
            vol_history = self._trade_history.get(symbol, [])
            if len(vol_history) >= 5:
                recent_vols = [t.get("volume", 0) for t in vol_history[-5:]]
                avg_vol = sum(recent_vols) / len(recent_vols) if recent_vols else 0
                if avg_vol > 0 and tick.volume < avg_vol * 0.1:
                    penalty += 0.05

        # 买卖盘压力确认 — 从一票否决改为扣分
        if side == "buy":
            bid_vol = tick.bid_volume or 0
            ask_vol = tick.ask_volume or 0
            if ask_vol > 0 and bid_vol / ask_vol < 0.2:
                penalty += 0.05
        else:
            bid_vol = tick.bid_volume or 0
            ask_vol = tick.ask_volume or 0
            if bid_vol > 0 and ask_vol / bid_vol < 0.2:
                penalty += 0.05

        return penalty


    async def _check_minute_rebound(self, symbol: str, side: str, price: float) -> bool:
        """P36: 分钟级反转过滤器。返回 True 表示存在危险反转，应拦截开仓。

        - 做空(sell)：短期急拉（反弹）幅度超阈值 → 禁开空（对称于既有做多逆势惩罚）。
        - 做多(buy)：短期急杀幅度超阈值 → 禁开多。
        仅拦截开仓（提前减仓由上层 _check_reversal_take_profit 处理）。
        """
        if self._minute_rebound_threshold <= 0:
            return False
        metrics = await self._get_minute_rebound_metrics(symbol)
        if not metrics:
            return False
        threshold = self._minute_rebound_threshold
        if side == "sell":
            if metrics.get("rise", 0.0) >= threshold:
                logger.debug(
                    f"P36: Grid {symbol} sell blocked — minute rebound rise={metrics['rise']:.2%} "
                    f">= {threshold:.2%} (window={self._minute_rebound_window}m)"
                )
                return True
        else:
            if metrics.get("drop", 0.0) >= threshold:
                logger.debug(
                    f"P36: Grid {symbol} buy blocked — minute drop={metrics['drop']:.2%} "
                    f">= {threshold:.2%} (window={self._minute_rebound_window}m)"
                )
                return True
        return False


    async def _get_minute_rebound_metrics(self, symbol: str) -> Optional[Dict[str, float]]:
        """P36: 计算分钟级反转指标（带30秒缓存）。

        用最近 1m K 线度量短期急拉(rise)/急杀(drop)，区分方向：
        - rise = (最后一根收盘 - 窗口最低) / 窗口最低  → 做空危险（反弹）
        - drop = (窗口最高 - 最后一根收盘) / 窗口最高  → 做多危险（急杀）
        返回 None 表示数据不足/异常（调用方放行，不阻塞主流程）。
        """
        try:
            now = time.time()
            cached = self._minute_rebound_cache.get(symbol)
            if cached and now - cached.get("ts", 0) < self._minute_rebound_cache_ttl:
                return cached.get("metrics")

            window = max(3, int(self._minute_rebound_window))
            klines = await self.okx_client.get_kline_async(symbol, "1m", limit=window + 2)
            metrics: Optional[Dict[str, float]] = None
            if len(klines) >= 3:
                highs, lows, closes = [], [], []
                for k in klines:
                    try:
                        h, l, c = float(k[2]), float(k[3]), float(k[4])
                    except (ValueError, IndexError, TypeError):
                        continue
                    if not (math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
                        continue
                    if l <= 0 or h <= 0:
                        continue
                    highs.append(h); lows.append(l); closes.append(c)
                if len(closes) >= 3:
                    lo = min(lows)
                    hi = max(highs)
                    last_close = closes[-1]
                    rise = (last_close - lo) / lo if lo > 0 else 0.0
                    drop = (hi - last_close) / hi if hi > 0 else 0.0
                    metrics = {"rise": max(0.0, rise), "drop": max(0.0, drop)}
            self._minute_rebound_cache[symbol] = {"ts": now, "metrics": metrics}
            return metrics
        except Exception as e:
            logger.debug(f"P36: minute rebound metrics error for {symbol}: {e}")
            return None


    async def _check_trend_ready_for_entry(self, symbol: str, side: str, price: float) -> bool:
        """P33: 趋势确认门禁，按 trend_confirmation_mode 分流。

        - strict：ADX < 20 直接拒绝（旧行为，震荡市不做网格）
        - regime_aware：震荡市（ADX < 20）放行，由信号质量门槛 + 趋势方向过滤兜底；
          趋势市（ADX ≥ 20）才做 +DI / -DI 方向对齐（顺势）+ 价格位置过滤（避免追高/追低）
        """
        try:
            klines = await self.okx_client.get_kline_async(symbol, "15m", limit=50)
            if len(klines) < 20:
                return True  # 数据不足时放行，避免阻塞

            highs = np.array([float(k[2]) for k in klines])
            lows = np.array([float(k[3]) for k in klines])
            closes = np.array([float(k[4]) for k in klines])

            # 数据层：NaN/Inf 防护
            if np.any(np.isnan(highs)) or np.any(np.isinf(highs)) or \
               np.any(np.isnan(lows)) or np.any(np.isinf(lows)) or \
               np.any(np.isnan(closes)) or np.any(np.isinf(closes)):
                return True

            adx, plus_di, minus_di = self._calculate_adx(highs, lows, closes, symbol)

            # 运算层：NaN/Inf 防护
            if not (math.isfinite(adx) and math.isfinite(plus_di) and math.isfinite(minus_di)):
                return True

            adx_floor = 20.0

            # P33 趋势确认门禁模式
            if self._trend_confirmation_mode == "strict":
                # strict：ADX < 20 直接拒绝（旧行为，震荡市不做网格）
                if adx < adx_floor:
                    logger.debug(f"P33: Grid {symbol} {side} rejected — ADX={adx:.1f} < {adx_floor} (strict)")
                    return False
            else:
                # regime_aware：震荡市（ADX < 20）是 grid 均值回归主场，放行；
                # 趋势市（ADX >= 20）才做方向对齐 + 价格位置过滤，避免逆势追涨杀跌。
                if adx < adx_floor:
                    return True

            if side == "buy":
                # 趋势市做多条件：+DI > -DI（上涨趋势顺势）
                if plus_di <= minus_di:
                    logger.debug(f"P33: Grid {symbol} buy rejected — +DI={plus_di:.1f} <= -DI={minus_di:.1f}")
                    return False

                # 高位等位做多：价格不应在近期高点（避免追高）
                recent_high = float(np.max(highs[-20:]))
                recent_low = float(np.min(lows[-20:]))
                if recent_high > recent_low:
                    price_position = (price - recent_low) / (recent_high - recent_low)
                    if price_position > 0.75:
                        logger.debug(
                            f"P33: Grid {symbol} buy rejected — price at {price_position:.1%} "
                            f"of recent range (too high, wait for pullback)"
                        )
                        return False
            else:
                # 趋势市做空条件：-DI > +DI（下跌趋势顺势）
                if minus_di <= plus_di:
                    logger.debug(f"P33: Grid {symbol} sell rejected — -DI={minus_di:.1f} <= +DI={plus_di:.1f}")
                    return False

                # 高位等位开空：价格不应在近期低点（避免追低）
                recent_high = float(np.max(highs[-20:]))
                recent_low = float(np.min(lows[-20:]))
                if recent_high > recent_low:
                    price_position = (price - recent_low) / (recent_high - recent_low)
                    if price_position < 0.25:
                        logger.debug(
                            f"P33: Grid {symbol} sell rejected — price at {price_position:.1%} "
                            f"of recent range (too low, wait for rally)"
                        )
                        return False

            return True
        except Exception as e:
            logger.debug(f"P33: Grid trend check error for {symbol}: {e}, allowing entry")
            return True  # 异常时放行，避免阻塞


