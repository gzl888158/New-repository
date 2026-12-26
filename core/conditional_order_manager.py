"""
条件单管理器 - Conditional Order Manager

功能：
1. 条件单补挂失败处理（重试机制）
2. 存量仓位补挂风险控制（避免"-2021 Order would immediately trigger"）
3. 条件单同步机制（系统重启后与交易所同步）
4. 强化异常处理和日志记录
5. 止盈设置逻辑优化
"""

import asyncio
import json
import math
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple
from loguru import logger

from core.tp_sl_monitor import TpSlMonitor
from core.heartbeat_serialization import serialized_heartbeat
from core.heartbeat_position_scope import ambiguous_position_buckets
from execution.shadow_mirror import load_shadow_mirror
from kernel.algo_order_scope import ForeignAlgoScope, algo_client_id, own_algos
from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol
from kernel.external_trade_flow import is_foreign_position
from kernel.sl_inflight_registry import get_sl_inflight_registry
from data.fill_ledger import okx_fill_key


def _safe_int(value: Any, default: Any = None) -> Any:
    """安全 int 转换：None/非法值返回 default，避免热更新配置崩溃。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: Any = None) -> Any:
    """安全 bool 转换：None 返回 default，字符串按真值字面量解析（避免 "false" 被误判为 True）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    try:
        return bool(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: Any = None) -> Any:
    """安全 float 转换：None/非法值返回 default，避免批量挂单被单个脏数据中断。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _plan_tp_quantity_trim(tp_orders: List[Tuple[str, Dict[str, Any]]],
                           net_qty: float,
                           entry_price: float) -> Dict[str, float]:
    """r231: plan fail-closed TP right-sizing for a reduced position.

    Keep TP triggers closest to entry first and allocate the remaining position
    budget across them. A returned value of 0 means cancel that order; a positive
    value smaller than its current quantity means replace-before-cancel.
    Net <= 0 cancels every TP (TP is profit-taking, not protective SL).
    This is the pure planning half; API side effects stay in the manager.
    """
    if not tp_orders:
        return {}
    budget = max(0.0, _safe_float(net_qty, 0.0) or 0.0)
    tol = max(1e-8, budget * 1e-6)
    if budget <= tol:
        return {str(oid): 0.0 for oid, _ in tp_orders}
    anchor = _safe_float(entry_price, 0.0) or 0.0

    def _key(item):
        oid, info = item
        price = _safe_float(info.get("price"), 0.0) or 0.0
        distance = abs(price - anchor) if anchor > 0 else price
        return (distance, oid)

    plan: Dict[str, float] = {}
    for oid, info in sorted(tp_orders, key=_key):
        qty = max(0.0, _safe_float(info.get("quantity"), 0.0) or 0.0)
        if qty <= tol or budget <= tol:
            plan[str(oid)] = 0.0
            continue
        if qty <= budget + tol:
            budget = max(0.0, budget - qty)
            continue
        # Too large for the remaining budget: shrink this tier to the budget.
        plan[str(oid)] = budget
        budget = 0.0
    return plan


class ConditionalOrderManager:
    """条件单管理器"""

    def __init__(self, config: Dict[str, Any], okx_client, redis_cache):
        self.config = config
        self._okx_client = okx_client
        self._redis_cache = redis_cache
        # 统一止盈止损口径：保本缓冲、持仓保护视图等只读聚合
        self._tp_sl_monitor = TpSlMonitor(config)
        # r178.1：影子窗口判定（条件单写入不经过提交层 _execute_order，须在此显式跳过）
        self._shadow_mirror = load_shadow_mirror(config)

        self._orders_file = "data/conditional_orders.json"
        self._active_orders: Dict[str, Dict[str, Any]] = {}
        self._pending_orders: Dict[str, Dict[str, Any]] = {}  # 等待重试的订单
        self._failed_orders: Dict[str, Dict[str, Any]] = {}   # 失败订单记录

        # 企业级强化：algoClOrdId 会话盐，避免跨进程/跨重启后历史成交或取消订单
        # 残留的确定性 ID 与同价位重挂单冲突；同会话内盐不变，重试幂等不受影响。
        self._algo_id_salt = uuid.uuid4().hex[:6]

        # algo 触发成交落库：由 scheduler 注入，未注入时降级为跳过落库（不阻塞同步）
        self._fill_quality_tracker = None
        self._trade_journal = None
        # r141（B3-P1）：单一出场仲裁器，由 scheduler 注入；条件单触发成交设最高优先锚
        self._exit_arbiter = None
        # r173：algo 触发成交幂等键（tradeId:ordId）。stale 清理与下一轮同步可能
        # 在秒级内重复投递同一成交；边界按插入顺序淘汰，避免无限增长。
        self._processed_algo_fill_ids: Dict[str, float] = {}
        self._processed_algo_fill_ids_max = 512
        # P1-5: 自适应止盈止损引擎，由 scheduler 注入，未注入时降级为使用静态TP计算
        self._adaptive_tp_sl_engine = None

        self._retry_interval = 5  # 重试间隔（秒）
        self._max_retries = 3     # 最大重试次数
        self._retry_lock = asyncio.Lock()
        # r251: heartbeat_check is called by the 15s heartbeat loop and the
        # scheduler monitoring loop. Both could snapshot the same old TP/SL,
        # each place a replacement, and leave duplicate reduceOnly orders.
        # Serialize the whole protection reconciliation, including its resync.
        self._heartbeat_lock = asyncio.Lock()
        # r180：条件单挂单按 (symbol, side) 串行化（心跳与 OrderExecutor 并发挂 SL 防双挂）
        self._algo_place_locks: Dict[str, asyncio.Lock] = {}
        self._save_lock = threading.Lock()  # 文件写入锁，防止并发写竞态（同步方法兼容）
        self._running = False     # 控制后台循环的运行状态
        self._heartbeat_enabled = True  # 心跳检测开关
        self._sync_enabled = True       # 同步循环开关
        # 同步/心跳间隔从配置读取，支持运行时调参
        cond_cfg = config.get("conditional_order", {})
        self._sync_interval_sec = int(cond_cfg.get("sync_interval_sec", 15))
        # P1-2: 心跳间隔从 45s 缩短到 15s，减少条件单丢失的检测延迟
        self._heartbeat_interval_sec = int(cond_cfg.get("heartbeat_interval_sec", 15))
        # r231: after a fill, normal post-order TP/SL placement can take tens of
        # seconds. Heartbeat must not race it and "restore" a second TP/SL set.
        try:
            self._heartbeat_post_fill_grace_sec = max(
                0.0, float(cond_cfg.get("heartbeat_post_fill_grace_sec", 90) or 0.0)
            )
        except (TypeError, ValueError):
            self._heartbeat_post_fill_grace_sec = 90.0

        # P2-3: 批量保存优化 — 脏标记 + 延迟写入，减少高频 I/O
        self._save_dirty = False
        self._save_debounce_sec = 2.0  # 2秒内多次修改只写一次
        self._last_save_time = 0.0

        # 审计日志
        self._audit_log: List[Dict[str, Any]] = []  # 最多 500 条
        self._audit_log_max = 500

        # 错误分类计数
        # P2-5: 增强错误分类 — 更细粒度的子类别
        self._error_counts: Dict[str, int] = {
            "network": 0,
            "network_timeout": 0,
            "network_connection": 0,
            "auth": 0,
            "auth_signature": 0,
            "auth_api_key": 0,
            "rate_limit": 0,
            "order_rejected": 0,
            "order_rejected_price": 0,  # 价格立即触发、超出范围
            "order_rejected_quantity": 0,  # 数量不合法
            "order_rejected_duplicate": 0,  # 重复订单
            "order_rejected_overflow": 0,  # 订单超限 (51261)
            "unknown": 0,
        }
        # OKX 特定错误码追踪
        self._okx_error_codes: Dict[str, int] = {}

        # 增强指标
        self._uptime_start = time.time()
        self._placed_count = 0
        self._failed_placement_count = 0
        self._retry_success_count = 0
        self._retry_total_count = 0
        self._heartbeat_restored_count = 0
        self._sync_operations_count = 0

        # P2-2: TP/SL pipeline metrics
        self._placement_latencies: List[float] = []  # 最近 N 次下单耗时（秒）
        self._placement_latencies_max = 50  # 保留最近 50 次

        # r178: 引擎侧止损上移 → 交易所兜底 SL 同步（只紧不松 / fail-closed / 节流）
        # 背景：EnhancedStopLoss 的 breakeven/trailing/tp1_breakeven/tp2_sl_uplift 等
        # 此前只存在于引擎内存，进程死亡后交易所兜底 SL 停留在初始宽止损。
        self._sl_sync_last: Dict[str, float] = {}  # "symbol:direction:source" -> 上次尝试时间
        self._sl_sync_stats: Dict[str, int] = {
            "attempts": 0,
            "placed": 0,
            "skipped_step": 0,     # 收紧步长不足（含反向放宽）
            "skipped_throttle": 0, # 节流窗口内
            "skipped_guard": 0,    # 立即触发/无现存SL/受保护仓等守卫
            "skipped_shadow": 0,   # r178.1：影子窗口抑制
            "failed": 0,
        }
        self._heartbeat_restore_latencies: List[float] = []  # 最近 N 次心跳恢复耗时
        self._heartbeat_restore_latencies_max = 20
        self._last_heartbeat_at: Optional[float] = None
        self._last_heartbeat_duration: Optional[float] = None
        # P2-8: 降级事件计数
        self._adaptive_fallback_count = 0  # 自适应引擎降级到静态计算的次数

        # 企业级强化：下单失败熔断器（连续失败达阈值暂停下单，冷却后自动恢复）
        # P1-4: 改为按品种维度熔断，避免单品种故障拖累全局交易
        self._circuit_open: Dict[str, bool] = {}          # 熔断器是否打开（key: symbol）
        self._circuit_opened_at: Dict[str, float] = {}    # 熔断打开时间戳（key: symbol）
        self._consecutive_failures: Dict[str, int] = {}   # 连续下单失败计数（key: symbol）
        self._circuit_threshold = 10        # 连续失败 N 次触发熔断
        self._circuit_cooldown = 300        # 熔断冷却时间（秒）

        # P2-7: 条件单限流器 — 防止交易所 API 滥用
        # 滑动窗口限流：每 symbol 每 N 秒最多 M 次下单
        self._rate_limit_window_sec = int(cond_cfg.get("rate_limit_window_sec", 60))  # 默认 60 秒窗口
        self._rate_limit_max_per_window = int(cond_cfg.get("rate_limit_max_per_window", 10))  # 每窗口最多 10 次
        self._placement_timestamps: Dict[str, List[float]] = {}  # symbol -> [timestamp, ...]

        # P1-5: 止损单挂出后多轮确认（累计约 30s），始终无法在交易所查到 live 单、
        # 且持仓仍在（裸仓）→ 补挂一次原止损；补挂仍失败则市价主动撤仓。
        # 网络查询失败（None）绝不算否定证据，杜绝弱网环境误平仓。
        self._sl_confirm_delays = [2.0, 8.0, 15.0]
        self._sl_force_close_enabled = bool(cond_cfg.get("stop_loss_unconfirmed_force_close", True))

        # 优化3（对标 Hummingbot PositionExecutor time_limit）：持仓超时监控。
        # 持仓时长 >= position_age_alert_hours（默认 24h，0=禁用）→ 告警（同 symbol 1 小时限频），
        # 防止 SL/TP 双失的僵尸仓无限占用小账户资金；自动强平需显式开启
        # position_age_force_close_hours > 0（默认 0=禁用），网格持仓可能长时间等待
        # 网格价位退出，默认不强平避免误杀正常持仓。
        try:
            self._position_age_alert_hours = float(cond_cfg.get("position_age_alert_hours", 24))
        except (TypeError, ValueError):
            self._position_age_alert_hours = 24.0
        try:
            self._position_age_force_close_hours = float(cond_cfg.get("position_age_force_close_hours", 0))
        except (TypeError, ValueError):
            self._position_age_force_close_hours = 0.0
        self._position_age_warned_at: Dict[str, float] = {}   # {"symbol:posSide": 上次告警时间}
        self._position_age_force_closed_count = 0
        # #205 归属跃迁闩锁：同步口每 sync_interval_sec(15s) 跑一次，非自有单只在集合变化时报一条
        self._foreign_algo_ids: List[str] = []

        self._load_active_orders()

        logger.info(f"ConditionalOrderManager initialized: {len(self._active_orders)} active orders loaded")

    def set_fill_quality_tracker(self, tracker):
        """注入成交质量追踪器，用于 algo 触发成交落库 fill_quality。"""
        self._fill_quality_tracker = tracker

    def set_trade_journal(self, trade_journal):
        """注入交易日志，用于 algo 触发成交落库 trade_records/trades 对齐。"""
        self._trade_journal = trade_journal

    def set_exit_arbiter(self, arbiter):
        """r141（B3-P1）：注入单一出场仲裁器——条件单触发成交作为最高优先冷却锚。"""
        self._exit_arbiter = arbiter

    def set_adaptive_tp_sl_engine(self, engine):
        """P1-5: 注入自适应止盈止损引擎，用于心跳恢复时使用当前自适应TP水平"""
        self._adaptive_tp_sl_engine = engine

    def set_engine_book_provider(self, provider):
        """r185：注入引擎持仓台账读取器（GlobalRisk.engine_book_symbols）。

        注入后心跳补挂 SL/TP 只对引擎台账里的自有仓生效：手动仓在
        manual_override 白名单登记前后（JELLY 注册后 3.4s 仍被挂 SL/TP；
        NOT 的 SL 早于白名单登记 0.25s 挂出）都不会被本系统挂单。
        未注入 ⇒ 旧行为（仅白名单守卫）；台账不可读 ⇒ fail-closed 跳过本轮补挂。
        注：不在 __init__ 预置属性（getattr 兜底），避免 __init__ 触碰 150 行软上限。
        """
        self._engine_book_provider = provider

    def _heartbeat_engine_book_snapshot(self):
        """r185：返回 (是否启用归属校验, 引擎台账品种集或 None)。"""
        provider = getattr(self, "_engine_book_provider", None)
        if not callable(provider):
            return False, None
        try:
            return True, provider()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"heartbeat_check: engine book provider failed: {e}")
            return True, None

    def _heartbeat_restore_blocked(self, inst_id, book_symbols, ownership_enforced) -> bool:
        """r185：心跳补挂 SL/TP 前的统一闸门（manual_override 白名单 + 引擎台账归属）。

        r272：引擎台账归属优先于 symbol 级 manual_override——若该 symbol 在引擎台账内，
        即使残留手动豁免登记也必须继续保护引擎自己的仓位（否则 12-25 BTC 自动仓失去止损）。
        同 symbol+side 手动/自动并存的歧义桶仍由 ambiguous_position_buckets 在循环内拦截。
        """
        if ownership_enforced:
            if book_symbols is None or is_foreign_position(inst_id, book_symbols):
                logger.warning(
                    f"[guard-disposition] 条件单心跳补挂止损/止盈 skipped {inst_id}: "
                    f"非引擎台账持仓（手动/框架外），本系统不替它挂 SL/TP"
                )
                return True
            return False
        if is_protected_symbol(inst_id, "条件单心跳补挂止损/止盈"):
            guard_skip_receipt(inst_id, "条件单心跳补挂止损/止盈")
            return True
        return False

    async def _get_net_position_for_symbol(self, symbol: str, side: str) -> Optional[float]:
        """#219: 查询交易所净仓尺寸（币数，量纲修复：pos 为合约张数，经 contracts_to_coins 按 ctVal 换币）。
        净模式 posSide='net' 归一化为 long/short，双向持仓模式按 side 过滤；返回 None 表示查询或
        换算失败（fail-closed：调用方跳过注册，不静默用层尺寸，也不把张数当币数；ctVal 缺失同 None）。
        """
        try:
            positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            if positions is None:
                # get_positions_checked 返回 None＝查询失败，fail-closed
                logger.warning(f"#219 {symbol} 持仓查询失败（None），跳过 reduceOnly 量校正")
                return None
            for p in positions:
                inst_id = p.get("instId", "")
                if inst_id != symbol:
                    continue
                pos_side = str(p.get("posSide", ""))
                # 净模式：posSide='net'（已被 _normalize_net_positions 归一化为 long/short）
                if pos_side == side or pos_side == "net":
                    pos = abs(float(p.get("pos", 0) or 0))  # 张数（contracts）
                    info = await asyncio.to_thread(self._okx_client.get_instrument_info, symbol)
                    if not info or not str(info.get("ctVal") or "").strip():
                        logger.warning(f"#219 {symbol} 合约面值 ctVal 缺失，张→币换算 fail-closed 跳过注册")
                        return None
                    return await asyncio.to_thread(self._okx_client.contracts_to_coins, symbol, pos)
            # 无持仓＝0
            return 0.0
        except Exception as e:
            logger.error(f"#219 {symbol} 持仓查询异常，fail-closed 跳过注册: {e}")
            return None

    def _check_rate_limit(self, symbol: str) -> bool:
        """P2-7: 检查是否超过限流阈值（滑动窗口）
        返回：
        - True: 允许下单
        - False: 超过限流，应拒绝
        """
        now = time.time()
        window_start = now - self._rate_limit_window_sec

        # 初始化或获取该 symbol 的时间戳列表
        if symbol not in self._placement_timestamps:
            self._placement_timestamps[symbol] = []

        # 清理窗口外的旧时间戳
        self._placement_timestamps[symbol] = [
            ts for ts in self._placement_timestamps[symbol]
            if ts > window_start
        ]

        # 检查是否超过限制
        if len(self._placement_timestamps[symbol]) >= self._rate_limit_max_per_window:
            return False

        return True

    def _record_placement_for_rate_limit(self, symbol: str):
        """P2-7: 记录一次下单（用于限流统计）"""
        now = time.time()
        if symbol not in self._placement_timestamps:
            self._placement_timestamps[symbol] = []
        self._placement_timestamps[symbol].append(now)

    def _save_active_orders(self, force: bool = False):
        """原子写入条件单状态到文件（使用线程锁防止并发写竞态）
        包含版本号、时间戳，并同时保存 pending 和 failed 订单状态。
        P2-3: 支持防抖，force=True 时强制立即写入
        """
        try:
            now = time.time()
            # 防抖逻辑：非强制写入时，如果距离上次写入不足 _save_debounce_sec，仅标记脏
            if not force and not self._save_dirty:
                # 首次标记脏，记录当前时间
                self._save_dirty = True
                if now - self._last_save_time < self._save_debounce_sec:
                    return  # 防抖：稍后再写
            # 重置脏标记和上次写入时间
            self._save_dirty = False
            self._last_save_time = now

            with self._save_lock:
                dir_path = os.path.dirname(self._orders_file)
                if dir_path:
                    os.makedirs(dir_path, exist_ok=True)
                tmp_file = self._orders_file + ".tmp"
                state = self.collect_persistent_state()
                with open(tmp_file, "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False, indent=2)
                os.replace(tmp_file, self._orders_file)
        except Exception as e:
            logger.error(f"Failed to save active orders: {e}")

    def _flush_active_orders(self):
        """P2-3: 强制立即写入（用于关键时机如关闭前、重要状态变更后）"""
        self._save_active_orders(force=True)

    def _load_active_orders(self):
        try:
            if os.path.exists(self._orders_file):
                with open(self._orders_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    # 新版格式：包含 version 字段的是持久化状态
                    if "version" in data:
                        self.restore_persistent_state(data)
                        logger.info(
                            f"Loaded {len(self._active_orders)} active, "
                            f"{len(self._pending_orders)} pending, "
                            f"{len(self._failed_orders)} failed orders from {self._orders_file}"
                        )
                    else:
                        # 旧版格式：仅 active_orders
                        self._active_orders = data
                        logger.info(f"Loaded {len(self._active_orders)} active conditional orders from {self._orders_file} (legacy format)")
        except Exception as e:
            logger.error(f"Failed to load active orders: {e}")
            self._active_orders = {}

    async def start(self):
        """启动条件单管理器"""
        self._running = True
        asyncio.create_task(self._retry_loop())
        asyncio.create_task(self._sync_loop())
        asyncio.create_task(self._heartbeat_loop())  # P1: 独立心跳循环，按 _heartbeat_interval_sec 运行
        asyncio.create_task(self._orphan_cleanup_loop())  # P2: 孤儿条件单清理
        asyncio.create_task(self._save_flush_loop())  # P2-3: 定期刷新脏状态到磁盘
        logger.info("ConditionalOrderManager started")

    async def _heartbeat_loop(self):
        """P1: 独立心跳循环，按配置 _heartbeat_interval_sec 周期性补挂丢失的 SL/TP。
        scheduler._monitoring_loop 也调用 heartbeat_check()，但间隔 300s 太长；
        本循环使用 cond_cfg.heartbeat_interval_sec（默认 45s），快速发现 SL/TP 丢失。
        """
        await asyncio.sleep(self._heartbeat_interval_sec)  # 启动时延迟，等待 sync_loop 先填充本地缓存
        while self._running:
            try:
                restored = await self.heartbeat_check()
                if restored > 0:
                    logger.warning(f"Heartbeat loop restored {restored} missing conditional orders")
            except Exception as e:
                logger.error(f"Heartbeat loop error: {e}")
            await asyncio.sleep(self._heartbeat_interval_sec)

    async def stop(self):
        """停止条件单管理器：取消后台循环，持久化当前状态"""
        logger.info("Stopping ConditionalOrderManager...")
        self._running = False
        self._flush_active_orders()  # P2-3: 强制刷新所有脏状态
        logger.info("ConditionalOrderManager stopped")

    async def _retry_loop(self):
        """重试失败的条件单"""
        while self._running:
            async with self._retry_lock:
                orders_to_retry = []
                for order_id, order_info in self._pending_orders.items():
                    if order_info.get("retry_count", 0) < self._max_retries:
                        orders_to_retry.append((order_id, order_info))
                for order_id, order_info in orders_to_retry:
                    try:
                        self._retry_total_count += 1
                        result = await self._retry_order(order_id, order_info)
                        if result:
                            logger.info(f"Retry succeeded for {order_info['symbol']}: {order_id}")
                            self._retry_success_count += 1
                            self._pending_orders.pop(order_id, None)
                        else:
                            order_info["retry_count"] = order_info.get("retry_count", 0) + 1
                            logger.warning(f"Retry {order_info['retry_count']}/{self._max_retries} for {order_info['symbol']}: {order_id}")
                            if order_info["retry_count"] >= self._max_retries:
                                order_info["failed_at"] = time.time()
                                self._failed_orders[order_id] = order_info
                                self._pending_orders.pop(order_id, None)
                                logger.error(f"Order failed after {self._max_retries} retries: {order_info['symbol']}")
                    except Exception as e:
                        self._categorize_error(e)
                        logger.error(f"Retry error for {order_id}: {e}")

            await asyncio.sleep(self._retry_interval)

    async def _sync_loop(self):
        """定期同步交易所条件单状态"""
        while self._running:
            if self._sync_enabled:
                await self._sync_with_exchange()
                self._sync_operations_count += 1
            await asyncio.sleep(self._sync_interval_sec)

    @staticmethod
    def _exchange_placed_ts(order: Dict[str, Any]) -> Optional[float]:
        """#476: 交易所认领的单用交易所自己的 cTime（毫秒）；缺失/非法/在未来返回 None ⇒ 不写该键。"""
        try:
            c_time = float(order.get("cTime", 0) or 0) / 1000.0
        except (TypeError, ValueError):
            return None
        return c_time if 0 < c_time <= time.time() + 1.0 else None

    async def reconcile_protection_for_position(self, symbol: str, side: str,
                                                net_qty: float, entry_price: float) -> Dict[str, int]:
        """r231: right-size existing bot TP/SL orders to the ACTUAL position qty.

        Observed live XRP: after partial TP3 the net was 4 coins, but SL stayed
        7 and three TPs totalled 8.5 local (8.0 exchange). This routine:
        - TP: keep nearest-to-entry tiers first under a strict qty budget; shrink
          an oversized tier using replace-before-cancel; cancel zero-budget
          far tiers. TP is profit-taking, not the protective SL.
        - SL: if its qty != net, place a net-sized replacement at the SAME
          trigger first, only then cancel old SL(s). Failure keeps the old SL.
        It only receives already-refreshed local orders and a successful position
        truth; API failures never blindly cancel protective SL.
        """
        stats = {"tp_replaced": 0, "tp_cancelled": 0,
                 "sl_replaced": 0, "sl_cancelled": 0, "errors": 0}
        net = max(0.0, _safe_float(net_qty, 0.0) or 0.0)
        tol = max(1e-8, net * 1e-6)
        tps = [(oid, info) for oid, info in list(self._active_orders.items())
               if info.get("symbol") == symbol and info.get("side") == side
               and info.get("type") == "take_profit"]
        plan = _plan_tp_quantity_trim(tps, net, entry_price)
        for oid, desired in plan.items():
            info = self._active_orders.get(oid)
            if not info:
                continue
            old_qty = max(0.0, _safe_float(info.get("quantity"), 0.0) or 0.0)
            price = _safe_float(info.get("price"), 0.0) or 0.0
            lev = int(_safe_float(info.get("leverage"), 1.0) or 1.0)
            try:
                if desired <= tol:
                    ok = await asyncio.to_thread(self.cancel_conditional_order, symbol, oid)
                    if ok:
                        stats["tp_cancelled"] += 1
                        logger.info(f"[r231] TP cancel overhang {symbol} {oid} qty={old_qty:.6f} net={net:.6f}")
                    else:
                        stats["errors"] += 1
                elif desired < old_qty - tol and price > 0:
                    new_id = await self.place_take_profit(
                        symbol=symbol, side=side, quantity=desired,
                        trigger_price=price, leverage=lev, replace_existing=True)
                    if new_id:
                        if new_id != oid:
                            await asyncio.to_thread(self.cancel_conditional_order, symbol, oid)
                        stats["tp_replaced"] += 1
                        logger.info(f"[r231] TP right-sized {symbol} {oid}->{new_id} "
                                    f"qty {old_qty:.6f}->{desired:.6f} net={net:.6f}")
                    else:
                        stats["errors"] += 1
                        logger.warning(f"[r231] TP right-size failed {symbol} @ {price}; "
                                       f"old {oid} kept (fail-closed)")
            except Exception as exc:
                stats["errors"] += 1
                logger.warning(f"[r231] TP reconcile error {symbol} {oid}: {exc}")

        sls = [(oid, info) for oid, info in list(self._active_orders.items())
               if info.get("symbol") == symbol and info.get("side") == side
               and info.get("type") in ("stop_loss", "move_stop")]
        if not sls:
            return stats
        total_sl = sum(max(0.0, _safe_float(info.get("quantity"), 0.0) or 0.0)
                       for _, info in sls)
        if abs(total_sl - net) <= tol:
            return stats
        if net <= tol:
            # No position left: stale reduceOnly SL cannot protect anything.
            for oid, _ in sls:
                try:
                    ok = await asyncio.to_thread(self.cancel_conditional_order, symbol, oid)
                    if ok:
                        stats["sl_cancelled"] += 1
                except Exception as exc:
                    stats["errors"] += 1
                    logger.warning(f"[r231] SL cancel-on-flat error {symbol} {oid}: {exc}")
            return stats
        primary_id, primary = sls[0]
        price = _safe_float(primary.get("price"), 0.0) or 0.0
        lev = int(_safe_float(primary.get("leverage"), 1.0) or 1.0)
        if price <= 0:
            stats["errors"] += 1
            return stats
        try:
            new_id = await self.place_stop_loss(
                symbol=symbol, side=side, quantity=net, trigger_price=price,
                leverage=lev, is_new_position=False, replace_existing=True)
            if new_id:
                for oid, _ in sls:
                    if oid != new_id:
                        ok = await asyncio.to_thread(self.cancel_conditional_order, symbol, oid)
                        if ok:
                            stats["sl_cancelled"] += 1
                stats["sl_replaced"] += 1
                logger.info(f"[r231] SL right-sized {symbol} {primary_id}->{new_id} "
                            f"qty {total_sl:.6f}->{net:.6f} @ {price:.4f}")
            else:
                stats["errors"] += 1
                logger.warning(f"[r231] SL right-size failed {symbol}; old SL kept (fail-closed)")
        except Exception as exc:
            stats["errors"] += 1
            logger.warning(f"[r231] SL right-size error {symbol}: {exc}")
        return stats

    async def _sync_with_exchange(self):
        """与交易所同步条件单状态"""
        try:
            exchange_orders = await self._okx_client.get_algo_orders_async()
            # None = 查询失败（网络/API 错误）：保持本地缓存不动，避免网络抖动误清幽灵数据
            # [] = 成功但交易所无条件单：继续执行清理，将本地过期订单全部移除
            if exchange_orders is None:
                return False
            # #205 归属门禁：交易所侧枚举包含用户手动下的条件单，认领即等于把撤单权
            # 与成交记账权交给引擎。判据与 51261 清理同源（ForeignAlgoScope），不另起一套。
            scope = ForeignAlgoScope(self.config, lambda: self._active_orders)
            owned_orders = scope.own_only(exchange_orders, quiet=True)
            if scope.skipped_ids != self._foreign_algo_ids:
                # 按跃迁报（quiet 口）：15s 节拍重复同一条会淹掉告警面（#183 先例）
                self._foreign_algo_ids = scope.skipped_ids
                logger.info(f"#205 非本系统条件单不认领: {len(scope.skipped_ids)} 张 "
                            f"{scope.skipped_ids[:10]}")

            exchange_order_ids = set()
            for order in owned_orders:
                algo_id = order.get("algoId", "")
                if algo_id:
                    exchange_order_ids.add(algo_id)
            # 清理已取消/已成交的订单
            local_ids_to_remove = []
            for order_id in self._active_orders:
                if order_id not in exchange_order_ids:
                    local_ids_to_remove.append(order_id)

            for order_id in local_ids_to_remove:
                # algo 从 orders-algo-pending 消失：可能已触发成交或已取消。
                # 先查 orders-algo-history 拿触发成交并落库，而不是静默当 stale 移除
                # （否则条件单触发产生的平仓成交回执永久丢失，fill_quality/trades 缺账）。
                await self._record_algo_fill_if_triggered(order_id, self._active_orders.get(order_id))
                self._active_orders.pop(order_id, None)
                logger.debug(f"Removed stale order from local cache: {order_id}")
            # 同步交易所订单（仅本系统；r231：已存在的同 algoId 也要刷新数量/价格，
            # 否则停机期间/成交后的交易所真值永远覆盖不了旧本地缓存）。
            for order in owned_orders:
                algo_id = order.get("algoId", "")
                if not algo_id:
                    continue
                existing = self._active_orders.get(algo_id)
                # 安全价格转换：OKX可能返回空字符串
                tp_px = order.get("tpTriggerPx", "") or "0"
                sl_px = order.get("slTriggerPx", "") or "0"
                try:
                    price = float(tp_px) if float(tp_px) > 0 else float(sl_px)
                except (ValueError, TypeError):
                    price = 0.0
                try:
                    sz = float(order.get("sz", "0") or "0")
                except (ValueError, TypeError):
                    sz = 0.0
                # 条件单响应常不带 lever；缺失时保留本地已有值，避免把 2x 刷成 1x。
                raw_lever = order.get("lever")
                try:
                    lever = (int(float(raw_lever)) if raw_lever not in (None, "")
                             else int(float((existing or {}).get("leverage", 1) or 1)))
                except (ValueError, TypeError):
                    lever = 1
                # 本地 side 语义=持仓方向。OKX algo 的条件单 posSide 实测为
                # 'net'（不是 long/short）；此时由 reduceOnly 的 side 反推：
                # sell=平多/保护long，buy=平空/保护short。旧代码直接存 posSide，
                # 会让重启同步后的单永远匹配不上持仓侧，心跳再次补挂。
                raw_pos_side = str(order.get("posSide", "") or "")
                if raw_pos_side in ("long", "short"):
                    local_side = raw_pos_side
                else:
                    local_side = "long" if str(order.get("side", "")).lower() == "sell" else "short"
                # type 依据 tpTriggerPx/slTriggerPx 是否存在（ordType 对 TP/SL 均为 conditional，不可靠）。
                try:
                    is_tp = float(order.get("tpTriggerPx", "") or "0") > 0
                except (ValueError, TypeError):
                    is_tp = False
                symbol = order.get("instId", "")
                if is_protected_symbol(symbol, "条件单交易所侧同步认领"):
                    guard_skip_receipt(symbol, "条件单交易所侧同步认领")
                    continue  # 手动开单仓上的条件单属于用户：不认领，后续 51261 清理/裸仓撤仓就不会碰到它
                coin_qty = sz
                if symbol:
                    try:
                        coin_qty = await asyncio.to_thread(self._okx_client.contracts_to_coins, symbol, sz)
                    except Exception:
                        coin_qty = sz
                order_info = {
                    "symbol": symbol,
                    "side": local_side,
                    "type": "take_profit" if is_tp else "stop_loss",
                    "price": price,
                    "quantity": coin_qty if coin_qty > 0 else (existing or {}).get("quantity", 0.0),
                    "leverage": lever,
                    "is_algo": True,
                    "status": order.get("state", ""),
                    # 归属留痕：引擎条件单的 clOrdId 是空串，客户端标识在 algoClOrdId 上
                    "algo_cl_ord_id": algo_client_id(order),
                }
                if (ex_ts := self._exchange_placed_ts(order)) is not None:
                    order_info["placed_ts"] = ex_ts
                if existing is not None:
                    existing.update(order_info)
                else:
                    self._active_orders[algo_id] = order_info
                    logger.info(f"Synchronized order from exchange: {algo_id} - {order_info['symbol']}")

            self._save_active_orders()
            return True

        except Exception as e:
            logger.error(f"Failed to sync with exchange: {e}")
            return False

    async def _record_algo_fill_if_triggered(self, algo_id: str, order_info: Optional[Dict[str, Any]]):
        """algo 从 orders-algo-pending 消失时，查 orders-algo-history 判断是否已触发成交。

        若 state=effective（已触发），用其 ordId 调 get_order 拿真实成交回执
        （fillPx/avgPx/accFillSz/fee/pnl/tradeId）并落库 fill_quality / trade_records。
        若 state=canceled 或查询失败（网络半死返回 None），则跳过，不做误落库，
        留待下一轮同步重试（fail-closed）。
        """
        if not order_info or not algo_id:
            return
        symbol = order_info.get("symbol", "")
        if not symbol:
            return
        try:
            history = await asyncio.to_thread(self._okx_client.get_algo_order_history, symbol=symbol, state="effective")
            # None = 查询失败：宁可漏记也不能误记，下一轮同步会重试
            if history is None:
                logger.warning(
                    f"algo fill check: get_algo_order_history returned None for {algo_id} "
                    f"({symbol}), skip (will retry next sync)"
                )
                return

            triggered = None
            for h in history:
                if h.get("algoId") == algo_id and h.get("state") == "effective":
                    triggered = h
                    break
            if not triggered:
                return  # 已取消或不存在，非触发成交

            ord_id = triggered.get("ordId") or (triggered.get("ordIdList") or [""])[0]
            if not ord_id:
                logger.warning(f"algo fill check: {algo_id} effective but no ordId, skip")
                return

            order_detail = await self._okx_client.get_order_async(symbol, ord_id)
            if not order_detail:
                logger.warning(f"algo fill check: get_order({ord_id}) returned None, skip")
                return

            self._persist_algo_fill(symbol, triggered, order_detail)
        except Exception as e:
            logger.error(f"Failed to record algo fill for {algo_id}: {e}")

    def _persist_algo_fill(self, symbol: str, algo_order: Dict[str, Any],
                           order_detail: Dict[str, Any]) -> Optional[asyncio.Task]:
        """把 algo 触发产生的平仓成交落库：fill_quality + trade_records/trades 对齐。"""
        try:
            ord_id = str(order_detail.get("ordId") or "")
            side = order_detail.get("side", algo_order.get("side", ""))  # buy平空 / sell平多
            order_detail.get("posSide", algo_order.get("posSide", ""))
            actual_side = algo_order.get("actualSide", "")  # tp / sl

            fill_px = float(order_detail.get("avgPx") or order_detail.get("fillPx") or 0)
            if fill_px <= 0:
                return None
            # 张数 → 币数（fill_quality/trade_records 口径均为币数量）
            contracts = float(order_detail.get("accFillSz") or order_detail.get("fillSz") or 0)
            coin_qty = contracts
            if contracts > 0:
                try:
                    coin_qty = self._okx_client.contracts_to_coins(symbol, contracts)
                except Exception:
                    coin_qty = contracts
            if coin_qty <= 0:
                return None
            fee = abs(float(order_detail.get("fee") or 0))
            pnl = float(order_detail.get("pnl") or 0)
            trade_id = str(order_detail.get("tradeId") or ord_id)
            exit_reason = "take_profit" if actual_side == "tp" else "stop_loss"
            strategy_name = self._infer_strategy_for_symbol(symbol)
            # r228: 生产装配注入 runtime 后，先持久认领 ledger 再产生任何权威记账副作用；
            # 未注入时保留 r173/r218 旧路径（隔离单测兼容）。
            runtime = getattr(self, "_fill_runtime", None)
            if runtime is not None:
                return self._persist_algo_fill_via_ledger(
                    runtime, symbol, algo_order, order_detail, ord_id, side, actual_side,
                    fill_px, contracts, coin_qty, fee, pnl, trade_id, exit_reason,
                    strategy_name)
            # r173：同一成交会被 stale 清理/心跳/下一轮同步重复投递（实盘 0.9s 内
            # 两次）。以 tradeId:ordId 为幂等键，在产生任何副作用前去重；否则
            # journal 重复减仓会把 2+3 的平仓记成 4+6，并写出翻倍的 trades 行。
            dedup_key = f"{trade_id}:{ord_id}"
            processed = getattr(self, "_processed_algo_fill_ids", None)
            if processed is None:
                processed = {}
                self._processed_algo_fill_ids = processed
            if dedup_key in processed:
                logger.info(
                    f"Algo fill duplicate skipped: {symbol} ordId={ord_id} "
                    f"tradeId={trade_id} reason={actual_side}"
                )
                return None
            processed[dedup_key] = time.time()
            max_seen = int(getattr(self, "_processed_algo_fill_ids_max", 512) or 512)
            while len(processed) > max_seen:
                processed.pop(next(iter(processed)))
            # 期望价用触发价（SL/TP 触发价），成交价用成交均价，统一口径计算滑点
            trigger_px = 0.0
            for key in ("slTriggerPx", "tpTriggerPx", "actualPx"):
                try:
                    v = float(algo_order.get(key) or 0)
                except (TypeError, ValueError):
                    v = 0.0
                if v > 0:
                    trigger_px = v
                    break
            expected_px = trigger_px if trigger_px > 0 else fill_px

            strategy_name = self._infer_strategy_for_symbol(symbol)
            # r141（B3-P1）：条件单触发成交设最高优先出场锚（交易所条件单 > 本地保护性
            # 出场）——成交换锚后 60s 内本地保本/分批/移动/策略TP 被仲裁去重。
            try:
                arbiter = getattr(self, "_exit_arbiter", None)
                if arbiter is not None:
                    pos_side = str(algo_order.get("posSide") or order_detail.get("posSide") or "")
                    if not pos_side:  # 净持仓模式：按平仓方向推导（sell 平多 / buy 平空）
                        pos_side = "long" if side == "sell" else "short"
                    arbiter.note_exchange_fill(symbol, pos_side, kind=str(actual_side or "tp"))
            except Exception as e:
                logger.debug(f"Exit arbiter fill anchor skipped: {e}")

            if self._fill_quality_tracker:
                self._fill_quality_tracker.record_fill(
                    order_id=ord_id,
                    symbol=symbol,
                    strategy_name=strategy_name,
                    side=side,
                    expected_price=expected_px,
                    filled_price=fill_px,
                    quantity=coin_qty,
                    order_type=order_detail.get("ordType", "limit") or "limit",
                )

            fill_data = None
            if self._trade_journal:
                fill_data = {
                    "trade_id": trade_id,
                    "symbol": symbol,
                    "strategy_name": strategy_name,
                    "direction": side,  # 平仓方向（buy 平空 / sell 平多），record_fill 据此区分加仓/减仓
                    "price": fill_px,
                    "quantity": coin_qty,
                    "leverage": int(float(order_detail.get("lever") or algo_order.get("lever") or 1)),
                    "fees": fee,
                    "signal_type": "grid_trade",
                    "exit_reason": exit_reason,
                    "trace_id": order_detail.get("trace_id", ""),
                    "is_close": True,
                    # r218: 条件单TP/SL回执的fillPx/fee是交易所真实值，走权威增量口径。
                    "authoritative_fill": True,
                }

            logger.info(
                f"Algo fill recorded: {symbol} {side} ordId={ord_id} algoId={algo_order.get('algoId')} "
                f"px={fill_px} qty={coin_qty} fee={fee} tradeId={trade_id} reason={actual_side}"
            )
            # 无 journal 且无 trade_records 存储时没有可落账的去处，直接返回
            # （同步单测/降级装配不创建后台任务，避免 unawaited coroutine）。
            journal = getattr(self, "_trade_journal", None)
            has_ledger = (getattr(journal, "sqlite_storage", None) is not None
                          if journal else False)
            if fill_data is None and not has_ledger:
                return None
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                logger.warning(
                    f"Algo fill not scheduled for {symbol} tradeId={trade_id}: "
                    f"no running event loop"
                )
                return None
            # 不阻塞同步主流程。必须先 journal.record_fill（以 open 行 id 作为
            # trades 的 stable trade_id）再回写 trade_records，顺序反了会让同一
            # 笔成交因 open 行已关闭而被写成另一条 trades。
            return loop.create_task(self._journal_and_writeback_algo_fill(
                fill_data, symbol, strategy_name, fill_px, coin_qty, fee, pnl,
                exit_reason, trade_id,
            ))
        except Exception as e:
            logger.error(f"Failed to persist algo fill for {symbol}: {e}")
            return None

    def _persist_algo_fill_via_ledger(self, runtime, symbol, algo_order, order_detail,
                                      ord_id, side, actual_side, fill_px, contracts,
                                      coin_qty, fee, pnl, trade_id, exit_reason,
                                      strategy_name):
        """r228：ledger 先认领；重复/终态静默跳过，pending 只做幂等恢复重放。"""
        try:
            journal = getattr(self, "_trade_journal", None)
            fill_data = {
                "trade_id": trade_id, "symbol": symbol, "strategy_name": strategy_name,
                "direction": side, "price": fill_px, "quantity": coin_qty,
                "leverage": int(float(order_detail.get("lever") or algo_order.get("lever") or 1)),
                "fees": fee, "signal_type": "grid_trade", "exit_reason": exit_reason,
                "trace_id": order_detail.get("trace_id", ""), "is_close": True,
                "authoritative_fill": True,
            } if journal is not None else {}
            key = okx_fill_key({"ordId": ord_id, "tradeId": trade_id})
            burst_ts = int(order_detail.get("fillTime") or order_detail.get("uTime")
                           or order_detail.get("cTime") or algo_order.get("uTime") or 0)
            created, row = runtime.ledger.enqueue_claim(
                key, symbol=symbol, source="algo", gross=float(pnl or 0),
                fee=abs(float(fee or 0)), size=float(contracts or 0), px=float(fill_px or 0),
                ord_id=ord_id, trade_id=trade_id, bill_ts_ms=burst_ts,
                coin_qty=float(coin_qty or 0),
                payload={"op": "fill", "fill_data": fill_data},
                strategy_name=strategy_name, direction=str(side or ""), exit_reason=exit_reason)
            if not created:
                if row.get("_coverage_conflict"):
                    logger.warning(
                        f"r245 algo aggregate coverage pending: {symbol} ordId={ord_id} "
                        f"{row.get('_coverage_conflict')}")
                    return None
                status = str(row.get("status") or "")
                if status in ("pending", "journal_applied") and not row.get("group_id"):
                    logger.info(f"r228 algo fill duplicate -> resume outbox: {row.get('claim_key')} status={status}")
                    try:
                        return asyncio.get_running_loop().create_task(runtime.resume(row["claim_key"]))
                    except RuntimeError:
                        return None
                logger.info(
                    f"r228 algo fill duplicate skipped: {symbol} ordId={ord_id} tradeId={trade_id} "
                    f"reason={actual_side} status={status or 'duplicate'}")
                return None
            self._record_algo_fill_observability(
                symbol, algo_order, order_detail, side, actual_side, ord_id,
                strategy_name, fill_px, coin_qty, fee, trade_id)
            try:
                return asyncio.get_running_loop().create_task(runtime.resume(key))
            except RuntimeError:
                logger.warning(f"r228 algo fill claimed without running loop: {key} (outbox will recover)")
                return None
        except Exception as e:
            logger.error(f"Failed to claim algo fill via ledger for {symbol}: {e}")
            return None

    def _record_algo_fill_observability(self, symbol, algo_order, order_detail, side,
                                        actual_side, ord_id, strategy_name, fill_px,
                                        coin_qty, fee, trade_id):
        """与 r218 旧路径同口径的非金融观测（成交质量/出场仲裁锚）。"""
        trigger_px = 0.0
        for key in ("slTriggerPx", "tpTriggerPx", "actualPx"):
            try:
                v = float(algo_order.get(key) or 0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                trigger_px = v
                break
        expected_px = trigger_px if trigger_px > 0 else fill_px
        try:
            arbiter = getattr(self, "_exit_arbiter", None)
            if arbiter is not None:
                pos_side = str(algo_order.get("posSide") or order_detail.get("posSide") or "")
                if not pos_side:
                    pos_side = "long" if side == "sell" else "short"
                arbiter.note_exchange_fill(symbol, pos_side, kind=str(actual_side or "tp"))
        except Exception as e:
            logger.debug(f"Exit arbiter fill anchor skipped: {e}")
        if self._fill_quality_tracker:
            self._fill_quality_tracker.record_fill(
                order_id=ord_id, symbol=symbol, strategy_name=strategy_name, side=side,
                expected_price=expected_px, filled_price=fill_px, quantity=coin_qty,
                order_type=order_detail.get("ordType", "limit") or "limit")
        logger.info(
            f"Algo fill recorded[r228]: {symbol} {side} ordId={ord_id} "
            f"algoId={algo_order.get('algoId')} px={fill_px} qty={coin_qty} fee={fee} "
            f"tradeId={trade_id} reason={actual_side}")

    async def _journal_and_writeback_algo_fill(self, fill_data: Optional[Dict[str, Any]],
                                               symbol: str, strategy_name: str, fill_px: float,
                                               quantity: float, fee: float, pnl: float,
                                               exit_reason: str, trade_id: str):
        """先落 trades（保 stable trade_id），再把成交回写 trade_records open 行。"""
        authoritative_synced = False
        if fill_data is not None and self._trade_journal:
            try:
                await self._trade_journal.record_fill(fill_data)
                authoritative_synced = bool(fill_data.get("authoritative_record_synced"))
            except Exception as e:
                logger.error(
                    f"Algo fill journal write failed for {symbol} tradeId={trade_id}: {e}")
        # r218: TradeJournal已按真实fill同步records才跳过legacy估算回写；未同步/失败保留兜底。
        if authoritative_synced:
            return
        try:
            await asyncio.to_thread(
                self._writeback_algo_fill_to_trade_record,
                symbol, strategy_name, fill_px, quantity, fee, pnl, exit_reason,
            )
        except Exception as e:
            logger.error(
                f"Algo fill trade_records writeback failed for {symbol} "
                f"tradeId={trade_id}: {e}")

    def _writeback_algo_fill_to_trade_record(self, symbol: str, strategy_name: str,
                                             fill_px: float, close_qty: float, fee: float,
                                             pnl: float, exit_reason: str) -> bool:
        """algo TP/SL 成交回写 open 行（r180：跨多条 open 记录 FIFO 分摊 pnl/fee）。

        必须在 journal.record_fill 之后执行：journal 以 open 行 id 作为 trades 的 stable
        trade_id。分摊顺序：同策略 create_time 升序优先，其次其他策略 FIFO（跳过 manual_close）；
        部分减记重算 margin，退完关单并写入末次切片的累计 pnl/fees。
        """
        journal = getattr(self, "_trade_journal", None)
        storage = getattr(journal, "sqlite_storage", None) if journal else None
        if storage is None or close_qty <= 0:
            return False
        try:
            getter = getattr(storage, "get_all_open_records", None)
            if callable(getter):
                recs = [r for r in (getter(symbol) or [])
                        if str(r.get("status") or "open").lower() == "open"
                        and float(r.get("quantity") or 0) > 0
                        and (r.get("exit_reason") or "").strip() != "manual_close"]
            else:
                rec = (storage.get_oldest_open_record(symbol, strategy_name)
                       or storage.get_oldest_open_record(symbol))
                recs = [rec] if rec else []
        except Exception as e:
            logger.error(f"Algo fill writeback lookup failed for {symbol}: {e}")
            return False
        if not recs:
            return False
        recs.sort(key=lambda r: (0 if r.get("strategy_name") == strategy_name else 1,
                                 str(r.get("create_time") or "")))
        total_open = sum(float(r.get("quantity") or 0) for r in recs)
        if total_open + 1e-8 < close_qty:
            logger.warning(
                f"r180 algo fill writeback overflow: {symbol} close_qty={close_qty:.6f} > "
                f"open_total={total_open:.6f} ({len(recs)} records) reason={exit_reason}"
            )
        total_pnl, total_fee = float(pnl or 0), float(fee or 0)
        rem_qty, rem_pnl, rem_fee = float(close_qty), total_pnl, total_fee
        updated = 0
        for rec in recs:
            if rem_qty <= 1e-8:
                break
            rec_id = str(rec.get("id") or "")
            open_qty = float(rec.get("quantity") or 0)
            if not rec_id or open_qty <= 0:
                continue
            slice_qty = min(open_qty, rem_qty)
            if rem_qty - slice_qty <= 1e-8:
                slice_pnl, slice_fee = rem_pnl, rem_fee
            else:
                ratio = slice_qty / float(close_qty)
                slice_pnl, slice_fee = total_pnl * ratio, total_fee * ratio
            rem_qty -= slice_qty
            rem_pnl -= slice_pnl
            rem_fee -= slice_fee
            acc_pnl = float(rec.get("pnl") or 0) + slice_pnl
            acc_fee = float(rec.get("fees") or 0) + slice_fee
            remaining = open_qty - slice_qty
            try:
                if remaining > 1e-8:
                    upd: Dict[str, Any] = {"quantity": remaining, "pnl": acc_pnl, "fees": acc_fee}
                    entry_px = float(rec.get("filled_price") or rec.get("price") or 0)
                    leverage = int(float(rec.get("leverage") or 1) or 1)
                    if entry_px > 0 and leverage > 0:
                        upd["margin"] = remaining * entry_px / leverage
                else:
                    upd = {"status": "closed", "close_time": datetime.now().isoformat(),
                           "exit_reason": exit_reason, "pnl": acc_pnl, "fees": acc_fee,
                           "filled_price": fill_px}
                    margin = float(rec.get("margin") or 0)
                    if margin > 0:
                        upd["pnl_percent"] = acc_pnl / margin * 100
                storage.update_trade_record(rec_id, upd)
                updated += 1
                logger.info(
                    f"Algo fill trade_records {'partial' if remaining > 1e-8 else 'full'}: "
                    f"{symbol} id={rec_id} slice={slice_qty:.6f} remain={max(remaining, 0):.6f} "
                    f"pnl={acc_pnl:.6f} fee={acc_fee:.6f} reason={exit_reason}"
                )
            except Exception as e:
                logger.error(f"Algo fill trade_records writeback failed for {symbol} id={rec_id}: {e}")
        return updated > 0

    def _infer_strategy_for_symbol(self, symbol: str) -> str:
        """从 trade_records 推断该 symbol 的归属策略（用于 algo 触发成交落库 strategy_name）。"""
        try:
            tj = getattr(self, "_trade_journal", None)
            storage = getattr(tj, "sqlite_storage", None) if tj else None
            if storage is None:
                return "grid"
            conn = storage.get_connection()
            try:
                from sqlalchemy import text as _text
                row = conn.execute(_text(
                    "SELECT strategy_name FROM trade_records WHERE symbol = :s "
                    "ORDER BY create_time DESC LIMIT 1"
                ), {"s": symbol}).fetchone()
                if row and row[0]:
                    return str(row[0])
            finally:
                conn.close()
        except Exception:
            pass
        return "grid"

    async def _retry_order(self, order_id: str, order_info: Dict[str, Any]) -> bool:
        """重试放置条件单"""
        symbol = order_info["symbol"]
        side = order_info["side"]
        quantity = order_info["quantity"]
        leverage = order_info["leverage"]
        price = order_info["price"]
        order_type = order_info["type"]

        # 重试前重新校验方向，避免反复提交已知无效价格（sCode 51277）
        close_side = "sell" if side == "long" else "buy"
        if await asyncio.to_thread(
            self._okx_client.validate_conditional_price,
            symbol, order_type, price, pos_side=side, side=close_side
        ) is None:
            logger.warning(f"Skip retrying {order_id}: invalid {order_type} price {price} for {symbol}")
            return False

        try:
            # 复用首次挂单时的 algoClOrdId，保证重试时交易所侧幂等，避免重复挂单
            clordid = order_info.get("clOrdId", "")
            result = await asyncio.to_thread(
                self._okx_client.place_order,
                symbol=symbol,
                side="sell" if side == "long" else "buy",
                order_type="conditional",
                quantity=quantity,
                leverage=leverage,
                stop_price=price,
                reduce_only=True,
                pos_side=side,
                conditional_type=order_type,
                clOrdId=clordid
            )

            if result and not result.get("_failed"):
                new_order_id = result.get("algoId", "") or result.get("ordId", "")
                if new_order_id:
                    # #476: 新 algoId ＝ 新挂单时刻，不沿用首次挂单的 placed_ts
                    order_info = dict(order_info, placed_ts=time.time())
                    self._active_orders[new_order_id] = order_info
                    self._save_active_orders()
                    return True
            return False
        except Exception as e:
            self._categorize_error(e)
            logger.error(f"Retry order failed: {e}")
            return False

    def _check_immediate_trigger(self, symbol: str, side: str, trigger_price: float, order_type: str = "stop_loss") -> bool:
        """检查是否会立即触发（避免"-2021 Order would immediately trigger"错误）

        order_type: "stop_loss" 或 "take_profit"，两者的触发方向相反：
        - 止损：long 的 SL 在市价下方，short 的 SL 在市价上方
        - 止盈：long 的 TP 在市价上方，short 的 TP 在市价下方
        """
        try:
            ticker = self._okx_client.get_ticker(symbol)
            if not ticker:
                return False
            current_price = float(ticker["last"])

            if order_type == "take_profit":
                # 止盈触发方向：long TP 在上方，short TP 在下方
                # long 的 TP 触发价应 > 市价；如果 <= 市价说明已经穿过 → 会立即触发
                if side == "long" and trigger_price <= current_price:
                    logger.warning(f"TP would immediately trigger for {symbol}: current={current_price:.4f}, tp={trigger_price:.4f}")
                    return True
                if side == "short" and trigger_price >= current_price:
                    logger.warning(f"TP would immediately trigger for {symbol}: current={current_price:.4f}, tp={trigger_price:.4f}")
                    return True
            else:
                # 止损触发方向：long SL 在下方，short SL 在上方
                # long 的 SL 触发价应 < 市价；如果 >= 市价说明已经穿过 → 会立即触发
                if side == "long" and trigger_price >= current_price:
                    logger.warning(f"Stop loss would immediately trigger for {symbol}: current={current_price:.4f}, sl={trigger_price:.4f}")
                    return True
                if side == "short" and trigger_price <= current_price:
                    logger.warning(f"Stop loss would immediately trigger for {symbol}: current={current_price:.4f}, sl={trigger_price:.4f}")
                    return True

            return False
        except Exception as e:
            logger.error(f"Failed to check immediate trigger: {e}")
            return False

    def _get_algo_place_lock(self, key: str) -> asyncio.Lock:
        """r180：惰性获取条件单挂单锁（__new__ 构造的测试实例亦可创建）。"""
        locks = getattr(self, "_algo_place_locks", None)
        if locks is None:
            locks = {}
            self._algo_place_locks = locks
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    def _check_existing_sl(self, symbol: str, side: str, trigger_price: float):
        """r180：返回 (handled, existing_oid, stale_oid)；价差 >1% 由调用方撤旧重挂，不在此发 REST。"""
        if not self._has_active_order(symbol, side, "stop_loss"):
            return False, None, None
        existing_oid, existing_price = None, 0.0
        for oid, o in self._active_orders.items():
            if o.get("symbol") == symbol and o.get("side") == side and o.get("type") == "stop_loss":
                existing_oid = oid
                existing_price = float(o.get("price", 0) or 0)
                break
        if existing_oid and existing_price > 0 and trigger_price > 0:
            drift = abs(existing_price - trigger_price) / trigger_price
            if drift > 0.01:
                logger.info(
                    f"P2: Replacing stale SL for {symbol}: "
                    f"old={existing_price:.4f} new={trigger_price:.4f} (drift={drift:.2%})"
                )
                return False, None, existing_oid
            logger.info(f"SL already active for {symbol} (drift={drift:.2%}), return existing as success")
            return True, existing_oid, None
        logger.info(f"SL already active for {symbol} (unknown price), return existing as success")
        return True, existing_oid, None

    def _normalize_algo_quantity(self, symbol: str, quantity: float) -> float:
        """r231: store the executable lot-rounded coin qty, not the requested float.

        Live XRP heartbeat TP requested 3.5 coins, OKX placed 0.03 contracts
        (=3.0 coins), but local cache kept 3.5. That made active TP headroom
        wrong (8.5 vs exchange 8.0). If the client has no real contract helpers
        (simple unit mocks), keep legacy behaviour instead of failing placement.
        """
        try:
            raw = float(quantity)
        except (TypeError, ValueError):
            return 0.0
        if raw <= 0:
            return 0.0
        try:
            contracts = self._okx_client.coin_to_contracts(symbol, raw)
            rounded = self._okx_client.round_quantity_to_lot(symbol, contracts, round_up=False)
            rounded_f = float(rounded)
            if rounded_f <= 0:
                return 0.0
            coins = self._okx_client.contracts_to_coins(symbol, rounded_f)
            result = float(coins)
            if result > 0 and math.isfinite(result):
                return result
        except Exception:
            pass
        return raw

    def _cap_algo_qty_to_net(self, symbol: str, side: str, order_type: str,
                             quantity: float, net_pos: float, replace_existing: bool) -> float:
        """r180：条件单量按净仓上限校验——min(请求量, 净仓) 后再扣同向同类在挂量防超量。"""
        if net_pos < quantity:
            logger.warning(
                f"#219 {symbol} {order_type} 净仓 {net_pos} < 请求量 {quantity}，"
                f"按净仓注册（fail-loud，不静默缩量）"
            )
            quantity = net_pos
        if quantity <= 0:
            logger.info(f"#219 {symbol} {order_type} 净仓为 0，跳过注册")
            return 0.0
        if replace_existing:
            return quantity
        used = 0.0
        for o in self._active_orders.values():
            if o.get("symbol") == symbol and o.get("side") == side and o.get("type") == order_type:
                try:
                    used += float(o.get("quantity", 0) or 0)
                except (TypeError, ValueError):
                    continue
        headroom = net_pos - used
        tol = max(1e-8, abs(net_pos) * 1e-6)
        if headroom <= tol:
            logger.warning(
                f"r180 {symbol} {order_type} 净仓 {net_pos:.6f} 已被在挂量 {used:.6f} 覆盖，"
                f"无剩余额度跳过新挂（防超量）"
            )
            return 0.0
        if quantity > headroom + tol:
            logger.warning(
                f"r180 {symbol} {order_type} 请求量 {quantity:.6f} 超过净仓余量 "
                f"{headroom:.6f}（net={net_pos:.6f}, active={used:.6f}），按净仓上限缩量"
            )
            quantity = headroom
        return quantity

    async def _retry_sl_after_51261(self, symbol: str, side: str, close_side: str, quantity: float,
                                    trigger_price: float, leverage: int, is_new_position: bool,
                                    clordid: str) -> Optional[str]:
        """r180：51261 清理后单次重试 SL；成功则登记并返回 algoId。"""
        cleaned = await self._handle_51261_overflow()
        if cleaned <= 0:
            return None
        logger.info(f"51261 retry after cleaning {cleaned} orders for {symbol}")
        retry_result = await asyncio.to_thread(
            self._okx_client.place_order,
            symbol=symbol, side=close_side, order_type="conditional", quantity=quantity,
            leverage=leverage, stop_price=trigger_price, reduce_only=True,
            pos_side=side, conditional_type="stop_loss", clOrdId=clordid
        )
        if not (retry_result and not retry_result.get("_failed")):
            return None
        order_id = retry_result.get("algoId", "") or retry_result.get("ordId", "")
        if not order_id:
            return None
        stored_quantity = await asyncio.to_thread(self._normalize_algo_quantity, symbol, quantity)
        self._active_orders[order_id] = {
            "symbol": symbol, "side": side, "type": "stop_loss",
            "price": trigger_price, "quantity": stored_quantity,
            "leverage": leverage, "is_algo": True,
            "is_new_position": is_new_position, "placed_ts": time.time(),
        }
        self._save_active_orders()
        self._placed_count += 1
        self._record_placement_success(symbol)
        self._add_audit_entry("place_stop_loss", symbol, order_id,
                              {"price": trigger_price, "quantity": quantity, "side": side})
        logger.info(f"Stop loss placed after 51261 cleanup for {symbol}: {trigger_price:.4f}")
        return order_id

    async def place_stop_loss(self, symbol: str, side: str, quantity: float, trigger_price: float,
                              leverage: int, is_new_position: bool = True, replace_existing: bool = False,
                              stop_client_id: Optional[str] = None) -> Optional[str]:
        """r180：按 (symbol,side) 串行化；锁内先查等价 SL/撤旧，再挂单（防并发双挂）。
        r187 B：提交全程登记共享 per-(symbol,side) 在途表（孤儿路径/兜底路径同表判重）；
        `stop_client_id` 可由调用方指定幂等号（孤儿路径沿用 ORPHAN 幂等号，默认不变）。"""
        async with self._get_algo_place_lock(f"sl:{symbol}:{side}"):
            if not replace_existing:
                handled, existing_oid, stale_oid = self._check_existing_sl(symbol, side, trigger_price)
                if handled:
                    return existing_oid
                if stale_oid:
                    self.cancel_conditional_order(symbol, stale_oid)
            _sl_registry = get_sl_inflight_registry()
            _sl_token = await _sl_registry.abegin(symbol, side, "conditional_order_manager",
                                                  ttl_sec=60.0, wait_sec=2.0)
            try:
                return await self._place_stop_loss_serialized(
                    symbol, side, quantity, trigger_price, leverage, is_new_position, replace_existing,
                    stop_client_id=stop_client_id)
            finally:
                if _sl_token:
                    _sl_registry.end(_sl_token)

    def has_active_stop_loss(self, symbol: str, side: str) -> bool:
        """r187 B：是否已有在挂/在途的止损保护（stop_loss/move_stop，含共享在途登记）。"""
        try:
            if get_sl_inflight_registry().has_inflight(symbol, side):
                return True
        except Exception:
            pass
        for o in getattr(self, "_active_orders", {}).values():
            if (o.get("symbol") == symbol and o.get("side") == side
                    and o.get("type") in ("stop_loss", "move_stop")):
                return True
        return False

    def _existing_stop_loss_oid(self, symbol: str, side: str) -> Optional[str]:
        for oid, o in getattr(self, "_active_orders", {}).items():
            if (o.get("symbol") == symbol and o.get("side") == side
                    and o.get("type") in ("stop_loss", "move_stop")):
                return str(oid)
        return None

    async def place_orphan_stop_loss(self, symbol: str, side: str, quantity: float, trigger_price: float,
                                     leverage: int, stop_client_id: Optional[str] = None,
                                     is_new_position: bool = True) -> Optional[str]:
        """r187 B：孤儿仓保护性止损——与引擎 SL 共享 per-(symbol,side) 锁与在途登记。

        锁内已有在挂/在途 SL → 放弃新挂并返回既有 id（覆盖 r183「引擎 SL 慢响应期间孤儿路径重复挂」）；
        否则经 `_place_stop_loss_serialized` 提交并登记 `_active_orders`（ForeignAlgoScope 按 algoId 认领，
        消除 `#205 非本系统条件单不认领` 与交易所/本地计数不一致）。手动白名单仓仍不触碰。
        """
        if is_protected_symbol(symbol, "孤儿持仓保护性止损"):
            guard_skip_receipt(symbol, "孤儿持仓保护性止损")
            return None
        async with self._get_algo_place_lock(f"sl:{symbol}:{side}"):
            existing = self._existing_stop_loss_oid(symbol, side)
            if existing:
                logger.info(f"orphan stop loss skipped for {symbol} {side}: active SL {existing} already tracked")
                return existing
            _sl_registry = get_sl_inflight_registry()
            _sl_token = await _sl_registry.abegin(symbol, side, "orphan_stop_loss", ttl_sec=60.0, wait_sec=0.5)
            if _sl_token is None:
                logger.info(f"orphan stop loss skipped for {symbol} {side}: in-flight SL held by other owner")
                return None
            try:
                return await self._place_stop_loss_serialized(
                    symbol, side, quantity, trigger_price, leverage, is_new_position, False,
                    stop_client_id=stop_client_id)
            finally:
                if _sl_token:
                    _sl_registry.end(_sl_token)

    async def _place_stop_loss_serialized(self, symbol: str, side: str, quantity: float,
                                          trigger_price: float, leverage: int,
                                          is_new_position: bool = True,
                                          replace_existing: bool = False,
                                          stop_client_id: Optional[str] = None) -> Optional[str]:
        """SL 挂单主体（须持 sl 锁；等价检查/撤旧已由 place_stop_loss 完成）。"""
        try:
            close_side = "sell" if side == "long" else "buy"
            clordid = stop_client_id or self._gen_algo_cl_ord_id(symbol, side, "stop_loss", trigger_price, nonce=(uuid.uuid4().hex[:6] if replace_existing else None))
            # 企业级强化：熔断器（连续失败暂停下单）与防重（同一持仓方向仅一张止损）
            if not self._circuit_breaker_allows(symbol):
                logger.warning(f"Circuit breaker open, skip placing SL for {symbol}")
                return None
            # P2-7: 限流检查 — 超限时短暂等待而非静默丢弃
            if not self._check_rate_limit(symbol):
                wait_sec = min(self._rate_limit_window_sec, 5.0)
                logger.info(f"Rate limit hit for {symbol} SL, waiting {wait_sec:.1f}s before retry")
                await asyncio.sleep(wait_sec)
                if not self._check_rate_limit(symbol):
                    logger.warning(f"Rate limit still exceeded for {symbol} after wait, skip placing SL")
                    return None
            # 校验止损价方向，避免反复提交无效止损价
            if await asyncio.to_thread(
                self._okx_client.validate_conditional_price,
                symbol, "stop_loss", trigger_price, pos_side=side, side=close_side
            ) is None:
                logger.warning(f"Skip placing SL for {symbol}: invalid price {trigger_price} vs market")
                return None
            # 风险控制：存量仓位不自动重置止损（避免瞬间平仓）
            if not is_new_position:
                if await asyncio.to_thread(self._check_immediate_trigger, symbol, side, trigger_price):
                    logger.warning(f"Skip placing SL for existing position {symbol}: would immediately trigger")
                    return None
            # #219: 净模式 reduceOnly 量校正 + r180 按净仓上限校验（扣减同向在挂量）
            net_pos = await self._get_net_position_for_symbol(symbol, side)
            if net_pos is None:
                logger.warning(f"#219 {symbol} SL 持仓查询失败，跳过注册（fail-closed）")
                return None
            quantity = self._cap_algo_qty_to_net(symbol, side, "stop_loss", quantity, net_pos, replace_existing)
            if quantity <= 0:
                return None
            stored_quantity = await asyncio.to_thread(self._normalize_algo_quantity, symbol, quantity)
            if stored_quantity <= 0:
                logger.warning(f"#219 {symbol} stop_loss normalized lot qty is zero, skip registration")
                return None
            # r180：挂前重查 has_sl（含 move_stop），并发心跳/执行器已挂则放弃重复挂单
            if not replace_existing:
                hit_oid = next((oid for oid, o in self._active_orders.items()
                                if o.get("symbol") == symbol and o.get("side") == side
                                and o.get("type") in ("stop_loss", "move_stop")), None)
                if hit_oid:
                    logger.warning(f"r180 {symbol} SL 挂前重查命中在挂单 {hit_oid}，放弃重复挂单")
                    return hit_oid
            # P2-2: 记录下单耗时
            placement_start = time.time()
            result = await asyncio.to_thread(
                self._okx_client.place_order,
                symbol=symbol,
                side=close_side,
                order_type="conditional",
                quantity=quantity,
                leverage=leverage,
                stop_price=trigger_price,
                reduce_only=True,
                pos_side=side,
                conditional_type="stop_loss",
                clOrdId=clordid
            )
            placement_latency = time.time() - placement_start
            self._placement_latencies.append(placement_latency)
            if len(self._placement_latencies) > self._placement_latencies_max:
                self._placement_latencies.pop(0)
            if result and not result.get("_failed"):
                order_id = result.get("algoId", "") or result.get("ordId", "")
                if order_id:
                    self._active_orders[order_id] = {
                        "symbol": symbol,
                        "side": side,
                        "type": "stop_loss",
                        "price": trigger_price,
                        "quantity": stored_quantity,
                        "leverage": leverage,
                        "is_algo": True,
                        "is_new_position": is_new_position,
                        "placed_ts": time.time(),       # P1-5: 挂单时刻，供确认超时审计
                        "validation_state": "pending",  # P1-5: pending → confirmed / missing
                    }
                    self._save_active_orders()
                    self._placed_count += 1
                    self._record_placement_success(symbol)
                    self._record_placement_for_rate_limit(symbol)  # P2-7: 记录下单用于限流
                    self._add_audit_entry("place_stop_loss", symbol, order_id,
                                          {"price": trigger_price, "quantity": quantity, "side": side})
                    logger.info(f"Stop loss placed for {symbol}: {trigger_price:.4f} (algoId={order_id})")
                    # P1-6: 异步验证条件单是否真的在交易所激活
                    asyncio.create_task(self._validate_placement_async(symbol, order_id, "stop_loss"))
                    return order_id
                # 成功但无 order_id（API 返回格式变化），保守按失败处理
                self._failed_placement_count += 1
                self._record_placement_failure(symbol)
                logger.warning(f"Stop loss placed but no algoId returned: {result}")
            else:
                # 失败：先检查特殊错误码
                s_code = str(result.get("sCode", "") or "")
                # 51068: 重复订单 — 已存在于交易所，同步即可
                if s_code == "51068":
                    return self._handle_51068_duplicate(symbol, side, result)
                # 51261: 订单超限 — 清理后重试一次
                if s_code == "51261":
                    logger.warning(f"51261 overflow for {symbol}, cleaning stale orders...")
                    retry_oid = await self._retry_sl_after_51261(
                        symbol, side, close_side, quantity, trigger_price, leverage,
                        is_new_position, clordid)
                    if retry_oid:
                        return retry_oid
                # 网络/限流类进重试队列，参数错误直接记 failed_orders
                self._failed_placement_count += 1
                self._record_placement_failure(symbol)
                self._categorize_error(Exception(result.get("sMsg", "unknown")), s_code=s_code)  # P2-5: 传递错误码
                self._queue_failed_order("pending_sl", symbol, side, "stop_loss",
                                         trigger_price, quantity, leverage, clordid, result)
            return None
        except Exception as e:
            self._categorize_error(e)
            self._failed_placement_count += 1
            self._record_placement_failure(symbol)
            logger.error(f"Failed to place stop loss: {e}")
            self._queue_failed_order("pending_sl", symbol, side, "stop_loss",
                                     trigger_price, quantity, leverage, clordid,
                                     {"_failed": True, "sCode": "exception", "sMsg": str(e)})
            return None

    async def place_take_profit(self, symbol: str, side: str, quantity: float, trigger_price: float,
                                leverage: int, replace_existing: bool = False) -> Optional[str]:
        """放置止盈条件单；replace_existing=True 跳过同价防重短路（fail-closed 替换，由调用方成功后撤旧单）。"""
        try:
            close_side = "sell" if side == "long" else "buy"
            clordid = self._gen_algo_cl_ord_id(symbol, side, "take_profit", trigger_price, nonce=(uuid.uuid4().hex[:6] if replace_existing else None))
            # 企业级强化：熔断器 + 防重（分段止盈按价位去重，仅拦截完全相同的重复单）
            if not self._circuit_breaker_allows(symbol):
                logger.warning(f"Circuit breaker open, skip placing TP for {symbol}")
                return None
            # P2-7: 限流检查 — 超限时短暂等待而非静默丢弃
            if not self._check_rate_limit(symbol):
                wait_sec = min(self._rate_limit_window_sec, 5.0)
                logger.info(f"Rate limit hit for {symbol} TP, waiting {wait_sec:.1f}s before retry")
                await asyncio.sleep(wait_sec)
                if not self._check_rate_limit(symbol):
                    logger.warning(f"Rate limit still exceeded for {symbol} after wait, skip placing TP")
                    return None
            if self._has_active_order(symbol, side, "take_profit", trigger_price) and not replace_existing:
                logger.info(f"Skip placing TP for {symbol}: active take_profit at {trigger_price} already exists")
                return None
            # 校验止盈价方向，避免反复提交被交易所以 sCode 51277 拒绝
            if await asyncio.to_thread(
                self._okx_client.validate_conditional_price,
                symbol, "take_profit", trigger_price, pos_side=side, side=close_side
            ) is None:
                logger.warning(f"Skip placing TP for {symbol}: invalid price {trigger_price} vs market")
                return None
            # #219: 净模式 reduceOnly 量校正 + r180 按净仓上限校验（扣减同向在挂 TP）
            net_pos = await self._get_net_position_for_symbol(symbol, side)
            if net_pos is None:
                logger.warning(f"#219 {symbol} TP 持仓查询失败，跳过注册（fail-closed）")
                return None
            quantity = self._cap_algo_qty_to_net(symbol, side, "take_profit", quantity, net_pos, replace_existing)
            if quantity <= 0:
                return None
            stored_quantity = await asyncio.to_thread(self._normalize_algo_quantity, symbol, quantity)
            if stored_quantity <= 0:
                logger.warning(f"#219 {symbol} take_profit normalized lot qty is zero, skip registration")
                return None
            # P2-2: 记录下单耗时
            placement_start = time.time()
            result = await asyncio.to_thread(
                self._okx_client.place_order,
                symbol=symbol,
                side=close_side,
                order_type="conditional",
                quantity=quantity,
                leverage=leverage,
                stop_price=trigger_price,
                reduce_only=True,
                pos_side=side,
                conditional_type="take_profit",
                clOrdId=clordid
            )
            placement_latency = time.time() - placement_start
            self._placement_latencies.append(placement_latency)
            if len(self._placement_latencies) > self._placement_latencies_max:
                self._placement_latencies.pop(0)

            if result and not result.get("_failed"):
                order_id = result.get("algoId", "") or result.get("ordId", "")
                if order_id:
                    self._active_orders[order_id] = {
                        "symbol": symbol,
                        "side": side,
                        "type": "take_profit",
                        "price": trigger_price,
                        "quantity": stored_quantity,
                        "leverage": leverage,
                        "is_algo": True, "placed_ts": time.time(),   # #476: 与 SL 同口径
                    }
                    self._save_active_orders()
                    self._placed_count += 1
                    self._record_placement_success(symbol)
                    self._record_placement_for_rate_limit(symbol)  # P2-7: 记录下单用于限流
                    self._add_audit_entry("place_take_profit", symbol, order_id,
                                          {"price": trigger_price, "quantity": quantity, "side": side})
                    logger.info(f"Take profit placed for {symbol}: {trigger_price:.4f} (algoId={order_id})")
                    # P1-6: 异步验证条件单是否真的在交易所激活
                    asyncio.create_task(self._validate_placement_async(symbol, order_id, "take_profit"))
                    return order_id
                # 成功但无 order_id（API 返回格式变化），保守按失败处理
                self._failed_placement_count += 1
                self._record_placement_failure(symbol)
                logger.warning(f"Take profit placed but no algoId returned: {result}")
            else:
                # 失败：先检查特殊错误码
                s_code = str(result.get("sCode", "") or "")
                # 51068: 重复订单 — 已存在于交易所，同步即可
                if s_code == "51068":
                    return self._handle_51068_duplicate(symbol, side, result)
                # 51261: 订单超限 — 清理后重试一次
                if s_code == "51261":
                    logger.warning(f"51261 overflow for {symbol}, cleaning stale orders...")
                    cleaned = await self._handle_51261_overflow()
                    if cleaned > 0:
                        logger.info(f"51261 retry after cleaning {cleaned} orders for {symbol}")
                        retry_result = await asyncio.to_thread(
                            self._okx_client.place_order,
                            symbol=symbol,
                            side=close_side,
                            order_type="conditional",
                            quantity=quantity,
                            leverage=leverage,
                            stop_price=trigger_price,
                            reduce_only=True,
                            pos_side=side,
                            conditional_type="take_profit",
                            clOrdId=clordid
                        )
                        if retry_result and not retry_result.get("_failed"):
                            order_id = retry_result.get("algoId", "") or retry_result.get("ordId", "")
                            if order_id:
                                stored_quantity = await asyncio.to_thread(
                                    self._normalize_algo_quantity, symbol, quantity)
                                self._active_orders[order_id] = {
                                    "symbol": symbol, "side": side, "type": "take_profit",
                                    "price": trigger_price, "quantity": stored_quantity,
                                    "leverage": leverage, "is_algo": True, "placed_ts": time.time(),
                                }
                                self._save_active_orders()
                                self._placed_count += 1
                                self._record_placement_success(symbol)
                                self._add_audit_entry("place_take_profit", symbol, order_id,
                                                      {"price": trigger_price, "quantity": quantity, "side": side})
                                logger.info(f"Take profit placed after 51261 cleanup for {symbol}: {trigger_price:.4f}")
                                return order_id
                # 网络/限流类进重试队列，参数错误直接记 failed_orders
                self._failed_placement_count += 1
                self._record_placement_failure(symbol)
                self._categorize_error(Exception(result.get("sMsg", "unknown")), s_code=s_code)  # P2-5: 传递错误码
                self._queue_failed_order("pending_tp", symbol, side, "take_profit",
                                         trigger_price, quantity, leverage, clordid, result)

            return None
        except Exception as e:
            self._categorize_error(e)
            self._failed_placement_count += 1
            self._record_placement_failure(symbol)
            logger.error(f"Failed to place take profit: {e}")
            self._queue_failed_order("pending_tp", symbol, side, "take_profit",
                                     trigger_price, quantity, leverage, clordid,
                                     {"_failed": True, "sCode": "exception", "sMsg": str(e)})
            return None

    def _min_tp_stage_edge_pct(self) -> float:
        """r122：单档 TP 的最小净边际（占价格比例）= N × 往返 taker 费。

        背景：MFE p50 0.37%，taker 往返 ~0.1% 再叠加滑点 p90 0.17%/侧；
        距离过近的 TP 档落袋即负期望。N 由 adaptive_tp_sl.min_tp_cost_mult 配置，
        默认 0=关闭（保持旧行为），生产配置 3.0。
        """
        try:
            cfg = (self.config or {}).get("adaptive_tp_sl", {}) or {}
            mult = float(cfg.get("min_tp_cost_mult", 0.0) or 0.0)
            fee = float((self.config or {}).get("execution", {}).get("taker_fee", 0.0005) or 0.0005)
            return max(0.0, mult * 2.0 * fee)
        except (TypeError, ValueError):
            return 0.0

    def _tp_stage_edge_ok(self, entry_price: float, tp_price: float) -> bool:
        """r122：档位距离 < 最小净边际则不发单（费用/滑点会吃掉这类 TP）。"""
        min_edge = self._min_tp_stage_edge_pct()
        if min_edge <= 0 or entry_price <= 0:
            return True
        return abs(float(tp_price) - float(entry_price)) / float(entry_price) >= min_edge

    def resolve_staged_tp_levels(self, entry_price: float, base_tp_price: float,
                                 side: str) -> List[Tuple[float, float, str]]:
        """r142（B3-P2）：阶梯 TP 档位解析——固定 pct 距离优先，缺省回退 ratio×TP 距离。

        读取 adaptive_tp_sl.staged_tp.levels（level 可带 pct/close_ratio/ratio）；
        无配置时回落旧口径 near=0.6×range / mid=base_tp / far=1.5×range，配比 0.4/0.5/0.1。
        返回 [(price, close_ratio, stage_name)]；3 档命名 near/mid/far，其余 stage_N。
        """
        try:
            cfg = (self.config or {}).get("adaptive_tp_sl", {}) or {}
            levels = (cfg.get("staged_tp") or {}).get("levels") or []
        except AttributeError:
            levels = []
        if not levels:
            levels = [
                {"ratio": 0.6, "close_ratio": 0.4},
                {"ratio": 1.0, "close_ratio": 0.5},
                {"ratio": 1.5, "close_ratio": 0.1},
            ]

        entry = float(entry_price)
        base = float(base_tp_price)
        is_long = str(side).lower() in ("long", "buy")
        tp_range = (base - entry) if is_long else (entry - base)

        n = len(levels)
        names = ["near", "mid", "far"] if n == 3 else [f"stage_{i + 1}" for i in range(n)]
        stages: List[Tuple[float, float, str]] = []
        for i, lv in enumerate(levels):
            try:
                close_ratio = float(lv.get("close_ratio", 0.0) or 0.0)
                pct = float(lv.get("pct", 0.0) or 0.0)
                ratio = float(lv.get("ratio", 1.0) or 1.0)
            except (TypeError, ValueError):
                close_ratio, pct, ratio = 0.0, 0.0, 1.0
            dist = entry * pct if pct > 0 else tp_range * ratio
            price = entry + dist if is_long else entry - dist
            stages.append((price, close_ratio, names[i]))
        return stages

    async def place_staged_take_profit(self, symbol: str, side: str, total_quantity: float,
                                       base_tp_price: float, entry_price: float, leverage: int) -> List[str]:
        """
        分段止盈（r142 起档位由 resolve_staged_tp_levels 解析）：
        - 默认 near=0.6% 固定距离 40%、mid=1.35% 50%、far=2.2% 仅尾仓 10%（config pct 驱动）；
        - 无 pct 配置时回退旧口径 near=0.6×range / mid=base_tp / far=1.5×range。
        """
        placed_order_ids = []

        try:
            stages = self.resolve_staged_tp_levels(entry_price, base_tp_price, side)
            close_ratios = [r for _, r, _ in stages]
            # 企业级：分段落袋张数精确分配（前 N-1 档向下取整、最后一档用剩余量），
            # 确保各档合计 == 总持仓张数，避免每档独立 round_up 导致 TP 超挂。
            stage_qtys = await asyncio.to_thread(self.allocate_staged_quantities, symbol, total_quantity, close_ratios)

            for (tp_price, ratio, stage_name), stage_qty in zip(stages, stage_qtys):
                # 账本一致性（修复4）：stage_qty 保持币数交 place_take_profit；仅用张数取整结果做最小手数判断
                _stage_contracts = await asyncio.to_thread(self._okx_client.coin_to_contracts, symbol, stage_qty)
                contracts_check = await asyncio.to_thread(self._okx_client.round_quantity_to_lot, symbol, _stage_contracts, round_up=False)
                if contracts_check <= 0:
                    logger.warning(f"Staged TP {stage_name} qty too small for {symbol}, skipping")
                    continue
                # 验证止盈价格合理性
                if side == "long" and tp_price <= entry_price:
                    logger.warning(f"Staged TP {stage_name} price {tp_price:.4f} <= entry {entry_price:.4f}, skipping")
                    continue
                elif side == "short" and tp_price >= entry_price:
                    logger.warning(f"Staged TP {stage_name} price {tp_price:.4f} >= entry {entry_price:.4f}, skipping")
                    continue
                # r122：TP 距离 < N×往返费 → 净期望为负，不挂该档（配置 0=关闭）
                if not self._tp_stage_edge_ok(entry_price, tp_price):
                    logger.warning(
                        f"Staged TP {stage_name} edge "
                        f"{abs(tp_price - entry_price) / entry_price:.4%} < min "
                        f"{self._min_tp_stage_edge_pct():.4%} (费用门槛), skipping")
                    continue
                order_id = await self.place_take_profit(
                    symbol=symbol,
                    side=side,
                    quantity=stage_qty,
                    trigger_price=round(tp_price, 4),
                    leverage=leverage
                )
                if order_id:
                    placed_order_ids.append(order_id)
                    logger.info(f"Staged TP {stage_name} placed for {symbol}: {tp_price:.4f} ({ratio*100:.0f}%)")
                else:
                    logger.warning(f"Staged TP {stage_name} failed for {symbol}: {tp_price:.4f}")

            return placed_order_ids
        except Exception as e:
            logger.error(f"Failed to place staged take profit: {e}")
            return placed_order_ids

    def allocate_staged_quantities(self, symbol: str, total_quantity: float,
                                   ratios: List[float]) -> List[float]:
        """分段落袋币数精确分配，确保各档张数合计 == 总持仓张数。

        - 总张数 = coin_to_contracts(total_quantity) 向下取整到 lot
        - 前 N-1 档：总张数 * ratio 向下取整到 lot
        - 最后一档：剩余张数
        - 每档转回币数返回（底层 place_order 再做 coin→contracts，结果稳定不跳格）
        """
        from decimal import Decimal, ROUND_DOWN

        info = self._okx_client.get_instrument_info(symbol) or {}
        ct_val = Decimal(str(info.get("ctVal", "1") or "1"))
        lot_sz = Decimal(str(info.get("lotSz", "1") or "1"))
        if ct_val <= 0 or lot_sz <= 0:
            # 无合约信息时退化为简单比例分配（保持原行为）
            total = Decimal(str(total_quantity))
            return [float(total * Decimal(str(r))) for r in ratios]

        # 总张数用底层 round_quantity_to_lot 计算（与 place_order 口径一致），
        # 避免 Decimal 与 float 对「币数→张数」取整产生歧义导致合计超挂。
        total_contracts = Decimal(str(
            self._okx_client.round_quantity_to_lot(
                symbol, self._okx_client.coin_to_contracts(symbol, total_quantity), round_up=False
            )
        ))
        n = len(ratios)
        total_lots = int((total_contracts / lot_sz).to_integral_value(rounding=ROUND_DOWN)) if lot_sz > 0 else 0

        # r121 起小资金优先近档；r142（B3-P2）升级为：总张数 < 档位数时全部给最近档、
        # 其余档 0（0 量档在放置时跳过）→ 实际退化为「单档近 TP」全量出。
        # 旧 r121 的「每档 1 张」会把 2 张拆成 [1,1,0]（近档只锁一半），现改为 [2,0,0]。
        if 0 < total_lots < n:
            stage_lots = [total_lots * lot_sz] + [Decimal("0")] * (n - 1)
            return [float(lots * ct_val) for lots in stage_lots]

        allocated = Decimal("0")
        coins = []
        for i, r in enumerate(ratios):
            if i == n - 1:
                stage = total_contracts - allocated  # 最后一档用剩余量，确保合计 == total_contracts
            else:
                stage = (total_contracts * Decimal(str(r))).quantize(lot_sz, rounding=ROUND_DOWN)
            allocated += stage
            coins.append(float(stage * ct_val))
        return coins

    def cancel_conditional_order(self, symbol: str, order_id: str):
        """取消条件单"""
        try:
            order_info = self._active_orders.get(order_id)
            if not order_info:
                logger.warning(f"Order {order_id} not found in active orders")
                return False

            if order_info.get("is_algo"):
                result = self._okx_client.cancel_algo_order(symbol, order_id)
            else:
                result = self._okx_client.cancel_order(symbol, order_id)

            if result:
                self._active_orders.pop(order_id, None)
                self._save_active_orders()
                self._add_audit_entry("cancel", symbol, order_id, {"status": "success"})
                logger.info(f"Canceled conditional order: {order_id} for {symbol}")
                return True
            else:
                self._add_audit_entry("cancel", symbol, order_id, {"status": "failed"})
                logger.warning(f"Failed to cancel order: {order_id}")
                return False
        except Exception as e:
            logger.error(f"Failed to cancel conditional order: {e}")
            return False

    def has_active_conditional_orders(self, symbol: str, order_type: str = None) -> bool:
        """P0-4: 检查指定品种是否有活跃的条件单（用于防止双重触发）
        Args:
            symbol: 品种名称
            order_type: 可选，过滤条件单类型（"stop_loss" / "take_profit" / None 表示任意）
        Returns:
            bool: 是否有活跃的条件单
        """
        try:
            for order_id, order_info in self._active_orders.items():
                if order_info["symbol"] != symbol:
                    continue
                if order_type:
                    # 检查条件单的 type 字段
                    if order_info.get("type") == order_type:
                        return True
                else:
                    return True
            return False
        except Exception as e:
            logger.error(f"Error checking active conditional orders for {symbol}: {e}")
            return False

    def cancel_all_conditional_orders(self, symbol: str = None, pos_side: str = None):
        """取消条件单（pos_side 过滤用于对冲模式只撤已平仓单边，保留另一侧保护）"""
        try:
            if symbol:
                orders_to_cancel = [
                    (order_id, order_info) for order_id, order_info in self._active_orders.items()
                    if order_info["symbol"] == symbol and (pos_side is None or order_info.get("side") == pos_side)
                ]
            else:
                orders_to_cancel = list(self._active_orders.items())

            success_count = 0
            for order_id, order_info in orders_to_cancel:
                try:
                    if order_info.get("is_algo"):
                        cancelled = self._okx_client.cancel_algo_order(order_info["symbol"], order_id)
                    else:
                        cancelled = self._okx_client.cancel_order(order_info["symbol"], order_id)
                    if not cancelled:
                        logger.warning(f"Cancel unconfirmed, kept registered: {order_id}")
                        continue
                    success_count += 1
                    self._active_orders.pop(order_id, None)
                except Exception as e:
                    logger.error(f"Failed to cancel order {order_id}: {e}")

            self._save_active_orders()

            logger.info(f"Canceled {success_count}/{len(orders_to_cancel)} conditional orders" + (f" for {symbol}" if symbol else ""))
        except Exception as e:
            logger.error(f"Failed to cancel conditional orders: {e}")

    async def _collect_sl_orders_for_sync(self, symbol: str, direction: str) -> List[Tuple[str, Dict[str, Any]]]:
        """r178：收集现存 SL（本地缓存优先；缺失时向交易所兜底恢复，恢复单 quantity=0 由调用方回退净仓）。"""
        sl_orders = [
            (oid, info) for oid, info in self._active_orders.items()
            if info.get("symbol") == symbol and info.get("type") == "stop_loss"
            and info.get("side") in (direction, "net", "")
        ]
        if sl_orders:
            return sl_orders
        try:
            exchange_algos = await self._okx_client.get_algo_orders_async()
        except Exception:
            exchange_algos = None
        for algo in exchange_algos or []:
            if algo.get("instId") != symbol:
                continue
            algo_id = algo.get("algoId", "")
            sl_px = _safe_float(algo.get("slTriggerPx"), 0.0) or 0.0
            if not algo_id or sl_px <= 0 or algo_id in self._active_orders:
                continue
            self._active_orders[algo_id] = {
                "symbol": symbol,
                "side": algo.get("posSide", "net"),
                "type": "stop_loss",
                "price": sl_px,
                "quantity": 0,
                "leverage": int(_safe_float(algo.get("lever"), 1) or 1),
                "is_algo": True,
                "status": algo.get("state", ""),
            }
            if (ex_ts := self._exchange_placed_ts(algo)) is not None:
                self._active_orders[algo_id]["placed_ts"] = ex_ts
            sl_orders.append((algo_id, self._active_orders[algo_id]))
        return sl_orders

    def _sl_sync_step_ok(self, symbol: str, direction: str, new_trigger_price: float,
                         tightest: float, min_step_pct: float) -> bool:
        """r178：只紧不松 + 最小步长判定（调用方已保证 tightest>0）。"""
        if direction == "long":
            ok = new_trigger_price >= tightest * (1 + min_step_pct)
        else:
            ok = new_trigger_price <= tightest * (1 - min_step_pct)
        if not ok:
            self._sl_sync_stats["skipped_step"] += 1
            logger.debug(
                f"[SL_SYNC] {symbol} skip: new={new_trigger_price:.6f} vs tightest={tightest:.6f} "
                f"(< min_step {min_step_pct:.2%}, {direction})"
            )
        return ok

    def _shadow_suppressed(self) -> bool:
        """r178.1：影子窗口判定——条件单绕过提交层 _execute_order，须在此显式抑制写入。"""
        shadow = getattr(self, "_shadow_mirror", None)
        return bool(shadow is not None and shadow.is_shadow())

    async def _inherit_sl_quantity(self, symbol: str, direction: str,
                                   sl_orders: List[Tuple[str, Dict[str, Any]]]) -> Optional[float]:
        """r178.1：数量继承 bot 覆盖量（max）；交易所恢复单 quantity=0 时回退净仓（fail-closed None）。"""
        known_qtys = [float(i.get("quantity", 0) or 0) for _, i in sl_orders]
        known_qtys = [q for q in known_qtys if q > 0]
        if known_qtys:
            return max(known_qtys)
        quantity = await self._get_net_position_for_symbol(symbol, direction)
        if not quantity or quantity <= 0:
            return None
        return quantity

    async def tighten_stop_loss(self, symbol: str, direction: str, new_trigger_price: float,
                                stop_type: str = "breakeven", source: str = "engine") -> Optional[str]:
        """r178/r178.1：引擎/策略侧止损上移 → 交易所兜底 SL 同步。

        设计约束（资金安全优先）：
        - 只紧不松：新触发价须比现存交易所 SL 至少收紧 min_step_pct，否则跳过；
        - fail-closed：先挂新 SL（replace_existing + 一次性 clOrdId nonce），成功后才撤旧单；
        - 节流：同一 symbol:direction:source 两次尝试最小间隔 min_interval_seconds（REST 保护）；
          source（engine/strategy）独立窗口，策略上报不被引擎 5s tick 占满的窗口饿死；
        - 影子窗口（shadow）零交易所写入；无现存 SL 时不在此新建（heartbeat 兜底）；
        - 受保护仓（手动干预范围内）永不触碰；异常一律 fail-open。
        配置：config.yaml `sl_sync`（enabled / min_step_pct / min_interval_seconds）。
        """
        try:
            if direction not in ("long", "short") or new_trigger_price <= 0:
                return None

            sync_cfg = (self.config or {}).get("sl_sync") or {}
            if not _safe_bool(sync_cfg.get("enabled"), True):
                return None
            min_step_pct = _safe_float(sync_cfg.get("min_step_pct"), 0.0015) or 0.0015
            min_interval = _safe_float(sync_cfg.get("min_interval_seconds"), 60.0) or 60.0
            source = source if source in ("engine", "strategy") else "engine"

            if self._shadow_suppressed():
                self._sl_sync_stats["skipped_shadow"] += 1
                logger.info(f"[SL_SYNC] {symbol} {stop_type}({source}) skipped: shadow mode (no exchange write)")
                return None

            if is_protected_symbol(symbol, "SL上移同步"):
                guard_skip_receipt(symbol, "SL上移同步")
                return None
            # 节流：先到先占窗口（含失败的尝试；下方交易所兜底查询同样受此保护，重试有界）
            throttle_key = f"{symbol}:{direction}:{source}"
            now_ts = time.time()
            if now_ts - self._sl_sync_last.get(throttle_key, 0.0) < min_interval:
                self._sl_sync_stats["skipped_throttle"] += 1
                return None
            self._sl_sync_last[throttle_key] = now_ts
            # 收集现存 SL：本地缓存优先，缺失时向交易所兜底恢复（见 _collect_sl_orders_for_sync）
            sl_orders = await self._collect_sl_orders_for_sync(symbol, direction)
            if not sl_orders:
                self._sl_sync_stats["skipped_guard"] += 1
                logger.debug(f"[SL_SYNC] {symbol} no active SL to tighten, defer to heartbeat")
                return None

            triggers = [float(i.get("price", 0) or 0) for _, i in sl_orders]
            triggers = [t for t in triggers if t > 0]
            if not triggers:
                self._sl_sync_stats["skipped_guard"] += 1
                return None
            tightest = max(triggers) if direction == "long" else min(triggers)
            # 只紧不松 + 最小步长（判定与计数见 _sl_sync_step_ok）
            if not self._sl_sync_step_ok(symbol, direction, new_trigger_price, tightest, min_step_pct):
                return None
            # 立即触发守卫（存量仓位语义）
            if await asyncio.to_thread(self._check_immediate_trigger, symbol, direction, new_trigger_price):
                self._sl_sync_stats["skipped_guard"] += 1
                logger.warning(f"[SL_SYNC] {symbol} skip: new SL {new_trigger_price:.6f} would immediately trigger")
                return None
            # 数量口径：继承现存 SL 的覆盖量（bot 口径，避免把手动仓并入）；
            # 交易所恢复单 quantity=0 时回退净仓（place_stop_loss 内部仍会 #219 净仓校正）
            quantity = await self._inherit_sl_quantity(symbol, direction, sl_orders)
            if not quantity:
                self._sl_sync_stats["skipped_guard"] += 1
                logger.warning(f"[SL_SYNC] {symbol} qty unknown, skip (fail-closed)")
                return None
            leverage = int(sl_orders[0][1].get("leverage", 1) or 1)

            self._sl_sync_stats["attempts"] += 1
            # fail-closed：先挂新单（replace_existing 跳过旧单短路与 cancel-first 分支）
            new_order_id = await self.place_stop_loss(
                symbol=symbol,
                side=direction,
                quantity=quantity,
                trigger_price=new_trigger_price,
                leverage=leverage,
                is_new_position=False,
                replace_existing=True,
            )

            if new_order_id:
                for old_id, _ in sl_orders:
                    if old_id != new_order_id:
                        self.cancel_conditional_order(symbol, old_id)
                self._sl_sync_stats["placed"] += 1
                self._add_audit_entry(
                    "tighten_stop_loss", symbol, new_order_id,
                    {"stop_type": stop_type, "old": tightest, "new": new_trigger_price,
                     "quantity": quantity, "direction": direction, "source": source},
                )
                logger.info(
                    f"[SL_SYNC] {symbol} {stop_type}({source}): exchange SL {tightest:.6f} -> "
                    f"{new_trigger_price:.6f} (algoId={new_order_id})"
                )
                return new_order_id

            self._sl_sync_stats["failed"] += 1
            logger.warning(
                f"[SL_SYNC] {symbol} {stop_type}({source}): new SL placement failed, "
                f"keeping old {tightest:.6f} (fail-closed)"
            )
            return None
        except Exception as e:
            logger.error(f"[SL_SYNC] {symbol} tighten_stop_loss error (fail-open): {e}")
            return None

    async def update_stop_loss(self, symbol: str, old_order_id: str, new_stop_price: float, is_new_position: bool = True) -> Optional[str]:
        """更新止损条件单（r178 重写为 fail-closed：先挂新单，成功后才撤旧单）。

        参数：
        - is_new_position: 是否是新开仓位（存量仓位谨慎更新）
        """
        try:
            order_info = self._active_orders.get(old_order_id)
            if not order_info:
                logger.warning(f"Order {old_order_id} not found in active orders")
                return None

            if not is_new_position:
                if await asyncio.to_thread(self._check_immediate_trigger, symbol, order_info["side"], new_stop_price):
                    logger.warning(f"Skip updating SL for existing position {symbol}: would immediately trigger")
                    return None
            # r178 fail-closed：原实现先撤旧单再挂新单，挂单失败即裸仓；现改为先挂后撤
            new_order_id = await self.place_stop_loss(
                symbol=symbol,
                side=order_info["side"],
                quantity=order_info["quantity"],
                trigger_price=new_stop_price,
                leverage=order_info["leverage"],
                is_new_position=is_new_position,
                replace_existing=True,
            )

            if new_order_id:
                if new_order_id != old_order_id:
                    self.cancel_conditional_order(symbol, old_order_id)
                logger.info(f"Stop loss updated for {symbol}: {new_stop_price:.4f} (fail-closed)")
                return new_order_id
            logger.warning(f"Failed to update stop loss for {symbol}, keeping old SL (fail-closed)")
            return None
        except Exception as e:
            logger.error(f"Failed to update stop loss: {e}")
            return None

    async def update_take_profit(self, symbol: str, new_tp_price: float) -> Optional[str]:
        """S5: 动态止盈收紧闭环 — fail-closed 替换现有 TP 条件单。

        先挂新价 TP，成功后再取消旧 TP 分段单；新单失败时保留旧单不取消，
        避免取消后新挂失败导致持仓上方无止盈保护。
        """
        try:
            tp_orders = self.get_tp_orders_for_symbol(symbol)
            if not tp_orders:
                return None

            side = tp_orders[0][1].get("side")
            leverage = int(tp_orders[0][1].get("leverage", 1) or 1)
            total_qty = 0.0
            for _, info in tp_orders:
                try:
                    total_qty += float(info.get("quantity", 0) or 0)
                except (TypeError, ValueError):
                    continue

            if side not in ("long", "short") or total_qty <= 0:
                logger.warning(f"Skip TP tighten for {symbol}: invalid side={side} or qty={total_qty}")
                return None
            # fail-closed: 先挂新价 TP（r180 replace_existing=True 避免旧 TP 占用净仓余量阻塞换单）
            new_order_id = await self.place_take_profit(
                symbol=symbol,
                side=side,
                quantity=total_qty,
                trigger_price=round(float(new_tp_price), 4),
                leverage=leverage,
                replace_existing=True,
            )

            if new_order_id:
                # 新 TP 挂出成功，安全取消旧 TP 分段单
                for oid, _ in tp_orders:
                    self.cancel_conditional_order(symbol, oid)
                logger.info(f"TP tightened for {symbol}: new_tp={new_tp_price:.4f} (old TP cancelled after new confirmed)")
            else:
                # 新 TP 挂失败，保留旧 TP 不取消（fail-closed）
                logger.error(f"TP tighten FAILED for {symbol}, keeping old TP (fail-closed)")
            return new_order_id
        except Exception as e:
            logger.error(f"Failed to update take profit for {symbol}: {e}")
            return None

    async def ensure_all_positions_have_stops(self, skip_existing: bool = True):
        """确保所有持仓都有止损单"""
        try:
            positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            if positions is None:
                logger.warning("ensure_all_positions_have_stops: 持仓查询失败（None），跳过本轮")
                return
            for pos_data in positions:
                try:
                    position = self._okx_client._parse_position(pos_data)
                    if not position:
                        continue
                    symbol = position.symbol
                    # 账本一致性（修复4）：position.quantity 是 OKX 合约张数，转币数再交 place_stop_loss
                    quantity = await asyncio.to_thread(self._okx_client.contracts_to_coins, symbol, abs(float(position.quantity)))
                    if quantity <= 0:
                        continue
                    side = position.side
                    mark_price = float(position.mark_price)
                    leverage = int(position.leverage)
                    has_stop = any(
                        order_info["symbol"] == symbol and order_info["type"] == "stop_loss"
                        and order_info.get("side", "") == side
                        for order_info in self._active_orders.values()
                    )
                    if has_stop and skip_existing:
                        continue
                    if not has_stop:
                        stop_price = self._calculate_stop_price(side, mark_price, leverage)
                        if stop_price:
                            await self.place_stop_loss(
                                symbol=symbol,
                                side=side,
                                quantity=quantity,
                                trigger_price=stop_price,
                                leverage=leverage,
                                is_new_position=False
                            )
                except Exception as e:
                    logger.error(f"Error processing position {pos_data}: {e}")
        except Exception as e:
            logger.error(f"Failed to ensure all positions have stops: {e}")

    def _calculate_stop_price(self, side: str, mark_price: float, leverage: int) -> float:
        """计算止损价格（企业级：配置化强平距离 + 最小/最大止损比例钳制）

        距强平安全距离 = 1/杠杆 * margin_call_offset，并钳制到 [0.8%, 8%]，
        避免高杠杆下止损过紧（被插针扫出）或低杠杆下止损过松。
        """
        cfg = self.config.get("conditional_order", {}).get("stop_loss", {})
        try:
            margin_call_offset = float(cfg.get("margin_call_offset", 0.30))
        except (TypeError, ValueError):
            margin_call_offset = 0.30

        try:
            leverage = max(int(leverage), 1)
            liq_distance = 1.0 / leverage * margin_call_offset
            # 钳制到 [0.008, 0.08]，兼顾小仓位保护与防插针
            offset = min(max(liq_distance, 0.008), 0.08)
            if side == "long":
                stop_price = mark_price * (1 - offset)
            else:
                stop_price = mark_price * (1 + offset)
            return round(stop_price, 4)
        except Exception as e:
            logger.error(f"Failed to calculate stop price: {e}")
            return 0

    def _calculate_tp_prices(self, side: str, entry_price: float) -> list:
        """计算止盈价格（心跳补挂用）：基于入场价的两级 TP。

        默认 TP1=2%、TP2=4%，与趋势策略配置对齐。
        short: TP < entry（下方），long: TP > entry（上方）。
        返回 [(tp1_price, tp1_ratio), (tp2_price, tp2_ratio)] 或空列表。
        """
        try:
            tp1_offset = 0.02
            tp2_offset = 0.04
            if side == "long":
                tp1_price = round(entry_price * (1 + tp1_offset), 4)
                tp2_price = round(entry_price * (1 + tp2_offset), 4)
            else:
                tp1_price = round(entry_price * (1 - tp1_offset), 4)
                tp2_price = round(entry_price * (1 - tp2_offset), 4)
            return [(tp1_price, 0.5), (tp2_price, 0.5)]
        except Exception as e:
            logger.error(f"Failed to calculate TP prices: {e}")
            return []

    # ==================== 企业级强化：防重 / 幂等 / 熔断 ====================

    def _has_active_order(self, symbol: str, side: str, order_type: str,
                          price: Optional[float] = None) -> bool:
        """判断是否已存在同 (symbol, side, type[, price]) 的活跃条件单。

        - 止损/移动止损：同一持仓方向只允许一张 → 按 (symbol, side, type) 去重。
        - 止盈：分段止盈可能挂多张不同价位 → 额外按 price 去重，仅拦截完全相同的重复单。
        """
        for o in self._active_orders.values():
            if o.get("symbol") != symbol or o.get("side") != side or o.get("type") != order_type:
                continue
            if price is not None:
                if abs(float(o.get("price", 0) or 0) - float(price)) < 1e-9:
                    return True
            else:
                return True
        return False

    def _gen_algo_cl_ord_id(self, symbol: str, side: str, order_type: str,
                            price: Optional[float] = None,
                            nonce: Optional[str] = None) -> str:
        """生成确定性、幂等的 algoClOrdId（过滤为字母数字，最长 32 字符）。

        同一 (symbol, side, type[, price]) 生成相同 ID，使交易所侧具备幂等性，
        重试时不会重复挂单。仅保留字母数字以规避 sCode 51000（非法 clOrdId）。

        企业级强化：末尾加入会话盐 _algo_id_salt，使 ID 在同一会话内仍确定性
        （重试幂等），但跨会话/跨重启后不复用历史 ID，避免已成交/已取消订单残留
        的相同 ID 与同价位重挂单发生幂等冲突。

        r178.1：替换语义（replace_existing=True，旧单尚未撤销）传入一次性 nonce 覆盖尾部，
        保证同价换单生成新 ID，不撞 51068 伪成功（否则调用方会误撤唯一旧单）。
        """
        raw = f"{order_type}_{symbol}_{side}_{price if price is not None else ''}_{self._algo_id_salt}"
        cleaned = "".join(c for c in raw if c.isalnum())
        if nonce:
            n = "".join(c for c in str(nonce) if c.isalnum())
            if n:
                cleaned = cleaned[:max(0, 32 - len(n))] + n
        return cleaned[:32]

    def _is_retryable_failure(self, result: Optional[Dict[str, Any]]) -> bool:
        """判断条件单失败是否值得重试。

        只有网络 / 限流 / 系统繁忙类错误才重试；方向(51277)、资金不足(51008)、
        无持仓(51169)、超出限额(51010)、重复订单(51068)、订单超限(51261)
        等参数性拒绝属确定性失败，重试无用，应直接记为失败，避免无意义地反复提交。

        注意：51068 和 51261 在 place_stop_loss/place_take_profit 中有特殊处理逻辑，
        不经过此方法。
        """
        if not result or not result.get("_failed"):
            return False
        s_code = str(result.get("sCode", "") or "")
        s_msg = str(result.get("sMsg", "") or "").lower()

        # 底层网络错误（_make_request 返回 None）或捕获异常
        if s_code in ("0", "exception"):
            return True
        # OKX 限流 / 系统繁忙类错误码（可退避后重试）
        if s_code in ("50004", "50011", "50013", "50014", "51103", "429"):
            return True
        # 按错误信息关键词兜底
        retry_kw = ("timeout", "connection", "network", "rate limit", "too many",
                    "throttle", "temporarily", "try again", "busy", "dns", "reset",
                    "socket", "eof", "internal server error", "service unavailable")
        return any(k in s_msg for k in retry_kw)

    def _handle_51068_duplicate(self, symbol: str, side: str, result: Dict[str, Any]) -> Optional[str]:
        """处理 51068 重复订单：订单已存在于交易所，触发同步后返回成功。

        51068 = "already exists within algoClOrdId" — 说明该止损/止盈已经挂在交易所，
        只需同步本地状态即可，不计为失败。
        """
        s_msg = str(result.get("sMsg", "") or "")
        logger.info(f"51068 duplicate order for {symbol}/{side}: {s_msg}, syncing from exchange")
        # 异步触发同步（不阻塞当前流程）
        asyncio.ensure_future(self._sync_with_exchange())
        # 返回 None 表示已有订单，但不算失败
        return "duplicate_handled"

    async def _handle_51261_overflow(self) -> int:
        """处理 51261 条件单超限：清理过期/无持仓对应的挂单。

        每次触发时取消最多 20 个过期订单，释放配额后返回清理数量。
        优先取消处于 'canceled' 状态的订单，其次取消无活跃持仓对应的订单。
        """
        try:
            exchange_orders = await self._okx_client.get_algo_orders_async()
            if not exchange_orders:
                return 0
            # 获取当前持仓的symbol列表（None=查询失败：第二优先级整体跳过，不把失败当无仓）
            try:
                positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            except Exception:
                positions = None
            active_symbols = set()
            for p in positions or []:
                inst_id = p.get("instId", "")
                pos_qty = abs(float(p.get("pos", 0) or 0))
                if inst_id and pos_qty > 0:
                    active_symbols.add(inst_id)

            clean_count = 0
            # 第一优先级：取消已取消/已成交状态的订单（撤单未获交易所确认不摘登记）
            for order in own_algos(exchange_orders, self.config, lambda: self._active_orders):
                state = order.get("state", "")
                algo_id = order.get("algoId", "")
                if state in ("canceled", "filled") and algo_id:
                    try:
                        if await asyncio.to_thread(
                            self._okx_client.cancel_algo_order,
                            order.get("instId", ""), algo_id
                        ):
                            self._active_orders.pop(algo_id, None)
                            clean_count += 1
                            logger.info(f"51261 cleanup: removed {state} algo order {algo_id}")
                    except Exception:
                        pass
            # 第二优先级：取消无持仓对应的订单（持仓查询失败时跳过）
            if positions is not None and clean_count < 20:
                for order in own_algos(exchange_orders, self.config, lambda: self._active_orders):
                    if clean_count >= 20:
                        break
                    algo_id = order.get("algoId", "")
                    inst_id = order.get("instId", "")
                    state = order.get("state", "")
                    if inst_id not in active_symbols and algo_id and state not in ("canceled", "filled"):
                        try:
                            if await asyncio.to_thread(self._okx_client.cancel_algo_order, inst_id, algo_id):
                                self._active_orders.pop(algo_id, None)
                                clean_count += 1
                                logger.info(f"51261 cleanup: removed orphan algo order {algo_id} for {inst_id}")
                        except Exception:
                            pass

            if clean_count > 0:
                self._save_active_orders()
                logger.warning(f"51261 cleanup: removed {clean_count} stale algo orders to free quota")

            return clean_count
        except Exception as e:
            logger.error(f"51261 cleanup failed: {e}")
            return 0

    def _queue_failed_order(self, prefix: str, symbol: str, side: str, order_type: str,
                            price: float, quantity: float, leverage: int,
                            clordid: str, result: Optional[Dict[str, Any]]):
        """将失败的条件单按错误类型分流。

        - 网络/限流类：进 _pending_orders 等待重试（复用 clordid 保持幂等）。
        - 参数类拒绝：直接记 _failed_orders，不再无意义重试。
        """
        entry = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "price": price,
            "quantity": quantity,
            "leverage": leverage,
            "is_algo": True,
            "retry_count": 0,
            "clOrdId": clordid,
        }
        s_code = (result or {}).get("sCode")
        s_msg = (result or {}).get("sMsg")
        ts = int(time.time() * 1000)
        if self._is_retryable_failure(result):
            pending_id = f"{prefix}_{symbol}_{side}_{ts}"
            self._pending_orders[pending_id] = entry
            logger.warning(f"{order_type} placement failed (retryable), queued: {symbol} sCode={s_code}")
        else:
            failed_id = f"failed_{prefix}_{symbol}_{side}_{ts}"
            entry["sCode"] = s_code
            entry["sMsg"] = s_msg
            self._failed_orders[failed_id] = entry
            logger.warning(f"{order_type} placement rejected (non-retryable): {symbol} sCode={s_code} sMsg={s_msg}")

    def _circuit_breaker_allows(self, symbol: str) -> bool:
        """P1-4: 按品种熔断器检查：打开且未过冷却期则拒绝该品种下单。"""
        if not self._circuit_open.get(symbol, False):
            return True
        if time.time() - self._circuit_opened_at.get(symbol, 0) >= self._circuit_cooldown:
            # 冷却期结束，自动恢复
            self._circuit_open[symbol] = False
            self._consecutive_failures[symbol] = 0
            logger.info(f"Conditional order circuit breaker recovered for {symbol} (cooldown elapsed)")
            return True
        return False

    def _record_placement_failure(self, symbol: str):
        """P1-4: 记录一次品种级下单失败，达到阈值则打开该品种熔断器。"""
        self._consecutive_failures[symbol] = self._consecutive_failures.get(symbol, 0) + 1
        failures = self._consecutive_failures[symbol]
        if failures >= self._circuit_threshold and not self._circuit_open.get(symbol, False):
            self._circuit_open[symbol] = True
            self._circuit_opened_at[symbol] = time.time()
            logger.error(
                f"Conditional order circuit breaker OPEN for {symbol} after {failures} "
                f"consecutive failures (cooldown {self._circuit_cooldown}s)"
            )

    def _record_placement_success(self, symbol: str):
        """P1-4: 品种级下单成功时重置该品种连续失败计数并关闭熔断器。"""
        self._consecutive_failures[symbol] = 0
        if self._circuit_open.get(symbol, False):
            self._circuit_open[symbol] = False
            logger.info(f"Conditional order circuit breaker closed for {symbol} after successful placement")

    def _query_algo_state(self, symbol: str, order_id: str) -> str:
        """P1-5: 查询条件单在交易所的权威状态（同步接口，供异步任务调用）。

        返回：
          "live"    — 挂单中（保护有效）
          "settled" — 已触发/已撤销等有定论状态（历史可查，非裸仓）
          "absent"  — pending 与 history 均成功查询但无此单（疑似挂单丢失）
          "unknown" — API 查询失败（弱网），禁止作为否定证据
        """
        try:
            pending = self._okx_client.get_algo_orders(symbol)
        except Exception as e:
            logger.debug(f"P1-5: get_algo_orders exception for {symbol}: {e}")
            return "unknown"
        if pending is None:
            return "unknown"
        for order in pending:
            if order.get("algoId") == order_id:
                # 交易所认这张单：live 即有效；其余状态（处理中等）也说明单未丢失
                return "live" if order.get("state") == "live" else "settled"
        try:
            history = self._okx_client.get_algo_order_history(symbol, limit=100, algo_id=order_id)
        except Exception as e:
            logger.debug(f"P1-5: get_algo_order_history exception for {symbol}: {e}")
            return "unknown"
        if history is None:
            return "unknown"
        for order in history:
            if order.get("algoId") == order_id:
                return "settled"
        return "absent"

    def _find_exchange_position_qty(self, symbol: str, side: str) -> Optional[float]:
        """P1-5: 查交易所端指定方向持仓张数。

        返回 >0 持仓张数；0.0 表示确认无仓；None 表示查询失败（不得据此刻仓）。
        兼容双向持仓（posSide=long/short）与单向持仓（posSide=net，按 pos 正负）。
        """
        try:
            positions = self._okx_client.get_positions_checked()
        except Exception as e:
            logger.debug(f"P1-5: get_positions_checked exception for {symbol}: {e}")
            return None
        if positions is None:
            return None
        for p in positions:
            if p.get("instId") != symbol:
                continue
            raw_pos = float(p.get("pos", 0) or 0)
            qty = abs(raw_pos)
            if qty <= 0:
                continue
            pos_side = str(p.get("posSide", "") or "").lower()
            if pos_side in ("long", "short"):
                if pos_side == side:
                    return qty
            else:  # net / 空：多头 pos>0，空头 pos<0
                if (side == "long" and raw_pos > 0) or (side == "short" and raw_pos < 0):
                    return qty
        return 0.0

    async def _handle_unconfirmed_stop_loss(self, symbol: str, order_id: str):
        """P1-5: 止损单多轮确认失败后的裸仓处置。

        顺序（每一步都先取证再动作，严防弱网误平仓）：
        1. 最终复查交易所状态 —— live/settled 即终止；unknown 放弃等下周期
        2. 查实际持仓 —— 无仓说明仓位已不在（疑似已平），仅清理幻影记录
        3. 补挂一次原止损价，3s 后复验 live —— 成功则恢复保护
        4. 补挂失败：撤残留幻影单 → close-position 市价撤仓 → 复查持仓，仍不平则 CRITICAL 告警
        """
        order_info = self._active_orders.get(order_id)
        if not order_info or order_info.get("type") != "stop_loss":
            return
        side = str(order_info.get("side", "") or "").lower()
        if side not in ("long", "short"):
            logger.error(f"P1-5: unconfirmed SL {order_id} side invalid ({side}), abort force-close")
            return

        # 1. 最终状态复查
        final_state = await asyncio.to_thread(self._query_algo_state, symbol, order_id)
        if final_state == "live":
            order_info["validation_state"] = "confirmed"
            self._save_active_orders()
            logger.info(f"P1-5: SL {order_id} for {symbol} re-appeared as live, abort handling")
            return
        if final_state == "settled":
            logger.info(f"P1-5: SL {order_id} for {symbol} settled on exchange, not naked")
            return
        if final_state == "unknown":
            logger.error(
                f"P1-5: SL {order_id} for {symbol} 无法确认且交易所 API 不可用，"
                f"放弃自动撤仓等待下一周期（严禁弱网误平仓）"
            )
            return

        # 2. 持仓取证
        qty = await asyncio.to_thread(self._find_exchange_position_qty, symbol, side)
        if qty is None:
            logger.error(f"P1-5: SL {order_id} for {symbol} 持仓查询失败，放弃自动撤仓")
            return
        if qty <= 0:
            logger.warning( f"P1-5: SL {order_id} for {symbol} 交易所无 {side} 持仓（仓位已平），" f"清理本地幻影止损记录" )
            self._active_orders.pop(order_id, None)
            self._save_active_orders()
            return

        logger.error(
            f"P1-5: 裸仓确认 {symbol} {side} qty={qty}（止损单 {order_id} "
            f"{sum(self._sl_confirm_delays):.0f}s 内未在交易所确认 active）"
        )
        order_info["validation_state"] = "missing"
        self._save_active_orders()

        if not self._sl_force_close_enabled:
            logger.critical(
                f"P1-5: {symbol} 裸仓但 stop_loss_unconfirmed_force_close=False，仅告警不平仓，请人工处理！"
            )
            return

        # 3. 补挂一次原止损价（先移除幻影记录，否则防重检查会拒绝补挂）
        trigger_price = float(order_info.get("price", 0) or 0)
        orig_qty = float(order_info.get("quantity", 0) or 0)
        leverage = int(order_info.get("leverage", 10) or 10)
        re_sl_id = None
        if trigger_price > 0 and orig_qty > 0:
            self._active_orders.pop(order_id, None)
            try:
                re_sl_id = await self.place_stop_loss(
                    symbol, side, orig_qty, trigger_price, leverage, is_new_position=False
                )
            except Exception as e:
                logger.error(f"P1-5: re-place stop loss exception for {symbol}: {e}")
            if re_sl_id:
                await asyncio.sleep(3.0)
                if await asyncio.to_thread(self._query_algo_state, symbol, re_sl_id) == "live":
                    logger.warning( f"P1-5: {symbol} 裸仓已通过补挂止损 {re_sl_id} 恢复保护，无需撤仓" )
                    return
                logger.error(f"P1-5: {symbol} 补挂止损 {re_sl_id} 后仍未 live，进入市价撤仓")
        else:
            self._active_orders.pop(order_id, None)

        # 4. 四段式撤仓：撤残留单 → 市价平仓 → 复查 → 兜底
        try:
            await asyncio.to_thread(self._okx_client.cancel_algo_order, symbol, order_id)
        except Exception as e:
            logger.debug(f"P1-5: cancel phantom algo {order_id} exception: {e}")
        if re_sl_id:
            try:
                await asyncio.to_thread(self._okx_client.cancel_algo_order, symbol, re_sl_id)
            except Exception as e:
                logger.debug(f"P1-5: cancel re-placed algo {re_sl_id} exception: {e}")

        closed_ok = False
        for attempt in (1, 2):
            try:
                result = await asyncio.to_thread(self._okx_client.close_position, symbol, side)
            except Exception as e:
                result = {"success": False, "error": str(e)}
            if result and result.get("success"):
                closed_ok = True
                logger.error(
                    f"P1-5: 裸仓 {symbol} {side} qty={qty} 已主动市价撤仓 "
                    f"(attempt={attempt}, order={result.get('order', {}).get('ordId', '')})"
                )
                break
            logger.error(
                f"P1-5: 裸仓 {symbol} 市价撤仓失败 attempt={attempt}: "
                f"{result.get('error') if isinstance(result, dict) else result}"
            )
            await asyncio.sleep(2.0)

        await asyncio.sleep(2.0)
        remaining = await asyncio.to_thread(self._find_exchange_position_qty, symbol, side)
        if remaining and remaining > 0:
            logger.critical(
                f"P1-5: 裸仓 {symbol} {side} 撤仓后仍有 qty={remaining}，自动处置失败，需立即人工介入！"
            )
        elif remaining is None:
            logger.critical(
                f"P1-5: 裸仓 {symbol} 撤仓后持仓复查失败（API 不可用），需人工确认！"
            )
        else:
            logger.info(f"P1-5: 裸仓 {symbol} 撤仓后持仓已清零 (closed_ok={closed_ok})")
        if re_sl_id:
            self._active_orders.pop(re_sl_id, None)
        self._active_orders.pop(order_id, None)
        self._save_active_orders()

    async def _validate_placement_async(self, symbol: str, order_id: str, order_type: str):
        """P1-6/P1-5: 异步验证条件单是否真的在交易所激活（不阻塞主流程）。

        止盈单：一次性验证（无 TP 不致命，仓位仍有止损保护）。
        止损单：多轮确认（约 30s），始终查无此单且持仓仍在时走裸仓补挂/撤仓处置；
        API 返回 None（弱网）一律跳过，绝不作为否定证据。
        """
        if order_type != "stop_loss":
            try:
                await asyncio.sleep(1.0)
                exchange_orders = await self._okx_client.get_algo_orders_async()
                if not exchange_orders:
                    logger.warning(f"P1-6: Cannot validate {order_type} {order_id} for {symbol} — no exchange orders returned")
                    return
                for order in exchange_orders:
                    if order.get("algoId") == order_id:
                        state = order.get("state", "")
                        if state == "live":
                            logger.debug(f"P1-6: Validated {order_type} {order_id} for {symbol} is active on exchange")
                        else:
                            logger.warning(f"P1-6: {order_type} {order_id} for {symbol} has unexpected state: {state}")
                        break
                else:
                    logger.warning(f"P1-6: {order_type} {order_id} for {symbol} not found in exchange active orders — may have been rejected")
            except Exception as e:
                logger.error(f"P1-6: Failed to validate {order_type} {order_id} for {symbol}: {e}")
            return

        # P1-5: 止损单多轮确认
        for delay in self._sl_confirm_delays:
            await asyncio.sleep(delay)
            # 已被心跳/同步/补挂流程移除则无需继续
            if order_id not in self._active_orders:
                return
            try:
                state = await asyncio.to_thread(self._query_algo_state, symbol, order_id)
            except Exception as e:
                logger.debug(f"P1-5: SL state query error {symbol} {order_id}: {e}")
                continue
            if state == "live":
                self._active_orders[order_id]["validation_state"] = "confirmed"
                logger.debug(f"P1-5: SL {order_id} for {symbol} confirmed live after {delay:.0f}s")
                return
            if state == "settled":
                logger.info(f"P1-5: SL {order_id} for {symbol} settled on exchange during confirmation")
                return
            # absent / unknown 都进入下一轮；unknown 不产生否定计数

        # 多轮结束仍未证实 live —— 裸仓判定与处置
        if order_id in self._active_orders:
            await self._handle_unconfirmed_stop_loss(symbol, order_id)

    async def place_move_stop(self, symbol: str, side: str, quantity: float,
                              trigger_price: float, callback_rate: float,
                              leverage: int) -> Optional[str]:
        """
        放置移动止损条件单（OKX 的 move_stop 类型）
        参数：
        - callback_rate: 回调幅度（小数，如 0.015 表示 1.5%）
        - trigger_price: 触发价，价格达到此价后开始追踪
        """
        try:
            close_side = "sell" if side == "long" else "buy"
            # 企业级强化：熔断器 + 防重（同一持仓方向仅一张移动止损）
            if not self._circuit_breaker_allows(symbol):
                logger.warning(f"Circuit breaker open, skip placing move_stop for {symbol}")
                return None
            if self._has_active_order(symbol, side, "move_stop"):
                logger.info(f"Skip placing move_stop for {symbol}: active move_stop already exists")
                return None

            result = await asyncio.to_thread(
                self._okx_client.place_order,
                symbol=symbol,
                side=close_side,
                order_type="move_stop",
                quantity=quantity,
                leverage=leverage,
                stop_price=trigger_price,
                reduce_only=True,
                pos_side=side,
                conditional_type="move_stop",
                clOrdId=self._gen_algo_cl_ord_id(symbol, side, "move_stop", trigger_price),
                extra_params={"callbackRatio": str(callback_rate)}
            )

            if result and not result.get("_failed"):
                order_id = result.get("algoId", "") or result.get("ordId", "")
                if order_id:
                    self._active_orders[order_id] = {
                        "symbol": symbol,
                        "side": side,
                        "type": "move_stop",
                        "trigger_price": trigger_price,
                        "callback_rate": callback_rate,
                        "quantity": quantity,
                        "leverage": leverage,
                        "is_algo": True, "placed_ts": time.time(),   # #476
                    }
                    self._save_active_orders()
                    self._placed_count += 1
                    self._record_placement_success(symbol)
                    self._add_audit_entry("place_move_stop", symbol, order_id,
                                          {"trigger_price": trigger_price, "callback_rate": callback_rate,
                                           "quantity": quantity, "side": side})
                    logger.info(f"Move stop placed for {symbol}: trigger={trigger_price:.4f}, callback={callback_rate:.2%} (algoId={order_id})")
                    return order_id
                # 成功但无 order_id（API 返回格式变化），保守按失败处理
                self._failed_placement_count += 1
                self._record_placement_failure(symbol)
                logger.warning(f"Move stop placed but no algoId returned: {result}")
            else:
                self._failed_placement_count += 1
                self._record_placement_failure(symbol)
                logger.warning(f"Move stop placement failed: {symbol} "
                               f"sCode={(result or {}).get('sCode')} sMsg={(result or {}).get('sMsg')}")
            return None
        except Exception as e:
            self._categorize_error(e)
            self._failed_placement_count += 1
            self._record_placement_failure(symbol)
            logger.error(f"Failed to place move stop: {e}")
            return None

    async def update_stop_loss_after_tp(self, symbol: str, tp_type: str = "tp1"):
        """止盈触发后自动上移止损（r178.1 口径统一 + fail-closed 替换）。

        - TP1：止损移到保本价（入场价 + 手续费缓冲）；TP2：移到 TP1 估算价（不破保本下界）。
        - 数量口径：继承现存 bot SL 覆盖量 max（交易所恢复单 quantity=0 时回退净仓），
          不再按全净仓重挂——避免把手动仓（never_touch）并入 SL。
        - 替换语义：place_stop_loss(replace_existing=True) 先挂新（独立 clOrdId），
          成功后撤全部旧 SL；失败保留旧单；不受 drift≤1% 短路影响。
        - 守卫：影子窗口跳过（条件单绕过提交层抑制）；受保护仓跳过；仅处理同 side 的旧 SL。
        """
        try:
            if tp_type not in ("tp1", "tp2"):
                return None
            if self._shadow_suppressed():
                self._sl_sync_stats["skipped_shadow"] += 1
                logger.info(f"[SL_SYNC] {symbol} after {tp_type} skipped: shadow mode (no exchange write)")
                return None
            if is_protected_symbol(symbol, "止盈后止损上移"):
                guard_skip_receipt(symbol, "止盈后止损上移")
                return None
            # 找到对应的持仓获取入场价与方向（None=查询失败：不按无仓继续）
            positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            target_pos = None
            for p in positions or []:
                if p.get("instId") == symbol:
                    target_pos = p
                    break

            if not target_pos:
                logger.warning(f"No position found for {symbol} when updating SL after TP")
                return None

            raw_side = target_pos.get("posSide", "")
            if raw_side in ("long", "short"):
                side = raw_side
            else:
                side = "long" if float(target_pos.get("pos", 0) or 0) >= 0 else "short"
            avg_price = float(target_pos.get("avgPx", 0) or 0)
            mark_price = float(target_pos.get("markPx", 0) or 0)
            leverage = int(float(target_pos.get("lever", 1) or 1))
            # 现存 SL（本地缓存优先；缺失时向交易所兜底恢复；按 side 过滤反向 SL）
            sl_orders = await self._collect_sl_orders_for_sync(symbol, side)
            if not sl_orders:
                logger.debug(f"No SL order found for {symbol} (local + exchange) to update after TP")
                return None
            # 数量口径：继承 bot SL 覆盖量 max（手动仓 never_touch 不并入）；恢复单回退净仓
            quantity = await self._inherit_sl_quantity(symbol, side, sl_orders)
            if avg_price <= 0 or not quantity or quantity <= 0:
                return None
            # 计算新的止损价
            # 保本缓冲按真实往返 taker 手续费折算（含安全系数），取代硬编码 0.2%
            breakeven_buffer = self._tp_sl_monitor.breakeven_buffer()
            if tp_type == "tp1":
                if side == "long":
                    new_sl_price = avg_price * (1 + breakeven_buffer)
                else:
                    new_sl_price = avg_price * (1 - breakeven_buffer)
            else:
                # TP2后止损移到TP1价格（假设TP1约为60%目标），并保证不低于保本缓冲
                if side == "long":
                    tp1_estimate = avg_price + (mark_price - avg_price) * 0.6
                    new_sl_price = max(tp1_estimate, avg_price * (1 + breakeven_buffer))
                else:
                    tp1_estimate = avg_price - (avg_price - mark_price) * 0.6
                    new_sl_price = min(tp1_estimate, avg_price * (1 - breakeven_buffer))

            new_trigger = round(new_sl_price, 4)
            if await asyncio.to_thread(self._check_immediate_trigger, symbol, side, new_trigger):
                logger.warning(f"New SL would immediately trigger for {symbol}, skipping update")
                return None
            # fail-closed：先挂新 SL（replace_existing=True，独立 clOrdId），成功后撤全部旧 SL
            new_order_id = await self.place_stop_loss(
                symbol=symbol,
                side=side,
                quantity=quantity,
                trigger_price=new_trigger,
                leverage=leverage,
                is_new_position=False,
                replace_existing=True,
            )

            if new_order_id:
                for old_id, _ in sl_orders:
                    if old_id != new_order_id:
                        self.cancel_conditional_order(symbol, old_id)
                self._add_audit_entry(
                    "update_stop_loss_after_tp", symbol, new_order_id,
                    {"tp_type": tp_type, "new": new_trigger, "quantity": quantity, "side": side},
                )
                logger.info(
                    f"SL uplifted after {tp_type} for {symbol}: new_sl={new_trigger:.4f} "
                    f"qty={quantity} (old SL cancelled after new confirmed)"
                )
            else:
                logger.error(f"New SL placement FAILED after {tp_type} for {symbol}, keeping old SL (fail-closed)")
            return new_order_id

        except Exception as e:
            logger.error(f"Failed to update SL after TP for {symbol}: {e}")
            return None

    def _heartbeat_resolve_stop_price(self, inst_id, pos_side, mark_price, avg_px, leverage):
        """r185：心跳补挂 SL 的价格解析（从 heartbeat_check 原样抽出以压行数，判据不变）。

        P1-fix: 优先使用 AdaptiveTpSlEngine 计算止损（基于入场价+ATR），
        而非 _calculate_stop_price 的 mark_price×8% 粗粒度默认值。
        """
        stop_price = None
        engine = getattr(self, "_adaptive_tp_sl_engine", None)
        if engine and avg_px > 0:
            try:
                ctx = engine.build_context(inst_id)
                comp = engine.compute(
                    symbol=inst_id,
                    entry_price=avg_px,
                    direction=pos_side,
                    current_price=mark_price,
                    apply_smoothing=False,
                    **{k: v for k, v in ctx.items() if k != "symbol"},
                )
                stop_price = comp.get("stop_loss")
                if stop_price:
                    logger.debug(
                        f"P1: Adaptive SL for {inst_id}: {stop_price:.4f} "
                        f"(entry={avg_px:.4f}, mark={mark_price:.4f})"
                    )
            except Exception as e:
                logger.debug(f"P1: Adaptive SL failed for {inst_id}, using fallback: {e}")
                stop_price = None
        if not stop_price:
            stop_price = self._calculate_stop_price(pos_side, mark_price, leverage)
        return stop_price

    @serialized_heartbeat
    async def heartbeat_check(self):
        """
        条件单心跳检测：确保所有持仓都有对应的止损和止盈条件单，
        丢失的自动补挂（交易所API有时会静默丢失条件单）。
        SL 丢失补挂 SL；TP 全部丢失时补挂两级 TP。
        """
        if not self._heartbeat_enabled:
            return 0

        # P2-2: 记录心跳检测开始时间
        heartbeat_start = time.time()
        self._last_heartbeat_at = heartbeat_start

        try:
            positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            # None = 查询失败：跳过本轮心跳，避免在 API 不可用时误判无持仓
            if positions is None:
                logger.warning("heartbeat_check: get_positions_checked() returned None (query failed), skipping this cycle")
                return 0
            # 止损恢复 fail-closed：恢复前先强制全量同步交易所 algo 单真值，
            # 避免网络半死时按本地缓存补挂重复/错误止损。同步失败则跳过本轮恢复。
            if not await self._sync_with_exchange():
                logger.warning(
                    "heartbeat_check: exchange algo sync failed (network half-dead), "
                    "skip SL/TP restoration this cycle"
                )
                return 0
            # r252: the first position read happened BEFORE the potentially slow
            # algo sync. A TP/profit-lock exit during that window made the old
            # snapshot oversized and r231 replaced SL/TP for the stale net.
            # Refresh exchange position truth immediately before right-sizing;
            # if it cannot be verified, skip this cycle rather than act on stale.
            fresh_positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            if fresh_positions is None:
                logger.warning(
                    "heartbeat_check: post-sync position refresh failed; "
                    "skip right-sizing/restoration this cycle (fail-closed)"
                )
                return 0
            positions = fresh_positions
            # r255: never let symbol-level r231 mutate stops when manual cross
            # and engine isolated positions coexist on the same instId+side.
            _ambiguous_position_sides = ambiguous_position_buckets(positions)

            restored_count = 0
            # r185：引擎台账归属校验（注入 provider 后生效；台账不可读 ⇒ fail-closed 跳过本轮）
            ownership_enforced, book_symbols = self._heartbeat_engine_book_snapshot()
            if ownership_enforced and book_symbols is None:
                logger.warning("heartbeat_check: engine book unavailable (fail-closed), skip SL/TP restoration this cycle")
                return 0

            for pos_data in positions:
                try:
                    inst_id = pos_data.get("instId", "")
                    if self._heartbeat_restore_blocked(inst_id, book_symbols, ownership_enforced):
                        continue  # 手动/框架外仓：本系统不替它挂 SL/TP，交易所侧触发就是替用户平仓
                    pos_side = str(pos_data.get("posSide", "net") or "net")
                    if pos_side not in ("long", "short"):
                        pos_side = "long" if float(pos_data.get("pos", 0) or 0) >= 0 else "short"
                    if (inst_id, pos_side) in _ambiguous_position_sides:
                        logger.critical(
                            f"[r255/r272] heartbeat skip {inst_id} {pos_side}: multiple exchange "
                            "positions share symbol+side (e.g. manual cross + bot isolated); "
                            "leave existing exchange stops untouched, fail-closed; isolate manual/bot exposure"
                        )
                        continue
                    # 账本一致性（修复4）：pos 是 OKX 合约张数，转币数再交 place_stop_loss
                    pos_qty = await asyncio.to_thread(self._okx_client.contracts_to_coins, inst_id, abs(float(pos_data.get("pos", 0))))
                    if pos_qty <= 0:
                        continue

                    leverage = int(float(pos_data.get("lever", 1) or 1))
                    # r231: post-fill TP/SL placement can take tens of seconds.
                    # Do not let heartbeat race it and add a second TP/SL ladder.
                    try:
                        c_time = float(pos_data.get("cTime", 0) or 0) / 1000.0
                    except (TypeError, ValueError):
                        c_time = 0.0
                    age = (time.time() - c_time) if c_time > 0 else None
                    grace = float(getattr(self, "_heartbeat_post_fill_grace_sec", 90.0) or 0.0)
                    if age is not None and 0 <= age < grace:
                        logger.debug(
                            f"heartbeat: skip fresh {inst_id} {pos_side} for "
                            f"{grace:.0f}s post-fill placement grace (age={age:.1f}s)")
                        continue
                    # r231: after a partial close (or after restart) right-size any
                    # overhanging TPs and the SL to the actual net position before
                    # the missing-order checks below.
                    try:
                        _rec = await self.reconcile_protection_for_position(
                            inst_id, pos_side, pos_qty, float(pos_data.get("avgPx", 0) or 0))
                        if any(_rec.get(k, 0) for k in
                               ("tp_replaced", "tp_cancelled", "sl_replaced", "sl_cancelled")):
                            logger.info(f"[r231] protection reconciled {inst_id} {pos_side} net={pos_qty}: {_rec}")
                    except Exception as _re:
                        logger.warning(f"[r231] protection reconcile failed {inst_id}: {_re}")
                    # --- SL 检查与补挂 ---
                    has_sl = any(
                        info["symbol"] == inst_id and info["type"] in ("stop_loss", "move_stop")
                        and info.get("side", "") == pos_side
                        for info in self._active_orders.values()
                    )

                    if not has_sl:
                        mark_price = float(pos_data.get("markPx", 0))
                        avg_px = float(pos_data.get("avgPx", 0))
                        if mark_price > 0:
                            stop_price = self._heartbeat_resolve_stop_price(
                                inst_id, pos_side, mark_price, avg_px, leverage)
                            if (stop_price and not await asyncio.to_thread(self._check_immediate_trigger, inst_id, pos_side, stop_price)
                                    and not self._has_active_order(inst_id, pos_side, "stop_loss")):
                                if self._heartbeat_restore_blocked(inst_id, book_symbols, ownership_enforced):
                                    continue  # r185：挂单前重查（循环期间可能刚进白名单/台账刷新）
                                result = await self.place_stop_loss(
                                    symbol=inst_id,
                                    side=pos_side,
                                    quantity=pos_qty,
                                    trigger_price=stop_price,
                                    leverage=leverage,
                                    is_new_position=False
                                )
                                if result:
                                    restored_count += 1
                                    logger.warning(f"Restored missing SL for {inst_id}: {stop_price:.4f}")
                    # --- TP 检查与补挂（仅当全部 TP 丢失时才补挂，避免重复挂单） ---
                    has_tp = any(
                        info["symbol"] == inst_id and info["type"] == "take_profit"
                        and info.get("side", "") == pos_side
                        for info in self._active_orders.values()
                    )

                    if not has_tp:
                        avg_px = float(pos_data.get("avgPx", 0))
                        if avg_px > 0:
                            # P1-1: 优先使用分段止盈（_calculate_tp_prices），保持与原始挂单一致的梯度平仓粒度
                            tp_prices = self._calculate_tp_prices(pos_side, avg_px)
                            # 尝试用自适应引擎优化TP距离（仅调整价格水平，不改变分段结构）
                            if hasattr(self, "_adaptive_tp_sl_engine") and self._adaptive_tp_sl_engine:
                                try:
                                    direction = pos_side
                                    adaptive_tp = None
                                    ctx = self._adaptive_tp_sl_engine.build_context(inst_id)
                                    result = self._adaptive_tp_sl_engine.compute(
                                        symbol=inst_id,
                                        entry_price=avg_px,
                                        direction=direction,
                                        current_price=float(pos_data.get("last", avg_px)),
                                        apply_smoothing=False,
                                        **{k: v for k, v in ctx.items() if k != "symbol"},
                                    )
                                    if result.get("take_profit"):
                                        adaptive_tp = result["take_profit"]
                                    if adaptive_tp and adaptive_tp > 0 and tp_prices:
                                        # 用自适应TP距离替换第一级价格，保持分段比例
                                        if direction == "long":
                                            tp_prices = [(adaptive_tp, tp_prices[0][1])]
                                        else:
                                            tp_prices = [(adaptive_tp, tp_prices[0][1])]
                                        logger.debug(f"P1-1: Adaptive TP override for {inst_id}: {adaptive_tp:.4f}")
                                except Exception as e:
                                    logger.debug(f"P1-1: Adaptive TP failed for {inst_id}, using staged fallback: {e}")
                                    if hasattr(self, "_adaptive_fallback_count"):
                                        self._adaptive_fallback_count += 1

                            for tp_price, tp_ratio in tp_prices:
                                stage_qty = pos_qty * tp_ratio
                                # 转合约张数取整判断最小手数
                                _stage_contracts = await asyncio.to_thread(self._okx_client.coin_to_contracts, inst_id, stage_qty)
                                contracts_check = await asyncio.to_thread(self._okx_client.round_quantity_to_lot, inst_id, _stage_contracts)
                                if contracts_check <= 0:
                                    continue
                                # 校验止盈价不会立即触发（使用 take_profit 方向逻辑）
                                if await asyncio.to_thread(self._check_immediate_trigger, inst_id, pos_side, tp_price, order_type="take_profit"):
                                    logger.warning(f"Skip restoring TP for {inst_id}: price {tp_price} would immediately trigger")
                                    continue
                                if self._heartbeat_restore_blocked(inst_id, book_symbols, ownership_enforced):
                                    break  # r185：挂单前重查（循环期间可能刚进白名单/台账刷新）
                                result = await self.place_take_profit(
                                    symbol=inst_id,
                                    side=pos_side,
                                    quantity=stage_qty,
                                    trigger_price=tp_price,
                                    leverage=leverage
                                )
                                if result:
                                    restored_count += 1
                                    logger.warning(f"Restored missing TP for {inst_id}: {tp_price:.4f}")
                except Exception as inner_e:
                    logger.error(f"Heartbeat check error for position: {inner_e}")
            # 优化3: 持仓超时扫描（告警为主；强平仅在显式配置开启时执行）
            self._scan_position_age(positions)

            if restored_count > 0:
                logger.info(f"Heartbeat check: restored {restored_count} missing conditional orders (SL/TP)")
            self._heartbeat_restored_count += restored_count
            # P2-2: 记录心跳恢复耗时（仅当有恢复操作时）
            heartbeat_duration = time.time() - heartbeat_start
            self._last_heartbeat_duration = heartbeat_duration
            if restored_count > 0:
                self._heartbeat_restore_latencies.append(heartbeat_duration)
                if len(self._heartbeat_restore_latencies) > self._heartbeat_restore_latencies_max:
                    self._heartbeat_restore_latencies.pop(0)

            return restored_count

        except Exception as e:
            logger.error(f"Heartbeat check failed: {e}")
            # P2-2: 即使失败也记录耗时
            self._last_heartbeat_duration = time.time() - heartbeat_start
            return 0

    def _scan_position_age(self, positions) -> None:
        """优化3（对标 Hummingbot PositionExecutor time_limit）：持仓超时监控。

        - 告警：持仓时长 >= position_age_alert_hours（默认 24h，0=禁用），
          同 "symbol:posSide" 1 小时限频，提示疑似僵尸仓（SL/TP 双失或逻辑卡死）
        - 强平：仅当 position_age_force_close_hours > 0 且持仓时长超过该值时，
          市价 reduce_only 撤仓（默认 0=禁用）；失败仅记错误，下轮心跳重试
        - cTime 缺失/非法/在未来 → 跳过该 symbol，不做否定推断（弱网安全）
        """
        alert_hours = self._position_age_alert_hours
        force_hours = self._position_age_force_close_hours
        if alert_hours <= 0 and force_hours <= 0:
            return
        now_ms = time.time() * 1000.0
        if not math.isfinite(now_ms):
            return
        for pos_data in positions or []:
            try:
                inst_id = str(pos_data.get("instId", "") or "")
                pos_raw = pos_data.get("pos", 0)
                try:
                    pos_val = float(pos_raw)
                except (TypeError, ValueError):
                    continue
                if not inst_id or not math.isfinite(pos_val) or abs(pos_val) <= 0:
                    continue
                try:
                    c_time = float(pos_data.get("cTime", 0) or 0)
                except (TypeError, ValueError):
                    continue
                # cTime 缺失/非法/在未来：跳过，不告警不强平
                if not math.isfinite(c_time) or c_time <= 0 or c_time > now_ms:
                    continue
                age_hours = (now_ms - c_time) / 3_600_000.0
                pos_side = str(pos_data.get("posSide", "net") or "net")
                key = f"{inst_id}:{pos_side}"
                if alert_hours > 0 and age_hours >= alert_hours:
                    last_warned = self._position_age_warned_at.get(key, 0)
                    if time.time() - last_warned >= 3600:
                        self._position_age_warned_at[key] = time.time()
                        logger.warning(
                            f"PositionAge: {key} 持仓已 {age_hours:.1f}h（阈值 {alert_hours:.0f}h），"
                            f"疑似僵尸仓，请人工核查 SL/TP 是否丢失或策略逻辑卡死"
                        )
                if force_hours > 0 and age_hours >= force_hours:
                    logger.warning( f"PositionAge: {key} 持仓 {age_hours:.1f}h 超过强平阈值 " f"{force_hours:.0f}h，执行市价撤仓" )
                    try:
                        res = self._okx_client.close_position(inst_id, pos_side)
                        if res and not res.get("_failed"):
                            self._position_age_force_closed_count += 1
                            logger.warning(f"PositionAge: {key} 超时强平已提交")
                        else:
                            logger.error(f"PositionAge: {key} 超时强平失败: {res}")
                    except Exception as e:
                        logger.error(f"PositionAge: {key} 超时强平异常: {e}")
            except Exception as e:
                logger.debug(f"PositionAge scan error for {pos_data}: {e}")

    async def _save_flush_loop(self):
        """P2-3: 定期刷新脏状态到磁盘（每 5 秒检查一次）"""
        while self._running:
            try:
                await asyncio.sleep(5.0)
                if self._save_dirty:
                    self._flush_active_orders()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Save flush loop error: {e}")
                await asyncio.sleep(1.0)

    # ==================== P2: 孤儿条件单清理 ====================

    async def _orphan_cleanup_loop(self):
        """定期清理孤儿条件单（持仓已不存在但条件单仍在）"""
        while self._running:
            try:
                await self.cleanup_orphaned_orders()
            except Exception as e:
                logger.error(f"Orphan cleanup loop error: {e}")
            await asyncio.sleep(120)  # 每2分钟检查一次

    async def cleanup_orphaned_orders(self) -> int:
        """
        清理孤儿条件单：取消所有持仓已不存在的条件单
        返回清理的订单数量
        """
        try:
            positions = await asyncio.to_thread(self._okx_client.get_positions_checked)
            # None = 查询失败（网络/API错误）：绝不能降级为空列表，否则所有条件单都会被误判为孤儿并取消
            # [] = 成功但无持仓：安全清理真正的孤儿单
            if positions is None:
                logger.warning("cleanup_orphaned_orders: get_positions_checked() returned None (query failed), skipping cleanup to avoid wiping protection orders")
                return 0
            active_sides = set()  # (instId, posSide) 持仓方向对
            for p in positions:
                inst_id = p.get("instId", "")
                pos_qty = abs(float(p.get("pos", 0)))
                if inst_id and pos_qty > 0:
                    active_sides.add((inst_id, p.get("posSide", "net")))

            cleaned_count = 0
            failed_count = 0
            protected_skipped = 0
            orphan_ids = []
            # 检查活跃条件单：持仓已不存在，或方向已翻转（对向遗留单不再保护当前持仓）
            for order_id, order_info in list(self._active_orders.items()):
                symbol = order_info.get("symbol", "")
                side = order_info.get("side", "")
                if symbol and (symbol, side) not in active_sides:
                    # 手动仓的保护单绝不自动撤：持仓查询缺失/解析异常时，
                    # 交易所侧看起来“无持仓”，撤掉就是扒掉用户仓位的止盈止损。
                    if is_protected_symbol(symbol, "孤儿条件单清理"):
                        guard_skip_receipt(symbol, "孤儿条件单清理")
                        protected_skipped += 1
                        continue
                    # 该持仓已不存在或方向已变，取消条件单
                    client_id = order_info.get("algo_cl_ord_id") or order_info.get("clOrdId") or "-"
                    try:
                        if order_info.get("is_algo"):
                            cancelled = await asyncio.to_thread(self._okx_client.cancel_algo_order, symbol, order_id)
                        else:
                            cancelled = await asyncio.to_thread(self._okx_client.cancel_order, symbol, order_id)
                    except Exception as e:
                        # 「没撤成」不是「不存在」：按 #169 口径带上异常类型，撤单失败须可归因
                        failed_count += 1
                        logger.warning(f"Orphan cancel failed (order may still be live): "
                                       f"{order_id} clOrdId={client_id} for {symbol}/{side}: "
                                       f"{type(e).__name__}: {e}")
                        # 留在登记里等下一轮：撤单超时的单可能其实已在交易所触发成交，
                        # 只有继续登记才会走 _sync_with_exchange 的 history 落成交；
                        # 此处直接摘除＝账面以为撤了、实际既没撤也没记账（TP 回执永久丢失）
                        continue
                    if not cancelled:
                        # cancel_* 失败返回 None（不抛异常，如 HTTP 403）：未获交易所确认不得摘登记
                        failed_count += 1
                        logger.warning(f"Orphan cancel failed (order may still be live): {order_id} clOrdId={client_id} for {symbol}/{side}: cancel returned {cancelled!r}")
                        continue
                    orphan_ids.append(order_id)
                    cleaned_count += 1
                    logger.info(f"Cleaned orphaned conditional order: {order_id} "
                                f"clOrdId={client_id} for {symbol}/{side} (position gone or flipped)")

            if orphan_ids or failed_count or protected_skipped:
                logger.info(f"Orphan cleanup receipt: cancelled={len(orphan_ids)} "
                            f"failed_kept_for_retry={failed_count} "
                            f"protected_skipped={protected_skipped}")
            # 清理失败订单列表中超过24小时的旧记录
            stale_failed_ids = []
            now = time.time()
            for order_id, order_info in list(self._failed_orders.items()):
                failed_at = order_info.get("failed_at", 0)
                if isinstance(failed_at, str):
                    try:
                        failed_at = datetime.fromisoformat(failed_at).timestamp()
                    except (ValueError, TypeError):
                        failed_at = 0
                if now - failed_at > 86400:  # 24小时
                    stale_failed_ids.append(order_id)

            for order_id in stale_failed_ids:
                self._failed_orders.pop(order_id, None)
                cleaned_count += 1
            # 清理待重试列表中超过1小时且重试次数已用完的
            stale_pending_ids = []
            for order_id, order_info in list(self._pending_orders.items()):
                retry_count = order_info.get("retry_count", 0)
                created_at = order_info.get("created_at", 0)
                if isinstance(created_at, str):
                    try:
                        created_at = datetime.fromisoformat(created_at).timestamp()
                    except (ValueError, TypeError):
                        created_at = 0
                if retry_count >= self._max_retries and now - created_at > 3600:
                    stale_pending_ids.append(order_id)

            for order_id in stale_pending_ids:
                self._failed_orders[order_id] = self._pending_orders.pop(order_id, {})
                self._failed_orders[order_id]["failed_at"] = now
                cleaned_count += 1
            # 从活跃订单中移除孤儿
            for order_id in orphan_ids:
                self._active_orders.pop(order_id, None)

            if cleaned_count > 0:
                self._save_active_orders()
                logger.info(f"Orphan cleanup: removed {cleaned_count} stale/failed/orphaned orders "
                           f"(orphans={len(orphan_ids)}, stale_failed={len(stale_failed_ids)}, "
                           f"stale_pending={len(stale_pending_ids)})")

            return cleaned_count
        except Exception as e:
            logger.error(f"Failed to cleanup orphaned orders: {e}")
            return 0

    def get_sl_orders_for_symbol(self, symbol: str) -> List[Tuple[str, Dict[str, Any]]]:
        """获取指定币种的所有止损单"""
        return [
            (oid, info) for oid, info in self._active_orders.items()
            if info["symbol"] == symbol and info["type"] in ("stop_loss", "move_stop")
        ]

    def get_tp_orders_for_symbol(self, symbol: str) -> List[Tuple[str, Dict[str, Any]]]:
        """获取指定币种的所有止盈单"""
        return [
            (oid, info) for oid, info in self._active_orders.items()
            if info["symbol"] == symbol and info["type"] == "take_profit"
        ]

    def get_active_orders(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._active_orders)

    def get_protection_view(self) -> Dict[str, Any]:
        """统一止盈止损保护视图（单一口径，供 scheduler / dashboard 复用）。

        把交易所侧条件单（SL/TP/move_stop）与当前持仓按 (instId, posSide) 对齐，
        输出每个持仓是否已挂止损/止盈，以及「未受保护持仓」清单与汇总统计。
        纯只读聚合，不参与下单路径。
        """
        try:
            positions = self._okx_client.get_positions_checked() or []
            algo_orders = self._okx_client.get_algo_orders() or []
        except Exception as e:
            logger.warning(f"get_protection_view failed to fetch positions/orders: {e}")
            positions, algo_orders = [], []
        return self._tp_sl_monitor.build_protection_view(positions, algo_orders)

    def get_pending_orders(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._pending_orders)

    def get_failed_orders(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._failed_orders)

    def get_detailed_stats(self) -> Dict[str, Any]:
        """获取详细的条件单统计（按类型分组）"""
        sl_count = 0
        tp_count = 0
        move_stop_count = 0
        by_symbol: Dict[str, Dict[str, int]] = {}

        for order_info in self._active_orders.values():
            symbol = order_info["symbol"]
            otype = order_info["type"]
            if symbol not in by_symbol:
                by_symbol[symbol] = {"sl": 0, "tp": 0, "move_stop": 0}

            if otype == "stop_loss":
                sl_count += 1
                by_symbol[symbol]["sl"] += 1
            elif otype == "take_profit":
                tp_count += 1
                by_symbol[symbol]["tp"] += 1
            elif otype == "move_stop":
                move_stop_count += 1
                by_symbol[symbol]["move_stop"] += 1

        return {
            "active_sl_count": sl_count,
            "active_tp_count": tp_count,
            "active_move_stop_count": move_stop_count,
            "total_active": len(self._active_orders),
            "pending_count": len(self._pending_orders),
            "failed_count": len(self._failed_orders),
            "by_symbol": by_symbol,
        }

    def get_stats(self) -> Dict[str, Any]:
        """获取条件单统计信息"""
        return self.get_detailed_stats()

    # ==================== 错误分类 ====================

    def _categorize_error(self, error: Exception, s_code: str = None) -> str:
        """
        P2-5: 增强错误分类 — 更细粒度的子类别
        参数：
        - error: 异常对象
        - s_code: OKX API 返回的 sCode（如果有）
        返回主类别（如 "network", "order_rejected"）
        """
        error_str = str(error).lower()
        error_type = type(error).__name__.lower()

        # P2-5: 追踪 OKX 特定错误码
        if s_code:
            self._okx_error_codes[s_code] = self._okx_error_codes.get(s_code, 0) + 1

        # 网络错误 — 细分超时和连接错误
        if any(kw in error_str for kw in ["timeout", "timed out"]):
            category = "network"
            self._error_counts["network_timeout"] = self._error_counts.get("network_timeout", 0) + 1
        elif any(kw in error_str for kw in ["connection", "network", "dns", "reset", "refused",
                                            "broken pipe", "eof", "httperror", "socket"]):
            category = "network"
            self._error_counts["network_connection"] = self._error_counts.get("network_connection", 0) + 1
        elif "connection" in error_type:
            category = "network"
            self._error_counts["network_connection"] = self._error_counts.get("network_connection", 0) + 1
        # 认证错误 — 细分签名和 API Key
        elif any(kw in error_str for kw in ["signature", "invalid sign", "sign error"]):
            category = "auth"
            self._error_counts["auth_signature"] = self._error_counts.get("auth_signature", 0) + 1
        elif any(kw in error_str for kw in ["auth", "unauthorized", "api key", "apikey",
                                              "login", "credential", "forbidden"]):
            category = "auth"
            self._error_counts["auth_api_key"] = self._error_counts.get("auth_api_key", 0) + 1
        # 频率限制
        elif any(kw in error_str for kw in ["rate limit", "too many requests", "throttle", "429",
                                              "exceed", "frequency", "request limit"]):
            category = "rate_limit"
        # 订单被拒 — 细分子类别
        elif any(kw in error_str for kw in ["order would", "immediately trigger", "invalid price",
                                              "51277"]):  # 价格立即触发
            category = "order_rejected"
            self._error_counts["order_rejected_price"] = self._error_counts.get("order_rejected_price", 0) + 1
        elif any(kw in error_str for kw in ["51261", "overflow", "order limit", "too many orders"]):  # 订单超限
            category = "order_rejected"
            self._error_counts["order_rejected_overflow"] = self._error_counts.get("order_rejected_overflow", 0) + 1
        elif any(kw in error_str for kw in ["51068", "duplicate"]):  # 重复订单
            category = "order_rejected"
            self._error_counts["order_rejected_duplicate"] = self._error_counts.get("order_rejected_duplicate", 0) + 1
        elif any(kw in error_str for kw in ["insufficient", "balance", "margin", "position",
                                              "quantity", "lot size", "min size"]):  # 数量/余额问题
            category = "order_rejected"
            self._error_counts["order_rejected_quantity"] = self._error_counts.get("order_rejected_quantity", 0) + 1
        elif any(kw in error_str for kw in ["order rejected", "-2021", "-2022", "invalid order",
                                              "not allowed", "cancel", "filled", "already"]):
            category = "order_rejected"
        else:
            category = "unknown"

        # 主类别计数
        self._error_counts[category] = self._error_counts.get(category, 0) + 1
        return category

    # ==================== 审计日志 ====================

    def _add_audit_entry(self, action: str, symbol: str, order_id: str = "",
                         details: Dict[str, Any] = None):
        """添加审计日志条目，最多保留 _audit_log_max 条"""
        entry = {
            "timestamp": datetime.now().isoformat(),
            "action": action,
            "symbol": symbol,
            "order_id": order_id,
            "details": details or {},
        }
        self._audit_log.append(entry)
        if len(self._audit_log) > self._audit_log_max:
            self._audit_log = self._audit_log[-self._audit_log_max:]

    def get_audit_trail(self, symbol: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取审计日志

        参数：
        - symbol: 筛选指定币种，None 返回全部
        - limit: 返回条数上限
        """
        entries = self._audit_log
        if symbol:
            entries = [e for e in entries if e["symbol"] == symbol]
        return entries[-limit:]

    # ==================== 热更新 ====================

    def update_config(self, config: Dict[str, Any]):
        """
        热更新配置，支持更新：
        - retry_interval: 重试间隔
        - max_retries: 最大重试次数
        - heartbeat_enabled: 心跳检测开关
        - sync_enabled: 同步循环开关

        所有变更会被记录到日志。
        """
        changes = []

        if "retry_interval" in config:
            new_val = _safe_int(config["retry_interval"])
            if new_val is not None and new_val != self._retry_interval:
                changes.append(f"retry_interval: {self._retry_interval} -> {new_val}")
                self._retry_interval = new_val

        if "max_retries" in config:
            new_val = _safe_int(config["max_retries"])
            if new_val is not None and new_val != self._max_retries:
                changes.append(f"max_retries: {self._max_retries} -> {new_val}")
                self._max_retries = new_val

        if "heartbeat_enabled" in config:
            new_val = _safe_bool(config["heartbeat_enabled"])
            if new_val is not None and new_val != self._heartbeat_enabled:
                changes.append(f"heartbeat_enabled: {self._heartbeat_enabled} -> {new_val}")
                self._heartbeat_enabled = new_val

        if "sync_enabled" in config:
            new_val = _safe_bool(config["sync_enabled"])
            if new_val is not None and new_val != self._sync_enabled:
                changes.append(f"sync_enabled: {self._sync_enabled} -> {new_val}")
                self._sync_enabled = new_val

        if changes:
            logger.info(f"ConditionalOrderManager config updated: {', '.join(changes)}")
        else:
            logger.debug("ConditionalOrderManager config update: no changes detected")

    # ==================== 状态持久化（带版本号） ====================

    def collect_persistent_state(self) -> Dict[str, Any]:
        """收集所有需要持久化的状态，包含版本号和时间戳"""
        return {
            "version": 2,
            "saved_at": datetime.now().isoformat(),
            "active_orders": dict(self._active_orders),
            "pending_orders": dict(self._pending_orders),
            "failed_orders": dict(self._failed_orders),
        }

    def restore_persistent_state(self, state: Dict[str, Any]):
        """从持久化数据恢复状态"""
        if not isinstance(state, dict):
            logger.warning("restore_persistent_state: invalid state format")
            return

        self._active_orders = state.get("active_orders", {})
        self._pending_orders = state.get("pending_orders", {})
        self._failed_orders = state.get("failed_orders", {})

        # 归一化 side 为持仓方向：历史脏数据可能把买卖方向（buy平空/sell平多）写入 side，
        # 导致 cleanup_orphaned_orders/heartbeat 按持仓方向对齐时误判（如误取消保护单）。
        for _oid, _info in self._active_orders.items():
            if isinstance(_info, dict):
                _side = _info.get("side", "")
                if _side == "buy":
                    _info["side"] = "short"
                elif _side == "sell":
                    _info["side"] = "long"

        saved_version = state.get("version", 1)
        saved_at = state.get("saved_at", "unknown")
        logger.info(
            f"Restored persistent state v{saved_version} from {saved_at}: "
            f"{len(self._active_orders)} active, {len(self._pending_orders)} pending, "
            f"{len(self._failed_orders)} failed"
        )

    # ==================== 批量操作 ====================

    async def batch_cancel_orders(self, symbols: List[str]) -> Dict[str, Any]:
        """
        批量取消指定币种的所有条件单

        返回：
        {
            "success": 成功取消数,
            "failed": 失败取消数,
            "by_symbol": {symbol: {"success": int, "failed": int}}
        }
        """
        results = {"success": 0, "failed": 0, "by_symbol": {}}
        symbols_set = set(symbols)

        # 收集需要取消的订单
        orders_to_cancel: List[Tuple[str, Dict[str, Any]]] = []
        for order_id, order_info in self._active_orders.items():
            if order_info["symbol"] in symbols_set:
                orders_to_cancel.append((order_id, order_info))

        for order_id, order_info in orders_to_cancel:
            symbol = order_info["symbol"]
            if symbol not in results["by_symbol"]:
                results["by_symbol"][symbol] = {"success": 0, "failed": 0}

            try:
                if order_info.get("is_algo"):
                    result = await asyncio.to_thread(self._okx_client.cancel_algo_order, symbol, order_id)
                else:
                    result = await asyncio.to_thread(self._okx_client.cancel_order, symbol, order_id)

                if result:
                    self._active_orders.pop(order_id, None)
                    results["success"] += 1
                    results["by_symbol"][symbol]["success"] += 1
                    self._add_audit_entry("batch_cancel", symbol, order_id, {"status": "success"})
                else:
                    results["failed"] += 1
                    results["by_symbol"][symbol]["failed"] += 1
                    self._add_audit_entry("batch_cancel", symbol, order_id, {"status": "failed"})
            except Exception as e:
                self._categorize_error(e)
                results["failed"] += 1
                results["by_symbol"][symbol]["failed"] += 1
                logger.error(f"Batch cancel failed for {symbol} order {order_id}: {e}")

        self._save_active_orders()
        logger.info(
            f"Batch cancel completed: {results['success']} success, {results['failed']} failed "
            f"across {len(symbols)} symbols"
        )
        return results

    async def batch_place_stop_losses(self, positions: List[Dict]) -> Dict[str, Any]:
        """
        批量放置止损单

        参数 positions 中每个元素应包含：
        - symbol, side, quantity, trigger_price, leverage, is_new_position(可选)

        返回：
        {
            "success": 成功数,
            "failed": 失败数,
            "order_ids": [成功创建的 order_id 列表],
            "by_symbol": {symbol: {"success": bool, "order_id": str}}
        }
        """
        results = {"success": 0, "failed": 0, "order_ids": [], "by_symbol": {}}

        for pos in positions:
            symbol = pos.get("symbol", "")
            side = pos.get("side", "long")
            quantity = _safe_float(pos.get("quantity", 0), 0) or 0
            trigger_price = _safe_float(pos.get("trigger_price", 0), 0) or 0
            leverage = _safe_int(pos.get("leverage", 1), 1) or 1
            is_new_position = pos.get("is_new_position", True)

            results["by_symbol"][symbol] = {"success": False, "order_id": None}

            if quantity <= 0 or trigger_price <= 0:
                logger.warning(f"Batch SL: skipping {symbol} due to invalid params (qty={quantity}, tp={trigger_price})")
                results["failed"] += 1
                continue

            try:
                order_id = await self.place_stop_loss(
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    trigger_price=trigger_price,
                    leverage=leverage,
                    is_new_position=is_new_position,
                )
                if order_id:
                    results["success"] += 1
                    results["order_ids"].append(order_id)
                    results["by_symbol"][symbol]["success"] = True
                    results["by_symbol"][symbol]["order_id"] = order_id
                else:
                    results["failed"] += 1
            except Exception as e:
                self._categorize_error(e)
                results["failed"] += 1
                logger.error(f"Batch SL failed for {symbol}: {e}")

        logger.info(
            f"Batch stop loss completed: {results['success']} success, {results['failed']} failed "
            f"across {len(positions)} positions"
        )
        return results

    async def batch_place_take_profits(self, positions: List[Dict]) -> Dict[str, Any]:
        """
        批量放置止盈单

        参数 positions 中每个元素应包含：
        - symbol, side, quantity, trigger_price, leverage

        返回：
        {
            "success": 成功数,
            "failed": 失败数,
            "order_ids": [成功创建的 order_id 列表],
            "by_symbol": {symbol: {"success": bool, "order_id": str}}
        }
        """
        results = {"success": 0, "failed": 0, "order_ids": [], "by_symbol": {}}

        for pos in positions:
            symbol = pos.get("symbol", "")
            side = pos.get("side", "long")
            quantity = _safe_float(pos.get("quantity", 0), 0) or 0
            trigger_price = _safe_float(pos.get("trigger_price", 0), 0) or 0
            leverage = _safe_int(pos.get("leverage", 1), 1) or 1

            results["by_symbol"][symbol] = {"success": False, "order_id": None}

            if quantity <= 0 or trigger_price <= 0:
                logger.warning(f"Batch TP: skipping {symbol} due to invalid params (qty={quantity}, tp={trigger_price})")
                results["failed"] += 1
                continue

            try:
                order_id = await self.place_take_profit(
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    trigger_price=trigger_price,
                    leverage=leverage,
                )
                if order_id:
                    results["success"] += 1
                    results["order_ids"].append(order_id)
                    results["by_symbol"][symbol]["success"] = True
                    results["by_symbol"][symbol]["order_id"] = order_id
                else:
                    results["failed"] += 1
            except Exception as e:
                self._categorize_error(e)
                results["failed"] += 1
                logger.error(f"Batch TP failed for {symbol}: {e}")

        logger.info(
            f"Batch take profit completed: {results['success']} success, {results['failed']} failed "
            f"across {len(positions)} positions"
        )
        return results

    # ==================== 增强指标 ====================

    def get_enhanced_stats(self) -> Dict[str, Any]:
        """获取增强统计信息，包含成功率、重试统计、心跳恢复、同步次数、每币种订单数、运行时长等"""
        total_placed = self._placed_count + self._failed_placement_count
        success_rate = (self._placed_count / total_placed * 100) if total_placed > 0 else 0.0

        retry_success_rate = (
            (self._retry_success_count / self._retry_total_count * 100)
            if self._retry_total_count > 0
            else 0.0
        )

        avg_retry_count = (
            (self._retry_total_count / self._failed_placement_count)
            if self._failed_placement_count > 0
            else 0.0
        )

        # 每币种订单数
        per_symbol: Dict[str, int] = {}
        for info in self._active_orders.values():
            sym = info["symbol"]
            per_symbol[sym] = per_symbol.get(sym, 0) + 1

        uptime_seconds = time.time() - self._uptime_start

        return {
            # 基础统计
            "active_orders": len(self._active_orders),
            "pending_orders": len(self._pending_orders),
            "failed_orders": len(self._failed_orders),
            # 成功率
            "placed_count": self._placed_count,
            "failed_placement_count": self._failed_placement_count,
            "success_rate": round(success_rate, 2),
            # 重试统计
            "retry_success_count": self._retry_success_count,
            "retry_total_count": self._retry_total_count,
            "retry_success_rate": round(retry_success_rate, 2),
            "avg_retry_count": round(avg_retry_count, 2),
            # 心跳和同步
            "heartbeat_restored_count": self._heartbeat_restored_count,
            "sync_operations_count": self._sync_operations_count,
            # 每币种
            "per_symbol": per_symbol,
            # 运行时长
            "uptime_seconds": round(uptime_seconds, 1),
            "uptime_human": self._format_uptime(uptime_seconds),
            # 错误分类（P2-5: 增强细粒度分类）
            "error_counts": dict(self._error_counts),
            # P2-5: OKX 特定错误码追踪
            "okx_error_codes": dict(self._okx_error_codes),
            # P2-7: 限流器状态
            "rate_limiter": {
                "window_seconds": self._rate_limit_window_sec,
                "max_per_window": self._rate_limit_max_per_window,
                "per_symbol": {
                    symbol: {
                        "count_in_window": len([ts for ts in timestamps if ts > time.time() - self._rate_limit_window_sec]),
                        "timestamps": timestamps[-5:],  # 最近 5 次
                    }
                    for symbol, timestamps in self._placement_timestamps.items()
                },
            },
            # P1-4: 企业级强化：按品种熔断器状态
            "circuit_breaker": {
                "open_symbols": [sym for sym, is_open in self._circuit_open.items() if is_open],
                "per_symbol": {
                    sym: {
                        "open": self._circuit_open.get(sym, False),
                        "opened_at": self._circuit_opened_at.get(sym, 0),
                        "consecutive_failures": self._consecutive_failures.get(sym, 0),
                    }
                    for sym in set(list(self._circuit_open.keys()) + list(self._consecutive_failures.keys()))
                },
                "threshold": self._circuit_threshold,
                "cooldown_seconds": self._circuit_cooldown,
            },
            # 审计日志条数
            "audit_entries": len(self._audit_log),
            # 配置状态
            "config": {
                "retry_interval": self._retry_interval,
                "max_retries": self._max_retries,
                "heartbeat_enabled": self._heartbeat_enabled,
                "sync_enabled": self._sync_enabled,
            },
            # P2-2: TP/SL pipeline metrics
            "placement_latency": {
                "count": len(self._placement_latencies),
                "avg_seconds": round(sum(self._placement_latencies) / len(self._placement_latencies), 3) if self._placement_latencies else None,
                "min_seconds": round(min(self._placement_latencies), 3) if self._placement_latencies else None,
                "max_seconds": round(max(self._placement_latencies), 3) if self._placement_latencies else None,
                "p95_seconds": round(sorted(self._placement_latencies)[int(len(self._placement_latencies) * 0.95)], 3) if len(self._placement_latencies) >= 2 else None,
            },
            "heartbeat_metrics": {
                "last_at": self._last_heartbeat_at,
                "last_duration_seconds": round(self._last_heartbeat_duration, 3) if self._last_heartbeat_duration else None,
                "restore_count": len(self._heartbeat_restore_latencies),
                "restore_avg_seconds": round(sum(self._heartbeat_restore_latencies) / len(self._heartbeat_restore_latencies), 3) if self._heartbeat_restore_latencies else None,
                "restore_max_seconds": round(max(self._heartbeat_restore_latencies), 3) if self._heartbeat_restore_latencies else None,
            },
            # P2-8: 降级事件统计
            "degradation": {
                "adaptive_fallback_count": self._adaptive_fallback_count,
                "adaptive_engine_available": hasattr(self, "_adaptive_tp_sl_engine") and self._adaptive_tp_sl_engine is not None,
            },
        }

    def _format_uptime(self, seconds: float) -> str:
        """将秒数格式化为人类可读的运行时长"""
        days, rem = divmod(int(seconds), 86400)
        hours, rem = divmod(rem, 3600)
        minutes, secs = divmod(rem, 60)
        parts = []
        if days:
            parts.append(f"{days}d")
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{secs}s")
        return " ".join(parts)
