"""Mixin module for GridStrategy decomposition."""
import asyncio
import math
import time
import numpy as np
from datetime import date
from typing import Dict, Any
from loguru import logger



class GridLifecycleMixin:
    """GridLifecycleMixin — extracted from monolithic GridStrategy."""

    async def _initialize_grids(self):
        for symbol in self._all_symbols:
            await self._build_grid(symbol)
            self._trend_mode[symbol] = False


    def collect_persistent_state(self) -> Dict[str, Any]:
        """收集需要持久化的状态。"""
        return {
            "_grids": self._grids,
            "_pending_orders": self._pending_orders,
            "_stop_loss_orders": self._stop_loss_orders,
            "_position_state": self._position_side,
            "_martingale_state": self._martingale_state,
            "_trend_mode": self._trend_mode,
            "_extreme_vol_until": self._extreme_vol_until,
            "_grid_retry_count": self._grid_retry_count,
            "_grid_retry_first_ts": self._grid_retry_first_ts,
            "_grid_rollback_cooldown": self._grid_rollback_cooldown,
            "_trailing_state": self._trailing_state,
            "_position_entry_time": self._position_entry_time,
            # P34: 单方向止损熔断历史
            "_stop_loss_history": self._stop_loss_history,
            # 生产级各币种网格状态管理
            "_coin_health": self._coin_health,
            "_coin_paused": self._coin_paused,
            "_coin_lifecycle": self._coin_lifecycle,
            "_grid_performance": self._grid_performance,
            # P1-32: 日亏熔断状态必须持久化——否则亏损日重启后熔断静默失效继续开仓
            "_daily_pnl": self._daily_pnl,
            "_daily_pnl_date": str(self._daily_pnl_date) if self._daily_pnl_date else None,
        }

    @staticmethod

    @staticmethod
    def _restore_int_keyed_dict(raw):
        """将 JSON 序列化后 int 键变成字符串键的嵌套 dict 恢复为 int 键。

        _grid_retry_count / _grid_rollback_cooldown 使用 grid_index(int) 作内层键，
        json.dumps 会把 int 键转成字符串，恢复后若直接使用 int 键查询必然 miss，
        导致重试/冷却防护在重启后静默失效。
        """
        out = {}
        for symbol, inner in (raw or {}).items():
            if not isinstance(inner, dict):
                continue
            out[symbol] = {}
            for k, v in inner.items():
                try:
                    out[symbol][int(k)] = v
                except (TypeError, ValueError):
                    out[symbol][k] = v
        return out


    def restore_persistent_state(self, state: Dict[str, Any]):
        """从持久化数据恢复状态。"""
        self._grids = state.get("_grids", {}) or {}
        self._pending_orders = state.get("_pending_orders", {}) or {}
        self._stop_loss_orders = state.get("_stop_loss_orders", {}) or {}
        # 兼容字段：优先用持久化的 _position_state，否则回退到 _position_side
        self._position_side = state.get("_position_state") or state.get("_position_side") or {}
        self._martingale_state = state.get("_martingale_state", {}) or {}
        self._trend_mode = state.get("_trend_mode", {}) or {}
        self._extreme_vol_until = state.get("_extreme_vol_until", {}) or {}
        self._grid_retry_count = self._restore_int_keyed_dict(state.get("_grid_retry_count", {}))
        self._grid_retry_first_ts = self._restore_int_keyed_dict(state.get("_grid_retry_first_ts", {}))
        self._grid_rollback_cooldown = self._restore_int_keyed_dict(state.get("_grid_rollback_cooldown", {}))
        self._trailing_state = state.get("_trailing_state", {}) or {}
        self._position_entry_time = state.get("_position_entry_time", {}) or {}
        # P34: 单方向止损熔断历史（恢复时保留窗口内的止损时间戳）
        self._stop_loss_history = state.get("_stop_loss_history", {}) or {}
        # 生产级各币种网格状态管理
        self._coin_health = state.get("_coin_health", {}) or {}
        self._coin_paused = state.get("_coin_paused", {}) or {}
        self._coin_lifecycle = state.get("_coin_lifecycle", {}) or {}
        self._grid_performance = state.get("_grid_performance", {}) or {}
        # P1-32: 恢复日亏熔断状态；日期已跨天则重置（与 _track_daily_pnl 同口径）
        try:
            restored_date_raw = state.get("_daily_pnl_date")
            restored_date = date.fromisoformat(restored_date_raw) if restored_date_raw else None
            if restored_date and restored_date == date.today():
                self._daily_pnl = float(state.get("_daily_pnl", 0.0) or 0.0)
                self._daily_pnl_date = restored_date
                if self._daily_pnl < 0:
                    logger.warning(
                        f"Grid daily loss state restored: _daily_pnl={self._daily_pnl:.2f} "
                        f"(熔断状态跨重启保留)"
                    )
            else:
                self._daily_pnl = 0.0
                self._daily_pnl_date = date.today()
        except Exception:
            self._daily_pnl = 0.0
            self._daily_pnl_date = date.today()
        logger.info(
            f"Grid state restored: {len(self._grids)} symbols, "
            f"{len(self._pending_orders)} pending, {len(self._stop_loss_orders)} SL orders, "
            f"{len(self._coin_paused)} paused coins"
        )


    def get_active_position_symbols(self) -> set:
        """返回 grid 当前认为持有持仓的 symbol 集合。

        供 OrderExecutor 重启对账使用：这些 symbol 由 grid 主动管理（即使方向或
        数据库记录被 P7-4 sync 污染），不应被误判为框架外 orphan 持仓。
        """
        try:
            return set(self._position_side.keys())
        except Exception:
            return set()


    async def _expand_grid(self, symbol: str, volatility: float = None):
        current_grid = self._grids.get(symbol, [])
        if not current_grid:
            await self._build_grid(symbol)
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        avg_spacing_pct = self._safe_avg_spacing(current_grid, current_price)

        # P16: 网格价格全部相同时(零间距)，avg_spacing_pct=0导致范围塌缩为单点
        # 此时应重建网格而非扩展，因为扩展0间距毫无意义
        if avg_spacing_pct < 0.001:
            logger.warning(
                f"P16: Grid {symbol} has zero spacing (all prices rounded to same tick), "
                f"rebuilding instead of expanding (price={current_price:.4f})"
            )
            self._grid_rebuild_cooldown[symbol] = time.time()
            await self._build_grid(symbol, current_price=current_price)
            return

        if volatility and volatility > self._volatility_threshold * 2:
            expansion_factor = 1.5
        else:
            expansion_factor = 1.25

        # P0-2: 动态扩张必须遵守 min_grid_spacing 下限，防止间距跌破盈利阈值
        expanded_spacing_pct = max(self._min_grid_spacing, avg_spacing_pct * expansion_factor)
        if not math.isfinite(expanded_spacing_pct) or expanded_spacing_pct <= 0:
            expanded_spacing_pct = self._min_grid_spacing

        grid_count = len(current_grid)
        half_grids = grid_count // 2

        upper_bound = current_price * (1 + expanded_spacing_pct * half_grids)
        lower_bound = current_price * (1 - expanded_spacing_pct * half_grids)

        lower_bound = max(lower_bound, current_price * 0.5)
        upper_bound = min(upper_bound, current_price * 1.5)

        if lower_bound >= upper_bound:
            lower_bound = current_price * (1 - expanded_spacing_pct * half_grids)
            upper_bound = current_price * (1 + expanded_spacing_pct * half_grids)

        prices = np.linspace(lower_bound, upper_bound, grid_count)

        # P0: 渐进式调整——保留已存在的网格状态
        existing_by_price = {}
        for g in current_grid:
            existing_by_price[g["price"]] = g

        price_tolerance = (prices[-1] - prices[0]) / grid_count * 0.3

        new_grid = []
        for i, price in enumerate(prices):
            rounded_price = await asyncio.to_thread(self.okx_client.round_price_to_tick, symbol, price)
            side = "buy" if (self._long_only or i < half_grids) else "sell"  # P0-1: long_only 禁止 sell 层

            # 查找匹配的已有网格（价格在容差范围内）
            matched = None
            for ep, eg in existing_by_price.items():
                if abs(ep - rounded_price) <= price_tolerance:
                    matched = eg
                    break

            if matched and matched.get("filled") in (True, "pending"):
                # 保留已成交/pending状态的网格
                matched["layer"] = abs(i - half_grids)
                matched["side"] = side
                if "density_factor" not in matched:
                    matched["density_factor"] = self._calculate_density_factor(symbol, rounded_price, None)
                matched["adjusted_spacing"] = expanded_spacing_pct * matched.get("density_factor", 1.0)
                new_grid.append(matched)
            elif matched:
                # 已有但未成交的网格，合并保留但更新属性
                matched["layer"] = abs(i - half_grids)
                matched["side"] = side
                matched["density_factor"] = self._calculate_density_factor(symbol, rounded_price, None)
                matched["adjusted_spacing"] = expanded_spacing_pct * matched["density_factor"]
                new_grid.append(matched)
            else:
                density_factor = self._calculate_density_factor(symbol, rounded_price, None)
                new_grid.append({
                    "price": rounded_price,
                    "side": side,
                    "filled": False,
                    "layer": abs(i - half_grids),
                    "quantity": 0,
                    "density_factor": density_factor,
                    "adjusted_spacing": expanded_spacing_pct * density_factor
                })

        self._grids[symbol] = new_grid
        # P16: 更新实际网格间距，防止_trigger_grid_order使用过期间距导致0.0000%误判
        self._actual_grid_spacing[symbol] = expanded_spacing_pct
        preserved = sum(1 for g in new_grid if g.get("filled") in (True, "pending"))
        logger.debug(f"Grid expanded for {symbol}: spacing x{expansion_factor}, range [{lower_bound:.4f}, {upper_bound:.4f}], preserved {preserved} filled/pending")

        # 生产级：记录生命周期事件
        self._log_coin_lifecycle_event(symbol, "grid_expanded", {
            "expansion_factor": expansion_factor,
            "lower_bound": round(lower_bound, 4),
            "upper_bound": round(upper_bound, 4),
            "preserved_filled": preserved,
            "total_grids": len(new_grid),
        })


    async def _contract_grid(self, symbol: str, volatility: float = None):
        current_grid = self._grids.get(symbol, [])
        if not current_grid:
            await self._build_grid(symbol)
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        # P13: 网格重建冷却检查 - 防止高频重建导致无法成交
        last_rebuild = self._grid_rebuild_cooldown.get(symbol, 0)
        if time.time() - last_rebuild < self._grid_rebuild_cooldown_seconds:
            return  # 冷却中，跳过本次调整

        # P13: 空网格处理 — 低波动环境下重建是死循环，应等待波动率回升或适配间距
        filled_count = sum(1 for g in current_grid if g.get("filled") in (True, "pending"))
        if filled_count == 0:
            avg_spacing_pct = self._safe_avg_spacing(current_grid, current_price)

            # 低波动 + 0 filled: 重建相同间距的网格是死循环
            # 正确行为：(1) 适配间距到波动率，或 (2) 保持挂单等待波动率回升
            if volatility is not None and volatility < avg_spacing_pct:
                # 波动率 < 间距 → 价格无法触及网格层 → 不重建，保持挂单靠时间换空间
                # 仅当 futility cooldown 过期后允许 P13-adapt 重建（间距适配到 vol*0.8）
                futile_count = getattr(self, '_futile_rebuild_count', {}).get(symbol, 0)
                if futile_count >= getattr(self, '_futile_rebuild_threshold', 3):
                    # 已多次尝试重建仍为 0 filled → 尝试适配间距
                    target_spacing = max(0.005, volatility * 0.8)
                    logger.info(
                        f"P13-adapt: Grid {symbol} empty after {futile_count} futile rebuilds, "
                        f"adapting spacing to volatility: {avg_spacing_pct:.2%} → {target_spacing:.2%} "
                        f"(vol={volatility:.2%})"
                    )
                    if not self._check_rebuild_rate_limit(symbol):
                        return
                    self._grid_rebuild_cooldown[symbol] = time.time()
                    self._record_rebuild(symbol, futile=True)
                    await self._build_grid(symbol, current_price=current_price, target_spacing_pct=target_spacing)
                    return
                else:
                    # 首次/第二次检测到空网格 → 保持挂单，等待波动率回升
                    logger.debug(
                        f"P13-wait: Grid {symbol} empty but volatility {volatility:.2%} < spacing {avg_spacing_pct:.2%}, "
                        f"keeping orders and waiting for volatility pickup (futile_count={futile_count})"
                    )
                    return

            # 波动率 >= 间距 或 波动率未知 → 可能是价格偏离网格中心，允许重建
            if not self._check_rebuild_rate_limit(symbol):
                return
            logger.debug(f"P13: Grid {symbol} empty (0 filled), rebuilding at current price {current_price:.4f}")
            self._grid_rebuild_cooldown[symbol] = time.time()
            self._record_rebuild(symbol, futile=True)
            # P14: 传入当前价格避免使用过期缓存ticker
            await self._rebuild_stale_grid(symbol, current_price=current_price)
            return

        avg_spacing_pct = self._safe_avg_spacing(current_grid, current_price)

        # P16: 网格价格全部相同时(零间距)，avg_spacing_pct=0导致范围塌缩
        # 收缩零间距网格无意义，直接重建
        if avg_spacing_pct < 0.001:
            if not self._check_rebuild_rate_limit(symbol):
                return
            logger.warning(
                f"P16: Grid {symbol} has zero spacing, "
                f"rebuilding instead of contracting (price={current_price:.4f})"
            )
            self._grid_rebuild_cooldown[symbol] = time.time()
            self._record_rebuild(symbol, futile=True)
            await self._build_grid(symbol, current_price=current_price)
            return

        # P13: 最小网格间距保护 - 防止过度收缩导致价格偏离
        MIN_RANGE_PCT = 0.05  # 最小范围5% (相对于当前价格)

        # P13: 基于波动率的网格范围自适应 - 高波动扩大范围，低波动缩小范围
        atr = self._get_fresh_atr(symbol, 0)
        if atr > 0 and current_price > 0:
            atr_pct = atr / current_price
            # ATR越大，网格范围越大；但限制在 [MIN_RANGE_PCT, 0.15] 之间
            vol_adjusted_range = max(MIN_RANGE_PCT, min(0.15, atr_pct * 3))
            # P0-2: 收缩必须遵守 min_grid_spacing 下限，防止 *0.8 长期收缩跌破盈利阈值
            contracted_spacing_pct = max(self._min_grid_spacing, avg_spacing_pct * 0.8, vol_adjusted_range / len(current_grid))
        else:
            contracted_spacing_pct = max(self._min_grid_spacing, avg_spacing_pct * 0.8, MIN_RANGE_PCT / len(current_grid))
        if not math.isfinite(contracted_spacing_pct) or contracted_spacing_pct <= 0:
            contracted_spacing_pct = self._min_grid_spacing

        grid_count = len(current_grid)
        half_grids = grid_count // 2

        upper_bound = current_price * (1 + contracted_spacing_pct * half_grids)
        lower_bound = current_price * (1 - contracted_spacing_pct * half_grids)

        # P13: 检查当前价格是否在收缩后的范围内
        # 如果价格已经偏离网格中心太远，直接重建而非收缩
        stale_count = self._grid_stale_count.get(symbol, 0)
        if stale_count >= 5 and current_price > 0:
            logger.warning(
                f"P13: Grid {symbol} stale count {stale_count}, "
                f"rebuilding instead of contracting (price={current_price:.4f})"
            )
            self._grid_stale_count[symbol] = 0
            # P14: 传入当前价格避免使用过期缓存ticker
            await self._rebuild_stale_grid(symbol, current_price=current_price)
            return

        # P13: 确保价格在新范围内（至少靠近边界）
        if current_price < lower_bound * 0.95 or current_price > upper_bound * 1.05:
            logger.warning(
                f"P13: Grid {symbol} price {current_price:.4f} outside contracted range "
                f"[{lower_bound:.4f}, {upper_bound:.4f}], rebuilding instead"
            )
            # P14: 传入当前价格避免使用过期缓存ticker
            await self._rebuild_stale_grid(symbol, current_price=current_price)
            return

        prices = np.linspace(lower_bound, upper_bound, grid_count)

        # P0: 渐进式调整——保留已存在的网格状态
        existing_by_price = {}
        for g in current_grid:
            existing_by_price[g["price"]] = g

        price_tolerance = (prices[-1] - prices[0]) / grid_count * 0.3

        new_grid = []
        for i, price in enumerate(prices):
            rounded_price = await asyncio.to_thread(self.okx_client.round_price_to_tick, symbol, price)
            side = "buy" if (self._long_only or i < half_grids) else "sell"  # P0-1: long_only 禁止 sell 层

            # 查找匹配的已有网格（价格在容差范围内）
            matched = None
            for ep, eg in existing_by_price.items():
                if abs(ep - rounded_price) <= price_tolerance:
                    matched = eg
                    break

            if matched and matched.get("filled") in (True, "pending"):
                # 保留已成交/pending状态的网格
                matched["layer"] = abs(i - half_grids)
                matched["side"] = side
                if "density_factor" not in matched:
                    matched["density_factor"] = self._calculate_density_factor(symbol, rounded_price, None)
                matched["adjusted_spacing"] = contracted_spacing_pct * matched.get("density_factor", 1.0)
                new_grid.append(matched)
            elif matched:
                # 已有但未成交的网格，合并保留但更新属性
                matched["layer"] = abs(i - half_grids)
                matched["side"] = side
                matched["density_factor"] = self._calculate_density_factor(symbol, rounded_price, None)
                matched["adjusted_spacing"] = contracted_spacing_pct * matched["density_factor"]
                new_grid.append(matched)
            else:
                density_factor = self._calculate_density_factor(symbol, rounded_price, None)
                new_grid.append({
                    "price": rounded_price,
                    "side": side,
                    "filled": False,
                    "layer": abs(i - half_grids),
                    "quantity": 0,
                    "density_factor": density_factor,
                    "adjusted_spacing": contracted_spacing_pct * density_factor
                })

        self._grids[symbol] = new_grid
        # P16: 更新实际网格间距，防止_trigger_grid_order使用过期间距导致0.0000%误判
        self._actual_grid_spacing[symbol] = contracted_spacing_pct
        preserved = sum(1 for g in new_grid if g.get("filled") in (True, "pending"))
        logger.debug(f"Grid contracted for {symbol}: spacing x0.8, range [{lower_bound:.4f}, {upper_bound:.4f}], preserved {preserved} filled/pending")

        # 生产级：记录生命周期事件
        self._log_coin_lifecycle_event(symbol, "grid_contracted", {
            "lower_bound": round(lower_bound, 4),
            "upper_bound": round(upper_bound, 4),
            "preserved_filled": preserved,
            "total_grids": len(new_grid),
        })




    async def _adjust_grid_count(self, symbol: str, target_count: int):
        """调整网格数量"""
        grids = self._grids.get(symbol, [])
        if not grids:
            return

        ticker = await self.okx_client.get_ticker_async(symbol)
        if not ticker:
            return

        current_price = float(ticker["last"])

        avg_spacing = self._safe_avg_spacing(grids, current_price)

        # P0-2: 调整网格数量时同样遵守 min_grid_spacing 下限，防止生成过密网格
        avg_spacing = max(self._min_grid_spacing, avg_spacing)

        half_grids = target_count // 2
        upper_bound = current_price * (1 + avg_spacing * half_grids)
        lower_bound = current_price * (1 - avg_spacing * half_grids)

        lower_bound = max(lower_bound, current_price * 0.5)
        upper_bound = min(upper_bound, current_price * 1.5)

        prices = np.linspace(lower_bound, upper_bound, target_count)

        new_grids = []
        for i, price in enumerate(prices):
            side = "buy" if (self._long_only or i < half_grids) else "sell"  # P0-1: long_only 禁止 sell 层

            density_factor = self._calculate_density_factor(symbol, price, None)

            new_grids.append({
                "price": await asyncio.to_thread(self.okx_client.round_price_to_tick, symbol, price),
                "side": side,
                "filled": False,
                "layer": abs(i - half_grids),
                "quantity": 0,
                "density_factor": density_factor,
                "adjusted_spacing": avg_spacing * density_factor
            })

        self._grids[symbol] = new_grids


    def cleanup_position(self, symbol: str, strategy_name: str = ""):
        """P6: 清理幽灵仓位 - 清除网格策略对该symbol的所有内部状态
        
        当订单执行器检测到51169错误（交易所无对应持仓）时调用，
        清除grid层、马丁格尔状态、趋势标记等所有相关状态。
        """
        try:
            self._ghost_close_count += 1  # ghost_close 专项 Phase 4: 观测指标
            # 清除网格层
            if symbol in self._grids:
                grid_count = len(self._grids[symbol])
                del self._grids[symbol]
                logger.info(f"Grid cleanup_position: removed {grid_count} grid layers for {symbol}")

            # 清除马丁格尔状态
            self._martingale_state.pop(symbol, None)

            # 清除趋势标记
            self._trend_mode.pop(symbol, None)

            # 清除持仓方向
            self._position_side.pop(symbol, None)
            # P33: 记录退出时间，用于冷却追踪
            self._last_exit_time[symbol] = time.time()
            # StoplossGuard: 51169 幽灵清理属于被动退出，同样计入连击
            self._record_stoploss_and_guard(symbol)

            # 清除调整时间
            self._last_adjust_time.pop(symbol, None)

            # 清除冷却记录
            self._grid_rollback_cooldown.pop(symbol, None)

            # 清除生命周期事件中的pending记录
            if symbol in self._coin_lifecycle:
                events = self._coin_lifecycle[symbol]
                # 标记最后一个事件为cleaned
                if events:
                    events[-1]["status"] = "cleaned_by_51169"

            logger.info(f"Grid cleanup_position: fully cleaned state for {symbol}")
        except Exception as e:
            logger.error(f"Grid cleanup_position failed for {symbol}: {e}")


    def _cleanup_expired_cooldowns(self, symbol: str, now: float):
        """清理已过期的冷却记录，防止内存泄漏"""
        cooldowns = self._grid_rollback_cooldown.get(symbol, {})
        if cooldowns:
            expired = [idx for idx, until in cooldowns.items() if now >= until]
            for idx in expired:
                cooldowns.pop(idx, None)
            if not cooldowns:
                self._grid_rollback_cooldown.pop(symbol, None)

        retries = self._grid_retry_count.get(symbol, {})
        if retries:
            # 清理冷却已过期且超过1小时的retry计数
            stale = []
            for idx, count in retries.items():
                if count >= 6 and symbol in self._grid_rollback_cooldown:
                    # R15: 高重试次数的如果冷却也过期了，清理掉
                    continue
                if count >= 8:
                    stale.append(idx)
            for idx in stale:
                retries.pop(idx, None)
                self._grid_retry_first_ts.get(symbol, {}).pop(idx, None)
            if not retries:
                self._grid_retry_count.pop(symbol, None)
                self._grid_retry_first_ts.pop(symbol, None)


