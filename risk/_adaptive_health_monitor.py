"""AdaptiveHealthMonitorMixin（从 risk/adaptive_controller.py 提取）：仅依赖 self.* 状态，
由 AdaptiveController.__init__ 初始化，不单独实例化。"""
import asyncio
import uuid
from datetime import datetime
from typing import Any, Tuple
import numpy as np
from loguru import logger

from kernel.manual_override_scope import protected_symbols
from kernel.spot_holdings import (
    fetch_spot_holdings,
    filter_spot_ghost_groups,
    is_spot_ghost_key,
)
from risk.manual_margin_snapshot import (
    invalidate_manual_margin_snapshot,
    publish_manual_margin_snapshot,
)
from risk.p7_4_adoption import plan_unmanaged_adoption, read_managed_symbols


class AdaptiveHealthMonitorMixin:

    # ===================== 健康监控 =====================

    async def _health_monitor_loop(self):
        """账户和系统健康监控循环"""
        while True:
            try:
                self._reset_daily_risk_counters()
                await self._check_account_health()
                await self._check_system_health()
                await self._check_position_consistency()
                self._persist_risk_budget_state()
                self._health_status["last_check"] = datetime.now().isoformat()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Health monitor error: {e}")
            await asyncio.sleep(self._health_check_interval)

    async def _check_account_health(self):
        """检查账户健康状态"""
        try:
            account_info = await asyncio.to_thread(self.okx_client.get_account_info)
            if not account_info:
                self._health_status["account"] = "unreachable"
                await self._alert("account_unreachable", "无法获取账户信息", "critical")
                return

            account = self.okx_client._parse_account_info(account_info)
            if account is None:
                self._health_status["account"] = "unreachable"
                await self._alert("account_unreachable", "账户信息解析失败", "critical")
                return

            try:
                equity = float(account.total_equity)
            except (TypeError, ValueError):
                equity = None

            # fail-closed：无法确认账户权益时按不可达处理并告警，不进入后续健康判定
            if equity is None or not np.isfinite(equity) or equity <= 0:
                self._health_status["account"] = "unreachable"
                await self._alert("account_invalid_equity", "账户权益异常或为零，健康检查中止", "critical")
                return

            try:
                initial_capital = float(self.config["trading"].get("total_capital", 100))
            except (TypeError, ValueError):
                initial_capital = 100.0

            # 更新 ProfitOptimizer 权益
            if equity > 0:
                self.profit_optimizer.update_equity(equity)

            # 回撤检查
            stats = self.profit_optimizer.get_stats()
            drawdown, drawdown_source = self._get_authoritative_drawdown(
                equity, stats.get("drawdown", 0)
            )
            try:
                max_dd = float(self.config["trading"].get("max_drawdown", 0.12))
            except (TypeError, ValueError):
                max_dd = 0.12

            if drawdown > max_dd:
                self._health_status["account"] = "critical"
                await self._alert(
                    "max_drawdown",
                    f"最大回撤 {drawdown:.1%} 超过阈值 {max_dd:.1%} ({drawdown_source})",
                    "critical",
                )
                await self._emergency_drawdown_protection(drawdown)
            elif drawdown > max_dd * 0.7:
                self._health_status["account"] = "warning"
                await self._alert(
                    "drawdown_warning",
                    f"回撤 {drawdown:.1%} 接近阈值 {max_dd:.1%} ({drawdown_source})",
                    "warning",
                )
            else:
                self._health_status["account"] = "healthy"

            # 每日亏损检查 —— P0: 仅检查负值（亏损），abs()会导致正盈利也触警
            daily_pnl = self._calc_daily_loss()
            try:
                daily_max = float(self.config["trading"].get("daily_max_loss", 0.04))
            except (TypeError, ValueError):
                daily_max = 0.04
            if daily_pnl < -initial_capital * daily_max:
                await self._alert("daily_loss_limit", f"当日亏损 {daily_pnl:.2f} 超过阈值", "warning")

            # 保证金使用率：85% warning；>95% 才视为强平风险 CRITICAL（单仓维持保证金率由 global_risk 负责）
            # 注意：这是账户级使用率
            margin_rate = getattr(account, "margin_rate", None)
            try:
                margin_rate = float(margin_rate) if margin_rate is not None else None
            except (TypeError, ValueError):
                margin_rate = None
            if margin_rate is not None and np.isfinite(margin_rate):
                if margin_rate > 0.95:
                    await self._alert("high_margin_usage", f"保证金使用率过高: {margin_rate:.2%}", "critical")
                elif margin_rate > 0.85:
                    await self._alert("high_margin_usage", f"保证金使用率偏高: {margin_rate:.2%}", "warning")
            else:
                logger.warning("Margin rate unavailable/invalid, skipping margin usage check")

            # 权益异常检测：对比OKX权益变化与数据库已实现PnL
            await self._check_equity_anomaly(equity)

        except Exception as e:
            logger.error(f"Account health check failed: {e}")
            self._health_status["account"] = "unreachable"

    def _get_authoritative_drawdown(
        self, account_equity: float, optimizer_drawdown: Any
    ) -> Tuple[float, str]:
        """Prefer a matching EquityMonitor drawdown over an incomparable optimizer peak."""
        fallback = 0.0
        try:
            fallback = float(optimizer_drawdown) if optimizer_drawdown is not None else 0.0
        except (TypeError, ValueError):
            pass
        if not np.isfinite(fallback) or fallback < 0:
            fallback = 0.0

        if self._equity_monitor is None:
            return fallback, "profit_optimizer"

        try:
            status = self._equity_monitor.get_equity_status()
            monitored_equity = float(status.get("current_equity", 0) or 0)
            monitored_drawdown = float(status.get("max_drawdown_pct", 0) or 0)
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug(f"EquityMonitor drawdown unavailable: {exc}")
            return fallback, "profit_optimizer"

        if (
            not np.isfinite(monitored_equity)
            or monitored_equity <= 0
            or not np.isfinite(monitored_drawdown)
            or monitored_drawdown < 0
        ):
            return fallback, "profit_optimizer"

        if abs(monitored_equity - account_equity) > max(1.0, abs(account_equity) * 0.02):
            logger.warning(
                "EquityMonitor snapshot differs from account equity "
                "(monitor={:.2f}, account={:.2f}); using ProfitOptimizer drawdown",
                monitored_equity,
                account_equity,
            )
            return fallback, "profit_optimizer"

        return monitored_drawdown, "equity_monitor"

    async def _check_equity_anomaly(self, current_equity: float):
        """检测权益异常：对比实际权益变化和数据库记录的PnL"""
        try:
            now = datetime.now()
            self._equity_history.append({
                "timestamp": now,
                "equity": current_equity
            })
            if len(self._equity_history) > 100:
                self._equity_history = self._equity_history[-100:]

            # 至少有2个数据点才检测
            if len(self._equity_history) < 2:
                return

            # 计算这段时间的实际权益变化
            first_equity = self._equity_history[0]["equity"]
            actual_change = current_equity - first_equity

            # 计算数据库记录的已实现PnL（从同一时间段开始）
            start_time = self._equity_history[0]["timestamp"]
            all_trades = self.sqlite_storage.get_trade_records(limit=200)
            db_realized_pnl = 0.0
            for t in all_trades:
                if t.get("status") == "closed" and (t.get("pnl") or 0) != 0:
                    ct = t.get("close_time")
                    if ct and hasattr(ct, "timestamp"):
                        if ct.timestamp() >= start_time.timestamp():
                            db_realized_pnl += (t.get("pnl") or 0.0)

            # r180：扣除窗口内已登记外部资金流（入金/出金，折叠去重），避免把充值算作权益异常
            external_flow_total = 0.0
            try:
                mon = getattr(self, "_equity_monitor", None)
                flows = getattr(mon, "_recent_external_flows", None) if mon is not None else None
                if flows:
                    collapse = getattr(mon, "_collapse_duplicate_flows", None)
                    entries = collapse(list(flows)) if callable(collapse) else list(flows)
                    for f in entries:
                        ts = f.get("timestamp") if isinstance(f, dict) else None
                        if isinstance(ts, str):
                            ts = datetime.fromisoformat(ts)
                        if isinstance(ts, datetime) and ts.timestamp() >= start_time.timestamp():
                            external_flow_total += float(f.get("amount") or 0.0)
            except (TypeError, ValueError, AttributeError) as flow_err:
                logger.debug(f"External flow adjustment skipped: {flow_err}")
                external_flow_total = 0.0
            effective_change = actual_change - external_flow_total
            # 偏差 = (实际变化 - 外部资金流) - 已实现PnL；正常仅手续费误差
            deviation = abs(effective_change - db_realized_pnl)
            deviation_pct = deviation / first_equity if first_equity > 0 else 0

            if deviation_pct > 0.05:  # 偏差超过5%
                await self._alert(
                    "equity_mismatch",
                    f"权益偏差过大: 实际变化 {effective_change:+.2f}（权益 {actual_change:+.2f}, "
                    f"外部资金 {external_flow_total:+.2f}）, 数据库已实现 {db_realized_pnl:+.2f}, "
                    f"偏差 {deviation:.2f} ({deviation_pct:.1%})",
                    "warning"
                )
                logger.warning(f"Equity anomaly detected: actual={effective_change:+.4f}, "
                               f"ext_flow={external_flow_total:+.4f}, db_pnl={db_realized_pnl:+.4f}, "
                               f"deviation={deviation:.4f} ({deviation_pct:.1%})")
        except Exception as e:
            logger.error(f"Equity anomaly check failed: {e}")

    def _calc_daily_loss(self) -> float:
        """计算当日盈亏"""
        try:
            today = datetime.now().date()
            closed_trades = self.sqlite_storage.get_trade_records(limit=200)
            daily_pnl = 0.0
            for t in closed_trades:
                if t.get("status") == "closed":
                    ct = t.get("close_time")
                    if ct and hasattr(ct, "date"):
                        if ct.date() == today:
                            daily_pnl += (t.get("pnl") or 0.0)
            return daily_pnl
        except Exception:
            return 0.0

    async def _check_system_health(self):
        """检查系统组件健康状态"""
        checks = {}

        # SQLite
        try:
            checks["sqlite"] = self.sqlite_storage.health_check()
        except Exception:
            checks["sqlite"] = False

        # OKX API
        try:
            ticker = await self.okx_client.get_ticker_async("BTC-USDT-SWAP")
            rest_ticker_available = ticker is not None
            public_ws_available = False
            public_ws_status = getattr(
                self.okx_client, "is_ws_public_connected", None
            )
            if callable(public_ws_status):
                public_ws_available = bool(public_ws_status())
            checks["okx_api"] = rest_ticker_available or public_ws_available
            if public_ws_available and not rest_ticker_available:
                logger.info(
                    "OKX REST ticker unavailable; accepting active public WebSocket "
                    "as market-data health evidence"
                )
        except Exception:
            checks["okx_api"] = False

        # 策略状态
        for strategy_name in self._get_enabled_strategy_names():
            strategy_cfg = self.config["strategies"].get(strategy_name, {})
            enabled = strategy_cfg.get("enabled", True)
            checks[f"strategy_{strategy_name}"] = "enabled" if enabled else "disabled"
            self._health_status["strategies"][strategy_name] = {
                "enabled": enabled,
                "allocation": self._dynamic_allocations.get(strategy_name, 0)
            }

        all_healthy = all(v for k, v in checks.items() if isinstance(v, bool))
        self._health_status["system"] = "healthy" if all_healthy else "degraded"

        if not checks.get("okx_api", False):
            await self._alert("okx_api_down", "OKX API 无法访问", "critical")
        if not checks.get("sqlite", False):
            await self._alert("sqlite_down", "SQLite 数据库异常", "critical")

    async def _filter_spot_verified_ghosts(self, ghosts: list,
                                           db_positions: dict) -> list:
        """按钱包现金余额复核现货幽灵仓，只保留确实无持币者（fail-closed）。
        /account/positions 不含现货；核验不出来（余额查询失败、宽限期）一律不判死。"""
        if not any(is_spot_ghost_key(key) for key in ghosts):
            return ghosts
        holdings = await asyncio.to_thread(fetch_spot_holdings, self.okx_client)
        kept = filter_spot_ghost_groups({key: [db_positions[key]] for key in ghosts
                                        if key in db_positions}, holdings)
        dropped = len(ghosts) - len(kept)
        if dropped:
            logger.info(f"P7-4: {dropped} spot ghost position(s) kept open by cash balance check")
        return list(kept)

    async def _check_position_consistency(self):
        """检查持仓一致性（对账）"""
        try:
            checked_query = getattr(self.okx_client, "get_positions_checked", None)
            positions = (
                await asyncio.to_thread(checked_query)
                if callable(checked_query)
                else await asyncio.to_thread(self.okx_client.get_positions)
            )
            if positions is None:
                invalidate_manual_margin_snapshot(self)  # #233：看不见持仓就作废快照，旧值不能替失败那轮占用作证
                logger.error("Position consistency check aborted: exchange position query failed")
                return

            db_open = self.sqlite_storage.get_trade_records_by_status("open")

            # P7-4 fail-closed：「空结果 + 存在 open 记录」视为查询失败跳过（历史 2026-09-15 SOL/XRP 误 ghost_close）。
            if not positions and db_open:
                invalidate_manual_margin_snapshot(self)
                logger.warning(
                    f"P7-4: get_positions returned empty while {len(db_open)} open record(s) "
                    "exist in DB; skipping reconciliation (suspected API failure, "
                    "not real empty positions) to avoid ghost_close false-positive"
                )
                return

            okx_positions = {}
            for pos_data in positions:
                pos = self.okx_client._parse_position(pos_data)
                if pos and abs(pos.quantity) > 0:
                    key = f"{pos.symbol}:{pos.side}"
                    okx_positions[key] = pos

            db_positions = {}
            managed_position_keys = {
                type(self)._position_record_key(rec)
                for rec in db_open
                if type(self)._is_managed_position_record(rec)
            }
            for rec in db_open:
                key = type(self)._position_record_key(rec)
                if (
                    type(self)._is_sync_placeholder_record(rec)
                    and key in managed_position_keys
                ):
                    self.sqlite_storage.update_trade_record(rec.get("id"), {
                        "status": "closed",
                        "close_time": datetime.now().isoformat(),
                        "exit_reason": "superseded_sync_placeholder",
                    })
                    logger.info( "Closed sync placeholder {} after managed record took ownership of {}", rec.get("id"),
                        key,
                    )
                    continue
                db_positions[key] = rec

            # 检测幽灵持仓（数据库有但OKX没有）
            ghosts = [k for k in db_positions if k not in okx_positions]
            ghosts = await self._filter_spot_verified_ghosts(ghosts, db_positions)
            if ghosts:
                logger.warning(f"Found {len(ghosts)} ghost positions: {ghosts}")
                for g in ghosts:
                    rec = db_positions[g]
                    # 幽灵仓不写 pnl（留 NULL），交 PnLReconciler 用 OKX 平仓账单权威回填
                    updates = {
                        "status": "closed",
                        "close_time": datetime.now().isoformat(),
                        "exit_reason": "ghost_close",
                    }
                    self.sqlite_storage.update_trade_record(rec.get("id"), updates)
                logger.info(f"Cleaned {len(ghosts)} ghost positions")

            # 归属优先（#116 D5）：手动开单不补 sync 行、不进孤儿保护单；判据见 risk/p7_4_adoption.py
            plan = plan_unmanaged_adoption(okx_positions, db_positions,
                                           managed_symbols=read_managed_symbols(self),
                                           protected=protected_symbols())

            # #233：手动仓不造 sync 行（#116 D5）但占的保证金是真钱；空计划也发布＝本轮确认无外部占用
            publish_manual_margin_snapshot(self, plan.manual_margin)

            # Re-check protective stop for existing sync orphan positions every cycle.
            for key in plan.stop_recheck:
                record = db_positions[key]
                await self._place_orphan_stop_loss(
                    okx_positions[key],
                    position_token=str(record.get("id") or key),
                    position_created_at=record.get("create_time"),
                )

            # 检测丢失持仓（OKX有但数据库没有）
            for key in plan.skipped_managed:
                logger.info(
                    f"P7-4: skip sync placeholder for {key} (managed by strategy, "
                    "awaiting self-recovery to avoid duplicate open records)"
                )
            if plan.to_sync:
                logger.info(f"Found {len(plan.to_sync)} positions to sync into DB: {plan.to_sync}")
                # P7-4: 自动同步交易所持仓到数据库
                for m in plan.to_sync:
                    pos = okx_positions[m]
                    position_token = str(uuid.uuid4())
                    position_created_at = datetime.now()
                    try:
                        saved = self.sqlite_storage.save_trade_record({
                            "id": position_token,
                            "symbol": pos.symbol,
                            "side": pos.side,
                            "price": pos.avg_cost,
                            # 一致口径：pos.quantity 为合约张数，须转成币数写入（与 trades/order_executor 对齐）
                            "quantity": await asyncio.to_thread(self.okx_client.contracts_to_coins, pos.symbol, abs(pos.quantity)),
                            "leverage": pos.leverage,
                            # 漏写 margin 会使 strategy_usage 分母为 0、资金效率恒 0.0 掩盖失真
                            "margin": getattr(pos, "margin", 0.0),
                            "create_time": position_created_at,
                            "status": "open",
                            "strategy_name": "sync",
                            "pnl": 0,
                            "pnl_percent": 0,
                        })
                        if saved:
                            logger.info(f"P7-4: Synced missing position {m} to DB")
                        else:
                            logger.critical(
                                f"P7-4: Could not persist orphan position {m}; "
                                "still attempting protective stop placement"
                            )
                        # 措施6: 为 sync 孤儿仓自动挂保护性止损，防止无保护放大亏损
                        await self._place_orphan_stop_loss(
                            pos,
                            position_token=position_token,
                            position_created_at=position_created_at,
                        )
                    except Exception as sync_err:
                        logger.warning(f"P7-4: Failed to sync missing position {m}: {sync_err}")

        except Exception as e:
            logger.error(f"Position consistency check failed: {e}")
