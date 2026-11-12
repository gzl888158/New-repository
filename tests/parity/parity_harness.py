"""E1 一致性比对工具：同一份行情，跑「旧策略路径」与「决策核路径」并对比信号。

旧路径：真实 `GridStrategy._process_tick`，外部依赖用鸭子类型假对象替代，
        通过注入运行期状态（网格、ATR、趋势偏置、间距、数据新鲜度）驱动；
决策核：`backtest.decision_driver.DecisionDriver.make_context` +
        `strategies.grid_strategy.decision_core.evaluate`。

两条路径各自维护自己的网格状态，互不共享，输入（价格/ATR/偏置/时间）逐 bar 对齐。

约束：只读行情、不连网络、不下单、不写磁盘。可行性依据见
`tests/parity/probe_offline_feasibility.py`（结论：完全可行，无需 monkeypatch）。
"""

from __future__ import annotations

import asyncio
import math
import random
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loguru import logger

from backtest.decision_driver import (
    ONE_HOUR_MS,
    Bar,
    DecisionDriver,
    apply_state_patch,
    build_symmetric_layers,
    ctx_hash,
)
from core.models import TickData
from strategies.grid_strategy import GridStrategy
from strategies.grid_strategy.decision_core import evaluate
from strategies.grid_strategy.decision_types import (
    GridDecisionConfig,
    GridLayerState,
    TrendBias,
)

SYMBOL = "BTC-USDT-SWAP"
GRID_STEP_PCT = 0.005      # 0.5%，高于 P32 要求的 0.4% 最小间距
LEVELS_PER_SIDE = 5
WARMUP_BARS = 120
FILL_RESET_EVERY = 20      # 模拟订单完成：每 20 根 bar 把 pending 复位为可触发

# 日志捕获：用于把「旧路径没发信号」归因到具体门禁（证据来自生产代码自己的日志）
_LOG_LINES: List[str] = []

_REASON_PATTERNS = (
    ("p32_spacing", re.compile(r"P32:.*reject", re.I)),
    ("signal_throttle", re.compile(r"throttled", re.I)),
    ("fingerprint_dedupe", re.compile(r"deduplicated", re.I)),
    ("extreme_vol_pause", re.compile(r"extreme volatility pause", re.I)),
    ("p28_price_deviation", re.compile(r"P28:.*reject", re.I)),
    ("stoploss_guard", re.compile(r"StoplossGuard", re.I)),
    ("low_profit_lock", re.compile(r"LowProfitPairs", re.I)),
    ("cross_strategy_conflict", re.compile(r"R1:.*cross-strategy", re.I)),
    ("cost_viability", re.compile(r"cost viability|成本生存力", re.I)),
    ("wear_filter", re.compile(r"P1:.*wear", re.I)),
    ("invalid_params", re.compile(r"invalid params", re.I)),
)


def install_log_capture() -> None:
    """接管 loguru，把日志收进内存（不落盘、不打印）。"""
    _LOG_LINES.clear()
    logger.remove()

    def _sink(message: Any) -> None:
        if len(_LOG_LINES) < 20000:
            _LOG_LINES.append(str(message).strip())

    logger.add(_sink, level="DEBUG", format="{message}")


def _drain_logs() -> List[str]:
    lines = list(_LOG_LINES)
    _LOG_LINES.clear()
    return lines


def classify_reason(lines: Sequence[str]) -> Optional[str]:
    for name, pattern in _REASON_PATTERNS:
        for line in lines:
            if pattern.search(line):
                return name
    return None


