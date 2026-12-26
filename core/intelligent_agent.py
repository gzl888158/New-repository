"""
智能交易体 (Intelligent Trading Agent) v2 - 生产级核心决策引擎

功能：
1. 市场状态感知与自适应决策
2. 信号质量评估与多维度审核（7维度）
3. 成长性学习：从历史交易中学习优化参数
4. 分层协调：策略级->资产级->全局级
5. 错误报警与自动恢复
6. 状态持久化：重启后恢复所有决策状态
7. 健康自检：自动检测并修复衰退状态
8. 决策审计追踪：完整决策链路可追溯
"""

from typing import Dict, Any, Optional
from datetime import datetime
from collections import deque
from pathlib import Path

# 根因修复 2026-10-19: 改用 loguru——stdlib logging 在本仓无 handler/级别配置，INFO/DEBUG 从未落盘（P32 断链根因之一）
from loguru import logger

# 负期望退出/黑名单/学习统计仅基于近 N 小时的成交，避免历史回撤期亏损
# 永久拖累判定（与 alert_evaluator._QUALITY_WINDOW_HOURS 口径一致）。
# P30 最小利润防线：各策略最低止盈目标比例与手续费覆盖倍数。
# 以上常量与阈值统一由 core._agent_shared 提供（单一事实源），此处 re-export。
from core._agent_market import AgentMarketMixin
from core._agent_health import AgentHealthMixin
from core._agent_state import AgentStateMixin
from core._agent_signal_checks import AgentSignalChecksMixin
from core._agent_signal_audit import AgentSignalAuditMixin
from core._agent_learning import AgentLearningMixin
from core._agent_strategy_lifecycle import AgentStrategyLifecycleMixin
from core._agent_blacklist import AgentBlacklistMixin

# 类型安全工具层与模块级枚举/数据类统一由 core._agent_shared 提供（单一事实源），
# 此处 re-export 保持 core.intelligent_agent.X 接口不变。
from core._agent_shared import (  # noqa: F401
    AgentDecision,
    AgentHealth,
    AlertSeverity,
    DecisionLevel,
    DecisionStats,
    MarketRegime,
    MarketSnapshot,
    _normalize_weights,
    _safe_finite,
    _safe_float,
    _safe_int,
    _LEARNING_WINDOW_HOURS,
    _MIN_PROFIT_FEE_MULTIPLIER,
    _MIN_PROFIT_TARGET_PCT,
)

