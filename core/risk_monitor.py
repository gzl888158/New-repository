"""
生产级实时风险监控引擎
======================
核心定位：全策略风险聚合、多级告警、自动缓解，确保风险实时可控。

功能：
- 全策略风险聚合（多维度实时计算）
- 风险评分矩阵（方向/杠杆/波动率/相关性/集中度）
- 多级告警（INFO → WARNING → CRITICAL → EMERGENCY）
- 自动风险缓解（减仓/暂停/排空）
- 风险事件追踪与根因分析
- 实时风险仪表盘数据

架构：
  RealTimeRiskMonitor
  ├── RiskAggregator（风险聚合器）
  │   ├── 方向风险
  │   ├── 杠杆风险
  │   ├── 波动率风险
  │   ├── 相关性风险
  │   └── 集中度风险
  ├── RiskScorer（风险评分引擎）
  ├── AlertManager（多级告警）
  ├── AutoMitigator（自动缓解）
  └── RiskEventTracker（事件追踪）
"""

import asyncio
import json
import math
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple
from loguru import logger
from utils.helpers import resolve_data_dir
from core.risk_mitigation import (
    MitigationAction,
    RiskMitigationMixin,
    _SESSION_BOUND_MITIGATIONS,  # noqa: F401  向后兼容：既有调用方从本模块引用
)
from core.risk_event_details import ledger_details, provenance_suffix  # #163 口径白名单 / #336 来源措辞


# ═══════════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════════

class RiskAlertLevel(Enum):
    """风险告警级别"""
    INFO = "info"            # 信息
    WARNING = "warning"      # 预警
    CRITICAL = "critical"    # 临界
    EMERGENCY = "emergency"  # 紧急


class RiskDimension(Enum):
    """风险维度"""
    DIRECTION = "direction"          # 方向风险
    LEVERAGE = "leverage"            # 杠杆风险
    VOLATILITY = "volatility"        # 波动率风险
    CORRELATION = "correlation"      # 相关性风险
    CONCENTRATION = "concentration"  # 集中度风险
    DRAWDOWN = "drawdown"            # 回撤风险
    MARGIN = "margin"                # 保证金风险
    LIQUIDITY = "liquidity"          # 流动性风险


# MitigationAction 与 _SESSION_BOUND_MITIGATIONS 的单一真身在 core/risk_mitigation.py（#126-b）。
# 绝不在本文件重复定义：两份同名 Enum 互为不相等对象，会让 `action == MitigationAction.X` 恒假，
# 缓解分派会静默退化成 notified_only——正是 #126 要消灭的那类「看起来在工作」。


@dataclass
class RiskScore:
    """风险评分"""
    dimension: RiskDimension
    score: float                  # 0-1, 越高越危险
    level: RiskAlertLevel
    value: float                  # 原始值
    threshold: float              # 阈值
    details: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0


@dataclass
class RiskSnapshot:
    """风险快照"""
    overall_score: float = 0.0          # 综合风险评分
    overall_level: RiskAlertLevel = RiskAlertLevel.INFO
    dimension_scores: Dict[str, RiskScore] = field(default_factory=dict)
    total_exposure: float = 0.0
    total_margin: float = 0.0
    margin_ratio: Optional[float] = None
    drawdown_pct: Optional[float] = None
    position_count: int = 0
    active_strategies: int = 0
    alerts_active: List[str] = field(default_factory=list)
    timestamp: float = 0.0


@dataclass
class RiskEvent:
    """风险事件"""
    event_id: str = ""
    event_type: str = ""
    level: RiskAlertLevel = RiskAlertLevel.INFO
    dimension: Optional[RiskDimension] = None
    message: str = ""
    value: float = 0.0
    threshold: float = 0.0
    mitigation: MitigationAction = MitigationAction.NONE
    mitigation_result: str = ""
    timestamp: float = 0.0
    resolved_at: Optional[float] = None
    # #163：打分那一刻的取数口径标记（scoring / notional_sources / 各分子分母），落账本用。
    # 由 _handle_risk_alert 从 RiskScore.details 白名单搬运，不做二次计算（见 risk_event_details）。
    details: Dict[str, Any] = field(default_factory=dict)


# ═══════════════════════════════════════════════════════════════
# RealTimeRiskMonitor
# ═══════════════════════════════════════════════════════════════