# ─────────────────────────── 假外部依赖 ───────────────────────────
class FakeOKXClient:
    """只读假客户端：报价随当前 bar 变化，不发起任何网络请求。"""

    def __init__(self) -> None:
        self.price = 0.0
        self.atr_hint = 0.0
        self.calls: List[Tuple[Any, ...]] = []

    def _ticker(self) -> Dict[str, str]:
        price = self.price
        return {
            "instId": SYMBOL,
            "last": f"{price}",
            "bidPx": f"{price * 0.9998}",
            "askPx": f"{price * 1.0002}",
            "bidSz": "10",
            "askSz": "10",
            "vol24h": "100000",
            "ts": str(int(datetime.now().timestamp() * 1000)),
        }

    async def get_ticker_async(self, symbol: str) -> Dict[str, str]:
        self.calls.append(("get_ticker_async", symbol))
        return self._ticker()

    def get_ticker(self, symbol: str) -> Dict[str, str]:
        self.calls.append(("get_ticker", symbol))
        return self._ticker()

    def _klines(self, limit: int, interval_ms: int) -> List[List[str]]:
        now_ms = int(datetime.now().timestamp() * 1000)
        price = self.price or 1.0
        bars: List[List[str]] = []
        for index in range(limit):
            ts = now_ms - (limit - 1 - index) * interval_ms
            bars.append(
                [str(ts), f"{price}", f"{price}", f"{price}", f"{price}", "1000", "100", "1"]
            )
        return bars

    async def get_kline_async(self, symbol: str, bar: str = "1H", limit: int = 100):
        self.calls.append(("get_kline_async", symbol, bar, limit))
        interval = {"1m": 60_000, "15m": 900_000, "1H": ONE_HOUR_MS}.get(bar, ONE_HOUR_MS)
        return self._klines(int(limit), interval)

    def get_kline(self, symbol: str, interval: str = "1H", limit: int = 100):
        self.calls.append(("get_kline", symbol, interval, limit))
        return self._klines(int(limit), ONE_HOUR_MS)

    async def get_account_info_async(self):
        return self.get_account_info()

    def get_account_info(self) -> Dict[str, Any]:
        self.calls.append(("get_account_info",))
        return {
            "totalEq": "1000",
            "availBal": "1000",
            "details": [{"ccy": "USDT", "eq": "1000", "availBal": "1000"}],
        }

    async def get_positions_async(self):
        return self.get_positions()

    def get_positions(self) -> List[Any]:
        self.calls.append(("get_positions",))
        return []

    async def get_orderbook_async(self, symbol: str, depth: int = 5):
        return self.get_orderbook(symbol, depth)

    def get_orderbook(self, symbol: str, depth: int = 5) -> Dict[str, Any]:
        self.calls.append(("get_orderbook", symbol, depth))
        price = self.price or 1.0
        return {
            "asks": [[f"{price * 1.0002 * (1 + 0.0002 * i)}", "5", "0"] for i in range(depth)],
            "bids": [[f"{price * 0.9998 * (1 - 0.0002 * i)}", "5", "0"] for i in range(depth)],
            "ts": str(int(datetime.now().timestamp() * 1000)),
        }

    async def get_instrument_info_async(self, symbol: str):
        return self.get_instrument_info(symbol)

    def get_instrument_info(self, symbol: str) -> Dict[str, str]:
        self.calls.append(("get_instrument_info", symbol))
        return {
            "instId": symbol,
            "ctVal": "0.01",
            "lotSz": "0.0001",
            "minSz": "0.0001",
            "tickSz": "0.1",
            "state": "live",
        }

    async def get_funding_rate_async(self, symbol: str):
        self.calls.append(("get_funding_rate_async", symbol))
        return {"instId": symbol, "fundingRate": "0.0001", "nextFundingTime": "0"}

    def get_funding_rate(self, symbol: str):
        return {"instId": symbol, "fundingRate": "0.0001", "nextFundingTime": "0"}

    def round_price_to_tick(self, symbol: str, price: float) -> float:
        return round(float(price), 4)

    def is_network_degraded(self) -> bool:
        return False


