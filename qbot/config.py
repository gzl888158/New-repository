"""Qbot 配置：纸面高频引擎 + 监督器（v1）。

所有阈值集中在 qbot/qbot.yaml；本模块只做加载与校验，不含业务逻辑。
校验原则：非法/缺失配置直接抛 ValueError（fail-loud），不做静默回落。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml


class ConfigError(ValueError):
    """配置非法。"""


@dataclass(frozen=True)
class FeedCfg:
    base_url: str
    proxy: Optional[str]
    timeout_s: float
    symbols: Tuple[str, ...]


@dataclass(frozen=True)
class PaperCfg:
    poll_interval_s: float
    initial_equity_usdt: float
    taker_fee: float
    maker_fee: float
    min_notional_usdt: float
    maintenance_margin_rate: float
    state_dir: str


@dataclass(frozen=True)
class LatencyCfg:
    mode: str
    scale: float
    fixed_overhead_ms: float
    floor_ms: float
    max_ms: float
    fallback_ms: Tuple[float, ...]


@dataclass(frozen=True)
class StrategyCfg:
    name: str
    params: Dict[str, float]

    def get(self, key: str, default: float = 0.0) -> float:
        return float(self.params.get(key, default))

    def enabled(self) -> bool:
        return bool(self.params.get("enabled", False))


@dataclass(frozen=True)
class PaperPolicy:
    daily_loss_pct: float
    leverage_cap: float
    symbol_notional_cap_pct: float
    max_orders_per_min: int
    max_orders_per_day: int
    min_free_margin_pct: float
    data_stale_after_s: float
    max_future_s: float


@dataclass(frozen=True)
class LivePolicy:
    enabled: bool
    data_dir: str
    heartbeat_stale_after_s: float
    risk_status_stale_after_s: float
    daily_loss_pct: float
    max_orders_per_min: int
    max_orders_per_day: int
    tz_offset_hours: int


@dataclass(frozen=True)
class SupervisorCfg:
    check_interval_s: float
    fail_closed: bool
    paper: PaperPolicy
    live: LivePolicy


@dataclass(frozen=True)
class QbotConfig:
    feed: FeedCfg
    paper: PaperCfg
    latency: LatencyCfg
    strategies: Dict[str, StrategyCfg]
    supervisor: SupervisorCfg
    source: Path


def _req(section: dict, key: str) -> object:
    if key not in section:
        raise ConfigError(f"缺少配置项: {key}")
    return section[key]


def _as_float(value: object, name: str, minimum: Optional[float] = None) -> float:
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是数值: {value!r}") from exc
    if out != out:  # NaN
        raise ConfigError(f"{name} 不能是 NaN")
    if minimum is not None and out < minimum:
        raise ConfigError(f"{name} 必须 >= {minimum}: {out}")
    return out


def _as_int(value: object, name: str, minimum: int = 0) -> int:
    try:
        out = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是整数: {value!r}") from exc
    if out < minimum:
        raise ConfigError(f"{name} 必须 >= {minimum}: {out}")
    return out


def _strategy(name: str, raw: dict) -> StrategyCfg:
    params = {str(k): v for k, v in raw.items()}
    return StrategyCfg(name=name, params=params)


def load_config(path: str | Path) -> QbotConfig:
    """加载并校验 qbot.yaml。任何结构错误抛 ConfigError。"""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"配置文件不存在: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("配置顶层必须是映射")

    feed_raw = _req(raw, "feed")
    symbols_raw = _req(feed_raw, "symbols")
    if not isinstance(symbols_raw, list) or not symbols_raw:
        raise ConfigError("feed.symbols 必须是非空列表")
    symbols = tuple(str(s) for s in symbols_raw)
    if len(set(symbols)) != len(symbols):
        raise ConfigError("feed.symbols 存在重复")
    feed = FeedCfg(
        base_url=str(_req(feed_raw, "base_url")).rstrip("/"),
        proxy=(str(feed_raw.get("proxy")) if feed_raw.get("proxy") else None),
        timeout_s=_as_float(_req(feed_raw, "timeout_s"), "feed.timeout_s", 1.0),
        symbols=symbols,
    )

    paper_raw = _req(raw, "paper")
    paper = PaperCfg(
        poll_interval_s=_as_float(_req(paper_raw, "poll_interval_s"), "paper.poll_interval_s", 0.2),
        initial_equity_usdt=_as_float(_req(paper_raw, "initial_equity_usdt"), "paper.initial_equity_usdt", 1.0),
        taker_fee=_as_float(_req(paper_raw, "taker_fee"), "paper.taker_fee", 0.0),
        maker_fee=_as_float(_req(paper_raw, "maker_fee"), "paper.maker_fee", 0.0),
        min_notional_usdt=_as_float(paper_raw.get("min_notional_usdt", 5.0), "paper.min_notional_usdt", 0.0),
        maintenance_margin_rate=_as_float(
            paper_raw.get("maintenance_margin_rate", 0.005), "paper.maintenance_margin_rate", 0.0),
        state_dir=str(paper_raw.get("state_dir", "runtime/qbot")),
    )
    if paper.taker_fee >= 0.01 or paper.maker_fee >= 0.01:
        raise ConfigError("手续费率超过 1%，明显非法")

    lat_raw = _req(raw, "latency")
    mode = str(_req(lat_raw, "mode"))
    if mode not in ("measured", "static"):
        raise ConfigError(f"latency.mode 仅支持 measured/static: {mode}")
    fallback = _req(lat_raw, "fallback_ms")
    if not isinstance(fallback, list) or not fallback:
        raise ConfigError("latency.fallback_ms 必须是非空列表")
    latency = LatencyCfg(
        mode=mode,
        scale=_as_float(lat_raw.get("scale", 1.0), "latency.scale", 0.01),
        fixed_overhead_ms=_as_float(lat_raw.get("fixed_overhead_ms", 0.0), "latency.fixed_overhead_ms", 0.0),
        floor_ms=_as_float(lat_raw.get("floor_ms", 0.0), "latency.floor_ms", 0.0),
        max_ms=_as_float(lat_raw.get("max_ms", 60000.0), "latency.max_ms", 1.0),
        fallback_ms=tuple(_as_float(v, "latency.fallback_ms[]", 0.0) for v in fallback),
    )

    strat_raw = _req(raw, "strategies")
    if not isinstance(strat_raw, dict) or not strat_raw:
        raise ConfigError("strategies 必须是非空映射")
    strategies = {str(k): _strategy(str(k), v or {}) for k, v in strat_raw.items()}

    sup_raw = _req(raw, "supervisor")
    paper_pol_raw = _req(sup_raw, "paper")
    paper_pol = PaperPolicy(
        daily_loss_pct=_as_float(_req(paper_pol_raw, "daily_loss_pct"), "paper.daily_loss_pct", 0.0),
        leverage_cap=_as_float(_req(paper_pol_raw, "leverage_cap"), "paper.leverage_cap", 1.0),
        symbol_notional_cap_pct=_as_float(
            _req(paper_pol_raw, "symbol_notional_cap_pct"), "paper.symbol_notional_cap_pct", 0.0),
        max_orders_per_min=_as_int(_req(paper_pol_raw, "max_orders_per_min"), "paper.max_orders_per_min", 1),
        max_orders_per_day=_as_int(_req(paper_pol_raw, "max_orders_per_day"), "paper.max_orders_per_day", 1),
        min_free_margin_pct=_as_float(
            _req(paper_pol_raw, "min_free_margin_pct"), "paper.min_free_margin_pct", 0.0),
        data_stale_after_s=_as_float(
            _req(paper_pol_raw, "data_stale_after_s"), "paper.data_stale_after_s", 1.0),
        max_future_s=_as_float(_req(paper_pol_raw, "max_future_s"), "paper.max_future_s", 0.0),
    )
    if paper_pol.daily_loss_pct >= 0.5:
        raise ConfigError("paper.daily_loss_pct >= 50% 明显非法")
    if paper_pol.leverage_cap > 10:
        raise ConfigError("paper.leverage_cap > 10 超出 v1 允许范围")

    live_raw = _req(sup_raw, "live")
    live_pol = LivePolicy(
        enabled=bool(_req(live_raw, "enabled")),
        data_dir=str(_req(live_raw, "data_dir")),
        heartbeat_stale_after_s=_as_float(
            _req(live_raw, "heartbeat_stale_after_s"), "live.heartbeat_stale_after_s", 1.0),
        risk_status_stale_after_s=_as_float(
            _req(live_raw, "risk_status_stale_after_s"), "live.risk_status_stale_after_s", 1.0),
        daily_loss_pct=_as_float(_req(live_raw, "daily_loss_pct"), "live.daily_loss_pct", 0.0),
        max_orders_per_min=_as_int(_req(live_raw, "max_orders_per_min"), "live.max_orders_per_min", 1),
        max_orders_per_day=_as_int(_req(live_raw, "max_orders_per_day"), "live.max_orders_per_day", 1),
        tz_offset_hours=_as_int(live_raw.get("tz_offset_hours", 8), "live.tz_offset_hours"),
    )
    supervisor = SupervisorCfg(
        check_interval_s=_as_float(_req(sup_raw, "check_interval_s"), "supervisor.check_interval_s", 1.0),
        fail_closed=bool(_req(sup_raw, "fail_closed")),
        paper=paper_pol,
        live=live_pol,
    )

    return QbotConfig(feed=feed, paper=paper, latency=latency,
                      strategies=strategies, supervisor=supervisor, source=path)


DEFAULT_CONFIG = Path(__file__).resolve().parent / "qbot.yaml"