class RealTimeRiskMonitor(RiskMitigationMixin):
    """
    生产级实时风险监控引擎

    使用示例:
        monitor = RealTimeRiskMonitor(config)
        monitor.inject_dependencies(okx_client=client, position_manager=pm,
                                     risk_gate=gate, circuit_breaker=cb)
        monitor.on_risk_alert(lambda event: send_telegram(event.message))
        await monitor.start()
        # ... 运行中 ...
        snapshot = monitor.get_risk_snapshot()
        await monitor.stop()
    """

    def __init__(self, config: Dict[str, Any]):
        self.config = config

        rtm_cfg = config.get("risk_monitor", {})

        # ── 监控配置 ──
        self._enabled = rtm_cfg.get("enabled", True)
        self._check_interval = rtm_cfg.get("check_interval_sec", 3)
        self._scoring_weights = rtm_cfg.get("scoring_weights", {
            "direction": 0.20,
            "leverage": 0.15,
            "volatility": 0.15,
            "correlation": 0.10,
            "concentration": 0.15,
            "drawdown": 0.15,
            "margin": 0.10,
        })

        # ── 阈值配置 ──
        thresholds = rtm_cfg.get("thresholds", {})
        self._thresholds = {
            RiskDimension.DIRECTION: thresholds.get("direction", {
                "warning": 0.4, "critical": 0.6, "emergency": 0.8,
            }),
            RiskDimension.LEVERAGE: thresholds.get("leverage", {
                "warning": 0.5, "critical": 0.7, "emergency": 0.85,
            }),
            RiskDimension.VOLATILITY: thresholds.get("volatility", {
                "warning": 0.4, "critical": 0.6, "emergency": 0.8,
            }),
            RiskDimension.CONCENTRATION: thresholds.get("concentration", {
                "warning": 0.3, "critical": 0.5, "emergency": 0.7,
            }),
            RiskDimension.DRAWDOWN: thresholds.get("drawdown", {
                "warning": 0.10, "critical": 0.20, "emergency": 0.30,
            }),
            RiskDimension.MARGIN: thresholds.get("margin", {
                "warning": 0.5, "critical": 0.7, "emergency": 0.85,
            }),
            RiskDimension.CORRELATION: thresholds.get("correlation", {
                "warning": 0.6, "critical": 0.8, "emergency": 0.9,
            }),
            RiskDimension.LIQUIDITY: thresholds.get("liquidity", {
                "warning": 0.5, "critical": 0.7, "emergency": 0.85,
            }),
        }

        # ── 自动缓解配置 ──
        mitigation = rtm_cfg.get("auto_mitigation", {})
        self._auto_mitigation_enabled = mitigation.get("enabled", True)
        self._mitigation_cooldown = mitigation.get("cooldown_sec", 60)
        self._max_mitigations_per_hour = mitigation.get("max_per_hour", 10)
        self._mitigation_actions = mitigation.get("actions", {
            "warning": MitigationAction.NOTIFY.value,
            "critical": MitigationAction.REDUCE_POSITION.value,
            "emergency": MitigationAction.EMERGENCY_STOP.value,
        })
        # ── #126-b 接线口径：emergency 只冻结开仓，critical 只减一笔引擎自有仓 ──
        # 策略解析在 RiskMitigationMixin（core/risk_mitigation.py），返回值作为启动指纹写进日志，
        # 观察期靠它确认线上跑的是接线后的口径，而不是字段缺失导致的默认回退。
        self._mitigation_policy_lines = self._load_mitigation_policy(mitigation)

        # ── 告警配置 ──
        alert_cfg = rtm_cfg.get("alerts", {})
        self._alert_cooldown = alert_cfg.get("cooldown_sec", 300)
        self._alert_escalation = alert_cfg.get("escalation_enabled", True)
        self._alert_escalation_interval = alert_cfg.get("escalation_interval_sec", 600)

        # ── 外部依赖 ──
        self._okx_client = None
        self._position_manager = None
        self._risk_gate = None
        self._circuit_breaker = None
        self._account_manager = None
        self._capital_manager = None
        self._session_manager = None
        self._equity_monitor = None
        self._global_risk = None

        # ── 风险缓存 ──
        self._risk_snapshot = RiskSnapshot()
        self._risk_history: deque = deque(maxlen=1000)
        self._position_exposures: Dict[str, float] = {}
        self._strategy_exposures: Dict[str, Dict[str, float]] = defaultdict(dict)

        # ── 告警管理 ──
        self._active_alerts: Dict[str, RiskEvent] = {}
        self._alert_history: List[RiskEvent] = []
        self._max_alert_history = alert_cfg.get("max_history", 500)
        self._last_alert_time: Dict[str, float] = {}  # dimension -> last_alert_time

        # ── 缓解管理 ──
        self._mitigation_history: List[Dict[str, Any]] = []
        self._last_mitigation_time: float = 0.0
        self._last_mitigation_time_by_dim: Dict[str, float] = {}
        self._mitigation_count_hour: int = 0
        self._mitigation_hour_start: float = 0.0
        # #126-b 去抖：同一维度连续 N 次 emergency 才冻结开仓，防单个 3s 毛刺冻死整本账
        self._emergency_stop_hits: Dict[str, int] = {}
        self._emergency_stop_last_hit_at: Dict[str, float] = {}

        # ── 回调 ──
        self._alert_callbacks: List[Callable] = []
        self._mitigation_callbacks: List[Callable] = []

        # ── 运行控制 ──
        self._running = False
        self._monitor_task: Optional[asyncio.Task] = None

        # ── 持久化 ──
        self._persist_dir = resolve_data_dir(config, component="RiskMonitor")
        self._risk_log_file = os.path.join(self._persist_dir, "risk_events.jsonl")

        logger.info(
            f"RealTimeRiskMonitor initialized: "
            f"check_interval={self._check_interval}s, "
            f"auto_mitigation={self._auto_mitigation_enabled}"
        )
        for line in self._mitigation_policy_lines:
            logger.info(line)

    # ═══════════════════════════════════════════════════════════════
    # 依赖注入
    # ═══════════════════════════════════════════════════════════════

    def inject_dependencies(self, okx_client=None, position_manager=None,
                            risk_gate=None, circuit_breaker=None,
                            account_manager=None, capital_manager=None,
                            session_manager=None, equity_monitor=None,
                            global_risk=None):
        """注入外部依赖"""
        self._okx_client = okx_client
        self._position_manager = position_manager
        self._risk_gate = risk_gate
        self._global_risk = global_risk
        if position_manager is not None and risk_gate is not None:
            set_position_manager = getattr(risk_gate, "set_position_manager", None)
            if callable(set_position_manager):
                set_position_manager(position_manager)
        self._circuit_breaker = circuit_breaker
        self._account_manager = account_manager
        self._capital_manager = capital_manager
        self._session_manager = session_manager
        self._equity_monitor = equity_monitor
        logger.info("RealTimeRiskMonitor dependencies injected")

    # ═══════════════════════════════════════════════════════════════
    # 生命周期
    # ═══════════════════════════════════════════════════════════════

    async def start(self):
        """启动监控"""
        if not self._enabled:
            logger.info("RealTimeRiskMonitor disabled")
            return

        self._running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info("RealTimeRiskMonitor started")

    async def stop(self):
        """停止监控"""
        self._running = False
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
        logger.info("RealTimeRiskMonitor stopped")

    async def _monitor_loop(self):
        """监控主循环"""
        while self._running:
            try:
                await self._check_risks()
                await asyncio.sleep(self._check_interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Risk monitor loop error: {e}")
                await asyncio.sleep(1)

    # ═══════════════════════════════════════════════════════════════
    # 风险检查
    # ═══════════════════════════════════════════════════════════════

    async def _check_risks(self):
        """执行全维度风险检查"""
        scores = {}

        # 1. 方向风险
        scores[RiskDimension.DIRECTION] = self._check_direction_risk()

        # 2. 杠杆风险
        scores[RiskDimension.LEVERAGE] = self._check_leverage_risk()

        # 3. 波动率风险
        scores[RiskDimension.VOLATILITY] = await asyncio.to_thread(self._check_volatility_risk)

        # 4. 集中度风险
        scores[RiskDimension.CONCENTRATION] = self._check_concentration_risk()

        # 5. 回撤风险
        scores[RiskDimension.DRAWDOWN] = self._check_drawdown_risk()

        # 6. 保证金风险
        scores[RiskDimension.MARGIN] = await asyncio.to_thread(self._check_margin_risk)

        # 7. 相关性风险
        scores[RiskDimension.CORRELATION] = self._check_correlation_risk()

        # 8. 流动性风险
        scores[RiskDimension.LIQUIDITY] = self._check_liquidity_risk()

        # 计算综合评分
        overall_score = self._calculate_overall_score(scores)
        overall_level = self._score_to_level(overall_score, {
            "warning": 0.3, "critical": 0.5, "emergency": 0.7,
        })

        # 更新快照
        self._risk_snapshot = RiskSnapshot(
            overall_score=overall_score,
            overall_level=overall_level,
            dimension_scores={k.value: v for k, v in scores.items()},
            total_exposure=self._calculate_total_exposure(),
            total_margin=self._calculate_total_margin(),
            margin_ratio=scores[RiskDimension.MARGIN].details.get("margin_ratio"),
            drawdown_pct=self._get_drawdown_pct(),
            position_count=self._get_position_count(),
            active_strategies=self._get_active_strategy_count(),
            alerts_active=list(self._active_alerts.keys()),
            timestamp=time.time(),
        )

        self._risk_history.append(self._risk_snapshot)

        # 处理高风险维度
        for dimension, score in scores.items():
            if score.level in (RiskAlertLevel.CRITICAL, RiskAlertLevel.EMERGENCY):
                await self._handle_risk_alert(dimension, score)

    # ═══════════════════════════════════════════════════════════════
    # 各维度风险检查
    # ═══════════════════════════════════════════════════════════════

    def _check_direction_risk(self) -> RiskScore:
        """检查方向风险：多空名义敞口失衡（敞口口径见 #153 `_position_notional`）"""
        long_exposure = 0.0
        short_exposure = 0.0
        notional_sources: Dict[str, int] = {}

        if self._position_manager:
            positions = self._position_manager.get_all_positions()
            for pos in positions:
                notional, source = self._position_notional(pos)
                notional_sources[source] = notional_sources.get(source, 0) + 1
                if pos.side.value == "long":
                    long_exposure += notional
                else:
                    short_exposure += notional

        total_exposure = long_exposure + short_exposure

        # 小仓位防护：总名义 < 权益 15% 时，方向失衡不构成实质风险（避免单仓位误触发 emergency）
        equity = self._get_equity()
        if equity > 0 and total_exposure < equity * 0.15:
            return RiskScore(
                dimension=RiskDimension.DIRECTION,
                score=0.0,
                level=RiskAlertLevel.INFO,
                value=0.0,
                threshold=self._thresholds[RiskDimension.DIRECTION].get("critical", 0.6),
                details={
                    "long_exposure": long_exposure,
                    "short_exposure": short_exposure,
                    "imbalance_pct": 0.0,
                    "exposure_equity_ratio": round(total_exposure / equity, 4),
                    "notional_sources": notional_sources,
                    "skipped": True,
                    "scoring": "equity_scaled",
                    "reason": "exposure_below_threshold",
                },
                timestamp=time.time(),
            )

        if total_exposure > 0:
            direction_imbalance = abs(long_exposure - short_exposure) / total_exposure
        else:
            direction_imbalance = 0.0

        # #145：失衡率只答「偏了多少」，不答「押了多少资金」，任何单方向持仓结构性得 1.0
        # （实盘 direction emergency 落盘 4172 条）。乘以 min(1, 总名义/权益) 后阈值重新具备 USDT 量纲。
        # 权益未知 → 权重取 1.0，即回退旧失衡率口径：宁可高估，不可低估。
        # 更正（#155）：本注释旧版断言「经 strategy_engine 的任一维度 ≥0.85 拒单长期压制开仓」，
        # 实盘取证否定——`Signal filtered by risk gate` 近 6 个交易日为 0，而该函数 DEBUG 日志
        # 每日 1.3 万～8.5 万条，说明 `_check_risk_gate` 在生产路径不可达（无调用方）。
        # 因此 #145 的真实代价是告警噪声 + 快照失真 + #126 无法接线，而非压制真金白银开仓；
        # 生产实际生效的预交易门是 L1 `risk_gate` → `risk/correlation_risk`（今日 98 条拦截）。
        exposure_scale = min(1.0, total_exposure / equity) if equity > 0 else 1.0
        direction_score = direction_imbalance * exposure_scale

        level = self._value_to_level(direction_score, RiskDimension.DIRECTION)

        return RiskScore(
            dimension=RiskDimension.DIRECTION,
            score=direction_score,
            level=level,
            value=direction_score,
            threshold=self._thresholds[RiskDimension.DIRECTION].get("critical", 0.6),
            details={
                "long_exposure": long_exposure,
                "short_exposure": short_exposure,
                "imbalance_pct": direction_imbalance,
                "exposure_equity_ratio": round(total_exposure / equity, 4) if equity > 0 else None,
                "notional_sources": notional_sources,
                "scoring": "equity_scaled" if equity > 0 else "legacy_no_equity",
            },
            timestamp=time.time(),
        )

    def _check_leverage_risk(self) -> RiskScore:
        """检查杠杆风险：整体杠杆水平"""
        max_leverage = 1
        avg_leverage = 1.0
        total_leverage = 0.0
        count = 0

        if self._position_manager:
            positions = self._position_manager.get_all_positions()
            for pos in positions:
                max_leverage = max(max_leverage, pos.leverage)
                total_leverage += pos.leverage
                count += 1

        if count > 0:
            avg_leverage = total_leverage / count

        # 杠杆风险评分：基于最大杠杆和平均杠杆
        leverage_score = (max_leverage / 125.0) * 0.7 + (avg_leverage / 50.0) * 0.3
        leverage_score = min(1.0, leverage_score)

        level = self._value_to_level(leverage_score, RiskDimension.LEVERAGE)

        return RiskScore(
            dimension=RiskDimension.LEVERAGE,
            score=leverage_score,
            level=level,
            value=max_leverage,
            threshold=self._thresholds[RiskDimension.LEVERAGE].get("critical", 0.7),
            details={
                "max_leverage": max_leverage,
                "avg_leverage": avg_leverage,
                "position_count": count,
            },
            timestamp=time.time(),
        )

    def _check_volatility_risk(self) -> RiskScore:
        """检查波动率风险

        #243: 旧公式 `min(1.0, atr_pct * 10)` 在 atr_pct >= 0.10 时恒钉 1.0000，
        对加密货币（日常波动率 5-20%）结构性饱和，使 L0 KillSwitch 的触发维不可证伪。
        改 `1 - exp(-2 * atr_pct * 10)`：单调递增、永不饱和，保留高波动区间的可区分度。
        典型值：atr_pct=0.03→0.55, 0.05→0.86, 0.10→0.9996（旧=1.0）, 0.15→0.9999（旧=1.0）。
        """
        volatility_score = 0.0
        details = {"symbols": {}}

        if self._okx_client and self._position_manager:
            positions = self._position_manager.get_all_positions()
            for pos in positions:
                try:
                    atr = self._okx_client.get_atr(pos.symbol)
                    if atr and pos.mark_price > 0:
                        atr_pct = atr / pos.mark_price
                        details["symbols"][pos.symbol] = atr_pct
                        volatility_score = max(volatility_score, atr_pct * 10)
                except Exception:
                    pass

        # #243: 对数饱和替代硬裁剪——保留高波动区间的可区分度
        volatility_score = 1.0 - math.exp(-2.0 * volatility_score)
        level = self._value_to_level(volatility_score, RiskDimension.VOLATILITY)

        return RiskScore(
            dimension=RiskDimension.VOLATILITY,
            score=volatility_score,
            level=level,
            value=volatility_score,
            threshold=self._thresholds[RiskDimension.VOLATILITY].get("critical", 0.6),
            details=details,
            timestamp=time.time(),
        )

    def _check_concentration_risk(self) -> RiskScore:
        """检查集中度风险：单币种/单策略名义敞口（口径见 #153 `_position_notional`）"""
        symbol_exposures = defaultdict(float)
        strategy_exposures = defaultdict(float)
        total_exposure = 0.0
        notional_sources: Dict[str, int] = {}

        if self._position_manager:
            positions = self._position_manager.get_all_positions()
            for pos in positions:
                exposure, source = self._position_notional(pos)
                notional_sources[source] = notional_sources.get(source, 0) + 1
                symbol_exposures[pos.symbol] += exposure
                if pos.strategy_name:
                    strategy_exposures[pos.strategy_name] += exposure
                total_exposure += exposure

        max_symbol_pct = 0.0
        max_symbol = ""
        max_symbol_exposure = 0.0
        if total_exposure > 0:
            for symbol, exp in symbol_exposures.items():
                pct = exp / total_exposure
                if pct > max_symbol_pct:
                    max_symbol_pct = pct
                    max_symbol = symbol
                    max_symbol_exposure = exp

        max_strategy_pct = 0.0
        max_strategy_exposure = 0.0
        if total_exposure > 0:
            for strategy, exp in strategy_exposures.items():
                pct = exp / total_exposure
                if pct > max_strategy_pct:
                    max_strategy_pct = pct
                    max_strategy_exposure = exp

        # #145 恒真判据修复：旧分母是「自有总暴露」，于是单币种/单策略账户结构性得满分
        # （实盘 concentration critical 落盘 4929+ 条、emergency 41 条，最小的一笔名义仅 9 USDT）。
        # 改以权益为分母后，0.3/0.5/0.7 重新表示「三成/五成/七成权益押在同一币种或同一策略上」。
        # 权益未知 → 回退旧的自归一比（fail-closed，宁可高估，不可低估）。
        equity = self._get_equity()
        if equity > 0:
            symbol_ratio = min(1.0, max_symbol_exposure / equity)
            strategy_ratio = min(1.0, max_strategy_exposure / equity)
            scoring = "equity_scaled"
        else:
            symbol_ratio = max_symbol_pct
            strategy_ratio = max_strategy_pct
            scoring = "legacy_no_equity"

        # 综合集中度评分
        concentration_score = symbol_ratio * 0.6 + strategy_ratio * 0.4
        concentration_score = min(1.0, concentration_score)

        level = self._value_to_level(concentration_score, RiskDimension.CONCENTRATION)

        return RiskScore(
            dimension=RiskDimension.CONCENTRATION,
            score=concentration_score,
            level=level,
            value=concentration_score,
            threshold=self._thresholds[RiskDimension.CONCENTRATION].get("critical", 0.5),
            details={
                "max_symbol": max_symbol,
                "max_symbol_pct": max_symbol_pct,
                "max_strategy_pct": max_strategy_pct,
                "max_symbol_exposure": max_symbol_exposure,
                "max_strategy_exposure": max_strategy_exposure,
                "exposure_equity_ratio": round(total_exposure / equity, 4) if equity > 0 else None,
                "notional_sources": notional_sources,
                "scoring": scoring,
                "symbol_exposures": dict(symbol_exposures),
                "strategy_exposures": dict(strategy_exposures),
            },
            timestamp=time.time(),
        )

    def _check_drawdown_risk(self) -> RiskScore:
        """检查回撤风险；查询失败按未知保守处理（fail-closed），避免误判为无回撤"""
        drawdown_pct = self._get_drawdown_pct()
        if drawdown_pct is None:
            return RiskScore(
                dimension=RiskDimension.DRAWDOWN,
                score=1.0,
                level=RiskAlertLevel.EMERGENCY,
                value=0.0,
                threshold=self._thresholds[RiskDimension.DRAWDOWN].get("critical", 0.20),
                details={"drawdown_pct": None, "unknown": True},
                timestamp=time.time(),
            )

        level = self._value_to_level(drawdown_pct, RiskDimension.DRAWDOWN)

        return RiskScore(
            dimension=RiskDimension.DRAWDOWN,
            score=drawdown_pct,
            level=level,
            value=drawdown_pct,
            threshold=self._thresholds[RiskDimension.DRAWDOWN].get("critical", 0.20),
            details={"drawdown_pct": drawdown_pct},
            timestamp=time.time(),
        )

    def _check_margin_risk(self) -> RiskScore:
        """检查保证金风险；查询失败按未知保守处理（fail-closed），避免误判为无风险"""
        margin_ratio = self._get_margin_ratio()
        # r251: UNKNOWN blocks new entries transiently via RiskGate guard and
        # auto-clears on valid measurement. Keep score=1/EMERGENCY for alert
        # visibility, but never arm persistent L0 from telemetry blindness.
        self._publish_margin_observation(margin_ratio)
        if margin_ratio is None:
            return RiskScore(
                dimension=RiskDimension.MARGIN,
                score=1.0,
                level=RiskAlertLevel.EMERGENCY,
                value=0.0,
                threshold=self._thresholds[RiskDimension.MARGIN].get("critical", 0.7),
                details={
                    "margin_ratio": None,
                    "unknown": True,
                    "total_margin": self._calculate_total_margin(),
                },
                timestamp=time.time(),
            )

        level = self._value_to_level(margin_ratio, RiskDimension.MARGIN)

        return RiskScore(
            dimension=RiskDimension.MARGIN,
            score=margin_ratio,
            level=level,
            value=margin_ratio,
            threshold=self._thresholds[RiskDimension.MARGIN].get("critical", 0.7),
            details={
                "margin_ratio": margin_ratio,
                "total_margin": self._calculate_total_margin(),
            },
            timestamp=time.time(),
        )

    def _publish_margin_observation(self, margin_ratio: Optional[float]) -> None:
        """r251: feed RiskGate's in-memory blind guard without latching L0."""
        gate = getattr(self, "_risk_gate", None)
        notifier = getattr(gate, "note_margin_observation", None)
        if not callable(notifier):
            return
        try:
            if margin_ratio is None:
                notifier(
                    measured=False,
                    reason="risk_monitor margin UNKNOWN: account/margin observation unavailable",
                )
                return
            # Never clear a blind guard merely because the next measurement is
            # itself an emergency. Let the normal measured-emergency L0 path
            # handle it; the transient guard clears only on a safe measurement.
            _emergency = self._thresholds.get(RiskDimension.MARGIN, {}).get("emergency", 0.85)
            if margin_ratio < _emergency:
                notifier(measured=True)
            else:
                logger.warning(
                    f"r251 margin measured high ({margin_ratio:.2%} >= {_emergency:.2%}); "
                    "keeping any active blind guard until safe measurement/L0"
                )
        except Exception as e:
            logger.warning(f"r251 margin observation guard update failed: {e}")

    def _check_correlation_risk(self) -> RiskScore:
        """检查相关性风险（#154）：同一方向名义敞口占权益的比例。

        旧实现 `max(long_count, short_count) / len(positions)` 是无量纲计数比：任意 2 笔同向
        持仓恒得 1.0（实盘 correlation emergency 每周期一行），既分不出 0.5 USDT 与 100 USDT
        的押注，也分不出单边与对冲。改以权益为分母后，0.6/0.8/0.9 重新表示「六成/八成/九成
        权益押在同一方向上」，多空对冲会显著拉低分数，只有单边满权益敞口才打满。
        权益未知 → 回退旧计数比并打 legacy_no_equity 标记（宁可高估，不可低估）。
        r204：品种数 <2 ⇒ 相关性无定义，判 N/A（score=0.0 / INFO，details.reason=
        single_symbol_na）——单品种组合下的 1.0000 是结构性数值，不是测到的相关风险。
        真实收益率相关系数 ρ 已在 `risk/correlation_risk.py` 的 L1 预交易门里实现并生效；
        本维度要消费同一份 ρ 矩阵需注入该组件，登记为 #154-b 后续项，不与本轮口径修复混做。
        """
        correlation_score = 0.0
        details = {"same_direction_count": 0, "total_positions": 0}
        long_notional = 0.0
        short_notional = 0.0
        positions: List[Any] = []
        notional_sources: Dict[str, int] = {}

        if self._position_manager:
            positions = self._position_manager.get_all_positions()
            for pos in positions:
                notional, source = self._position_notional(pos)
                notional_sources[source] = notional_sources.get(source, 0) + 1
                if pos.side.value == "long":
                    long_notional += notional
                else:
                    short_notional += notional

            long_count = sum(1 for p in positions if p.side.value == "long")
            short_count = len(positions) - long_count
            details["total_positions"] = len(positions)
            details["same_direction_count"] = max(long_count, short_count)

        # r204（#154-c）：相关性只有「≥2 个品种」时才有定义。单品种组合下同向敞口占比
        # 结构性打满——2026-12-25 15:36:15 一笔手动 XRP 超额仓把 value 顶到 1.0000，误武装
        # L0 KillSwitch。此处判 N/A（0.0 / INFO）并显式记账，不再用 1.0 冒充测到的风险。
        symbols = {str(getattr(p, "symbol", "") or "") for p in positions}
        symbols.discard("")
        if len(symbols) < 2:
            return RiskScore(
                dimension=RiskDimension.CORRELATION,
                score=0.0,
                level=RiskAlertLevel.INFO,
                value=0.0,
                threshold=self._thresholds[RiskDimension.CORRELATION].get("critical", 0.8),
                details={
                    **details,
                    "symbols": sorted(symbols),
                    "same_side_notional": 0.0,
                    "skipped": True,
                    "reason": "single_symbol_na",
                    "scoring": "n/a",
                },
                timestamp=time.time(),
            )

        same_side_notional = max(long_notional, short_notional)
        equity = self._get_equity()
        if equity > 0:
            correlation_score = min(1.0, same_side_notional / equity)
            scoring = "equity_scaled"
        elif len(positions) > 1:
            long_count = sum(1 for p in positions if p.side.value == "long")
            correlation_score = max(long_count, len(positions) - long_count) / len(positions)
            scoring = "legacy_no_equity"
        else:
            scoring = "legacy_no_equity"

        details.update({
            "long_notional": long_notional,
            "short_notional": short_notional,
            "same_side_notional": same_side_notional,
            "exposure_equity_ratio": round(same_side_notional / equity, 4) if equity > 0 else None,
            "notional_sources": notional_sources,
            "scoring": scoring,
        })

        level = self._value_to_level(correlation_score, RiskDimension.CORRELATION)

        return RiskScore(
            dimension=RiskDimension.CORRELATION,
            score=correlation_score,
            level=level,
            value=correlation_score,
            threshold=self._thresholds[RiskDimension.CORRELATION].get("critical", 0.8),
            details=details,
            timestamp=time.time(),
        )

    def _check_liquidity_risk(self) -> RiskScore:
        """检查流动性风险（持仓价值取名义 USD，口径见 #153 `_position_notional`）"""
        liquidity_score = 0.0
        details = {}

        if self._position_manager:
            positions = self._position_manager.get_all_positions()
            for pos in positions:
                # 大仓位在低流动性币种上风险更高
                position_value, _source = self._position_notional(pos)
                details[pos.symbol] = {"position_value": position_value}

                # 简化：持仓价值超过一定阈值则评分升高
                if position_value > 5000:
                    liquidity_score = max(liquidity_score, 0.5)
                if position_value > 10000:
                    liquidity_score = max(liquidity_score, 0.8)

        level = self._value_to_level(liquidity_score, RiskDimension.LIQUIDITY)

        return RiskScore(
            dimension=RiskDimension.LIQUIDITY,
            score=liquidity_score,
            level=level,
            value=liquidity_score,
            threshold=self._thresholds[RiskDimension.LIQUIDITY].get("critical", 0.7),
            details=details,
            timestamp=time.time(),
        )

    # ═══════════════════════════════════════════════════════════════
    # 评分与告警
    # ═══════════════════════════════════════════════════════════════

    def _calculate_overall_score(self, scores: Dict[RiskDimension, RiskScore]) -> float:
        """计算综合风险评分"""
        if not scores:
            return 0.0

        weighted_sum = 0.0
        total_weight = 0.0

        for dimension, score in scores.items():
            weight = self._scoring_weights.get(dimension.value, 0.1)
            weighted_sum += score.score * weight
            total_weight += weight

        return weighted_sum / max(total_weight, 0.01)

    def _value_to_level(self, value: float, dimension: RiskDimension) -> RiskAlertLevel:
        """将数值映射到告警级别"""
        thresholds = self._thresholds.get(dimension, {})
        emergency = thresholds.get("emergency", 0.8)
        critical = thresholds.get("critical", 0.6)
        warning = thresholds.get("warning", 0.3)

        if value >= emergency:
            return RiskAlertLevel.EMERGENCY
        elif value >= critical:
            return RiskAlertLevel.CRITICAL
        elif value >= warning:
            return RiskAlertLevel.WARNING
        return RiskAlertLevel.INFO

    def _score_to_level(self, score: float, thresholds: Dict[str, float]) -> RiskAlertLevel:
        """将综合评分映射到告警级别"""
        if score >= thresholds.get("emergency", 0.7):
            return RiskAlertLevel.EMERGENCY
        elif score >= thresholds.get("critical", 0.5):
            return RiskAlertLevel.CRITICAL
        elif score >= thresholds.get("warning", 0.3):
            return RiskAlertLevel.WARNING
        return RiskAlertLevel.INFO

    async def _handle_risk_alert(self, dimension: RiskDimension, score: RiskScore):
        """处理风险告警"""
        # 冷却检查
        dim_key = dimension.value
        last_alert = self._last_alert_time.get(dim_key, 0)
        if time.time() - last_alert < self._alert_cooldown:
            # 升级检查：如果级别上升，允许立即告警
            existing = self._active_alerts.get(dim_key)
            if existing and score.level.value <= existing.level.value:
                return

        self._last_alert_time[dim_key] = time.time()

        # 创建事件
        event = RiskEvent(
            event_id=f"risk_{dim_key}_{int(time.time())}",
            event_type=f"risk_{dim_key}",
            level=score.level,
            dimension=dimension,
            message=(f"{dimension.value} risk: {score.score:.2%} "
                     f"(threshold: {score.threshold:.2%}){provenance_suffix(score.details)}"),  # #336
            value=score.score,
            threshold=score.threshold,
            timestamp=time.time(),
        )

        # 确定缓解动作
        action_str = self._mitigation_actions.get(score.level.value, MitigationAction.NOTIFY.value)
        try:
            event.mitigation = MitigationAction(action_str)
        except ValueError:
            event.mitigation = MitigationAction.NOTIFY

        # #163：把打分那一刻的取数口径标记挂进事件（白名单搬运、不二次计算），随后落账本。
        event.details = ledger_details(score.details)

        # 更新活跃告警
        self._active_alerts[dim_key] = event
        self._alert_history.append(event)
        if len(self._alert_history) > self._max_alert_history:
            self._alert_history = self._alert_history[-self._max_alert_history:]

        logger.warning(
            f"Risk alert: {dimension.value} = {score.score:.2%} "
            f"[{score.level.value}] -> {event.mitigation.value}"
        )

        # 通知回调
        for cb in self._alert_callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(event)
                else:
                    cb(event)
            except Exception as e:
                logger.error(f"Alert callback error: {e}")

        # 执行自动缓解
        if self._auto_mitigation_enabled:
            await self._execute_mitigation(event)

        # 持久化
        self._save_risk_event(event)

    # ═══════════════════════════════════════════════════════════════
    # 自动缓解（#126-b）：实现已迁至 core/risk_mitigation.py 的 RiskMitigationMixin，
    # 由本类继承。迁出原因：存量文件行数冻结 + 「算风险分」与「风险之后做什么」
    # 变更频率/风险等级不同。判据改动只影响告警，处置改动会影响下单。
    # ═══════════════════════════════════════════════════════════════

    # ═══════════════════════════════════════════════════════════════
    # 查询接口
    # ═══════════════════════════════════════════════════════════════

    def get_risk_snapshot(self) -> Dict[str, Any]:
        """获取当前风险快照"""
        s = self._risk_snapshot
        return {
            "overall_score": s.overall_score,
            "overall_level": s.overall_level.value,
            "dimensions": {
                dim: {
                    "score": score.score,
                    "level": score.level.value,
                    "value": score.value,
                    "threshold": score.threshold,
                    "details": score.details,
                }
                for dim, score in s.dimension_scores.items()
            },
            "total_exposure": s.total_exposure,
            "total_margin": s.total_margin,
            "margin_ratio": s.margin_ratio,
            "drawdown_pct": s.drawdown_pct,
            "position_count": s.position_count,
            "active_strategies": s.active_strategies,
            "alerts_active": s.alerts_active,
            "timestamp": s.timestamp,
        }

    def get_active_alerts(self) -> List[Dict[str, Any]]:
        """获取活跃告警"""
        return [
            {
                "event_id": e.event_id,
                "type": e.event_type,
                "level": e.level.value,
                "dimension": e.dimension.value if e.dimension else "",
                "message": e.message,
                "value": e.value,
                "threshold": e.threshold,
                "mitigation": e.mitigation.value,
                "mitigation_result": e.mitigation_result,
                "timestamp": e.timestamp,
            }
            for e in self._active_alerts.values()
        ]

    def get_alert_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        """获取告警历史"""
        return [
            {
                "event_id": e.event_id,
                "type": e.event_type,
                "level": e.level.value,
                "dimension": e.dimension.value if e.dimension else "",
                "message": e.message,
                "value": e.value,
                "threshold": e.threshold,
                "mitigation": e.mitigation.value,
                "mitigation_result": e.mitigation_result,
                "timestamp": e.timestamp,
                "resolved_at": e.resolved_at,
            }
            for e in self._alert_history[-limit:]
        ]

    def get_mitigation_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        """获取缓解历史"""
        return self._mitigation_history[-limit:]

    def clear_alert(self, dimension: str) -> bool:
        """清除告警"""
        if dimension in self._active_alerts:
            event = self._active_alerts.pop(dimension)
            event.resolved_at = time.time()
            logger.info(f"Alert cleared: {dimension}")
            return True
        return False

    def clear_all_alerts(self):
        """清除所有告警"""
        for event in self._active_alerts.values():
            event.resolved_at = time.time()
        self._active_alerts.clear()
        logger.info("All alerts cleared")

    def get_risk_history(self, limit: int = 100) -> List[Dict[str, Any]]:
        """获取风险历史"""
        return [
            {
                "overall_score": s.overall_score,
                "overall_level": s.overall_level.value,
                "total_exposure": s.total_exposure,
                "margin_ratio": s.margin_ratio,
                "drawdown_pct": s.drawdown_pct,
                "timestamp": s.timestamp,
            }
            for s in list(self._risk_history)[-limit:]
        ]

    # ═══════════════════════════════════════════════════════════════
    # 回调注册
    # ═══════════════════════════════════════════════════════════════

    def on_risk_alert(self, callback: Callable):
        """注册风险告警回调"""
        self._alert_callbacks.append(callback)

    def on_mitigation(self, callback: Callable):
        """注册缓解回调"""
        self._mitigation_callbacks.append(callback)

    # ═══════════════════════════════════════════════════════════════
    # 内部辅助
    # ═══════════════════════════════════════════════════════════════

    def _position_notional(self, pos: Any) -> Tuple[float, str]:
        """单笔持仓的 USDT 名义敞口与取数口径标记（#153）。

        交易所同步路径里 `quantity` 是**合约张数**而非币数，`margin` 又已经是
        「名义/杠杆」，所以 `quantity × mark_price × leverage` 同时犯两个错：漏乘 ctVal
        与杠杆二次乘。实盘后果＝ETH 高报 30×、XRP 低报 20×（合计 435.1＝3.34×权益，
        真实名义 72.43＝0.557×权益），#145 的 `min(1, 敞口/权益)` 被顶到饱和。
        优先级：交易所 notionalUsd（已含 ctVal）→ margin×leverage 反推 → |quantity|×mark，
        末档必须打 legacy 标记，让口径退化在账本里可见。全程只读快照字段，不发 REST。
        """
        notional = abs(self._to_float(getattr(pos, "notional_usd", 0.0)))
        if notional > 0:
            return notional, "exchange_notional_usd"
        margin = abs(self._to_float(getattr(pos, "margin", 0.0)))
        leverage = self._to_float(getattr(pos, "leverage", 0) or 0)
        if margin > 0 and leverage > 0:
            return margin * leverage, "margin_x_leverage"
        return (abs(self._to_float(getattr(pos, "quantity", 0.0)))
                * abs(self._to_float(getattr(pos, "mark_price", 0.0)))), "legacy_qty_x_mark"

    def _calculate_total_exposure(self) -> float:
        """总敞口＝各笔名义之和（#153，不再把杠杆二次乘在张数上）"""
        if self._position_manager:
            return sum(self._position_notional(pos)[0] for pos in self._position_manager.get_all_positions())
        return 0.0

    def _calculate_total_margin(self) -> float:
        """计算总保证金"""
        if self._position_manager:
            positions = self._position_manager.get_all_positions()
            return sum(p.margin for p in positions)
        return 0.0

    @staticmethod
    def _to_float(value: Any, default: float = 0.0) -> float:
        """安全转 float，空值/非法值返回 default"""
        try:
            if value is None or str(value).strip() == "":
                return default
            return float(value)
        except (ValueError, TypeError):
            return default

    def _get_margin_ratio(self) -> Optional[float]:
        """获取保证金占用率（used_margin / equity，0-1，越高越危险）。

        OKX 单币种 USDT 合约账户的 account/balance 顶层 `mgnRatio` 字段为空
        （该字段仅跨币种/组合保证金模式启用，单币种账户返回空字符串），
        直接读取会误判为未知 → fail-closed 误触发 EMERGENCY。
        改用 per-currency details，对齐 OKX「保证金」语义：
            eq - availEq = 持仓保证金 + frozenBal；剔除 OKX 跟单/网格/理财等
            非本系统冻结（不构成爆仓风险，且本就不可用于开仓，交易所会拒单）：
            used_margin = (eq - availEq) - (frozenBal - ordFrozen)，不低于 ordFrozen
            margin_ratio = used_margin / eq
        查询失败/权益未知/字段缺失返回 None（未知），按 fail-closed 保守处理。
        """
        if not self._account_manager:
            return None
        try:
            info = self._account_manager.get_account_info()
            if not info:
                return None
            equity = 0.0
            used_margin = 0.0
            for detail in info.get("details") or []:
                if not isinstance(detail, dict) or detail.get("ccy") != "USDT":
                    continue
                equity = self._to_float(detail.get("eq"))
                avail_eq = self._to_float(detail.get("availEq"))
                frozen = self._to_float(detail.get("frozenBal"))
                ord_frozen = self._to_float(detail.get("ordFrozen"))
                if equity > 0 and avail_eq > 0:
                    calc_used_margin = max(0.0, equity - avail_eq - max(0.0, frozen - ord_frozen))
                else:
                    calc_used_margin = frozen if frozen > 0 else ord_frozen
                used_margin = max(calc_used_margin, ord_frozen)
                break
            if equity <= 0:
                return None
            return min(1.0, max(0.0, used_margin / equity))
        except Exception as e:
            logger.warning(f"Failed to get margin ratio: {e}")
            return None

    def _get_equity(self) -> float:
        """当前权益；未知（未注入/查询失败/非正）返回 0.0，调用方据此回退旧口径。"""
        if not self._equity_monitor:
            return 0.0
        try:
            status = self._equity_monitor.get_equity_status()
            return max(0.0, float(status.get("current_equity", 0) or 0))
        except Exception as e:
            logger.warning(f"Failed to get equity for risk scaling: {e}")
            return 0.0

    def _get_drawdown_pct(self) -> Optional[float]:
        """获取回撤百分比；查询失败返回 None（未知），避免误判为无回撤"""
        # 优先使用 EquityMonitor（生产的权益/回撤权威源）
        if self._equity_monitor:
            try:
                status = self._equity_monitor.get_equity_status()
                peak = float(status.get("peak_equity", 0) or 0)
                current = float(status.get("current_equity", 0) or 0)
                if peak > 0 and current > 0:
                    return max(0.0, (peak - current) / peak)
                # 权益基准未就绪时，回退到历史最大回撤（初始为 0，避免误报）
                return float(status.get("max_drawdown_pct", 0) or 0)
            except Exception as e:
                logger.warning(f"Failed to get drawdown pct from equity_monitor: {e}")
        # 回退到 PositionManager（如果已接入）
        if self._position_manager:
            try:
                risk = self._position_manager.get_account_risk()
                if risk and risk.drawdown_pct is not None:
                    return float(risk.drawdown_pct)
            except Exception as e:
                logger.warning(f"Failed to get drawdown pct: {e}")
        return None

    def _get_position_count(self) -> int:
        """获取持仓数量"""
        if self._position_manager:
            return self._position_manager.get_position_count()
        return 0

    def _get_active_strategy_count(self) -> int:
        """获取活跃策略数量"""
        if self._session_manager:
            return len(self._session_manager.get_active_strategies())
        return 0

    def _save_risk_event(self, event: RiskEvent):
        """保存风险事件"""
        try:
            os.makedirs(self._persist_dir, exist_ok=True)
            with open(self._risk_log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                    "level": event.level.value,
                    "dimension": event.dimension.value if event.dimension else "",
                    "message": event.message,
                    "value": event.value,
                    "threshold": event.threshold,
                    "mitigation": event.mitigation.value,
                    "mitigation_result": event.mitigation_result,
                    # #163：打分那一刻的取数口径标记（见 core/risk_event_details.py）。
                    # 空 dict 只表示"该事件不由维度评分产生"（合成/回放/其它构造点），
                    # 不能读成"口径没问题"——这条区别是 #126/#156 诚实性契约的延伸。
                    "details": getattr(event, "details", None) or {},
                    "timestamp": event.timestamp,
                }, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.error(f"Failed to save risk event: {e}")
