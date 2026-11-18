"""长线持仓闸门：把趋势模式机接进「强制落袋」链路，防止盈利底仓被时间/锁利清光。

背景（实盘真账本，2026-11）：同一批标的被网格与利润锁在 24h 内来回买卖数十次
（XRP 网格 84 次往返 −24.27 USDT），每笔按全额名义计的往返成本 ≈ 0.14%。趋势刚起来
就被自家「时间止盈 / 紧追踪全平 / 时间衰减退出」拆掉底仓，随后要么高价回补、要么永久
踏空——这正是「被市场持续收割」的平仓侧结构缺口。#45/#46 已把开仓侧门禁接到真账本并
真正阻断，本模块补上另一半：**强趋势里的盈利底仓不被强制落袋，落袋只释放非底仓部分**。

判定复用 `SpotTrendHoldPolicy` 的模式机（同一份 ADX/DI 口径、同样的升档连续确认/降档
立即生效），因此不引入第二套趋势定义；模式为 `PERSISTENT` 才可能压制强制落袋。

安全边界（不可让渡）：
- 永不压制止损：闸门只挂在调用方的「强制落袋 / 时间退出 / 锁利全平」分支之前，
  真实止损分支与 `_trigger_stop_loss` 的风险路径不经过本闸门。
- 只保护顺势方向：`PERSISTENT` 的语义是强**上升**趋势，故仅对多头生效；空头与趋势
  对立，强制落袋本身就是保护，一律放行。
- 要求浮盈：`pnl_pct < require_profit` 一律放行——「持有亏损仓等趋势」是双倍风险。
- 数据缺失 / 引擎未注入 / 内部异常 → 中性放行（按原逻辑落袋），绝不因数据问题锁死退出。
- 释放比例低于 `min_release_ratio` 时整笔跳过：为几个尘埃单位付一次全额往返成本，
  本身就是被收割。
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from loguru import logger

from services import long_hold_floor_store as _floor_store
from services.spot_trend_hold import (
    HoldMode,
    SpotTrendHoldPolicy,
    TrendHoldDecision,
    TrendHoldThresholds,
)

SCOPE_PROFIT_LOCK = "profit_lock"    # 调度器利润锁梯度（partial / trailing full）
SCOPE_TIME_EXIT = "time_exit"        # 网格策略层时间止盈 / 时间衰减退出

_DEFAULT_VETO_LOG_INTERVAL = 60.0


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _normalize_side(side: Any) -> str:
    raw = str(side or "").lower()
    if raw in ("buy", "long"):
        return "long"
    if raw in ("sell", "short"):
        return "short"
    return raw


def _clamp_ratio(value: Any) -> float:
    """请求释放比例 → (0, 1]；非法/非正按「整仓」理解（保守：交由闸门裁剪）。"""
    ratio = _to_float(value, 1.0)
    if ratio <= 0.0:
        return 1.0
    return min(1.0, ratio)


@dataclass(frozen=True)
class LongHoldConfig:
    """`anti_harvest.long_hold` 的构造期快照（运行期每次判定仍会热读同一配置字典）。"""

    enabled: bool = True
    require_profit: float = 0.0
    min_release_ratio: float = 0.05
    apply_to_profit_lock: bool = True
    apply_to_time_exit: bool = True
    core_floor_ttl_sec: float = 86400.0
    veto_log_interval_sec: float = _DEFAULT_VETO_LOG_INTERVAL
    thresholds: TrendHoldThresholds = field(default_factory=TrendHoldThresholds)

    @classmethod
    def from_config(cls, cfg: Optional[Dict[str, Any]]) -> "LongHoldConfig":
        cfg = cfg or {}
        return cls(
            enabled=bool(cfg.get("enabled", True)),
            require_profit=_to_float(cfg.get("require_profit"), 0.0),
            min_release_ratio=min(1.0, max(0.0, _to_float(cfg.get("min_release_ratio"), 0.05))),
            apply_to_profit_lock=bool(cfg.get("apply_to_profit_lock", True)),
            apply_to_time_exit=bool(cfg.get("apply_to_time_exit", True)),
            core_floor_ttl_sec=max(60.0, _to_float(cfg.get("core_floor_ttl_sec"), 86400.0)),
            veto_log_interval_sec=max(
                0.0, _to_float(cfg.get("veto_log_interval_sec"), _DEFAULT_VETO_LOG_INTERVAL)
            ),
            thresholds=TrendHoldThresholds.from_config(cfg),
        )


@dataclass(frozen=True)
class HoldVerdict:
    """一次强制落袋的放行/压制判定。`suppress=True` 表示这笔平仓不该发生。"""

    suppress: bool
    allowed_ratio: float
    requested_ratio: float
    reason: str
    mode: HoldMode = HoldMode.HARVEST
    trend_score: float = 0.0
    core_ratio: float = 0.0
    symbol: str = ""
    scope: str = ""

    @property
    def clamped(self) -> bool:
        """放行但被裁剪（只允许释放非底仓的一部分）。"""
        return (not self.suppress) and self.allowed_ratio < self.requested_ratio - 1e-12

    def released_quantity(self, size: Any) -> float:
        """按判定后的比例换算应平仓数量（压制时为 0；换算不过就报 0，绝不猜一个数量）。"""
        if self.suppress:
            return 0.0
        try:
            ratio = min(1.0, max(0.0, float(self.allowed_ratio)))
            base = float(size) * ratio
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(base) or base <= 0:
            return 0.0
        return base


RELEASE_ALL = HoldVerdict(
    suppress=False, allowed_ratio=1.0, requested_ratio=1.0, reason="bypass",
)


def release_verdict(requested_ratio: Any = 1.0, *, symbol: str = "", scope: str = "",
                    reason: str = "bypass") -> HoldVerdict:
    """按调用方请求的比例放行。

    停用/异常/fail-open 路径必须保持原有动作幅度——把「部分落袋」放大成「整仓落袋」
    是比不压制更糟的失败模式，因此这里绝不返回写死的 1.0。
    """
    ratio = _clamp_ratio(requested_ratio)
    return HoldVerdict(
        suppress=False, allowed_ratio=ratio, requested_ratio=ratio,
        reason=reason, symbol=symbol, scope=scope,
    )


def long_hold_block(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """热读 `anti_harvest.long_hold`；`anti_harvest.enabled=false` 视为总停用。"""
    anti = (config or {}).get("anti_harvest", {}) or {}
    if not anti.get("enabled", True):
        return {}
    block = anti.get("long_hold", {}) or {}
    return block if isinstance(block, dict) else {}


class LongHoldGuard:
    """趋势底仓保留闸门（纯判定层：行情明细由调用方传入，不触碰交易所与数据库）。

    底仓下限 `_core_floor` 按 `symbol:side` 记忆「本轮守仓时锁住的持仓量」，因此同一笔
    持仓不会被逐轮减半式蚕食：释放一次后剩余量即等于下限，之后整笔压制，直到趋势降档
    或持仓规模增大（新仓/加仓）才按新的规模重设下限。
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 cfg: Optional[Dict[str, Any]] = None):
        self._config = config if isinstance(config, dict) else {}
        self._init_block = cfg if isinstance(cfg, dict) else None
        self.settings = LongHoldConfig.from_config(
            cfg if cfg is not None else long_hold_block(self._config)
        )
        self.policy = SpotTrendHoldPolicy(
            thresholds=self.settings.thresholds, enabled=self.settings.enabled,
        )
        self._last_veto_log_ts: Dict[str, float] = {}
        self._core_floor: Dict[str, float] = {}
        self._core_floor_ts: Dict[str, float] = {}

    # ==================== 主入口 ====================

    def verdict(
        self,
        symbol: str,
        *,
        trend_detail: Optional[Dict[str, Any]] = None,
        regime: Optional[Dict[str, Any]] = None,
        pnl_pct: Any = 0.0,
        requested_ratio: Any = 1.0,
        scope: str = SCOPE_PROFIT_LOCK,
        position_side: str = "long",
        position_size: Any = None,
    ) -> HoldVerdict:
        """该笔强制落袋能否执行；任何不可信输入一律放行（失败绝不锁死退出）。"""
        try:
            return self._verdict(symbol, trend_detail=trend_detail, regime=regime, pnl_pct=pnl_pct,
                                 requested_ratio=requested_ratio, scope=scope,
                                 position_side=position_side, position_size=position_size)
        except Exception as exc:  # pragma: no cover - 防御性兜底
            logger.debug(f"[LONG_HOLD] verdict failed for {symbol}: {exc}, releasing")
            return release_verdict(requested_ratio, symbol=symbol, scope=scope, reason="verdict_error")

    def _live_block(self) -> Dict[str, Any]:
        """热读配置（kill switch 即时生效）；显式注入的 cfg 块作为回退来源。"""
        block = long_hold_block(self._config)
        if not block and self._init_block:
            block = self._init_block
        return block

    def _verdict(self, symbol: str, *, trend_detail: Optional[Dict[str, Any]],
                 regime: Optional[Dict[str, Any]], pnl_pct: Any, requested_ratio: Any,
                 scope: str, position_side: str, position_size: Any) -> HoldVerdict:
        block = self._live_block()
        settings = self.settings
        if not bool(block.get("enabled", settings.enabled) if block else False):
            return release_verdict(requested_ratio, symbol=symbol, scope=scope, reason="disabled")

        if scope not in (SCOPE_PROFIT_LOCK, SCOPE_TIME_EXIT):
            return self._release(symbol, scope, _clamp_ratio(requested_ratio), "unknown_scope")
        scope_key = {"profit_lock": "apply_to_profit_lock", "time_exit": "apply_to_time_exit"}[scope]
        if not bool(block.get(scope_key, getattr(settings, scope_key, True))):
            return self._release(symbol, scope, _clamp_ratio(requested_ratio), f"scope_{scope}_off")

        require_profit = _to_float(block.get("require_profit", settings.require_profit), 0.0)
        min_release = min(1.0, max(0.0, _to_float(
            block.get("min_release_ratio", settings.min_release_ratio), 0.05)))

        requested = _clamp_ratio(requested_ratio)
        side = _normalize_side(position_side)
        # 空头与「强上升趋势」判定对立：此时强制落袋本身就是保护，不施加任何压制
        if side != "long":
            return self._release(symbol, scope, requested, "short_side_released")

        decision: TrendHoldDecision = self.policy.decide(symbol, trend_detail, regime)
        if decision.mode is not HoldMode.PERSISTENT:
            self._core_floor.pop(f"{symbol}:{side}", None)
            self._core_floor_ts.pop(f"{symbol}:{side}", None)
            return self._release(symbol, scope, requested, decision.reason or f"mode_{decision.mode.value}",
                                 mode=decision.mode, trend_score=decision.trend_score)

        profit = _to_float(pnl_pct, float("nan"))
        if not math.isfinite(profit) or profit < require_profit:
            # 浮亏/无浮盈：绝不「持有亏损仓等趋势」，按原逻辑退出
            return self._release(symbol, scope, requested, "not_in_profit",
                                 mode=decision.mode, trend_score=decision.trend_score,
                                 core_ratio=decision.core_ratio)

        core = min(1.0, max(0.0, _to_float(decision.core_ratio, 0.0)))
        size = _to_float(position_size, 0.0)
        if size > 0.0:
            key = f"{symbol}:{side}"
            floor = self._live_floor(key, size, now=time.time(),
                                     ttl=_to_float(block.get("core_floor_ttl_sec",
                                                              settings.core_floor_ttl_sec), 86400.0))
            if size > floor:
                # 新仓/加仓：按当前规模重设底仓下限（已守住的存量不再重复释放）
                floor = size * core
                self._core_floor[key] = floor
                self._core_floor_ts[key] = time.time()
            allowed = min(requested, max(0.0, (size - floor) / size))
        else:
            allowed = min(requested, max(0.0, 1.0 - core))

        if scope == SCOPE_TIME_EXIT and allowed < requested:
            # 网格层的时间/衰减退出是整仓动作，表达不了「只卖一半」：要么按原逻辑退出，
            # 要么守住底仓不动（部分释放由利润锁链路负责）
            allowed = 0.0

        if allowed < min_release:
            # 可释放部分小到不值得付一次全额往返成本 → 整笔跳过
            return HoldVerdict(
                suppress=True, allowed_ratio=0.0, requested_ratio=requested,
                reason=f"persistent_hold_core({core:.2f})",
                mode=decision.mode, trend_score=decision.trend_score,
                core_ratio=core, symbol=symbol, scope=scope,
            )
        return HoldVerdict(
            suppress=False, allowed_ratio=allowed, requested_ratio=requested,
            reason=f"persistent_hold_release({core:.2f})",
            mode=decision.mode, trend_score=decision.trend_score,
            core_ratio=core, symbol=symbol, scope=scope,
        )

    def _live_floor(self, key: str, size: float, *, now: float, ttl: float) -> float:
        """底仓下限读数；超时即视为过期（防止「平掉后回补的小仓」被陈旧下限长期锁死）。"""
        floor = self._core_floor.get(key, 0.0)
        if floor <= 0.0:
            return 0.0
        if ttl > 0 and now - self._core_floor_ts.get(key, 0.0) > ttl:
            self._core_floor.pop(key, None)
            self._core_floor_ts.pop(key, None)
            logger.debug(f"[LONG_HOLD] core floor expired for {key} (ttl={ttl:.0f}s)")
            return 0.0
        return min(floor, size)

    def core_floor_of(self, symbol: str, position_side: str = "long") -> float:
        """当前守住的底仓数量（无记录 0.0，供 Dashboard/测试断言）。"""
        return float(self._core_floor.get(f"{symbol}:{_normalize_side(position_side)}", 0.0))

    def prune(self, active_keys: set) -> None:
        """清理已平仓/消失持仓的底仓下限，防止残留把新开仓误判成「已守住」。"""
        for key in list(self._core_floor.keys()):
            if key not in active_keys:
                self._core_floor.pop(key, None)
                self._core_floor_ts.pop(key, None)

    @staticmethod
    def _release(symbol: str, scope: str, requested: float, reason: str, *,
                 mode: HoldMode = HoldMode.HARVEST, trend_score: float = 0.0,
                 core_ratio: float = 0.0) -> HoldVerdict:
        ratio = _clamp_ratio(requested)
        return HoldVerdict(
            suppress=False, allowed_ratio=ratio, requested_ratio=ratio,
            reason=reason, mode=mode, trend_score=trend_score,
            core_ratio=core_ratio, symbol=symbol, scope=scope,
        )

    # ==================== 留痕 ====================

    def log_verdict(self, verdict: HoldVerdict, *, context: str = "") -> bool:
        """压制/裁剪留痕，按 symbol+scope+reason 限速，避免每 tick 刷屏。"""
        if not (verdict.suppress or verdict.clamped):
            return False
        interval = self.settings.veto_log_interval_sec
        key = f"{verdict.symbol}:{verdict.scope}:{verdict.reason}"
        now = time.time()
        if interval > 0 and now - self._last_veto_log_ts.get(key, 0.0) < interval:
            return False
        self._last_veto_log_ts[key] = now
        action = "suppress" if verdict.suppress else "clamp"
        logger.warning(
            f"[LONG_HOLD] {action} {verdict.symbol} [{verdict.scope}] {context}: "
            f"reason={verdict.reason}, mode={verdict.mode.value}, "
            f"trend={verdict.trend_score:+.3f}, core={verdict.core_ratio:.0%}, "
            f"requested={verdict.requested_ratio:.0%}, allowed={verdict.allowed_ratio:.0%}"
        )
        return True

    # ==================== 状态持久化（与 spot_grid 同一语义） ====================

    def collect_state(self) -> Dict[str, Any]:
        state = self.policy.collect_state()
        state["core_floor"] = dict(self._core_floor)
        state["core_floor_ts"] = dict(self._core_floor_ts)
        return state

    def restore_state(self, state: Optional[Dict[str, Any]]) -> None:
        self.policy.restore_state(state)
        if isinstance(state, dict):
            floors = state.get("core_floor")
            stamps = state.get("core_floor_ts") if isinstance(state.get("core_floor_ts"), dict) else {}
            if isinstance(floors, dict):
                restored = 0
                for key, value in floors.items():
                    amount = _to_float(value, 0.0)
                    if ":" in str(key) and amount > 0.0:
                        self._core_floor[str(key)] = amount
                        self._core_floor_ts[str(key)] = _to_float(stamps.get(str(key)), 0.0)
                        restored += 1
                if restored:
                    logger.info(f"[LONG_HOLD] restored {restored} core floor(s) from state")


    def mode_of(self, symbol: str) -> HoldMode:
        return self.policy.mode_of(symbol)