class FakeRedisCache:
    """内存缓存：提供 tick 读取与信号捕获，不持有 redis_client 属性。"""

    def __init__(self) -> None:
        self.signals: List[Dict[str, Any]] = []
        self.store: Dict[str, Any] = {}
        self.tick: Optional[TickData] = None

    def get_tick(self, symbol: str, max_age_seconds: Optional[float] = None):
        if symbol != SYMBOL:
            return None
        return self.tick

    def publish_signal(self, payload: Dict[str, Any]) -> bool:
        self.signals.append(payload)
        return True

    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> bool:
        self.store[key] = value
        return True

    async def set_async(self, key: str, value: Any, ttl: Optional[int] = None) -> bool:
        return self.set(key, value, ttl)

    def get(self, key: str):
        return self.store.get(key)

    async def get_async(self, key: str):
        return self.get(key)

    def delete(self, key: str) -> bool:
        self.store.pop(key, None)
        return True


def build_legacy_config() -> Dict[str, Any]:
    """与决策核默认参数对齐的最小配置（阈值 0.35，关闭节流/去重/反转门禁）。"""
    return {
        "strategies": {
            "grid": {
                "enabled": True,
                "grid_count_min": 4,
                "grid_count_max": 6,
                "martingale_layers": 0,
                "martingale_coefficient": 1.0,
                "atr_period": 14,
                "atr_multiplier": 0.8,
                "volume_profile_period": 30,
                "stop_loss_pct": 0.015,
                "max_stop_loss_pct": 0.035,
                "min_signal_quality": 0.35,
                "sell_signal_quality_cap": 0.85,
                "min_signal_interval": 0.0,
                "signal_cooldown": 0.0,
                "post_exit_cooldown": 0.0,
                "minute_rebound_threshold": 0.0,
                "trend_confirmation_mode": "regime_aware",
                "trend_mode_cooldown": 0.0,
                "tp1_ratio": 0.5,
                "tp1_pct": 0.5,
                "tp2_ratio": 0.4,
                "tp2_pct": 0.85,
                "tp3_ratio": 0.1,
                "tp3_trailing_pct": 0.015,
                "time_exit_after_hours": 48.0,
                "max_hold_hours": 72.0,
                "min_rr_ratio": 0.75,
            }
        },
        "currencies": {
            "tier1_settings": {
                "leverage_min": 2,
                "leverage_max": 5,
                "leverage_default": 3,
                "position_limit": 0.25,
                "grid_spacing_min": 0.005,
                "grid_spacing_max": 0.012,
                "slippage": 0.001,
            },
            "tier1_symbols": ["BTC", "ETH"],
            "tier2_settings": {
                "leverage_min": 3,
                "leverage_max": 5,
                "leverage_default": 5,
                "position_limit": 0.25,
                "grid_spacing_min": 0.009,
                "grid_spacing_max": 0.018,
                "slippage": 0.0015,
            },
            "tier2_symbols": ["XRP", "ARB"],
            "tier3_settings": {
                "leverage_min": 2,
                "leverage_max": 5,
                "leverage_default": 3,
                "position_limit": 0.25,
                "grid_spacing_min": 0.009,
                "grid_spacing_max": 0.025,
                "slippage": 0.002,
            },
            "tier3_symbols": ["SUI"],
        },
        "trading": {
            "taker_fee_rate": 0.0005,
            "maker_fee_rate": 0.0002,
            "trading_capital_ratio": 0.95,
            "grid_allocation": 0.2,
            "min_notional_usd": 5.0,
        },
        "risk": {"max_symbol_position_ratio": 0.7},
        "adaptive_kelly": {},
    }


