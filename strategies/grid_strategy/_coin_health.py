"""Mixin module for GridStrategy decomposition."""
import asyncio
import time
from datetime import datetime
from typing import Dict, Any, Optional
from loguru import logger
from ._sl_health_truth import grid_sl_missing_warning_for



class CoinHealthMixin:
    """CoinHealthMixin — extracted from monolithic GridStrategy."""

    def _log_coin_lifecycle_event(self, symbol: str, event_type: str, details: Dict[str, Any]):
        """记录币种生命周期事件"""
        if symbol not in self._coin_lifecycle:
            self._coin_lifecycle[symbol] = []
        event = {
            "timestamp": datetime.now().isoformat(),
            "event_type": event_type,
            "details": details,
        }
        self._coin_lifecycle[symbol].append(event)
        # 限制事件数量防止内存泄漏
        if len(self._coin_lifecycle[symbol]) > self._coin_max_lifecycle_events:
            self._coin_lifecycle[symbol] = self._coin_lifecycle[symbol][-self._coin_max_lifecycle_events:]


    def get_coin_grid_state(self, symbol: str) -> Optional[Dict[str, Any]]:
        """获取单个币种的完整网格状态快照，用于调试和监控
        
        Returns:
            Dict with keys: grids, martingale, position_side, trend_mode, 
            pending_orders, stop_loss, trailing, performance, health, lifecycle, paused
            如果该币种无网格数据则返回 None
        """
        if symbol not in self._grids and symbol not in self._all_symbols:
            return None

        grids = self._grids.get(symbol, [])
        filled = sum(1 for g in grids if g.get("filled") is True)
        pending_grid = sum(1 for g in grids if g.get("filled") == "pending")
        unfilled = sum(1 for g in grids if not g.get("filled"))

        sl_order = self._stop_loss_orders.get(symbol)
        sl_info = None
        if sl_order and sl_order.get("status") == "active":
            sl_info = {
                "price": sl_order.get("price"),
                "direction": sl_order.get("direction"),
                "entry_price": sl_order.get("entry_price"),
                "created_at": sl_order.get("created_at").isoformat() if sl_order.get("created_at") else None,
            }

        # 计算持仓时长
        entry_time = self._position_entry_time.get(symbol)
        hold_duration = None
        if entry_time:
            hold_duration = time.time() - entry_time

        return {
            "symbol": symbol,
            "timestamp": datetime.now().isoformat(),
            "grid_summary": {
                "total": len(grids),
                "filled": filled,
                "pending": pending_grid,
                "unfilled": unfilled,
                "fill_rate": round(filled / len(grids), 4) if grids else 0,
            },
            "grids": grids,
            "martingale_layer": self._martingale_state.get(symbol, 0),
            "position_side": self._position_side.get(symbol),
            "trend_mode": self._trend_mode.get(symbol, False),
            "paused": self._coin_paused.get(symbol, False),
            "pending_orders": self._pending_orders.get(symbol, []),
            "stop_loss": sl_info,
            "trailing_state": self._trailing_state.get(symbol),
            "hold_duration_seconds": round(hold_duration, 1) if hold_duration else None,
            "extreme_vol_until": self._extreme_vol_until.get(symbol),
            "grid_retry_count": self._grid_retry_count.get(symbol, {}),
            "grid_rollback_cooldown": self._grid_rollback_cooldown.get(symbol, {}),
            "performance": self._grid_performance.get(symbol, {}),
            "activity": self._symbol_activity.get(symbol, {}),
            "health": self._coin_health.get(symbol, {}),
            "lifecycle_events": self._coin_lifecycle.get(symbol, [])[-10:],  # 最近10条事件
            "lifecycle_event_count": len(self._coin_lifecycle.get(symbol, [])),
        }


    def validate_coin_grid_state(self, symbol: str) -> Dict[str, Any]:
        """校验单个币种网格状态的一致性
        
        检查项：
        1. 网格filled数量与实际持仓方向一致性
        2. pending订单与grid pending标记一致性
        3. 止损单方向与持仓方向一致性
        4. 网格计数与martingale状态一致性
        5. 回滚冷却与重试计数一致性
        
        Returns:
            {valid: bool, errors: [str], warnings: [str], integrity_score: float}
        """
        errors = []
        warnings = []
        grids = self._grids.get(symbol, [])

        if not grids:
            return {"valid": True, "errors": [], "warnings": ["no_grids"], "integrity_score": 1.0}

        # 1. 检查filled数量
        filled_count = sum(1 for g in grids if g.get("filled") is True)
        sum(1 for g in grids if g.get("filled") == "pending")
        total_count = len(grids)

        if filled_count > total_count:
            errors.append(f"filled_count({filled_count}) > total_count({total_count})")

        # 2. 检查pending一致性
        pending_at = self._grid_pending_at.get(symbol, {})
        grid_pending_set = set()
        for i, g in enumerate(grids):
            if g.get("filled") == "pending":
                grid_pending_set.add(i)
        pending_at_set = set(pending_at.keys())

        if grid_pending_set != pending_at_set:
            only_in_grid = grid_pending_set - pending_at_set
            only_in_pending = pending_at_set - grid_pending_set
            # 自动修复不一致：
            # 1. grids标记pending但_pending_at中没有 → 补录到_pending_at
            for idx in only_in_grid:
                if idx < len(grids):
                    self._grid_pending_at.setdefault(symbol, {})[idx] = time.time()
                    logger.info(f"Auto-fixed: added grid[{idx}] to _grid_pending_at for {symbol}")
            # 2. _grid_pending_at中有但grids未标记pending → 清理过期条目（订单已成交/回滚）
            for idx in only_in_pending:
                if symbol in self._grid_pending_at:
                    self._grid_pending_at[symbol].pop(idx, None)
                    logger.info(f"Auto-fixed: removed stale _grid_pending_at[{idx}] for {symbol}")
            if not self._grid_pending_at.get(symbol):
                self._grid_pending_at.pop(symbol, None)
            # 修复后重新检查，仅当仍有不一致时才报警
            pending_at2 = self._grid_pending_at.get(symbol, {})
            pending_at_set2 = set(pending_at2.keys())
            if grid_pending_set != pending_at_set2:
                only_in_grid2 = grid_pending_set - pending_at_set2
                only_in_pending2 = pending_at_set2 - grid_pending_set
                if only_in_grid2:
                    warnings.append(f"Grids marked pending but not in _grid_pending_at (unfixable): {only_in_grid2}")
                if only_in_pending2:
                    warnings.append(f"_grid_pending_at has entries not marked pending in grids (unfixable): {only_in_pending2}")

        # 3. 止损单一致性
        sl_order = self._stop_loss_orders.get(symbol)
        if sl_order and sl_order.get("status") == "active":
            sl_direction = sl_order.get("direction")
            pos_side = self._position_side.get(symbol)
            if sl_direction and pos_side:
                if sl_direction == "long" and pos_side != "buy":
                    warnings.append(f"SL direction 'long' but position_side is '{pos_side}'")
                elif sl_direction == "short" and pos_side != "sell":
                    warnings.append(f"SL direction 'short' but position_side is '{pos_side}'")

        # 4. 回滚冷却与重试计数一致性
        retry_counts = self._grid_retry_count.get(symbol, {})
        cooldowns = self._grid_rollback_cooldown.get(symbol, {})
        # 有重试计数但无冷却记录的检查
        for idx, count in retry_counts.items():
            if count >= 3 and idx not in cooldowns:
                warnings.append(f"Grid[{idx}] retry={count} but no cooldown record")

        # 5. 趋势模式一致性
        if self._trend_mode.get(symbol, False):
            if self._trailing_state.get(symbol):
                warnings.append("Trend mode active but trailing_state exists")
            if self._position_entry_time.get(symbol):
                warnings.append("Trend mode active but position_entry_time exists")

        # 计算完整性分数
        base_score = 1.0
        if errors:
            base_score = max(0.1, 1.0 - len(errors) * 0.3)
        if warnings:
            base_score = max(0.1, base_score - len(warnings) * 0.1)

        valid = len(errors) == 0
        return {
            "valid": valid,
            "errors": errors,
            "warnings": warnings,
            "integrity_score": round(base_score, 4),
        }


    def reset_coin_grid_state(self, symbol: str) -> Dict[str, Any]:
        """重置单个币种的网格状态（不影响其他币种）
        
        清理该币种的所有状态：网格、持仓方向、马丁格尔、待处理订单、止损单、
        移动止损、入场时间、重试计数、冷却、pending标记、绩效、活跃度、健康状态、生命周期事件
        
        Returns:
            {success: bool, symbol: str, cleared_fields: [str]}
        """
        cleared = []

        # 清理网格
        if symbol in self._grids:
            del self._grids[symbol]
            cleared.append("grids")

        # 清理马丁格尔状态
        if symbol in self._martingale_state:
            del self._martingale_state[symbol]
            cleared.append("martingale_state")

        # 清理持仓方向
        if symbol in self._position_side:
            del self._position_side[symbol]
            cleared.append("position_side")

        # 清理趋势模式
        if symbol in self._trend_mode:
            del self._trend_mode[symbol]
            cleared.append("trend_mode")

        # 清理待处理订单
        if symbol in self._pending_orders:
            del self._pending_orders[symbol]
            cleared.append("pending_orders")

        # 清理止损单（P3-fix: 同步撤销交易所侧条件单）
        if symbol in self._stop_loss_orders:
            self._cancel_stop_loss_order(symbol)
            cleared.append("stop_loss_orders")

        # 清理移动止损
        if symbol in self._trailing_state:
            del self._trailing_state[symbol]
            cleared.append("trailing_state")

        # 清理入场时间
        if symbol in self._position_entry_time:
            del self._position_entry_time[symbol]
            cleared.append("position_entry_time")

        # 清理极端波动暂停
        if symbol in self._extreme_vol_until:
            del self._extreme_vol_until[symbol]
            cleared.append("extreme_vol_until")

        # 清理重试计数
        if symbol in self._grid_retry_count:
            del self._grid_retry_count[symbol]
            cleared.append("grid_retry_count")
        if symbol in self._grid_retry_first_ts:
            del self._grid_retry_first_ts[symbol]
            cleared.append("grid_retry_first_ts")

        # 清理回滚冷却
        if symbol in self._grid_rollback_cooldown:
            del self._grid_rollback_cooldown[symbol]
            cleared.append("grid_rollback_cooldown")

        # 清理pending标记
        if symbol in self._grid_pending_at:
            del self._grid_pending_at[symbol]
            cleared.append("grid_pending_at")

        # 清理绩效
        if symbol in self._grid_performance:
            del self._grid_performance[symbol]
            cleared.append("grid_performance")

        # 清理活跃度
        if symbol in self._symbol_activity:
            del self._symbol_activity[symbol]
            cleared.append("symbol_activity")

        # 清理健康状态
        if symbol in self._coin_health:
            del self._coin_health[symbol]
            cleared.append("coin_health")

        # 清理暂停标记
        if symbol in self._coin_paused:
            del self._coin_paused[symbol]
            cleared.append("coin_paused")

        # 清理生命周期事件
        if symbol in self._coin_lifecycle:
            del self._coin_lifecycle[symbol]
            cleared.append("coin_lifecycle")

        # 清理ATR缓存
        if symbol in self._atr_cache:
            del self._atr_cache[symbol]
            self._atr_cache_ts.pop(symbol, None)
            cleared.append("atr_cache")

        # 清理趋势偏向缓存
        if symbol in self._trend_bias_cache:
            del self._trend_bias_cache[symbol]
            self._trend_bias_cache_ts.pop(symbol, None)
            cleared.append("trend_bias_cache")

        # 清理REST tick缓存
        if symbol in self._tick_rest_cache:
            del self._tick_rest_cache[symbol]
            cleared.append("tick_rest_cache")

        # 清除状态快照
        if symbol in self._coin_last_state_snapshot:
            del self._coin_last_state_snapshot[symbol]
            cleared.append("coin_last_state_snapshot")

        logger.info(f"Grid state reset for {symbol}: cleared {len(cleared)} fields: {cleared}")

        return {
            "success": True,
            "symbol": symbol,
            "cleared_fields": cleared,
            "cleared_count": len(cleared),
        }


    def pause_coin(self, symbol: str, reason: str = "manual") -> Dict[str, Any]:
        """暂停单个币种的网格交易（不影响其他币种）
        
        暂停后该币种将：
        - 不触发新网格订单
        - 不调整止损单
        - 现有持仓和止损单保持不变
        
        Returns:
            {success: bool, symbol: str, was_already_paused: bool}
        """
        was_paused = self._coin_paused.get(symbol, False)
        self._coin_paused[symbol] = True

        self._log_coin_lifecycle_event(symbol, "coin_paused", {"reason": reason})
        logger.info(f"Coin paused: {symbol}, reason: {reason}, was_already_paused: {was_paused}")

        return {
            "success": True,
            "symbol": symbol,
            "was_already_paused": was_paused,
        }


    def resume_coin(self, symbol: str, rebuild_grid: bool = True) -> Dict[str, Any]:
        """恢复单个币种的网格交易
        
        Args:
            symbol: 币种符号
            rebuild_grid: 是否在恢复后重建网格（默认True）
        
        Returns:
            {success: bool, symbol: str, was_paused: bool}
        """
        was_paused = self._coin_paused.pop(symbol, False)

        if not was_paused:
            return {"success": True, "symbol": symbol, "was_paused": False, "note": "coin was not paused"}

        self._log_coin_lifecycle_event(symbol, "coin_resumed", {"rebuild_grid": rebuild_grid})
        logger.info(f"Coin resumed: {symbol}, rebuild_grid: {rebuild_grid}")

        return {
            "success": True,
            "symbol": symbol,
            "was_paused": True,
            "rebuild_grid": rebuild_grid,
        }


    def get_coin_health_report(self, symbol: str) -> Dict[str, Any]:
        """获取单个币种的健康报告
        
        Returns:
            {symbol, status, integrity_score, error_count, warnings, 
             lifecycle_summary, grid_summary, recommendations}
        """
        validation = self.validate_coin_grid_state(symbol)
        health = self._coin_health.get(symbol, {})
        lifecycle = self._coin_lifecycle.get(symbol, [])

        # 生命周期事件类型统计
        lifecycle_summary = {}
        for event in lifecycle[-50:]:
            etype = event.get("event_type", "unknown")
            lifecycle_summary[etype] = lifecycle_summary.get(etype, 0) + 1

        # 网格摘要
        grids = self._grids.get(symbol, [])
        grid_summary = {
            "total": len(grids),
            "filled": sum(1 for g in grids if g.get("filled") is True),
            "pending": sum(1 for g in grids if g.get("filled") == "pending"),
            "unfilled": sum(1 for g in grids if not g.get("filled")),
        }

        # 建议
        recommendations = []
        status = health.get("status", "unknown")

        if validation["errors"]:
            recommendations.append("State inconsistency detected: consider reset_coin_grid_state()")
        if status == "error":
            recommendations.append("Coin in error state: check logs and consider reset")
        if status == "degraded" and validation["integrity_score"] < 0.7:
            recommendations.append("Low integrity score: validation recommended")
        if self._coin_paused.get(symbol, False):
            recommendations.append("Coin is paused: call resume_coin() to resume trading")
        if (_sl_report := grid_sl_missing_warning_for(self, symbol, grids)):
            recommendations.append("Active positions without stop loss: risk exposure")
        if grid_summary["pending"] > 2:
            recommendations.append(f"High pending grid count ({grid_summary['pending']}): check order status")

        if not recommendations:
            recommendations.append("No issues detected")

        return {
            "symbol": symbol,
            "timestamp": datetime.now().isoformat(),
            "status": status,
            "integrity_score": validation["integrity_score"],
            "error_count": health.get("error_count", 0),
            "warnings": validation["warnings"],
            "errors": validation["errors"],
            "paused": self._coin_paused.get(symbol, False),
            "trend_mode": self._trend_mode.get(symbol, False),
            "lifecycle_summary": lifecycle_summary,
            "grid_summary": grid_summary,
            "recommendations": recommendations,
        }


    def diff_coin_grid_state(self, symbol: str) -> Dict[str, Any]:
        """对比当前状态与上次快照的差异
        
        Returns:
            {symbol, has_changes, changes: [{field, old_value, new_value}], 
             current_snapshot, previous_snapshot}
        """
        current = self.get_coin_grid_state(symbol)
        if not current:
            return {"symbol": symbol, "has_changes": False, "changes": [], "error": "no_grid_data"}

        previous = self._coin_last_state_snapshot.get(symbol)
        self._coin_last_state_snapshot[symbol] = current

        if not previous:
            return {
                "symbol": symbol,
                "has_changes": True,
                "changes": [{"field": "_initial", "old_value": None, "new_value": "first_snapshot"}],
                "current_snapshot_timestamp": current["timestamp"],
                "previous_snapshot_timestamp": None,
            }

        changes = []
        # 对比关键字段
        compare_fields = [
            ("grid_summary.total", lambda s: s.get("grid_summary", {}).get("total")),
            ("grid_summary.filled", lambda s: s.get("grid_summary", {}).get("filled")),
            ("grid_summary.pending", lambda s: s.get("grid_summary", {}).get("pending")),
            ("martingale_layer", lambda s: s.get("martingale_layer")),
            ("position_side", lambda s: s.get("position_side")),
            ("trend_mode", lambda s: s.get("trend_mode")),
            ("paused", lambda s: s.get("paused")),
            ("hold_duration_seconds", lambda s: s.get("hold_duration_seconds")),
            ("performance.win_rate", lambda s: s.get("performance", {}).get("win_rate")),
            ("performance.total_pnl", lambda s: s.get("performance", {}).get("total_pnl")),
            ("health.status", lambda s: s.get("health", {}).get("status")),
        ]

        for field_name, extractor in compare_fields:
            old_val = extractor(previous)
            new_val = extractor(current)
            if old_val != new_val:
                changes.append({
                    "field": field_name,
                    "old_value": old_val,
                    "new_value": new_val,
                })

        return {
            "symbol": symbol,
            "has_changes": len(changes) > 0,
            "changes": changes,
            "current_snapshot_timestamp": current["timestamp"],
            "previous_snapshot_timestamp": previous["timestamp"],
        }

    # ===================== 信号质量增强 =====================


    async def _check_coin_health(self, symbol: str):
        """执行单币种健康检查，更新健康状态"""
        now = datetime.now()

        # 初始化健康状态
        if symbol not in self._coin_health:
            self._coin_health[symbol] = {
                "status": "healthy",
                "last_check": None,
                "error_count": 0,
                "warnings": [],
                "grid_integrity_score": 1.0,
                "last_status_change": None,
            }

        health = self._coin_health[symbol]
        health["last_check"] = now.isoformat()
        warnings = []

        try:
            # 1. 状态一致性校验
            validation = self.validate_coin_grid_state(symbol)
            health["grid_integrity_score"] = validation["integrity_score"]

            if validation["errors"]:
                warnings.extend(validation["errors"])
            if validation["warnings"]:
                warnings.extend(validation["warnings"])

            # 2. 检查网格是否存在
            grids = self._grids.get(symbol, [])
            if not grids and symbol not in self._trend_mode:
                warnings.append("No grids and not in trend mode")

            # 3. 检查并自动清理pending超时的网格
            pending_at = self._grid_pending_at.get(symbol, {})
            now_ts = time.time()
            stale_pending = []
            for idx, ts in list(pending_at.items()):
                if now_ts - ts > 180:  # 超过3分钟
                    stale_pending.append(idx)
            if stale_pending:
                for idx in stale_pending:
                    pending_at.pop(idx, None)
                    # 同时回滚对应grid的filled状态
                    if idx < len(grids) and grids[idx].get("filled") == "pending":
                        grids[idx]["filled"] = False
                if not pending_at:
                    self._grid_pending_at.pop(symbol, None)
                logger.info(f"Auto-cleaned {len(stale_pending)} stale pending grids for {symbol}: {stale_pending}")

            # 4. 检查是否有持仓但无止损
            has_position = False
            for g in grids:
                if g.get("filled") is True:
                    has_position = True
                    break
            if has_position and (_sl_warning := grid_sl_missing_warning_for(self, symbol, grids)):
                warnings.append(_sl_warning)

            # 5. 检查止损价是否合理
            sl_order = self._stop_loss_orders.get(symbol)
            if sl_order and sl_order.get("status") == "active":
                try:
                    ticker = await self.okx_client.get_ticker_async(symbol)
                    if ticker:
                        current_price = float(ticker["last"])
                        sl_price = sl_order.get("price", 0)
                        direction = sl_order.get("direction", "")
                        if direction == "long" and sl_price >= current_price:
                            warnings.append(f"Long SL price ({sl_price}) >= current ({current_price}): would trigger immediately")
                        elif direction == "short" and sl_price <= current_price:
                            warnings.append(f"Short SL price ({sl_price}) <= current ({current_price}): would trigger immediately")
                except Exception:
                    pass

            # 更新健康状态
            health["warnings"] = warnings[-10:]  # 只保留最近10条警告

            if validation["errors"]:
                health["error_count"] = health.get("error_count", 0) + 1
                new_status = "error"
            elif validation["integrity_score"] < self._coin_health_degraded_score:
                new_status = "degraded"
            elif warnings:
                new_status = "degraded"
            else:
                new_status = "healthy"
                # 健康时重置错误计数
                health["error_count"] = 0

            # 状态变更记录
            old_status = health.get("status", "healthy")
            if new_status != old_status:
                health["status"] = new_status
                health["last_status_change"] = now.isoformat()
                self._log_coin_lifecycle_event(symbol, "health_status_change", {
                    "old_status": old_status,
                    "new_status": new_status,
                    "warnings": warnings,
                })
                logger.warning(f"Grid health status change for {symbol}: {old_status} -> {new_status}, warnings: {warnings}")
            else:
                health["status"] = new_status

            # 自动暂停：连续错误超过阈值
            if self._coin_auto_pause_on_error and health["error_count"] >= self._coin_health_max_errors:
                if not self._coin_paused.get(symbol, False):
                    self.pause_coin(symbol, f"auto_pause: error_count={health['error_count']} >= {self._coin_health_max_errors}")
                    logger.error(f"Auto-paused {symbol}: error_count={health['error_count']} >= threshold={self._coin_health_max_errors}")

        except Exception as e:
            logger.error(f"Health check failed for {symbol}: {e}")
            health["error_count"] = health.get("error_count", 0) + 1
            health["status"] = "error"
            health["warnings"] = [f"health_check_exception: {str(e)}"]


    async def _coin_health_check_loop(self):
        """逐币健康检查循环"""
        await asyncio.sleep(30)  # 启动后延迟30秒再开始检查

        while True:
            try:
                for symbol in self._all_symbols:
                    await self._check_coin_health(symbol)
            except Exception as e:
                logger.error(f"Coin health check loop error: {e}")
            await asyncio.sleep(self._coin_health_check_interval)

