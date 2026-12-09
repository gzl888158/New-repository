"""已实现往返成本模型：按 symbol 从成交账本统计真实成本率与每笔净期望。

为什么要它：网格/剥皮类策略单格利润只有几十 bps，而"手续费+滑点+价差+资金费"的已实现
成本在同一量级——每多打一个来回就多付一次成本。判断"这一格值不值得开"必须用**已实现**
成本，而不是理论费率：理论双边手续费 10bp，实盘 XRP 网格实测 44bp（滑点占大头）。

三条口径（写错就会得出反向结论）：
1. 成本率分母必须是**全名义** `price × quantity`。手续费与滑点按成交名义收取，若按
   保证金（除以杠杆）计，成本率被放大 lev 倍，与"网格间距"这一价格比例口径不可比
   （原 `GridStrategy._check_cost_viability` 正是如此，5 倍杠杆下等于用错口径）。
2. 统计量用**中位数**。小数量成交（如 0.07 XRP、0.2 XRP）会把单笔成本率推到 5%~15%，
   均值被这类样本绑架后门禁会误伤正常网格；中位数 + p75 才反映典型往返。
3. 只读连接 `file:...?mode=ro` + 短超时。本模型在开仓热路径上调用，绝不能与实盘下单
   的写事务抢锁；打不开库/查询失败一律返回 None（由调用方决定退回先验值），
   且不可静默：`last_error` 留痕，日志至少 info 一次。

用法：`get_roundtrip_cost_model(config)` 取进程内单例，`estimate(symbol)` 拿样本。
`spacing_verdict()` 给出"单格间距能否覆盖成本"的判定，供策略层开仓门禁直接复用。
"""
from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from loguru import logger

__all__ = [
    "ALL_STRATEGIES",
    "CostSample",
    "EvVerdict",
    "ExpectancyVerdict",
    "RoundtripCostModel",
    "SpacingVerdict",
    "ev_gate_verdict",
    "expectancy_verdict",
    "get_roundtrip_cost_model",
    "spacing_verdict",
]

# 一条记录里可用于成本核算的最小完整字段
_FROM = """
    FROM trade_records
    WHERE symbol = ?{strategy_filter} AND status = 'closed'
      AND price > 0 AND quantity > 0 AND close_time >= ?
    ORDER BY close_time DESC
    LIMIT ?
"""

_SELECT_COLUMNS = """
    SELECT price, quantity, fees, slippage_cost, spread_cost, funding_cost, pnl,
           create_time, close_time
"""

ALL_STRATEGIES = "*"