# ==================== 进程内共享实例 ====================

_GUARDS: Dict[int, Tuple[Any, LongHoldGuard]] = {}
_GUARDS_LOCK = threading.Lock()
_GUARDS_MAX = 8
# 无 config 的调用方（Dashboard/脚本）共享这一个空配置，避免每次新建实例丢失确认轮数
_FALLBACK_CONFIG: Dict[str, Any] = {}


def get_long_hold_guard(config: Optional[Dict[str, Any]]) -> LongHoldGuard:
    """按 config 对象复用同一闸门。

    调度器（利润锁）与网格策略（时间/衰减退出）看的是同一批 symbol，必须共享同一个
    模式机——否则同一趋势要各自重新累积 `confirm_cycles` 轮确认，底仓保护永远慢一拍。
    """
    cfg = config if isinstance(config, dict) else _FALLBACK_CONFIG
    key = id(cfg)
    with _GUARDS_LOCK:
        cached = _GUARDS.get(key)
        if cached is not None and cached[0] is cfg:
            return cached[1]
        if len(_GUARDS) >= _GUARDS_MAX:
            _GUARDS.pop(next(iter(_GUARDS)), None)
        guard = LongHoldGuard(cfg)
        # #55：底仓下限跨重启续用，否则每次重启都能多释放一次核心仓。
        # DB I/O 全在 _floor_store 里，LongHoldGuard 类本身仍是纯判定层；
        # 未显式配置 sqlite.db_path 就不落库（绝不默认写实盘账本）。
        db_path = _floor_store.db_path_of(cfg)
        if db_path:
            _floor_store.init_table(db_path)
            guard.restore_state(_floor_store.load_floors(db_path))
        _GUARDS[key] = (cfg, guard)
        logger.info(
            f"[LONG_HOLD] guard ready: enabled={guard.settings.enabled}, "
            f"core={guard.settings.thresholds.core_ratio:.0%}, "
            f"enter={guard.settings.thresholds.enter_score:.2f}, "
            f"confirm={guard.settings.thresholds.confirm_cycles}, "
            f"min_release={guard.settings.min_release_ratio:.0%}"
        )
        return guard


def reset_long_hold_guards() -> None:
    """清空进程内缓存（测试与配置重载演练用）。"""
    with _GUARDS_LOCK:
        _GUARDS.clear()


def persist_core_floors(config: Optional[Dict[str, Any]], active_keys: set) -> int:
    """把进程内共享闸门的底仓下限落库（#55），返回写入条数。

    取并集而不是只取调用方那一个：单例按 config 对象分桶，调度器利润锁与网格时间退出
    可能各持一个，任一视图守住的下限都不该被另一个视图的 prune 抹掉。
    """
    with _GUARDS_LOCK:
        guards = [g for _, g in _GUARDS.values()]
    db_path = _floor_store.db_path_of(config)
    if not db_path:
        return 0
    floors: Dict[str, float] = {}
    stamps: Dict[str, float] = {}
    for guard in guards:
        floors.update(guard._core_floor)
        stamps.update(guard._core_floor_ts)
    return _floor_store.sync_floors(db_path, floors, stamps, active_keys)
