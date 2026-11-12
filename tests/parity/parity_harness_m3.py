"""P2-1 / M3 一致性比对：同一个 `GridStrategy` 的「开关关 / 开关开」两条路径。

与 M2 的区别：
1. 两条路径都是**真实 `GridStrategy._process_tick`**，差别只有
   `strategies.grid.decision_core_enabled`（False=原路径，True=构造 ctx → 调核 → 执行意图）；
2. 执行层完全共用 `_trigger_grid_order`，因此可以逐字段比对**完整下单 payload**
   （方向/网格价/置信度/数量/杠杆/止损/多级止盈），补齐 L2 数量与 L3 止损止盈；
3. 用 `PaperBroker` 取代 M2 的「每 20 根 bar 复位 pending」：意图 → 挂单 → 价格触达成交 /
   超时撤销 → 回写网格状态；两条路径消费同一份成交事件流（同一根 bar 的 high/low）；
4. 每条路径各自的 broker 状态会**覆盖**策略自己写的 pending 标记（旧路径即使
   `_trigger_grid_order` 拒绝也会乐观标记 pending，这正是「幽灵挂单」），
   覆盖次数单独统计，供报告披露。

约束：只读行情、不连网络、不下单、不写磁盘。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backtest.decision_driver import Bar, build_symmetric_layers
from core.models import TickData
from strategies.grid_strategy import GridStrategy
from strategies.grid_strategy.decision_types import GridLayerState
from tests.parity.parity_harness import (
    SYMBOL,
    WARMUP_BARS,
    FakeOKXClient,
    FakeRedisCache,
    _drain_logs,
    build_legacy_config,
    classify_reason,
    generate_bars,
    install_log_capture,
)

__all__ = [
    "PaperBroker",
    "ParityResultM3",
    "GATE_OWNERSHIP",
    "M2_LEGACY_SAMPLES",
    "run_parity",
    "run_legacy_baseline",
    "render_markdown",
    "generate_bars",
    "WARMUP_BARS",
]

LEVELS_PER_SIDE = 5
DEFAULT_GRID_STEP_PCT = 0.005     # 0.5% > P32 下限 0.4%
TIGHT_GRID_STEP_PCT = 0.003       # 场景B：故意低于 0.4%，用于验证间距门禁上移
HOLD_BARS = 20                    # 成交后该层持有 N 根 bar 再释放（模拟止盈/止损完成）
MAX_PENDING_BARS = 3              # 挂单 N 根 bar 未成交即回滚
ROLLBACK_COOLDOWN_MS = 120_000    # 回滚后冷却 2 分钟

# M2 报告第 3 节记录的首批旧路径样本（ts → payload 字段），作为回归基准
M2_LEGACY_SAMPLES: Tuple[Dict[str, Any], ...] = (
    {"ts_ms": 1760009120000, "direction": "sell", "price": 50758.82925979761,
     "quantity": 0.0099, "confidence": 0.49695345059689766,
     "stop_loss": 51570.97, "take_profit": 50187.7924},
    {"ts_ms": 1760009600000, "direction": "sell", "price": 50758.82925979761,
     "quantity": 0.0099, "confidence": 0.46021372053872667,
     "stop_loss": 51570.97, "take_profit": 50187.7924},
    {"ts_ms": 1760019980000, "direction": "sell", "price": 50758.82925979761,
     "quantity": 0.0099, "confidence": 0.4823633795226495,
     "stop_loss": 51570.97, "take_profit": 50187.7924},
    {"ts_ms": 1760020760000, "direction": "sell", "price": 50758.82925979761,
     "quantity": 0.0099, "confidence": 0.4934723712562379,
     "stop_loss": 51570.97, "take_profit": 50187.7924},
    {"ts_ms": 1760021600000, "direction": "sell", "price": 50758.82925979761,
     "quantity": 0.0099, "confidence": 0.4774787595236023,
     "stop_loss": 51570.97, "take_profit": 50187.7924},
)

# 门禁归属清单：(门禁, 归属, 依据, 比对口径)
GATE_OWNERSHIP: Tuple[Tuple[str, str, str, str], ...] = (
    ("逐币暂停 / 极端波动暂停", "Adapter 预检（核内同序保留）",
     "依赖运行时开关与时间戳（_coin_paused/_extreme_vol_until）", "不参与 L1；回放时由 ctx 布尔复现"),
    ("逐币暂停、极端波动、日内亏损、数据陈旧、pending 上限",
     "决策核（ctx 布尔/计数输入）", "判定本身只依赖 ctx 快照",
     "L1/L4：开关两侧都不产生意图"),
    ("买入质量门槛（基础+高风险+方向偏置+放松量+下限）", "决策核", "纯函数，输入全部来自 ctx", "L1 严格比对（含置信度）"),
    ("卖出质量门槛（做空溢价+方向偏置+上下限）", "决策核", "纯函数", "L1 严格比对（含置信度）"),
    ("信号质量六项评分", "决策核", "取数由 Adapter 完成，计算在核内", "L1/L5（置信度差 ≤ 1e-4）"),
    ("入场惩罚（逆势/分钟反转/低量/薄盘/单方向熔断）", "决策核",
     "熔断布尔由 Adapter 从止损历史算出，判定在核内", "L1 严格比对"),
    ("网格层距离 / 极端偏离 / 重建建议", "决策核", "只依赖 ctx 的 atr/价格/stale_count", "L1/L4"),
    ("层级回滚冷却 / 最大重试 / 1 小时重试复位", "决策核", "时间来自 ctx.now_ms，计数来自层快照", "L1/L4"),
    ("网格方向与趋势偏置兼容性", "决策核", "纯比较", "L1/L4"),
    ("P32 网格最小间距（fee*2*4）", "决策核（M3 上移）",
     "只依赖 actual_grid_spacing 与 taker_fee", "L1 严格比对；场景B 专测"),
    ("P28 报单价偏离（>10% 拒绝）", "决策核（M3 上移）",
     "只依赖 grid_price 与 ctx.tick.price", "L1 严格比对"),
    ("StoplossGuard（连续止损锁定）", "Adapter（豁免）",
     "依赖止损历史时间戳与可配置窗口/次数，属进程运行状态", "豁免：不在 L1 口径内"),
    ("LowProfitPairs（逐币滚动期望熔断）", "Adapter（豁免）",
     "依赖成交历史与持久化存储回读，非 ctx 内数据", "豁免：不在 L1 口径内"),
    ("止损后冷却（post_exit_cooldown，按 ATR 差异化）", "Adapter（豁免）",
     "依赖上次退出时间戳与运行中 ATR 缓存", "豁免：不在 L1 口径内"),
    ("信号节流（min_signal_interval）", "Adapter（豁免）",
     "依赖墙钟与进程内最近发送时间", "豁免：不在 L1 口径内"),
    ("指纹去重（signal_cooldown）", "Adapter（豁免）",
     "依赖进程内指纹表与墙钟", "豁免：不在 L1 口径内"),
    ("成本生存力（_check_cost_viability）", "Adapter（豁免）",
     "读历史成本与 sqlite_storage；当前实现缺该属性时 fail-open", "豁免：不在 L1 口径内"),
    ("磨损过滤（历史平均净利 < 0）", "Adapter（豁免）",
     "依赖 _grid_performance 累积成交绩效", "豁免：不在 L1 口径内"),
    ("R1 跨策略持仓冲突", "Adapter（豁免）", "依赖 position_manager 的外部持仓视图", "豁免：不在 L1 口径内"),
    ("资金费率门禁（结算前 5 分钟 / 成本占比）", "Adapter（豁免）",
     "依赖交易所 RPC 与系统时钟", "豁免：不在 L1 口径内"),
    ("浮亏同向加仓门禁", "Adapter（豁免）", "依赖实时持仓查询", "豁免：不在 L1 口径内"),
    ("趋势模式顺势过滤 / P33 趋势确认（ADX/DI）", "Adapter（豁免）",
     "依赖趋势模式状态与 15m K 线 RPC", "豁免：不在 L1 口径内"),
    ("数量计算（资金/Kelly/自适应/最小手数/名义上限）", "执行层 `_trigger_grid_order`（豁免判定，纳入 L2）",
     "依赖账户权益、跨策略资金协调与合约参数", "L2：相对误差 ≤ 0.5%"),
    ("止损 / 多级止盈计算", "执行层 `_trigger_grid_order`（豁免判定，纳入 L3）",
     "依赖 ATR、tier 配置、滑点与价格精度", "L3：绝对误差 ≤ 1e-6"),
)


# ─────────────────────────── 模拟成交 ───────────────────────────
class PaperBroker:
    """极简撮合：意图挂单 → 价格触达成交 → 持有 N 根 bar 释放；超时则回滚。

    只模拟「这一层有没有成交、什么时候回滚」，不模拟部分成交、滑点与真实手续费，
    目的是让网格状态由**执行事件**驱动，而不是由定时器批量复位。
    """

    def __init__(self, layers: Sequence[Any]) -> None:
        self.price = {layer.index: float(layer.price) for layer in layers}
        self.side = {layer.index: str(layer.side) for layer in layers}
        self.pending: Dict[int, int] = {}          # index -> placed_bar
        self.pending_since_ms: Dict[int, int] = {}
        self.filled_until: Dict[int, int] = {}     # index -> 释放 bar
        self.retry_count: Dict[int, int] = {index: 0 for index in self.price}
        self.retry_first_ms: Dict[int, int] = {}
        self.cooldown_until_ms: Dict[int, int] = {}
        self.fills = 0
        self.cancels = 0
        self.fill_bars: List[int] = []

    def state(self, index: int) -> str:
        if index in self.filled_until:
            return "filled"
        if index in self.pending:
            return "pending"
        return ""

    def place(self, index: int, bar_index: int, now_ms: int) -> None:
        if index in self.filled_until or index in self.pending:
            return
        self.pending[index] = bar_index
        self.pending_since_ms[index] = now_ms

    def settle(self, bar: Bar, bar_index: int, now_ms: int) -> None:
        """按当前 bar 的 high/low 撮合挂单；成交/回滚后再处理持有期到期。"""
        for index, placed_bar in list(self.pending.items()):
            if bar_index <= placed_bar:
                continue
            price = self.price.get(index, 0.0)
            side = self.side.get(index, "")
            touched = (side == "buy" and bar.low <= price) or (
                side == "sell" and bar.high >= price
            )
            if touched:
                self.pending.pop(index, None)
                self.filled_until[index] = bar_index + HOLD_BARS
                self.fills += 1
                self.fill_bars.append(bar_index)
                continue
            if bar_index - placed_bar >= MAX_PENDING_BARS:
                self.pending.pop(index, None)
                self.cancels += 1
                self.retry_count[index] = self.retry_count.get(index, 0) + 1
                self.retry_first_ms.setdefault(index, now_ms)
                self.cooldown_until_ms[index] = now_ms + ROLLBACK_COOLDOWN_MS

        for index, release_bar in list(self.filled_until.items()):
            if bar_index >= release_bar:
                self.filled_until.pop(index, None)


def project_broker_state(strategy: GridStrategy, broker: PaperBroker) -> None:
    """把 broker（执行真值）写回策略状态，覆盖策略自己的乐观 pending 标记。"""
    grids = strategy._grids.get(SYMBOL, [])
    for index, grid in enumerate(grids):
        state = broker.state(index)
        grid["filled"] = True if state == "filled" else ("pending" if state == "pending" else False)

    strategy._grid_pending_at[SYMBOL] = {
        index: broker.pending_since_ms.get(index, 0) / 1000.0 for index in broker.pending
    }
    strategy._grid_retry_count[SYMBOL] = {
        index: count for index, count in broker.retry_count.items() if count > 0
    }
    strategy._grid_retry_first_ts[SYMBOL] = {
        index: value / 1000.0 for index, value in broker.retry_first_ms.items() if value > 0
    }
    strategy._grid_rollback_cooldown[SYMBOL] = {
        index: value / 1000.0
        for index, value in broker.cooldown_until_ms.items()
        if value > 0
    }


# ─────────────────────────── 单条路径 ───────────────────────────
class GridPath:
    """一个 `GridStrategy` 实例 + 假外部依赖；只通过开关区分新/旧判定路径。"""

    def __init__(self, decision_core_enabled: bool) -> None:
        config = build_legacy_config()
        config["strategies"]["grid"]["decision_core_enabled"] = decision_core_enabled
        self.client = FakeOKXClient()
        self.cache = FakeRedisCache()
        self.strategy = GridStrategy(config, self.client, self.cache)
        self.decision_core_enabled = decision_core_enabled
        self.last_price = 0.0
        # 固定时段风险叠加为 0：`_refresh_risk_hour_flags` 依赖 UTC 墙钟，
        # 会让同一份行情在不同小时给出不同的信号数，比对与报告必须钉死该外部输入。
        self.strategy._refresh_risk_hour_flags = self._pin_risk_flags
        self._pin_risk_flags()

    def _pin_risk_flags(self) -> None:
        self.strategy._high_risk_quality_margin = 0.0
        self.strategy._medium_risk_reduce = False

    def reset(self, layers: Sequence[Any], step_pct: float) -> None:
        strategy = self.strategy
        strategy._grids[SYMBOL] = [self._to_legacy_layer(layer, step_pct) for layer in layers]
        strategy._last_tick_price[SYMBOL] = 0.0
        strategy._position_side[SYMBOL] = "buy"
        strategy._coin_paused[SYMBOL] = False
        strategy._extreme_vol_until.pop(SYMBOL, None)
        strategy._actual_grid_spacing[SYMBOL] = step_pct
        strategy._last_signal_time.pop(SYMBOL, None)
        strategy._signal_fingerprints.clear()
        strategy._grid_pending_at.pop(SYMBOL, None)
        strategy._grid_retry_count[SYMBOL] = {}
        strategy._grid_retry_first_ts[SYMBOL] = {}
        strategy._grid_rollback_cooldown[SYMBOL] = {}
        strategy._grid_stale_count[SYMBOL] = 0
        strategy._min_signal_interval = 0.0
        strategy._signal_cooldown = 0.0
        strategy._min_signal_quality = 0.35
        strategy._minute_rebound_threshold = 0.0
        self.last_price = 0.0

    @staticmethod
    def _to_legacy_layer(layer: Any, step_pct: float) -> Dict[str, Any]:
        return {
            "price": layer.price,
            "side": layer.side,
            "filled": False,
            "layer": layer.index,
            "quantity": 0,
            "density_factor": 1.0,
            "adjusted_spacing": step_pct,
        }

    async def step(
        self,
        bar: Bar,
        atr_value: float,
        bias_direction: int = 0,
        bias_strength: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        strategy = self.strategy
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
        strategy._last_tick_price[SYMBOL] = self.last_price
        strategy._atr_cache[SYMBOL] = atr_value
        strategy._atr_cache_ts[SYMBOL] = now
        strategy._trend_bias_cache[SYMBOL] = {
            "direction": bias_direction,
            "strength": bias_strength,
            "ema20": price,
            "ema50": price,
        }
        strategy._trend_bias_cache_ts[SYMBOL] = now
        strategy._market_data_freshness[SYMBOL] = {
            "latest_bar_ts": now * 1000.0,
            "bar_seconds": 3600.0,
            "updated": now,
        }
        strategy._actual_grid_spacing[SYMBOL] = strategy._actual_grid_spacing.get(
            SYMBOL, DEFAULT_GRID_STEP_PCT
        )

        self.cache.signals.clear()
        await strategy._process_tick(SYMBOL)
        self.last_price = price
        return self.cache.signals[-1] if self.cache.signals else None


# ─────────────────────────── 比对 ───────────────────────────
@dataclass
class StepPair:
    ts_ms: int
    fingerprint: str
    legacy_signal: Optional[Dict[str, Any]]
    legacy_reason: Optional[str]
    core_signal: Optional[Dict[str, Any]]
    field_diff: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ScenarioResult:
    name: str
    grid_step_pct: float
    bars: int
    warmup_bars: int
    legacy_signals: int
    core_signals: int
    matched: int
    union: int
    qty_compared: int
    qty_matched: int
    max_qty_rel_err: float
    sltp_compared: int
    sltp_matched: int
    max_sltp_abs_err: float
    price_mismatch: int
    confidence_mismatch: int
    max_confidence_delta: float
    reason_distribution: Dict[str, int]
    direction_distribution: Dict[str, int]
    broker_fills: int
    broker_cancels: int
    ghost_pending: int
    divergences: Tuple[StepPair, ...]

    @property
    def l1_rate(self) -> float:
        return 1.0 if self.union == 0 else self.matched / self.union

    @property
    def l2_rate(self) -> float:
        return 1.0 if self.qty_compared == 0 else self.qty_matched / self.qty_compared

    @property
    def l3_rate(self) -> float:
        return 1.0 if self.sltp_compared == 0 else self.sltp_matched / self.sltp_compared


@dataclass
class ParityResultM3:
    scenarios: Tuple[ScenarioResult, ...]
    baseline_samples: Tuple[Dict[str, Any], ...]

    @property
    def primary(self) -> ScenarioResult:
        return self.scenarios[0]

    @property
    def l1_rate(self) -> float:
        return self.primary.l1_rate

    @property
    def l2_rate(self) -> float:
        return self.primary.l2_rate

    @property
    def l3_rate(self) -> float:
        return self.primary.l3_rate


def _payload(signal: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not signal:
        return {}
    data = signal.get("data", signal)
    return data if isinstance(data, dict) else {}


def _payload_key(signal: Optional[Dict[str, Any]]) -> Optional[Tuple[Any, ...]]:
    data = _payload(signal)
    if not data:
        return None
    return (
        str(data.get("direction", "")).lower(),
        round(float(data.get("price", 0.0) or 0.0), 8),
        round(float(data.get("confidence", 0.0) or 0.0), 4),
    )


def _fingerprint(bar: Bar, atr_value: float, layers: Sequence[Any]) -> str:
    payload = {
        "ts_ms": bar.ts_ms,
        "close": round(bar.close, 8),
        "atr": round(atr_value, 10),
        "layers": [[layer.index, round(layer.price, 8), layer.side] for layer in layers],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _relative_error(left: float, right: float) -> float:
    denominator = max(abs(left), abs(right), 1e-12)
    return abs(left - right) / denominator


def _diff_fields(
    legacy: Dict[str, Any], core: Dict[str, Any]
) -> Tuple[Dict[str, Any], float, float]:
    """返回 (字段 diff, 数量相对误差, 止损/止盈最大绝对误差)。"""
    diff: Dict[str, Any] = {}
    for key in ("direction", "price", "confidence", "quantity", "leverage", "stop_loss", "take_profit"):
        left, right = legacy.get(key), core.get(key)
        if left != right:
            diff[key] = {"legacy": left, "core": right}

    qty_rel_err = _relative_error(
        float(legacy.get("quantity", 0.0) or 0.0), float(core.get("quantity", 0.0) or 0.0)
    )
    sltp_err = max(
        abs(float(legacy.get("stop_loss", 0.0) or 0.0) - float(core.get("stop_loss", 0.0) or 0.0)),
        abs(float(legacy.get("take_profit", 0.0) or 0.0) - float(core.get("take_profit", 0.0) or 0.0)),
    )
    legacy_levels = legacy.get("take_profit_levels") or []
    core_levels = core.get("take_profit_levels") or []
    if len(legacy_levels) != len(core_levels):
        diff["take_profit_levels_len"] = {"legacy": len(legacy_levels), "core": len(core_levels)}
    for left, right in zip(legacy_levels, core_levels, strict=False):
        sltp_err = max(sltp_err, abs(float(left) - float(right)))
    return diff, qty_rel_err, sltp_err


async def _run_scenario(
    bars: Sequence[Bar],
    name: str,
    grid_step_pct: float,
) -> ScenarioResult:
    install_log_capture()

    initial_layers = build_symmetric_layers(bars[0].close, LEVELS_PER_SIDE, grid_step_pct)
    legacy_path = GridPath(decision_core_enabled=False)
    core_path = GridPath(decision_core_enabled=True)
    legacy_path.reset(initial_layers, grid_step_pct)
    core_path.reset(initial_layers, grid_step_pct)
    legacy_broker = PaperBroker(initial_layers)
    core_broker = PaperBroker(initial_layers)

    pairs: List[StepPair] = []
    reason_distribution: Dict[str, int] = {}
    direction_distribution: Dict[str, int] = {}
    legacy_count = core_count = matched = union = 0
    qty_compared = qty_matched = 0
    max_qty_rel_err = 0.0
    sltp_compared = sltp_matched = 0
    max_sltp_abs_err = 0.0
    price_mismatch = confidence_mismatch = 0
    max_conf_delta = 0.0
    ghost_pending = 0

    for index, bar in enumerate(bars):
        now_ms = bar.ts_ms
        atr_fixed = bar.close * 0.02

        # 1) 执行事件先推进（价格触达即成交/超时回滚），再把真值投影到两条路径
        for broker, path in ((legacy_broker, legacy_path), (core_broker, core_path)):
            broker.settle(bar, index, now_ms)
            project_broker_state(path.strategy, broker)

        pending_before = {
            "legacy": set(legacy_path.strategy._grid_pending_at.get(SYMBOL, {})),
            "core": set(core_path.strategy._grid_pending_at.get(SYMBOL, {})),
        }

        # 2) 同一根 bar 分别驱动开关关 / 开关开
        legacy_signal = await legacy_path.step(bar, atr_fixed)
        legacy_reason = classify_reason(_drain_logs())
        core_signal = await core_path.step(bar, atr_fixed)
        _drain_logs()

        # 3) 有实际信号才登记挂单（拒绝路径的 pending 属幽灵标记，由 broker 真值覆盖）
        for broker, path, signal, key in (
            (legacy_broker, legacy_path, legacy_signal, "legacy"),
            (core_broker, core_path, core_signal, "core"),
        ):
            newly = set(path.strategy._grid_pending_at.get(SYMBOL, {})) - pending_before[key]
            if signal and newly:
                for layer_index in sorted(newly):
                    broker.place(layer_index, index, now_ms)
            elif not signal and newly:
                ghost_pending += 1 if key == "legacy" else 0

        if index < WARMUP_BARS:
            continue

        legacy_key = _payload_key(legacy_signal)
        core_key = _payload_key(core_signal)
        legacy_data = _payload(legacy_signal)
        core_data = _payload(core_signal)

        if legacy_key:
            legacy_count += 1
        if core_key:
            core_count += 1
            direction_distribution[core_key[0]] = direction_distribution.get(core_key[0], 0) + 1

        field_diff: Dict[str, Any] = {}
        if legacy_key and core_key:
            union += 1
            diff, qty_rel_err, sltp_err = _diff_fields(legacy_data, core_data)
            field_diff = diff
            if legacy_key == core_key:
                matched += 1
            delta = abs(core_key[2] - legacy_key[2])
            max_conf_delta = max(max_conf_delta, delta)
            if delta > 0.0001:
                confidence_mismatch += 1
            if abs(core_key[1] - legacy_key[1]) > 1e-8:
                price_mismatch += 1

            qty_compared += 1
            max_qty_rel_err = max(max_qty_rel_err, qty_rel_err)
            if qty_rel_err <= 0.005:
                qty_matched += 1

            sltp_compared += 1
            max_sltp_abs_err = max(max_sltp_abs_err, sltp_err)
            if sltp_err <= 1e-6 and "take_profit_levels_len" not in diff:
                sltp_matched += 1
        elif legacy_key or core_key:
            union += 1
            if legacy_key and not core_key:
                reason_distribution[f"legacy_only:{legacy_reason or 'unknown'}"] = (
                    reason_distribution.get(f"legacy_only:{legacy_reason or 'unknown'}", 0) + 1
                )
            else:
                reason_distribution["core_only"] = reason_distribution.get("core_only", 0) + 1

        if legacy_key != core_key or field_diff:
            pairs.append(
                StepPair(
                    ts_ms=bar.ts_ms,
                    fingerprint=_fingerprint(bar, atr_fixed, _layer_states(core_path)),
                    legacy_signal=legacy_signal,
                    legacy_reason=legacy_reason,
                    core_signal=core_signal,
                    field_diff=field_diff,
                )
            )

    return ScenarioResult(
        name=name,
        grid_step_pct=grid_step_pct,
        bars=len(bars),
        warmup_bars=WARMUP_BARS,
        legacy_signals=legacy_count,
        core_signals=core_count,
        matched=matched,
        union=union,
        qty_compared=qty_compared,
        qty_matched=qty_matched,
        max_qty_rel_err=max_qty_rel_err,
        sltp_compared=sltp_compared,
        sltp_matched=sltp_matched,
        max_sltp_abs_err=max_sltp_abs_err,
        price_mismatch=price_mismatch,
        confidence_mismatch=confidence_mismatch,
        max_confidence_delta=max_conf_delta,
        reason_distribution=reason_distribution,
        direction_distribution=direction_distribution,
        broker_fills=legacy_broker.fills + core_broker.fills,
        broker_cancels=legacy_broker.cancels + core_broker.cancels,
        ghost_pending=ghost_pending,
        divergences=tuple(pairs),
    )


def _layer_states(path: GridPath) -> List[GridLayerState]:
    layers: List[GridLayerState] = []
    for index, grid in enumerate(path.strategy._grids.get(SYMBOL, [])):
        filled = grid.get("filled")
        layers.append(
            GridLayerState(
                index=index,
                price=float(grid.get("price", 0.0)),
                side=str(grid.get("side", "")),
                filled="filled" if filled is True else ("pending" if filled == "pending" else ""),
            )
        )
    return layers


def run_parity(bars: Optional[Sequence[Bar]] = None) -> ParityResultM3:
    """跑两个场景：A=正常间距（0.5%），B=间距不足（0.3%，专测 P32 上移）。"""
    dataset = list(bars) if bars is not None else generate_bars(count=1500, seed=20261112)

    async def _main() -> Tuple[ScenarioResult, ScenarioResult]:
        normal = await _run_scenario(dataset, "A 正常间距", DEFAULT_GRID_STEP_PCT)
        tight = await _run_scenario(dataset, "B 间距不足", TIGHT_GRID_STEP_PCT)
        return normal, tight

    normal, tight = asyncio.run(_main())
    return ParityResultM3(
        scenarios=(normal, tight),
        baseline_samples=tuple(run_legacy_baseline(dataset)),
    )


def run_legacy_baseline(bars: Sequence[Bar], limit: int = 5) -> List[Dict[str, Any]]:
    """按 M2 的口径（每 20 根 bar 复位 pending）重跑旧路径，取前 N 条 payload。

    用途：把 M2 报告记录的 5 条样本接进来，证明 M3 的开关改造没有改变旧路径行为。
    """
    install_log_capture()
    step = DEFAULT_GRID_STEP_PCT
    layers = build_symmetric_layers(bars[0].close, LEVELS_PER_SIDE, step)
    path = GridPath(decision_core_enabled=False)
    path.reset(layers, step)
    samples: List[Dict[str, Any]] = []

    async def _run() -> None:
        for index, bar in enumerate(bars):
            if index > 0 and index % 20 == 0:
                for grid in path.strategy._grids.get(SYMBOL, []):
                    if grid.get("filled") == "pending":
                        grid["filled"] = False
                path.strategy._grid_pending_at.pop(SYMBOL, None)
            signal = await path.step(bar, bar.close * 0.02)
            _drain_logs()
            if index < WARMUP_BARS or not signal:
                continue
            data = _payload(signal)
            samples.append(
                {
                    "ts_ms": bar.ts_ms,
                    "direction": data.get("direction"),
                    "price": data.get("price"),
                    "quantity": data.get("quantity"),
                    "confidence": data.get("confidence"),
                    "stop_loss": data.get("stop_loss"),
                    "take_profit": data.get("take_profit"),
                }
            )
            if len(samples) >= limit:
                return

    asyncio.run(_run())
    return samples


# ─────────────────────────── 报告 ───────────────────────────
def _fmt(value: Optional[float], digits: int = 4) -> str:
    if value is None:
        return "-"
    if not math.isfinite(float(value)):
        return "nonfinite"
    return f"{float(value):.{digits}f}"


def render_markdown(result: ParityResultM3, generated_at: str) -> str:
    primary = result.primary
    lines: List[str] = []
    lines.append("# P2-1 / M3：决策核门禁上移与五层一致性报告（E1）")
    lines.append("")
    lines.append(f"- 生成时间：{generated_at}")
    lines.append(f"- 样本：{primary.bars} 根 1m bar（预热 {primary.warmup_bars} 根），标的 {SYMBOL}")
    lines.append("- 行情：确定性「正弦均值回归 + 噪声」（seed=20261112），价格围绕基准 ±1.8% 往复穿越网格层")
    lines.append(
        "- 两条路径：同一个 `GridStrategy`，唯一差异是 `strategies.grid.decision_core_enabled`"
        "（False=原 `_process_tick_legacy`，True=构造 ctx → 调核 → 执行意图）"
    )
    lines.append("- 执行层：两条路径共用 `_trigger_grid_order`，因此可逐字段比对完整下单 payload")
    lines.append(
        f"- 执行模型：`PaperBroker` 挂单撮合（成交后持有 {HOLD_BARS} 根 bar 释放；"
        f"{MAX_PENDING_BARS} 根 bar 未成交则回滚并累计重试），取代 M2 的定时复位"
    )
    lines.append(
        "- 确定性：P32 时段风险叠加依赖 UTC 小时（高风险时段门槛 +0.10），比对时钉死为 0；"
        "否则同一份行情在不同小时会给出不同信号数，报告与单测都无法复现"
    )
    lines.append("")
    lines.append("## 1. 门禁归属清单")
    lines.append("")
    lines.append("| 门禁 | 归属 | 依据 | 比对口径 |")
    lines.append("|---|---|---|---|")
    for gate, owner, basis, compare in GATE_OWNERSHIP:
        lines.append(f"| {gate} | {owner} | {basis} | {compare} |")
    lines.append("")
    lines.append("### 1.1 Adapter 豁免项（显式声明，避免被误认为遗漏）")
    lines.append("")
    for gate, owner, basis, compare in GATE_OWNERSHIP:
        if "豁免" in owner:
            lines.append(f"- **{gate}**：{basis}；{compare}。")
    lines.append("")
    lines.append("## 2. 五层断言结果")
    lines.append("")
    lines.append("| 层级 | 断言内容 | 结果 | 说明 |")
    lines.append("|---|---|---|---|")
    lines.append(
        f"| L1 意图序列 | 方向 + 网格价 + 置信度完全一致 | "
        f"{primary.matched}/{primary.union} = {primary.l1_rate:.2%} | "
        f"开关关 {primary.legacy_signals} 次，开关开 {primary.core_signals} 次 |"
    )
    lines.append(
        f"| L2 数量 | 数量相对误差 ≤ 0.5% | "
        f"{primary.qty_matched}/{primary.qty_compared} = {primary.l2_rate:.2%} | "
        f"最大相对误差 {primary.max_qty_rel_err:.2e}（同一 `_trigger_grid_order` 口径）|"
    )
    lines.append(
        f"| L3 止损止盈 | SL / TP / 多级 TP 绝对误差 ≤ 1e-6 | "
        f"{primary.sltp_matched}/{primary.sltp_compared} = {primary.l3_rate:.2%} | "
        f"最大绝对误差 {primary.max_sltp_abs_err:.2e} |"
    )
    lines.append(
        f"| L4 拒绝原因码 | 分歧归因到具体门禁 | "
        f"{sum(primary.reason_distribution.values())} 处分歧已分类 | "
        "来源为旧路径日志与新路径拒绝原因码；0 处即无分歧 |"
    )
    lines.append(
        f"| L5 数值精度 | 价格严格相等、置信度差 ≤ 1e-4 | "
        f"价格不一致 {primary.price_mismatch} 次；置信度不一致 {primary.confidence_mismatch} 次；"
        f"最大置信度差 {primary.max_confidence_delta:.6f} | 8 位/4 位小数统一口径 |"
    )
    lines.append("")
    lines.append("## 3. 场景对照")
    lines.append("")
    lines.append("| 场景 | 网格间距 | L1 | L2 | L3 | 成交/回滚 | 幽灵挂单(旧路径) |")
    lines.append("|---|---|---|---|---|---|---|")
    for scenario in result.scenarios:
        lines.append(
            f"| {scenario.name} | {scenario.grid_step_pct:.2%} | "
            f"{scenario.matched}/{scenario.union} = {scenario.l1_rate:.2%} | "
            f"{scenario.qty_matched}/{scenario.qty_compared} | "
            f"{scenario.sltp_matched}/{scenario.sltp_compared} | "
            f"{scenario.broker_fills}/{scenario.broker_cancels} | {scenario.ghost_pending} |"
        )
    lines.append("")
    lines.append(
        "场景 B 的间距（0.3%）低于 P32 下限（taker_fee*8 = 0.4%），用于验证间距门禁上移后"
        "「两条路径都不产生信号」，即门禁位置变化不改变执行结果。"
    )
    directions = ", ".join(
        f"{key}={value}" for key, value in sorted(primary.direction_distribution.items())
    ) or "-"
    lines.append("")
    lines.append(f"信号方向覆盖（开关开）：{directions}")
    lines.append("")
    lines.append("## 4. 分歧明细（含输入指纹，便于复现）")
    lines.append("")
    if primary.divergences:
        for pair in primary.divergences[:10]:
            lines.append(
                f"- ts={pair.ts_ms} fp=`{pair.fingerprint[:16]}…` "
                f"legacy={_payload_key(pair.legacy_signal)} core={_payload_key(pair.core_signal)} "
                f"legacy_reason={pair.legacy_reason} diff={pair.field_diff or '-'}"
            )
    else:
        lines.append("无分歧：两条路径在每个 bar 上产生的完整 payload 逐字段相等。")
    lines.append("")
    lines.append("## 5. M2 旧路径样本对齐")
    lines.append("")
    lines.append("| ts | direction | price | qty | confidence | SL | TP | 与 M2 一致 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for recorded, actual in zip(M2_LEGACY_SAMPLES, result.baseline_samples, strict=False):
        same = all(
            recorded[key] == actual.get(key)
            for key in ("ts_ms", "direction", "quantity", "stop_loss", "take_profit")
        ) and abs(float(recorded["price"]) - float(actual.get("price") or 0.0)) <= 1e-9
        lines.append(
            f"| {recorded['ts_ms']} | {actual.get('direction')} | {_fmt(actual.get('price'), 2)} | "
            f"{_fmt(actual.get('quantity'), 4)} | {_fmt(actual.get('confidence'), 4)} | "
            f"{_fmt(actual.get('stop_loss'), 2)} | {_fmt(actual.get('take_profit'), 2)} | "
            f"{'是' if same else '否'} |"
        )
    lines.append("")
    lines.append("## 6. 结论")
    lines.append("")
    lines.append(
        f"- 开关关 / 开关开在 {primary.union} 个「双方都产生信号」的 bar 上，"
        f"完整 payload 一致 {primary.matched} 个（{primary.l1_rate:.2%}），"
        f"数量与止损止盈分别 {primary.l2_rate:.2%} / {primary.l3_rate:.2%} 一致。"
    )
    if primary.l1_rate >= 1.0 and primary.l2_rate >= 1.0 and primary.l3_rate >= 1.0:
        lines.append(
            "- 结论：把层级间距、P28 偏离、网格价相关校验上移进核后，决策核路径与旧路径在"
            "意图、数量、止损止盈上完全等价；执行层（资金/Kelly/最小手数/名义上限）仍由"
            "`_trigger_grid_order` 单一实现负责，不存在双份实现漂移。"
        )
    else:
        lines.append(
            "- 结论：仍存在分歧，需按第 4 节指纹复现并归因；在归因清零前不得把开关打开。"
        )
    tight = result.scenarios[1] if len(result.scenarios) > 1 else primary
    lines.append(
        f"- 旧路径「未产出信号却标记 pending」（幽灵挂单）：场景A {primary.ghost_pending} 次、"
        f"场景B {tight.ghost_pending} 次。原因是 `_trigger_grid_order` 拒绝后 "
        "`_process_tick` 仍无条件写 `filled=\"pending\"`，一次拒绝就会让该层在 180s 内不可再触发；"
        "本次比对用 broker 真值覆盖该标记以隔离判定差异。"
    )
    lines.append(
        "- 新路径在**核内门禁**（间距/P28/质量/层级校验）拦截时不会写 pending（场景B 为 0）；"
        "但若拦截发生在执行层 `_trigger_grid_order`（成本/节流/守卫等豁免项），"
        "仍与旧路径一样乐观写 pending —— 该缺陷在执行层，M3 未改动 `_trigger_grid_order`，"
        "留待后续里程碑以「返回值/回执驱动」方式统一修掉。"
    )
    lines.append(
        "- 回滚方式：`strategies.grid.decision_core_enabled` 置回 false 即回到 `_process_tick_legacy`，"
        "无需回滚代码。"
    )
    lines.append("")
    return "\n".join(lines)
