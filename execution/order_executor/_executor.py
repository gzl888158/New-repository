"""负责订单的提交执行、限流重试、滑点控制与多策略止损管理。"""
import asyncio
import json
import os
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from loguru import logger

from kernel.capital_attrition_analyzer import CapitalAttritionAnalyzer
from kernel.direction_unifier import DirectionUnifier
from kernel.event_id import EventContext
from kernel.external_trade_flow import NON_ENGINE_STRATEGIES
from kernel.order_fingerprint_masker import OrderFingerprintMasker
from kernel.unified_layer import EventType
from kernel.independent_lane import is_independent_lane_strategy, lane_max_positions
from kernel.open_intent_registry import get_open_intent_registry
from kernel.profit_optimizer import EnhancedStopLoss, ProfitOptimizer
from utils.helpers import get_price_precision, safe_float
from utils import clock_skew

from ..order_intent import OrderIntentGuard, build_intent_key
from ..order_lifecycle_manager import OrderLifecycleManager, OrderPhase, OrderStatus
from ..order_persistence import (
    OrderStore,
    TradingGate,
)
from ..order_queue import TokenBucket
from ..latency_trace import LatencyTracer
from ..pretrade_guard import requote_post_only, stale_drift_if_reject
from ..shadow_mirror import load_shadow_mirror
from ..slippage_optimizer import SlippageOptimizer
from ._capital_checks import CapitalChecksMixin
from ._cost_analysis import CostAnalysisMixin
from ._deferred_tp_sl import DeferredTpSlMixin
from ._dependency_setup import DependencySetupMixin
from ._enums import PartialFillAction, RetryableError
from ._close_qty_guard import CloseQtyGuardMixin
from ._execution_quality_loop import ExecutionQualityLoopMixin
from ._execution_stats import ExecutionStatsMixin
from ._fill_gate import FillGateMixin
from ._r296_cancel_guard import handle_canceled_unfilled
from ._ghost_bill_backfill import GhostBillBackfillMixin
from ._ghost_cleanup import GhostCleanupMixin
from ._idempotency import (
    DETERMINISTIC_REJECT_CODES,
    IdempotencyMixin,
    RETRYABLE_ERROR_CODES,
)
from ._order_persistence_mixin import OrderPersistenceMixin
from ._order_placement import OrderPlacementMixin
from ._order_tracking import OrderTrackingMixin
from ._post_only_requote import PostOnlyRequoteMixin
from ._partial_fill import PartialFillMixin
from ._position_eviction import PositionEvictionMixin
from ._post_order_ops import PostOrderOpsMixin
from ._reconciliation import ReconciliationMixin
from ._signal_handling import SignalHandlingMixin
from ._spot_close_guard import SpotCloseGuardMixin
from ._stoploss_reconcile import StopLossReconcileMixin
from ._tp_sl_management import TpSlManagementMixin
from kernel.manual_override_scope import is_unowned_risk_order, manual_override_whitelist_path
from ._critical_io import CriticalIoMixin, critical_to_thread

