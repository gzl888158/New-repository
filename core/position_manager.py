"""生产级仓位管理系统
==================
核心定位：实时追踪、风险联动、动态调整，确保仓位安全与资金效率

功能：
- 实时持仓追踪（REST + WebSocket 双通道同步）
- 风险联动（回撤减仓、保证金预警、单仓亏损限制）
- 动态仓位调整（再平衡、优化部署）
- 多策略仓位协调（跨策略持仓冲突检测）
- 状态持久化（快照保存/恢复）
- 紧急减仓（黑天鹅/流动性危机）
- 持仓健康监控（异常检测、幽灵仓位清理）
- 企业级同步增强（版本化追踪、健康监控、过期检测、自动恢复）

架构：
  PositionManager
  ├── PositionTracker（实时持仓追踪）
  │   ├── REST 同步（定时全量拉取）
  │   ├── WebSocket 增量更新
  │   └── 本地缓存（内存 + Redis）
  ├── RiskLinkage（风险联动）
  │   ├── 回撤减仓
  │   ├── 保证金率监控
  │   ├── 单仓亏损限制
  │   └── 全局风控协作
  ├── DynamicAdjuster（动态调整）
  │   ├── 再平衡引擎
  │   ├── 权重优化
  │   └── 闲置资金部署
  └── StatePersistence（状态持久化）
      ├── 快照保存
      ├── 快照恢复
      └── 历史记录
"""

import asyncio
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional
from loguru import logger

from core.account_equity import parse_equity_breakdown
from core.position_caliber import comparable_margin_ratio, position_notional
from kernel.external_trade_flow import NON_ENGINE_STRATEGIES
from kernel.manual_override_scope import guard_skip_receipt, is_protected_symbol
from kernel.order_ownership import build_own_clordid
from utils.helpers import resolve_data_dir


# ═══════════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════════

class PositionSide(Enum):
    """持仓方向"""
    LONG = "long"
    SHORT = "short"


class PositionStatus(Enum):
    """持仓状态"""
    ACTIVE = "active"          # 正常
    WARNING = "warning"        # 预警（接近止损/保证金不足）
    CRITICAL = "critical"      # 临界（即将触发强平）
    REDUCING = "reducing"      # 减仓中
    CLOSING = "closing"        # 平仓中
    CLOSED = "closed"          # 已平仓


class RiskLevel(Enum):
    """风险等级"""
    NORMAL = "normal"
    ELEVATED = "elevated"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass
class PositionSnapshot:
    """持仓快照"""
    symbol: str
    side: PositionSide
    quantity: float              # 持仓数量（交易所同步＝合约张数；本地下单登记＝币数，见 notional_usd 取名义）
    avg_cost: float              # 开仓均价
    mark_price: float            # 标记价格
    unrealized_pnl: float        # 未实现盈亏
    realized_pnl: float = 0.0    # 已实现盈亏
    margin: float = 0.0          # 占用保证金
    leverage: int = 1            # 杠杆倍数
    notional_usd: float = 0.0    # 交易所返回的名义价值(USD)，已含合约面值 ctVal；风控敞口的首选口径
    liquidation_price: float = 0.0  # 预估强平价
    margin_ratio: float = 0.0    # 保证金率
    strategy_name: str = ""      # 策略名称
    entry_time: float = 0.0      # 入场时间戳
    status: PositionStatus = PositionStatus.ACTIVE
    health_score: float = 1.0    # 健康评分（0-1）
    tags: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AccountRiskSnapshot:
    """账户风险快照"""
    total_equity: float = 0.0
    available_balance: float = 0.0
    used_margin: float = 0.0
    margin_ratio: float = 0.0
    unrealized_pnl: float = 0.0
    drawdown_pct: float = 0.0
    risk_level: RiskLevel = RiskLevel.NORMAL
    position_count: int = 0
    total_leverage: float = 0.0
    margin_utilization: float = 0.0
    timestamp: float = 0.0


@dataclass
class RiskEvent:
    """风险事件"""
    event_type: str              # drawdown / margin_warning / liquidation_risk / position_loss
    severity: RiskLevel
    symbol: str = ""
    strategy_name: str = ""
    message: str = ""
    value: float = 0.0
    threshold: float = 0.0
    timestamp: float = field(default_factory=time.time)
    action_taken: str = ""
    resolved: bool = False


# 回调类型
RiskEventCallback = Callable[[RiskEvent], None]
PositionChangeCallback = Callable[[List[PositionSnapshot]], None]


# ═══════════════════════════════════════════════════════════════
# 生产级仓位管理器
# ═══════════════════════════════════════════════════════════════