# ─────────────────────────── 旧路径 ───────────────────────────
class LegacyGridPath:
    def __init__(self) -> None:
        self.client = FakeOKXClient()
        self.cache = FakeRedisCache()
        self.strategy = GridStrategy(build_legacy_config(), self.client, self.cache)
        self.last_price = 0.0

    def reset(self, layers: Tuple[GridLayerState, ...], price: float) -> None:
        self.last_price = 0.0
        self.strategy._grids[SYMBOL] = [self._to_legacy_layer(layer) for layer in layers]
        self.strategy._last_tick_price[SYMBOL] = 0.0
        self.strategy._position_side[SYMBOL] = "buy"
        self.strategy._coin_paused[SYMBOL] = False
        self.strategy._extreme_vol_until.pop(SYMBOL, None)
        self.strategy._actual_grid_spacing[SYMBOL] = GRID_STEP_PCT
        self.strategy._last_signal_time.pop(SYMBOL, None)
        self.strategy._signal_fingerprints.clear()
        self.strategy._grid_pending_at.pop(SYMBOL, None)
        self.strategy._min_signal_interval = 0.0
        self.strategy._signal_cooldown = 0.0
        self.strategy._min_signal_quality = 0.35
        self.strategy._minute_rebound_threshold = 0.0

    @staticmethod
    def _to_legacy_layer(layer: GridLayerState) -> Dict[str, Any]:
        filled: Any = layer.filled
        if filled == "filled":
            filled = True
        elif filled == "":
            filled = False
        return {
            "price": layer.price,
            "side": layer.side,
            "filled": filled,
            "layer": layer.index,
            "quantity": 0,
            "density_factor": 1.0,
            "adjusted_spacing": GRID_STEP_PCT,
        }

    async def step(
        self,
        bar: Bar,
        atr_value: float,
        bias: Optional[TrendBias],
    ) -> Optional[Dict[str, Any]]:
        now = datetime.now().timestamp()
        price = bar.close

        self.client.price = price
        self.cache.tick = TickData(
            symbol=SYMBOL,
            price=price,
            volume=bar.volume,
            bid_price=price * 0.9998,
            bid_volume=10.0,
            ask_price=price * 1.0002,
            ask_volume=10.0,
            timestamp=datetime.now(),
        )
        self.strategy._last_tick_price[SYMBOL] = self.last_price
        self.strategy._atr_cache[SYMBOL] = atr_value
        self.strategy._atr_cache_ts[SYMBOL] = now
        self.strategy._trend_bias_cache[SYMBOL] = {
            "direction": 0 if bias is None else bias.direction,
            "strength": 0.0 if bias is None else bias.strength,
            "ema20": price,
            "ema50": price,
        }
        self.strategy._trend_bias_cache_ts[SYMBOL] = now
        self.strategy._market_data_freshness[SYMBOL] = {
            "latest_bar_ts": now * 1000.0,
            "bar_seconds": 3600.0,
            "updated": now,
        }
        self.strategy._actual_grid_spacing[SYMBOL] = GRID_STEP_PCT

        self.cache.signals.clear()
        await self.strategy._process_tick(SYMBOL)
        self.last_price = price
        return self.cache.signals[-1] if self.cache.signals else None

    def clear_pending(self) -> None:
        """模拟挂单完成/撤销：把 pending 层复位为可再次触发。"""
        for grid in self.strategy._grids.get(SYMBOL, []):
            if grid.get("filled") == "pending":
                grid["filled"] = False
        self.strategy._grid_pending_at.pop(SYMBOL, None)


# ─────────────────────────── 比对 ───────────────────────────
@dataclass
class StepPair:
    ts_ms: int
    ctx_hash: str
    legacy_signal: Optional[Dict[str, Any]]
    core_decision: Any
    legacy_reason: Optional[str]
    core_env: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ParityResult:
    steps: Tuple[StepPair, ...]
    bars: int
    warmup_bars: int
    legacy_intents: int
    core_intents: int
    matched: int
    union: int
    price_mismatch: int
    confidence_mismatch: int
    max_confidence_delta: float
    reason_distribution: Dict[str, int]
    core_rejections: Dict[str, int]
    direction_distribution: Dict[str, int]
    legacy_payload_samples: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def l1_rate(self) -> float:
        return 1.0 if self.union == 0 else self.matched / self.union


