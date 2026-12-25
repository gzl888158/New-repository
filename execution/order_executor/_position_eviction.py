"""Position verification, eviction, orphan cleanup, leverage, order type determination."""
import asyncio
import time
from datetime import datetime
from typing import Dict, Any, Optional, List
from loguru import logger
from utils import clock_skew
from kernel.direction_unifier import DirectionUnifier
from kernel.domain_events import EventType
from ._critical_io import critical_to_thread


class PositionEvictionMixin:
    """Position verification, eviction, orphan cleanup, leverage, order type determination."""

    async def _get_current_price(self, symbol: str, ticker: Dict[str, Any] = None) -> float:
        """获取当前价格。若提供预取 ticker 则直接复用，避免重复 API 调用。"""
        try:
            if ticker is None:
                ticker = await self.okx_client.get_ticker_async(symbol)
            if ticker:
                return float(ticker.get("last", 0) or 0)
        except Exception as e:
            logger.error(f"Failed to get current price for {symbol}: {e}")
        return 0.0

    async def _check_price_freshness(self, symbol: str, ticker: Dict[str, Any] = None) -> bool:
        """下单前价格新鲜度校验：ticker 交易所时间戳与**交易所对齐后**的时间偏差超阈值则视为过期。

        OKX ticker 返回 ts（毫秒时间戳）。网络健康时 get_ticker 缓存 ttl 2s，
        网络降级时缓存 ttl 30s，陈旧缓存会拿到与盘口严重偏离的 last 价。
        台账#362：与 ts 比的是 `utils.clock_skew.exchange_aligned_now()`（已验证时钟偏移被拨掉），
        不是裸本机时间——本机快 13 s 时裸比较会把新鲜数据判成过期，阈值本身不放宽。
        返回 False 表示价格过期，应拒绝下单；异常时 fail-closed 返回 False。
        若提供预取 ticker 则直接复用，避免重复 API 调用。
        """
        max_age = float(self.config.get("execution", {}).get("price_freshness_max_age_sec", 10.0))  # R59: 5→10s（高波动时网络延迟可达3-8s，5s fail-closed阻塞交易）
        try:
            if ticker is None:
                ticker = await self.okx_client.get_ticker_async(symbol)
            if not ticker:
                logger.warning(f"Price freshness check failed for {symbol}: no ticker")
                return False
            ts = ticker.get("ts")
            if ts is None:
                # 无 ts 字段时退化为 last 有效性检查（价格必须为正）
                try:
                    return float(ticker.get("last", 0) or 0) > 0
                except (TypeError, ValueError):
                    return False
            # 台账#362：年龄必须是「交易所时间」的年龄。本机比交易所快 13 s 时，
            # 裸 time.time() 会把 0.8 s 的新数据读成 13.8 s 并把每一笔开仓挡掉。
            # 台账#392：这把尺由 utils.clock_skew.ticker_freshness 独家提供——
            # 带符号，补偿把数据推到「未来」时退回裸比较（basis=offset_inconsistent），
            # 于是修好 OS 时钟反而不出单的自伤形态不会重演。阈值不放宽。
            fresh = clock_skew.ticker_freshness(ts, max_age_s=max_age)
            age = fresh["age_s"]
            skew_basis = fresh["basis"]
            if age is None:
                logger.warning(f"Price freshness check failed for {symbol}: no usable ts "
                               f"(clock_basis={skew_basis})")
                return False
            if age > max_age:
                logger.warning(
                    f"Price stale for {symbol}: ticker age {age:.1f}s > {max_age:.1f}s "
                    f"(raw_age={fresh['raw_age_s']:.1f}s clock_basis={skew_basis})"
                )
                return False
            return True
        except Exception as e:
            logger.error(f"Price freshness check error for {symbol}: {e}")
            return False

    async def _verify_position_exists(self, symbol: str, direction: str, pos_side: str = "") -> bool:
        """验证OKX是否真的有对应方向的持仓
        Args:
            symbol: 交易对
            direction: 订单方向 (long/short/buy/sell)
            pos_side: 持仓方向（平仓订单时必传，用于精确定位目标仓位）
        """
        try:
            positions = await critical_to_thread(self, self._get_positions_checked)
            if positions is None:
                logger.error(
                    f"Position verification unavailable for {symbol}; "
                    "treating position as unconfirmed"
                )
                return False
            # 优先使用 pos_side 精确匹配（平仓订单）
            if pos_side:
                target_side = DirectionUnifier.to_pos_side(pos_side)
            else:
                target_side = DirectionUnifier.to_pos_side(direction)
            for pos_data in positions:
                pos = self.okx_client._parse_position(pos_data)
                if pos and pos.symbol == symbol and pos.side == target_side and abs(pos.quantity) > 0:
                    return True
            return False
        except Exception as e:
            logger.error(f"Failed to verify position for {symbol}: {e}")
            return False  # 查询失败时保守返回False，不冒51169风险（与scalping strategy保持一致）

    def _get_account_info_cached(self) -> Optional[Dict[str, Any]]:
        """L4: 账户快照唯一入口 —— 订单热路径每笔至多一次 account REST（TTL 5s）。

        卫生层-5: REST 失败时仅在宽限期内返回旧缓存，超龄则 fail-closed 返回 None，
        防止保证金/权益计算使用分钟级陈旧数据导致仓位失控。
        L4 负缓存: 失败后 1 个 TTL 窗内不再重试（r133 §2.3：一笔订单多个消费点各付一次超时）。
        """
        now = time.time()
        cache = getattr(self, "_account_info_cache", None)
        cache_ts = float(getattr(self, "_account_info_cache_ts", 0) or 0)
        ttl = float(getattr(self, "_account_info_cache_ttl", 5.0) or 5.0)
        _max_stale_sec = float(getattr(self, "_account_info_cache_max_stale_sec", 60.0) or 60.0)
        if cache and (now - cache_ts) < ttl:
            return cache
        last_fail = float(getattr(self, "_account_info_last_fail_ts", 0) or 0)
        if now - last_fail < ttl:
            # L4 负缓存：失败窗内不重试，按 60s 宽限规则给旧快照或 None
            return cache if cache and (now - cache_ts) < _max_stale_sec else None
        try:
            account = self.okx_client.get_account_info()
            if account:
                self._account_info_cache = account
                self._account_info_cache_ts = now
            return account
        except Exception as e:
            self._account_info_last_fail_ts = time.time()
            logger.warning(f"Failed to fetch account info: {e}")
            # 卫生层-5: 超龄缓存 fail-closed —— 旧数据可能误导仓位计算
            if cache and (now - cache_ts) < _max_stale_sec:
                logger.debug(
                    f"Hygiene-5: account_info cache within grace period "
                    f"(age={now - cache_ts:.1f}s < {_max_stale_sec:.0f}s), using cached"
                )
                return cache
            logger.warning(
                f"Hygiene-5: account_info cache STALE "
                f"(age={now - cache_ts:.1f}s >= {_max_stale_sec:.0f}s), "
                f"fail-closed → returning None"
            )
            return None

    def _get_dynamic_max_positions(
        self, current_positions: Optional[List[Dict[str, Any]]] = None
    ) -> int:
        """P7: 基于账户权益动态调整最大并发持仓数
        
        权益越低，允许的并发持仓越少，降低风险敞口：
        - equity >= 500: 基础值
        - equity >= 200: 基础值 * 0.8
        - equity >= 100: 基础值 * 0.6
        - equity < 100:  max(8, 基础值 * 0.55)  # P14: 小账户进一步提升至8
        
        P9: 动态上限不低于当前实际持仓数，防止死锁（已有持仓>上限时无法开新仓）
        """
        base = self._max_concurrent_positions_base
        try:
            account = self._get_account_info_cached()
            if account:
                equity = float(account.get("totalEq", 0) or account.get("eq", 0))
                if equity <= 0:
                    # fail-closed：权益为 0/负时收紧并发上限，不放宽到基础值
                    return max(1, int(base * 0.55))
                if equity >= 500:
                    dynamic = base
                elif equity >= 200:
                    dynamic = max(4, int(base * 0.8))
                elif equity >= 100:
                    dynamic = max(5, int(base * 0.6))
                else:
                    # R29: 小账户(<100USDT)适度提升上限，但不超过配置的最大持仓数
                    dynamic = min(base, max(8, int(base * 0.55)))

                # P9: 防止死锁 - 动态上限不低于当前实际持仓数
                position_snapshot = current_positions
                if position_snapshot is None:
                    position_snapshot = self._get_positions_checked()
                if position_snapshot is None:
                    logger.error(
                        "Cannot confirm active positions while computing dynamic limit; "
                        "using conservative limit"
                    )
                    return max(1, int(base * 0.55))
                active_count = sum(1 for p in position_snapshot
                                 if abs(float(p.get("pos", 0) or p.get("position", 0) or 0)) > 0)
                if active_count > dynamic:
                    logger.debug(
                        f"Dynamic max adjusted: {dynamic} -> {active_count} "
                        f"(active positions > dynamic limit, preventing deadlock)"
                    )
                    dynamic = active_count

                # R29: 硬上限 — 动态值不得超过配置的最大持仓数（死锁保护除外）
                configured_max = self._max_concurrent_positions
                if dynamic > configured_max and active_count <= configured_max:
                    dynamic = configured_max

                return dynamic
        except Exception as e:
            # fail-closed：异常时保留死锁保护（上限不低于当前实际持仓数），避免静默回退导致满载保护失效
            logger.warning(f"Dynamic max positions computation failed: {e}, preserving deadlock protection")
            try:
                position_snapshot = current_positions
                if position_snapshot is None:
                    position_snapshot = self._get_positions_checked()
                if position_snapshot is None:
                    logger.warning( "Unable to confirm active positions in fallback; tightening limit" )
                    return max(1, int(base * 0.55))
                active_count = sum(1 for p in position_snapshot
                                   if abs(float(p.get("pos", 0) or p.get("position", 0) or 0)) > 0)
                return max(base, active_count)
            except Exception:
                logger.warning("Unable to count active positions in fallback, tightening limit (fail-closed)")
                return max(1, int(base * 0.55))
        return max(1, int(base * 0.55))

    async def _try_evict_low_quality_position(
        self, current_positions: list, new_symbol: str, strategy_name: str, min_confidence: float
    ) -> bool:
        """P3-2: 智能驱逐 - 满仓时检查是否有低质量持仓可替换
        
        驱逐条件（满足任一即可）：
        1. 未实现亏损 > 2% 且持仓时间 > 30分钟
        2. 网格策略持仓且当前价格已远离网格范围
        3. 同一币种已有持仓（避免同币种重复）
        
        Returns:
            True if a position was evicted (closed) to make room
        """
        try:
            if not current_positions:
                return False

            candidates = []
            now = time.time()

            for pos in current_positions:
                pos_symbol = pos.get("instId", "")
                if not pos_symbol:
                    continue

                # 跳过同币种：强制驱逐同币种再开同币种同样是零和拉锯
                if pos_symbol == new_symbol:
                    continue

                pos_qty = abs(float(pos.get("pos", 0) or pos.get("position", 0) or 0))
                if pos_qty <= 0:
                    continue

                # 计算未实现PnL
                upl = float(pos.get("upl", 0) or pos.get("unrealizedPnl", 0) or 0)
                margin = float(pos.get("margin", 0) or pos.get("imr", 0) or 0.01)
                upl_pct = upl / margin if margin > 0 else 0

                # 获取持仓时间（从entry_price缓存获取）
                entry_time = self._entry_price_cache.get(pos_symbol, {}).get("cached_at", 0)
                hold_seconds = now - entry_time if entry_time > 0 else 99999

                # 驱逐评分（越低越该被驱逐）
                score = 100.0

                # 1. 亏损持仓 - 大幅扣分
                if upl_pct < -0.02:
                    score -= 40
                elif upl_pct < -0.01:
                    score -= 20
                elif upl_pct < 0:
                    score -= 5

                # 2. 持仓时间过长但无利润 - 扣分
                if hold_seconds > 1800 and upl_pct <= 0:  # 30分钟
                    score -= 30
                elif hold_seconds > 900 and upl_pct <= 0:  # 15分钟
                    score -= 15

                # 3. 同币种已有持仓 - 跳过：驱逐同币种再开同币种是零和拉锯，纯浪费手续费
                if pos_symbol == new_symbol:
                    continue

                # 4. 盈利持仓 - 加分（不驱逐）
                if upl_pct > 0.01:
                    score += 30
                if upl_pct > 0.03:
                    score += 20

                candidates.append({
                    "symbol": pos_symbol,
                    "score": score,
                    "upl_pct": upl_pct,
                    "hold_seconds": hold_seconds,
                    "qty": pos_qty
                })

            if not candidates:
                return False

            # 按评分排序，最低分优先驱逐
            candidates.sort(key=lambda x: x["score"])
            worst = candidates[0]

            # P4-2: 提高驱逐阈值，更积极驱逐低质量持仓
            if worst["score"] >= 70:
                logger.debug(
                    f"P4-2: No low-quality position to evict (best score={worst['score']:.0f})"
                )
                return False

            # 执行驱逐：平仓低质量持仓
            logger.info(
                f"P3-2: Evicting {worst['symbol']} (score={worst['score']:.0f}, "
                f"upl={worst['upl_pct']:.2%}, hold={worst['hold_seconds']:.0f}s) "
                f"to make room for {new_symbol}"
            )

            # 获取持仓方向、价格、杠杆
            pos_side = "long"
            mark_price = 0.0
            leverage = 1
            for p in current_positions:
                if p.get("instId") == worst["symbol"]:
                    pos_side = "long" if float(p.get("pos", 0) or 0) > 0 else "short"
                    mark_price = float(p.get("markPx", 0) or p.get("avgPx", 0) or 0)
                    leverage = int(p.get("lever", 0) or 1)
                    break

            # 发送平仓信号（quantity 为币数，由 contracts_to_coins 从张数转换）
            close_qty_coins = await critical_to_thread(self, 
                self.okx_client.contracts_to_coins, worst["symbol"], worst.get("qty", 0)
            )
            close_data = {
                "symbol": worst["symbol"],
                "signal_type": "close",
                "direction": "sell" if pos_side == "long" else "buy",
                "pos_side": pos_side,
                "price": mark_price,
                "quantity": close_qty_coins,
                "leverage": leverage,
                "strategy_name": strategy_name,
                "reduce_only": True,
                "priority": 1,
                "confidence": 0.9,
                "reason": f"P3-2 eviction for {new_symbol}"
            }

            await self.execute_order(close_data)
            return True

        except Exception as e:
            logger.debug(f"P3-2: Position eviction error: {e}")
            return False

    async def _try_force_evict(
        self, current_positions: list, new_symbol: str, strategy_name: str
    ) -> bool:
        """P4-2: 强制驱逐 - 当常规驱逐失败时，强制平仓最差持仓
        
        更激进的驱逐策略：只要持仓有微小亏损或长时间无利润，就驱逐
        """
        try:
            if not current_positions:
                return False

            candidates = []
            now = time.time()

            for pos in current_positions:
                pos_symbol = pos.get("instId", "")
                if not pos_symbol:
                    continue

                pos_qty = abs(float(pos.get("pos", 0) or pos.get("position", 0) or 0))
                if pos_qty <= 0:
                    continue

                upl = float(pos.get("upl", 0) or pos.get("unrealizedPnl", 0) or 0)
                margin = float(pos.get("margin", 0) or pos.get("imr", 0) or 0.01)
                upl_pct = upl / margin if margin > 0 else 0

                entry_time = self._entry_price_cache.get(pos_symbol, {}).get("cached_at", 0)
                hold_seconds = now - entry_time if entry_time > 0 else 99999

                # P4-2: 更激进的评分
                score = 100.0

                # 亏损即扣分
                if upl_pct < -0.005:  # 0.5%亏损
                    score -= 50
                elif upl_pct < 0:
                    score -= 30

                # 持仓超过30分钟且无利润
                if hold_seconds > 1800 and upl_pct <= 0:
                    score -= 40
                elif hold_seconds > 600 and upl_pct <= 0:  # 10分钟
                    score -= 20

                # 盈利加分
                if upl_pct > 0.005:
                    score += 40

                candidates.append({
                    "symbol": pos_symbol,
                    "score": score,
                    "upl_pct": upl_pct,
                    "hold_seconds": hold_seconds,
                    "qty": pos_qty
                })

            if not candidates:
                return False

            candidates.sort(key=lambda x: x["score"])
            worst = candidates[0]

            # P4-2: 只要评分低于75就驱逐（更激进）
            if worst["score"] >= 75:
                return False

            logger.info(
                f"P4-2: Force evicting {worst['symbol']} (score={worst['score']:.0f}, "
                f"upl={worst['upl_pct']:.2%}, hold={worst['hold_seconds']:.0f}s) "
                f"to make room for {new_symbol}"
            )

            pos_side = "long"
            mark_price = 0.0
            leverage = 1
            for p in current_positions:
                if p.get("instId") == worst["symbol"]:
                    pos_side = "long" if float(p.get("pos", 0) or 0) > 0 else "short"
                    mark_price = float(p.get("markPx", 0) or p.get("avgPx", 0) or 0)
                    leverage = int(p.get("lever", 0) or 1)
                    break

            close_qty_coins = await critical_to_thread(self, 
                self.okx_client.contracts_to_coins, worst["symbol"], worst.get("qty", 0)
            )
            close_data = {
                "symbol": worst["symbol"],
                "signal_type": "close",
                "direction": "sell" if pos_side == "long" else "buy",
                "pos_side": pos_side,
                "price": mark_price,
                "quantity": close_qty_coins,
                "leverage": leverage,
                "strategy_name": strategy_name,
                "reduce_only": True,
                "priority": 1,
                "confidence": 0.9,
                "reason": f"P4-2 force eviction for {new_symbol}"
            }

            await self.execute_order(close_data)
            return True

        except Exception as e:
            logger.debug(f"P4-2: Force eviction error: {e}")
            return False

    async def _cleanup_orphaned_position(self, symbol: str, strategy_name: str):
        """清理孤儿持仓：通知策略更新内部状态 + 清理数据库open记录 + 清除止损挂单标记"""
        try:
            # 0. 清除防重复触发标记
            self._stop_pending.discard(f"{symbol}:long")
            self._stop_pending.discard(f"{symbol}:short")

            # 1. 通知所有注册的策略清理回调
            for callback in self._position_cleanup_callbacks:
                try:
                    callback(symbol, strategy_name)
                except Exception as e:
                    logger.error(f"Position cleanup callback error: {e}")

            # 2. 清理数据库中的open记录（标记为closed，pnl 交由对账器校正，避免写 0 假数据）
            cleaned_record_ids: List[str] = []
            open_records = self.sqlite_storage.get_trade_records_by_status("open", limit=100)
            for rec in open_records:
                if rec.get("symbol") == symbol and rec.get("strategy_name") == strategy_name:
                    self.sqlite_storage.update_trade_record(
                        rec["id"],
                        {
                            "status": "closed",
                            "close_time": datetime.now().isoformat(),
                            "exit_reason": "orphaned_cleanup",
                        }
                    )
                    cleaned_record_ids.append(rec["id"])
                    logger.info(f"Cleaned orphaned DB record: {symbol} {strategy_name} (id={rec['id'][:16]}...)")

            # 3. 清理内部止损状态
            for sm in self._stop_managers.values():
                sm.remove_position(symbol)
            self._position_strategy_map.pop(symbol, None)
            self._position_entry_time.pop(symbol, None)

            # 4. 清理trade_journal中的open持仓
            journal_cleaned = False
            journal = self._trade_journal
            if journal and symbol in journal._open_positions:
                # r245: use the journal helper so a closed_unsettled lifecycle
                # snapshot is persisted before the in-memory snapshot is removed.
                # Legacy lightweight journal test doubles may not implement it;
                # cleanup/event delivery must still complete (fail-open for the
                # auxiliary snapshot, never leave the original open entry stuck).
                marker = getattr(journal, "mark_position_closed", None)
                if callable(marker):
                    try:
                        marker(symbol, strategy_name, reason="orphaned_cleanup")
                    except Exception as exc:
                        logger.warning(f"r245 cleanup snapshot skipped for {symbol}: {exc}")
                journal._open_positions.pop(symbol, None)
                journal_cleaned = symbol not in journal._open_positions
                if journal_cleaned:
                    logger.info(f"Cleaned trade_journal position: {symbol}")

            # 5. P1-6: 对账漂移事件化（账本 open 记录 vs 交易所持仓不一致），供事件溯源与漂移统计
            if cleaned_record_ids or journal_cleaned:
                self._publish_event(EventType.RISK_EVENT, {
                    "risk_type": "reconciliation_drift",
                    "severity": "warning",
                    "source": "position_orphan_cleanup",
                    "symbol": symbol,
                    "strategy": strategy_name,
                    "cleaned_record_ids": cleaned_record_ids,
                    "trade_journal_cleaned": journal_cleaned,
                    "exit_reason": "orphaned_cleanup",
                    "timestamp": datetime.now().isoformat(),
                })

        except Exception as e:
            logger.error(f"Failed to cleanup orphaned position for {symbol}: {e}")

    def handle_position_removal(self, symbol: str, side: str):
        """PositionManager 回调：持仓被移除时触发清理（手动平仓/同步删除）。
        查找 strategy_name 后调度 _cleanup_orphaned_position。"""
        try:
            # 从 trade_records 查找该 symbol 最近的 strategy_name
            strategy_name = ""
            open_records = self.sqlite_storage.get_trade_records_by_status("open", limit=50)
            for rec in open_records:
                if rec.get("symbol") == symbol:
                    strategy_name = rec.get("strategy_name", "")
                    break
            if not strategy_name:
                # fallback: 从全部记录（含已关闭）查找最近一条
                all_records = self.sqlite_storage.get_trade_records(limit=200)
                for rec in all_records:
                    if rec.get("symbol") == symbol:
                        strategy_name = rec.get("strategy_name", "")
                        break
            logger.info(f"Position removal event: {symbol} {side}, strategy={strategy_name}")
            # 调度异步清理（回调是同步的，需要用事件循环调度）
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    # A2: 通过 _spawn_background 存引用并挂异常回调，防裸 create_task 被 GC
                    self._spawn_background(
                        self._cleanup_orphaned_position(symbol, strategy_name),
                        name=f"cleanup_orphaned_{symbol}",
                    )
                else:
                    loop.run_until_complete(self._cleanup_orphaned_position(symbol, strategy_name))
            except RuntimeError:
                logger.warning(f"No event loop available for cleanup of {symbol}")
        except Exception as e:
            logger.error(f"handle_position_removal error for {symbol}: {e}")

    async def _set_leverage(self, symbol: str, leverage: int, pos_side: str = None) -> bool:
        """L1：杠杆设置完全缓存化（r133 §B2）。

        - 下单前只读缓存（symbol×posSide×leverage，TTL 内命中零 REST）；
        - 缺失才同步设一次，超时取 min(exchange_api_timeout, leverage_set_timeout_sec=2s)；
        - REST 失败/超时**不阻塞下单**：记降级账（_leverage_degraded）后放行，
          由交易所按订单 lever 参数裁决；仅非法入参（lev<=0/空 symbol）返回 False 中止。
        """
        try:
            lev = int(leverage)
        except (TypeError, ValueError):
            return False
        if not symbol or lev <= 0:
            return False
        cache_key = f"{symbol}_{pos_side or 'any'}"
        cached = self._leverage_cache.get(cache_key)
        if cached and cached[0] == lev and (time.time() - cached[1]) < self._leverage_cache_ttl:
            logger.debug(f"Leverage cache hit for {symbol}: {lev}x (posSide={pos_side})")
            return True
        timeout = min(float(self._exchange_api_timeout), float(self._leverage_set_timeout_sec))
        try:
            result = await asyncio.wait_for(
                critical_to_thread(self, 
                    self.okx_client.set_leverage, symbol, lev, pos_side=pos_side
                ),
                timeout=timeout
            )
            if result is None:
                raise RuntimeError("set_leverage returned None")
            # 验证返回的杠杆值是否符合预期
            actual_lever = result.get("lever")
            if actual_lever and str(actual_lever) != str(lev):
                logger.warning( f"Leverage mismatch for {symbol}: requested={lev}, actual={actual_lever}" )
            # R38: 写入缓存
            self._leverage_cache[cache_key] = (lev, time.time())
            logger.debug(f"Leverage verified for {symbol}: {lev}x (posSide={pos_side})")
            return True
        except Exception as e:
            # L1: REST 失败不阻塞（降级记账，下单继续；缓存不写入，下次再试）
            try:
                self._leverage_degraded[cache_key] = {
                    "leverage": lev, "ts": time.time(), "error": str(e)[:200],
                }
            except Exception:
                pass
            logger.error(
                f"Leverage set degraded (non-blocking) {symbol} {lev}x "
                f"(posSide={pos_side}): {e}"
            )
            return True

    @staticmethod
    def _prewarm_entries(config: Dict[str, Any]) -> List[tuple]:
        """解析 execution.leverage_prewarm 显式清单；默认空=不预热（装载期零交易所写）。"""
        items = ((config or {}).get("execution") or {}).get("leverage_prewarm") or []
        specs: List[tuple] = []
        if not isinstance(items, list):
            return specs
        for item in items:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "").strip()
            try:
                lev = int(float(item.get("leverage") or 0))
            except (TypeError, ValueError):
                lev = 0
            pos_side = item.get("pos_side")
            pos_side = pos_side if pos_side in ("long", "short") else None
            if symbol and lev > 0:
                specs.append((symbol, lev, pos_side))
        return specs

    def _prewarm_specs(self) -> List[tuple]:
        return self._prewarm_entries(getattr(self, "config", None) or {})

    async def _prewarm_leverage(self) -> Dict[str, int]:
        """L1：启动预热 symbol×posSide 杠杆缓存；失败静默计数，不抛异常。"""
        ok = failed = 0
        for symbol, lev, pos_side in self._prewarm_specs():
            key = f"{symbol}_{pos_side or 'any'}"
            await self._set_leverage(symbol, lev, pos_side=pos_side)
            if key in self._leverage_cache:
                ok += 1
            else:
                failed += 1
        if ok or failed:
            logger.info(f"Leverage prewarm done: ok={ok} failed={failed}")
        return {"ok": ok, "failed": failed}

    def _leverage_verify_due(self, key: str) -> bool:
        """成交后 verify 限流：同 symbol×posSide 每 verify_ttl 秒最多一次。"""
        ttl = float(getattr(self, "_leverage_verify_ttl", 300.0))
        last = self._leverage_verify_at.get(key)
        return last is None or (time.time() - last) >= ttl

    async def _verify_leverage_after_fill(self, symbol: str, pos_side: Optional[str],
                                          leverage: int) -> None:
        """L1：成交后异步 verify（幂等重设+刷新缓存）；失败仅告警，不影响交易。"""
        try:
            lev = int(leverage)
        except (TypeError, ValueError):
            return
        if not symbol or lev <= 0:
            return
        key = f"{symbol}_{pos_side or 'any'}"
        try:
            result = await asyncio.wait_for(
                critical_to_thread(self, 
                    self.okx_client.set_leverage, symbol, lev, pos_side=pos_side
                ),
                timeout=float(self._leverage_set_timeout_sec),
            )
            if result is not None:
                self._leverage_cache[key] = (lev, time.time())
        except Exception as e:
            logger.warning(f"Leverage post-fill verify failed (non-blocking) {symbol}: {e}")
        finally:
            self._leverage_verify_at[key] = time.time()

    async def _determine_order_type(self, order_data: Dict[str, Any],
                                    prefetched_ticker: Dict[str, Any] = None) -> str:
        """P22-7: 限价优先策略 - 智能选择订单类型
        
        核心逻辑：
        1. 止损/止损类信号必须使用市价单（紧急执行）
        2. 剥头皮/套利策略默认市价单，但价差有利时切换到限价单
        3. 其他策略默认限价单，但价差过大时切换到市价单
        4. 限价单可节省taker费率（0.05% vs 0.02%），在价差<0.1%时优先使用

        r151 L2：传入 prefetched_ticker 时，价差与深度判断的全部行情数据
        本地消费该快照，热路径禁止任何同步/异步 REST 取价；
        未传 ticker（兼容路径）时保持 REST 兜底行为不变。
        """
        signal_type = order_data.get("signal_type", "")
        strategy_name = order_data.get("strategy_name", "")
        symbol = order_data.get("symbol", "")

        # 显式指定的订单类型优先（风控减仓/全平仓明确要求市价单，
        # 避免自动判断把 price=0 的平仓单转成限价单导致 51000 Parameter px error）
        explicit_order_type = order_data.get("order_type", "")
        if explicit_order_type in ("market", "limit", "post_only"):
            return explicit_order_type

        # 平仓/减仓信号强制市价单：reduce_only=True 或 price<=0 时，
        # 避免把 price=0 的减仓单转成限价单（限价单缺 px 会触发 51000 Parameter px error）
        if order_data.get("reduce_only", False):
            return "market"
        try:
            if float(order_data.get("price", 0) or 0) <= 0:
                return "market"
        except (TypeError, ValueError):
            pass

        # 止损信号必须市价单
        if "stop" in signal_type.lower() or "loss" in signal_type.lower():
            return "market"

        # 强制 maker 入场（对标 Hummingbot post-only 纪律）：grid 开仓一律 post_only 限价，
        # 穿价时交易所拒单（51279/51121）且不允许降级追单（_maker_only 标记），
        # 从根上消灭 1/3 开仓吃 taker 的成本磨损（实测成本占毛亏损 49%）。
        # 必须置于盘口深度/价差检查之前：maker 挂单本就靠等待成交，不惧怕深度不足。
        if "grid" in strategy_name:
            grid_cfg = self.config.get("strategies", {}).get("grid", {}) or {}
            if grid_cfg.get("entry_post_only", True):
                order_data["_maker_only"] = True
                return "post_only"

        # P22-7: 获取当前买卖价差（r151 L2：优先本地消费 prefetched_ticker，禁同步 REST）
        spread_pct = None
        if prefetched_ticker:
            try:
                _bid = float(prefetched_ticker.get("bidPx", 0) or 0)
                _ask = float(prefetched_ticker.get("askPx", 0) or 0)
                if _bid > 0 and _ask > 0:
                    spread_pct = (_ask - _bid) / _bid
            except (TypeError, ValueError):
                spread_pct = None
        if spread_pct is None:
            spread_pct = await self._get_current_spread_pct(symbol)

        # P2-盘口深度考量：大额订单检查流动性，深度不足时切换市价单避免滑点
        quantity = float(order_data.get("quantity", 0) or 0)
        side = order_data.get("side", "buy")
        if prefetched_ticker is not None:
            # r151 L2（r133 §2.3）：按名义额豁免盘口 REST——快照价有效且
            # quantity×ref_price 低于阈值（默认 100.0 USD）时直接放行；
            # 快照价缺失/0 不豁免（防误放行），落回 REST 兜底。
            ref_price = 0.0
            try:
                ref_price = float(prefetched_ticker.get("last", 0) or 0)
            except (TypeError, ValueError):
                ref_price = 0.0
            if ref_price <= 0:
                try:
                    ref_price = float(order_data.get("price", 0) or 0)
                except (TypeError, ValueError):
                    ref_price = 0.0
            try:
                exempt_usd = float(
                    (self.config.get("execution", {}) or {}).get(
                        "orderbook_depth_exempt_notional_usd", 100.0
                    ) or 0.0
                )
            except (TypeError, ValueError, AttributeError):
                exempt_usd = 100.0
            if ref_price > 0 and exempt_usd > 0 and quantity * ref_price < exempt_usd:
                depth_ok = True
            else:
                depth_ok = await self._check_orderbook_depth(symbol, quantity, side)
        else:
            # 兼容路径：未预取 ticker 时保持原三参调用（既有 patched 测试零扰动）
            depth_ok = await self._check_orderbook_depth(symbol, quantity, side)
        if not depth_ok and quantity > 0:
            logger.info( f"P2-depth: {symbol} insufficient depth for qty={quantity:.4f}, " f"switching to market order" )
            return "market"

        # 获取限价优先配置
        pt_config = self.config.get("paper_trading", {})
        limit_priority = pt_config.get("limit_order_priority", True)
        max_spread = pt_config.get("limit_order_max_spread_pct", 0.001)

        # 剥头皮/套利策略：默认市价，价差有利时切换限价
        if "scalping" in strategy_name or "arbitrage" in strategy_name:
            if limit_priority and spread_pct <= max_spread:
                logger.debug(
                    f"P22-7: {strategy_name} switching to limit order for {symbol}, "
                    f"spread={spread_pct:.4%} <= max={max_spread:.4%}"
                )
                return "limit"
            return "market"

        # 其他策略：默认限价，价差过大时切换市价
        if limit_priority and spread_pct > max_spread * 3:
            logger.debug(
                f"P22-7: {strategy_name} switching to market order for {symbol}, "
                f"spread={spread_pct:.4%} > 3x max={max_spread:.4%}"
            )
            return "market"

        return "limit"
