"""P2-1 / M3：GridStrategy 的决策核 Adapter 混入。

Adapter（本模块）取外部状态 → 组装 ctx → 调纯核 `decision_core.evaluate` → 写回补丁 →
调执行层 `_trigger_grid_order`。开关 `strategies.grid.decision_core_enabled`：
False（默认）走 `_process_tick_legacy`，True 走 `_process_tick_via_decision_core`。
单独成文件是为满足复杂度冻结门禁（存量文件行数不得增加）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from loguru import logger

from core.models import TickData

from .decision_core import evaluate as evaluate_grid_decision
from .decision_types import (
    CapitalSnapshot,
    GridDecision,
    GridDecisionConfig,
    GridDecisionContext,
    GridLayerState,
    MinuteRebound,
    QualityInputs,
    TickSnapshot,
    TrendBias,
    UnifiedTrendDetail,
)


class DecisionCoreAdapterMixin:
    """把决策核接到 GridStrategy 上的适配层（无判定逻辑）。"""

    def _init_grid_wiring(self, grid_cfg: dict) -> None:
        """读取决策核开关（默认关闭 = 原路径，可一键回滚），并初始化下单发布状态。"""
        self._decision_core_enabled = bool(grid_cfg.get("decision_core_enabled", False))
        self._last_publish_ok: dict = {}
        if self._decision_core_enabled:
            logger.info("Grid decision core ENABLED (decision_core_enabled=true)")

    def _mark_pending_if_published(self, symbol: str, grid_index: int) -> None:
        """只有下单真正发布成功才置 pending；被拒绝的层级保持可触发，等待下一 tick 重试。"""
        if not self._last_publish_ok.get(symbol, False):
            return
        grids = self._grids.get(symbol, [])
        if 0 <= grid_index < len(grids):
            grids[grid_index]["filled"] = "pending"
            self._grid_pending_at.setdefault(symbol, {})[grid_index] = time.time()

    def _refresh_risk_hour_flags(self) -> None:
        """P32 时段风险分级（外部时钟，属 Adapter 职责，两条路径共用）。"""
        utc_hour = time.gmtime().tm_hour
        HIGH_RISK_HOURS = {0, 4, 8, 11, 13, 17, 20, 22}  # 高风险：提高信号质量门槛
        MEDIUM_RISK_HOURS = {1, 2, 15, 16, 21}            # 中风险：降仓50%

        if utc_hour in HIGH_RISK_HOURS:
            # R4: 高风险时段门槛从 0.25 降至 0.10，避免叠加后阈值过高过滤掉大量信号
            self._high_risk_quality_margin = 0.10
            self._medium_risk_reduce = False
        elif utc_hour in MEDIUM_RISK_HOURS:
            self._high_risk_quality_margin = 0.0
            self._medium_risk_reduce = True
        else:
            self._high_risk_quality_margin = 0.0
            self._medium_risk_reduce = False

    def _warn_stale_market_data(self, symbol: str) -> None:
        """P0-1 陈旧行情告警（5 分钟限频，两条路径共用）。"""
        _last_warn = self._stale_data_warned_at.get(symbol, 0.0)
        if time.time() - _last_warn <= 300:
            return
        _info = self._market_data_freshness.get(symbol, {})
        _age_min = (time.time() - _info.get("latest_bar_ts", 0.0) / 1000.0) / 60.0
        logger.warning(
            f"P0-1: Grid {symbol} 市场数据陈旧（最新 1H K线为 {_age_min:.0f} 分钟前），"
            f"暂停开新仓等待数据恢复"
        )
        self._stale_data_warned_at[symbol] = time.time()

    # ───────────────────────── 配置 / 快照 ─────────────────────────
    def _build_decision_config(self) -> GridDecisionConfig:
        """把运行期参数映射为决策核配置（每次重建，支持热更新即时生效）。"""
        return GridDecisionConfig(
            min_signal_quality=float(self._min_signal_quality),
            sell_signal_quality_cap=float(self._sell_signal_quality_cap),
            buy_threshold_floor=float(self._buy_threshold_floor),
            directional_bias_enabled=bool(self._directional_bias_enabled),
            directional_bias_strength=float(self._directional_bias_strength),
            directional_bias_penalty=float(self._directional_bias_penalty),
            directional_bias_relief=float(self._directional_bias_relief),
            minute_rebound_threshold=float(self._minute_rebound_threshold),
            taker_fee_rate=float(
                self.config.get("trading", {}).get("taker_fee_rate", 0.0005) or 0.0005
            ),
        )

    @staticmethod
    def _grid_fill_state(raw: Any) -> str:
        """线上 filled 取值（False / "pending" / True）→ 核的快照语义（"" / "pending" / "filled"）。"""
        if raw is True or raw == "filled":
            return "filled"
        if raw == "pending":
            return "pending"
        return ""

    def _snapshot_grid_layers(self, symbol: str) -> tuple:
        """只读快照：网格层 + 重试/冷却计数（核内不写回，故全部转成不可变结构）。"""
        grids = self._grids.get(symbol, [])
        retry_counts = self._grid_retry_count.get(symbol, {})
        retry_first = self._grid_retry_first_ts.get(symbol, {})
        cooldowns = self._grid_rollback_cooldown.get(symbol, {})
        layers = []
        for index, grid in enumerate(grids):
            layers.append(
                GridLayerState(
                    index=index,
                    price=float(grid.get("price", 0.0) or 0.0),
                    side=str(grid.get("side", "") or ""),
                    filled=self._grid_fill_state(grid.get("filled")),
                    retry_count=int(retry_counts.get(index, 0) or 0),
                    retry_first_ms=int(float(retry_first.get(index, 0) or 0) * 1000),
                    rollback_cooldown_until_ms=int(float(cooldowns.get(index, 0) or 0) * 1000),
                )
            )
        return tuple(layers)

    def _build_decision_context(
        self,
        symbol: str,
        tick: TickData,
        price: float,
        last_price: float,
        daily_loss_limit_hit: bool,
        market_data_stale: bool,
    ) -> GridDecisionContext:
        """把策略运行期状态压成不可变 ctx（Adapter 唯一职责：取数 + 组装）。"""
        now_ms = int(time.time() * 1000)
        price = float(price or 0.0)

        bias = self._get_fresh_trend_bias(symbol)
        trend_bias = None
        if bias:
            trend_bias = TrendBias(
                direction=int(bias.get("direction", 0) or 0),
                strength=float(bias.get("strength", 0.0) or 0.0),
                ts_ms=now_ms,
            )

        detail = self._get_unified_trend_detail(symbol)
        unified_trend = None
        if detail:
            try:
                unified_trend = UnifiedTrendDetail(
                    direction=float(detail.get("direction", 0.0) or 0.0),
                    adx_strength=float(detail.get("adx_strength", 0.0) or 0.0),
                )
            except (TypeError, ValueError):
                unified_trend = None

        cached_metrics = self._minute_rebound_cache.get(symbol) or {}
        metrics = cached_metrics.get("metrics") or {}
        minute_rebound = None
        if metrics:
            minute_rebound = MinuteRebound(
                rise=float(metrics.get("rise", 0.0) or 0.0),
                drop=float(metrics.get("drop", 0.0) or 0.0),
            )

        bid = float(getattr(tick, "bid_price", 0.0) or 0.0)
        ask = float(getattr(tick, "ask_price", 0.0) or 0.0)
        spread_pct = (ask - bid) / price if (bid > 0 and ask > 0 and price > 0) else None

        # 与线上取数口径一致：交易历史只存 quantity，取到的 volume 恒为 0
        recent_volumes = tuple(
            float(item.get("volume", 0.0) or 0.0)
            for item in self._trade_history.get(symbol, [])[-5:]
        )

        until = float(self._extreme_vol_until.get(symbol, 0.0) or 0.0)
        return GridDecisionContext(
            now_ms=now_ms,
            symbol=symbol,
            tick=TickSnapshot(
                price=price,
                bid=bid,
                ask=ask,
                bid_volume=float(getattr(tick, "bid_volume", 0.0) or 0.0),
                ask_volume=float(getattr(tick, "ask_volume", 0.0) or 0.0),
                volume=float(getattr(tick, "volume", 0.0) or 0.0),
                ts_ms=now_ms,
            ),
            last_tick_price=float(last_price or 0.0),
            layers=self._snapshot_grid_layers(symbol),
            atr_1h=float(self._get_fresh_atr(symbol, 0.0) or 0.0),
            actual_grid_spacing=float(self._actual_grid_spacing.get(symbol, 0.0) or 0.0),
            trend_bias=trend_bias,
            unified_trend=unified_trend,
            quality=QualityInputs(
                vol_24h=float(getattr(tick, "volume", 0.0) or 0.0),
                recent_trade_volumes=recent_volumes,
                spread_pct=spread_pct,
                market_state_known=True,
                extreme_vol_active=bool(until and time.time() < until),
            ),
            minute_rebound=minute_rebound,
            pending_count=len(self._grid_pending_at.get(symbol, {})),
            capital=CapitalSnapshot(
                daily_pnl=float(getattr(self, "_daily_pnl", 0.0) or 0.0),
                relaxation=float(self._get_signal_relaxation() or 0.0),
            ),
            side_circuit_broken=(
                self._is_side_circuit_broken(symbol, "buy"),
                self._is_side_circuit_broken(symbol, "sell"),
            ),
            risk_hour_margin=float(self._high_risk_quality_margin or 0.0),
            long_only=bool(self._long_only),
            stale_count=int(self._grid_stale_count.get(symbol, 0) or 0),
            paused=False,
            extreme_vol_until_ms=int(until * 1000) if until else 0,
            daily_loss_limit_hit=daily_loss_limit_hit,
            market_data_stale=market_data_stale,
        )

    # ───────────────────────── 写回 / 执行 ─────────────────────────
    def _apply_decision_patch(self, symbol: str, decision: GridDecision) -> None:
        """把核返回的状态补丁写回策略（写回权归 Adapter，核本身无副作用）。"""
        patch = decision.state_patch

        for index in patch.reset_retry:
            self._grid_retry_count.get(symbol, {}).pop(index, None)
            self._grid_retry_first_ts.get(symbol, {}).pop(index, None)

        if patch.reset_stale_count:
            self._grid_stale_count[symbol] = 0
        elif patch.increment_stale_count:
            self._grid_stale_count[symbol] = int(self._grid_stale_count.get(symbol, 0) or 0) + 1

        if patch.rebuild_suggested:
            self._schedule_core_rebuild(symbol)

    def _schedule_core_rebuild(self, symbol: str) -> None:
        """网格价严重偏离时的重建（冷却 + 频率限制复用既有实现）。"""
        now = time.time()
        last_rebuild = self._grid_rebuild_cooldown.get(symbol, 0)
        if now - last_rebuild < self._grid_rebuild_cooldown_seconds:
            return
        if not self._check_rebuild_rate_limit(symbol):
            return
        self._grid_stale_count[symbol] = 0
        self._record_rebuild(symbol)
        price = self._last_tick_price.get(symbol, 0) or None
        asyncio.create_task(self._rebuild_stale_grid(symbol, current_price=price))

    async def _process_tick_via_decision_core(self, symbol: str) -> bool:
        """M3 新路径：构造 ctx → 调纯决策核 → 执行意图。"""
        if self._coin_paused.get(symbol, False):
            return False

        until = self._extreme_vol_until.get(symbol)
        if until:
            if time.time() < until:
                return False
            del self._extreme_vol_until[symbol]
            logger.info(f"Extreme volatility pause expired for {symbol}, resuming grid trading")

        self._refresh_risk_hour_flags()

        tick = self.redis_cache.get_tick(symbol, max_age_seconds=15.0)
        from_ws = True
        if not tick:
            tick = await self._get_tick_rest(symbol)
            from_ws = False
            if not tick:
                return False

        price = float(tick.price or 0.0)
        last_price = float(self._last_tick_price.get(symbol, 0) or 0.0)

        # 运行状态判定留在 Adapter（读进程内时间戳/流水），核只接收布尔结论
        daily_loss_limit_hit = not self._check_daily_loss_limit()
        market_data_stale = not self._is_market_data_fresh(symbol)
        if market_data_stale:
            self._warn_stale_market_data(symbol)

        ctx = self._build_decision_context(
            symbol, tick, price, last_price, daily_loss_limit_hit, market_data_stale
        )
        decision = evaluate_grid_decision(ctx, self._build_decision_config())

        # 写回状态（先写补丁，再执行意图，最后写 last_tick_price，与旧路径时序一致）
        self._apply_decision_patch(symbol, decision)
        if decision.blocked_reason:
            logger.debug(
                f"Grid {symbol}: decision core blocked ({decision.blocked_reason}) "
                f"price={price:.4f}"
            )

        for intent in decision.intents:
            self._last_publish_ok[symbol] = False
            await self._trigger_grid_order(
                symbol,
                intent.side,
                intent.grid_price,
                intent.layer,
                grid_index=intent.grid_index,
                quality_score=intent.quality,
            )
            self._mark_pending_if_published(symbol, intent.grid_index)

        if decision.state_patch.last_tick_price is not None:
            self._last_tick_price[symbol] = decision.state_patch.last_tick_price
        return from_ws