def _legacy_key(signal: Optional[Dict[str, Any]]) -> Optional[Tuple[Any, ...]]:
    if not signal:
        return None
    data = signal.get("data", signal)
    return (
        str(data.get("direction", "")).lower(),
        round(float(data.get("price", 0.0)), 8),
        round(float(data.get("confidence", 0.0)), 4),
    )


def _core_key(decision: Any) -> Optional[Tuple[Any, ...]]:
    if not decision.intents:
        return None
    intent = decision.intents[0]
    return (intent.side, round(intent.grid_price, 8), round(intent.confidence, 4))


def run_parity(bars: Sequence[Bar]) -> ParityResult:
    """同一份 bar 序列，分别驱动旧路径与决策核路径，逐 bar 对比。"""
    install_log_capture()

    driver = DecisionDriver(
        symbol=SYMBOL,
        cfg=GridDecisionConfig(min_signal_quality=0.35, minute_rebound_threshold=0.0),
        layers_factory=lambda price: build_symmetric_layers(
            price, LEVELS_PER_SIDE, GRID_STEP_PCT
        ),
        warmup_bars=WARMUP_BARS,
        quality_spread_pct=0.0004,
    )

    legacy = LegacyGridPath()
    initial_price = bars[0].close
    initial_layers = build_symmetric_layers(initial_price, LEVELS_PER_SIDE, GRID_STEP_PCT)
    legacy.reset(initial_layers, initial_price)

    core_layers: Tuple[GridLayerState, ...] = initial_layers
    core_stale = 0
    last_price = 0.0
    pairs: List[StepPair] = []
    reason_distribution: Dict[str, int] = {}
    core_rejections: Dict[str, int] = {}
    legacy_count = 0
    core_count = 0
    matched = 0
    union = 0
    price_mismatch = 0
    confidence_mismatch = 0
    max_conf_delta = 0.0
    samples: List[Dict[str, Any]] = []
    direction_distribution: Dict[str, int] = {}

    async def _run() -> None:
        nonlocal core_layers, core_stale, last_price
        nonlocal legacy_count, core_count, matched, union
        nonlocal price_mismatch, confidence_mismatch, max_conf_delta

        bars_1h = _one_hour_bars(bars)

        for index, bar in enumerate(bars):
            # 模拟订单生命周期：定期把 pending 复位，避免网格被永久占满
            if index > 0 and index % FILL_RESET_EVERY == 0:
                legacy.clear_pending()
                core_layers = tuple(
                    replace(layer, filled="") if layer.filled == "pending" else layer
                    for layer in core_layers
                )
                core_stale = 0

            # 固定 ATR（2% 价格）以隔离非目标变量，保证两条路径看到同一 ATR
            atr_fixed = bar.close * 0.02
            bias = TrendBias(direction=0, strength=0.0, ts_ms=bar.ts_ms)

            legacy_signal = await legacy.step(bar, atr_fixed, bias)
            legacy_logs = _drain_logs()
            legacy_reason = classify_reason(legacy_logs)

            ctx = legacy.strategy._high_risk_quality_margin  # 与旧路径对齐的高风险叠加
            core_ctx = driver.make_context(
                bars=bars,
                bars_1h=bars_1h,
                index=index,
                layers=core_layers,
                last_price=last_price,
                quality_spread_pct=0.0004,
            )
            core_ctx = replace(
                core_ctx,
                atr_1h=atr_fixed,
                # P32 间距门禁上移进核后，M2 比对也需显式给出实际间距（与旧路径注入值一致）
                actual_grid_spacing=GRID_STEP_PCT,
                trend_bias=bias,
                unified_trend=None,
                minute_rebound=None,
                risk_hour_margin=float(ctx or 0.0),
                quality=replace(core_ctx.quality, recent_trade_volumes=(), vol_24h=0.0),
            )

            if index < WARMUP_BARS:
                last_price = bar.close
                continue

            decision = evaluate(core_ctx, driver.cfg)
            core_layers, core_stale = apply_state_patch(
                core_layers, decision.state_patch, core_stale
            )
            last_price = bar.close

            for rejection in decision.rejections:
                core_rejections[rejection.reason_code] = (
                    core_rejections.get(rejection.reason_code, 0) + 1
                )

            core_key = _core_key(decision)
            legacy_key = _legacy_key(legacy_signal)
            if core_key:
                core_count += 1
                direction_distribution[core_key[0]] = (
                    direction_distribution.get(core_key[0], 0) + 1
                )
            if legacy_key:
                legacy_count += 1

            if core_key and legacy_key:
                union += 1
                if core_key == legacy_key:
                    matched += 1
                    delta = abs(core_key[2] - legacy_key[2])
                    max_conf_delta = max(max_conf_delta, delta)
                    if delta > 0.0001:
                        confidence_mismatch += 1
                    if abs(core_key[1] - legacy_key[1]) > 1e-8:
                        price_mismatch += 1
                else:
                    price_mismatch += int(abs(core_key[1] - legacy_key[1]) > 1e-8)
                    delta = abs(core_key[2] - legacy_key[2])
                    max_conf_delta = max(max_conf_delta, delta)
                    confidence_mismatch += int(delta > 0.0001)
            else:
                union += int(bool(core_key) or bool(legacy_key))
                if legacy_reason and core_key and not legacy_key:
                    reason_distribution[legacy_reason] = (
                        reason_distribution.get(legacy_reason, 0) + 1
                    )
                elif legacy_key and not core_key:
                    for rejection in decision.rejections:
                        reason_distribution[f"core:{rejection.reason_code}"] = (
                            reason_distribution.get(f"core:{rejection.reason_code}", 0) + 1
                        )

            if legacy_signal and len(samples) < 5:
                samples.append({"ts_ms": bar.ts_ms, "legacy": legacy_signal})
            pairs.append(
                StepPair(
                    ts_ms=bar.ts_ms,
                    ctx_hash=ctx_hash(core_ctx),
                    legacy_signal=legacy_signal,
                    core_decision=decision,
                    legacy_reason=legacy_reason,
                    core_env={"atr_1h": atr_fixed, "risk_hour_margin": float(ctx or 0.0)},
                )
            )

    asyncio.run(_run())

    return ParityResult(
        steps=tuple(pairs),
        bars=len(bars),
        warmup_bars=WARMUP_BARS,
        legacy_intents=legacy_count,
        core_intents=core_count,
        matched=matched,
        union=union,
        price_mismatch=price_mismatch,
        confidence_mismatch=confidence_mismatch,
        max_confidence_delta=max_conf_delta,
        reason_distribution=reason_distribution,
        core_rejections=core_rejections,
        direction_distribution=direction_distribution,
        legacy_payload_samples=samples,
    )