class IntelligentTradingAgent(AgentBlacklistMixin, AgentStrategyLifecycleMixin, AgentLearningMixin, AgentSignalAuditMixin, AgentSignalChecksMixin, AgentStateMixin, AgentHealthMixin, AgentMarketMixin):
    """智能交易体 v2 - 生产级核心决策引擎"""

    # 状态持久化版本
    STATE_VERSION = 2
    STATE_FILENAME = "intelligent_agent_state.json"
    _EMERGENCY_REGIMES = ("extreme_volatility", "funding_crush", "liquidity_crisis")
    _EMERGENCY_RECOVERY_WINDOW = 60  # deep5: 紧急退出后 60s 滞后恢复（防边界抖动）

    def __init__(self, config: Optional[Dict] = None):
        self._config = config or {}

        # 状态持久化路径
        data_dir = self._config.get("data_dir", "./data")
        self._state_path = Path(data_dir) / self.STATE_FILENAME
        self._save_in_progress = False  # P2b: 防止 deferred save 并发堆积

        # 市场状态
        self._market_regimes: Dict[str, MarketRegime] = {}
        self._market_snapshots: Dict[str, deque] = {}  # symbol -> deque of snapshots

        # 统一市场状态引擎（可选注入；注入后优先真实 regime，未注入回退旧版分类，向后兼容）
        self._regime_engine = None

        # 多层信号前置过滤链（可选注入；注入后 audit_signal 优先走统一过滤器，向后兼容）
        self._signal_pre_filter_chain = None

        # 企业级：统一防抖动引擎（可选注入；注入后 AntiDebounceFilter 生效）
        self._debounce_engine = None

        # 指标流水线（可选注入；用于把决策动作/拒绝率/学习质量/自愈动作外发到统一观测面）
        self._metrics_pipeline = None
        self._learning_memory = None

        # 决策历史
        self._decision_history: deque = deque(maxlen=1000)
        self._rejected_decisions: deque = deque(maxlen=500)

        # 性能追踪
        self._strategy_performance: Dict[str, Dict] = {}
        self._symbol_performance: Dict[str, Dict] = {}

        # P11-1: 符号级黑名单
        self._symbol_blacklist: Dict[str, Dict] = {}
        self._blacklist_overrides: set = set()  # 人工解禁豁免：命中键不再被 P0 硬编码/自动学习重新拉黑
        self._symbol_detailed_stats: Dict[str, Dict] = {}

        # P1: 正期望符号白名单（键为 symbol，值为 {reason, updated_at, stats, seeded}）
        self._symbol_whitelist: Dict[str, Dict] = {}

        # P11-2: 策略自动暂停
        self._strategy_pause: Dict[str, Dict] = {}

        # P2-12: 策略永久退出（不再自动恢复）
        self._strategy_exit: Dict[str, Dict] = {}  # {strategy_name: {reason, exited_at, cumulative_pnl, recovery_count}}
        self._strategy_recovery_count: Dict[str, int] = {}  # 自动恢复次数
        # P2-12: 恢复观察期（grace 期），期间跳过永久退出判定，避免 reinstate 后立即再退出
        self._reinstate_grace_until: Dict[str, datetime] = {}
        self._reinstate_grace_hours = self._config.get("reinstate_grace_hours", 24)
        self._max_recovery_attempts = self._config.get("max_recovery_attempts", 3)  # 最多自动恢复3次
        # P3-1: 已退出策略自动恢复——原需人工 reinstate（退出即全系统零开单），冷却期满自动恢复+观察期
        self._auto_reinstate_enabled = bool(self._config.get("auto_reinstate_enabled", True))
        self._auto_reinstate_cooldown_hours = float(self._config.get("auto_reinstate_cooldown_hours", 24))
        self._exit_cumulative_pnl_threshold = self._config.get("exit_cumulative_pnl_threshold", -50)  # 累计亏损阈值
        self._exit_min_win_rate = self._config.get("exit_min_win_rate", 0.05)  # 退出胜率阈值
        self._exit_min_trades = self._config.get("exit_min_trades", 50)  # 退出最少交易数
        self._exit_min_profit_factor = self._config.get("exit_min_profit_factor", 0.5)  # 退出盈亏比阈值
        self._exit_negative_expectation_trades = self._config.get(
            "exit_negative_expectation_trades", 50
        )  # 负期望退出最少交易数

        # P11-3: 时段风险配置
        self._high_risk_hours: set = self._config.get("high_risk_hours", {4, 8, 11, 13, 17, 20, 22})
        self._medium_risk_hours: set = self._config.get("medium_risk_hours", {0, 1, 2, 15, 16, 21})
        self._hour_risk_multiplier: Dict[int, float] = {}

        # 学习参数
        self._learned_params: Dict[str, Any] = {}
        self._learning_epoch = 0
        self._last_learning_time = datetime.min

        # 企业级硬约束：各策略 min_signal_quality 硬下限（P1修复：提升防自适应接受低质信号）
        self._signal_quality_floors: Dict[str, float] = {
            "grid": 0.45,      # 0.35→0.45 Grid高频交易需要更高质量以覆盖手续费
            "scalping": 0.25,  # 0.18→0.25 Scalping超短线需要更强信号
            "trend": 0.40,     # 新增：趋势策略需要强确认
            "sniper": 0.35,    # 新增：狙击策略中等质量
            "oscillation_harvest": 0.35,  # 新增：震荡收割
            "donchian": 0.35,  # 新增：唐奇安突破
            "momentum_rotation": 0.35,    # 新增：动量轮动
        }

        # 报警状态
        self._active_alerts: Dict[str, Dict] = {}
        self._alert_cooldowns: Dict[str, float] = {}
        self._alert_manager = None

        # P12: 决策统计
        self._decision_stats = DecisionStats()

        # P12: 健康状态
        self._health = AgentHealth.HEALTHY
        self._last_health_check = datetime.now()
        self._health_check_interval = self._config.get("health_check_interval_seconds", 300)
        self._last_market_update = datetime.min
        self._stale_data_threshold = self._config.get("stale_data_threshold_seconds", 1800)
        self._max_rejection_rate = self._config.get("max_rejection_rate", 0.70)
        self._cumulative_reject_rate_threshold = self._config.get("cumulative_reject_rate_threshold", 0.70)
        self._min_audits_for_health_check = self._config.get("min_audits_for_health_check", 20)
        self._auto_reset_cooldown = self._config.get("auto_reset_cooldown_seconds", 3600)
        self._last_reset_time = datetime.min

        # P12: 决策审计追踪
        self._audit_trail: deque = deque(maxlen=self._config.get("audit_trail_max", 500))

        # 参数
        self.max_snapshots_per_symbol = 100
        # 卫生层-2: 快照 TTL（秒）—— 超过此年龄的 MarketSnapshot 视为过期，不参与趋势/MTF 判断
        self._snapshot_ttl_sec = float(self._config.get("snapshot_ttl_sec", 300))
        self.learning_interval_hours = 6
        self.min_confidence_threshold = self._config.get("min_confidence_threshold", 0.45)
        # 企业级：自适应置信度阈值封顶，避免低胜率/无历史策略把阈值推高形成拒单死亡螺旋
        self._adaptive_conf_cap = self._config.get("adaptive_confidence_cap", 0.50)
        self.max_consecutive_rejections = 5
        self._auto_pause_consecutive_losses = self._config.get("auto_pause_consecutive_losses", 5)
        self._auto_pause_hours = self._config.get("auto_pause_hours", 2)
        self._init_symbol_blacklist_config()

        # P20: 动态连续亏损阈值 - 基于账户规模和策略类型
        self._consecutive_loss_base = self._config.get("consecutive_loss_base", 3)  # 基础阈值
        self._consecutive_loss_small_account = self._config.get("consecutive_loss_small_account", 8)  # 小账户(<100 USDT)
        self._consecutive_loss_medium_account = self._config.get("consecutive_loss_medium_account", 6)  # 中账户(100-500 USDT)
        self._consecutive_loss_large_account = self._config.get("consecutive_loss_large_account", 5)  # 大账户(>500 USDT)
        self._consecutive_loss_grid_bonus = self._config.get("consecutive_loss_grid_bonus", 3)  # 网格策略额外容忍
        self._consecutive_loss_scalping_bonus = self._config.get("consecutive_loss_scalping_bonus", -1)  # 剥头皮更严格

        # P32: 策略权重 - 动态分配
        self._strategy_weights: Dict[str, float] = {
            "grid": 0.35, "trend": 0.30, "scalping": 0.20, "arbitrage": 0.15
        }
        # P2-fix-2026-10-12: 初值全 False 强制首跑刷新（原全 True 会在无 regime 数据时全放行——fail-closed）
        self._strategy_active: Dict[str, bool] = {
            "grid": False, "trend": False, "scalping": False, "arbitrage": False, "spot_grid": False,
        }
        self._last_strategy_switch = datetime.min
        self._strategy_switch_cooldown = 300  # 5分钟冷却
        # P2-fix: P32 置信度门控可配置（本 section 内 confidence_gate，默认 0.5）
        try:
            self._confidence_gate = float(self._config.get("confidence_gate", 0.5) or 0.5)
        except Exception:
            self._confidence_gate = 0.5
        # P2-fix-2026-10-12-deep: per-symbol 状态隔离——多 symbol 不同 regime 互不覆盖。
        # 全局 _strategy_active/_weights 改为"任一 symbol 启用即 True"的聚合视图，
        # AdaptiveController._auto_strategy_active(name) 不传 symbol 时查此聚合视图，
        # 具体某 symbol 是否真能开单仍由 audit_signal 内 _check_regime_compatibility 把关。
        self._strategy_weights_by_symbol: Dict[str, Dict[str, float]] = {}
        self._strategy_active_by_symbol: Dict[str, Dict[str, bool]] = {}
        self._last_strategy_switch_by_symbol: Dict[str, datetime] = {}
        self._emergency_exit_time_by_symbol: Dict[str, datetime] = {}  # deep5
        # AGI-Enh3: Regime 滞后稳定器——新 regime 必须持续 _regime_hysteresis_sec 秒才允许切换，
        # 防止 fused regime 高频抖动（实测 48h 内 731 次 range_bound 切换）导致策略权重震荡
        self._regime_proposed: Dict[str, str] = {}           # {symbol: proposed_regime}
        self._regime_proposed_since: Dict[str, float] = {}   # {symbol: first_seen_timestamp}
        self._regime_hysteresis_sec = 180                    # 新 regime 需持续 3 分钟才生效
        self._regime_confirmed: Dict[str, str] = {}          # {symbol: last_confirmed_regime}

        # P12: 尝试加载持久化状态
        self._load_state()

        # P0 止血：确定性硬黑名单（负期望网格符号），不依赖学习周期数据口径
        self._apply_p0_hard_blacklist()

        # P1: 正期望符号白名单种子（待 6h 学习重排后自动覆盖）
        self._apply_p1_initial_whitelist(); self._seed_extended_strategy_vocab()  # r269: 新策略初始词表 fail-closed

    # ========== 统一市场状态引擎注入（复用 MarketRegimeEngine 多因子融合） ==========

    def set_regime_engine(self, engine) -> None:
        """注入 MarketRegimeEngine，使智能体的市场状态感知复用已强化的多因子融合结果。"""
        self._regime_engine = engine
        logger.info("MarketRegimeEngine injected into IntelligentTradingAgent")

    def set_signal_pre_filter_chain(self, chain) -> None:
        """注入多层信号前置过滤链（SignalPreFilterChain），audit_signal 优先走统一过滤器框架。"""
        self._signal_pre_filter_chain = chain
        logger.info("SignalPreFilterChain injected into IntelligentTradingAgent")

    def set_debounce_engine(self, engine) -> None:
        """注入统一防抖动引擎（AntiDebounceEngine），供过滤链 AntiDebounceFilter 使用。"""
        self._debounce_engine = engine
        logger.info("AntiDebounceEngine injected into IntelligentTradingAgent")

    def set_metrics_pipeline(self, pipeline) -> None:
        """注入 MetricsPipeline，把决策动作/拒绝率/学习质量/自愈动作外发到统一指标流水线。

        未注入或 record 失败时静默降级，绝不阻塞决策主链路。
        """
        self._metrics_pipeline = pipeline
        logger.info("MetricsPipeline injected into IntelligentTradingAgent")

    def set_learning_memory(self, memory) -> None:
        """注入共享的跨 agent 决策与结果记忆。"""
        self._learning_memory = memory

    def set_alert_manager(self, alert_manager) -> None:
        """注入 AlertManager，使 raise_alert 的 CRITICAL/WARNING 告警可实时推送至运营通道。"""
        self._alert_manager = alert_manager

    def _record_metric(self, name: str, value: float, labels: Dict[str, str] = None) -> None:
        """安全埋点：将单个指标写入 MetricsPipeline，异常时仅 debug 日志不抛出。"""
        pipeline = self._metrics_pipeline
        if pipeline is None:
            return
        try:
            pipeline.record(name, value, labels=labels)
        except Exception as e:  # noqa: BLE001 - 埋点失败不得影响决策
            logger.debug(f"MetricsPipeline.record({name}) failed: {e}")

    # P32: 策略自动切换引擎

    # P30: 最低盈利阈值检查

    # P32: 磨损型交易检测 (Wear-Type Indicator)

    # P32: 多时间框架确认

    # P11-2: 自适应置信度阈值

    # P11-3: 时段风险等级

    # ── P2-12: 策略永久退出条件 ──

    # ── P11-2: 策略暂停/恢复（增强：记录恢复次数） ──

    # ── AgentProtocol 协议实现 ────────────────────────────────
