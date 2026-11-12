"""grid 策略决策核的数据契约（纯类型，无任何 IO / 全局状态 / 时间读取）。

设计约束（P2-1）：
- 本模块与 `decision_core.py` 只允许 import 标准库与 typing/dataclasses；
  不得 import okx_client / redis_cache / risk / execution / loguru。
- 所有时间由 `GridDecisionContext.now_ms` 提供，禁止在核内调用 now()。
- 所有状态以不可变快照传入，核只返回「建议应用的状态补丁」，由 Adapter 决定是否写入。

命名对应线上配置（strategies.grid.*），默认值与生产代码保持一致，见
`strategies/grid_strategy/_grid_strategy.py` 的初始化段。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "ReasonCode",
    "TickSnapshot",
    "TrendBias",
    "UnifiedTrendDetail",
    "MinuteRebound",
    "QualityInputs",
    "GridLayerState",
    "CapitalSnapshot",
    "GridDecisionConfig",
    "GridDecisionContext",
    "QualityBreakdown",
    "EntryPenalty",
    "ValidationResult",
    "GridIntent",
    "GridRejection",
    "GridStatePatch",
    "GridDecision",
]


class ReasonCode:
    """决策原因码（唯一字符串来源，供审计、影子比对与告警聚合使用）。"""

    # ── 顶层阻断（Adapter 也可提前短路，核内保留同一顺序以取证）──
    BLOCKED_PAUSED = "blocked_paused"
    BLOCKED_EXTREME_VOL_PAUSE = "blocked_extreme_vol_pause"
    BLOCKED_DAILY_LOSS_LIMIT = "blocked_daily_loss_limit"
    BLOCKED_STALE_MARKET_DATA = "blocked_stale_market_data"
    BLOCKED_PENDING_LIMIT = "blocked_pending_limit"
    BLOCKED_BY_ADAPTER = "blocked_by_adapter"

    # ── 无操作 ──
    FIRST_TICK = "first_tick"
    NO_GRIDS = "no_grids"

    # ── 层级跳过 ──
    LAYER_FILLED = "layer_filled"
    LAYER_ROLLBACK_COOLDOWN = "layer_rollback_cooldown"
    LAYER_MAX_RETRIES = "layer_max_retries"
    LAYER_NOT_TRIGGERED = "layer_not_triggered"
    LONG_ONLY_SELL_BLOCKED = "long_only_sell_blocked"

    # ── 入场判定 ──
    SIDE_CIRCUIT_BROKEN = "side_circuit_broken"
    QUALITY_BELOW_THRESHOLD = "quality_below_threshold"
    GRID_PRICE_TOO_FAR = "grid_price_too_far"
    GRID_PRICE_EXTREME_DEVIATION = "grid_price_extreme_deviation"
    GRID_PRICE_VALID = "grid_price_valid"
    TREND_INCOMPATIBLE = "trend_incompatible"

    # ── 执行侧纯计算门禁（P2-1 / M3 上移进核）──
    GRID_SPACING_TOO_TIGHT = "grid_spacing_too_tight"
    ORDER_PRICE_DEVIATION = "order_price_deviation"
    SPACING_OK = "spacing_ok"
    ORDER_PRICE_VALID = "order_price_valid"

    # ── 输出 ──
    OPEN_INTENT = "open_intent"

    # ── 惩罚项（用于诊断分解）──
    PENALTY_COUNTER_TREND = "penalty_counter_trend"
    PENALTY_MINUTE_REBOUND = "penalty_minute_rebound"
    PENALTY_LOW_VOLUME = "penalty_low_volume"
    PENALTY_THIN_BOOK = "penalty_thin_book"


@dataclass(frozen=True)
class TickSnapshot:
    """盘口快照。缺失字段一律填 0，由核内按「缺数据」分支处理。"""

    price: float = 0.0
    bid: float = 0.0
    ask: float = 0.0
    bid_volume: float = 0.0
    ask_volume: float = 0.0
    volume: float = 0.0
    ts_ms: int = 0


@dataclass(frozen=True)
class TrendBias:
    """趋势偏置快照（EMA20/EMA50 派生）。

    Adapter 负责 TTL 判定：过期或缺失时不应构造本对象，直接传 None，
    以保持线上「bias 过期不加减」的 fail-closed 语义。
    """

    direction: int = 0          # 1=上涨, -1=下跌, 0=震荡
    strength: float = 0.0       # |EMA20-EMA50|/EMA50
    ts_ms: int = 0


@dataclass(frozen=True)
class UnifiedTrendDetail:
    """MarketRegimeEngine.get_symbol_trend_detail 的统一 ADX/DI 趋势明细快照。"""

    direction: float = 0.0      # 正=多，负=空
    adx_strength: float = 0.0   # 0..1


@dataclass(frozen=True)
class MinuteRebound:
    """分钟级反转指标（rise=急拉，drop=急杀），Adapter 由 1m K 线预计算。"""

    rise: float = 0.0
    drop: float = 0.0


@dataclass(frozen=True)
class QualityInputs:
    """信号质量评分的外部输入（原本在评分函数内部现场取数，现改为显式传入）。"""

    vol_24h: float = 0.0
    recent_trade_volumes: Tuple[float, ...] = ()
    # (ask-bid)/price；None 表示无有效 ticker（对应线上 ticker 缺数据分支）
    spread_pct: Optional[float] = None
    # 是否拿得到市场状态（对应线上 hasattr(self, '_extreme_vol_until') 分支）
    market_state_known: bool = True
    extreme_vol_active: bool = False


@dataclass(frozen=True)
class GridLayerState:
    """单个网格层的不可变状态快照。

    filled 语义："" 未成交、"pending" 已报单待确认、"filled" 已成交。
    线上原始取值分别是 False / "pending" / True，Adapter 负责映射。
    """

    index: int
    price: float
    side: str                                # buy / sell
    filled: str = ""
    retry_count: int = 0
    retry_first_ms: int = 0
    rollback_cooldown_until_ms: int = 0

    @property
    def is_open_slot(self) -> bool:
        """该层是否仍可触发新订单。"""
        return self.filled not in ("pending", "filled")


@dataclass(frozen=True)
class CapitalSnapshot:
    """资金侧快照（只读，不用于计算仓位）。"""

    daily_pnl: float = 0.0
    tier: str = ""
    relaxation: float = 0.0      # 信号质量放松量，负值按 0 处理（与线上只取正数一致）


@dataclass(frozen=True)
class GridDecisionConfig:
    """决策参数。默认值取自线上 `strategies.grid.*` 的默认配置。"""

    min_signal_quality: float = 0.35
    sell_signal_quality_cap: float = 0.85
    buy_threshold_floor: float = 0.30
    directional_bias_enabled: bool = True
    directional_bias_strength: float = 0.015
    directional_bias_penalty: float = 0.10
    directional_bias_relief: float = 0.03

    # 趋势方向阈值（线上为硬编码常量，迁移后保持数值不变）
    bias_counter_threshold: float = 0.015
    bias_penalty_threshold: float = 0.05

    # 连续止损熔断阈值（数值本身由 Adapter 判定，核只接收布尔结果，故此处无参数）

    # 分钟级反转
    minute_rebound_threshold: float = 0.005
    minute_rebound_penalty: float = 0.08

    # 网格层重试与冷却
    max_retries: int = 6
    retry_reset_ms: int = 3_600_000
    pending_divisor: int = 3

    # 网格价与现价距离校验
    atr_distance_multiple: float = 6.0
    extreme_deviation_threshold: float = 0.10
    stale_rebuild_count: int = 5

    # 执行侧纯计算门禁（线上 `_trigger_grid_order` 的 P32 间距 / P28 偏离）
    taker_fee_rate: float = 0.0005        # 与 trading.taker_fee_rate 对齐
    spacing_fee_multiple: float = 8.0     # 线上口径 taker_fee*2*4：双边手续费 × 4
    max_order_price_deviation: float = 0.10  # P28：网格价与现价偏离上限

    # 扣分项
    counter_trend_penalty_base: float = 0.08
    counter_trend_penalty_scale: float = 0.35
    counter_trend_penalty_cap: float = 0.15
    low_volume_penalty: float = 0.05
    thin_book_penalty: float = 0.05


@dataclass(frozen=True)
class GridDecisionContext:
    """一次 tick 决策所需的全部输入（不可变）。

    注意：`blocked_reason` 由 Adapter 计算（风控门禁、熔断、代理断连等），
    核内只做透传，避免把风控判定复制进策略核。
    """

    now_ms: int
    symbol: str
    tick: TickSnapshot
    last_tick_price: float = 0.0
    layers: Tuple[GridLayerState, ...] = ()
    atr_1h: float = 0.0
    # 当前实际网格间距（由网格重建/ATR 自适应写入），P32 间距门禁的唯一输入
    actual_grid_spacing: float = 0.0
    trend_bias: Optional[TrendBias] = None
    unified_trend: Optional[UnifiedTrendDetail] = None
    quality: QualityInputs = field(default_factory=QualityInputs)
    minute_rebound: Optional[MinuteRebound] = None
    pending_count: int = 0
    capital: CapitalSnapshot = field(default_factory=CapitalSnapshot)
    side_circuit_broken: Tuple[bool, bool] = (False, False)  # (buy, sell)
    risk_hour_margin: float = 0.0       # 高风险时段叠加门槛
    long_only: bool = False
    stale_count: int = 0                # 连续「网格价过远」计数
    paused: bool = False                # 逐币暂停
    extreme_vol_until_ms: int = 0       # 极端波动暂停截止（0=未暂停）
    daily_loss_limit_hit: bool = False
    market_data_stale: bool = False
    blocked_reason: Optional[str] = None


@dataclass(frozen=True)
class QualityBreakdown:
    """信号质量分解，便于影子比对定位分歧字段。"""

    total: float = 0.0
    volume: float = 0.0
    momentum: float = 0.0
    spread: float = 0.0
    market_state: float = 0.0
    fill_rate: float = 0.0
    unified_trend: float = 0.0


@dataclass(frozen=True)
class EntryPenalty:
    """入场惩罚分解。hard_reject=True 表示硬性否决（熔断），调用方必须拒绝。"""

    penalty: float = 0.0
    hard_reject: bool = False
    reason_codes: Tuple[str, ...] = ()
    components: Dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationResult:
    """网格层校验结果。"""

    is_valid: bool
    reason_code: str
    detail: Dict[str, Any] = field(default_factory=dict)
    suggest_rebuild: bool = False
    reset_stale_count: bool = False


@dataclass(frozen=True)
class GridIntent:
    """开仓意图（不含数量与报单价：数量归资金层，报单价归执行层）。"""

    symbol: str
    side: str
    grid_index: int
    grid_price: float
    layer: int
    quality: float
    confidence: float
    trigger_price: float
    reason_codes: Tuple[str, ...]
    diagnostics: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GridRejection:
    """被拒绝的层及其原因（影子比对的 L4 断言素材）。"""

    grid_index: int
    reason_code: str
    detail: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GridStatePatch:
    """建议应用的状态补丁；Adapter 决定是否写入（回测可只取部分）。"""

    last_tick_price: Optional[float] = None
    mark_pending: Tuple[Tuple[int, int], ...] = ()   # (grid_index, now_ms)
    mark_filled_pending: Tuple[int, ...] = ()        # 置 filled="pending" 的层
    increment_stale_count: bool = False
    reset_stale_count: bool = False
    reset_retry: Tuple[int, ...] = ()                # 重试计数已过 1 小时需清零的层
    rebuild_suggested: bool = False


@dataclass(frozen=True)
class GridDecision:
    """一次 tick 的完整决策输出。"""

    intents: Tuple[GridIntent, ...] = ()
    rejections: Tuple[GridRejection, ...] = ()
    state_patch: GridStatePatch = field(default_factory=GridStatePatch)
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    blocked_reason: Optional[str] = None