class OrderExecutor(
    CriticalIoMixin,
    CloseQtyGuardMixin,
    ExecutionQualityLoopMixin,
    DependencySetupMixin,
    OrderPersistenceMixin,
    IdempotencyMixin,
    CapitalChecksMixin,
    PartialFillMixin,
    FillGateMixin,
    GhostBillBackfillMixin,
    GhostCleanupMixin,
    SpotCloseGuardMixin,
    PostOnlyRequoteMixin,
    ExecutionStatsMixin,
    PositionEvictionMixin,
    OrderPlacementMixin,
    TpSlManagementMixin,
    PostOrderOpsMixin,
    DeferredTpSlMixin,
    CostAnalysisMixin,
    StopLossReconcileMixin,
    ReconciliationMixin,
    OrderTrackingMixin,
    SignalHandlingMixin,
):
    def __init__(self, config: Dict[str, Any], okx_client, redis_cache, sqlite_storage, account_manager=None, trade_journal=None):
        self.config = config
        self.okx_client = okx_client
        self.redis_cache = redis_cache
        self.sqlite_storage = sqlite_storage
        self._account_manager = account_manager
        self._trade_journal = trade_journal
        self._rate_limit = config["execution"]["rate_limit"]["rest_requests_per_second"]
        self._retry_attempts = config["execution"]["retry_attempts"]
        self._slippage_tolerance = config["execution"]["slippage_tolerance"]
        self._token_bucket = TokenBucket(self._rate_limit, capacity=20)
        self._last_request_time = 0
        self._active_orders: Dict[str, Dict[str, Any]] = {}

        self._order_queue = None
        # 后台任务引用：start() 创建、stop() 负责 cancel+await，防泄漏与重复创建
        self._tasks: List[asyncio.Task] = []
        # P0-2: 追踪 TP/SL 后台任务，防止任务引用丢失导致异常静默
        self._tp_sl_background_tasks: Set[asyncio.Task] = set()
        # A2: 通用后台任务集合，_spawn_background 存入并挂 done 回调（记录异常后 discard），
        # 防止裸 asyncio.create_task 引用被 GC 回收导致任务取消与异常静默
        self._background_tasks: Set[asyncio.Task] = set()
        # P0-2: 平仓信号去重 — 防止多引擎（ProfitLock/Reversal/分级止盈）同一周期重复平仓
        self._close_signal_guard: Dict[str, float] = {}
        self._close_signal_guard_ttl: float = 3.0
        # 强化止损管理器：按策略名分别管理
        self._stop_managers: Dict[str, EnhancedStopLoss] = {
            "grid": EnhancedStopLoss(config, "grid"),
            "trend": EnhancedStopLoss(config, "trend"),
            "scalping": EnhancedStopLoss(config, "scalping"),
            "arbitrage": EnhancedStopLoss(config, "arbitrage"),
            "spot_grid": EnhancedStopLoss(config, "spot_grid"),
            "spot_martingale": EnhancedStopLoss(config, "spot_martingale"),
            "default": EnhancedStopLoss(config, "trend"),  # P1-8: 通用默认止损（使用 trend 参数）
        }
        self._position_strategy_map: Dict[str, str] = {}  # symbol -> strategy_name
        self._position_entry_time: Dict[str, datetime] = {}  # symbol -> entry_time
        # r199（#497）：引擎归属的短时记忆——引擎仓在 position_state.json 落盘前
        # 以及条件单平仓成交以空 clOrdId 被轮询到之前，不能被当作跟单外部仓。
        self._engine_ownership_recent: Dict[str, float] = {}
        self._engine_ownership_grace_sec = max(0.0, float(
            config.get("execution", {}).get("engine_ownership_grace_sec", 600.0) or 0.0))
        self._min_hold_minutes = config.get("trading", {}).get("min_hold_minutes", 5)
        # R38: 杠杆设置缓存 — 同 symbol+pos_side 已设相同杠杆时跳过 REST
        self._leverage_cache: Dict[str, Tuple[int, float]] = {}  # {symbol_pos_side: (leverage, timestamp)}
        self._leverage_cache_ttl = float(config.get("execution", {}).get("leverage_cache_ttl_sec", 1800.0))  # #11: 300→1800，间隔>5min必miss
        # L1 (r133 §B2): 缺失时的同步设置限时 2s；REST 失败降级不阻塞；成交后异步 verify 限流
        self._leverage_set_timeout_sec = float(
            config.get("execution", {}).get("leverage_set_timeout_sec", 2.0))
        self._leverage_degraded: Dict[str, Dict[str, Any]] = {}
        self._leverage_verify_at: Dict[str, float] = {}
        self._leverage_verify_ttl = float(
            config.get("execution", {}).get("leverage_verify_ttl_sec", 300.0))
        # 框架外持仓白名单（手动开单显式归属）：对账发现手动开单时跳过误判/平仓
        self._manual_override_positions: Dict[str, Dict[str, Any]] = {}
        self._manual_override_file = manual_override_whitelist_path()
        self._load_manual_override_positions()
        # 防重复触发：已发出止损信号但尚未成交的symbol集合
        self._stop_pending: set = set()
        # 最大并发持仓数
        self._max_concurrent_positions = config.get("trading", {}).get("max_concurrent_positions", 12)
        self._max_concurrent_positions_base = self._max_concurrent_positions  # P7: 保存基础值用于动态调整

        self._profit_optimizer: Optional[ProfitOptimizer] = None
        # 成交质量追踪器（由scheduler注入，可选）
        self._fill_quality_tracker = None
        # 执行质量监控器（由scheduler注入，可选）
        self._execution_quality_monitor = None
        # 滑点优化器（由scheduler注入，可选）
        self._slippage_optimizer: Optional[SlippageOptimizer] = None
        # P1: 订单指纹混淆器（由scheduler注入，可选；防针对量化第二层防护）
        self._fingerprint_masker: Optional[OrderFingerprintMasker] = None
        # P21: 撤单频率保护 - 防止频繁撤单触发交易所API封禁
        self._cancel_window_seconds = config.get("execution", {}).get("cancel_window_seconds", 60)
        self._cancel_max_per_window = config.get("execution", {}).get("cancel_max_per_window", 10)
        self._cancel_timestamps: deque = deque(maxlen=100)  # 撤单时间戳滑动窗口
        self._cancel_blocked_until: float = 0.0  # 撤单被封锁截止时间
        self._cancel_block_cooldown = config.get("execution", {}).get("cancel_block_cooldown", 300)  # 封锁5分钟
        # 五层风控拦截器（由scheduler注入，用于L4单日开仓次数/连续亏损跟踪）
        self._risk_gate = None
        # P0-2: 资金池锁定（由scheduler注入，挂单锁定/成交转用/撤单解锁）
        self._capital_manager = None
        # 跟踪每个订单的锁定金额 {exchange_order_id: {"amount": float, "symbol": str}}
        self._order_locked_amounts: Dict[str, Dict[str, Any]] = {}
        # P2: 独立风控裁决器（由scheduler注入，下单前最终裁决 + traceID 全链路串联）
        self._risk_adjudicator = None
        # S3: 风控闸门超时保护 — 防止风控计算挂起阻塞订单执行
        self._risk_gate_timeout = config.get("execution", {}).get("risk_gate_timeout", 5.0)
        # R30: 账户权益缓存 — 避免高频下单时重复 REST 查询
        self._account_info_cache = None
        self._account_info_cache_ts = 0
        self._account_info_cache_ttl = config.get("execution", {}).get("account_info_cache_ttl", 5.0)
        # 卫生层-5: 缓存最大有效年龄（秒）；REST 失败时超过此年龄则 fail-closed
        self._account_info_cache_max_stale_sec = float(
            config.get("execution", {}).get("account_info_cache_max_stale_sec", 60.0)
        )
        # 交易所 API 调用超时 — 防止 REST 请求挂起阻塞执行循环
        self._exchange_api_timeout = config.get("execution", {}).get("exchange_api_timeout", 10.0)
        # S-await: 资金划转/账户查询超时保护 — 防止 _ensure_trading_balance 内
        # get_account_info/transfer_to_trading 同步 REST 调用挂起卡死下单 worker
        self._ensure_balance_timeout = config.get("execution", {}).get("ensure_balance_timeout", 8.0)

        # 告警管理器（由scheduler注入，用于框架外持仓兜底告警）
        self._alert_manager = None

        # 事件总线（由scheduler注入，P1 埋点用；None 时埋点静默跳过）
        self._event_bus = None

        # 条件单管理器（由scheduler注入，可选）
        self._conditional_manager = None

        # PositionManager（由scheduler注入，可选；对账用）
        self._position_manager = None

        # 统一自适应止损止盈引擎（由scheduler注入，可选；下单兜底重算时优先使用）
        self._adaptive_tp_sl_engine = None
        # S3: AdaptiveTpSlEngine 作为开仓 TP/SL 主计算路径的开关（默认关闭）
        self._adaptive_tp_sl_enabled = bool(
            config.get("adaptive_tp_sl", {}).get("enabled", False)
        )

        # 首次资金划转标记（确保下单前资金从资金账户划到交易账户）
        self._funds_transferred = False

        # 订单生命周期管理器
        self._lifecycle_manager = OrderLifecycleManager(config)
        self._lifecycle_manager.set_timeout_order_handler(
            self._confirm_lifecycle_timeout
        )

        # 订单持久化存储 + 下单闸门（重启挂单丢失修复，由 scheduler 注入）
        self._order_store: Optional[OrderStore] = None
        self._trading_gate: Optional[TradingGate] = None

        # r133 纸面镜像/干跑（默认 off；enabled 时 mirror=记录后照常下单，shadow=只记录不下单）
        self._shadow_mirror = load_shadow_mirror(config)

        # 策略状态清理回调：symbol -> list of callables
        # 当订单失败（如51169无持仓）时，通知策略清理内部状态
        self._position_cleanup_callbacks: list = []

        # 成交回执回调列表：订单完全成交时通知策略（ghost_close 专项 Phase 1 打通成交回执桥）
        self._fill_callbacks: list = []

        # 策略主动管理持仓 symbol 提供器（返回 set[str]，用于重启对账区分 orphan 与策略持仓）
        self._managed_position_symbols_provider = None

        # 方案A（fill 回执丢失根因修复）：活跃订单落盘 + 重启恢复 + 全量对账补回执。
        # persist_active_orders 配置开关：关闭即回退到纯内存态 + P22 兜底的现状。
        self._persist_active_orders = bool(
            config.get("execution", {}).get("persist_active_orders", False)
        )
        self._fill_receipt_recovered = 0   # 观测指标：全量对账补发的回执数

        # P0-9: 持仓查询短期缓存 — 同一执行路径内多次调用复用结果，避免重复 REST API
        self._positions_cache: Optional[List[Dict[str, Any]]] = None
        self._positions_cache_time: float = 0.0
        self._positions_cache_ttl: float = config.get("execution", {}).get("positions_cache_ttl", 5.0)  # L4: 与账户快照同频5秒
        self._last_fill_reconcile_ts = 0.0  # 全量对账低频节流时间戳
        self._fill_reconcile_interval = float(
            config.get("execution", {}).get("fill_reconcile_interval_sec", 30.0)
        )

        # 策略平仓盈亏回调列表：平仓 PnL 计算完成后通知策略（P1 日内亏损熔断等）
        self._strategy_pnl_callbacks: list = []

        # 同symbol连续失败退避：避免短期内反复尝试同一symbol造成API浪费
        # symbol -> {"fail_count": int, "last_fail_time": float, "blocked_until": float}
        self._symbol_fail_state: Dict[str, Dict[str, Any]] = {}
        self._max_fail_before_block = 3  # 连续失败3次后进入退避
        self._block_duration = 60  # 退避60秒
        self._fail_window = 300  # 失败计数窗口5分钟

        # P25: entry_price缓存，避免重复查询数据库中不存在的open记录
        # 格式: {symbol: {"entry_price": float, "cached_at": float, "source": str}}
        self._entry_price_cache: Dict[str, Dict[str, Any]] = {}
        self._entry_price_cache_ttl = 300  # 缓存5分钟，避免持仓期间反复查询
        self._entry_price_cache_ttl_degraded = 1800  # P26: 网络降级时延长到30分钟
        self._entry_price_cache_ttl_position = 3600  # P27: 从持仓获取的entry_price缓存1小时（avgPx不会变）
        self._entry_price_cache_file = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "data", "entry_price_cache.json"
        )
        # P26: 启动时加载持久化缓存
        self._load_entry_price_cache()

        # 方案A：启动时恢复落盘的活跃订单（fill 回执丢失根因修复）
        self._restore_active_orders()

        # P2: 动态波动过滤替代固定时段禁交易：24h振幅超阈禁开仓（避免高波动磨损）
        self._no_trade_volatility_threshold = config.get("execution", {}).get(
            "no_trade_volatility_threshold", 0.10)
        # #11: 信号陈旧重验（默认0.5%）——执行延迟致信号价漂移超此比例即拒，不追价
        self._stale_price_max_drift = float(
            config.get("execution", {}).get("stale_price_max_drift", 0.005))
        # 保留旧兼容字段，但默认不再启用
        self._no_trade_hours: set = set(
            config.get("execution", {}).get("no_trade_hours", [])
        )

        # 资金磨损分析器（由scheduler注入，可选）
        self._attrition_analyzer: Optional[CapitalAttritionAnalyzer] = None

        # 生产级执行引擎增强配置
        self._idempotency_prefix = config.get("execution", {}).get(
            "idempotency_prefix", "okxqt"
        )
        self._idempotency_enabled = config.get("execution", {}).get(
            "idempotency_enabled", True
        )
        self._order_intent_guard = OrderIntentGuard(getattr(sqlite_storage, "_db_path", None))

        # ── 指数退避重试 ──
        exec_cfg = config.get("execution", {})
        self._retry_base_delay = exec_cfg.get("retry_base_delay_sec", 1.0)
        self._retry_max_delay = exec_cfg.get("retry_max_delay_sec", 60.0)
        self._retry_jitter_pct = exec_cfg.get("retry_jitter_pct", 0.3)
        self._retry_multiplier = exec_cfg.get("retry_multiplier", 2.0)
        self._max_retry_attempts = exec_cfg.get("retry_attempts", 3)
        # 可重试错误码镜像；唯一判据在 `_idempotency.RETRYABLE_ERROR_CODES`（#420，分类不读本字典）
        self._retryable_error_codes: Dict[str, RetryableError] = dict(RETRYABLE_ERROR_CODES)
        # #420 取证面：币种级交易所价格带＋告警节流时间戳（只写不读，消费须另案另签）
        self._price_band_cache: Dict[str, Dict[str, Any]] = {}
        self._price_band_warned: Dict[str, float] = {}

        # ── 重试全局限频保护 ──
        self._retry_rate_window = exec_cfg.get("retry_rate_window_sec", 60.0)
        self._retry_rate_max = exec_cfg.get("retry_rate_max_per_window", 10)
        self._retry_rate_timestamps: list = []
        self._retry_rate_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()  # P2: protect start()/stop() against double-start

        # ── 熔断器（Circuit Breaker）──
        cb_cfg = exec_cfg.get("circuit_breaker", {})
        self._circuit_breaker_enabled = cb_cfg.get("enabled", True)
        self._cb_failure_threshold = cb_cfg.get("failure_threshold", 5)
        self._cb_window_sec = cb_cfg.get("window_sec", 300)
        self._cb_cooldown_sec = cb_cfg.get("cooldown_sec", 600)
        self._cb_failure_timestamps: list = []
        self._cb_trip_time: float = 0.0
        self._cb_lock = asyncio.Lock()

        # ── 部分成交处理 ──
        self._partial_fill_enabled = exec_cfg.get("partial_fill_enabled", True)
        self._partial_fill_action = PartialFillAction(
            exec_cfg.get("partial_fill_action", "cancel_remaining")
        )
        self._partial_fill_min_fill_ratio = exec_cfg.get("partial_fill_min_fill_ratio", 0.5)
        self._partial_fill_max_wait_sec = exec_cfg.get("partial_fill_max_wait_sec", 10.0)
        # 追踪部分成交订单: clOrdId -> {remaining_qty, filled_qty, action, start_time}
        self._partial_fill_tracker: Dict[str, Dict[str, Any]] = {}
        self._partial_fill_tracker_lock = threading.Lock()  # P3: 保护部分成交跟踪器跨 worker 并发访问
        # 部分成交跟踪记录的过期清理阈值（秒）：避免长期挂单/孤儿跟踪记录内存泄漏
        self._partial_fill_tracker_ttl = exec_cfg.get("partial_fill_tracker_ttl_sec", 300.0)
        # r219: 执行层成本门拒绝也进入只读影子样本（默认off，失败不影响执行）。
        self._shadow_admissions = None
        try:
            from execution.shadow_admission import load_shadow_admission
            self._shadow_admissions = load_shadow_admission(config)
        except Exception:
            self._shadow_admissions = None

        # ── 执行统计 ──
        self._execution_stats = {
            "total_orders": 0,
            "duplicate_prevented": 0,
            "retry_count": 0,
            "partial_fills": 0,
            "partial_fill_resolved": 0,
            "idempotency_hits": 0,
            # S5: 驱逐统计
            "eviction_attempts": 0,
            "eviction_success": 0,
            "eviction_failed": 0,
            "priority_override_count": 0,
        }
        self._stats_lock = threading.Lock()  # P3: 保护 _execution_stats 跨 worker 并发访问
        # 已发送的 clOrdId 缓存（用于幂等检测）: clOrdId -> (timestamp, exchange_order_id)
        self._sent_clordids: Dict[str, Tuple[float, str]] = {}
        self._sent_clordids_lock = threading.Lock()  # P3: 保护幂等键缓存跨 worker 并发访问
        self._clordid_cache_max = exec_cfg.get("clordid_cache_size", 1000)
        self._clordid_cache_ttl = exec_cfg.get("clordid_cache_ttl_sec", 3600)

    def engine_ownership_symbols(self, now: Optional[float] = None) -> Set[str]:
        """r199（#497）：实时引擎归属品种集（含默认 600s 宽限尾，r202 由 180s 延长）。

        仅凭 position_state.json 判断归属有两个缺口：
        1. PositionManager 每 60s 才落盘，新开引擎仓在 GlobalRisk/AccountManager 眼中
           会短暂“不存在”，被误判 foreign_position → 该减仓时不减、条件单心跳不补挂；
        2. OKX 条件单触发后的成交 clOrdId 为空，成交轮询晚于本地平账时也会被误归外部，
           导致引擎自己的亏损从风控权益里被扣掉。

        这里用 OrderExecutor 已知的实时证据补齐：非 reduce-only 的活跃引擎单（下单即
        归属）＋ TradeJournal 的引擎未平仓快照（成交即归属），并对刚消失的品种保留
        与外部成交轮询周期匹配的宽限尾。可疑时宁可算引擎（模块头“单向保守”）。
        """
        now = time.monotonic() if now is None else float(now)
        owned: Set[str] = set()
        for info in list(getattr(self, "_active_orders", {}).values()):
            if info.get("reduce_only"):
                continue
            symbol = str(info.get("symbol") or "")
            if symbol:
                owned.add(symbol)
        journal = getattr(self, "_trade_journal", None)
        open_positions = getattr(journal, "_open_positions", {}) if journal is not None else {}
        if isinstance(open_positions, dict):
            for symbol, snapshot in list(open_positions.items()):
                strategy = str(getattr(snapshot, "strategy_name", "") or "").strip().lower()
                if symbol and strategy not in NON_ENGINE_STRATEGIES:
                    owned.add(str(symbol))
        grace = max(0.0, float(getattr(self, "_engine_ownership_grace_sec", 600.0) or 0.0))
        if grace <= 0:
            return owned
        recent = getattr(self, "_engine_ownership_recent", None)
        if not isinstance(recent, dict):
            recent = {}
        for symbol in owned:
            recent[symbol] = now
        cutoff = now - grace
        for symbol, seen_at in list(recent.items()):
            if float(seen_at) < cutoff:
                recent.pop(symbol, None)
        self._engine_ownership_recent = recent
        return set(recent)


    async def start(self):
        # 幂等启动：避免重复调用创建多套后台任务
        async with self._lifecycle_lock:
            if self._tasks:
                return
            # P2-1: 多消费者并行执行 — 提升高并发场景吞吐量
            # R28: execution_workers 与 concurrent_strategies 对齐，避免执行层成为瓶颈
            num_workers = max(1, int(self.config.get("execution", {}).get("execution_workers", 8)))
            self._tasks = [
                *(asyncio.create_task(self._execution_loop(worker_id=i), name=f"exec_loop_{i}")
                  for i in range(num_workers)),
                asyncio.create_task(self._reconciliation_loop(), name="recon_loop"),
                asyncio.create_task(self._order_tracking_loop(), name="track_loop"),
                asyncio.create_task(self._dynamic_stop_loss_loop(), name="sl_loop"),
            ]
            await self._lifecycle_manager.start()
            # L1: 显式清单才预热杠杆缓存（默认空清单=不写交易所，装载暂停期零副作用）
            if self._prewarm_specs():
                self._spawn_background(self._prewarm_leverage(), name="leverage_prewarm")
            logger.info(f"OrderExecutor started with {num_workers} execution workers")

    async def stop(self):
        """取消并等待所有后台任务退出，防止任务泄漏与重复创建。"""
        tasks = self._tasks
        self._tasks = []
        for t in tasks:
            if t is not None and not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        # P1: 一并取消 TP/SL 与通用后台任务集合，防止 stop() 泄漏仍在运行的 fire-and-forget 任务
        for task_set in (self._tp_sl_background_tasks, self._background_tasks):
            pending = list(task_set)
            for t in pending:
                if t is not None and not t.done():
                    t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            task_set.clear()
        self.shutdown_critical_io()

    async def execute_order(self, order_data: Dict[str, Any]):
        """公开下单接口 - 供调度器/策略直接调用

        将订单数据封装并加入执行队列，由 _execution_loop 异步处理。
        返回 True 表示已加入队列，False 表示失败。
        """
        try:
            if self._order_queue is None:
                logger.error("OrderQueue not initialized, cannot execute order")
                return False

            # 下单闸门：同步未完成 / 巡检发现不一致 / API 硬锁时阻止新委托。
            # fail-closed：平仓/减仓/止损/止盈（reduce_only）放行，仅阻止新增敞口。
            if self._trading_gate is not None and self._trading_gate.is_blocked():
                is_close_signal = bool(order_data.get("reduce_only", False))
                if not is_close_signal:
                    sig = str(order_data.get("signal_type", "")).lower()
                    is_close_signal = any(
                        kw in sig for kw in
                        ("stop_loss", "stop", "take_profit", "close", "reduce",
                         "liquidation", "margin_call", "exit", "trailing", "tp")
                    )
                if not is_close_signal:
                    state = self._trading_gate.get_state()
                    logger.warning(
                        f"[order_persistence] order blocked by gate: "
                        f"{order_data.get('symbol')} {order_data.get('signal_type')} "
                        f"(reason={state.get('reason')})"
                    )
                    return False

            # r141（B3-P1）：出场订单统一过单一仲裁闸门（含 execute_order 外部调用方；
            # 安全出场旁路放行，仅保护性出场受 60s 冷却去重约束）
            try:
                is_close_order = bool(order_data.get("reduce_only", False))
                if not is_close_order:
                    sig = str(order_data.get("signal_type", "")).lower()
                    is_close_order = any(
                        kw in sig for kw in
                        ("stop_loss", "stop", "take_profit", "close", "reduce",
                         "liquidation", "margin_call", "exit", "trailing", "tp")
                    )
                if is_close_order and not self._exit_arbiter_pass(order_data):
                    return False
            except Exception as e:
                logger.debug(f"Exit arbiter gate skipped (fail-open): {e}")

            order_data["_latency_queued_at"] = time.monotonic()
            order_id = await self._order_queue.add_order(order_data)
            return bool(order_id)
        except Exception as e:
            logger.error(f"Failed to queue order: {e}")
            return False

    async def _execution_loop(self, worker_id: int = 0):
        """执行主循环 — P2-1: 支持多 worker 并行消费"""
        while True:
            try:
                if self._order_queue is None:
                    await asyncio.sleep(0.5)
                    continue

                order_data = await self._order_queue.get_next_order()
                if order_data:
                    logger.debug(f"[worker_{worker_id}] Processing order for {order_data.get('symbol')}")
                    await self._execute_order(order_data)
                    await asyncio.sleep(0.05)  # 处理完订单后短暂休息
                else:
                    await asyncio.sleep(0.2)   # 队列空闲时降低轮询频率，减少CPU占用
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Loop error in _execution_loop[worker_{worker_id}]: {e}")
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="system_error",
                            message=f"执行主循环异常（订单处理可能中断）: {e}",
                            severity="CRITICAL",
                            symbol="SYSTEM",
                            metadata={"loop": f"_execution_loop[{worker_id}]", "error": str(e)},
                        )
                    except Exception as e:
                        logger.error(f"Execution loop critical alert failed: {e}")
                await asyncio.sleep(5)

    async def _execute_order(self, order_data: Dict[str, Any]):
        upstream_trace = order_data.get("trace_id") or None
        # r146/L8：排队时刻在入队前打点，这里取出并清掉私有键（不得进入落盘 JSON）
        queue_t0 = order_data.pop("_latency_queued_at", None)
        order_data.pop("latency_breakdown", None)  # 重试复用同一 dict，清除上一跳残留
        tracer = LatencyTracer(t0=queue_t0)
        tracer.begin("queue_wait")
        async with EventContext(f"execute_order {order_data.get('symbol', '')}", event_id=upstream_trace) as evt:
            order_data["trace_id"] = evt.id
            await self._execute_order_impl(order_data, tracer=tracer)

    @staticmethod
    def _latency_mark(tracer, order_data: Dict[str, Any], stage: str) -> None:
        """开始新分段并把已完成分段快照写入 order_data（观测异常静默）。"""
        if tracer is None:
            return
        try:
            tracer.begin(stage)
            order_data["latency_breakdown"] = tracer.snapshot()
        except Exception:
            pass

    @staticmethod
    def _latency_finish(tracer, order_data: Dict[str, Any]) -> None:
        """关闭当前分段并冻结 total；重复调用幂等（观测异常静默）。"""
        if tracer is None:
            return
        try:
            tracer.finish()
            order_data["latency_breakdown"] = tracer.snapshot()
        except Exception:
            pass

    @staticmethod
    def _normalize_direction_and_side(order_data: Dict[str, Any], direction: str, is_close_signal: bool):
        """归一化下单方向，返回 (side, pos_side)。

        兼容 direction 为 long/short（持仓方向）或 buy/sell（下单方向）；平仓信号的
        direction 语义是「平仓 side 的归一化值」（与持仓方向相反），据此反推 pos_side。
        优先使用 order_data 显式传入的 pos_side。
        """
        explicit_pos_side = order_data.get("pos_side", "")
        if explicit_pos_side and explicit_pos_side in ("long", "short"):
            pos_side = explicit_pos_side
            side = ("sell" if pos_side == "long" else "buy") if is_close_signal else DirectionUnifier.to_side(pos_side)
        elif direction in ["long", "short"]:
            if is_close_signal:
                side = DirectionUnifier.to_side(direction)
                pos_side = DirectionUnifier.opposite(direction)
            else:
                side = DirectionUnifier.to_side(direction)
                pos_side = direction
        else:
            side = direction
            pos_side = DirectionUnifier.to_pos_side(direction)
        if is_close_signal:
            pos_side = "long" if side == "sell" else "short"
        return side, pos_side

    def _adjust_order_price(self, symbol: str, direction: str, signal_type: str,
                            order_type: str, price: float, current_price: float,
                            prefetched_ticker) -> Tuple[float, float]:
        """滑点优化 + 遗留滑点容差 + post_only maker 侧定价，返回 (price, slippage_offset_applied)。"""
        slippage_offset_applied = 0.0
        if self._slippage_optimizer and order_type == "limit":
            try:
                try:
                    if prefetched_ticker:
                        current_price_raw = float(prefetched_ticker.get("last", current_price) or current_price)
                        _bid = float(prefetched_ticker.get("bidPx", 0) or 0)
                        _ask = float(prefetched_ticker.get("askPx", 0) or 0)
                        _spread = (_ask - _bid) if (_bid > 0 and _ask > 0) else None
                        _vol_proxy = None
                        _h24 = float(prefetched_ticker.get("high24h", 0) or 0)
                        _l24 = float(prefetched_ticker.get("low24h", 0) or 0)
                        if _h24 > 0 and _l24 > 0 and current_price_raw > 0:
                            _vol_proxy = (_h24 - _l24) / current_price_raw / 17.0
                        self._slippage_optimizer.update_market_data(
                            symbol, current_price_raw, volatility=_vol_proxy, spread=_spread,
                        )
                except Exception as e:
                    logger.debug(f"Slippage optimizer market data update failed: {e}")

                regime = self._slippage_optimizer.get_market_regime(symbol)
                if regime:
                    urgency_map = {"calm": 0.2, "normal": 0.4, "active": 0.6, "volatile": 0.85, "extreme": 1.0}
                    urgency = urgency_map.get(regime.value if hasattr(regime, 'value') else str(regime), 0.5)
                else:
                    urgency = 0.5

                _dir_optim = str(direction).lower()
                side_for_optim = "sell" if _dir_optim in ("short", "sell") else "buy"
                opt_price, opt_info = self._slippage_optimizer.calculate_optimal_price(
                    symbol, side_for_optim, current_price, order_type,
                    strategy=self._slippage_optimizer._default_strategy,
                    urgency=urgency,
                )
                if opt_info.get("applied"):
                    slippage_offset_applied = opt_info.get("offset_ratio", 0.0)
                    logger.debug(
                        f"SlippageOptimizer: {symbol} {side_for_optim} "
                        f"offset={slippage_offset_applied:.4%} regime={opt_info.get('regime')} "
                        f"ref={current_price:.4f} -> opt={opt_price:.4f}"
                    )
                    price = opt_price
            except Exception as e:
                logger.debug(f"SlippageOptimizer skipped for {symbol}: {e}")

        if slippage_offset_applied <= 0:
            slippage = abs(current_price - price) / price if price > 0 else 0
            if slippage > self._slippage_tolerance:
                logger.warning(f"Slippage {slippage:.2%} exceeds tolerance {self._slippage_tolerance:.2%} for {symbol}")
                if "stop" not in signal_type.lower() and "loss" not in signal_type.lower():
                    logger.info(f"Updating order price from {price:.4f} to {current_price:.4f}")
                    price = current_price

        if order_type == "post_only":
            try:
                if prefetched_ticker:
                    bid = float(prefetched_ticker.get("bidPx", 0) or 0)
                    ask = float(prefetched_ticker.get("askPx", 0) or 0)
                    if bid > 0 and ask > 0:
                        d = str(direction).lower()
                        if d in ("long", "buy"):
                            price = bid
                        elif d in ("short", "sell"):
                            price = ask
                        logger.debug(f"post_only maker-side price: {symbol} {direction} -> {price}")
            except Exception as e:
                logger.debug(f"post_only price adjustment skipped for {symbol}: {e}")

        return price, slippage_offset_applied

    def _round_quantity_to_lot_checked(self, symbol: str, quantity: float, round_up: bool) -> float:
        """币数→张数→lot 取整（同步方法，供 to_thread 卸载，避免阻塞事件循环）。"""
        return self.okx_client.round_quantity_to_lot(
            symbol, self.okx_client.coin_to_contracts(symbol, quantity), round_up=round_up
        )

    async def _validate_quantity_and_notional(self, order_data: Dict[str, Any], symbol: str,
                                              price: float, quantity: float, strategy_name: str,
                                              signal_type: str, is_close_signal: bool) -> bool:
        """lot 取整 + 最低名义价值校验；返回 True 表示已拒绝（已调用 _reject_attempt）。"""
        original_qty = quantity
        contracts_check = await critical_to_thread(self, 
            self._round_quantity_to_lot_checked, symbol, quantity, is_close_signal
        )
        if contracts_check <= 0:
            logger.warning(f"Quantity {original_qty} too small for {symbol} lot size, skipping order")
            self._reject_attempt(order_data, "lot_size", "below_min_lot",
                                 f"quantity {original_qty} rounds to zero contracts",
                                 is_close=is_close_signal)
            return True

        if not is_close_signal:
            notional = quantity * price
            min_notional = await critical_to_thread(self, self._get_min_notional, symbol, price, strategy_name)
            if notional < min_notional:
                logger.warning(
                    f"Rejected micro-trade: {symbol} notional={notional:.2f} < min={min_notional:.2f} "
                    f"(strategy={strategy_name}, signal={signal_type})"
                )
                self._reject_attempt(order_data, "min_notional", "micro_trade",
                                     f"notional {notional:.2f} < min {min_notional:.2f}")
                return True
        return False

    def _check_duplicate_position(self, symbol: str, pos_side: str, strategy_name: str,
                                  exchange_positions) -> Tuple[bool, bool]:
        """检查是否已存在同向/反向持仓；返回 (duplicate, opposite_conflict)。

        交易所持仓查询失败（None）时降级到 SQLite open 记录。
        """
        if exchange_positions is None:
            logger.warning( f"Exchange position query failed for {symbol}, falling back to SQLite for duplicate check" )
            existing_open = self.sqlite_storage.get_all_open_records(symbol)
            duplicate = False
            opposite_conflict = False
            for rec in existing_open:
                rec_side = str(rec.get("side", "")).lower()
                rec_dir = DirectionUnifier.normalize(rec_side) if rec_side in ("long", "short", "buy", "sell") else ""
                if rec_dir and rec_dir == pos_side:
                    duplicate = True
                    break
                if rec_dir and rec_dir != pos_side and rec_dir in ("long", "short"):
                    opposite_conflict = True
            return duplicate, opposite_conflict

        duplicate = False
        opposite_conflict = False
        for p in exchange_positions:
            if p.get("instId", "") != symbol:
                continue
            pos_qty = abs(float(p.get("pos", 0) or 0))
            if pos_qty <= 0:
                continue
            exchange_pos_side = p.get("posSide", "").lower()
            if exchange_pos_side == pos_side:
                duplicate = True
                break
            elif exchange_pos_side in ("long", "short"):
                opposite_conflict = True
        return duplicate, opposite_conflict

    async def _check_no_trade_volatility(self, order_data: Dict[str, Any], symbol: str,
                                         strategy_name: str, signal_type: str,
                                         prefetched_ticker, order_id: str) -> bool:
        """开仓前 24h 波动率过滤；返回 True 表示已拒绝（已调用 reject + reject_order_async）。"""
        if self._no_trade_volatility_threshold <= 0:
            return False
        try:
            vol_ticker = prefetched_ticker
            if vol_ticker is None:
                vol_ticker = await self.okx_client.get_ticker_async(symbol)
            if vol_ticker:
                high_24h = float(vol_ticker.get("high24h", 0) or 0)
                low_24h = float(vol_ticker.get("low24h", 0) or 0)
                if low_24h > 0:
                    volatility = (high_24h - low_24h) / low_24h
                    if volatility > self._no_trade_volatility_threshold:
                        allowance = order_data.get("regime_trend_allowance")
                        if allowance:
                            # r113（运营者签字）：仅 policy 面（高风险 regime × 趋势类）盖戳的信号放行
                            logger.info(
                                f"Volatility gate waived: {symbol} 24h volatility {volatility:.1%} "
                                f"> threshold {self._no_trade_volatility_threshold:.0%}, "
                                f"{strategy_name} {signal_type} allowed by high-risk "
                                f"trend allowance (regime={allowance})"
                            )
                            return False
                        logger.info(
                            f"Order blocked: {symbol} 24h volatility {volatility:.1%} "
                            f"> threshold {self._no_trade_volatility_threshold:.0%}, "
                            f"skipping {strategy_name} {signal_type}"
                        )
                        self._reject_attempt(order_data, "volatility_24h", "volatility_block",
                                             f"24h volatility {volatility:.1%} > {self._no_trade_volatility_threshold:.0%}")
                        await self._reject_order_async(order_id, order_data, status="failed")
                        return True
        except Exception as e:
            logger.debug(f"Volatility check failed for {symbol}, allowing trade: {e}")
        return False

    @staticmethod
    def _count_active_positions(current_positions) -> int:
        """统计非零持仓数量（统一 pos/position 字段）。"""
        active_count = 0
        for p in current_positions:
            pos_qty = float(p.get("pos") or p.get("position") or 0)
            if abs(pos_qty) > 0:
                active_count += 1
        return active_count

    @staticmethod
    def _build_risk_signal(symbol: str, strategy_name: str, signal_type: str, direction: str,
                           price: float, quantity: float, leverage: int, trace_id: str) -> Dict[str, Any]:
        """构建传给 RiskGate/RiskAdjudicator 的只读风控信号。"""
        return {
            "symbol": symbol,
            "strategy_name": strategy_name,
            "signal_type": signal_type,
            "direction": direction,
            "price": price,
            "quantity": quantity,
            "leverage": leverage,
            "trace_id": trace_id,
        }

    async def _check_trade_cost(self, order_data: Dict[str, Any], symbol: str, side: str,
                                price: float, quantity: float, leverage: int, pos_side: str,
                                strategy_name: str, signal_type: str, direction: str,
                                is_close_signal: bool, order_id: str, is_maker: bool = False):
        """开仓前成本分析（杜绝磨损型交易）；返回 (rejected, cost_breakdown)。"""
        if is_close_signal or not getattr(self, '_trade_cost_analyzer', None):
            return False, None
        try:
            expected_profit_pct = self._derive_expected_profit_pct(order_data, price)
            expected_hold_hours = self._derive_expected_hold_hours(order_data)
            market_volatility = self._get_market_volatility(symbol)
            should_open, cost_reason, cost_breakdown = self._trade_cost_analyzer.should_open_position(
                symbol=symbol, side=side, price=price, quantity=quantity,
                leverage=leverage, pos_side=pos_side,
                expected_profit_pct=expected_profit_pct,
                expected_hold_hours=expected_hold_hours,
                market_volatility=market_volatility,
                is_maker=is_maker,
            )
            if not should_open:
                logger.warning(f"TradeCostAnalyzer BLOCKED {symbol}: {cost_reason}")
                try:
                    recorder = getattr(self, "_shadow_admissions", None)
                    if recorder is not None:
                        shadow_signal = dict(order_data or {})
                        shadow_signal.update({
                            "symbol": symbol, "strategy_name": strategy_name,
                            "direction": direction, "price": price, "quantity": quantity,
                            "leverage": leverage, "signal_type": signal_type,
                        })
                        recorder.record(shadow_signal, "trade_cost:" + str(self._classify_cost_reason(cost_reason)))
                except Exception:
                    pass
                self._publish_event(EventType.ORDER_REJECTED, {
                    "trace_id": order_data.get("trace_id", ""),
                    "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                    "symbol": symbol,
                    "strategy": strategy_name,
                    "signal_type": signal_type,
                    "direction": direction,
                    "layer": "trade_cost",
                    "reason_code": self._classify_cost_reason(cost_reason),
                    "reason": cost_reason,
                    "is_close": is_close_signal,
                })
                await self._reject_order_async(order_id, order_data, status="rejected_by_cost")
                return True, cost_breakdown
            logger.debug(
                f"TradeCostAnalyzer PASSED {symbol}: cost={cost_breakdown.total_cost_pct:.4%}, "
                f"breakeven={cost_breakdown.breakeven_price_long or cost_breakdown.breakeven_price_short:.4f}"
            )
            return False, cost_breakdown
        except Exception as e:
            logger.error(f"TradeCostAnalyzer error for {symbol}: {e}")
            self._publish_event(EventType.ORDER_REJECTED, {
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol,
                "strategy": strategy_name,
                "signal_type": signal_type,
                "direction": direction,
                "layer": "trade_cost",
                "reason_code": "cost_analyzer_error",
                "reason": f"TradeCostAnalyzer exception: {e}",
                "is_close": is_close_signal,
            })
            await self._reject_order_async(order_id, order_data, status="rejected_by_cost")
            return True, None

    async def _run_intelligent_agent_audit(self, order_data: Dict[str, Any], symbol: str,
                                           strategy_name: str, signal_type: str, direction: str,
                                           price: float, quantity: float, is_close_signal: bool,
                                           order_id: str) -> Tuple[bool, float]:
        """开仓前智能体多维度审核；返回 (rejected, quantity)，quantity 可能被 reduce 调低。"""
        if is_close_signal or not getattr(self, '_intelligent_agent', None):
            return False, quantity
        try:
            blocked, block_reason = self._intelligent_agent.is_signal_blocked(symbol, strategy_name)
            if blocked:
                logger.warning(f"IntelligentAgent FAST-BLOCK {symbol}: {block_reason}")
                self._publish_event(EventType.ORDER_REJECTED, {
                    "trace_id": order_data.get("trace_id", ""),
                    "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                    "symbol": symbol, "strategy": strategy_name, "signal_type": signal_type,
                    "direction": direction, "layer": "intelligent_agent_fast_path",
                    "reason_code": "agent_blacklist_or_pause", "reason": block_reason,
                    "is_close": is_close_signal,
                })
                await self._reject_order_async(order_id, order_data, status="rejected_by_agent")
                return True, quantity
        except Exception as e:
            logger.warning(f"Fast-path blacklist check failed, falling through to full audit: {e}")

        try:
            agent_task = asyncio.create_task(critical_to_thread(self, 
                self._intelligent_agent.audit_signal,
                symbol=symbol, strategy_name=strategy_name, signal_type=signal_type,
                direction=direction, price=price, quantity=quantity,
                confidence=order_data.get("confidence", 0.5),
                # r115: 透传 r112/r113 签字豁免戳，紧急 regime 下仅对趋势单解除 deep3 硬拒
                regime_trend_allowance=order_data.get("regime_trend_allowance", ""),
            ))
            try:
                agent_decision = await asyncio.wait_for(agent_task, timeout=2.0)
            except asyncio.TimeoutError:
                agent_task.cancel()
                raise
            if agent_decision.action == "reject":
                logger.warning(f"IntelligentAgent REJECTED {symbol}: {agent_decision.reason}")
                self._publish_event(EventType.ORDER_REJECTED, {
                    "trace_id": order_data.get("trace_id", ""),
                    "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                    "symbol": symbol, "strategy": strategy_name, "signal_type": signal_type,
                    "direction": direction, "layer": "intelligent_agent",
                    "reason_code": "agent_rejected", "reason": agent_decision.reason,
                    "is_close": is_close_signal,
                })
                await self._reject_order_async(order_id, order_data, status="rejected_by_agent")
                return True, quantity
            elif agent_decision.action == "reduce":
                new_qty = agent_decision.details.get("reduced_quantity", quantity * 0.5)
                logger.info(f"IntelligentAgent REDUCED {symbol}: {quantity:.4f} -> {new_qty:.4f} ({agent_decision.reason})")
                quantity = new_qty
            elif agent_decision.action == "delay":
                logger.info(f"IntelligentAgent DELAYED {symbol}: {agent_decision.reason}")
                await self._reject_order_async(order_id, order_data, status="delayed_by_agent")
                return True, quantity
        except asyncio.TimeoutError:
            logger.error(f"IntelligentAgent audit_signal TIMEOUT for {symbol} (>2s)")
            self._publish_event(EventType.ORDER_REJECTED, {
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol, "strategy": strategy_name, "signal_type": signal_type,
                "direction": direction, "layer": "intelligent_agent",
                "reason_code": "agent_timeout",
                "reason": "IntelligentAgent audit_signal exceeded 2s timeout",
                "is_close": is_close_signal,
            })
            await self._reject_order_async(order_id, order_data, status="rejected_by_agent")
            return True, quantity
        except Exception as e:
            logger.error(f"IntelligentAgent error for {symbol}: {e}")
            self._publish_event(EventType.ORDER_REJECTED, {
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol, "strategy": strategy_name, "signal_type": signal_type,
                "direction": direction, "layer": "intelligent_agent",
                "reason_code": "agent_error", "reason": f"IntelligentAgent exception: {e}",
                "is_close": is_close_signal,
            })
            await self._reject_order_async(order_id, order_data, status="rejected_by_agent")
            return True, quantity
        return False, quantity

    async def _run_trade_auditor(self, order_data: Dict[str, Any], symbol: str,
                                 strategy_name: str, signal_type: str, direction: str,
                                 price: float, quantity: float, leverage: int,
                                 is_close_signal: bool, order_id: str, cost_breakdown) -> Tuple[bool, float]:
        """开仓前交易审核（全链路成本/风险/信号质量）；返回 (rejected, quantity)。"""
        if is_close_signal or not getattr(self, '_trade_auditor', None):
            return False, quantity
        try:
            market_regime = None
            if getattr(self, '_intelligent_agent', None):
                try:
                    regime = self._intelligent_agent.get_market_regime(symbol)
                    market_regime = regime.value if hasattr(regime, 'value') else str(regime)
                except Exception as e:
                    logger.debug(f"Market regime query failed for {symbol}: {e}")

            audit_result, audit_reason, audit_details = self._trade_auditor.pre_open_audit(
                symbol=symbol, strategy_name=strategy_name, signal_type=signal_type,
                direction=direction, price=price, quantity=quantity, leverage=leverage,
                confidence=order_data.get("confidence", 0.5),
                cost_analysis=cost_breakdown, market_regime=market_regime,
            )

            if audit_result.value == "block":
                logger.warning(f"TradeAuditor BLOCKED {symbol} [{strategy_name}]: {audit_reason}")
                self._publish_event(EventType.ORDER_REJECTED, {
                    "trace_id": order_data.get("trace_id", ""),
                    "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                    "symbol": symbol, "strategy": strategy_name, "signal_type": signal_type,
                    "direction": direction, "layer": "trade_auditor",
                    "reason_code": "audit_blocked", "reason": audit_reason,
                    "is_close": is_close_signal,
                })
                await self._reject_order_async(order_id, order_data, status="rejected_by_auditor")
                return True, quantity
            elif audit_result.value == "reduce":
                new_qty = quantity * 0.5
                logger.info(f"TradeAuditor REDUCED {symbol}: {quantity:.4f} -> {new_qty:.4f} ({audit_reason})")
                quantity = new_qty
            elif audit_result.value == "warn":
                logger.warning(f"TradeAuditor WARN {symbol}: {audit_reason}")
        except Exception as e:
            logger.error(f"TradeAuditor error for {symbol}: {e}")
            self._publish_event(EventType.ORDER_REJECTED, {
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol, "strategy": strategy_name, "signal_type": signal_type,
                "direction": direction, "layer": "trade_auditor",
                "reason_code": "auditor_error", "reason": f"TradeAuditor exception: {e}",
                "is_close": is_close_signal,
            })
            await self._reject_order_async(order_id, order_data, status="rejected_by_auditor")
            return True, quantity
        return False, quantity

    async def _resolve_clordid(self, order_data: Dict[str, Any], strategy_name: str,
                              symbol: str, side: str, signal_type: str, quantity: float,
                              order_id: str) -> Tuple[bool, str]:
        """生成/复用 clOrdId 并做幂等去重；返回 (should_return, clordid)。"""
        clordid = order_data.get("clOrdId", "")
        if not clordid:
            _ik = build_intent_key(strategy_name, symbol, side, signal_type, f"{quantity:.4f}", time.time())
            if self._order_intent_guard.is_duplicate(_ik):
                logger.info(f"Duplicate order intent skipped: {_ik}")
                await self._reject_order_async(order_id, order_data, status="duplicate_intent")
                return True, ""
            self._order_intent_guard.mark(_ik)
            clordid = self._generate_idempotency_key(symbol, strategy_name, signal_type)
            order_data["clOrdId"] = clordid
            await critical_to_thread(self, self._persist_order_client_id, order_data)

        existing_ord_id = self._check_idempotency(clordid)
        if existing_ord_id:
            with self._stats_lock:
                self._execution_stats["duplicate_prevented"] += 1
            logger.info(f"Duplicate order prevented: {clordid} -> {existing_ord_id}")
            if order_id:
                await self._order_queue.update_order_status(order_id, "executed")
            await self._lifecycle_manager.update_status(order_id, OrderStatus.PENDING)
            return True, clordid
        return False, clordid

    def _apply_fingerprint_masking(self, symbol: str, side: str, order_type: str,
                                   price: float, quantity: float, is_close_signal: bool,
                                   context: Optional[Dict[str, Any]] = None) -> Tuple[float, float]:
        """订单指纹混淆（仅开仓，fail-open）；返回 (quantity, price)。"""
        if is_close_signal or self._fingerprint_masker is None or not self._fingerprint_masker.enabled:
            return quantity, price
        try:
            masked_orders = self._fingerprint_masker.mask_order(
                symbol=symbol, side=side, order_type=order_type, price=price, quantity=quantity,
                context=context,
            )
            if masked_orders:
                masked = masked_orders[0]
                original_qty, original_price = quantity, price
                quantity = masked.quantity
                price = masked.price
                logger.debug(
                    f"FingerprintMasker: {symbol} qty {original_qty:.6f}->{quantity:.6f}, "
                    f"price {original_price:.4f}->{price:.4f}"
                )
        except Exception as e:
            logger.debug(f"FingerprintMasker skipped for {symbol} (fail-open): {e}")
        return quantity, price

    async def _load_mask_context(self, symbol: str, order_type: str) -> Optional[Dict[str, Any]]:
        """r191：指纹混淆上下文——交易所精度（tickSz/lotSz/ctVal）与价格带（只读，fail-open）。"""
        ctx: Dict[str, Any] = {}
        try:
            info = await asyncio.wait_for(self.okx_client.get_instrument_info_async(symbol), timeout=1.0)
            if isinstance(info, dict) and info:
                ctx["instrument_info"] = info
        except Exception as e:
            logger.debug(f"mask context instrument skipped for {symbol}: {e}")
        if str(order_type or "").lower() in ("limit", "post_only", "ioc", "fok"):
            try:
                get_band = getattr(self.okx_client, "get_price_limit_async", None)
                band = await asyncio.wait_for(get_band(symbol), timeout=1.0) if callable(get_band) else None
                if isinstance(band, dict) and band:
                    ctx["price_band"] = band
            except Exception as e:
                logger.debug(f"mask context price band skipped for {symbol}: {e}")
        return ctx or None

    async def _refresh_pre_placement_price(self, order_data: Dict[str, Any], symbol: str,
                                           direction: str, pos_side_for_leverage: str,
                                           order_type: str, price: float) -> float:
        """下单前二次价格新鲜度校验（限价/post_only，fail-open）；返回最终价格。"""
        if order_type not in ("limit", "post_only"):
            return price
        try:
            fresh_ticker = await self.okx_client.get_ticker_async(symbol)
            if fresh_ticker:
                _rq = requote_post_only(price, direction,
                                        fresh_ticker.get("bidPx", 0), fresh_ticker.get("askPx", 0)) \
                    if order_type == "post_only" else None
                if _rq is not None:
                    logger.info(f"post_only crossed, requote: {symbol} {price:.4f} -> {_rq:.4f}")
                    price = order_data["price"] = _rq
                ts = fresh_ticker.get("ts")
                if ts:
                    # 台账#362/#392：同一条尺——跨源年龄一律走 clock_skew.ticker_freshness()，
                    # 3 s 阈值不动，补偿可疑时它自己退回裸比较并标 basis
                    fresh = clock_skew.ticker_freshness(ts, max_age_s=3.0)
                    age = fresh["age_s"]
                    if age is not None and age > 3.0:
                        logger.warning(
                            f"Pre-placement price stale for {symbol}: ticker age {age:.1f}s > 3s "
                            f"(raw_age={fresh['raw_age_s']:.1f}s clock_basis={fresh['basis']}), "
                            f"refreshing price and slippage optimizer"
                        )
                        fresh_price = float(fresh_ticker.get("last", 0) or 0)
                        if fresh_price > 0:
                            if self._slippage_optimizer and order_type == "limit":
                                try:
                                    self._slippage_optimizer.update_market_data(symbol, fresh_price)
                                    side_for_optim = "buy" if pos_side_for_leverage == "long" else "sell"
                                    opt_price, opt_info = self._slippage_optimizer.calculate_optimal_price(
                                        symbol, side_for_optim, fresh_price, order_type,
                                        strategy=self._slippage_optimizer._default_strategy,
                                        urgency=0.5,
                                    )
                                    if opt_info.get("applied"):
                                        price = opt_price
                                        order_data["price"] = price
                                        logger.debug(f"Pre-placement price refresh: {symbol} -> {price:.4f}")
                                except Exception:
                                    price = fresh_price
                                    order_data["price"] = price
                            else:
                                price = fresh_price
                                order_data["price"] = price
        except Exception as e:
            logger.debug(f"Pre-placement price refresh skipped for {symbol}: {e}")
        return price

    def _contracts_to_coins_checked(self, symbol: str, contracts: float) -> float:
        """合约张数→币数（同步方法，供 to_thread 卸载）。"""
        return self.okx_client.contracts_to_coins(symbol, contracts)

    async def _post_reduction_recheck(self, order_data: Dict[str, Any], symbol: str,
                                      price: float, quantity: float, strategy_name: str,
                                      order_id: str):
        """缩减后复检 lot/min_notional；返回新 quantity 或 None（已拒绝）。"""
        _reduced_contracts = await critical_to_thread(self, self._round_quantity_to_lot_checked, symbol, quantity, False)
        _min_notional = await critical_to_thread(self, self._get_min_notional, symbol, price, strategy_name)
        new_quantity = await critical_to_thread(self, self._contracts_to_coins_checked, symbol, _reduced_contracts) if _reduced_contracts > 0 else 0.0
        if _reduced_contracts <= 0 or new_quantity <= 0 or (new_quantity * price) < _min_notional:
            # r249：r487 抬回最小可成交量时必须按「lot取整后的实际下单量」判断名义；
            # ETH实盘 0.00384263币向下取整为0.03张=0.003币，4.69U<5U，旧判据用未取整量6.00U漏判后自拒。
            _reduced_contracts = await critical_to_thread(self, self._round_quantity_to_lot_checked, symbol, (_min_notional / price) if price > 0 else 0.0, True)
            new_quantity = await critical_to_thread(self, self._contracts_to_coins_checked, symbol, _reduced_contracts) if _reduced_contracts > 0 else 0.0
        if _reduced_contracts <= 0 or new_quantity <= 0 or (new_quantity * price) < _min_notional:
            logger.warning(
                f"Post-reduction recheck rejected {symbol}: qty={new_quantity:.6f} "
                f"contracts={_reduced_contracts} notional={new_quantity * price:.2f} "
                f"min_notional={_min_notional:.2f} (strategy={strategy_name})"
            )
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            await self._persist_order_rejected_async(order_data)
            await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
            return None
        order_data["quantity"] = new_quantity
        return new_quantity

    def _record_successful_submit(self, order_data: Dict[str, Any], symbol: str, direction: str,
                                  pos_side: str, side: str, order_type: str, signal_type: str,
                                  strategy_name: str, quantity: float, price: float, leverage: int,
                                  is_close_signal: bool, clordid: str, exchange_order_id: str,
                                  slippage_offset_applied: float):
        """下单成功后的记录/落盘：事件、幂等键、活跃订单、pending 落盘。"""
        logger.info(f"Order executed: {exchange_order_id}, {direction} {symbol} @ {price:.4f}")
        if order_type == "post_only" and not is_close_signal:
            self._note_exec_quality_attempt(exchange_order_id, strategy_name)
        self._reset_symbol_fail(symbol, strategy_name)
        if not is_close_signal:
            self._record_open_accepted(strategy_name)

        self._publish_event(EventType.ORDER_PLACED, {
            "symbol": symbol,
            "exchange_order_id": exchange_order_id,
            "direction": direction,
            "pos_side": pos_side,
            "side": side,
            "order_type": order_type,
            "signal_type": signal_type,
            "strategy_name": strategy_name,
            "quantity": quantity,
            "price": price,
            "leverage": leverage,
            "reduce_only": is_close_signal,
            "trace_id": order_data.get("trace_id", ""),
            "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
            "latency_breakdown": order_data.get("latency_breakdown") or None,  # r146/L8
        })

        if self._idempotency_enabled and clordid:
            self._record_idempotency_key(clordid, exchange_order_id)

        self._active_orders[exchange_order_id] = {
            **order_data,
            "status": "pending",
            "exchange_order_id": exchange_order_id,
            "filled_price": 0,
            "create_time": datetime.now(),
            "slippage_offset_applied": slippage_offset_applied,
            "clOrdId": clordid,
            "reduce_only": is_close_signal,
        }

        self._persist_active_order(exchange_order_id, self._active_orders[exchange_order_id])
        return self._enqueue_persist(
            order_data.get("trace_id", ""), self._persist_order_pending,
            order_data, exchange_order_id, quantity,
        )

    async def _record_post_submit_bookkeeping(self, symbol: str, strategy_name: str,
                                              quantity: float, price: float, leverage: int,
                                              order_id: str, exchange_order_id: str):
        """下单成功后的生命周期/资金锁定/风控记账 + 队列状态。"""
        await self._lifecycle_manager.set_exchange_order_id(order_id, exchange_order_id)
        await self._lifecycle_manager.update_status(order_id, OrderStatus.PENDING, OrderPhase.TRACKING)

        margin_used = quantity * price / leverage if leverage else quantity * price

        if self._account_manager:
            self._account_manager.notify_order_placed(strategy_name, margin_used)

        if self._capital_manager is not None and margin_used > 0:
            # P0-2 / 台账 #422: 订单此刻已在交易所挂着，账本必须记账；
            # 池侧锁定由 _capital_lock_api() 解析到真正的持有者（capital_pool）。
            self._record_order_lock(symbol, margin_used, exchange_order_id)

        if self._risk_gate is not None:
            try:
                self._risk_gate.record_trade()
            except Exception as _rg_err:
                logger.debug(f"RiskGate record_trade error: {_rg_err}")

        if order_id:
            await self._order_queue.update_order_status(order_id, "executed")

    async def _submit_order(self, symbol: str, side: str, order_type: str, quantity: float,
                            price: float, leverage: int, pos_side: str, is_close_signal: bool,
                            clordid: str):
        """提交订单到交易所（15s 超时）；返回 place_order 结果。"""
        return await asyncio.wait_for(
            critical_to_thread(self, 
                self.okx_client.place_order,
                symbol=symbol,
                side=side,
                order_type=order_type,
                quantity=quantity,
                price=price,
                leverage=leverage,
                pos_side=pos_side,
                reduce_only=is_close_signal,
                clOrdId=clordid if self._idempotency_enabled else "",
            ),
            timeout=15.0,
        )

    async def _submit_and_finalize(self, order_data: Dict[str, Any], ctx: Dict[str, Any],
                                   tracer=None):
        """提交订单并完成成功/失败/超时/异常的全部后续处理。"""
        symbol = ctx["symbol"]
        direction = ctx["direction"]
        price = ctx["price"]
        quantity = ctx["quantity"]
        leverage = ctx["leverage"]
        strategy_name = ctx["strategy_name"]
        signal_type = ctx["signal_type"]
        order_id = ctx["order_id"]
        is_close_signal = ctx["is_close_signal"]
        pos_side = ctx["pos_side"]
        side = ctx["side"]
        order_type = ctx["order_type"]
        prefetched_ticker = ctx["prefetched_ticker"]
        clordid = ctx["clordid"]
        slippage_offset_applied = ctx["slippage_offset_applied"]

        # r133 纸面镜像：mirror 记录后照常提交；shadow 只记录，不产生交易所委托
        _shadow = getattr(self, "_shadow_mirror", None)
        if _shadow is not None and _shadow.is_enabled():
            _shadow.record(order_data, ctx)
            if _shadow.is_shadow():
                # INIT 残留守卫：影子拒单必须走统一终态入口（落库＋队列/生命周期联动），
                # status=shadow_mode 即拒因，供 orders.db 与验收报告识别
                await self._reject_order_async(order_id, order_data, status="shadow_mode")
                logger.info(
                    f"[shadow] suppressed live order: {symbol} {direction} qty={quantity} "
                    f"px={price} type={order_type} trace={order_data.get('trace_id', '')}"
                )
                return

        # r169/R1-4：最后一刻复核归属。prelude 的 #124 复核到真实 place_order 之间
        # 还有 pretrade（实盘 6.1s）；豁免集合可能在这段窗口里重新收紧（08:44 AT 事故）。
        if await self._drop_risk_order_at_submit_exit(
                order_data, strategy_name, symbol, order_id, stage="last-moment submit"):
            return

        # r146/L8: submit 分段从真实提交前开始（shadow 抑制路径不会到此处）
        self._latency_mark(tracer, order_data, "submit")
        try:
            result = await self._submit_order(
                symbol, side, order_type, quantity, price, leverage, pos_side,
                is_close_signal, clordid
            )
            # 提交返回即冻结点位（成交回报/后置操作不计入报单延迟）
            self._latency_finish(tracer, order_data)

            is_failed = isinstance(result, dict) and result.get("_failed", False)
            exchange_order_id = result.get("ordId", "") if isinstance(result, dict) and not is_failed else ""

            if not is_failed and exchange_order_id:
                self._record_successful_submit(
                    order_data, symbol, direction, pos_side, side, order_type, signal_type,
                    strategy_name, quantity, price, leverage, is_close_signal, clordid,
                    exchange_order_id, slippage_offset_applied,
                )

                # Stage 4: PostTrade — 成交解析/回填/条件单/后置操作
                try:
                    await self._run_post_trade(order_data, ctx, result, exchange_order_id)
                except Exception as post_block_err:
                    logger.error(f"Post-execution block failed for {symbol}: {post_block_err}")
            else:
                if result is None:
                    await self._handle_quantity_below_lot(
                        order_data, symbol, direction, strategy_name, order_id
                    )
                    return

                error_code = ""
                error_msg = ""
                if isinstance(result, dict):
                    error_code = result.get("sCode", "") or result.get("code", "")
                    error_msg = result.get("sMsg", "")

                logger.error(f"Order execution failed: {direction} {symbol} (sCode={error_code}, msg={error_msg})")

                await self._circuit_breaker_record_failure(symbol, f"{error_code}: {error_msg}")

                if await self._handle_post_only_degradation(
                    order_data, symbol, side, order_type, error_code, price, order_id
                ):
                    return

                retryable = self._classify_error(error_code, error_msg)

                if is_close_signal:
                    if await self._handle_close_failure(
                        order_data, symbol, direction, pos_side, strategy_name,
                        error_code, error_msg, order_id
                    ):
                        return

                await self._handle_submit_failure(
                    order_data, symbol, strategy_name, error_code, error_msg, order_id, retryable
                )
                return

        except asyncio.TimeoutError:
            await self._handle_order_timeout(order_data, symbol, strategy_name, order_id, ctx=ctx)

        except Exception as e:
            await self._handle_execution_exception(order_data, symbol, strategy_name, order_id, e)

        finally:
            # 超时/异常兜底关闭 submit 段；成功路径已在提交返回时冻结，重复调用幂等
            self._latency_finish(tracer, order_data)

    async def _run_post_trade(self, order_data: Dict[str, Any], ctx: Dict[str, Any],
                              result, exchange_order_id: str) -> None:
        """Stage 4: PostTrade — 成交解析、持仓回填、条件单延迟、后置操作。"""
        symbol = ctx["symbol"]
        direction = ctx["direction"]
        price = ctx["price"]
        quantity = ctx["quantity"]
        leverage = ctx["leverage"]
        strategy_name = ctx["strategy_name"]
        signal_type = ctx["signal_type"]
        order_id = ctx["order_id"]
        is_close_signal = ctx["is_close_signal"]
        pos_side = ctx["pos_side"]
        order_type = ctx["order_type"]
        prefetched_ticker = ctx["prefetched_ticker"]

        await self._record_post_submit_bookkeeping(
            symbol, strategy_name, quantity, price, leverage, order_id, exchange_order_id
        )

        fill_px, fill_sz, order_state = await self._resolve_fill_info(
            order_data, result, order_type, symbol, exchange_order_id
        )

        is_limit_unfilled = await self._backfill_fill_from_positions(
            order_data, symbol, pos_side, order_type, fill_sz, fill_px, is_close_signal
        )
        if handle_canceled_unfilled(order_state, fill_sz, fill_px, is_close_signal,
                                    symbol, exchange_order_id):
            return

        defer_conditional = is_limit_unfilled
        if defer_conditional and str(order_state).lower() not in ("canceled", "cancelled"):
            self._defer_conditional(exchange_order_id, order_data, symbol, prefetched_ticker)

        await self._run_post_order_operations(
            order_data, exchange_order_id, is_close_signal, symbol, strategy_name,
            direction, order_type, signal_type, float(order_data.get("quantity") or quantity), price, leverage,
            fill_px, prefetched_ticker, defer_conditional,
        )

    async def _resolve_fill_info(self, order_data: Dict[str, Any], result, order_type: str,
                                 symbol: str, exchange_order_id: str) -> Tuple[float, float, str]:
        """从回报/订单详情解析成交价/量；返回 (fill_px, fill_sz, order_state)。"""
        fill_px = 0.0
        fill_sz = 0.0
        order_state = ""
        if isinstance(result, dict):
            try:
                fill_px = float(result.get("avgPx") or result.get("fillPx") or 0.0)
                fill_sz = float(result.get("fillSz") or result.get("accFillSz") or 0.0)
            except (TypeError, ValueError):
                fill_px = 0.0
                fill_sz = 0.0

        if order_type in ("limit", "post_only") and fill_px <= 0 and fill_sz <= 0:
            try:
                _poll_delays = (0.05, 0.1, 0.2)
                for _poll_i, _poll_delay in enumerate(_poll_delays):
                    await asyncio.sleep(_poll_delay)
                    order_details = await asyncio.wait_for(
                        critical_to_thread(self, self.okx_client.get_order_details, symbol, exchange_order_id),
                        timeout=self._exchange_api_timeout,
                    )
                    if order_details:
                        fill_px = float(order_details.get("avgPx") or order_details.get("fillPx") or 0.0)
                        fill_sz = float(order_details.get("fillSz") or order_details.get("accFillSz") or 0.0)
                        order_state = order_details.get("state", "")
                        if fill_px > 0 or fill_sz > 0:
                            logger.info(
                                f"Partial fill detected for {symbol}: "
                                f"fill_px={fill_px:.4f}, fill_sz={fill_sz}, state={order_state} "
                                f"(poll={_poll_i+1})"
                            )
                            break
                        elif order_state == "canceled":
                            logger.warning(f"Order {exchange_order_id} for {symbol} was canceled")
                            break
                        elif order_state in ("live", "partially_filled"):
                            continue
                        else:
                            break
            except Exception as query_err:
                logger.debug(f"Order details query failed for {symbol}: {query_err}")

        if fill_px > 0:
            order_data["entry_price"] = fill_px
        if fill_sz > 0:
            order_qty = float(order_data.get("quantity", 0) or 0)
            state_key = str(order_state).lower()
            actual_coins = await critical_to_thread(self, self._contracts_to_coins_checked, symbol, fill_sz)
            if state_key == "filled" and 0 < actual_coins < order_qty:
                # r173：终态 filled 但回报快照滞后（首轮不足）→ 先补查终态，仍不足保留下单量不缩单
                for _retry_delay in (0.1, 0.2):
                    await asyncio.sleep(_retry_delay)
                    try:
                        _details = await asyncio.wait_for(
                            critical_to_thread(self, 
                                self.okx_client.get_order_details, symbol, exchange_order_id),
                            timeout=self._exchange_api_timeout,
                        )
                    except Exception:
                        _details = None
                    if not _details:
                        continue
                    try:
                        _late_sz = float(
                            _details.get("fillSz") or _details.get("accFillSz") or 0.0)
                        _late_px = float(
                            _details.get("avgPx") or _details.get("fillPx") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if _late_sz > fill_sz:
                        fill_sz = _late_sz
                        if _late_px > 0:
                            fill_px = _late_px
                            order_data["entry_price"] = fill_px
                    order_state = _details.get("state") or order_state
                    actual_coins = await critical_to_thread(self, 
                        self._contracts_to_coins_checked, symbol, fill_sz)
                    if actual_coins >= order_qty:
                        break
                if actual_coins < order_qty:
                    logger.warning(
                        f"Terminal fill snapshot for {symbol} order {exchange_order_id} "
                        f"reports filled with {fill_sz} contracts (< requested "
                        f"{order_qty} coins); keeping requested quantity to avoid "
                        f"ledger undercount"
                    )
                state_key = str(order_state).lower()
            # r180：reduceOnly 平仓按张向上取整，实际成交币数可超过下单量，以交易所实际为准
            if (actual_coins > order_qty > 0
                    or (0 < actual_coins <= order_qty
                        and not (state_key == "filled" and actual_coins < order_qty))):
                order_data["quantity"] = actual_coins
        return fill_px, fill_sz, order_state

    async def _backfill_fill_from_positions(self, order_data: Dict[str, Any], symbol: str,
                                            pos_side: str, order_type: str, fill_sz: float,
                                            fill_px: float, is_close_signal: bool) -> bool:
        """限价单缺失成交信息时从持仓回填；返回 is_limit_unfilled。"""
        is_limit_unfilled = (
            order_type in ("limit", "post_only") and fill_sz <= 0 and fill_px <= 0
        )
        if not is_close_signal and (fill_sz <= 0 or fill_px <= 0) and not is_limit_unfilled:
            try:
                positions = await critical_to_thread(self, self._get_positions_checked)
                if positions is None:
                    logger.warning( f"Position backfill unavailable for {symbol}; keeping order fill values" )
                    positions = []
                for p in positions:
                    if p.get("instId") != symbol:
                        continue
                    p_side = p.get("posSide", "")
                    if pos_side and p_side and p_side != pos_side:
                        continue
                    pos_qty = float(p.get("pos", 0) or 0)
                    if abs(pos_qty) <= 0:
                        continue
                    order_qty = float(order_data.get("quantity", 0) or 0)
                    if fill_sz <= 0:
                        backfill_coins = await critical_to_thread(self, 
                            self._contracts_to_coins_checked, symbol, abs(pos_qty)
                        )
                        if 0 < backfill_coins <= order_qty:
                            order_data["quantity"] = backfill_coins
                    if fill_px <= 0:
                        avg_px = float(p.get("avgPx", 0) or 0)
                        if avg_px > 0:
                            order_data["entry_price"] = avg_px
                    break
            except Exception as e:
                logger.warning(f"Position-based fill backfill failed for {symbol}: {e}")
        elif is_limit_unfilled:
            logger.debug(
                f"Skipping fill backfill for unfilled limit order {symbol} "
                f"(order_type={order_type}, fill_sz={fill_sz}, fill_px={fill_px})"
            )
        return is_limit_unfilled

    async def _run_post_order_operations(self, order_data: Dict[str, Any], exchange_order_id: str,
                                         is_close_signal: bool, symbol: str, strategy_name: str,
                                         direction: str, order_type: str, signal_type: str,
                                         quantity: float, price: float, leverage: int,
                                         fill_px: float, prefetched_ticker, defer_conditional: bool):
        """后置操作（条件单+落盘）5s 超时保护；订单已成交，超时/异常只记录不回滚。"""
        try:
            await asyncio.wait_for(
                self._post_order_operations(
                    order_data=order_data,
                    exchange_order_id=exchange_order_id,
                    is_close_signal=is_close_signal,
                    symbol=symbol,
                    strategy_name=strategy_name,
                    direction=direction,
                    order_type=order_type,
                    signal_type=signal_type,
                    quantity=quantity,
                    price=price,
                    leverage=leverage,
                    fill_px=fill_px,
                    prefetched_ticker=prefetched_ticker,
                    defer_conditional=defer_conditional,
                ),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            logger.error(
                f"Post-order operations TIMEOUT for {symbol} (order {exchange_order_id} already placed). "
                f"Conditional orders may not be placed. Manual intervention may be required."
            )
            self._publish_event(EventType.ORDER_PLACED, {
                "symbol": symbol,
                "exchange_order_id": exchange_order_id,
                "warning": "post_order_timeout",
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "latency_breakdown": order_data.get("latency_breakdown") or None,  # r146/L8
            })
        except Exception as post_ord_err:
            logger.error(f"Post-order update failed (order already placed): {post_ord_err}")

    async def _handle_close_failure(self, order_data: Dict[str, Any], symbol: str, direction: str,
                                    pos_side: str, strategy_name: str, error_code: str,
                                    error_msg: str, order_id: str) -> bool:
        """平仓失败时清理孤儿持仓；返回 True 表示已处理（调用方应 return）。"""
        if error_code == "51169":
            logger.warning(
                f"Close signal 51169 for {symbol} pos_side={pos_side}: exchange has no position, cleaning up strategy state"
            )
            await self._cleanup_orphaned_position(symbol, strategy_name)
            self._stop_pending.discard(f"{symbol}:long")
            self._stop_pending.discard(f"{symbol}:short")
            await self._lifecycle_manager.record_error(order_id, error_code, error_msg)
            await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            await self._persist_order_rejected_async(order_data)
            return True

        has_position = await self._verify_position_exists(symbol, direction, pos_side)
        if not has_position:
            logger.warning(
                f"No position found for {symbol} pos_side={pos_side} dir={direction}, cleaning up strategy state"
            )
            await self._cleanup_orphaned_position(symbol, strategy_name)
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            await self._persist_order_rejected_async(order_data)
            return True
        return False

    async def _handle_post_only_degradation(self, order_data: Dict[str, Any], symbol: str,
                                            side: str, order_type: str, error_code: str,
                                            price: float, order_id: str) -> bool:
        """post_only 被拒时按 maker 纪律放弃或降级 limit 重试；返回 True 已处理。"""
        if order_type != "post_only" or error_code not in ("51008", "51279", "51121"):
            return False
        if not order_data.get("reduce_only", False):
            self._note_exec_quality_reject(order_data.get("strategy_name", ""), f"post_only_reject_{error_code}")
        if order_data.get("_maker_only"):
            logger.info(
                f"MakerOnly: {symbol} {side} post_only 被拒(error={error_code})，"
                f"按强制 maker 纪律放弃本次入场（不追单），等待下一信号周期"
            )
            if order_id:
                try:
                    await self._order_queue.update_order_status(order_id, "failed")
                except Exception:
                    pass
            await self._persist_order_rejected_async(order_data)
            return True
        logger.info(
            f"Post-only rejected for {symbol} (error={error_code}), "
            f"falling back to limit order with adjusted price"
        )
        adjusted_price = price
        if side == "buy":
            adjusted_price = round(price * 1.001, get_price_precision(symbol))
        elif side == "sell":
            adjusted_price = round(price * 0.999, get_price_precision(symbol))

        order_data["order_type"] = "limit"
        order_data["price"] = adjusted_price
        logger.info(f"Retrying {symbol} as limit order: {price:.4f} -> {adjusted_price:.4f}")
        await self._execute_order(order_data)
        return True

    async def _handle_submit_failure(self, order_data: Dict[str, Any], symbol: str,
                                    strategy_name: str, error_code: str, error_msg: str,
                                    order_id: str, retryable: bool):
        """下单失败后的不可重试/可重试退避/默认退避处理；总是已处理（调用方应 return）。"""
        # #420：确定性业务拒绝（同参数重投必再拒）不再原地烧配额。判据是
        # `_idempotency.DETERMINISTIC_REJECT_CODES` 这一把尺，本函数不得再内联第二张表。
        if error_code in DETERMINISTIC_REJECT_CODES:
            # 51006 的 sMsg 自带交易所价格带 ⇒ 顺手取证（不改价、不消费）
            self._note_price_band(symbol, error_code, error_msg)
            logger.warning(f"Non-retryable error {error_code} for {symbol}, skipping retry")
            self._record_symbol_fail(symbol, f"error_{error_code}", strategy_name)
            await self._lifecycle_manager.record_error(order_id, error_code, error_msg)
            await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            await self._persist_order_rejected_async(order_data)
            return

        if retryable:
            with self._stats_lock:
                self._execution_stats["retry_count"] += 1
            self._record_symbol_fail(symbol, f"retryable_{error_code}", strategy_name)
            await self._lifecycle_manager.record_error(order_id, error_code, error_msg)
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            attempt = await self._order_queue.get_order_attempts(order_id)
            await self._retry_order(order_data, attempt + 1, retryable)
            return

        self._record_symbol_fail(symbol, f"error_{error_code}", strategy_name)
        await self._lifecycle_manager.record_error(order_id, error_code, error_msg)
        if order_id:
            await self._order_queue.update_order_status(order_id, "failed")
        attempt = await self._order_queue.get_order_attempts(order_id)
        await self._retry_order(order_data, attempt + 1)

    async def _handle_order_timeout(self, order_data: Dict[str, Any], symbol: str,
                                    strategy_name: str, order_id: str,
                                    ctx: Optional[Dict[str, Any]] = None):
        """place_order 超时：查交易所确认是否已成交（防重复下单）；已成交走成功终态回填，否则重试。"""
        logger.error(f"Order execution timeout for {symbol} (>15s)")
        self._record_symbol_fail(symbol, "timeout", strategy_name)
        await self._circuit_breaker_record_failure(symbol, "order_execution_timeout")
        timeout_filled = False
        detail = None
        try:
            clordid = order_data.get("clOrdId", "") or (ctx or {}).get("clordid", "")
            if clordid and self._idempotency_enabled:
                state = ""
                for _attempt in range(2):
                    if _attempt:
                        await asyncio.sleep(1.0)
                    try:
                        detail = await critical_to_thread(self, self.okx_client.get_order, symbol, "", clordid)
                    except Exception as query_err:
                        logger.debug(f"Timeout order status query failed for {symbol}: {query_err}")
                        continue
                    state = str((detail or {}).get("state", "")).lower()
                    if state:
                        break
                if state and state != "canceled":
                    timeout_filled = True
                    logger.warning(
                        f"Timeout order {symbol} clOrdId={clordid} exchange state={state}, "
                        f"skipping retry to prevent duplicate"
                    )
            if not timeout_filled:
                exchange_positions = await critical_to_thread(self, self._get_positions_checked)
                if exchange_positions is not None:
                    for p in exchange_positions:
                        if p.get("instId", "") != symbol:
                            continue
                        pos_qty = abs(float(p.get("pos", 0) or 0))
                        if pos_qty > 0:
                            logger.warning(
                                f"Timeout order {symbol} position exists (qty={pos_qty}), "
                                f"uncertain if from this order. Skipping retry to prevent duplicate."
                            )
                            timeout_filled = True
                            break
        except Exception as query_err:
            logger.debug(f"Timeout order status query failed for {symbol}: {query_err}")
        if timeout_filled:
            await self._finalize_timeout_filled(
                order_data, symbol, strategy_name, order_id, ctx, detail)
            return
        await self._lifecycle_manager.record_error(order_id, "TIMEOUT", "API call exceeded 15s limit")
        await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
        if order_id:
            await self._order_queue.update_order_status(order_id, "failed")
        attempt = await self._order_queue.get_order_attempts(order_id)
        await self._retry_order(order_data, attempt + 1)

    async def _finalize_timeout_filled(self, order_data: Dict[str, Any], symbol: str,
                                       strategy_name: str, order_id: str,
                                       ctx: Optional[Dict[str, Any]], detail) -> None:
        """r180：超时但交易所已受理/成交 → 走成功路径补登记 pending＋终态回填＋后置记账。"""
        await self._lifecycle_manager.record_error(
            order_id, "TIMEOUT_BUT_FILLED", "Order timed out but appears to have filled")
        oid = str(detail.get("ordId", "") or "") if isinstance(detail, dict) else ""
        if ctx is None or not oid:
            logger.warning(
                f"Timeout order {symbol} confirmed on exchange but missing ordId/ctx "
                f"(ordId={oid or 'none'}); legacy PENDING without finalize"
            )
            await self._lifecycle_manager.update_status(order_id, OrderStatus.PENDING)
            if order_id:
                await self._order_queue.update_order_status(order_id, "executed")
            return
        clordid = str(ctx.get("clordid") or order_data.get("clOrdId", "") or "")
        if clordid:
            order_data.setdefault("clOrdId", clordid)
        self._record_successful_submit(
            order_data, symbol, ctx["direction"], ctx["pos_side"], ctx["side"], ctx["order_type"],
            ctx["signal_type"], strategy_name, float(order_data.get("quantity") or ctx["quantity"]),
            ctx["price"], ctx["leverage"], ctx["is_close_signal"], clordid, oid,
            ctx.get("slippage_offset_applied", 0.0),
        )
        logger.warning(
            f"r180: timeout order {symbol} finalized via success path "
            f"(ordId={oid}, state={detail.get('state', '')})"
        )
        try:
            await self._run_post_trade(order_data, ctx, detail, oid)
        except Exception as post_block_err:
            logger.error(f"Post-execution block failed for {symbol}: {post_block_err}")

    async def _handle_quantity_below_lot(self, order_data: Dict[str, Any], symbol: str,
                                        direction: str, strategy_name: str, order_id: str):
        """place_order 返回 None（数量低于最小手数）：不可重试，直接标记失败。"""
        logger.warning(
            f"Order rejected: {direction} {symbol} quantity below minimum lot size, "
            f"skipping retry (insufficient position sizing)"
        )
        self._record_symbol_fail(symbol, "quantity_below_lot", strategy_name)
        await self._lifecycle_manager.record_error(
            order_id, "QUANTITY_BELOW_LOT", "quantity below minimum lot size"
        )
        await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
        if order_id:
            await self._order_queue.update_order_status(order_id, "failed")
        await self._persist_order_rejected_async(order_data)

    async def _handle_execution_exception(self, order_data: Dict[str, Any], symbol: str,
                                          strategy_name: str, order_id: str, e: Exception):
        """下单执行异常兜底：熔断计数 + 失败落盘 + 按错误类型重试。"""
        logger.error(f"Error executing order: {e}")
        self._record_symbol_fail(symbol, "exception", strategy_name)
        await self._circuit_breaker_record_failure(symbol, f"exception: {e}")
        await self._lifecycle_manager.record_error(order_id, "EXCEPTION", str(e))
        await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
        if order_id:
            await self._order_queue.update_order_status(order_id, "failed")
        attempt = await self._order_queue.get_order_attempts(order_id)
        err_type = self._classify_error("", str(e))
        await self._retry_order(order_data, attempt + 1, err_type)

    async def _run_risk_gate(self, order_data: Dict[str, Any], symbol: str,
                             strategy_name: str, signal_type: str, direction: str,
                             price: float, quantity: float, leverage: int,
                             is_close_signal: bool, order_id: str) -> bool:
        """风控前置串行闸门；返回 True 表示已拒绝（调用方应 return）。

        close 信号在超时/异常/误拒时 fail-open（不阻塞止损），开仓信号 fail-closed。
        """
        if self._risk_adjudicator is None and self._risk_gate is None:
            return False
        risk_signal = self._build_risk_signal(
            symbol, strategy_name, signal_type, direction, price, quantity, leverage,
            order_data.get("trace_id", ""),
        )
        if self._risk_adjudicator is not None:
            risk_task = asyncio.create_task(critical_to_thread(self, 
                self._risk_adjudicator.adjudicate, risk_signal, is_close=is_close_signal
            ))
        else:
            risk_task = asyncio.create_task(critical_to_thread(self, 
                self._risk_gate.validate, risk_signal, is_close=is_close_signal
            ))
        try:
            risk_result = await asyncio.wait_for(risk_task, timeout=self._risk_gate_timeout)
        except asyncio.TimeoutError:
            risk_task.cancel()
            logger.error(
                f"RiskGate validation TIMEOUT after {self._risk_gate_timeout}s for {symbol} "
                f"{signal_type} from {strategy_name}"
            )
            self._publish_event(EventType.RISK_ALERT, {
                "alert_type": "risk_gate_timeout",
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol,
                "strategy": strategy_name,
                "timeout_seconds": self._risk_gate_timeout,
                "signal_type": signal_type,
                "severity": "high",
            })
            if is_close_signal:
                logger.critical(
                    f"RiskGate TIMEOUT for CLOSE signal {symbol} {signal_type} — "
                    f"fail-open to allow position exit (loss > risk gate stall)"
                )
                return False
            await self._reject_order_async(order_id, order_data, status="rejected_by_risk_gate")
            return True
        except Exception as e:
            risk_task.cancel()
            logger.error(f"RiskGate validate error in _execute_order: {e}")
            self._publish_event(EventType.RISK_ALERT, {
                "alert_type": "risk_gate_exception",
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol,
                "strategy": strategy_name,
                "error": str(e),
                "error_type": type(e).__name__,
                "signal_type": signal_type,
                "severity": "high",
            })
            if is_close_signal:
                logger.critical(
                    f"RiskGate EXCEPTION for CLOSE signal {symbol} {signal_type} "
                    f"({type(e).__name__}: {e}) — fail-open to allow position exit"
                )
                return False
            await self._reject_order_async(order_id, order_data, status="rejected_by_risk_gate")
            return True

        if not risk_result.passed:
            blocked_layer = risk_result.blocked_layer
            blocked_layer_val = blocked_layer.value if blocked_layer else "unknown"
            logger.warning(
                f"⛔ OrderExecutor risk gate BLOCKED | "
                f"layer={blocked_layer_val} | "
                f"strategy={strategy_name} | symbol={symbol} | "
                f"signal_type={signal_type} | is_close={is_close_signal} | "
                f"reason={risk_result.summary}"
            )
            if is_close_signal:
                logger.critical(
                    f"RiskGate BLOCKED CLOSE signal {symbol} {signal_type} "
                    f"(layer={blocked_layer_val}) — fail-open to allow position exit"
                )
                self._publish_event(EventType.RISK_ALERT, {
                    "alert_type": "risk_gate_close_fail_open",
                    "trace_id": order_data.get("trace_id", ""),
                    "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                    "symbol": symbol,
                    "strategy": strategy_name,
                    "signal_type": signal_type,
                    "blocked_layer": blocked_layer_val,
                    "reason": risk_result.summary,
                    "severity": "high",
                })
                return False
            self._publish_event(EventType.ORDER_REJECTED, {
                "trace_id": order_data.get("trace_id", ""),
                "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
                "symbol": symbol,
                "strategy": strategy_name,
                "signal_type": signal_type,
                "direction": direction,
                "layer": "risk_gate",
                "reason_code": blocked_layer_val,
                "reason": risk_result.summary,
                "is_close": is_close_signal,
            })
            await self._reject_order_async(order_id, order_data, status="rejected_by_risk_gate")
            return True
        return False

    async def _enforce_concurrent_limit(self, order_data: Dict[str, Any], current_positions,
                                        symbol: str, strategy_name: str, signal_type: str,
                                        order_id: str) -> bool:
        """开仓前最大并发持仓数检查 + 优先级驱逐；返回 True 表示已拒绝。"""
        if current_positions is None:
            logger.error(f"Open order rejected: exchange position state unavailable for {symbol}")
            await self._reject_order_async(order_id, order_data, status="failed")
            return True

        active_count = self._count_active_positions(current_positions)
        # r187 A：在途开仓意图计入有效并发（排除本单自身意图，避免自计；在途占额时不驱逐既有持仓）
        _registry = get_open_intent_registry()
        _intent_id = str(order_data.get("open_intent_id") or order_data.get("trace_id") or "")
        _own_inflight = 1 if _registry.is_active(_intent_id) else 0
        if is_independent_lane_strategy(getattr(self, "config", None), strategy_name):
            # r186：独立高杠杆短线通道按自有并发上限裁决（按 _position_strategy_map 归属计数），
            # 不占用既有策略的全局并发名额，也不驱逐既有持仓
            lane_max = lane_max_positions(self.config, strategy_name)
            lane_active = sum(
                1 for p in current_positions
                if abs(safe_float(p.get("pos", p.get("position")) or 0, 0.0)) > 0
                and self._position_strategy_map.get(p.get("instId", "")) == strategy_name
            )
            lane_inflight = max(0, _registry.in_flight_count(strategy_name) - _own_inflight)
            if lane_active + lane_inflight < lane_max:
                return False
            logger.warning(
                f"Independent lane concurrent limit reached ({lane_active + lane_inflight}/{lane_max}, "
                f"inflight={lane_inflight}), rejecting {symbol} {signal_type} from {strategy_name}"
            )
            await self._reject_order_async(order_id, order_data)
            return True
        dynamic_max = await critical_to_thread(self, self._get_dynamic_max_positions, current_positions)
        _other_inflight = max(0, _registry.global_in_flight_count(getattr(self, "config", None)) - _own_inflight)
        if active_count + _other_inflight < dynamic_max:
            return False
        if _other_inflight > 0:
            logger.warning(
                f"Max concurrent positions reserved by in-flight open intents "
                f"({active_count}+{_other_inflight}/{dynamic_max}), rejecting {symbol} {signal_type} from {strategy_name}"
            )
            await self._reject_order_async(order_id, order_data)
            return True

        raw_priority = order_data.get("priority")
        raw_confidence = order_data.get("confidence")
        try:
            signal_priority = int(raw_priority) if raw_priority is not None else 2
        except (TypeError, ValueError):
            signal_priority = 2
        try:
            signal_confidence = float(raw_confidence) if raw_confidence is not None else 0.5
        except (TypeError, ValueError):
            signal_confidence = 0.5

        if signal_priority <= 1 and signal_confidence >= 0.70:
            with self._stats_lock:
                self._execution_stats["priority_override_count"] += 1
            logger.info(
                f"Priority override: allowing {symbol} {signal_type} despite "
                f"full positions ({active_count}/{dynamic_max}), "
                f"priority={signal_priority}, confidence={signal_confidence:.2f}"
            )
            return False
        elif signal_confidence >= 0.50:
            with self._stats_lock:
                self._execution_stats["eviction_attempts"] += 1
            evicted = await self._try_evict_low_quality_position(
                current_positions, symbol, strategy_name, signal_confidence
            )
            if evicted:
                with self._stats_lock:
                    self._execution_stats["eviction_success"] += 1
                logger.info(
                    f"P4-2: Position evicted to make room for {symbol} "
                    f"({active_count}/{dynamic_max}), confidence={signal_confidence:.2f}"
                )
                return False
            force_evicted = await self._try_force_evict(current_positions, symbol, strategy_name)
            if force_evicted:
                with self._stats_lock:
                    self._execution_stats["eviction_success"] += 1
                logger.info( f"P4-2: Force evicted to make room for {symbol} " f"({active_count}/{dynamic_max})"
                )
                return False
            with self._stats_lock:
                self._execution_stats["eviction_failed"] += 1
            logger.warning(
                f"Max concurrent positions reached ({active_count}/{dynamic_max}), "
                f"rejecting {symbol} {signal_type} from {strategy_name}"
            )
            await self._reject_order_async(order_id, order_data)
            return True
        else:
            with self._stats_lock:
                self._execution_stats["eviction_failed"] += 1
            logger.warning(
                f"Max concurrent positions reached ({active_count}/{dynamic_max}), "
                f"rejecting {symbol} {signal_type} from {strategy_name}"
            )
            await self._reject_order_async(order_id, order_data)
            return True

    async def _precheck_margin_and_positions(self, order_data: Dict[str, Any], symbol: str,
                                             quantity: float, price: float, leverage: int,
                                             strategy_name: str, order_id: str):
        """开仓前保证金 + 持仓并行预检；返回 (rejected, exchange_positions)。"""
        margin_ok, exchange_positions = await asyncio.gather(
            critical_to_thread(self, self._check_margin_sufficient, symbol, quantity, price, leverage),
            critical_to_thread(self, self._get_positions_checked),
            return_exceptions=True,
        )
        if isinstance(margin_ok, Exception):
            logger.error(f"Margin check exception for {symbol}: {margin_ok}")
            margin_ok = False
        if isinstance(exchange_positions, Exception):
            logger.error(f"Position query exception for {symbol}: {exchange_positions}")
            exchange_positions = None

        if not margin_ok:
            logger.warning(f"Insufficient margin for {symbol} open order, skipping (pre-check)")
            self._reject_attempt(order_data, "margin_pre_check",
                                 "insufficient_margin", "margin pre-check failed")
            self._record_symbol_fail(symbol, "margin_pre_check_failed", strategy_name)
            await self._reject_order_async(order_id, order_data)
            return True, None
        return False, exchange_positions

    async def _resolve_direction_and_leverage(self, order_data: Dict[str, Any], symbol: str,
                                              direction: str, leverage: int, order_id: str,
                                              is_close_signal: bool):
        """解析 direction='close' 并设置杠杆；返回 (rejected, direction, pos_side_for_leverage)。"""
        explicit_pos_side = order_data.get("pos_side", "")
        if direction == "close":
            if explicit_pos_side and explicit_pos_side in ("long", "short"):
                direction = explicit_pos_side
                logger.debug(f"Converted direction 'close' -> '{direction}' via explicit pos_side")
            else:
                positions = await self.okx_client.get_positions_async()
                existing_pos = next((p for p in positions if p.get("instId", "") == symbol
                                    and abs(float(p.get("pos", 0) or 0)) > 0), None)
                if existing_pos:
                    direction = existing_pos.get("posSide", "long")
                    logger.debug(f"Converted direction 'close' -> '{direction}' via existing position")
                else:
                    logger.error(f"Cannot resolve 'close' direction for {symbol}: no position found")
                    await self._reject_order_async(order_id, order_data)
                    return True, direction, None

        pos_side_for_leverage = None
        if not is_close_signal:
            pos_side_for_leverage = DirectionUnifier.to_pos_side(direction)
            leverage_ok = await self._set_leverage(symbol, leverage, pos_side=pos_side_for_leverage)
            if not leverage_ok:
                logger.error(
                    f"Leverage setup FAILED for {symbol} ({leverage}x), aborting order to prevent "
                    f"incorrect margin calculation"
                )
                await self._reject_order_async(order_id, order_data)
                await self._lifecycle_manager.record_error(
                    order_id, "LEVERAGE_SETUP_FAILED", f"Failed to set leverage {leverage}x for {symbol}"
                )
                if self._alert_manager:
                    try:
                        await self._alert_manager.send_alert(
                            alert_type="leverage_error",
                            message=f"杠杆设置失败，订单已中止: {symbol} {leverage}x",
                            severity="CRITICAL",
                            symbol=symbol,
                            metadata={"leverage": leverage, "pos_side": pos_side_for_leverage},
                        )
                    except Exception as e:
                        logger.error(f"Lverage error critical alert failed: {e}")
                return True, direction, pos_side_for_leverage
        return False, direction, pos_side_for_leverage

    async def _determine_market_data(self, order_data: Dict[str, Any], symbol: str, price: float,
                                     signal_type: str, strategy_name: str, order_id: str,
                                     is_close_signal: bool):
        """确定 order_type + 预取 ticker + 现价 + 价格新鲜度/漂移校验。

        返回 (rejected, order_type, prefetched_ticker, current_price)。

        r151 L2：ticker 预取先于 order_type 判定，价差/深度判断本地消费该快照
        （热路径禁同步 REST，413s→≈0）；预取失败则各调用点按原 REST 兜底。
        """
        prefetched_ticker = None
        try:
            prefetched_ticker = await self.okx_client.get_ticker_async(symbol)
        except Exception as e:
            logger.debug(f"Prefetch ticker failed for {symbol}, will fallback per-call: {e}")

        order_type = await self._determine_order_type(order_data, prefetched_ticker=prefetched_ticker)

        current_price = await self._get_current_price(symbol, ticker=prefetched_ticker)

        if not is_close_signal and not await self._check_price_freshness(symbol, ticker=prefetched_ticker):
            logger.warning(f"Price stale for {symbol} ({signal_type}), rejecting open order")
            self._reject_attempt(order_data, "price_freshness",
                                 "stale_market_data", "ticker data too stale to open")
            await self._reject_order_async(order_id, order_data)
            return True, order_type, prefetched_ticker, current_price

        stale_drift = stale_drift_if_reject(
            price, current_price,
            is_close_signal=is_close_signal, max_drift=self._stale_price_max_drift,
        )
        if stale_drift is not None:
            logger.info(
                f"Stale signal price rejected for {symbol}: signal={price:.4f} "
                f"now={current_price:.4f} drift={stale_drift:.2%} > "
                f"{self._stale_price_max_drift:.2%} ({strategy_name} {signal_type})"
            )
            self._reject_attempt(
                order_data, "stale_price_revalidate", "stale_price_drift",
                f"price moved {stale_drift:.2%} since signal "
                f"(max {self._stale_price_max_drift:.2%})")
            await self._reject_order_async(order_id, order_data)
            return True, order_type, prefetched_ticker, current_price
        return False, order_type, prefetched_ticker, current_price

    async def _ensure_balance_and_diag(self, order_data: Dict[str, Any], symbol: str,
                                       quantity: float, price: float, leverage: int,
                                       order_id: str, is_close_signal: bool) -> bool:
        """开仓前确保交易账户余额充足 + 账户诊断；返回 True 表示已拒绝。"""
        if not is_close_signal:
            required_margin = quantity * price / max(leverage, 1)
            if not await self._ensure_trading_balance(required_margin):
                logger.error(f"Failed to ensure trading balance for {symbol}, required_margin={required_margin:.2f}")
                if order_id:
                    await self._order_queue.update_order_status(order_id, "failed")
                await self._persist_order_rejected_async(order_data)
                await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
                return True
        if self.config.get("execution", {}).get("acct_diag_enabled", False):
            await self._log_account_diag()
        return False

    async def _check_close_ghost_position(self, order_data: Dict[str, Any], symbol: str,
                                          pos_side: str, side: str, strategy_name: str,
                                          signal_type: str, order_id: str):
        """平仓前验证交易所实际持仓（防 51169 幽灵平仓）；返回 (rejected, pos_side, side)。"""
        exchange_positions = await critical_to_thread(self, self._get_positions_checked)
        if exchange_positions is None:
            if pos_side not in ("long", "short"):
                logger.error(f"Close order rejected: position query failed and pos_side unknown for {symbol}")
                await self._reject_order_async(order_id, order_data, status="failed")
                return True, pos_side, side
            logger.critical(
                f"Position query failed for {symbol}; submitting only the explicitly "
                f"identified reduce-only close ({pos_side}) without ghost cleanup"
            )
            target_pos = None
        else:
            target_pos = None
            spot_unverifiable = False
            for p in exchange_positions:
                if p.get("instId", "") == symbol:
                    pos_qty = abs(float(p.get("pos", 0) or 0))
                    if pos_qty > 0:
                        target_pos = p
                        break
            if target_pos is None:
                target_pos, spot_unverifiable = await self.spot_leg_holding(symbol)

        sig_lower = str(signal_type).lower()
        sl_exempt = "stop_loss" in sig_lower or sig_lower in ("stop", "sl")
        if exchange_positions is not None and target_pos is None:
            if sl_exempt:
                logger.warning(f"P10 SL exemption: {symbol} stop-loss close without exchange position, submitting reduce-only")
            else:
                logger.warning(
                    f"P10 ghost position skip: {symbol} close signal from {strategy_name} "
                    f"but no exchange position found, skipping order"
                )
                with self._stats_lock:
                    self._execution_stats["ghost_close_skipped"] = self._execution_stats.get("ghost_close_skipped", 0) + 1
                if not spot_unverifiable:
                    await self.close_ghost_open_record(symbol)  # #459
                await self._reject_order_async(order_id, order_data, status="failed")
                return True, pos_side, side

        if target_pos is not None:
            exchange_pos_side = target_pos.get("posSide", "")
            if exchange_pos_side and exchange_pos_side != pos_side:
                logger.warning(
                    f"P10 pos_side mismatch: {symbol} close signal pos_side={pos_side} "
                    f"but exchange pos_side={exchange_pos_side}, correcting"
                )
                pos_side = exchange_pos_side
                side = "sell" if pos_side == "long" else "buy"
        return False, pos_side, side

    async def _drop_risk_order_at_submit_exit(self, order_data: Dict[str, Any],
                                              strategy_name: str, symbol: str,
                                              order_id: str, stage: str = "submit exit") -> bool:
        """#124/r169：账户级风控单在下单出口的最后一次归属复核。

        原实现只在 prelude（`_prelude`）里问一次；2026-12-12 08:44 实盘 prelude+pretrade
        合计 14.7s，AT-USDT-SWAP 在 prelude 复核之后、`place_order` 之前 5s 回到豁免集合，
        减仓单仍然成交。本函数被 prelude 与 `_submit_and_finalize`（紧邻真实提交）共用，
        保证决策→排队→提交整条链上每次临近交易所动作都看当前豁免集。
        """
        if not is_unowned_risk_order(strategy_name, symbol):
            return False
        # #237 回执：prelude 阶段保持原文案（既有静态扫描依赖该字面量）
        receipt = ("Risk order dropped at submit exit (manual_override)"
                   if stage == "submit exit"
                   else f"Risk order dropped at {stage} (manual_override)")
        logger.warning(f"{receipt}: {strategy_name} {symbol}")
        if order_id:
            await self._order_queue.update_order_status(order_id, "cancelled")
            await self._lifecycle_manager.update_status(order_id, OrderStatus.CANCELLED)
        await self._persist_order_rejected_async(order_data)
        return True

    async def _prelude(self, order_data: Dict[str, Any]):
        """下单前奏：令牌桶、熔断检查、字段提取、生命周期/退避校验。

        返回字段 dict 或 None（已拒绝）。
        """
        await self._token_bucket.acquire()

        is_close = bool(order_data.get("reduce_only", False))
        if not is_close:
            sig_type = str(order_data.get("signal_type", "") or "").lower()
            is_close = any(st in sig_type for st in (
                "stop_loss", "stop", "take_profit", "close", "reduce",
                "liquidation", "margin_call", "exit", "trailing", "tp"
            ))
        if not is_close and not await self._circuit_breaker_is_open():
            symbol = order_data.get("symbol", "")
            logger.error(
                f"Circuit breaker BLOCKS order for {symbol}: trading halted after "
                f"consecutive failures. Order rejected."
            )
            order_id = order_data.get("order_id", "")
            if order_id:
                await self._order_queue.update_order_status(order_id, "failed")
            await self._lifecycle_manager.update_status(order_id, OrderStatus.FAILED)
            return None

        fields = {
            "symbol": order_data["symbol"],
            "direction": order_data["direction"],
            "price": order_data["price"],
            "quantity": order_data["quantity"],
            "leverage": order_data["leverage"],
            "strategy_name": order_data["strategy_name"],
            "signal_type": order_data["signal_type"],
            "order_id": order_data.get("order_id", ""),
        }

        await self._lifecycle_manager.create_order(order_data)
        await self._lifecycle_manager.update_status(fields["order_id"], OrderStatus.VALIDATION, OrderPhase.VALIDATION)
        self._persist_order_init_async(order_data)  # r152/L3：INIT 入队即返，门禁不被 SQLite 阻塞

        # 账户级风控单在提交出口重问归属：决策→排队→提交实测隔 13s，豁免可能刚刚登记（#124）
        if await self._drop_risk_order_at_submit_exit(
                order_data, fields["strategy_name"], fields["symbol"], fields["order_id"]):
            return None

        fields["is_close_signal"] = is_close
        # P0：平仓数量按交易所实际剩余裁剪，避免超量拒单 / 平不完留残仓
        if is_close and fields["quantity"] > 0:
            fields["quantity"] = await self._cap_close_qty_to_exchange(
                fields["symbol"], order_data.get("pos_side", ""), fields["quantity"]
            )
            if fields["quantity"] <= 0:
                logger.info(f"Close signal skipped: no exchange position/balance {fields['symbol']} ({fields['signal_type']})")
                if fields["order_id"]:
                    await self._order_queue.update_order_status(fields["order_id"], "cancelled")
                    await self._lifecycle_manager.update_status(fields["order_id"], OrderStatus.CANCELLED)
                # #142：这条出口也要可归因——只记 REJECTED 无法区分"交易所确无持仓"与其他拒单
                await self._persist_order_rejected_async(order_data, "close_qty_zero_no_exchange_position")
                # #234: 写平仓拒绝事件，供策略侧同步读取并清理幽灵仓位
                self._record_close_reject_event(fields["symbol"], fields["strategy_name"],
                                                fields.get("signal_type", ""))
                return None

        if not is_close and self._is_symbol_blocked(fields["symbol"], fields["strategy_name"]):
            logger.debug(
                f"Symbol {fields['symbol']} strategy {fields['strategy_name']} in backoff period, skipping open order ({fields['signal_type']})"
            )
            if fields["order_id"]:
                await self._order_queue.update_order_status(fields["order_id"], "failed")
            await self._lifecycle_manager.update_status(fields["order_id"], OrderStatus.FAILED)
            await self._persist_order_rejected_async(order_data)
            return None

        if fields["order_id"]:
            await self._order_queue.increment_order_attempts(fields["order_id"])
        await self._lifecycle_manager.update_status(fields["order_id"], OrderStatus.EXECUTING, OrderPhase.PLACEMENT)
        return fields

    async def _run_pretrade_checks(self, order_data: Dict[str, Any], fields: Dict[str, Any]):
        """Stage 1a: PreTradeChecks（风控前）；返回 partial_ctx dict 或 None（已拒绝）。"""
        symbol = fields["symbol"]
        direction = fields["direction"]
        price = fields["price"]
        quantity = fields["quantity"]
        leverage = fields["leverage"]
        strategy_name = fields["strategy_name"]
        signal_type = fields["signal_type"]
        order_id = fields["order_id"]
        is_close_signal = fields["is_close_signal"]

        # P8: 提前处理 'close' 方向 - 兼容策略直接传递的 direction='close'
        # 'close' 是上下文相关的方向，需要根据 explicit_pos_side 或现有持仓确定实际方向
        # 必须在所有 DirectionUnifier 调用之前处理
        rejected, direction, pos_side_for_leverage = await self._resolve_direction_and_leverage(
            order_data, symbol, direction, leverage, order_id, is_close_signal
        )
        if rejected:
            return None

        rejected, order_type, prefetched_ticker, current_price = await self._determine_market_data(
            order_data, symbol, price, signal_type, strategy_name, order_id, is_close_signal
        )
        if rejected:
            return None

        price, slippage_offset_applied = self._adjust_order_price(
            symbol, direction, signal_type, order_type, price, current_price, prefetched_ticker
        )

        if await self._validate_quantity_and_notional(
            order_data, symbol, price, quantity, strategy_name, signal_type, is_close_signal
        ):
            await self._reject_order_async(order_id, order_data)
            return None

        # 归一化下单方向/持仓方向（兼容 long/short 与 buy/sell，平仓反推 pos_side）
        side, pos_side = self._normalize_direction_and_side(order_data, direction, is_close_signal)

        # 回写归一化后的方向字段、订单类型与最终价格，供后续落盘（_persist_order_pending）
        # 与条件单（_place_conditional_orders）使用。避免 order_data 残留策略原始的脏 direction /
        # 空 order_type / 过时 price，污染历史委托记录（orders 表）与 TP/SL 计算基准。
        # 关键：price 已含滑点守卫/滑点优化/post_only 调整后的真实下单价，必须回写，
        # 否则 _place_conditional_orders 会用信号原始 price 计算 TP/SL（滑点导致挂错侧）。
        order_data["side"] = side
        order_data["pos_side"] = pos_side
        order_data["order_type"] = order_type
        order_data["price"] = price

        # P2-3: 开仓前预检并行化 — 保证金检查 + 持仓查询并行执行，减少端到端延迟
        # 两个独立检查：保证金（需 account_info API）和持仓状态（需 positions API）
        if not is_close_signal:
            rejected, exchange_positions = await self._precheck_margin_and_positions(
                order_data, symbol, quantity, price, leverage, strategy_name, order_id
            )
            if rejected:
                return None

            # P2: 开仓前动态波动过滤 - 复用预取 ticker
            if await self._check_no_trade_volatility(order_data, symbol, strategy_name, signal_type, prefetched_ticker, order_id):
                return None

            # 开仓前重复持仓检查：使用并行查询结果
            if "grid" not in strategy_name.lower():
                duplicate, opposite_conflict = self._check_duplicate_position(
                    symbol, pos_side, strategy_name, exchange_positions
                )

                if duplicate:
                    logger.info(
                        f"Duplicate open position blocked: {symbol} {pos_side} already exists on exchange, "
                        f"skipping new {strategy_name} {signal_type} order"
                    )
                    await self._reject_order_async(order_id, order_data)
                    return None
                if opposite_conflict:
                    opp_dir = DirectionUnifier.opposite(pos_side)
                    logger.warning(
                        f"Opposite position conflict blocked: {symbol} already has {opp_dir} position on exchange, "
                        f"rejecting new {pos_side} {strategy_name} {signal_type} order"
                    )
                    await self._reject_order_async(order_id, order_data)
                    return None

            # 开仓前最大并发持仓数检查：复用并行查询结果
            if await self._enforce_concurrent_limit(
                order_data, exchange_positions, symbol, strategy_name, signal_type, order_id
            ):
                return None

        return {
            "symbol": symbol, "direction": direction, "price": price, "quantity": quantity,
            "leverage": leverage, "strategy_name": strategy_name, "signal_type": signal_type,
            "order_id": order_id, "is_close_signal": is_close_signal,
            "pos_side": pos_side, "side": side, "order_type": order_type,
            "prefetched_ticker": prefetched_ticker, "pos_side_for_leverage": pos_side_for_leverage,
            "slippage_offset_applied": slippage_offset_applied,
        }

    async def _run_risk_adjudication(self, order_data: Dict[str, Any], ctx: Dict[str, Any]) -> bool:
        """Stage 2: RiskAdjudication — 风控闸门（不可绕过）。

        quantity 以风控前口径校验（agent/auditor 缩减发生在风控后），保持原行为不变。
        返回 True 表示已拒绝（调用方应终止）。
        """
        return await self._run_risk_gate(
            order_data, ctx["symbol"], ctx["strategy_name"], ctx["signal_type"],
            ctx["direction"], ctx["price"], ctx["quantity"], ctx["leverage"],
            ctx["is_close_signal"], ctx["order_id"],
        )

    async def _run_post_risk_prechecks(self, order_data: Dict[str, Any], ctx: Dict[str, Any]):
        """Stage 1b: PreTradeChecks（风控后）— 成本/智能体/审计/余额/clOrdId/指纹/复检。

        返回最终 ctx dict、None（已拒绝）或 "placed"（等位挂单已处理）。
        """
        symbol = ctx["symbol"]
        direction = ctx["direction"]
        price = ctx["price"]
        quantity = ctx["quantity"]
        leverage = ctx["leverage"]
        strategy_name = ctx["strategy_name"]
        signal_type = ctx["signal_type"]
        order_id = ctx["order_id"]
        is_close_signal = ctx["is_close_signal"]
        pos_side = ctx["pos_side"]
        side = ctx["side"]
        order_type = ctx["order_type"]
        prefetched_ticker = ctx["prefetched_ticker"]
        pos_side_for_leverage = ctx["pos_side_for_leverage"]
        slippage_offset_applied = ctx["slippage_offset_applied"]

        # P0: 开仓前成本分析 - 杜绝磨损型交易（O1: 传已解析 order_type，maker/taker 费率口径区分）
        cost_rejected, cost_breakdown = await self._check_trade_cost(
            order_data, symbol, side, price, quantity, leverage, pos_side,
            strategy_name, signal_type, direction, is_close_signal, order_id,
            is_maker="post" in str(order_type or "").lower(),
        )
        if cost_rejected:
            return None

        # P0: 开仓前智能体审核 - 多维度判断
        agent_rejected, quantity = await self._run_intelligent_agent_audit(
            order_data, symbol, strategy_name, signal_type, direction, price, quantity,
            is_close_signal, order_id,
        )
        if agent_rejected:
            return None

        # P0: 开仓前交易审核 - 全链路成本/风险/信号质量审核
        auditor_rejected, quantity = await self._run_trade_auditor(
            order_data, symbol, strategy_name, signal_type, direction, price, quantity,
            leverage, is_close_signal, order_id, cost_breakdown,
        )
        if auditor_rejected:
            return None

        # 开仓前确保交易账户余额充足（从资金账户划转）
        if await self._ensure_balance_and_diag(
            order_data, symbol, quantity, price, leverage, order_id, is_close_signal
        ):
            return None

        clordid = ""
        if self._idempotency_enabled:
            should_return, clordid = await self._resolve_clordid(
                order_data, strategy_name, symbol, side, signal_type, quantity, order_id
            )
            if should_return:
                return None

        with self._stats_lock:
            self._execution_stats["total_orders"] += 1

        # P10: 平仓前验证交易所实际持仓，防止 51169 幽灵平仓（策略视图有仓但交易所无仓则跳过）
        if is_close_signal:
            rejected, pos_side, side = await self._check_close_ghost_position(
                order_data, symbol, pos_side, side, strategy_name, signal_type, order_id
            )
            if rejected:
                return None

        # 等位挂单分档（文档 5.3）：post_only+pending_price 时拆多档 maker 挂单等回踩
        pending_price = float(order_data.get("pending_price", 0.0) or 0.0)
        if order_type == "post_only" and pending_price > 0 and not is_close_signal:
            await self._place_pending_tier_orders(
                order_data=order_data,
                symbol=symbol,
                side=side,
                pos_side=pos_side,
                quantity=quantity,
                leverage=leverage,
                order_type=order_type,
                strategy_name=strategy_name,
                signal_type=signal_type,
                order_id=order_id,
                pending_price=pending_price,
                clordid=clordid,
            )
            return "placed"

        # P-修复：IntelligentAgent/TradeAuditor 缩减的仅是局部 quantity，
        # 必须回写 order_data，否则 _place_conditional_orders 会读取「缩减前」的
        # order_data["quantity"]，为真实持仓挂出数量过大的止损/止盈算法单
        # （曾导致 0.02 SOL 空头被挂合计 1.51 SOL 的 SL/TP）。
        order_data["quantity"] = quantity

        # P1: 订单指纹混淆 —— 仅开仓信号参与（平仓/止损/减仓不混淆，保证执行速度）
        # 混淆后更新 quantity 和 price，保证下单参数与混淆结果一致
        mask_ctx = None
        if not is_close_signal and self._fingerprint_masker is not None and self._fingerprint_masker.enabled:
            mask_ctx = await self._load_mask_context(symbol, order_type)
        quantity, price = self._apply_fingerprint_masking(
            symbol, side, order_type, price, quantity, is_close_signal, context=mask_ctx
        )

        # P0-二次价格新鲜度校验：验证链过长（风控/成本/智能体/审计等8+层）可能导致价格过期
        # 在place_order前再次校验，避免用过期价格下单（尤其是限价单）
        if not is_close_signal:
            price = await self._refresh_pre_placement_price(
                order_data, symbol, direction, pos_side_for_leverage, order_type, price
            )

        # P13: 缩减后复检 —— IntelligentAgent/TradeAuditor/FingerprintMasker
        # 均在上方 lot-size 与 min-notional 校验「之后」修改 quantity，
        # 缩减后可能跌破最小手数或最低名义价值，导致本应拒绝的微单被提交。
        # 仅开仓复检；平仓/减仓必须执行，即使跌破最小名义价值也应放行。
        if not is_close_signal:
            quantity = await self._post_reduction_recheck(
                order_data, symbol, price, quantity, strategy_name, order_id
            )
            if quantity is None:
                return None

        return {
            "symbol": symbol, "direction": direction, "price": price, "quantity": quantity,
            "leverage": leverage, "strategy_name": strategy_name, "signal_type": signal_type,
            "order_id": order_id, "is_close_signal": is_close_signal,
            "pos_side": pos_side, "side": side, "order_type": order_type,
            "prefetched_ticker": prefetched_ticker, "clordid": clordid,
            "slippage_offset_applied": slippage_offset_applied,
        }

    async def _execute_order_impl(self, order_data: Dict[str, Any], tracer=None):
        if tracer is None:  # 兼容直接调用（测试/内部重放）：自建并补 queue_wait
            tracer = LatencyTracer()
            tracer.begin("queue_wait")
        try:
            # Stage 0: Gatekeeping（令牌桶/熔断/退避/生命周期）
            self._latency_mark(tracer, order_data, "prelude")
            fields = await self._prelude(order_data)
            if fields is None:
                return
            # Stage 1a: PreTradeChecks（风控前：方向/行情/价格/数量/保证金/持仓）
            self._latency_mark(tracer, order_data, "pretrade")
            partial_ctx = await self._run_pretrade_checks(order_data, fields)
            if partial_ctx is None:
                return
            # Stage 2: RiskAdjudication（风控闸门——不可绕过；quantity 以风控前口径校验）
            self._latency_mark(tracer, order_data, "risk")
            if await self._run_risk_adjudication(order_data, partial_ctx):
                return
            # Stage 1b: PreTradeChecks（风控后：成本/智能体/审计/余额/clOrdId/指纹/复检）
            self._latency_mark(tracer, order_data, "post_risk")
            ctx = await self._run_post_risk_prechecks(order_data, partial_ctx)
            if ctx is None or ctx == "placed":
                return
            # Stage 3+4: OrderSubmission + PostTrade
            await self._submit_and_finalize(order_data, ctx, tracer=tracer)
        finally:
            # r146/L8：无论成功/拒绝/异常，冻结并输出一行可直接 grep 的分段延迟
            self._latency_finish(tracer, order_data)
            try:
                logger.info(
                    f"[LATENCY] trace={order_data.get('trace_id', '')} "
                    f"symbol={order_data.get('symbol', '')} "
                    f"strategy={order_data.get('strategy_name', '')} "
                    f"breakdown={json.dumps(order_data.get('latency_breakdown') or {}, ensure_ascii=False, separators=(',', ':'))}"
                )
            except Exception:
                pass