_ONE_HOUR_CACHE: Dict[int, List[Bar]] = {}


def _one_hour_bars(bars: Sequence[Bar]) -> List[Bar]:
    """按对象 id 缓存 1H 聚合结果，避免每个 bar 重复聚合。"""
    key = id(bars)
    if key not in _ONE_HOUR_CACHE:
        from backtest.decision_driver import aggregate_bars

        _ONE_HOUR_CACHE[key] = aggregate_bars(bars, ONE_HOUR_MS)
    return _ONE_HOUR_CACHE[key]


# ─────────────────────────── 行情生成 ───────────────────────────
def generate_bars(count: int = 1500, seed: int = 20261112, base_price: float = 50_000.0) -> List[Bar]:
    """确定性「正弦均值回归 + 噪声」行情，制造反复穿越网格层的场景。"""
    rng = random.Random(seed)
    start_ms = 1_760_000_000_000
    bars: List[Bar] = []
    previous = base_price
    for index in range(count):
        center = base_price * (1.0 + 0.018 * math.sin(index / 160.0))
        price = max(1.0, center * (1.0 + rng.gauss(0.0, 0.0006)))
        high = max(previous, price) * 1.0004
        low = min(previous, price) * 0.9996
        volume = 100.0 * (1.0 + abs(price - previous) / previous * 800.0)
        bars.append(
            Bar(
                ts_ms=start_ms + index * 60_000,
                open=previous,
                high=high,
                low=low,
                close=price,
                volume=volume,
            )
        )
        previous = price
    return bars