def _build_query(strategy_name: str, symbol: str, since: str, limit: int) -> Tuple[str, tuple]:
    """按是否限定策略生成 SQL；`*` 表示跨策略（用于全局体检，不用于单策略门禁）。

    同一 symbol 上别的策略（如剥皮的尘埃单）成本率能到 15%，混进来会把网格门禁口径
    带偏，所以门禁必须按 `strategy_name` 过滤。
    """
    if strategy_name == ALL_STRATEGIES:
        return _SELECT_COLUMNS + _FROM.format(strategy_filter=""), (symbol, since, limit)
    return (_SELECT_COLUMNS + _FROM.format(strategy_filter=" AND strategy_name = ?"),
            (symbol, strategy_name, since, limit))


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _median(values: list) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _quantile(values: list, q: float) -> float:
    """线性插值分位（q∈[0,1]）；空样本返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = max(0.0, min(1.0, q)) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


@dataclass(frozen=True)
class CostSample:
    """某 symbol（可选按策略归属）最近若干笔已平仓往返的成本/期望统计。"""

    symbol: str
    samples: int
    cost_rate: float               # 中位往返成本率（占全名义比例）
    cost_rate_p75: float           # 偏悲观成本率（尾部）
    expectancy_rate: float         # 中位净期望率 = 中位(pnl - cost)/notional
    cost_rate_p90: float = 0.0     # r144（B3-P4）：p90 成本口径（fill_quality p90 滑点语义）
    avg_hold_min: float = 0.0
    strategy: str = ALL_STRATEGIES
    from_cache: bool = False
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def cost_bps(self) -> float:
        return self.cost_rate * 10_000.0

    @property
    def expectancy_bps(self) -> float:
        return self.expectancy_rate * 10_000.0

    @property
    def realized(self) -> bool:
        """统计量来自真实成交（而非先验值）。"""
        return (self.detail or {}).get("source") == "realized"


class RoundtripCostModel:
    """已实现往返成本模型（只读、TTL 缓存、线程安全）。"""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        db_path: Optional[str] = None,
        lookback_trades: Optional[int] = None,
        window_days: Optional[int] = None,
        min_samples: Optional[int] = None,
        ttl_sec: Optional[int] = None,
    ):
        cfg = (config or {}).get("anti_harvest", {}) or {}
        trading = (config or {}).get("trading", {}) or {}
        self.db_path = db_path or (config or {}).get("sqlite", {}).get("db_path", "data/trading.db")
        self.lookback = int(lookback_trades if lookback_trades is not None
                            else _f(cfg.get("cost_lookback_trades"), 80))
        self.window_days = int(window_days if window_days is not None
                               else _f(cfg.get("cost_window_days"), 45))
        self.min_samples = int(min_samples if min_samples is not None
                               else _f(cfg.get("cost_min_samples"), 5))
        self.ttl = float(ttl_sec if ttl_sec is not None else _f(cfg.get("cost_cache_ttl_sec"), 300.0))
        # 先验成本率：无足够样本时使用，缺省双边 taker + 每边 2bp 冲击
        taker = _f(trading.get("taker_fee_rate"), 0.0005)
        self.prior_cost_rate = _f(cfg.get("prior_cost_rate"), taker * 2 + 0.0004)
        # r144（B3-P4）成本前置期望门槛参数（anti_harvest.ev_gate）
        ev = cfg.get("ev_gate") or {}
        if not isinstance(ev, dict):
            ev = {}
        self.ev_target_mult = _f(ev.get("target_mult"), 1.5)
        self.ev_reject_mult = _f(ev.get("reject_mult"), 0.5)
        self.ev_degrade_factor = _f(ev.get("degrade_factor"), 0.5)
        self.ev_window_days = int(_f(ev.get("window_days"), 14))
        self.ev_min_samples = int(_f(ev.get("min_samples"), 20))
        self._cache: Dict[str, Tuple[float, Optional[CostSample]]] = {}
        self._counts: Dict[str, Tuple[float, int]] = {}
        self._lock = threading.Lock()
        self.last_error: str = ""

    def estimate(self, symbol: str, strategy_name: str = ALL_STRATEGIES,
                 window_days: Optional[int] = None) -> Optional[CostSample]:
        """取该 symbol（可选按策略归属过滤）的成本样本；样本不足时返回带 prior 的样本。

        策略过滤是必需的：同一 symbol 上剥皮策略的 0.07 币尘埃单会把成本率抬到 5%~15%，
        网格若共用这份统计就会被别人的成本误伤（口径串味）。
        `window_days` 覆盖默认窗口：成本是结构量（45d 稳），净期望是状态量（要用短窗口，
        否则行情转好后仍被 45 天前的负期望锁着不放）。
        """
        if not symbol:
            return None
        days = int(window_days or self.window_days)
        key = f"{symbol}|{strategy_name or ALL_STRATEGIES}|{days}"
        cached = self._get_cached(key)
        if cached is not None:
            return cached
        sample = self._query(symbol, strategy_name or ALL_STRATEGIES, days)
        with self._lock:
            self._cache[key] = (time.time(), sample)
        return sample

    def cost_rate(self, symbol: str, strategy_name: str = ALL_STRATEGIES) -> float:
        """成本率（含先验回退），始终可用于比较。"""
        sample = self.estimate(symbol, strategy_name)
        if sample is None:
            return self.prior_cost_rate
        return sample.cost_rate

    def round_trips(self, symbol: str = "", strategy_name: str = ALL_STRATEGIES,
                    hours: float = 24.0, ttl_sec: float = 60.0) -> int:
        """窗口内已平仓往返笔数——换手预算按**真账本**计数，进程重启不会清零。

        内存计数器每次重启都归零，而重启后紧接着就是一波补仓/重建网格的换手高峰，
        恰好是最需要预算约束的时候；用成交记录计数同时还能把重启前的往返算进去。
        查询失败返回 -1（调用方据此退回内存计数，不能当成"零换手"放行）。
        """
        key = f"cnt|{symbol or '*'}|{strategy_name}|{hours:g}"
        with self._lock:
            hit = self._counts.get(key)
        if hit and time.time() - hit[0] <= ttl_sec:
            return hit[1]
        since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - max(0.1, hours) * 3600))
        sql = "SELECT COUNT(*) FROM trade_records WHERE status='closed' AND close_time >= ?"
        params: list = [since]
        if symbol:
            sql += " AND symbol = ?"
            params.append(symbol)
        if strategy_name and strategy_name != ALL_STRATEGIES:
            sql += " AND strategy_name = ?"
            params.append(strategy_name)
        try:
            conn = sqlite3.connect(f"file:{self._abspath()}?mode=ro", uri=True, timeout=2.0)
            try:
                count = int(conn.execute(sql, tuple(params)).fetchone()[0] or 0)
            finally:
                conn.close()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.debug(f"[COST] round_trip count failed {symbol}/{strategy_name}: {self.last_error}")
            return -1
        with self._lock:
            self._counts[key] = (time.time(), count)
        return count

    def entry_verdict(
        self,
        symbol: str,
        strategy_name: str,
        spacing: float,
        max_cost_share: float = 0.35,
        min_expectancy_samples: int = 20,
        expectancy_tolerance_bps: float = 2.0,
        expectancy_window_days: int = 14,
        check_expectancy: bool = True,
    ) -> "EntryVerdict":
        """开仓前的两问：这一格间距够不够付往返成本？这个（策略, 币种）还在赚钱吗？

        只用于**开仓**判定。平仓/止损/减仓从不调用本方法——保护性退出永远优先于节流，
        否则就是拿"少交易"换"爆仓/裸奔"，违反实盘资金安全。
        判定顺序：先结构性成本（spacing 覆盖不了成本，做多少笔都是负和），
        再状态性期望（近 14 天净期望仍为负则本轮不开新仓，TTL 到期自动重评）。
        """
        cost_sample = self.estimate(symbol, strategy_name)
        spacing_ok = spacing_verdict(spacing, cost_sample, self.prior_cost_rate, max_cost_share)
        if not spacing_ok.is_valid:
            return EntryVerdict(
                allow=False, reason=spacing_ok.reason, cost_bps=spacing_ok.cost_rate * 1e4,
                required_spacing_bps=spacing_ok.required_spacing * 1e4, spacing=spacing,
                samples=spacing_ok.samples, expectancy_bps=float(getattr(cost_sample, "expectancy_bps", 0.0)),
            )
        expectancy = None
        if check_expectancy:
            expectancy = expectancy_verdict(
                self.estimate(symbol, strategy_name, window_days=expectancy_window_days),
                min_expectancy_samples, expectancy_tolerance_bps,
            )
            if not expectancy.is_viable:
                return EntryVerdict(
                    allow=False, reason=expectancy.reason,
                    cost_bps=cost_sample.cost_bps if cost_sample else self.prior_cost_rate * 1e4,
                    required_spacing_bps=spacing_ok.required_spacing * 1e4, spacing=spacing,
                    samples=expectancy.samples, expectancy_bps=expectancy.expectancy_bps,
                    hold_median_min=cost_sample.avg_hold_min if cost_sample else 0.0,
                )
        return EntryVerdict(
            allow=True, reason="ok",
            cost_bps=cost_sample.cost_bps if cost_sample else self.prior_cost_rate * 1e4,
            required_spacing_bps=spacing_ok.required_spacing * 1e4, spacing=spacing,
            samples=cost_sample.samples if cost_sample else 0,
            expectancy_bps=expectancy.expectancy_bps if expectancy else 0.0,
            hold_median_min=cost_sample.avg_hold_min if cost_sample else 0.0,
        )

    def ev_verdict(
        self,
        symbol: str,
        strategy_name: str = ALL_STRATEGIES,
        window_days: Optional[int] = None,
        min_samples: Optional[int] = None,
        target_mult: Optional[float] = None,
        reject_mult: Optional[float] = None,
        degrade_factor: Optional[float] = None,
    ) -> "EvVerdict":
        """r144（B3-P4）成本前置期望门槛：期望（14d 中位净期望）对比 p90 往返成本。

        `期望 <1.5×成本` 拒绝或降档（缺口深 <0.5×成本 → 拒绝；[0.5,1.5) → 降档 ×0.5）。
        样本不足/无数据 fail-open（不得因"没数据"锁死策略）。只用于开仓判定。
        """
        sample = self.estimate(symbol, strategy_name or ALL_STRATEGIES,
                               window_days=int(window_days or self.ev_window_days))
        return ev_gate_verdict(
            sample,
            target_mult=self.ev_target_mult if target_mult is None else target_mult,
            reject_mult=self.ev_reject_mult if reject_mult is None else reject_mult,
            degrade_factor=self.ev_degrade_factor if degrade_factor is None else degrade_factor,
            min_samples=self.ev_min_samples if min_samples is None else min_samples,
        )

    def _get_cached(self, key: str) -> Optional[CostSample]:
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
        ts, sample = entry
        if time.time() - ts > self.ttl:
            return None
        if sample is None:
            return None
        return CostSample(
            symbol=sample.symbol, samples=sample.samples, cost_rate=sample.cost_rate,
            cost_rate_p75=sample.cost_rate_p75, expectancy_rate=sample.expectancy_rate,
            cost_rate_p90=sample.cost_rate_p90,
            avg_hold_min=sample.avg_hold_min, strategy=sample.strategy,
            from_cache=True, detail=sample.detail,
        )

    def _query(self, symbol: str, strategy_name: str, days: Optional[int] = None) -> Optional[CostSample]:
        days = int(days or self.window_days)
        since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))
        sql, params = _build_query(strategy_name, symbol, since, max(1, self.lookback))
        try:
            uri = f"file:{self._abspath()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        except Exception as exc:  # 库被锁/不存在/字段缺失：留痕但不影响交易
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.info(f"[COST] {symbol}/{strategy_name} roundtrip query failed: {self.last_error}")
            return None
        cost_rates, net_rates, holds = [], [], []
        for row in rows:
            notional = _f(row["price"]) * _f(row["quantity"])
            if notional <= 0:
                continue
            cost = (_f(row["fees"]) + _f(row["slippage_cost"]) + _f(row["spread_cost"])
                    + _f(row["funding_cost"]))
            cost_rates.append(cost / notional)
            net_rates.append((_f(row["pnl"]) - cost) / notional)
            hold = _hold_minutes(row["create_time"], row["close_time"])
            if hold is not None:
                holds.append(hold)
        if len(cost_rates) < self.min_samples:
            # 样本不足：用先验成本，避免"新币种零历史 = 免检"的放行漏洞
            return CostSample(
                symbol=symbol, samples=len(cost_rates), cost_rate=self.prior_cost_rate,
                cost_rate_p75=self.prior_cost_rate * 1.25, expectancy_rate=0.0,
                cost_rate_p90=self.prior_cost_rate * 1.5,
                avg_hold_min=_median(holds), strategy=strategy_name,
                detail={"source": "prior", "prior_cost_rate": self.prior_cost_rate},
            )
        return CostSample(
            symbol=symbol, samples=len(cost_rates), cost_rate=_median(cost_rates),
            cost_rate_p75=_quantile(cost_rates, 0.75), expectancy_rate=_median(net_rates),
            cost_rate_p90=_quantile(cost_rates, 0.90),
            avg_hold_min=_median(holds), strategy=strategy_name,
            detail={"source": "realized", "mean_cost_rate": _mean(cost_rates)},
        )

    def _abspath(self) -> str:
        path = self.db_path
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), path)
        return path.replace("\\", "/")


def _mean(values: list) -> float:
    return sum(values) / len(values) if values else 0.0


def _hold_minutes(create_time: Any, close_time: Any) -> Optional[float]:
    from datetime import datetime

    def _parse(raw: Any) -> Optional[datetime]:
        text = str(raw or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f",
                    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(text[:26], fmt)
            except ValueError:
                continue
        return None

    start, end = _parse(create_time), _parse(close_time)
    if not start or not end or end < start:
        return None
    return (end - start).total_seconds() / 60.0


@dataclass(frozen=True)
class SpacingVerdict:
    is_valid: bool
    reason: str
    cost_rate: float
    required_spacing: float
    samples: int
    source: str


@dataclass(frozen=True)
class EntryVerdict:
    """开仓门禁判定结果（只用于开仓；任何平仓/止损路径都不消费它）。"""

    allow: bool
    reason: str
    cost_bps: float
    required_spacing_bps: float
    spacing: float
    samples: int
    expectancy_bps: float = 0.0
    hold_median_min: float = 0.0


def spacing_verdict(
    spacing: float,
    sample: Optional[CostSample],
    prior_cost_rate: float,
    max_cost_share: float = 0.35,
) -> SpacingVerdict:
    """单格间距能否覆盖已实现成本：成本占比不得超过 `max_cost_share`。

    `spacing < cost_rate / max_cost_share` 时，扣完成本后每格几乎不剩利润——这正是
    "频繁交易被市场收割"的结构性形态，必须在开仓前拦下而不是事后统计。
    缺省 0.35 意味着"每格至少留住 65% 毛利润"；旧口径 0.70 太松，实测 XRP 网格
    成本 17bp 时只要求间距 24bp，而 4 分钟一个来回的短持仓正是从这里漏出去的。
    """
    cost_rate = sample.cost_rate if sample is not None else prior_cost_rate
    source = "prior" if sample is None else str((sample.detail or {}).get("source", "realized"))
    samples = int(getattr(sample, "samples", 0) or 0)
    share = _f(max_cost_share, 0.35)
    required = cost_rate / share if share > 0 else cost_rate
    if spacing <= 0:
        return SpacingVerdict(False, "spacing_unavailable", cost_rate, required, samples, source)
    if spacing < required:
        return SpacingVerdict(False, "cost_exceeds_spacing", cost_rate, required, samples, source)
    return SpacingVerdict(True, "ok", cost_rate, required, samples, source)


@dataclass(frozen=True)
class ExpectancyVerdict:
    is_viable: bool
    reason: str
    expectancy_bps: float
    samples: int


def expectancy_verdict(
    sample: Optional[CostSample],
    min_samples: int = 20,
    tolerance_bps: float = 2.0,
) -> ExpectancyVerdict:
    """已实现净期望（扣成本后）是否还够格继续开新仓。

    用**净**期望而不是毛 pnl：这套账本里 grid 六个活跃币种的毛期望都在 ±10bp 内晃，
    扣掉 5~50bp 的真实成本后全部为负——继续按原频率开仓就是持续付摩擦费。
    样本不足/查询失败/未 realized 时判 viable（不因"没数据"锁死策略），
    与 fail-open 到"按原逻辑交易"的既有门禁语义一致。
    """
    if sample is None or not sample.realized:
        return ExpectancyVerdict(True, "no_data", 0.0, 0)
    if sample.samples < max(1, int(min_samples)):
        return ExpectancyVerdict(True, "insufficient_samples", sample.expectancy_bps, sample.samples)
    if sample.expectancy_bps < -abs(_f(tolerance_bps, 2.0)):
        return ExpectancyVerdict(False, "negative_net_expectancy", sample.expectancy_bps, sample.samples)
    return ExpectancyVerdict(True, "ok", sample.expectancy_bps, sample.samples)


@dataclass(frozen=True)
class EvVerdict:
    """r144（B3-P4）成本前置期望门槛判定（只用于开仓；平仓/止损不消费）。"""

    action: str                    # pass / degrade / reject
    reason: str
    ratio: float                   # 期望率 / p90 成本率
    edge_bps: float                # 14d 中位净期望（bp）
    cost_bps: float                # p90 往返成本率（bp）
    samples: int
    source: str                    # realized / prior / none
    degrade_factor: float = 1.0    # pass=1.0；degrade=配置因子；reject=0.0


def ev_gate_verdict(
    sample: Optional[CostSample],
    target_mult: float = 1.5,
    reject_mult: float = 0.5,
    degrade_factor: float = 0.5,
    min_samples: int = 20,
) -> EvVerdict:
    """成本前置期望门槛的纯函数判定（r134 §4 P4：期望 <1.5×成本 拒绝或降档）。

    判定梯（cost 取 p90 口径，含手续费+滑点+价差+资金费）：
      ratio = 期望率 / cost_p90
      ratio < reject_mult            → reject（缺口过深，直接不开）
      reject_mult ≤ ratio < target   → degrade（开仓但仓位 ×degrade_factor）
      ratio ≥ target                 → pass
    无数据/先验/样本不足一律 pass（fail-open，与既有门禁语义一致）。
    """
    if sample is None:
        return EvVerdict("pass", "no_data", 0.0, 0.0, 0.0, 0, "none", 1.0)
    source = str((sample.detail or {}).get("source", "realized"))
    if not sample.realized:
        return EvVerdict("pass", "prior_data", 0.0, 0.0,
                         sample.cost_rate_p90 * 1e4, sample.samples, source or "prior", 1.0)
    if sample.samples < max(1, int(min_samples)):
        return EvVerdict("pass", "insufficient_samples", 0.0, sample.expectancy_bps,
                         sample.cost_rate_p90 * 1e4, sample.samples, source, 1.0)
    cost = sample.cost_rate_p90 if sample.cost_rate_p90 > 0 else sample.cost_rate
    if cost <= 0:
        return EvVerdict("pass", "no_cost", 0.0, sample.expectancy_bps, 0.0,
                         sample.samples, source, 1.0)
    edge = sample.expectancy_rate
    ratio = edge / cost
    target = max(0.1, _f(target_mult, 1.5))
    reject = max(0.0, _f(reject_mult, 0.5))
    factor = _f(degrade_factor, 0.5)
    if ratio < reject:
        return EvVerdict("reject", "ev_below_cost", round(ratio, 4), round(edge * 1e4, 2),
                         round(cost * 1e4, 2), sample.samples, source, 0.0)
    if ratio < target:
        return EvVerdict("degrade", "ev_below_target", round(ratio, 4), round(edge * 1e4, 2),
                         round(cost * 1e4, 2), sample.samples, source, factor)
    return EvVerdict("pass", "ok", round(ratio, 4), round(edge * 1e4, 2),
                     round(cost * 1e4, 2), sample.samples, source, 1.0)


_MODELS: Dict[str, RoundtripCostModel] = {}
_MODELS_LOCK = threading.Lock()


def get_roundtrip_cost_model(config: Optional[Dict[str, Any]] = None) -> RoundtripCostModel:
    """进程内按 db_path 复用同一模型（共享 TTL 缓存，避免热路径反复开连接）。"""
    db_path = (config or {}).get("sqlite", {}).get("db_path", "data/trading.db")
    with _MODELS_LOCK:
        model = _MODELS.get(db_path)
        if model is None:
            model = RoundtripCostModel(config=config, db_path=db_path)
            _MODELS[db_path] = model
        return model
