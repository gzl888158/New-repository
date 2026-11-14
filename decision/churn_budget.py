"""换手预算：把"过度交易"从 warning 升级为开仓阻断。

为什么原来的换手检查等于没有门禁（2026-11-14 实盘证据）：

- `HIGH_CHURN_RATE` 只带 `severity="warning"`，而 `signal_processor._process_signal`
  对 warning 分支只是 `logger.info` 后继续下单——真正拦单的只有 `severity="error"`。
  近 14 天 `grid/XRP-USDT-SWAP` 84 个来回（峰值 40 笔/天、单小时 12 笔）、
  `grid/SUI-USDT-SWAP` 72 个、`grid/ARB-USDT-SWAP` 35 个，累计净 −24.27 / −10.96 /
  −4.67 USDT，全在"警告但照常成交"的状态下发生。
- P10 还把网格整体豁免出换手统计（注释称"频繁调仓是其设计核心"），恰好是不计成本
  换手最凶的那个桶。本模块取消按策略名的豁免：豁免与否由数据决定，不由名字决定。
- 内存计数器每次重启归零，而重启后紧跟的补仓/重建网格高峰正是最需要预算的时刻，
  所以主口径取真账本 `trade_records`（`status='closed'`）的已实现往返笔数。

三条口径：

1. 预算按 `(strategy, symbol)` 归属；系统级预算排除 `PSEUDO_SOURCES`——`bill_backfill`
   / `sync` 是对账器写入的伪来源（14 天里占 308 条已平仓记录中的 80 条），它们不是
   交易决策，把它们计入会让系统看起来"很闲"而实际策略层早已过度交易。
2. 账本查询失败返回 −1 → 退回内存窗口计数，绝不当成"零换手"放行；两条路都取不到数
   时放行但 info 留痕（保护性优先：统计不可用不能锁死交易，但必须看得见）。
3. 只作用于开仓。平仓/止损/强平减的是既有风险，任何情况下都不能因为"换手超预算"被拦。

用法：`make_churn_validator(config)` 产出一个可直接交给
`DecisionValidator.add_validator()` 的异步校验闭包（复用决策层既有扩展点，
不需要往已冻结的 decision_validator.py 里加长逻辑）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Optional, Tuple

from loguru import logger

from core.roundtrip_cost import ALL_STRATEGIES, RoundtripCostModel, get_roundtrip_cost_model
from decision.decision_validator import ValidationError

__all__ = [
    "PSEUDO_SOURCES",
    "ChurnBudget",
    "ChurnLimits",
    "ChurnVerdict",
    "is_close_signal",
    "make_churn_validator",
]

# 对账/回填写入的伪策略来源：不是交易决策，不计入系统级换手
PSEUDO_SOURCES: Tuple[str, ...] = ("bill_backfill", "sync")

# 与 signal_processor 既有平仓判定保持同一组词（close/liquidat/exit/stop/take_profit）
_CLOSE_MARKERS: Tuple[str, ...] = ("close", "liquidat", "exit", "stop", "take_profit")

_SYSTEM_KEY = "*system*"


def is_close_signal(data: Dict[str, Any]) -> bool:
    """平仓/减仓判定：只认 `signal_type` 关键词与显式 close/reduce_only 标记。

    判定宁松勿紧——把开仓误判成平仓只是少拦一次，把平仓误判成开仓则可能拦住止损。
    """
    if not isinstance(data, dict):
        return False
    if bool(data.get("reduce_only")):
        return True
    if str(data.get("direction", "")).lower() == "close":
        return True
    signal_type = str(data.get("signal_type", "") or "").lower()
    return any(marker in signal_type for marker in _CLOSE_MARKERS)


@dataclass(frozen=True)
class ChurnLimits:
    """换手预算阈值（默认值由近 14 天真实往返分布反推，不是拍脑袋）。

    实测：真实决策来源系统级往返 p50=2/小时、p90=9/小时、峰值 12/小时；
    单桶 24h grid/XRP 均值 16.8、峰值 40，grid/SUI 均值 7.2、峰值 21，
    grid/ARB 均值 5.8、峰值 13，scalping/SUI 峰值 10。
    阈值取"削掉尾部、保留正常波动"：单桶 8/天、4/小时，系统 8/小时。
    """

    enabled: bool = True
    daily_per_bucket: int = 8
    hourly_per_bucket: int = 4
    hourly_system: int = 8
    day_window_hours: float = 24.0
    hour_window_hours: float = 1.0

    @classmethod
    def from_config(cls, config: Optional[Dict[str, Any]] = None) -> "ChurnLimits":
        block = ((config or {}).get("anti_harvest", {}) or {}).get("churn_budget", {}) or {}
        if not isinstance(block, dict):
            return cls()
        return cls(
            enabled=bool(block.get("enabled", True)),
            daily_per_bucket=_int(block.get("daily_per_bucket"), 8),
            hourly_per_bucket=_int(block.get("hourly_per_bucket"), 4),
            hourly_system=_int(block.get("hourly_system"), 8),
            day_window_hours=_num(block.get("day_window_hours"), 24.0),
            hour_window_hours=_num(block.get("hour_window_hours"), 1.0),
        )


@dataclass(frozen=True)
class ChurnVerdict:
    allow: bool
    code: str = ""
    message: str = ""
    bucket_day: int = -1
    bucket_hour: int = -1
    system_hour: int = -1
    source: str = "ledger"


def _num(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out > 0 else default


def _int(value: Any, default: int) -> int:
    try:
        out = int(float(value))
    except (TypeError, ValueError):
        return default
    return out if out >= 0 else default


class ChurnBudget:
    """按 (策略, 币种) 与系统级两个维度核算已实现换手，给出开仓判定。"""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        limits: Optional[ChurnLimits] = None,
        model: Optional[RoundtripCostModel] = None,
        system_counter: Optional[Callable[[float], int]] = None,
        memory_maxlen: int = 400,
        ttl_sec: float = 60.0,
        log_interval_sec: float = 60.0,
    ):
        self.config = config or {}
        self.limits = limits or ChurnLimits.from_config(config)
        self._model = model if model is not None else get_roundtrip_cost_model(config)
        # 系统级计数可注入（测试/替换口径）；缺省走真账本并排除伪来源
        self._system_counter = system_counter
        self._ttl = float(ttl_sec)
        self._log_interval = float(log_interval_sec)
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, int]] = {}
        self._memory: Dict[str, Deque[float]] = {}
        self._memory_maxlen = int(memory_maxlen)
        self._last_log: Dict[str, float] = {}
        self.last_error = ""

    # ── 计数 ────────────────────────────────────────────────

    def _count(self, symbol: str, strategy: str, hours: float) -> Tuple[int, str]:
        """返回 (笔数, 口径)；口径为 ledger / memory / unavailable。"""
        if symbol:
            value = self._model.round_trips(symbol, strategy or ALL_STRATEGIES,
                                            hours=hours, ttl_sec=self._ttl)
        else:
            value = self._system_count(hours)
        if value >= 0:
            return int(value), "ledger"
        return self._memory_count(symbol, strategy, hours), "memory"

    def _system_count(self, hours: float) -> int:
        """系统级往返：真账本计数，排除伪来源；失败返回 −1（调用方退回内存口径）。"""
        if self._system_counter is not None:
            return int(self._system_counter(hours))
        key = f"sys|{hours:g}"
        with self._lock:
            hit = self._cache.get(key)
        if hit and time.time() - hit[0] <= self._ttl:
            return hit[1]
        since = time.strftime("%Y-%m-%d %H:%M:%S",
                              time.localtime(time.time() - max(0.1, hours) * 3600.0))
        excludes = ", ".join("?" for _ in PSEUDO_SOURCES)
        sql = (f"SELECT COUNT(*) FROM trade_records WHERE status='closed' "
               f"AND close_time >= ? AND COALESCE(strategy_name,'') NOT IN ({excludes})")
        path = os.path.abspath(getattr(self._model, "db_path", "data/trading.db"))
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
            try:
                count = int(conn.execute(sql, (since, *PSEUDO_SOURCES)).fetchone()[0] or 0)
            finally:
                conn.close()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.debug(f"[CHURN] system count unavailable: {self.last_error}")
            return -1
        with self._lock:
            self._cache[key] = (time.time(), count)
        return count

    # ── 内存窗口（重启清零，仅作账本不可用时的兜底） ─────────

    def note_signal(self, symbol: str, strategy: str) -> None:
        """记录一次开仓信号，用于账本不可用时的兜底窗口。"""
        now = time.time()
        with self._lock:
            for key in (_SYSTEM_KEY, f"{strategy or '?'}|{symbol or '?'}"):
                window = self._memory.setdefault(key, deque(maxlen=self._memory_maxlen))
                window.append(now)

    def _memory_count(self, symbol: str, strategy: str, hours: float) -> int:
        cutoff = time.time() - max(0.1, hours) * 3600.0
        key = _SYSTEM_KEY if not symbol else f"{strategy or '?'}|{symbol or '?'}"
        with self._lock:
            window = self._memory.get(key)
            if not window:
                return 0
            return sum(1 for ts in window if ts >= cutoff)

    # ── 判定 ────────────────────────────────────────────────

    def verdict(self, symbol: str, strategy: str) -> ChurnVerdict:
        limits = self.limits
        if not limits.enabled:
            return ChurnVerdict(True, source="disabled")
        bucket_day, src_day = self._count(symbol, strategy, limits.day_window_hours)
        bucket_hour, src_hour = self._count(symbol, strategy, limits.hour_window_hours)
        system_hour, src_sys = self._count("", strategy, limits.hour_window_hours)
        source = src_day if src_day == "memory" else (src_sys if src_sys == "memory" else "ledger")

        breach = self._breach(symbol, strategy, bucket_day, bucket_hour, system_hour, source)
        return ChurnVerdict(
            allow=breach is None,
            code="" if breach is None else breach[0],
            message="" if breach is None else breach[1],
            bucket_day=bucket_day, bucket_hour=bucket_hour, system_hour=system_hour,
            source=source,
        )

    def _breach(self, symbol: str, strategy: str, bucket_day: int, bucket_hour: int,
                system_hour: int, source: str) -> Optional[Tuple[str, str]]:
        limits = self.limits
        bucket = f"{strategy or '?'}/{symbol or '?'}"
        window_src = "realized ledger" if source == "ledger" else "in-memory fallback"
        if 0 <= limits.hourly_per_bucket <= bucket_hour:
            return ("CHURN_BUDGET_BUCKET_HOUR",
                    f"{bucket} opened {bucket_hour}x in {limits.hour_window_hours:g}h "
                    f">= budget {limits.hourly_per_bucket} ({window_src}); open blocked")
        if 0 <= limits.daily_per_bucket <= bucket_day:
            return ("CHURN_BUDGET_BUCKET_DAY",
                    f"{bucket} opened {bucket_day}x in {limits.day_window_hours:g}h "
                    f">= budget {limits.daily_per_bucket} ({window_src}); open blocked")
        if 0 <= limits.hourly_system <= system_hour:
            return ("CHURN_BUDGET_SYSTEM_HOUR",
                    f"system round trips {system_hour}/h >= budget {limits.hourly_system} "
                    f"(excluding {','.join(PSEUDO_SOURCES)}); open blocked")
        return None

    def log_veto(self, symbol: str, strategy: str, verdict: ChurnVerdict) -> None:
        """否决留痕（每桶 60s 一条，避免热路径刷屏）。"""
        key = f"{strategy}|{symbol}"
        now = time.time()
        if now - self._last_log.get(key, 0.0) < self._log_interval:
            return
        self._last_log[key] = now
        logger.warning(
            f"[CHURN] veto {key}: {verdict.message} "
            f"(bucket={verdict.bucket_day}/24h,{verdict.bucket_hour}/1h system={verdict.system_hour}/1h)"
        )


def make_churn_validator(config: Optional[Dict[str, Any]] = None,
                         budget: Optional[ChurnBudget] = None) -> Callable:
    """产出注册进 DecisionValidator._validators 的异步换手门禁。

    返回的是带 `__name__` 的闭包：`add_validator` 会用 `validator.__name__` 打日志。
    """
    churn = budget if budget is not None else ChurnBudget(config)

    async def churn_validator(decision: Any) -> list:
        try:
            data = getattr(decision, "data", {})
            if not isinstance(data, dict) or is_close_signal(data):
                return []
            symbol = str(data.get("symbol", "") or "")
            if not symbol:
                return []
            strategy = str(data.get("strategy_name", "") or getattr(decision, "source", "") or "")
            churn.note_signal(symbol, strategy)
            verdict = churn.verdict(symbol, strategy)
            if verdict.allow:
                return []
            churn.log_veto(symbol, strategy, verdict)
            return [ValidationError(
                code=verdict.code or "CHURN_BUDGET",
                message=verdict.message,
                severity="error",
                field="data.direction",
            )]
        except Exception as exc:  # 统计不可用不能锁死交易，但必须看得见
            logger.info(f"[CHURN] validator error, allowing: {type(exc).__name__}: {exc}")
            return []

    return churn_validator