class PositionManager:
    """
    生产级仓位管理系统

    使用示例:
        mgr = PositionManager(config, okx_client)
        mgr.on_risk_event = lambda event: print(f"Risk: {event}")
        await mgr.start()
        # ... 运行中 ...
        snapshot = mgr.get_position_snapshot("BTC-USDT")
        risk = mgr.get_account_risk()
        await mgr.stop()
    """

    def __init__(self, config: Dict[str, Any], okx_client=None,
                 sqlite_storage=None, redis_cache=None):
        self.config = config
        self._okx_client = okx_client
        self._sqlite_storage = sqlite_storage
        self._redis_cache = redis_cache
        self._alert_manager = None

        pm_cfg = config.get("position_manager", {})

        # ── 配置 ──
        self._enabled = pm_cfg.get("enabled", True)
        self._sync_interval = pm_cfg.get("sync_interval_sec", 3)
        try:
            self._sync_failure_threshold = max(
                1, int(pm_cfg.get("sync_failure_threshold", 3))
            )
        except (TypeError, ValueError):
            self._sync_failure_threshold = 3
        self._sync_fail_streak = 0
        self._sync_degraded = False
        self._risk_check_interval = pm_cfg.get("risk_check_interval_sec", 5)
        self._max_total_positions = pm_cfg.get("max_total_positions", 12)
        self._max_positions_per_symbol = pm_cfg.get("max_positions_per_symbol", 6)
        self._max_positions_per_strategy = pm_cfg.get("max_positions_per_strategy", 8)
        # R10: 同 symbol+direction 最多允许 N 个策略共同持仓（软阻断）— 从2提高到3，避免4个启用策略中2个被闲置
        self._max_co_hold_strategies = pm_cfg.get("max_co_hold_strategies", 3)

        # 风险联动配置
        rl_cfg = pm_cfg.get("risk_linkage", {})
        self._drawdown_trigger = rl_cfg.get("drawdown_trigger", 0.15)
        self._drawdown_reduce_pct = rl_cfg.get("drawdown_reduce_pct", 0.3)
        # P1: 残仓门槛（USD 名义）——当局位名义或减后剩余名义低于该值时一次性整平，
        # 杜绝末段 0.005 步长、每 20s 一单的碎减市价单（实测 13h 352 次）。
        self._drawdown_residual_floor_usd = float(rl_cfg.get("drawdown_residual_floor_usd", 5.0))
        self._margin_ratio_warning = rl_cfg.get("margin_ratio_warning", 0.5)
        self._margin_ratio_critical = rl_cfg.get("margin_ratio_critical", 0.3)
        self._position_loss_limit = rl_cfg.get("position_loss_limit", 0.1)
        # #174: mgnRatio 量纲门禁的一次性告警位（避免 3s 同步节拍刷屏）
        self._margin_ratio_unit_warned = False
        # 峰值权益衰减：回撤持续超阈值达时长后重置峰值，避免历史高位永久卡死回撤计算
        self._peak_decay_drawdown_threshold = rl_cfg.get("peak_decay_drawdown_threshold", 0.50)
        self._peak_decay_after_hours = rl_cfg.get("peak_decay_after_hours", 24.0)
        # 空仓回撤峰值重置：连续 N 周期确认空仓后承认新资金基准（与峰值衰减同一哲学）
        self._flat_peak_reset_enabled = bool(rl_cfg.get("flat_peak_reset_enabled", True))
        try:
            self._flat_peak_reset_confirm_cycles = max(
                1, int(rl_cfg.get("flat_peak_reset_confirm_cycles", 3)))
        except (TypeError, ValueError):
            self._flat_peak_reset_confirm_cycles = 3
        self._drawdown_flat_streak = 0

        # 动态调整配置
        da_cfg = pm_cfg.get("dynamic_adjust", {})
        self._dynamic_adjust_enabled = da_cfg.get("enabled", True)
        self._rebalance_interval = da_cfg.get("rebalance_interval", 300)
        self._max_adjust_per_iter = da_cfg.get("max_adjust_per_iter", 0.1)
        self._min_position_value = da_cfg.get("min_position_value", 5.0)

        # 持久化配置
        p_cfg = pm_cfg.get("persistence", {})
        self._persistence_enabled = p_cfg.get("enabled", True)
        self._save_interval = p_cfg.get("save_interval", 60)
        self._max_snapshots = p_cfg.get("max_snapshots", 100)

        # 超时保护
        self._exchange_api_timeout = config.get("execution", {}).get("exchange_api_timeout", 10.0)
        self._file_io_timeout = 5.0
        # P1 #63: 账户权益读不到 = 回撤/保证金判定失明，连续 N 次才告警一次（避免瞬时抖动刷屏）
        try:
            self._account_risk_alert_at = max(1, int(pm_cfg.get("account_risk_fail_alert_after", 3)))
        except (TypeError, ValueError):
            self._account_risk_alert_at = 3
        self._account_risk_fail_streak = 0
        self._account_risk_fail_alerted = False

        # ── 持仓缓存 ──
        self._positions: Dict[str, PositionSnapshot] = {}  # symbol:side -> snapshot
        self._positions_by_strategy: Dict[str, List[str]] = defaultdict(list)  # strategy -> [keys]
        self._positions_by_symbol: Dict[str, List[str]] = defaultdict(list)  # symbol -> [keys]
        self._position_history: List[PositionSnapshot] = []
        self._data_stale: bool = False  # 持仓数据过期标记（解析失败时置True）

        # ── 账户风险 ──
        self._account_risk = AccountRiskSnapshot()
        self._peak_equity: float = 0.0
        self._drawdown_high_since: float = 0.0  # 回撤首次超过衰减阈值的时间戳
        self._risk_events: List[RiskEvent] = []
        self._max_risk_events = 200

        # ── 回调 ──
        self._risk_event_callbacks: List[RiskEventCallback] = []
        self._position_change_callbacks: List[PositionChangeCallback] = []
        self._position_removal_callbacks: List[callable] = []  # (symbol, side) -> None

        # ── 运行控制 ──
        self._running = False
        self._sync_task: Optional[asyncio.Task] = None
        self._risk_task: Optional[asyncio.Task] = None
        self._persist_task: Optional[asyncio.Task] = None
        self._last_rebalance_time: float = 0.0
        self._last_save_time: float = 0.0

        # ── 紧急减仓标记 ──
        self._emergency_reduce: bool = False
        self._emergency_reason: str = ""

        # ── 持久化路径 ──
        self._persist_dir = resolve_data_dir(config, component="PositionManager")
        self._persist_file = os.path.join(self._persist_dir, "position_state.json")

        # ── 企业级同步引擎 ──
        # #218: 恢复回调跑在 EnterpriseSync 线程（无事件循环），协程必须投回这里抓住的循环。
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._sync_engine = None
        try:
            from core.enterprise_sync import get_sync_engine, schedule_recovery
            self._sync_engine = get_sync_engine(config)
            # P3-fix: 注入 okx_client 用于查询交易所实际持仓/订单以清理幽灵实体
            if self._okx_client:
                self._sync_engine.inject_okx_client(self._okx_client)
            self._sync_engine.register_channel(
                "position_rest", self, expected_interval=self._sync_interval,
                recovery_callback=lambda: schedule_recovery(
                    self._sync_positions, self._event_loop, "position_rest"))
            # position_ws 是事件驱动通道：空仓时交易所本就不推，静默不是缺口
            self._sync_engine.register_channel("position_ws", self, expected_interval=1.0)
            logger.info("PositionManager: EnterpriseSyncEngine integrated")
        except Exception as e:
            logger.warning(f"PositionManager: EnterpriseSyncEngine skipped: {e}")

        logger.info(
            f"PositionManager initialized: "
            f"max_positions={self._max_total_positions}, "
            f"sync_interval={self._sync_interval}s, "
            f"risk_check={self._risk_check_interval}s"
        )

    def set_alert_manager(self, alert_manager):
        """注入告警管理器"""
        self._alert_manager = alert_manager

    # ═══════════════════════════════════════════════════════════════
    # 回调注册
    # ═══════════════════════════════════════════════════════════════

    def on_risk_event(self, callback: RiskEventCallback):
        """注册风险事件回调"""
        self._risk_event_callbacks.append(callback)

    def on_position_change(self, callback: PositionChangeCallback):
        """注册持仓变化回调"""
        self._position_change_callbacks.append(callback)

    def on_position_removal(self, callback):
        """注册持仓移除回调 (symbol, side) -> None，用于手动平仓/同步删除时触发清理"""
        self._position_removal_callbacks.append(callback)

    def _notify_risk_event(self, event: RiskEvent):
        """通知风险事件"""
        self._risk_events.append(event)
        if len(self._risk_events) > self._max_risk_events:
            self._risk_events = self._risk_events[-self._max_risk_events:]

        for cb in self._risk_event_callbacks:
            try:
                cb(event)
            except Exception as e:
                logger.error(f"Risk event callback error: {e}")

    def _notify_position_change(self):
        """通知持仓变化"""
        positions = list(self._positions.values())
        for cb in self._position_change_callbacks:
            try:
                cb(positions)
            except Exception as e:
                logger.error(f"Position change callback error: {e}")

    # ═══════════════════════════════════════════════════════════════
    # 启动/停止
    # ═══════════════════════════════════════════════════════════════

    async def start(self):
        """启动仓位管理器"""
        # #218: 循环要趁"还在循环里"抓住——恢复回调稍后由 EnterpriseSync 线程调用。
        # 放在 enabled 判定之前：禁用时不该让回调退化成"没有循环"的另一种静默失败。
        self._event_loop = asyncio.get_running_loop()
        if not self._enabled:
            logger.info("PositionManager disabled")
            return

        self._running = True
        logger.info("PositionManager starting...")

        # 恢复持久化状态（P1-7: 文件I/O隔离到线程池）
        if self._persistence_enabled:
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(self._restore_state),
                    timeout=self._file_io_timeout
                )
            except asyncio.TimeoutError:
                logger.error(f"State restore timed out after {self._file_io_timeout}s, starting with clean state")

        # 初始同步
        await self._sync_positions()

        # 启动企业级同步引擎
        if self._sync_engine:
            try:
                self._sync_engine.start()
            except Exception as e:
                logger.warning(f"PositionManager: sync engine start failed: {e}")

        # 启动后台任务
        self._sync_task = asyncio.create_task(self._sync_loop())
        self._sync_task.set_name("pm_sync")
        self._risk_task = asyncio.create_task(self._risk_check_loop())
        self._risk_task.set_name("pm_risk")
        if self._persistence_enabled:
            self._persist_task = asyncio.create_task(self._persist_loop())
            self._persist_task.set_name("pm_persist")

        logger.info("PositionManager started")

    async def stop(self):
        """停止仓位管理器"""
        self._running = False
        for task in [self._sync_task, self._risk_task, self._persist_task]:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        if self._persistence_enabled:
            self._save_state()

        # 停止企业级同步引擎
        if self._sync_engine:
            try:
                self._sync_engine.stop()
            except Exception:
                pass

        logger.info("PositionManager stopped")

    # ═══════════════════════════════════════════════════════════════
    # 持仓同步
    # ═══════════════════════════════════════════════════════════════

    async def _sync_loop(self):
        """持仓同步循环"""
        while self._running:
            try:
                await self._sync_positions()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Position sync error: {e}")
                self._record_sync_failure(str(e))
            await asyncio.sleep(self._sync_interval)

    @property
    def sync_degraded(self) -> bool:
        """Whether repeated REST position-sync failures require blocking new entries."""
        return self._sync_degraded

    @property
    def sync_fail_streak(self) -> int:
        """Number of consecutive failed REST position-sync attempts."""
        return self._sync_fail_streak

    def is_sync_idle(self, channel: str) -> bool:
        """仅事件驱动的 position_ws：空仓且 REST 新鲜时静默属正常；轮询通道停拉一律是真故障。"""
        return channel == "position_ws" and not self._positions and self._sync_fail_streak == 0 and not self._data_stale

    def _record_sync_failure(self, error: str) -> None:
        self._sync_fail_streak += 1
        if (
            not self._sync_degraded
            and self._sync_fail_streak >= self._sync_failure_threshold
        ):
            self._sync_degraded = True
            logger.critical(
                "Position synchronization degraded after "
                f"{self._sync_fail_streak} consecutive failures; "
                "new entries must be blocked"
            )
            # 只写日志的 CRITICAL 与 #63 是同一种失明：开仓闸门已关闭，人却不知道
            self._fire_alert(
                "position_sync_degraded",
                f"持仓同步连续 {self._sync_fail_streak} 次失败，开仓闸门已关闭（最近错误：{error}）",
                "CRITICAL", {"fail_streak": self._sync_fail_streak, "error": error},
            )
        else:
            logger.warning(
                f"Position sync failure streak {self._sync_fail_streak}/"
                f"{self._sync_failure_threshold}: {error}"
            )

    def _record_sync_success(self) -> None:
        was_degraded = self._sync_degraded
        self._sync_fail_streak = 0
        self._sync_degraded = False
        if was_degraded:
            logger.info("Position synchronization recovered; new entries may resume")

    async def _sync_positions(self):
        """从OKX同步持仓数据"""
        if not self._okx_client:
            error = "OKX client is unavailable"
            logger.error(f"Position sync aborted: {error}")
            self._record_sync_event("position_rest", success=False, error=error)
            self._record_sync_failure(error)
            return False

        try:
            checked_query = getattr(self._okx_client, "get_positions_checked", None)
            if callable(checked_query):
                positions = await asyncio.wait_for(
                    asyncio.to_thread(checked_query),
                    timeout=self._exchange_api_timeout
                )
            else:
                positions = await asyncio.wait_for(
                    asyncio.to_thread(self._okx_client.get_positions),
                    timeout=self._exchange_api_timeout
                )
            if positions is None:
                error = "exchange position query failed; keeping local snapshot"
                logger.error(f"Position sync aborted: {error}")
                self._record_sync_event("position_rest", success=False, error=error)
                self._record_sync_failure(error)
                return False

            if not positions:
                # 空持仓列表：清除所有本地持仓记录
                if self._positions:
                    logger.info(f"Exchange returned empty positions, clearing {len(self._positions)} local records")
                    self._positions.clear()
                    self._positions_by_strategy.clear()
                    self._positions_by_symbol.clear()
                    self._notify_position_change()
                self._data_stale = False
                self._record_sync_success()
                self._record_sync_event("position_rest", success=True, entities=[])
                return True

            previous_keys = set(self._positions.keys())
            snapshots: Dict[str, PositionSnapshot] = {}
            changed = False

            for pos_data in positions:
                try:
                    pos = self._okx_client._parse_position(pos_data)
                    if not pos:
                        raise ValueError("position parser rejected exchange record")
                    if abs(pos.quantity) == 0:
                        continue

                    side = PositionSide.LONG if pos.side == "long" else PositionSide.SHORT
                    key = f"{pos.symbol}:{side.value}"
                    snapshots[key] = self._build_rest_snapshot(pos, side=side)
                except Exception as e:
                    error = f"invalid exchange position response: {e}"
                    logger.error(f"Position sync aborted: {error}; keeping local snapshot (marked stale)")
                    self._data_stale = True
                    self._record_sync_event("position_rest", success=False, error=error)
                    self._record_sync_failure(error)
                    return False

            current_keys = set(snapshots)

            for key, snapshot in snapshots.items():
                old = self._positions.get(key)
                if old:
                    snapshot.strategy_name = old.strategy_name
                    snapshot.entry_time = old.entry_time
                    snapshot.status = old.status
                    snapshot.tags = list(old.tags)
                    if self._positions_changed(old, snapshot):
                        changed = True
                else:
                    changed = True
                if not snapshot.strategy_name:
                    snapshot.strategy_name = self._resolve_position_strategy(
                        snapshot.symbol, snapshot.side.value)
                self._positions[key] = snapshot

                if snapshot.strategy_name and key not in self._positions_by_strategy[snapshot.strategy_name]:
                    self._positions_by_strategy[snapshot.strategy_name].append(key)
                if key not in self._positions_by_symbol[snapshot.symbol]:
                    self._positions_by_symbol[snapshot.symbol].append(key)

            # 清理已不存在的持仓
            removed_keys = previous_keys - current_keys
            for key in removed_keys:
                if key in self._positions:
                    removed = self._positions.pop(key)
                    # 清理索引
                    if removed.strategy_name:
                        self._positions_by_strategy[removed.strategy_name] = [
                            k for k in self._positions_by_strategy[removed.strategy_name]
                            if k != key
                        ]
                    self._positions_by_symbol[removed.symbol] = [
                        k for k in self._positions_by_symbol[removed.symbol]
                        if k != key
                    ]
                    changed = True
                    logger.info(f"Position removed: {removed.symbol} {removed.side.value}")
                    # P0-手动平仓清理链：通知监听者（OrderExecutor）触发止损/策略/状态清理
                    for cb in self._position_removal_callbacks:
                        try:
                            cb(removed.symbol, removed.side.value)
                        except Exception as cb_err:
                            logger.warning(f"Position removal callback error: {cb_err}")

            if changed:
                self._notify_position_change()

            # 更新 PnL 历史
            self._position_history.extend(self._positions.values())
            if len(self._position_history) > self._max_snapshots * 10:
                self._position_history = self._position_history[-self._max_snapshots * 10:]

            # ── 企业级同步：记录 REST 通道同步事件 ──
            self._data_stale = False
            self._record_sync_success()
            self._record_sync_event("position_rest", success=True,
                                    entities=[f"{k}" for k in current_keys])
            return True

        except Exception as e:
            error = f"{type(e).__name__}: {e}"  # str(TimeoutError()) 是空串，#63 同类归因缺口
            logger.error(f"Failed to sync positions: {error}")
            self._record_sync_event("position_rest", success=False, error=error)
            self._record_sync_failure(error)
            return False

    def _positions_changed(self, old: PositionSnapshot, new: PositionSnapshot) -> bool:
        """检测持仓是否发生显著变化"""
        return (
            abs(old.quantity - new.quantity) > 0.0001
            or abs(old.mark_price - new.mark_price) / max(old.mark_price, 0.0001) > 0.001
            or abs(old.unrealized_pnl - new.unrealized_pnl) > 0.01
            or abs(old.margin_ratio - new.margin_ratio) > 0.001
        )

    # ── 口径工具（#162 / #174）：实现见 core/position_caliber.py ──────
    def _build_rest_snapshot(self, pos, *, side: PositionSide) -> PositionSnapshot:
        """交易所 Position → PositionSnapshot（REST 与 WS 同字段同口径）。"""
        return PositionSnapshot(
            symbol=pos.symbol,
            side=side,
            quantity=abs(float(pos.quantity)),
            avg_cost=float(pos.avg_cost) if pos.avg_cost else 0.0,
            mark_price=float(pos.mark_price) if pos.mark_price else 0.0,
            unrealized_pnl=float(pos.unrealized_pnl) if pos.unrealized_pnl else 0.0,
            margin=float(pos.margin) if pos.margin else 0.0,
            leverage=int(pos.leverage) if pos.leverage else 1,
            notional_usd=abs(float(pos.notional_usd)) if pos.notional_usd else 0.0,
            # #161：改前读的是 pos.liq_price / pos.margin_ratio——kernel.models.Position
            # 上没有这两个属性（真名 liquidation_price / margin_ratio），
            # getattr(..., 0) 的兜底把「读错字段」变成「恒 0」，于是 REST 同步来的
            # 持仓在强平距离判定里永远拿不到数据。
            liquidation_price=float(pos.liquidation_price) if pos.liquidation_price else 0.0,
            margin_ratio=float(pos.margin_ratio) if pos.margin_ratio else 0.0,
            entry_time=time.time(),
        )

    def _position_notional(self, pos: PositionSnapshot,
                           *, basis_price: Optional[float] = None) -> float:
        """单笔持仓的 USDT 名义（与 #153 的 risk_monitor 同一条阶梯）。"""
        return position_notional(pos, basis_price=basis_price)

    def _threshold_comparable_margin_ratio(self, pos: PositionSnapshot) -> Optional[float]:
        """可与小数阈值比较的保证金率；量纲不符时跳过判定并一次性告警（#174）。"""
        ratio, mismatch = comparable_margin_ratio(pos)
        if mismatch and not getattr(self, "_margin_ratio_unit_warned", False):
            self._margin_ratio_unit_warned = True
            logger.warning(
                f"#174 量纲门禁: 交易所 mgnRatio="
                f"{abs(float(getattr(pos, 'margin_ratio', 0.0) or 0.0)):.4f} 超出小数阈值量纲，"
                f"已跳过 margin_ratio 阈值判定（阈值 {self._margin_ratio_warning}/"
                f"{self._margin_ratio_critical}）；若当小数比较会让每个持仓恒 CRITICAL"
                f"——阈值语义待决策，见台账 #174"
            )
        return ratio

    def _record_sync_event(self, channel: str, success: bool = True,
                           entities: List[str] = None, error: str = ""):
        """记录同步事件到企业级同步引擎"""
        if self._sync_engine:
            try:
                self._sync_engine.record_sync(
                    channel, success=success, entities=entities, error=error
                )
                if entities and success:
                    for entity in entities:
                        self._sync_engine.update_entity_version(
                            entity, source=channel, exchange_ts=time.time()
                        )
            except Exception:
                pass

    def update_position_from_ws(self, ws_data: List[Dict[str, Any]]):
        """从WebSocket数据更新持仓（增量更新）"""
        if not ws_data:
            return

        changed = False
        failed_count = 0
        for data in ws_data:
            try:
                if not isinstance(data, dict):
                    # WS 偶发推送非持仓对象(字符串/原始帧)，跳过并计入失败，避免每秒报错
                    failed_count += 1
                    continue
                symbol = data.get("instId", "")
                pos_side = data.get("posSide", "")
                side = PositionSide.LONG if pos_side == "long" else PositionSide.SHORT
                key = f"{symbol}:{side.value}"

                pos_qty = abs(float(data.get("pos", 0)))
                if pos_qty == 0:
                    if key in self._positions:
                        self._positions.pop(key)
                        changed = True
                    continue

                avg_px = float(data.get("avgPx", 0))
                mark_px = float(data.get("markPx", 0))
                upl = float(data.get("upl", 0))
                margin = float(data.get("margin", 0))
                leverage = int(float(data.get("lever", 1)))
                notional = abs(float(data.get("notionalUsd", 0) or 0))
                liq_px = float(data.get("liqPx", 0))
                mgn_ratio = float(data.get("mgnRatio", 0))

                snapshot = PositionSnapshot(
                    symbol=symbol,
                    side=side,
                    quantity=pos_qty,
                    avg_cost=avg_px,
                    mark_price=mark_px,
                    unrealized_pnl=upl,
                    margin=margin,
                    leverage=leverage,
                    notional_usd=notional,
                    liquidation_price=liq_px,
                    margin_ratio=mgn_ratio,
                    entry_time=time.time(),
                )

                if key in self._positions:
                    old = self._positions[key]
                    snapshot.strategy_name = old.strategy_name
                    snapshot.entry_time = old.entry_time
                    snapshot.status = old.status

                if key not in self._positions or self._positions_changed(
                    self._positions.get(key, snapshot), snapshot
                ):
                    changed = True

                self._positions[key] = snapshot

            except Exception as e:
                failed_count += 1
                logger.debug(f"WS position update error: {e}")

        if changed:
            self._notify_position_change()

        # ── 企业级同步：记录 WS 通道同步事件（区分成功/失败） ──
        if failed_count > 0:
            self._record_sync_event("position_ws", success=False, error=f"{failed_count} position updates failed")
        else:
            self._record_sync_event("position_ws", success=True,
                                    entities=list(self._positions.keys()))

    # ═══════════════════════════════════════════════════════════════
    # 风险检查
    # ═══════════════════════════════════════════════════════════════

    async def _risk_check_loop(self):
        """风险检查循环（P1-3: 并行执行独立风险检查）"""
        while self._running:
            try:
                await asyncio.gather(
                    self._check_account_risk(),
                    self._check_position_risks(),
                    self._check_risk_linkage(),
                    return_exceptions=True
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Risk check error: {e}")
            await asyncio.sleep(self._risk_check_interval)

    async def _check_account_risk(self):
        """检查账户级别风险"""
        if not self._okx_client:
            return

        try:
            account_info = await asyncio.wait_for(
                asyncio.to_thread(self._okx_client.get_account_info),
                timeout=self._exchange_api_timeout
            )
            if not account_info:
                # 失败返回 None 与「账户真的空了」同形，静默 return 会让权益停在旧值上无人知晓
                self._note_account_risk_failure("empty_response")
                return

            # 单币种 USDT 账户：account/balance 顶层 mgnRatio/availBal/totalMgn/upl
            # 字段为空（mgnRatio 仅跨币种/组合保证金模式启用），直接 float("") 会抛
            # ValueError 导致整个风险检查静默失败。统一走 core.account_equity（方案B）：
            # 总权益 = USDT 权益 + 现货持仓 eqUsd，保证金占用仍只取 USDT。
            equity = parse_equity_breakdown(account_info)
            total_eq = equity.total_equity
            avail_bal = equity.available_balance
            used_margin = equity.used_margin
            upl = equity.unrealized_pnl
            mgn_ratio = used_margin / total_eq if total_eq > 0 else 0.0

            self._account_risk = AccountRiskSnapshot(
                total_equity=total_eq,
                available_balance=avail_bal,
                used_margin=used_margin,
                margin_ratio=mgn_ratio,
                unrealized_pnl=upl,
                position_count=len(self._positions),
                margin_utilization=used_margin / max(total_eq, 0.01),
                timestamp=time.time(),
            )
            self._note_account_risk_success()

            # 更新峰值权益
            if total_eq > self._peak_equity:
                self._peak_equity = total_eq

            # 计算回撤
            if self._peak_equity > 0:
                drawdown = (self._peak_equity - total_eq) / self._peak_equity
                self._account_risk.drawdown_pct = drawdown

                # 峰值权益衰减：回撤持续超阈值达指定时长后重置峰值，
                # 承认资金已进入新基准，避免永久 emergency 死循环。
                now_ts = time.time()
                if drawdown >= self._peak_decay_drawdown_threshold:
                    if self._drawdown_high_since <= 0:
                        self._drawdown_high_since = now_ts
                    # 极端回撤(>=70%)：峰值明显失真(资金基准变更/陈旧峰值)，立即衰减，
                    # 避免在衰减窗口到期前持续误触发 emergency 减仓死循环放血。
                    decay_now = (drawdown >= 0.70) or (
                        now_ts - self._drawdown_high_since) >= self._peak_decay_after_hours * 3600
                    if decay_now:
                        old_peak = self._peak_equity
                        old_drawdown = self._account_risk.drawdown_pct
                        self._peak_equity = total_eq
                        self._drawdown_high_since = 0.0
                        self._account_risk.drawdown_pct = 0.0
                        drawdown = 0.0
                        logger.warning(
                            f"Peak equity decayed: {old_peak:.2f} -> {total_eq:.2f} "
                            f"(drawdown {old_drawdown:.2%} extreme or sustained "
                            f">{self._peak_decay_drawdown_threshold:.0%} "
                            f"for >{self._peak_decay_after_hours:.0f}h)"
                        )
                else:
                    self._drawdown_high_since = 0.0

                if drawdown >= self._drawdown_trigger:
                    self._account_risk.risk_level = RiskLevel.HIGH
                    event = RiskEvent(
                        event_type="drawdown",
                        severity=RiskLevel.HIGH,
                        message=f"Drawdown {drawdown:.2%} exceeded trigger {self._drawdown_trigger:.2%}",
                        value=drawdown,
                        threshold=self._drawdown_trigger,
                    )
                    self._notify_risk_event(event)
                    # 触发减仓；空仓时走"确认后峰值重置"分支（旧路径空仓必然
                    # FAILED 并无限重试）
                    if (not self._positions and self._flat_peak_reset_enabled
                            and total_eq > 0):
                        self._check_flat_drawdown_peak_reset(total_eq, drawdown)
                    else:
                        if self._positions:
                            self._drawdown_flat_streak = 0
                        await self._trigger_drawdown_reduce(drawdown)

            # 保证金率检查
            if mgn_ratio > 0:
                self._account_risk.margin_ratio = mgn_ratio
                if mgn_ratio >= self._margin_ratio_critical:
                    self._account_risk.risk_level = RiskLevel.CRITICAL
                    event = RiskEvent(
                        event_type="margin_critical",
                        severity=RiskLevel.CRITICAL,
                        message=f"Margin ratio {mgn_ratio:.2%} >= critical {self._margin_ratio_critical:.2%}",
                        value=mgn_ratio,
                        threshold=self._margin_ratio_critical,
                    )
                    self._notify_risk_event(event)
                elif mgn_ratio >= self._margin_ratio_warning:
                    self._account_risk.risk_level = RiskLevel.ELEVATED
                    event = RiskEvent(
                        event_type="margin_warning",
                        severity=RiskLevel.ELEVATED,
                        message=f"Margin ratio {mgn_ratio:.2%} >= warning {self._margin_ratio_warning:.2%}",
                        value=mgn_ratio,
                        threshold=self._margin_ratio_warning,
                    )
                    self._notify_risk_event(event)

        except Exception as e:
            logger.error(f"Account risk check error: {type(e).__name__}: {e}")
            self._note_account_risk_failure(type(e).__name__)

    def _note_account_risk_failure(self, kind: str) -> None:
        """账户权益读取失败计数：连续 N 次才告警一次，且只告一次。

        单次 asyncio.TimeoutError 的 str() 是空串，日志只剩 `Account risk check error: TimeoutError:`；
        2026-11-16 全天 41 次超时全靠人工翻日志才发现。权益读不到意味着回撤与保证金判定全部失明
        （快照停在旧值上，风险等级看起来「正常」），必须自己冒泡成告警。
        """
        self._account_risk_fail_streak += 1
        if self._account_risk_fail_streak < self._account_risk_alert_at or self._account_risk_fail_alerted:
            return
        self._account_risk_fail_alerted = True
        last_ok = getattr(self._account_risk, "timestamp", 0.0) or 0.0
        stale = (f"，账户快照停留在 {time.strftime('%H:%M:%S', time.localtime(last_ok))}"
                 if last_ok > 0 else "，账户快照从未取到过")
        msg = (f"账户权益连续 {self._account_risk_fail_streak} 次读取失败（最近={kind}，"
               f"timeout={self._exchange_api_timeout}s）——回撤/保证金风险判定已失明{stale}")
        logger.error(msg)
        self._notify_risk_event(RiskEvent(
            event_type="account_risk_blind", severity=RiskLevel.CRITICAL, message=msg,
            value=float(self._account_risk_fail_streak), threshold=float(self._account_risk_alert_at),
        ))
        self._fire_alert("account_risk_blind", msg, "CRITICAL",
                         {"fail_streak": self._account_risk_fail_streak, "last_error": kind})

    def _note_account_risk_success(self) -> None:
        if self._account_risk_fail_streak >= self._account_risk_alert_at:
            logger.info(f"账户权益读取已恢复（此前连续失败 {self._account_risk_fail_streak} 次）")
            self._fire_alert("account_risk_blind_recovered",
                             f"账户权益读取恢复（此前连续失败 {self._account_risk_fail_streak} 次）",
                             "INFO", {"fail_streak": self._account_risk_fail_streak})
        self._account_risk_fail_streak = 0
        self._account_risk_fail_alerted = False

    def _fire_alert(self, alert_type: str, message: str, severity: str, metadata: dict) -> None:
        """非阻塞外发告警：本方法在风险循环里被调用，不能等网络。"""
        if not self._alert_manager:
            return
        try:
            asyncio.create_task(self._alert_manager.send_alert(
                alert_type=alert_type, message=message, severity=severity,
                symbol="SYSTEM", metadata=metadata,
            ))
        except Exception as e:
            logger.debug(f"{alert_type} alert dispatch failed: {e}")

    async def _check_position_risks(self):
        """检查单个持仓风险"""
        for key, pos in list(self._positions.items()):
            try:
                # 健康评分
                health = self._calculate_position_health(pos)
                pos.health_score = health

                # 单仓亏损限制
                # #162/#175：分母原本是 avg_cost × quantity，而 quantity 是合约张数
                # （漏乘 ctVal），实盘 XRP short 名义 50.77 USDT 被算成 0.49 USDT
                # → 亏损率虚高 100×（2.8% 报成 287%），每 5s 稳定产出假的
                # position_loss 告警并把持仓状态压成 WARNING（实盘 position_state.json
                # 2026-11-20 07:46 可见 status=warning）。改用名义口径后阈值语义才回到
                # 「亏损占该仓位价值的比例」。
                notional_base = self._position_notional(pos, basis_price=pos.avg_cost)
                if notional_base > 0:
                    loss_pct = abs(pos.unrealized_pnl) / notional_base
                    if loss_pct > self._position_loss_limit:
                        pos.status = PositionStatus.WARNING
                        event = RiskEvent(
                            event_type="position_loss",
                            severity=RiskLevel.ELEVATED,
                            symbol=pos.symbol,
                            strategy_name=pos.strategy_name,
                            message=f"Position loss {loss_pct:.2%} > limit {self._position_loss_limit:.2%}",
                            value=loss_pct,
                            threshold=self._position_loss_limit,
                        )
                        self._notify_risk_event(event)

                # 保证金率检查（#174：先过量纲门禁，百分数级 mgnRatio 不参与小数阈值比较）
                comparable_margin = self._threshold_comparable_margin_ratio(pos)
                if comparable_margin is not None and comparable_margin >= self._margin_ratio_critical:
                    pos.status = PositionStatus.CRITICAL

                # 清算价格接近
                if pos.liquidation_price > 0 and pos.mark_price > 0:
                    liq_distance = abs(pos.mark_price - pos.liquidation_price) / pos.mark_price
                    if liq_distance < 0.02:  # 2%以内
                        pos.status = PositionStatus.CRITICAL
                        event = RiskEvent(
                            event_type="liquidation_risk",
                            severity=RiskLevel.CRITICAL,
                            symbol=pos.symbol,
                            strategy_name=pos.strategy_name,
                            message=f"Liquidation distance {liq_distance:.2%} < 2%",
                            value=liq_distance,
                            threshold=0.02,
                        )
                        self._notify_risk_event(event)

            except Exception as e:
                logger.debug(f"Position risk check error for {key}: {e}")

    def _calculate_position_health(self, pos: PositionSnapshot) -> float:
        """计算持仓健康评分（0-1）"""
        score = 1.0

        # 亏损扣分（#162/#175：分母改名义口径，与 _check_position_risks 同一把尺）
        notional_base = self._position_notional(pos, basis_price=pos.avg_cost)
        if notional_base > 0:
            loss_pct = abs(pos.unrealized_pnl) / notional_base
            if loss_pct > 0.05:
                score -= 0.3
            elif loss_pct > 0.02:
                score -= 0.15

        # 保证金率扣分（#174：量纲不符时跳过，不能让百分数级 mgnRatio 恒命中 −0.5）
        comparable_margin = self._threshold_comparable_margin_ratio(pos)
        if comparable_margin is not None:
            if comparable_margin >= self._margin_ratio_critical:
                score -= 0.5
            elif comparable_margin >= self._margin_ratio_warning:
                score -= 0.25

        # 清算距离扣分
        if pos.liquidation_price > 0 and pos.mark_price > 0:
            liq_distance = abs(pos.mark_price - pos.liquidation_price) / pos.mark_price
            if liq_distance < 0.01:
                score -= 0.4
            elif liq_distance < 0.03:
                score -= 0.2

        return max(0.0, score)

    async def _check_risk_linkage(self):
        """检查风险联动条件"""
        if self._emergency_reduce:
            return

        # 动态调整
        if self._dynamic_adjust_enabled:
            now = time.time()
            if now - self._last_rebalance_time > self._rebalance_interval:
                await self._dynamic_rebalance()
                self._last_rebalance_time = now

    def _check_flat_drawdown_peak_reset(self, total_eq: float, drawdown: float):
        """空仓回撤的峰值重置（确认制）：连续 confirm_cycles 周期确认"回撤超限且空仓"
        后才重置峰值——确认期内不做减仓调用，避免每周期 EMERGENCY + ERROR 刷屏。
        """
        self._drawdown_flat_streak += 1
        if self._drawdown_flat_streak < self._flat_peak_reset_confirm_cycles:
            logger.warning(
                f"Drawdown {drawdown:.2%} while flat (no positions); "
                f"peak reset confirmation {self._drawdown_flat_streak}/"
                f"{self._flat_peak_reset_confirm_cycles}")
            return
        old_peak = self._peak_equity
        self._peak_equity = total_eq
        self._drawdown_flat_streak = 0
        self._account_risk.drawdown_pct = 0.0
        logger.warning(
            f"Peak equity reset while flat: {old_peak:.2f} -> {total_eq:.2f} "
            f"(drawdown {drawdown:.2%} unactionable — no positions to reduce)")

    async def _trigger_drawdown_reduce(self, drawdown: float):
        """回撤触发减仓 — 实际通过 API 平掉亏损最大的持仓"""
        if self._emergency_reduce:
            return

        self._emergency_reduce = True
        self._emergency_reason = f"drawdown_{drawdown:.2%}"

        logger.warning(
            f"EMERGENCY: Drawdown {drawdown:.2%} triggered position reduction "
            f"({self._drawdown_reduce_pct:.0%})"
        )

        # 按亏损程度排序持仓（亏损最大的在前）；管辖权隔离(复盘): grid 仓由网格自身 SL/TP 管理, 不参与回撤逐档砍仓(24h XRP 被逐档砍光之源)
        # 手动开单白名单同样剔除：本循环按 symbol 遍历全部交易所持仓，无归属判定就会砍到用户的仓
        _filtered_positions = []
        for k, p in self._positions.items():
            if p.strategy_name == "grid":
                continue
            if is_protected_symbol(p.symbol, "回撤逐档减仓"):
                guard_skip_receipt(p.symbol, "回撤逐档减仓")
                continue
            # r117d（#503）：无策略归属的持仓是 sync_from_exchange 收编的外部仓
            # （空/sync/unknown/manual_override）。18:05:10 跟单重新开 ETH，白名单
            # 重保护滞后 32s，本循环（当时 peak 按裸权益记）对跟单仓市价减仓
            # 25.06 张（−1.85 USDT）——归属不明就不是引擎的仓，绝不砍。
            if str(p.strategy_name or "").strip().lower() in NON_ENGINE_STRATEGIES:
                logger.warning(
                    f"[#503] 回撤减仓跳过无策略归属持仓 {p.symbol} "
                    f"(strategy_name={p.strategy_name!r})")
                continue
            _filtered_positions.append((k, p))
        sorted_positions = sorted(
            _filtered_positions,
            key=lambda x: x[1].unrealized_pnl,
        )

        # 减仓亏损最大的持仓（P1-4: 并行下单）
        reduce_count = max(1, int(len(self._positions) * self._drawdown_reduce_pct))
        orders_to_place = []

        for key, pos in sorted_positions[:reduce_count]:
            close_side = "sell" if pos.side == PositionSide.LONG else "buy"
            qty = abs(pos.quantity)
            # P1: 残仓整平——局位或减后剩余名义低于门槛即整仓平掉，杜绝末段碎减市价单死循环
            px = pos.mark_price or 0.0
            floor_usd = self._drawdown_residual_floor_usd
            reduce_qty = qty if px > 0 and (qty * px <= floor_usd or qty * px * (1 - self._drawdown_reduce_pct) < floor_usd) else qty * self._drawdown_reduce_pct
            if reduce_qty <= 0 or not self._okx_client:
                continue
            orders_to_place.append((pos, close_side, reduce_qty))

        if not orders_to_place:
            logger.error("Drawdown reduce FAILED: no positions to reduce")
            self._emergency_reduce = False
            return

        # 并行执行所有减仓订单
        async def place_reduce_order(pos, close_side, reduce_qty):
            """走 `place_reduce_market` 正门：张数口径 + 超额拒发 + 回执判成败（#202）。"""
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._okx_client.place_reduce_market,
                        pos.symbol,
                        close_side,
                        position_contracts=abs(float(pos.quantity)),
                        target_contracts=reduce_qty,
                        leverage=pos.leverage,
                        clOrdId=build_own_clordid(
                            self.config, pos.symbol, tag="dd", strategy=pos.strategy_name),
                        reason="回撤逐档减仓",
                    ),
                    timeout=self._exchange_api_timeout
                )
            except Exception as e:
                logger.error(f"Drawdown reduce order failed for {pos.symbol}: {e}")
                return False
            if not result or result.get("_failed"):
                # 交易所没接单就不算减仓：旧代码不看回执，拒单也记 closed 并发 RiskEvent
                logger.error(
                    f"Drawdown reduce not executed for {pos.symbol}: "
                    f"sCode={(result or {}).get('sCode') or 'None'} "
                    f"sMsg={(result or {}).get('sMsg') or ''}"
                )
                return False
            logger.warning(
                f"Drawdown reduce: closed {pos.symbol} {close_side} "
                f"qty={reduce_qty:.4f} (loss={pos.unrealized_pnl:.4f}) "
                f"ordId={((result.get('data') or [{}])[0] or {}).get('ordId', '')}"
            )
            event = RiskEvent(
                event_type="drawdown_reduce",
                severity=RiskLevel.HIGH,
                symbol=pos.symbol,
                strategy_name=pos.strategy_name,
                message=f"Drawdown reduce: closed {pos.symbol} {close_side} qty={reduce_qty:.4f}",
                action_taken="reduce_position",
            )
            self._notify_risk_event(event)
            return True

        results = await asyncio.gather(
            *(place_reduce_order(pos, side, qty) for pos, side, qty in orders_to_place),
            return_exceptions=True
        )

        closed = sum(1 for r in results if r is True)
        if closed > 0:
            logger.warning(f"Drawdown reduce completed: {closed}/{reduce_count} positions reduced")
        else:
            logger.error("Drawdown reduce FAILED: no positions were closed")

        self._emergency_reduce = False

    # ═══════════════════════════════════════════════════════════════
    # 动态调整
    async def _dynamic_rebalance(self):
        """动态仓位再平衡"""
        if not self._dynamic_adjust_enabled:
            return

        logger.debug("Dynamic position rebalance check...")

        # 检查持仓数量限制
        if len(self._positions) > self._max_total_positions:
            logger.warning(
                f"Position count {len(self._positions)} > max {self._max_total_positions}"
            )

        # 检查单币种持仓数量
        for symbol, keys in self._positions_by_symbol.items():
            if len(keys) > self._max_positions_per_symbol:
                logger.warning(
                    f"Symbol {symbol} has {len(keys)} positions > max {self._max_positions_per_symbol}"
                )

        # 检查单策略持仓数量
        for strategy, keys in self._positions_by_strategy.items():
            if len(keys) > self._max_positions_per_strategy:
                logger.warning(
                    f"Strategy {strategy} has {len(keys)} positions > max {self._max_positions_per_strategy}"
                )

        # 清理无策略关联的持仓
        orphaned = []
        for key, pos in self._positions.items():
            if not pos.strategy_name:
                orphaned.append(key)
        if orphaned:
            logger.info(f"Found {len(orphaned)} orphaned positions without strategy tag")

    # ═══════════════════════════════════════════════════════════════
    # 状态持久化
    # ═══════════════════════════════════════════════════════════════

    async def _persist_loop(self):
        """持久化循环（P1-7: 文件I/O隔离到线程池）"""
        while self._running:
            try:
                await asyncio.sleep(self._save_interval)
                if time.time() - self._last_save_time > self._save_interval:
                    await asyncio.wait_for(
                        asyncio.to_thread(self._save_state),
                        timeout=self._file_io_timeout
                    )
                    self._last_save_time = time.time()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Persist loop error: {e}")

    def _save_state(self):
        """保存仓位状态到文件"""
        try:
            os.makedirs(self._persist_dir, exist_ok=True)

            state = {
                "positions": {
                    key: {
                        "symbol": pos.symbol,
                        "side": pos.side.value,
                        "quantity": pos.quantity,
                        "avg_cost": pos.avg_cost,
                        "mark_price": pos.mark_price,
                        "unrealized_pnl": pos.unrealized_pnl,
                        "realized_pnl": pos.realized_pnl,
                        "margin": pos.margin,
                        "leverage": pos.leverage,
                        "notional_usd": pos.notional_usd,
                        "liquidation_price": pos.liquidation_price,
                        "margin_ratio": pos.margin_ratio,
                        "strategy_name": pos.strategy_name,
                        "entry_time": pos.entry_time,
                        "status": pos.status.value,
                        "health_score": pos.health_score,
                        "tags": pos.tags,
                    }
                    for key, pos in self._positions.items()
                },
                "account_risk": {
                    "total_equity": self._account_risk.total_equity,
                    "available_balance": self._account_risk.available_balance,
                    "used_margin": self._account_risk.used_margin,
                    "margin_ratio": self._account_risk.margin_ratio,
                    "unrealized_pnl": self._account_risk.unrealized_pnl,
                    "drawdown_pct": self._account_risk.drawdown_pct,
                    "risk_level": self._account_risk.risk_level.value,
                    "position_count": self._account_risk.position_count,
                },
                "peak_equity": self._peak_equity,
                "drawdown_high_since": self._drawdown_high_since,
                "timestamp": datetime.now().isoformat(),
            }

            # P1-3: 原子写入 — 先写临时文件，再原子替换，防止写入中途崩溃导致持仓状态损坏
            tmp_file = self._persist_file + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, ensure_ascii=False)
            os.replace(tmp_file, self._persist_file)

            logger.debug(f"Position state saved: {len(self._positions)} positions")

        except Exception as e:
            logger.error(f"Failed to save position state: {e}")
            if self._alert_manager:
                try:
                    import asyncio
                    asyncio.create_task(self._alert_manager.send_alert(
                        alert_type="system_error",
                        message=f"持仓状态持久化失败（可能导致重启后仓位丢失）: {e}",
                        severity="WARNING",
                        symbol="SYSTEM",
                        metadata={"error": str(e)},
                    ))
                except Exception:
                    pass

    def _restore_state(self):
        """从文件恢复仓位状态"""
        try:
            if not os.path.exists(self._persist_file):
                return

            with open(self._persist_file, "r", encoding="utf-8") as f:
                state = json.load(f)

            positions_data = state.get("positions", {})
            account_data = state.get("account_risk", {})

            self._peak_equity = state.get("peak_equity", 0.0)
            self._drawdown_high_since = state.get("drawdown_high_since", 0.0)

            for key, data in positions_data.items():
                try:
                    pos = PositionSnapshot(
                        symbol=data["symbol"],
                        side=PositionSide(data["side"]),
                        quantity=data["quantity"],
                        avg_cost=data["avg_cost"],
                        mark_price=data["mark_price"],
                        unrealized_pnl=data["unrealized_pnl"],
                        realized_pnl=data.get("realized_pnl", 0.0),
                        margin=data.get("margin", 0.0),
                        leverage=data.get("leverage", 1),
                        notional_usd=data.get("notional_usd", 0.0),
                        liquidation_price=data.get("liquidation_price", 0.0),
                        margin_ratio=data.get("margin_ratio", 0.0),
                        strategy_name=data.get("strategy_name", ""),
                        entry_time=data.get("entry_time", 0.0),
                        status=PositionStatus(data.get("status", "active")),
                        health_score=data.get("health_score", 1.0),
                        tags=data.get("tags", []),
                    )
                    self._positions[key] = pos
                    if pos.strategy_name:
                        self._positions_by_strategy[pos.strategy_name].append(key)
                    self._positions_by_symbol[pos.symbol].append(key)
                except Exception as e:
                    logger.debug(f"Failed to restore position {key}: {e}")

            if account_data:
                self._account_risk = AccountRiskSnapshot(
                    total_equity=account_data.get("total_equity", 0.0),
                    available_balance=account_data.get("available_balance", 0.0),
                    used_margin=account_data.get("used_margin", 0.0),
                    margin_ratio=account_data.get("margin_ratio", 0.0),
                    unrealized_pnl=account_data.get("unrealized_pnl", 0.0),
                    drawdown_pct=account_data.get("drawdown_pct", 0.0),
                    risk_level=RiskLevel(account_data.get("risk_level", "normal")),
                    position_count=account_data.get("position_count", 0),
                )

            logger.info(
                f"Position state restored: {len(self._positions)} positions, "
                f"peak_equity={self._peak_equity:.2f}"
            )

        except Exception as e:
            logger.error(f"Failed to restore position state: {e}")

    # ═══════════════════════════════════════════════════════════════
    # 查询接口
    # ═══════════════════════════════════════════════════════════════

    def get_position(self, symbol: str, side: str = "long") -> Optional[PositionSnapshot]:
        """获取指定持仓"""
        key = f"{symbol}:{side}"
        return self._positions.get(key)

    def get_all_positions(self) -> List[PositionSnapshot]:
        """获取所有持仓"""
        return list(self._positions.values())

    def get_positions_by_symbol(self, symbol: str) -> List[PositionSnapshot]:
        """获取指定币种的所有持仓"""
        keys = self._positions_by_symbol.get(symbol, [])
        return [self._positions[k] for k in keys if k in self._positions]

    def get_positions_by_strategy(self, strategy_name: str) -> List[PositionSnapshot]:
        """获取指定策略的所有持仓"""
        keys = self._positions_by_strategy.get(strategy_name, [])
        return [self._positions[k] for k in keys if k in self._positions]

    def get_strategy_used_margin(self, strategy_name: str) -> float:
        """R16: 获取指定策略已使用的保证金总额"""
        return sum(p.margin for p in self.get_positions_by_strategy(strategy_name))

    def get_account_risk(self) -> AccountRiskSnapshot:
        """获取账户风险快照"""
        return self._account_risk

    def is_data_stale(self) -> bool:
        """持仓数据是否过期（解析失败后未成功同步）"""
        return self._data_stale

    def get_risk_events(self, limit: int = 50) -> List[RiskEvent]:
        """获取最近的风险事件"""
        return self._risk_events[-limit:]

    def get_total_exposure(self) -> float:
        """获取总风险敞口（#162：名义口径，与 #153 的 risk_monitor 一致）"""
        return sum(
            self._position_notional(pos)
            for pos in self._positions.values()
        )

    def get_position_count(self) -> int:
        """获取当前持仓数量"""
        return len(self._positions)

    def is_emergency(self) -> bool:
        """是否处于紧急状态"""
        return self._emergency_reduce

    def get_stats(self) -> Dict[str, Any]:
        """获取仓位管理统计"""
        positions = self.get_all_positions()
        total_pnl = sum(p.unrealized_pnl for p in positions)
        total_margin = sum(p.margin for p in positions)

        healthy = sum(1 for p in positions if p.health_score >= 0.7)
        warning = sum(1 for p in positions if 0.4 <= p.health_score < 0.7)
        critical = sum(1 for p in positions if p.health_score < 0.4)

        return {
            "total_positions": len(positions),
            "total_exposure": self.get_total_exposure(),
            "total_unrealized_pnl": round(total_pnl, 4),
            "total_margin": round(total_margin, 4),
            "account_risk": {
                "total_equity": round(self._account_risk.total_equity, 2),
                "margin_ratio": round(self._account_risk.margin_ratio, 4),
                "drawdown_pct": round(self._account_risk.drawdown_pct, 4),
                "risk_level": self._account_risk.risk_level.value,
            },
            "health": {
                "healthy": healthy,
                "warning": warning,
                "critical": critical,
            },
            "emergency_reduce": self._emergency_reduce,
            "risk_events_today": len([
                e for e in self._risk_events
                if e.timestamp > time.time() - 86400
            ]),
            "timestamp": datetime.now().isoformat(),
        }

    def set_position_strategy(self, symbol: str, side: str, strategy_name: str):
        """设置持仓的策略关联"""
        key = f"{symbol}:{side}"
        if key in self._positions:
            self._positions[key].strategy_name = strategy_name
            if key not in self._positions_by_strategy[strategy_name]:
                self._positions_by_strategy[strategy_name].append(key)

    def _resolve_position_strategy(self, symbol: str, side: str) -> str:
        """#86：引擎自建仓在 REST 同步里拿不到 strategy_name，按 symbol+side 回查本地
        trade_records(status='open') 取最近一条真实策略归属；手动/外部仓无真实策略行 →
        返回 ""（保持空，不进 R16 共持上限）。"""
        if self._sqlite_storage is None:
            return ""
        try:
            records = self._sqlite_storage.get_all_open_records(symbol) or []
        except Exception as e:
            logger.debug(f"Position strategy lookup failed for {symbol}: {e}")
            return ""
        side = str(side).lower()
        for rec in records:
            raw = str(rec.get("strategy_name") or "").strip().lower()
            if raw in ("", "sync", "unknown"):
                continue
            if str(rec.get("side") or "").lower() == side:
                return raw
        return ""

    def set_position_entry_time(self, symbol: str, side: str, entry_time: float):
        """设置持仓入场时间"""
        key = f"{symbol}:{side}"
        if key in self._positions:
            self._positions[key].entry_time = entry_time

    def remove_position(self, symbol: str, side: str):
        """移除持仓记录"""
        key = f"{symbol}:{side}"
        if key in self._positions:
            pos = self._positions.pop(key)
            if pos.strategy_name:
                self._positions_by_strategy[pos.strategy_name] = [
                    k for k in self._positions_by_strategy[pos.strategy_name]
                    if k != key
                ]
            self._positions_by_symbol[symbol] = [
                k for k in self._positions_by_symbol[symbol]
                if k != key
            ]
            self._notify_position_change()

    # ═══════════════════════════════════════════════════════════════
    # 生产级跨策略协调 (v2.0)
    # ═══════════════════════════════════════════════════════════════

    def detect_cross_strategy_conflicts(self) -> List[Dict[str, Any]]:
        """检测跨策略持仓冲突
        
        冲突类型：
        - 同币种多策略同向持仓（保证金浪费）
        - 同币种多策略反向持仓（对冲风险）
        - 单策略持仓超限
        """
        conflicts = []

        # 检查同币种多策略持仓
        for symbol, keys in self._positions_by_symbol.items():
            if len(keys) <= 1:
                continue

            positions = [self._positions[k] for k in keys if k in self._positions]
            if len(positions) <= 1:
                continue

            # 按方向分组
            long_positions = [p for p in positions if p.side == PositionSide.LONG]
            short_positions = [p for p in positions if p.side == PositionSide.SHORT]

            # 同方向多策略持仓 —— 保证金效率低
            if len(long_positions) > 1:
                strategies = list(set(p.strategy_name for p in long_positions))
                total_exposure = sum(self._position_notional(p) for p in long_positions)
                conflicts.append({
                    "type": "same_direction_duplicate",
                    "severity": "warning",
                    "symbol": symbol,
                    "direction": "long",
                    "strategies": strategies,
                    "position_count": len(long_positions),
                    "total_exposure": round(total_exposure, 2),
                    "total_margin": round(sum(p.margin for p in long_positions), 2),
                    "suggestion": "Consider consolidating into single strategy or reducing total exposure",
                })

            if len(short_positions) > 1:
                strategies = list(set(p.strategy_name for p in short_positions))
                total_exposure = sum(self._position_notional(p) for p in short_positions)
                conflicts.append({
                    "type": "same_direction_duplicate",
                    "severity": "warning",
                    "symbol": symbol,
                    "direction": "short",
                    "strategies": strategies,
                    "position_count": len(short_positions),
                    "total_exposure": round(total_exposure, 2),
                    "total_margin": round(sum(p.margin for p in short_positions), 2),
                    "suggestion": "Consider consolidating into single strategy or reducing total exposure",
                })

            # 反向持仓 —— 对冲浪费
            if long_positions and short_positions:
                long_strategies = list(set(p.strategy_name for p in long_positions))
                short_strategies = list(set(p.strategy_name for p in short_positions))
                long_exposure = sum(self._position_notional(p) for p in long_positions)
                short_exposure = sum(self._position_notional(p) for p in short_positions)
                net_exposure = long_exposure - short_exposure
                conflicts.append({
                    "type": "hedging_conflict",
                    "severity": "critical",
                    "symbol": symbol,
                    "long_strategies": long_strategies,
                    "short_strategies": short_strategies,
                    "long_exposure": round(long_exposure, 2),
                    "short_exposure": round(short_exposure, 2),
                    "net_exposure": round(net_exposure, 2),
                    "wasted_margin": round(
                        sum(p.margin for p in long_positions + short_positions), 2
                    ),
                    "suggestion": f"Net exposure {net_exposure:.2f} USDT — close offsetting positions to free margin",
                })

        # 检查单策略持仓超限
        for strategy, keys in self._positions_by_strategy.items():
            if len(keys) > self._max_positions_per_strategy:
                positions = [self._positions[k] for k in keys if k in self._positions]
                symbols = [p.symbol for p in positions]
                total_exposure = sum(self._position_notional(p) for p in positions)
                conflicts.append({
                    "type": "strategy_limit_exceeded",
                    "severity": "warning",
                    "strategy": strategy,
                    "position_count": len(positions),
                    "max_allowed": self._max_positions_per_strategy,
                    "symbols": symbols,
                    "total_exposure": round(total_exposure, 2),
                    "suggestion": f"Reduce positions from {len(positions)} to {self._max_positions_per_strategy}",
                })

        return conflicts

    def would_create_cross_strategy_duplicate(
        self, symbol: str, side: str, strategy_name: str
    ) -> tuple:
        """检查新开仓是否会造成跨策略同币种同方向重复持仓超限。

        R2: 软阻断 — 允许最多 max_co_hold_strategies 个策略共同持有同 symbol+direction，
        超过上限才拒绝。避免先到先得导致其他策略资金完全闲置。

        返回 (allowed: bool, reason: str)。
        """
        try:
            target_side = PositionSide.LONG if side in ("long", "buy") else PositionSide.SHORT
        except (ValueError, TypeError):
            return True, ""

        keys = self._positions_by_symbol.get(symbol, [])
        if not keys:
            return True, ""

        co_holding_strategies = set()
        for key in keys:
            pos = self._positions.get(key)
            if pos is None:
                continue
            if pos.side != target_side:
                continue
            if pos.strategy_name == strategy_name:
                continue
            if not pos.strategy_name:
                continue
            co_holding_strategies.add(pos.strategy_name)

        if len(co_holding_strategies) >= self._max_co_hold_strategies:
            others = ", ".join(sorted(co_holding_strategies))
            return False, (
                f"{symbol} {side} already held by [{others}] "
                f"({len(co_holding_strategies)}/{self._max_co_hold_strategies} co-hold limit), "
                f"cross-strategy duplicate blocked"
            )

        return True, ""

    def get_position_concentration(self) -> Dict[str, Any]:
        """获取持仓集中度分析
        
        Returns:
            concentration: 按币种和策略的集中度指标
        """
        if not self._positions:
            return {
                "concentration": {},
                "hhi": 0.0,
                "top_symbols": [],
                "risk_level": "normal",
            }

        total_exposure = sum(
            self._position_notional(p) for p in self._positions.values()
        )
        if total_exposure <= 0:
            return {
                "concentration": {},
                "hhi": 0.0,
                "top_symbols": [],
                "risk_level": "normal",
            }

        # 按币种计算集中度
        symbol_exposure = {}
        for symbol, keys in self._positions_by_symbol.items():
            exposure = sum(
                self._position_notional(self._positions[k])
                for k in keys if k in self._positions
            )
            symbol_exposure[symbol] = exposure

        # HHI (Herfindahl-Hirschman Index) 集中度指数
        hhi = sum(
            (exp / total_exposure) ** 2
            for exp in symbol_exposure.values()
        )

        # 按策略计算集中度
        strategy_exposure = {}
        for strategy, keys in self._positions_by_strategy.items():
            exposure = sum(
                self._position_notional(self._positions[k])
                for k in keys if k in self._positions
            )
            strategy_exposure[strategy] = exposure

        # 排序
        top_symbols = sorted(
            symbol_exposure.items(), key=lambda x: x[1], reverse=True
        )[:3]

        # 风险判断
        if hhi > 0.5:
            risk_level = "critical"
        elif hhi > 0.3:
            risk_level = "high"
        elif hhi > 0.15:
            risk_level = "elevated"
        else:
            risk_level = "normal"

        return {
            "concentration": {
                "by_symbol": {
                    s: round(e / total_exposure, 4)
                    for s, e in symbol_exposure.items()
                },
                "by_strategy": {
                    s: round(e / total_exposure, 4)
                    for s, e in strategy_exposure.items()
                },
            },
            "hhi": round(hhi, 4),
            "top_symbols": [
                {"symbol": s, "exposure": round(e, 2), "pct": round(e / total_exposure, 4)}
                for s, e in top_symbols
            ],
            "risk_level": risk_level,
            "total_exposure": round(total_exposure, 2),
            "symbol_count": len(symbol_exposure),
            "strategy_count": len(strategy_exposure),
        }

    def get_optimal_position_close_order(self, target_exposure_reduction: float) -> List[Dict[str, Any]]:
        """生成最优减仓顺序 —— 按亏损程度和风险评分排序
        
        Args:
            target_exposure_reduction: 目标减少的风险敞口（USDT）
        
        Returns:
            按优先级排序的减仓建议列表
        """
        if not self._positions:
            return []

        # 计算每个持仓的优先级评分
        scored_positions = []
        for key, pos in self._positions.items():
            exposure = self._position_notional(pos)  # #162：名义口径
            if exposure <= 0:
                continue

            # 评分因素：
            # 1. 亏损越大越优先减仓（权重 0.4）
            # 2. 健康评分越低越优先（权重 0.3）
            # 3. 保证金占用越高越优先（权重 0.2）
            # 4. 清算距离越近越优先（权重 0.1）

            loss_score = 0.0
            if exposure > 0:  # #162/#175：亏损率分母用名义，不用「张数 × 均价」
                loss_pct = abs(pos.unrealized_pnl) / exposure
                loss_score = min(loss_pct * 10, 1.0)  # 10%亏损 = 满分

            health_score = 1.0 - pos.health_score

            margin_score = pos.margin / max(self._account_risk.total_equity, 1.0)

            liq_score = 0.0
            if pos.liquidation_price > 0 and pos.mark_price > 0:
                liq_dist = abs(pos.mark_price - pos.liquidation_price) / pos.mark_price
                liq_score = max(0, 1.0 - liq_dist * 20)  # 5%距离 = 满分

            priority = (
                loss_score * 0.4
                + health_score * 0.3
                + margin_score * 0.2
                + liq_score * 0.1
            )

            scored_positions.append({
                "symbol": pos.symbol,
                "side": pos.side.value,
                "strategy": pos.strategy_name,
                "exposure": round(exposure, 2),
                "unrealized_pnl": round(pos.unrealized_pnl, 4),
                "health_score": round(pos.health_score, 2),
                "margin": round(pos.margin, 2),
                "liquidation_price": pos.liquidation_price,
                "priority": round(priority, 4),
            })

        # 按优先级降序排序
        scored_positions.sort(key=lambda x: x["priority"], reverse=True)

        # 选择足够的持仓来达到目标减仓量
        result = []
        cumulative = 0.0
        for pos in scored_positions:
            result.append(pos)
            cumulative += pos["exposure"]
            if cumulative >= target_exposure_reduction:
                break

        return result