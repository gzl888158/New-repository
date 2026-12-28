"""Retry logic, reconciliation loops, manual override, orphan handling, stop loss recovery."""
import asyncio
import json
import os
import time
from datetime import datetime
from typing import Any, Dict

from loguru import logger

from ._enums import RetryableError
from ._fill_gate import PENDING_FILL
from ._r294_orphan_policy import is_manual_protected_orphan, record_protected_orphan
from kernel.manual_override_scope import (
    guard_skip_receipt, is_protected_symbol, set_protected_symbols)
from kernel.manual_override_visibility import audit_load, report_findings
from kernel.position_scope import normalize_side, position_key

class ReconciliationMixin:
    """Retry logic, reconciliation loops, manual override, orphan handling, stop loss recovery."""

    async def _retry_order(self, order_data: Dict[str, Any], attempt: int = 0,
                             error_type: RetryableError = None):
            """生产级重试：指数退避 + 随机抖动 + 错误分类（迭代替代递归，防栈溢出）"""
            order_id = order_data.get("order_id", "")
            current_attempt = attempt
            current_error = error_type

            while current_attempt < self._max_retry_attempts:
                # 计算指数退避延迟
                delay = self._calculate_backoff_delay(current_attempt, current_error)
                # P0-全局限频：叠加滑动窗口限流延迟，防止并发重试集中打爆 API
                rate_wait = await self._acquire_retry_rate_slot()
                total_delay = delay + rate_wait
                logger.info(
                    f"Retrying order in {total_delay:.1f}s (attempt {current_attempt}/{self._max_retry_attempts}, "
                    f"symbol={order_data.get('symbol')}, error_type={current_error.value if current_error else 'unknown'}"
                    f"{', rate_limited=+' + f'{rate_wait:.1f}s' if rate_wait > 0 else ''})"
                )
                await asyncio.sleep(total_delay)

                try:
                    await self._execute_order(order_data)
                    return
                except Exception as e:
                    current_error = self._classify_error("", str(e))
                    current_attempt += 1

            logger.error(
                f"Order failed after {self._max_retry_attempts} attempts "
                f"(symbol={order_data.get('symbol')}, type={order_data.get('signal_type')})"
            )
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
    async def _reconciliation_loop(self):
            while True:
                try:
                    await self._reconcile_positions()
                    await asyncio.sleep(self.config["execution"]["reconciliation_interval"])
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Loop error in _reconciliation_loop: {e}")
                    if self._alert_manager:
                        try:
                            await self._alert_manager.send_alert(
                                alert_type="system_error",
                                message=f"持仓对账循环异常（持仓状态可能偏离）: {e}",
                                severity="CRITICAL",
                                symbol="SYSTEM",
                                metadata={"loop": "_reconciliation_loop", "error": str(e)},
                            )
                        except Exception as e:
                            logger.error(f"Reconciliation loop critical alert failed: {e}")
                    await asyncio.sleep(5)
    async def _reconcile_positions(self):
            try:
                positions = await asyncio.to_thread(self._get_positions_checked)
                if positions is None:
                    logger.error(
                        "Position reconciliation aborted: exchange position query failed; "
                        "no local records will be changed"
                    )
                    return
                # 构建 OKX 实际持仓键集合，用于检测数据库中的幽灵持仓
                okx_pos_keys = set()
                okx_pos_map = {}
                for pos_data in positions:
                    position = self.okx_client._parse_position(pos_data)
                    if position is None:
                        logger.error(
                            "Position reconciliation aborted: exchange position record "
                            "could not be parsed"
                        )
                        return
                    if position and abs(position.quantity) > 0:
                        self.redis_cache.set_position(position)
                        self.sqlite_storage.save_position_history({
                            "id": f"{position.symbol}:{position.side}:{datetime.now().isoformat()}",
                            "symbol": position.symbol,
                            "side": position.side,
                            "quantity": position.quantity,
                            "avg_cost": position.avg_cost,
                            "mark_price": position.mark_price,
                            "unrealized_pnl": position.unrealized_pnl,
                            "margin": position.margin,
                            "leverage": position.leverage,
                            "timestamp": position.timestamp
                        })
                        key = position_key(position.symbol, position.side, position.quantity)
                        okx_pos_keys.add(key)
                        okx_pos_map[key] = position

                # 兜底规则：检测框架外持仓（交易所存在、本地无真实策略管理）
                # 历史事故：2026-08-22 TRUMP-USDT-SWAP 手动空单(strategy=unknown)绕过风控被强平亏损 832 USDT
                # 覆盖漏洞修复：P7-4 对账会把框架外持仓 sync 进 DB(strategy_name="sync"/signal_type="unknown")，
                # 原先"仅无 open 记录才算 orphan"的判断被绕过，导致 sync 占位记录逃过兜底告警。
                # 反向修复：grid 重启后其持仓的 open 记录也会被 sync 污染，若按上面规则一律判 orphan，
                # 会把 grid 自身持仓误判为框架外并登记 manual_override，导致 grid 失去持仓归属。
                # 因此先识别策略（如 grid）主动管理的 symbol，跳过 orphan 判定，交由后续恢复逻辑按 grid 归属。
                managed_symbols = self._get_managed_position_symbols()
                orphan_positions = []
                for key, position in okx_pos_map.items():
                    symbol = position.symbol
                    if key in self._manual_override_positions:
                        continue  # 手动开单白名单：已显式归属 manual_override，跳过 orphan 判定
                    if symbol in self._position_strategy_map:
                        continue  # 已有策略管理，正常
                    if symbol in managed_symbols:
                        continue  # 策略主动管理（如 grid），非框架外 orphan，交由恢复逻辑归属

                    open_records = []
                    try:
                        open_records = self.sqlite_storage.get_all_open_records(symbol) or []
                    except Exception as e:
                        logger.debug(f"Open records query failed for {symbol} during orphan check: {e}")
                        open_records = []

                    managed = False
                    for rec in open_records:
                        strat = (rec.get("strategy_name") or "").strip().lower()
                        sig = (rec.get("signal_type") or "").strip().lower()
                        if strat not in ("", "sync", "unknown") and sig != "unknown":
                            managed = True
                            break

                    if not managed:
                        orphan_positions.append(position)

                if orphan_positions:
                    await self._handle_orphan_positions(orphan_positions)
                    for position in orphan_positions:
                        okx_pos_map.pop(
                            position_key(position.symbol, position.side, position.quantity), None)

                # 幽灵持仓清理（含 O2 挂单在途过滤）已拆至 _ghost_cleanup.py，避免本函数继续膨胀
                await self._cleanup_ghost_positions(positions, okx_pos_keys)

                # P0-C: 使用异步账户查询避免阻塞事件循环
                account_info = await self.okx_client.get_account_info_async()
                if account_info:
                    account = self.okx_client._parse_account_info(account_info)
                    self.redis_cache.set_account_info(account)
                    self.sqlite_storage.save_account_history({
                        "id": datetime.now().isoformat(),
                        "total_equity": account.total_equity,
                        "available_balance": account.available_balance,
                        "used_margin": account.used_margin,
                        "unrealized_pnl": account.unrealized_pnl,
                        "margin_rate": account.margin_rate,
                        "timestamp": account.timestamp
                    })

                logger.debug("Position reconciliation completed")

                # P2: 重启后恢复止损单 - 为已有持仓补注册止损管理器
                await self._recover_stop_losses_after_restart(okx_pos_map)

            except Exception as e:
                logger.error(f"Reconciliation failed: {e}")

    def _load_manual_override_positions(self):
            """加载手动开单白名单（显式归属 strategy=manual_override），并做启动期可见性审计（#117）。

            这份表是「非自己下的单不撤不改不碰」的唯一数据源；读不到它不会报错，只会让系统
            安静地把用户手动仓当框架外孤儿处置，所以加载结果必须无条件过一遍判据并落日志。
            """
            raw, error = None, ""
            try:
                if os.path.exists(self._manual_override_file):
                    with open(self._manual_override_file, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        self._manual_override_positions = self._normalize_override_keys(raw)
                        if getattr(self, "_override_merged_groups", None):
                            # #121 自愈：合并结果落盘，改写前留固定名备份（数据无损可回溯）
                            try:
                                import shutil
                                shutil.copy2(self._manual_override_file,
                                             self._manual_override_file + ".bak_pre_merge")
                            except Exception as e:
                                logger.warning(f"#121 豁免表备份失败（仍继续合并持久化）: {e}")
                            self._save_manual_override_positions()
                            logger.warning(
                                f"#121 豁免表碰撞已合并并持久化: {self._override_merged_groups}"
                                "（下次加载不再碰撞）")
            except Exception as e:
                error = str(e)
                logger.warning(f"加载手动开单白名单失败: {e}")
                self._manual_override_positions = {}
            report_findings(audit_load(path=self._manual_override_file, raw=raw, error=error,
                                       entries=getattr(self, "_manual_override_positions", None)))
            exec_cfg = (getattr(self, "config", None) or {}).get("execution", {}) or {}
            if isinstance(exec_cfg, dict) and exec_cfg.get("orphan_position_auto_close"):
                logger.warning(
                    "orphan_position_auto_close=true：未登记的框架外持仓将被自动市价平仓；"
                    "手动开单白名单（is_protected_symbol）优先豁免、受保护 symbol 永不被自动平仓（r179/P1-d）")

    def _normalize_override_keys(self, raw: Dict[str, Any]) -> Dict[str, Any]:
            """载入时重键：#81 归一化未生效的窗口可能落下 `:net` 这类无方向键，
            它们与实查键永不相交，白名单会静默失效——按 symbol/qty 还原后自愈。

            #121：归一到同一个键的两条登记不得 last-wins——qty 大者作生效记录
            （零数量多是 `:net` 占位预登记），双方原始键都写进 merged_keys 并留
            CRITICAL 痕迹；碰撞组记入 self._override_merged_groups 供加载方自愈落盘。
            """
            out: Dict[str, Any] = {}
            orig_texts: Dict[str, str] = {}
            self._override_merged_groups = []
            for key, val in (raw or {}).items():
                entry = val if isinstance(val, dict) else {}
                text = str(key or "")
                new_key = position_key(
                    entry.get("symbol") or text.split(":")[0],
                    entry.get("side") or text.rsplit(":", 1)[-1],
                    entry.get("qty", 0),
                )
                if new_key != text:
                    logger.warning(f"手动开单白名单键归一: {text} -> {new_key}")
                if new_key in out:
                    loser = out[new_key]
                    winner, fallen = ((val, loser)
                                      if self._ovr_qty(val) >= self._ovr_qty(loser)
                                      else (loser, val))
                    texts = {text, orig_texts[new_key]}
                    for side in (winner, fallen):
                        if isinstance(side, dict):
                            texts.update(str(t) for t in (side.get("merged_keys") or []))
                    if isinstance(winner, dict):
                        winner = {**winner, "merged_keys": sorted(texts)}
                    out[new_key] = winner
                    self._override_merged_groups.append(sorted(texts))
                    logger.critical(
                        f"#121 豁免表键碰撞已合并不再静默覆盖: {new_key} <- {sorted(texts)}"
                        f"（生效记录 qty={self._ovr_qty(winner)}，另一方保留于 merged_keys）"
                    )
                else:
                    out[new_key] = val
                orig_texts[new_key] = text
            return out

    @staticmethod
    def _ovr_qty(entry: Any) -> float:
        try:
            return float(entry.get("qty") or 0) if isinstance(entry, dict) else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _save_manual_override_positions(self):
            """持久化手动开单白名单。"""
            try:
                os.makedirs(os.path.dirname(self._manual_override_file), exist_ok=True)
                tmp = self._manual_override_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._manual_override_positions, f, indent=2, ensure_ascii=False, default=str)
                os.replace(tmp, self._manual_override_file)
            except Exception as e:
                logger.warning(f"保存手动开单白名单失败: {e}")

    def get_manual_override_symbols(self) -> set:
            """返回手动开单白名单涉及的 symbol 集合，供 L3 风控跳过自动减仓/平仓。

            白名单 key 形如 `{symbol}:{side}`，这里提取去重后的 symbol，供 L3 按 symbol 粒度豁免。
            """
            symbols = set()
            for key, val in (self._manual_override_positions or {}).items():
                sym = None
                if isinstance(val, dict):
                    sym = val.get("symbol")
                if not sym:
                    # 兼容 key 本身为 `symbol:side` 的历史格式
                    sym = (key or "").split(":")[0]
                if sym:
                    symbols.add(sym)
            return symbols

    async def _handle_orphan_positions(self, orphan_positions):
            """兜底规则：检测到框架外持仓(strategy=unknown/sync)时立即告警 + 可选自动平仓。

            历史事故：2026-08-22 一笔 TRUMP-USDT-SWAP 手动空单(strategy=unknown)绕过了
            RiskGate，最终被强平亏损 832 USDT。此方法对交易所存在、但本地无真实策略管理
            （含被 P7-4 对账 sync 成 strategy="sync"/signal_type="unknown" 的占位记录）
            的持仓兜底拦截，避免再次失控。
            """
            auto_close = bool(self.config.get("execution", {}).get("orphan_position_auto_close", False))
            for position in orphan_positions:
                symbol = position.symbol
                # 方向先归一再落键：净持仓 posSide="net" 既拼不出可命中的白名单键，
                # 也不能作为 close_position 的 posSide 实参（#81）
                side = normalize_side(position.side, position.quantity, symbol)
                qty = position.quantity
                key = position_key(symbol, side, qty)

                # 已登记的手动开单跳过，避免每个对账周期重复告警
                if key in self._manual_override_positions:
                    continue
                if is_manual_protected_orphan(symbol):
                    record_protected_orphan(self, symbol, side, qty)
                    continue

                msg = (
                    f"检测到框架外持仓 {symbol} {side} qty={qty}，"
                    f"不属于任何已注册策略(strategy=unknown)，存在失控风险"
                )
                logger.error(msg)

                # 持久化风险事件（修复 risk_events 审计缺口）
                try:
                    self.sqlite_storage.save_risk_event({
                        "id": f"orphan_{symbol}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
                        "event_type": "orphan_position",
                        "severity": "CRITICAL",
                        "message": msg,
                        "symbol": symbol,
                        "timestamp": datetime.now(),
                    })
                except Exception as e:
                    logger.debug(f"save_risk_event failed for {symbol}: {e}")

                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            "orphan_position", msg, severity="CRITICAL", symbol=symbol
                        )
                    except Exception as e:
                        logger.debug(f"orphan alert failed for {symbol}: {e}")

                # 可选自动平仓
                if auto_close:
                    # r179/P1-d：白名单归属复核——受保护 symbol 绝不自动平仓（发布集合为唯一判据）
                    if is_protected_symbol(symbol, "框架外持仓自动平仓"):
                        guard_skip_receipt(symbol, "框架外持仓自动平仓")
                        continue
                    try:
                        result = await asyncio.to_thread(self.okx_client.close_position, symbol, side)
                        if result and result.get("success"):
                            logger.info(f"框架外持仓 {symbol} {side} 已自动平仓")
                        else:
                            err = (result or {}).get("error", "unknown")
                            logger.error(f"框架外持仓 {symbol} 自动平仓失败: {err}")
                    except Exception as e:
                        logger.error(f"框架外持仓 {symbol} 自动平仓异常: {e}")
                else:
                    # 不平仓：显式归属为手动开单（manual_override），避免后续对账重复告警/误判
                    self._manual_override_positions[key] = {
                        "symbol": symbol,
                        "side": side,
                        "qty": qty,
                        "strategy": "manual_override",
                        "registered_at": datetime.now().isoformat(),
                        "note": "框架外持仓，自动平仓已关闭，登记待人工确认",
                    }
                    await asyncio.to_thread(self._save_manual_override_positions)
                    # 立即发布豁免：scheduler 每轮才同步一次豁免表（5s），窗口内已排队的减仓单会把这个刚登记的仓当普通持仓平掉
                    set_protected_symbols(self.get_manual_override_symbols())
                    logger.warning( f"框架外持仓 {symbol} {side} 未自动平仓，已登记为手动开单白名单（manual_override），待人工确认" )

    async def _recover_stop_losses_after_restart(self, okx_pos_map: Dict[str, Any]):
            """P2: 为本轮对账看到的、尚未注册的持仓补挂止损管理器

            `_position_strategy_map`/`_stop_managers` 里没有的持仓（重启后为空、或运行期
            新出现的外部/遗留仓）在这里注册，后续的 `_dynamic_stop_loss_loop` 才会为它挂止损。

            名字里的 "after_restart" 只是最初的使用场景。实盘调用点在
            `_perform_reconciliation` 里，每个对账周期都跑一次（2026-11-20 全天 2376 轮
            命中白名单分支），真正的"重启恢复"只是 `recovered_count > 0` 的那几轮。
            方法名保留（4 个单测按它寻址），语义以本段为准。
            """
            if not okx_pos_map:
                return

            recovered_count = 0
            # #183: 白名单跳过每轮都会命中同一批 symbol，逐轮 INFO 会把"真补挂了止损"
            # 的证据淹掉（实盘今日 2376 条跳过 vs 0 条补注册）。每个 (symbol, side) 只报一次。
            skip_latched = self.__dict__.setdefault("_sl_skip_latched", set())
            for _key, position in okx_pos_map.items():
                symbol = position.symbol
                if symbol in self._position_strategy_map:
                    continue  # 已有注册，跳过
                if _key in self._manual_override_positions:
                    # 手动开单白名单：本系统没下过这单，不得认成自家策略仓补挂止损
                    # （历史事故 2026-11-16：用户手动 AZTEC 多单被默认归属 grid，随后被 reduceOnly 平）
                    _latch_key = f"{symbol}|{position.side}"
                    if _latch_key not in skip_latched:
                        skip_latched.add(_latch_key)
                        logger.info(
                            f"P2: 跳过 {symbol} {position.side} 的止损注册——手动开单白名单持仓"
                            f"（本进程内该标的只报一次，后续周期降级为 debug）"
                        )
                    else:
                        logger.debug(f"P2: 继续跳过 {symbol} {position.side} 止损注册（白名单）")
                    continue

                # 确定策略名称：优先从数据库查询，其次默认 grid。
                # 关键修复：DB open 记录可能被 P7-4 污染为 strategy_name="sync"/"unknown"（占位），
                # 直接采用会把 grid 持仓错误注册为 sync，导致 grid 失去持仓归属（重启孤儿化根因）。
                # 遍历全部 open 记录，取「最新的一条真实策略记录」；仅当全是占位/空时回退到 grid。
                strategy_name = "grid"
                try:
                    open_records = self.sqlite_storage.get_all_open_records(symbol) or []
                    for rec in open_records:
                        raw = (rec.get("strategy_name") or "").strip().lower()
                        if raw not in ("", "sync", "unknown"):
                            strategy_name = raw
                            break
                except Exception as e:
                    logger.debug(f"Open records strategy lookup failed: {e}")

                # 注册到止损管理器
                sm = self._stop_managers.get(strategy_name) or self._stop_managers.get("default")
                if sm and symbol:
                    pos_side = position.side  # 'long' or 'short'
                    entry_price = float(position.avg_cost) if position.avg_cost > 0 else float(position.mark_price)
                    pos_qty_contracts = abs(float(position.quantity))
                    pos_qty_coins = await asyncio.to_thread(self.okx_client.contracts_to_coins, symbol, pos_qty_contracts)
                    sm.init_position_stop(symbol, entry_price, pos_side, pos_qty_coins)
                    self._position_strategy_map[symbol] = strategy_name
                    self._position_entry_time[symbol] = datetime.now()
                    recovered_count += 1
                    logger.info(f"P2: Recovered stop loss registration for {symbol} {pos_side} "
                               f"qty={pos_qty_coins:.4f} entry={entry_price:.4f} strategy={strategy_name}")

            if recovered_count > 0:
                # #183: 这条才是"真动了手"的证据，措辞不再声称只发生在重启后。
                logger.info(f"P2: 本轮对账补注册止损 {recovered_count} 个持仓")

    async def _order_tracking_loop(self):
            stale_check_counter = 0
            state_recon_counter = 0
            metrics_export_counter = 0
            while True:
                try:
                    await self._track_active_orders()
                    self._cleanup_partial_fill_tracker()

                    # P0-僵尸订单清理：每60秒检查一次，取消停留>5分钟的pending订单
                    stale_check_counter += 1
                    if stale_check_counter >= 60:
                        stale_check_counter = 0
                        await self._cleanup_stale_orders()

                    # 指标导出：每60秒导出一次核心运行指标
                    metrics_export_counter += 1
                    if metrics_export_counter >= 60:
                        metrics_export_counter = 0
                        self.export_metrics()

                    # P1-跨组件状态对账：每5分钟检查OrderExecutor/PositionManager/SQLite一致性
                    state_recon_counter += 1
                    if state_recon_counter >= 300:
                        state_recon_counter = 0
                        await self._reconcile_component_states()
                        # P0-2: 锁定资金对账（内部跟踪 vs 交易所实际挂单保证金）
                        await self.reconcile_locked_capital()

                    # 方案A：低频全量对账补回执（fill 回执丢失根因修复，节流避免 REST 限频）
                    now = time.time()
                    if (now - self._last_fill_reconcile_ts) >= self._fill_reconcile_interval:
                        self._last_fill_reconcile_ts = now
                        await self._reconcile_fill_receipts()
                    await asyncio.sleep(1)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Loop error in _order_tracking_loop: {e}")
                    if self._alert_manager:
                        try:
                            await self._alert_manager.send_alert(
                                alert_type="system_error",
                                message=f"订单追踪循环异常（订单状态更新可能中断）: {e}",
                                severity="CRITICAL",
                                symbol="SYSTEM",
                                metadata={"loop": "_order_tracking_loop", "error": str(e)},
                            )
                        except Exception as e2:
                            logger.error(f"Order tracking loop critical alert failed: {e2}")
                    await asyncio.sleep(5)

    async def _cleanup_stale_orders(self, max_age_seconds: int = 300):
            """P0-僵尸订单清理：取消停留超过max_age_seconds的pending订单（默认5分钟）。
            P2-grid 优化：grid 策略的限价单在低波动市场需要更长时间成交，使用 10 分钟超时。
            """
            # grid 策略专属超时：低波动市场的限价单需要更长等待时间
            GRID_STRATEGY_TIMEOUT_SEC = 600  # 10 分钟
            try:
                now = datetime.now()
                stale_orders = []

                for order_id, order_info in list(self._active_orders.items()):
                    create_time = order_info.get("create_time")
                    if not create_time:
                        continue

                    age = (now - create_time).total_seconds()
                    # 按策略选择超时：grid 用 10 分钟，其他策略用传入的 max_age_seconds（默认 5 分钟）
                    strategy = order_info.get("strategy", "")
                    effective_timeout = GRID_STRATEGY_TIMEOUT_SEC if "grid" in strategy.lower() else max_age_seconds

                    if age > effective_timeout:
                        status = order_info.get("status", "")
                        # 只清理pending状态的订单（已成交/已取消的不处理）
                        if status == "pending":
                            stale_orders.append((order_id, order_info, age))

                if not stale_orders:
                    return

                logger.info(f"Found {len(stale_orders)} stale orders (>timeout pending)")

                for order_id, order_info, age in stale_orders:
                    symbol = order_info.get("symbol", "")
                    exchange_order_id = order_info.get("exchange_order_id", "")

                    try:
                        # 查询交易所订单状态
                        order_details = await asyncio.wait_for(
                            asyncio.to_thread(
                                self.okx_client.get_order_details,
                                symbol, exchange_order_id
                            ),
                            timeout=self._exchange_api_timeout
                        )

                        exchange_state = ""
                        if order_details:
                            exchange_state = order_details.get("state", "")

                        # 根据交易所状态决定处理策略
                        if exchange_state == "filled":
                            logger.warning(f"Stale order {order_id} actually filled on exchange, triggering fill sync")
                        elif exchange_state == "canceled":
                            logger.info(f"Stale order {order_id} already canceled on exchange, cleaning up")
                            self._unlock_order_locked_funds(exchange_order_id, symbol)
                            self._active_orders.pop(order_id, None)
                            if float(order_details.get("accFillSz", "0") or 0) > 0:
                                self._promote_pending_fill_record(exchange_order_id, float(order_details.get("accFillSz") or 0), float(order_details.get("avgPx", "0") or 0), order_info)
                            else:
                                self._close_pending_fill_record(exchange_order_id, "canceled")
                        elif exchange_state in ("live", "partially_filled"):
                            # 订单仍在交易所活跃，主动取消
                            logger.warning(f"Canceling stale order {order_id} ({symbol}, age={age:.0f}s, state={exchange_state})")
                            try:
                                cancel_result = await asyncio.wait_for(
                                    asyncio.to_thread(
                                        self.okx_client.cancel_order,
                                        symbol, exchange_order_id
                                    ),
                                    timeout=self._exchange_api_timeout
                                )
                                if cancel_result and not cancel_result.get("_failed", False):
                                    logger.info(f"Stale order {order_id} canceled successfully")
                                    self._unlock_order_locked_funds(exchange_order_id, symbol)
                                    self._active_orders.pop(order_id, None)
                                    if float(order_details.get("accFillSz", "0") or 0) > 0:
                                        self._promote_pending_fill_record(exchange_order_id, float(order_details.get("accFillSz") or 0), float(order_details.get("avgPx", "0") or 0), order_info)
                                    else:
                                        self._close_pending_fill_record(exchange_order_id, "canceled")
                                else:
                                    logger.warning(f"Failed to cancel stale order {order_id}: {cancel_result}")
                            except Exception as cancel_err:
                                logger.error(f"Error canceling stale order {order_id}: {cancel_err}")
                        else:
                            # 状态未知，保守处理：从活跃列表移除（避免无限堆积）
                            logger.warning(f"Stale order {order_id} state unknown ({exchange_state}), removing from active list")
                            self._active_orders.pop(order_id, None)

                    except Exception as query_err:
                        logger.error(f"Error checking stale order {order_id}: {query_err}")

                if stale_orders and self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            "stale_orders_cleaned",
                            f"清理了 {len(stale_orders)} 个僵尸订单（>5分钟未成交）",
                            severity="WARNING",
                            symbol="SYSTEM",
                            metadata={"count": len(stale_orders)},
                        )
                    except Exception as e:
                        logger.debug(f"Stale orders cleanup alert failed: {e}")

            except Exception as e:
                logger.error(f"Error in _cleanup_stale_orders: {e}")

    async def _reconcile_component_states(self):
            """P1-跨组件状态对账：检查OrderExecutor/PositionManager/SQLite一致性，修复漂移"""
            try:
                if not self._position_manager or not self.sqlite_storage:
                    return

                # 1. OrderExecutor活跃订单
                executor_symbols = set()
                for order_info in self._active_orders.values():
                    symbol = order_info.get("symbol", "")
                    if symbol:
                        executor_symbols.add(symbol)

                # 2. PositionManager持仓
                pm_symbols = set()
                try:
                    pm_positions = self._position_manager.get_all_positions()
                    for pos in pm_positions:
                        symbol = pos.get("symbol", "")
                        if symbol:
                            pm_symbols.add(symbol)
                except Exception as e:
                    logger.debug(f"Failed to get PositionManager positions: {e}")

                # 3. SQLite open records
                sqlite_symbols = set()
                try:
                    open_records = self.sqlite_storage.get_trade_records_by_status("open", limit=100)
                    # 未成交入场单（pending_fill）同样是「应在册」挂单，避免误报漂移并重复补记
                    open_records += self.sqlite_storage.get_trade_records_by_status(PENDING_FILL) or []
                    for rec in open_records:
                        symbol = rec.get("symbol", "")
                        if symbol:
                            sqlite_symbols.add(symbol)
                except Exception as e:
                    logger.debug(f"Failed to get SQLite open records: {e}")

                # Case 1: OrderExecutor有活跃订单，但SQLite没有open record
                executor_without_sqlite = executor_symbols - sqlite_symbols
                if executor_without_sqlite:
                    logger.warning(
                        f"State drift detected: OrderExecutor has active orders for {executor_without_sqlite} "
                        f"but SQLite has no open records"
                    )
                    # 修复：为这些symbol补记open record（从active_orders提取信息）
                    for symbol in executor_without_sqlite:
                        for order_info in self._active_orders.values():
                            if order_info.get("symbol") == symbol:
                                try:
                                    self.sqlite_storage.save_trade_record({
                                        "id": order_info.get("exchange_order_id", ""),
                                        "symbol": symbol,
                                        "strategy_name": order_info.get("strategy_name", ""),
                                        "side": order_info.get("direction", ""),
                                        "order_type": order_info.get("order_type", ""),
                                        "signal_type": order_info.get("signal_type", ""),
                                        "quantity": order_info.get("quantity", 0),
                                        "price": order_info.get("price", 0),
                                        "filled_price": order_info.get("filled_price", 0),
                                        "leverage": order_info.get("leverage", 1),
                                        "margin": order_info.get("quantity", 0) * order_info.get("price", 0) / order_info.get("leverage", 1),
                                        "pnl": 0,
                                        "pnl_percent": 0,
                                        "fees": 0,
                                        "status": "open",
                                        "create_time": order_info.get("create_time", datetime.now()),
                                        "trace_id": order_info.get("trace_id", "")
                                    })
                                    logger.info(f"Reconciled: created SQLite open record for {symbol}")
                                except Exception as save_err:
                                    logger.error(f"Failed to reconcile {symbol}: {save_err}")
                                break

                # Case 2: SQLite有open record，但OrderExecutor没有活跃订单（可能是历史遗留）
                sqlite_without_executor = sqlite_symbols - executor_symbols
                if sqlite_without_executor:
                    logger.debug(
                        f"SQLite has open records for {sqlite_without_executor} but OrderExecutor has no active orders "
                        f"(may be historical or pending fill confirmation)"
                    )
                    # 不自动修复：这些可能是正常的等待成交订单，由其他机制处理

                # Case 3: PositionManager有持仓，但SQLite没有open record（可能是外部交易）
                pm_without_sqlite = pm_symbols - sqlite_symbols
                if pm_without_sqlite:
                    logger.warning(
                        f"State drift detected: PositionManager has positions for {pm_without_sqlite} "
                        f"but SQLite has no open records (possible external trades)"
                    )
                    # 不自动修复：外部交易需要人工确认

                if executor_without_sqlite or pm_without_sqlite:
                    if self._alert_manager:
                        try:
                            await self._alert_manager.send_alert(
                                "state_drift_detected",
                                f"跨组件状态漂移：Executor-SQLite={len(executor_without_sqlite)}, PM-SQLite={len(pm_without_sqlite)}",
                                severity="WARNING",
                                symbol="SYSTEM",
                                metadata={
                                    "executor_without_sqlite": list(executor_without_sqlite),
                                    "pm_without_sqlite": list(pm_without_sqlite),
                                },
                            )
                        except Exception as e:
                            logger.debug(f"Component reconciliation alert failed: {e}")

            except Exception as e:
                logger.error(f"Error in _reconcile_component_states: {e}")