# ─────────────────────────── 报告 ───────────────────────────
def render_markdown(result: ParityResult, generated_at: str) -> str:
    lines: List[str] = []
    lines.append("# P2-1 / M2：grid 决策核与旧策略路径一致性报告（E1）")
    lines.append("")
    lines.append(f"- 生成时间：{generated_at}")
    lines.append(f"- 样本：{result.bars} 根 1m bar（预热 {result.warmup_bars} 根），标的 {SYMBOL}")
    lines.append("- 行情：确定性「正弦均值回归 + 噪声」（seed=20261112），价格围绕基准 ±1.8% 往复穿越网格层")
    lines.append("- 旧路径：真实 `GridStrategy._process_tick`（假 okx_client / 假 redis_cache，注入运行期状态）")
    lines.append("- 新路径：`DecisionDriver.make_context` + `decision_core.evaluate`")
    lines.append(
        "- 输入对齐：逐 bar 同步 价格 / ATR（固定 2% 价格）/ 趋势偏置（中性）/ 高风险叠加；"
        "关闭 1 分钟反转、信号节流、指纹去重"
    )
    lines.append(
        f"- 运行假设：网格间距 {GRID_STEP_PCT:.2%}（满足 P32 的 0.4% 下限）；"
        f"每 {FILL_RESET_EVERY} 根 bar 把 pending 层复位（模拟挂单完成/撤销）；"
        "两条路径各自维护网格状态，互不共享"
    )
    lines.append("")
    lines.append("## 1. 五层断言结果")
    lines.append("")
    lines.append("| 层级 | 断言内容 | 结果 | 说明 |")
    lines.append("|---|---|---|---|")
    lines.append(
        f"| L1 意图序列 | 同一 bar 上「方向+网格价+置信度」完全一致 | "
        f"{result.matched}/{result.union} = {result.l1_rate:.2%} | "
        f"旧路径 {result.legacy_intents} 次，新路径 {result.core_intents} 次 |"
    )
    lines.append(
        "| L2 数量 | 数量相对误差 ≤ 0.5% | 不适用（结构性） | "
        "按已确认边界，`quantity` 不进入决策核，核只给 `quantity_hint`（当前为 None）；"
        "该层验收移至 M3 接入 Adapter 后比对 |"
    )
    lines.append(
        "| L3 止损止盈 | SL/TP 相对误差 ≤ 1e-6 | 不适用（结构性） | "
        "SL/TP 依赖资金/仓位/多级止盈状态，仍在 `_trigger_grid_order` 内计算；"
        "M2 记录旧路径样本供 M3 使用（见第 3 节） |"
    )
    lines.append(
        f"| L4 拒绝/拦截原因 | 分歧归因到具体门禁 | 归因完成，{sum(result.reason_distribution.values())} 处分歧已分类 | "
        "来源为旧路径自身日志（loguru）与新路径原因码 |"
    )
    lines.append(
        f"| L5 数值精度 | 价格严格相等、置信度差 ≤ 1e-4 | "
        f"价格不一致 {result.price_mismatch} 次；置信度不一致 {result.confidence_mismatch} 次；"
        f"最大置信度差 {result.max_confidence_delta:.6f} | 以 8 位/4 位小数统一口径 |"
    )
    lines.append("")
    lines.append("## 2. 分歧归因分布")
    lines.append("")
    directions = ", ".join(
        f"{key}={value}" for key, value in sorted(result.direction_distribution.items())
    ) or "-"
    lines.append(f"信号方向覆盖（新路径）：{directions}")
    lines.append("")
    if result.reason_distribution:
        lines.append("| 原因 | 次数 |")
        lines.append("|---|---|")
        for reason, count in sorted(result.reason_distribution.items(), key=lambda x: -x[1]):
            lines.append(f"| {reason} | {count} |")
    else:
        lines.append("无分歧。")
    lines.append("")
    lines.append("### 2.1 新路径拒绝原因码分布（全量，含双方都未触发的 bar）")
    lines.append("")
    if result.core_rejections:
        lines.append("| 原因码 | 次数 |")
        lines.append("|---|---|")
        for reason, count in sorted(result.core_rejections.items(), key=lambda x: -x[1])[:15]:
            lines.append(f"| {reason} | {count} |")
    else:
        lines.append("无。")
    lines.append("")
    lines.append("## 3. 旧路径信号样本（供 M3 对齐 SL/TP 与数量）")
    lines.append("")
    if result.legacy_payload_samples:
        for sample in result.legacy_payload_samples:
            data = sample["legacy"].get("data", sample["legacy"])
            lines.append(
                f"- ts={sample['ts_ms']} direction={data.get('direction')} "
                f"price={data.get('price')} qty={data.get('quantity')} "
                f"confidence={data.get('confidence')} sl={data.get('stop_loss')} "
                f"tp={data.get('take_profit')}"
            )
    else:
        lines.append("未捕获旧路径信号。")
    lines.append("")
    lines.append("## 4. 首批分歧明细（含 ctx_hash 便于复现）")
    lines.append("")
    divergences = 0
    for pair in result.steps:
        legacy_key = _legacy_key(pair.legacy_signal)
        core_key = _core_key(pair.core_decision)
        if legacy_key == core_key:
            continue
        divergences += 1
        if divergences > 10:
            break
        core_rejections = (
            ", ".join(r.reason_code for r in pair.core_decision.rejections[:3]) or "-"
        )
        lines.append(
            f"- ts={pair.ts_ms} ctx_hash=`{pair.ctx_hash[:16]}…` "
            f"legacy={legacy_key} core={core_key} "
            f"legacy_reason={pair.legacy_reason} core_rejections=[{core_rejections}]"
        )
    if divergences == 0:
        lines.append("无分歧。")
    lines.append("")
    lines.append("## 5. 结论")
    lines.append("")
    lines.append(
        f"- 旧路径与新路径在 {result.union} 个「至少一方产生意图」的 bar 上，"
        f"完全一致 {result.matched} 个（{result.l1_rate:.2%}）。"
    )
    if result.l1_rate >= 1.0:
        lines.append(
            "- 在输入完全对齐、执行侧门禁被关闭/满足的条件下，决策核与旧路径的信号序列"
            "完全一致（方向、网格价、置信度逐项相等），说明纯函数抽取未改变判定语义。"
        )
        lines.append(
            "- 仍需注意：本次比对刻意绕开了 `_trigger_grid_order` 的执行侧门禁"
            "（间距/成本/节流/守卫），它们不在决策核内。M3 接入 Adapter 时必须决定"
            "「上移进核」还是「留在 Adapter 并在 L1 比对中豁免」，否则实盘口径会再次分叉。"
        )
    else:
        lines.append(
            "- L1 未达 100% 的原因已在第 2 节归因：旧路径 `_trigger_grid_order` 中仍有一批"
            "执行侧门禁（间距/成本/节流/守卫）不在决策核内；这正是 M3 需要决定"
            "「上移进核」还是「明确留在 Adapter 并从 L1 比对中豁免」的清单。"
        )
    lines.append(
        "- L2/L3 为结构性不适用（按已确认边界，数量与 SL/TP 不进核），"
        "M3 接入 Adapter 后需以本报告第 3 节样本为基准补齐验证。"
    )
    if len(result.direction_distribution) < 2:
        lines.append(
            "- 覆盖度提示：本次信号方向单一，另一侧（buy/sell）未被充分触发；"
            "M3 需补一组反向行情样本，避免只验证了一半路径。"
        )
    lines.append("")
    return "\n".join(lines)
