"""负责全局风控：回撤、亏损限额、保证金预警与阶梯式减仓。"""
import asyncio
import math
import time
from datetime import datetime, timedelta
from typing import Dict, Any, List
from loguru import logger

from kernel.external_flow import PeriodBaselineReanchor
# #497：跟单/框架外成交盈亏隔离（运营者 2026-12-05「跟单浮亏不算入，防止反复上锁」）。
from kernel.external_trade_flow import (
    EngineBookReader,
    ExternalTradeTracker,
    DEFAULT_POSITION_STATE_PATH,
    engine_attributed_equity,
    is_foreign_position,
)
from kernel.models import Position, Signal
from kernel.manual_override_scope import (
    is_protected_symbol,
    protected_symbols,
    set_protected_symbols,
)
from kernel.manual_protection_status import manual_protection_summary
from kernel.leverage_risk import leverage_liquidation_thresholds
from kernel.order_ownership import build_own_clordid
# #354：暂停所有权与解除资格是行为契约，字符串与谓词只允许一把尺子（utils 不反向依赖 risk）。
from utils.pause_ownership import (  # noqa: E402
    EQUITY_SELF_PAUSE_REASON,
    classify_pause_claim,
    classify_resume,
    is_equity_self_lock,
    operator_claim,
    pause_owner,
    risk_pause_subcode,
)
# r136（E5）：签字 peak_repair——历史峰值下移的唯一消费通道（提案/校验/归档见模块 docstring）。
from risk.peak_repair import (
    PEAK_REPAIR_ARCHIVE_DIR,
    PEAK_REPAIR_JOURNAL_PATH,
    PEAK_REPAIR_PATH,
    apply_signed_repair,
)
# r175（T1.1/T1.2/D5）：回撤分母统一、外部流/停机窗峰值自动重锚、手动仓独立告警。
# 逻辑落在新模块，守住本文件的复杂度冻结基线（只留薄委托与装配）。
from risk.equity_flow_guard import (
    compute_drawdown_basis as _compute_drawdown_basis_impl,
    maybe_reanchor_boot_gap as _maybe_reanchor_boot_gap_impl,
    note_peak_flow as _note_peak_flow_impl,
    peak_flow_seen as _peak_flow_seen_impl,
    prepare_boot_reanchor as _prepare_boot_reanchor_impl,
    read_positions_empty as _read_positions_empty,
    reanchor_peaks_from_external_flow as _reanchor_from_flow_impl,
)
from risk.manual_position_alerts import (
    maybe_alert_manual_position_risk as _manual_risk_alert_impl,
)
# r204：场地净仓 vs 引擎台账持仓的超额识别（只告警不改减仓；判据与限频在模块内，
# 本文件只留一行装配，守住复杂度冻结基线）。
from risk.venue_excess_watch import (
    alert_venue_excess as _alert_venue_excess,
    build_watcher as _build_venue_excess_watcher,
)

# #230 处置回执的封闭词汇表：只有 `submitted:` 算真动作（与 #180 缓解预算、#142 拒单归因
# 同一把尺子），`skipped/rejected/failed` 都必须逐条留痕，不许再发明「成功」的同义词（③ 口径）。
VERDICT_PREFIXES = ("submitted:", "skipped:", "rejected:", "failed:")


def _writer_identity() -> Dict[str, Any]:
    """#298/#288: 状态文件必须自带"谁写的"。取不到身份就落 unknown，不替实盘猜测。"""
    from kernel.unified_layer import writer_identity

    return writer_identity()


# #372：导出与重启回捞必须同指一个路径（一把尺子，不许长第二个写点）。
RISK_STATUS_PATH = "./data/risk_status.json"
# #366：磁盘手动控制指令 + 它的处置台账与原文归档（三条通道都要有名有姓）。
RISK_CONTROL_PATH = "./data/risk_control.json"
RISK_CONTROL_JOURNAL_PATH = "./data/risk_control_journal.jsonl"
# r137（E2）：暂停/恢复/升级账本——每次转换逐条记账（event/owner/subcode/理由/分母快照），
# 只追加不裁决（bankruptcy/max_drawdown 等处置路径是唯一写侧；读侧见 aligned 审计）。
PAUSE_JOURNAL_PATH = "./data/pause_journal.jsonl"

# 本版本 boot 不按磁盘的 is_paused 启动（#286，未授权恢复交易权限）；因此磁盘上的暂停态
# 字段是被「丢弃」的，丢弃必须是写得出来的事实，而不是让字段静默消失。
PROVENANCE_DROP_BOOT = "boot_does_not_restore_pause_286"
PROVENANCE_DROP_FILE = "file_absent"
PROVENANCE_DROP_UNDECODABLE = "undecodable_snapshot"
PROVENANCE_DROP_BAD_VALUE = "value_not_iso_string"


def _parse_provenance_ts(value):
    """档案时间戳：只认 isoformat 字符串，其余一律 None（不替磁盘猜时刻）。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class GlobalRiskControl:
    # r241: 启动期短暂网络抖动不得直接变成需运营者解除的粘性自锁。
    # 仅在 start() 建立持久 self-lock 之前重试；进入 _is_paused 后仍须显式
    # global_resume（#354 不变）。
    _BOOT_EQUITY_INIT_ATTEMPTS = 3
    _BOOT_EQUITY_RETRY_DELAYS = (1.0, 3.0)

    def __init__(self, config: Dict[str, Any], redis_cache, okx_client, alert_manager=None):
        self.config = config
        self.redis_cache = redis_cache
        self.okx_client = okx_client
        self._alert_manager = alert_manager  # 可选，通过 set_alert_manager 注入
        self._order_executor = None  # 风控前置：平仓/减仓信号走 order_executor 而非直接 place_order
        self._account_manager = None  # P1-⑤：单一权益基准源（通过 set_account_manager 注入）

        self._max_drawdown = config["trading"]["max_drawdown"]
        self._daily_max_loss = config["trading"]["daily_max_loss"]
        self._hourly_max_loss = config["trading"]["hourly_max_loss"]
        self._weekly_max_loss = config["trading"].get("weekly_max_loss", 0.06)

        self._margin_call_threshold = config["risk"]["margin_call_threshold"]
        self._margin_warning_threshold = config["risk"]["margin_warning_threshold"]
        self._position_loss_threshold = config["risk"]["position_loss_threshold"]
        self._full_close_threshold = config["risk"]["full_close_threshold"]

        self._max_consecutive_losses = config["trading"]["max_consecutive_losses"]
        self._consecutive_loss_window = timedelta(hours=4)

        self._initial_equity = None
        self._equity_initialized = False
        self._equity_init_retry_at = 0.0
        self._peak_equity = 0  # 历史峰值权益（跨重启持久化）
        self._effective_peak = 0  # 阶梯风控有效峰值（取max(历史峰值, 当前权益)）
        self._current_equity = 0.0  # 当前权益（每次检查时更新，供导出使用）
        self._daily_start_equity = None
        self._hourly_start_equity = None
        self._weekly_start_equity = None
        self._last_daily_reset_date = None
        self._last_hourly_reset = None
        self._last_weekly_reset_isoweek = None

        self._daily_pnl = 0.0
        self._hourly_pnl = 0.0
        self._weekly_pnl = 0.0

        # #231：框架外持仓浮盈/浮亏隔离——从权益中扣除手动仓的未实现盈亏，
        # 避免手动仓浮亏触发引擎的日亏/时亏/周亏熔断。
        self._foreign_unrealized_pnl = 0.0

        # 1-1 单一 RiskPolicy：外部划转（充值/提现）追踪，避免划转误触发日亏/回撤
        self._last_known_equity = 0.0
        self._last_known_upl = 0.0
        self._transfer_detect_threshold = float(config.get("risk", {}).get("transfer_detect_pct", 0.05))
        self._external_flow_reanchor = PeriodBaselineReanchor(self._transfer_detect_threshold)
        # r122：启动划转回放宽限——持久化峰值可能在引擎停机期间被提现"抬高"，
        # 在首次划转轮询（回放停机期流水）完成前，高回撤类处置暂缓（上限 boot_grace_seconds）。
        # 12-06 事故：22:37 提现 298.95，23:02 重启后 15.98% 假回撤触发 TIER2 强平。
        _ef_gr_cfg = config.get("risk", {}).get("external_flow", {}) or {}
        try:
            _grace_s = float(_ef_gr_cfg.get("boot_grace_seconds", 90.0) or 0.0)
        except (TypeError, ValueError):
            _grace_s = 90.0
        self._boot_flow_grace_seconds = max(0.0, _grace_s)
        self._boot_flow_grace_until = (time.monotonic() + self._boot_flow_grace_seconds
                                       if self._boot_flow_grace_seconds > 0 else 0.0)
        self._boot_grace_notice_at = 0.0
        self._boot_sanity_logged = False

        # #497：跟单/框架外成交盈亏隔离。运营者 2026-12-05 指令「跟单浮亏不算入，
        # 防止反复上锁」——跟单（clOrdId 空串，非引擎下单）的已实现/未实现盈亏
        # 不再计入引擎的时亏/日亏/周亏与回撤熔断；引擎自己的成交不受影响。
        # 口径与 fail-safe 方向见 kernel/external_trade_flow.py 模块头。
        _ext_cfg = config.get("risk", {}).get("external_pnl_exclusion", {}) or {}
        self._external_pnl_exclusion_enabled = bool(_ext_cfg.get("enabled", False))
        # r192：外部流 adjustment 实质变化时重锚日/时/周三基线（镜像 r191 Fix3 语义）。
        self._period_reanchor_epsilon = float(_ext_cfg.get("period_reanchor_epsilon", 0.05) or 0.0)
        self._period_anchor_adjustment = None
        self._period_reanchor_count = 0
        self._boot_ts = time.time()
        self._engine_book = EngineBookReader(
            str(_ext_cfg.get("position_state_path", DEFAULT_POSITION_STATE_PATH)),
            ttl=30.0,
        )
        # r175（T1.2）：上进程退出时是否有引擎持仓（停机窗缺口重锚的资格凭据）。
        self._boot_prior_positions_empty = _read_positions_empty(
            str(_ext_cfg.get("position_state_path", DEFAULT_POSITION_STATE_PATH)))
        self._venue_excess_watcher = _build_venue_excess_watcher(config, _ext_cfg)  # r204
        self._external_trade_tracker = ExternalTradeTracker(
            okx_client,
            boot_ts=self._boot_ts,
            book_provider=self.engine_book_symbols,
            poll_interval=float(_ext_cfg.get("poll_interval", 20.0)),
            retention_days=int(_ext_cfg.get("retention_days", 8)),
            enabled=self._external_pnl_exclusion_enabled,
        )
        self._foreign_symbols_logged = set()
        # r117（#500）：圈存跟单权益（smtSyncEq/spotCopyTradingEq，由 AccountManager
        # 每 30s 从原始载荷解析）+ 引擎自己的权益峰值（阶梯/最大回撤判据用引擎口径）。
        self._ringfenced_strategy_equity = 0.0
        self._engine_peak_equity = 0.0
        # r175（T1.2/D5）：停机窗重锚状态、外部流单次去重标记、手动仓告警限频表。
        self._boot_prior_engine_equity = 0.0
        self._boot_gap_reanchor_pending = False
        self._peak_flow_marker = None
        self._manual_risk_alert_ts: Dict[str, float] = {}
        # r117d（#503）：本 tick 实际采用的引擎权益与 foreign 来源（诊断/导出用）。
        self._engine_equity = 0.0
        # r136（E5）：签字 peak_repair 消费回执（repair_id/应用信息；boot 时 _initialize_equity 填充）。
        self._peak_repair_id = None
        self._peak_repair_info = None
        self._foreign_upl_source = "position_loop"
        # r185（#503 配对）：本 tick 的 am 快照是否已含 ext 扣除（AM 同段配对时为 True）。
        self._am_engine_includes_ext = False
        self._equity_monitor = None

        self._consecutive_losses = 0
        self._last_loss_time = None
        self._is_paused = False
        self._pause_reason = None
        self._pause_time = None  # 暂停开始时间（用于自动恢复计时）
        self._last_resume_time = None  # 上次恢复时间
        # #372：`_export_risk_status` 是整文件 dump，boot 起成 None 就等于把上一进程的
        # 档案事实覆盖掉 ⇒ 先把能带走的带走，带不走的写明丢弃回执。
        self._provenance_carried: List[str] = []
        self._provenance_dropped: List[Dict[str, Any]] = []
        # #366：磁盘手动控制指令的 request_id 集合（None=尚未从台账回放）
        self._manual_request_ids = None
        self._restore_provenance()

        # 阶梯式风控状态：记录已触发的阶梯，避免重复触发
        # 阶梯1: 回撤>=10% → 减仓20%
        # 阶梯2: 回撤>=15% → 减仓40%
        # 阶梯3: 回撤>=20% → 减仓60%
        # 阶梯4: 回撤>=25%(max_drawdown) → 全平+暂停
        # 紧急:  回撤>=50%(2倍阈值) → 强制全平
        self._tier1_threshold = 0.10
        self._tier2_threshold = 0.15
        self._tier3_threshold = 0.20
        self._tier_triggered = {1: False, 2: False, 3: False}
        # 阶梯重置：当回撤恢复到5%以内时，重置阶梯状态允许下次再次触发
        self._tier_reset_threshold = 0.05
        # TIER 冷却期：恢复后 30 分钟内不允许重新触发，给仓位重建时间
        self._tier_cooldown_seconds = 1800
        self._tier_cooldown_single_symbol = float(config.get("risk", {}).get("tier_cooldown_single_symbol", 300))
        self._tier_fault_scope = "multi"  # #51：最近一次 tier3 触发时的故障范围
        self._tier_last_recovered = {1: 0, 2: 0, 3: 0}

        self._circuit_breakers = CircuitBreakers(config, okx_client)
        self._breaker_linker = None  # P1-⑥：熔断联动器（通过 set_breaker_linker 注入）
        self._monitor_task = None  # 监控循环 task 引用（幂等启停 + 优雅取消）

        # 超时保护
        self._exchange_api_timeout = config.get("execution", {}).get("exchange_api_timeout", 10.0)
        self._file_io_timeout = 5.0
        # r177.2：账户级监控循环节拍（原硬编码 5s；抽为属性便于单测）
        self._monitor_interval = 5.0

    def _classify_tier_fault_scope(self, position_count: int) -> str:
        """#51：单标的故障（恰好 1 个持仓回撤）→ single；多标的/无持仓 → multi（保守）。"""
        return "single" if position_count == 1 else "multi"

    def _tier_cooldown_for(self, fault_scope: str) -> float:
        """#51：按故障范围取冷却时长——单标的短停、多标的全停。"""
        return self._tier_cooldown_single_symbol if fault_scope == "single" else self._tier_cooldown_seconds

    async def _refresh_tier_fault_scope(self) -> None:
        """#51：抓当前持仓数，判定最近一次 tier3 触发的故障范围（单标的短停/多标的系统性长停）。"""
        try:
            positions = await asyncio.to_thread(self.okx_client.get_positions)
            self._tier_fault_scope = self._classify_tier_fault_scope(len(positions or []))
        except Exception:
            self._tier_fault_scope = "multi"

    def set_order_executor(self, order_executor):
        """注入订单执行器（风控前置：平仓/减仓信号走 order_executor 经五层风控校验）"""
        self._order_executor = order_executor
        logger.info("OrderExecutor injected into GlobalRiskControl for pre-trade risk gate")

    def set_account_manager(self, account_manager):
        """注入 AccountManager 作为单一权益基准源（P1-⑤）。"""
        self._account_manager = account_manager
        if hasattr(self._circuit_breakers, "set_account_manager"):
            self._circuit_breakers.set_account_manager(account_manager)
        logger.info("AccountManager injected into GlobalRiskControl as single equity benchmark")

    def set_equity_monitor(self, equity_monitor):
        """r117（#500）：注入 EquityMonitor——L0 自动触发的判据源。

        圈存跟单权益从账户总权益中扣除后再喂监视器，跟单暴跌不再把
        EMERGENCY→L0 反复武装；引擎自身回撤照旧触发（监管口径未放宽）。
        r175（T1.2）：注册外部流回调，EquityMonitor 判定充值/提现后同步峰值族。
        """
        self._equity_monitor = equity_monitor
        setter = getattr(equity_monitor, "set_external_flow_callback", None)
        if callable(setter):
            try:
                setter(self.reanchor_peaks_from_external_flow)
                logger.info("[r175] EquityMonitor external-flow callback registered")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[r175] Register external-flow callback failed: {e}")

    # ── r175（T1.1/T1.2）：回撤分母统一与峰值自动重锚（实现在 risk/equity_flow_guard）──

    def _compute_drawdown_basis(self, equity: float, engine_equity: float) -> float:
        """T1.1：隔离开启时回撤分母统一为 effective_peak（引擎口径）。"""
        return _compute_drawdown_basis_impl(self, equity, engine_equity)

    def _maybe_reanchor_boot_gap(self, engine_equity: float) -> bool:
        """T1.2：停机窗资金缺口一次性重锚（上进程无仓 + 当前台账为空才执行）。"""
        return _maybe_reanchor_boot_gap_impl(self, engine_equity)

    def reanchor_peaks_from_external_flow(self, amount: float, equity: float,
                                          source: str = "equity_monitor") -> bool:
        """T1.2：EquityMonitor 外部流回调——峰值族按资金规模同步（单次去重）。"""
        return _reanchor_from_flow_impl(self, amount, equity, source)

    def _note_peak_flow(self, amount: float) -> None:
        _note_peak_flow_impl(self, amount)

    def _peak_flow_seen(self, amount: float) -> bool:
        return _peak_flow_seen_impl(self, amount)

    # ── r175（D5/T1.3）：手动白名单持仓独立告警（只告警，不自动处置）──

    def _maybe_alert_manual_position_risk(self, position, loss_ratio,
                                          liq_distance) -> bool:
        return _manual_risk_alert_impl(self, position, loss_ratio, liq_distance)

    def engine_book_symbols(self):
        """r117d（#503）：引擎持仓台账品种集（供 AccountManager 同段归属计算）。

        与 `_check_position_risk` 用的是同一个 EngineBookReader（30s TTL），
        并合并 OrderExecutor 的引擎归属快照（已受理开仓单 + 成交流水 + 默认600s
        宽限尾，r199 引入、r202 延长）：position_state.json 每 60s 才落盘，仅靠它会把刚开的
        引擎仓误判成跟单外部仓。reader 不可读仍返回 None（fail-safe 不隔离）。
        """
        reader = getattr(self, "_engine_book", None)
        if reader is None:
            return None
        try:
            book = reader.symbols()
        except Exception:  # noqa: BLE001
            return None
        if book is None:
            return None
        executor = getattr(self, "_order_executor", None)
        provider = getattr(executor, "engine_ownership_symbols", None)
        if not callable(provider):
            return book
        try:
            provisional = provider() or set()
        except Exception:  # noqa: BLE001
            return book
        return set(book) | set(provisional)

    def external_realized_since_boot(self) -> float:
        """r185（#503 配对）：本 boot 框架外已实现盈亏（ExternalTradeTracker 只读读数）。

        由 AccountManager 在同一 30s 快照段内调用（经 set_external_realized_provider
        注入），使 raw/ring/foreign_upl/ext 四项同段提交；GlobalRisk 读取该配对快照后
        不再用「旧 am_engine − 新 ext」跨时刻混搭（13:10 手动平仓 +3.02 利润被扣两次
        → 伪 −0.83% 时亏暂停）。轨道关闭 / 无 tracker / 异常 / 非有限数 ⇒ 0.0。
        """
        if not getattr(self, "_external_pnl_exclusion_enabled", False):
            return 0.0
        tracker = getattr(self, "_external_trade_tracker", None)
        if tracker is None:
            return 0.0
        try:
            val = float(tracker.external_realized_since_boot() or 0.0)
        except Exception:  # noqa: BLE001
            return 0.0
        return val if math.isfinite(val) else 0.0

    def _am_engine_ext_paired(self, am, am_engine_equity: float) -> bool:
        """r185（#503 配对）：am 快照是否已同段扣除 ext（缺该 getter 的桩/旧 AM ⇒ False）。"""
        if am is None or am_engine_equity <= 0:
            return False
        getter = getattr(am, "engine_equity_includes_external", None)
        if not callable(getter):
            return False
        try:
            return bool(getter())
        except Exception:  # noqa: BLE001
            return False

    def set_breaker_linker(self, breaker_linker):
        """注入 CircuitBreakerLinker，统一熔断写路径（P1-⑥）。

        当 GlobalRiskControl 的风控熔断（急速回撤/BTC波动/强平潮等）触发时，
        同步通知策略协调层的 CircuitBreakerLinker，使策略级阻断与全局暂停
        保持一致，消除「两套熔断实现并存、写路径不统一」的问题。
        """
        self._breaker_linker = breaker_linker
        logger.info("CircuitBreakerLinker injected into GlobalRiskControl for unified breaker write path")

    def set_manual_override_symbols(self, symbols) -> None:
        """同步手动开单白名单（scheduler 每轮风控循环从 order_executor 推送）。"""
        set_protected_symbols(symbols)

    def _is_manual_override(self, symbol: str) -> bool:
        """手动开单白名单持仓：全局风控完全绕行（见 `kernel/manual_override_scope`）。

        豁免加在 `_close_position`/`_reduce_position` 这两条下单原语上（唯一收口），
        而不是加在各调用分支——新增调用点不可能"忘记"检查。
        """
        return is_protected_symbol(symbol, "全局风控减仓/平仓")

    def _is_foreign_symbol(self, symbol: str) -> bool:
        """r117d（#503）：该品种只由框架外（跟单）持仓持有时为 True。

        判据与 #497 权益归属同源：引擎台账（r117d 起含策略归属过滤）里没有它，
        且不在手动白名单里。台账不可读 ⇒ False（fail-safe：不新增跳过类别，
        维持旧行为）。18:06:06 risk_l3 对跟单 ETH 市价减仓（−1.85 USDT）
        就是缺这道守卫：台账把跟单仓收编成「引擎自己的仓」。
        """
        if symbol in protected_symbols():
            return False  # 白名单路径由 _is_manual_override 负责回执
        # 归属隔离关闭时台账不具权威性（#497 开关语义）：维持旧行为，不新增跳过类别。
        if not getattr(self, "_external_pnl_exclusion_enabled", False):
            return False
        if getattr(self, "_engine_book", None) is None:
            return False
        book = self.engine_book_symbols()
        if book is None:
            return False
        return is_foreign_position(symbol, book)

    def _disposition(self, action: str, position: Position, verdict: str,
                     ratio: float | None = None) -> str:
        """#230 处置回执：每一次处置动作都必须留下「真做了什么」这一行。

        **Why**：`_check_position_risk` 一族分支先打 WARNING/ERROR 承诺动作（实盘 287 行/日），
        再调 `_close_position`/`_reduce_position`；这两条原语在命中手动开单豁免时一个裸
        `return`、一个 `return False`，而 `return False` 的三个调用点根本不消费返回值。
        结果「已承诺」与「一件没做」在日志里长得一样，全天唯一一条处置回执来自熔断分支。
        豁免侧的 `[manual-override-scope]` CRITICAL 按 symbol 300 s 限频，数量级对不上，
        不能代替逐条对齐（`test_receipts_are_not_throttled` 锁住这一点）。

        **口径**：verdict 前缀是封闭词汇表 `submitted|skipped|rejected|failed`——只有
        `submitted:` 算真动作（与 #180 缓解预算、#142 拒单归因同一把尺子）。级别也按它分：
        `submitted:` INFO、`skipped:` WARNING、`rejected:/failed:` ERROR，成功与失败不共用
        一个级别（#149 家族）。回执必须带绝对数：动作名、symbol、ratio、拒单 sCode，
        否则该行不可证伪（#210）。
        """
        detail = f"DISPOSITION[{action}] {position.symbol} verdict={verdict}"
        if ratio is not None:
            detail += f" ratio={ratio:.0%}"
        if not verdict.startswith(VERDICT_PREFIXES):
            raise ValueError(f"#230 回执词汇表封闭，拒绝 verdict={verdict!r}")
        if verdict.startswith("submitted:"):
            logger.info(detail)
        elif verdict.startswith(("rejected:", "failed:")):
            logger.error(detail)
        else:
            logger.warning(detail)
        return verdict

    async def _initialize_equity_for_boot(self) -> bool:
        """启动期权益基准有界重试；全部失败后由 start() 按原 #354 进入粘性自锁。"""
        for attempt in range(1, self._BOOT_EQUITY_INIT_ATTEMPTS + 1):
            try:
                if await self._initialize_equity():
                    if attempt > 1:
                        logger.info(
                            f"Global risk equity baseline initialized on boot attempt {attempt}/"
                            f"{self._BOOT_EQUITY_INIT_ATTEMPTS}; sticky self-lock avoided"
                        )
                    return True
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(
                    f"Failed to initialize global risk equity baseline on boot attempt "
                    f"{attempt}/{self._BOOT_EQUITY_INIT_ATTEMPTS}: {e}"
                )
            if attempt < self._BOOT_EQUITY_INIT_ATTEMPTS:
                delay = self._BOOT_EQUITY_RETRY_DELAYS[
                    min(attempt - 1, len(self._BOOT_EQUITY_RETRY_DELAYS) - 1)
                ]
                logger.warning(
                    f"Global risk equity baseline unavailable on boot attempt "
                    f"{attempt}/{self._BOOT_EQUITY_INIT_ATTEMPTS}; retrying in {delay:.1f}s before fail-closed"
                )
                await asyncio.sleep(delay)
        return False

    async def start(self):
        # 幂等启动：避免重复调用创建多套监控循环
        if self._monitor_task is not None and not self._monitor_task.done():
            return
        self._equity_initialized = False
        try:
            initialized = await self._initialize_equity_for_boot()
        except Exception as e:
            initialized = False
            logger.error(f"Failed to initialize global risk equity baseline: {e}")
        if initialized:
            # #354：基准可用不再等于运营者放行。若此前已有暂停（含本进程早一步按下的自锁），
            # 只登记「可以显式解除了」，绝不自动解除——解除是运营者的动作，不是数据的副作用。
            if self._is_paused:
                logger.warning(
                    f"#354 权益基准已可用，但暂停保持（所有权={pause_owner(self._pause_reason, True)}，"
                    f"须运营者显式 global_resume）: {self._pause_reason!r}"
                )
        else:
            was_paused = self._is_paused
            self._is_paused = True
            if not self._pause_reason:
                self._pause_reason = EQUITY_SELF_PAUSE_REASON
            if self._pause_time is None:
                self._pause_time = datetime.now()
            if not was_paused:
                self._journal_pause_event("pause", self._pause_reason, extra={"site": "start"})
            self._equity_init_retry_at = time.monotonic() + 30
            logger.critical("Global risk equity baseline unavailable; trading is fail-closed")
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def stop(self):
        task = self._monitor_task
        self._monitor_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _initialize_equity(self):
        account_info = await asyncio.to_thread(self.okx_client.get_account_info)
        if not account_info:
            logger.error("Cannot initialize global risk: exchange account info is unavailable")
            return False

        account = self.okx_client._parse_account_info(account_info)
        equity = float(account.total_equity)
        if not math.isfinite(equity) or equity <= 0:
            logger.error(f"Cannot initialize global risk: invalid account equity {equity!r}")
            return False

        self._initial_equity = equity
        self._daily_start_equity = equity
        self._hourly_start_equity = equity
        self._weekly_start_equity = equity

        # 从数据库加载历史峰值权益
        self._peak_equity = equity
        try:
            import sqlite3
            conn = sqlite3.connect(self.config["sqlite"]["db_path"])
            c = conn.cursor()
            c.execute("SELECT MAX(total_equity) FROM account_history")
            row = c.fetchone()
            if row and row[0] and row[0] > self._peak_equity:
                self._peak_equity = row[0]
            conn.close()
        except Exception as e:
            logger.warning(f"Failed to load peak equity from DB: {e}")

        # 历史峰值保留用于审计，effective_peak 用于阶梯风控
        # 如果启动时回撤已超过 tier2 阈值（15%），将 effective_peak 重置为当前权益
        # 避免历史峰值过高导致 TIER3 死亡螺旋（反复触发-恢复-再触发）
        current_drawdown = (self._peak_equity - equity) / self._peak_equity if self._peak_equity > 0 else 0
        if current_drawdown >= self._tier2_threshold:
            self._effective_peak = equity
            logger.warning(
                f"Startup drawdown {current_drawdown:.2%} >= tier2 {self._tier2_threshold:.2%} "
                f"(peak={self._peak_equity:.2f}, current={equity:.2f}). "
                f"Effective peak reset to current equity to break drawdown death spiral. "
                f"Historical peak preserved for audit."
            )
        else:
            self._effective_peak = self._peak_equity

        self._equity_initialized = True
        # r117（#500）：引擎口径峰值跨 boot 延续（写入点见 _export_risk_status）。
        # 读不到就按 0 起步，首个 tick 以当时的引擎权益为锚，不制造假回撤。
        _prev: Dict[str, Any] = {}
        try:
            import json as _json
            with open(RISK_STATUS_PATH, "r", encoding="utf-8") as f:
                _prev = _json.load(f) or {}
            _v = float(_prev.get("engine_peak_equity") or 0.0)
            if math.isfinite(_v) and _v > 0:
                self._engine_peak_equity = _v
        except Exception:
            pass
        # r136（E5）：签字 peak_repair 消费（无文件/未签字 ⇒ 零变化；修复只下移分母，
        # 不解除暂停——解除仍是运营者动作 #354/#500）。
        _repair = self._consume_peak_repair()
        # r175（T1.2）：登记停机窗资金缺口（实际位移等当前引擎台账可读且为空时执行；
        # 签字 repair 优先，二者不叠加）。
        if _repair is None:
            _prepare_boot_reanchor_impl(self, _prev)
        logger.info(f"Initial equity: {self._initial_equity:.2f}, Peak equity: {self._peak_equity:.2f}, Effective: {self._effective_peak:.2f}")
        return True

    def _consume_peak_repair(self):
        """r136（E5）：消费签字 peak_repair 文件（hash 校验→峰值族统一下移→归档＋repair_id）。

        无文件 ⇒ None（零行为变化）；未签字/哈希不符由 apply_signed_repair 隔离留证并返回 None。
        消费失败不阻断 boot（fail-safe：修复通道故障不能把启动拖死）。
        """
        try:
            applied = apply_signed_repair(
                path=PEAK_REPAIR_PATH,
                archive_dir=PEAK_REPAIR_ARCHIVE_DIR,
                journal_path=PEAK_REPAIR_JOURNAL_PATH,
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"r136 peak_repair consume failed: {e}")
            return None
        if not applied:
            return None
        values = applied["values"]
        self._peak_equity = values["peak_equity"]
        self._effective_peak = values["effective_peak"]
        self._engine_peak_equity = values["engine_peak_equity"]
        self._peak_repair_id = applied["repair_id"]
        self._peak_repair_info = applied
        logger.critical(
            f"r136 PEAK REPAIR APPLIED id={applied['repair_id']} "
            f"peak={self._peak_equity:.4f} effective={self._effective_peak:.4f} "
            f"engine_peak={self._engine_peak_equity:.4f} "
            f"superseded={applied.get('superseded')}"
        )
        return applied

    async def _monitor_loop(self):
        # r177.2：监督壳——迭代体内任何未捕获异常（含 IO 通道超时）都不得杀死账户级监控。
        # 12-14 事故：三处裸 wait_for(5s) 在代理风暴/线程池饥饿时抛 TimeoutError，循环
        # 静默死亡 6h（risk_status/equity_ledger 停更 12:08:35.9，
        # 详见 docs/ops/_r177_account_risk_deepdive.md）。取消语义不变：CancelledError 穿透。
        while True:
            try:
                await self._monitor_iteration()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"[r177.2] Global risk monitor iteration crashed, continuing: "
                    f"{type(e).__name__}: {e}")
            await asyncio.sleep(self._monitor_interval)

    async def _run_io_step(self, name: str, fn) -> None:
        """r177.2：IO 通道统一兜底——超时/异常只记日志，本轮跳过，不得杀死循环。

        wait_for 超时只取消 await，不取消线程内工作（线程仍会跑完；
        监控循环按自身节拍进入下一轮，不再被单步阻塞）。
        """
        try:
            await asyncio.wait_for(asyncio.to_thread(fn), timeout=self._file_io_timeout)
        except asyncio.TimeoutError:
            logger.warning(
                f"[r177.2] {name} 超过 {self._file_io_timeout:.1f}s 未完成"
                f"（线程仍在执行），本轮跳过")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"[r177.2] Error in {name}: {e}")

    async def _monitor_iteration(self):
        # 每个检查独立兜底：单个检查异常不能杀死整个风控监控循环（fail-safe）
        if not self._equity_initialized and time.monotonic() >= self._equity_init_retry_at:
            self._equity_init_retry_at = time.monotonic() + 30
            try:
                if await self._initialize_equity():
                    # #354：重试成功同样**不**自动解除暂停。这条分支正是 11-25 那次
                    # 「鉴权一恢复就静默开仓」的入口，按运营者下令改成只提示资格。
                    if is_equity_self_lock(self._pause_reason):
                        logger.warning(
                            "#354 权益基准重试成功，暂停保持：解除须运营者显式 "
                            f"global_resume（当前原因串={self._pause_reason!r}）"
                        )
                    logger.info("Global risk equity baseline initialized; normal risk monitoring enabled")
            except Exception as e:
                logger.error(f"Failed to retry global risk equity initialization: {e}")
        try:
            # #497：先补框架外成交台账，再算权益口径（本轮窗口 20s 节流，见 tracker）。
            if self._external_pnl_exclusion_enabled:
                await asyncio.to_thread(self._external_trade_tracker.maybe_poll)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in external trade flow poll: {e}")
        try:
            await self._check_account_risk()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in _check_account_risk: {e}")
        try:
            await self._check_position_risk()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in _check_position_risk: {e}")
        try:
            await self._check_consecutive_losses()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in _check_consecutive_losses: {e}")
        try:
            await self._check_circuit_breakers()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in _check_circuit_breakers: {e}")
        # 检查是否有手动重置指令
        await self._run_io_step("_check_manual_controls", self._check_manual_controls)
        # 消费告警引擎/dashboard 下发的干预信号（告警 → 交易动作闭环）
        await self._run_io_step("_check_alert_intervention", self._check_alert_intervention)
        # 导出风控状态到JSON文件，供dashboard读取真实状态（放到线程池避免阻塞事件循环）
        await self._run_io_step("_export_risk_status", self._export_risk_status)

    def _manual_journal(self, record: Dict[str, Any]) -> None:
        """#366：磁盘通道的每一次处置（含拒绝）都进台账；写失败不许吞掉结论。"""
        import json
        import os

        try:
            os.makedirs(os.path.dirname(RISK_CONTROL_JOURNAL_PATH), exist_ok=True)
            with open(RISK_CONTROL_JOURNAL_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.error(f"[#366] 手动控制台账写不进去（结论仍按拒绝执行）: {e}")

    def _journal_pause_event(self, event: str, reason, extra: Dict[str, Any] = None) -> None:
        """r137（E2）：暂停/恢复账本的唯一写侧（best-effort，写不进去绝不影响风控主路径）。

        `reason` 由调用方显式传入（恢复类事件必须传**被解除的那个理由**，不能读清零后的
        `self._pause_reason`）；owner/subcode 一律经共享谓词从该理由推导，读侧不反推字符串。
        """
        try:
            import json
            import os
            record = {
                "schema": "pause_journal.v1",
                "ts": datetime.now().isoformat(),
                "event": event,
                "owner": pause_owner(reason, True),
                "subcode": risk_pause_subcode(reason),
                "reason": reason,
                "pid": os.getpid(),
                "equity": {
                    "current": round(float(getattr(self, "_current_equity", 0.0) or 0.0), 4),
                    "engine": round(float(getattr(self, "_engine_equity", 0.0) or 0.0), 4),
                    "peak": round(float(getattr(self, "_peak_equity", 0.0) or 0.0), 4),
                    "effective_peak": round(float(getattr(self, "_effective_peak", 0.0) or 0.0), 4),
                    "engine_peak": round(float(getattr(self, "_engine_peak_equity", 0.0) or 0.0), 4),
                },
            }
            if extra:
                record.update(extra)
            dirname = os.path.dirname(PAUSE_JOURNAL_PATH)
            if dirname:
                os.makedirs(dirname, exist_ok=True)
            with open(PAUSE_JOURNAL_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception as e:
            logger.debug(f"[r137] pause_journal 写入失败（best-effort）: {e}")

    def _manual_seen_request_ids(self) -> set:
        """重放保护集合：进程内记着，重启后从台账里回放（与 ControlCommandGate 同一读法）。"""
        if self._manual_request_ids is None:
            self._manual_request_ids = set()
            try:
                import json
                with open(RISK_CONTROL_JOURNAL_PATH, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        rid = rec.get("request_id")
                        if rid and str(rec.get("result", "")).startswith("applied:"):
                            self._manual_request_ids.add(str(rid))
            except OSError:
                pass
        return self._manual_request_ids

    def _dispose_manual_control(self, raw: str, control: Dict[str, Any], result: str,
                                detail: Dict[str, Any]) -> None:
        """先归档原文再取走 pending：拒绝与应用都不许让指令凭空消失（#366 毁证面）。"""
        import os

        from utils.manual_control_gate import archive_name, journal_record

        request_id = control.get("request_id") if isinstance(control, dict) else None
        record = journal_record(
            str(control.get("action")) if isinstance(control, dict) else "unknown",
            {
                "by": control.get("by") if isinstance(control, dict) else None,
                "reason": control.get("reason") if isinstance(control, dict) else None,
                # 一次性证明（sha256 前 32 位，绑定 request_id）落台账：事后能离线复核
                # 「这条解除确实是持令牌的人授权的」，而令牌明文仍然不落盘。
                "disable_proof": control.get("disable_proof") if isinstance(control, dict) else None,
                "writer_pid": os.getpid(),
                "detail": detail,
            },
            result,
            request_id=request_id,
        )
        self._manual_journal(record)
        archived = os.path.join(os.path.dirname(RISK_CONTROL_PATH),
                                archive_name(result, datetime.now().isoformat()))
        try:
            with open(archived, "w", encoding="utf-8") as f:
                f.write(raw)
            os.remove(RISK_CONTROL_PATH)
        except OSError as e:
            logger.error(f"[#366] 手动控制指令归档失败，pending 保留待人工处置: {e}")

    def _check_manual_controls(self):
        """#366：磁盘手动控制指令必须有身份、有授权证明、有留痕，且不再顺手解除暂停。

        旧版只认一个 `action` 键：谁写都行、不问是谁、吃完 `os.remove`，所以 15:05:37.999
        那次 `reset_pause` 既无法归因也无法复原；r80 的授权门只挡 HTTP 面，挡不到这里。
        """
        import json
        import os

        from utils.manual_control_gate import (
            RECEIPT_REPLAY,
            RECEIPT_WELL_FORMED,
            classify_instruction,
            describe_key_gap,
        )
        from utils.operator_authorization import RECEIPT_APPLIED_PROOF, verify_disable_proof

        if not os.path.exists(RISK_CONTROL_PATH):
            return
        raw = ""
        try:
            with open(RISK_CONTROL_PATH, "r", encoding="utf-8") as f:
                raw = f.read()
            control = json.loads(raw)
        except (OSError, ValueError) as e:
            control, shape = {}, "denied:not_dict"
            detail = {"error": f"{type(e).__name__}: {e}"[:200]}
        else:
            shape = classify_instruction(control)
            detail = {} if shape == RECEIPT_WELL_FORMED else describe_key_gap(control)

        if shape != RECEIPT_WELL_FORMED:
            logger.critical(f"[#366] 手动控制指令被拒绝({shape}): "
                            f"{json.dumps(detail, ensure_ascii=False)[:300]}")
            self._dispose_manual_control(raw, control, shape, detail)
            return

        action = str(control.get("action"))
        request_id = str(control.get("request_id"))
        if request_id in self._manual_seen_request_ids():
            logger.critical(f"[#366] 手动控制指令重放被跳过: request_id={request_id}")
            self._dispose_manual_control(raw, control, RECEIPT_REPLAY,
                                         {"already_applied": True})
            return

        receipt = verify_disable_proof(control.get("disable_proof"), request_id)
        if receipt != RECEIPT_APPLIED_PROOF:
            logger.critical(f"[#366] 手动控制({action}) 授权未通过({receipt}) "
                           f"by={control.get('by')!r} request_id={request_id}")
            self._dispose_manual_control(raw, control, receipt, {"action": action})
            return

        if action == "reset_pause":
            released_reason = self._pause_reason if self._is_paused else None
            self._is_paused = False
            self._pause_reason = None
            self._consecutive_losses = 0
            self._daily_pnl = 0
            self._hourly_pnl = 0
            self._weekly_pnl = 0
            self._tier_triggered = {1: False, 2: False, 3: False}
            if released_reason:
                # r137（E2）：授权解除也进暂停账本（谁解除、解除的哪条理由）
                self._journal_pause_event("resume", released_reason,
                                          extra={"release": "manual_reset_pause",
                                                 "by": control.get("by"),
                                                 "request_id": request_id})
            logger.critical(f"[#366] 暂停已由授权指令清除: by={control.get('by')} "
                           f"reason={control.get('reason')} request_id={request_id}")
        elif action == "reset_peak":
            old_peak, old_effective = self._peak_equity, self._effective_peak
            new_peak = control.get("new_peak")
            if new_peak and float(new_peak) > 0:
                self._peak_equity = float(new_peak)
                self._effective_peak = float(new_peak)
            else:
                self._peak_equity = self._current_equity
                self._effective_peak = self._current_equity
            self._tier_triggered = {1: False, 2: False, 3: False}
            # #366：基准重锚不等于解除交易限制——旧分支在这里顺手 `_is_paused = False`。
            logger.critical(f"[#366] 回撤基准重锚 {old_peak:.2f} -> {self._peak_equity:.2f} "
                           f"(effective {old_effective:.2f} -> {self._effective_peak:.2f}) "
                           f"by={control.get('by')} is_paused 保持 {self._is_paused}")
        self._manual_seen_request_ids().add(request_id)
        self._dispose_manual_control(raw, control, receipt, {"action": action,
                                                            "new_peak": control.get("new_peak")})

    def _check_alert_intervention(self):
        """消费干预信号文件，形成「告警 → 交易动作」完整闭环。

        仅自动执行安全、可逆的动作：
        - global_pause：暂停开新仓（通过 global_resume / reset_pause 解除）
        - global_resume：仅当当前暂停确由干预信号引起时解除，避免突破熔断等硬暂停

        不可逆动作（emergency_close_all / cancel_all_orders 等）已在 dashboard
        端点内直接执行，此处仅记录并删除信号，避免 5s 监控循环重复处理。
        """
        try:
            import os
            import json
            sig_path = "./data/intervention_signal.json"
            if not os.path.exists(sig_path):
                return
            with open(sig_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if not raw:
                return
            sig = json.loads(raw)
            action = sig.get("action")
            source = sig.get("source", "")
            reason = sig.get("reason", "") or "干预信号"

            if action == "global_pause":
                claim = classify_pause_claim(self._pause_reason, self._is_paused)
                if claim in ("applied:not_paused", "applied:took_ownership_from_engine"):
                    before = self._pause_reason
                    self._is_paused = True
                    self._pause_reason = operator_claim(source, reason)
                    self._pause_time = datetime.now()
                    self._journal_pause_event("pause", self._pause_reason,
                                              extra={"site": "global_pause",
                                                     "claim": claim, "source": source})
                    logger.warning(
                        f"[告警闭环] global_pause 生效({claim})，暂停开新仓: {self._pause_reason}"
                        + (f"｜接管前={before!r}" if claim.endswith("from_engine") else "")
                    )
                else:
                    logger.warning(f"[告警闭环] global_pause 未改写暂停所有权({claim})，当前原因: {self._pause_reason}")
            elif action == "global_resume":
                receipt = classify_resume(self._pause_reason, self._is_paused,
                                          self._equity_initialized)
                if receipt.startswith("applied:"):
                    before = self._pause_reason
                    self._is_paused = False
                    self._last_resume_time = datetime.now()
                    self._pause_reason = None
                    self._journal_pause_event("resume", before,
                                              extra={"release": "global_resume",
                                                     "receipt": receipt, "source": source})
                    logger.warning(
                        f"[告警闭环] global_resume 生效({receipt})，恢复交易"
                        f"｜解除前原因={before!r}｜下令来源={source or '未声明'}"
                    )
                else:
                    logger.warning(
                        f"[告警闭环] global_resume 被拒绝({receipt})："
                        f"暂停所有权不被运营者解除条件覆盖"
                        f"(reason={self._pause_reason!r} "
                        f"baseline_available={self._equity_initialized} "
                        f"下令来源={source or '未声明'})"
                    )
            else:
                # emergency_close_all / cancel_all_orders 已由 dashboard 直接执行，不重复执行
                logger.info(f"[告警闭环] 忽略非自动执行干预动作: {action}（source={source}）")

            # 消费后删除信号文件，避免重复处理
            try:
                os.remove(sig_path)
            except OSError:
                pass
        except Exception as e:
            logger.debug(f"Failed to check alert intervention: {e}")

    def _restore_provenance(self):
        """#372：把上一进程留在 `risk_status.json` 里的**档案事实**接过来。

        只读不回写、也不改任何交易权限：`last_resume_time` 在本模块只被导出读（不参与计时），
        而磁盘上的 `is_paused`/`pause_time`/`pause_reason` 属于 #286（boot 不恢复暂停态），
        本版本不承接，但必须逐条写进 `provenance.dropped`——否则「重启毁证」又是不可归因的。
        """
        import json
        import os

        if not os.path.exists(RISK_STATUS_PATH):
            self._provenance_dropped.append({"field": "risk_status.json", "receipt": PROVENANCE_DROP_FILE})
            return
        try:
            with open(RISK_STATUS_PATH, "r", encoding="utf-8") as f:
                prev = json.load(f)
        except (OSError, ValueError) as e:
            self._provenance_dropped.append({
                "field": "risk_status.json", "receipt": PROVENANCE_DROP_UNDECODABLE,
                "error": f"{type(e).__name__}: {e}"[:200],
            })
            return
        if not isinstance(prev, dict):
            self._provenance_dropped.append({
                "field": "risk_status.json", "receipt": PROVENANCE_DROP_UNDECODABLE,
                "error": f"snapshot is {type(prev).__name__}, not a dict",
            })
            return

        resume_ts = prev.get("last_resume_time")
        if isinstance(resume_ts, str) and resume_ts:
            parsed = _parse_provenance_ts(resume_ts)
            if parsed is not None:
                self._last_resume_time = parsed
                self._provenance_carried.append("last_resume_time")
            else:
                self._provenance_dropped.append({"field": "last_resume_time",
                                                 "disk_value": resume_ts,
                                                 "receipt": PROVENANCE_DROP_UNDECODABLE})
        elif resume_ts is not None:
            self._provenance_dropped.append({"field": "last_resume_time",
                                             "disk_value": resume_ts,
                                             "receipt": PROVENANCE_DROP_BAD_VALUE})

        for field in ("is_paused", "pause_time", "pause_reason"):
            if prev.get(field) in (None, False, ""):
                continue
            self._provenance_dropped.append({"field": field, "disk_value": prev.get(field),
                                             "receipt": PROVENANCE_DROP_BOOT})
        if any(d["receipt"] == PROVENANCE_DROP_BOOT for d in self._provenance_dropped):
            logger.warning(
                f"[#372] 上一进程的暂停态未被本次 boot 承接（#286 未授权恢复交易权限）："
                f"{[d['field'] for d in self._provenance_dropped if d['receipt'] == PROVENANCE_DROP_BOOT]}"
            )

    def _external_pnl_diagnostics(self) -> Dict[str, Any]:
        """#497：隔离机制的实时读数（导出给 dashboard/排障，不许打断导出）。"""
        enabled = getattr(self, "_external_pnl_exclusion_enabled", False)
        diag = {"enabled": enabled}
        try:
            tracker = getattr(self, "_external_trade_tracker", None)
            if tracker is not None:
                diag.update(tracker.diagnostics())
        except Exception as e:  # noqa: BLE001
            diag["error"] = str(e)
        diag["foreign_unrealized_pnl"] = round(
            getattr(self, "_foreign_unrealized_pnl", 0.0), 6)
        # r117d（#503）：本 tick 实际采用的引擎权益与 foreign 来源。
        # account_tick = 30s 同段快照（r117d 主口径）；position_loop = 5s 环回退口径。
        diag["engine_equity"] = round(getattr(self, "_engine_equity", 0.0), 6)
        diag["foreign_upl_source"] = getattr(self, "_foreign_upl_source", "position_loop")
        # r185（#503 配对）：本 tick 的 am 快照是否已同段扣除 ext（True=无双扣）。
        diag["account_engine_includes_external"] = bool(
            getattr(self, "_am_engine_includes_ext", False))
        # r117（#500）：圈存跟单权益（smtSyncEq）= 跟单盈亏的权威通道读数。
        diag["ringfenced_equity"] = round(
            getattr(self, "_ringfenced_strategy_equity", 0.0), 6)
        diag["engine_peak_equity"] = round(
            getattr(self, "_engine_peak_equity", 0.0), 6)
        try:
            diag["engine_book_symbols"] = sorted(self.engine_book_symbols() or []) \
                if enabled else []
        except Exception:  # noqa: BLE001
            diag["engine_book_symbols"] = []
        return diag

    def get_status(self) -> dict:
        """r234：供调度器导出 risk_gate_status 的轻量全局暂停快照。

        与 ``_export_risk_status`` 同用实例内暂停字段及共享所有权判定；此前
        exporter 只探测 ``get_status``，本类没有该方法，导致磁盘上
        risk_gate_status.trading_paused=false 而 risk_status.is_paused=true。
        """
        paused = bool(getattr(self, "_is_paused", False))
        reason = getattr(self, "_pause_reason", None)
        pause_time = getattr(self, "_pause_time", None)
        return {
            "is_paused": paused,
            "pause_reason": reason,
            "pause_owner": pause_owner(reason, paused),
            "pause_time": pause_time.isoformat() if hasattr(pause_time, "isoformat") else pause_time,
            "resume_receipt_if_requested": classify_resume(
                reason, paused, bool(getattr(self, "_equity_initialized", False))),
        }

    def _export_risk_status(self):
        """导出当前风控状态到JSON文件，供dashboard实时读取"""
        try:
            import json
            import os
            # 从CircuitBreakers获取详细回撤状态
            cb_status = {}
            try:
                cb_status = self._circuit_breakers.get_drawdown_status()
            except Exception:
                pass

            status = {
                "current_equity": self._current_equity,
                "peak_equity": self._peak_equity,
                "effective_peak": self._effective_peak,
                # r117（#500）：引擎口径峰值（隔离开启时阶梯/最大回撤的实际分母）。
                "engine_peak_equity": getattr(self, "_engine_peak_equity", 0.0),
                # r136（E5）：签字 peak_repair 消费溯源（未消费=None；审计行在 peak_repair_journal.jsonl）。
                "repair_id": getattr(self, "_peak_repair_id", None),
                "peak_repair": getattr(self, "_peak_repair_info", None),
                # r117d（#503）：本 tick 采用的引擎权益（跨源核对用）。
                "engine_equity": getattr(self, "_engine_equity", 0.0),
                "initial_capital": self.config.get("trading", {}).get("total_capital", 100),
                "max_drawdown": self._max_drawdown,
                "daily_max_loss": self._daily_max_loss,
                "hourly_max_loss": self._hourly_max_loss,
                "weekly_max_loss": self._weekly_max_loss,
                "is_paused": self._is_paused,
                "pause_reason": self._pause_reason,
                # #354：所有权与「能不能解除」必须从磁盘就读得出来，不能靠运营者反推字符串。
                "pause_owner": pause_owner(self._pause_reason, self._is_paused),
                "resume_receipt_if_requested": classify_resume(
                    self._pause_reason, self._is_paused, self._equity_initialized),
                "pause_time": self._pause_time.isoformat() if self._pause_time else None,
                "last_resume_time": self._last_resume_time.isoformat() if self._last_resume_time else None,
                # #372：本次 boot 从上一进程档案里带走了什么、又按 #286 丢弃了什么。
                "provenance": {
                    "boot_writer_pid": os.getpid(),
                    "carried": list(self._provenance_carried),
                    "dropped": list(self._provenance_dropped),
                },
                "tier_triggered": self._tier_triggered,
                "tier_thresholds": {
                    "tier1": self._tier1_threshold,
                    "tier2": self._tier2_threshold,
                    "tier3": self._tier3_threshold,
                },
                "consecutive_losses": self._consecutive_losses,
                "daily_pnl": self._daily_pnl,
                "hourly_pnl": self._hourly_pnl,
                "weekly_pnl": self._weekly_pnl,
                "current_drawdown": (self._effective_peak - self._current_equity) / self._effective_peak if self._effective_peak > 0 else 0,
                "last_update": datetime.now().isoformat(),
                "process_running": True,
                "circuit_breakers": cb_status,
                # #497：跟单/框架外成交隔离的现场读数（enabled/累计/轮询/错误）。
                "external_pnl_exclusion": self._external_pnl_diagnostics(),
                # r179/P1-e：手动开单保护可见性（protected_symbols() 唯一发布源一次快照）。
                "manual_protection": manual_protection_summary(),
                # #298/#288: 写主与分母口径必须随文件落盘——`current_drawdown` 在引擎与看板两条链上
                # 分母不同（#301 就是被 fixture 分母 100.0 顶掉后让告警环下发了 global_pause），读磁盘即可归因。
                # #303: 本文件有按平台默认编码打开的读点（第 72 轮回归实测 cp936 崩）⇒ 磁盘只留标识符与数值。
                "writer": _writer_identity(),
                "drawdown_basis": {
                    "engine_denominator": "effective_peak",
                    "engine_numerator": "current_equity",
                    "denominators": {
                        "effective_peak": self._effective_peak,
                        "peak_equity": self._peak_equity,
                        "initial_capital": self.config.get("trading", {}).get("total_capital", 100),
                    },
                    "dashboard_consumer": "denominator=this file effective_peak, "
                                          "numerator=dashboard own snapshot total_equity",
                },
            }
            os.makedirs(os.path.dirname(RISK_STATUS_PATH), exist_ok=True)
            with open(RISK_STATUS_PATH, "w", encoding="utf-8") as f:
                json.dump(status, f, ensure_ascii=False, indent=2)

            # r138（E1）：单一 Equity Ledger 双写（W1–W2 迁移期）。RiskManager 唯一写者；
            # 全部读者 observe-only，决策路径未切换（W3 读切换另行签字）。失败不影响上方的
            # risk_status.json（best-effort）。
            try:
                from risk.equity_ledger import atomic_write_ledger, build_ledger_payload
                atomic_write_ledger(build_ledger_payload(
                    account_equity=self._current_equity,
                    engine_equity=getattr(self, "_engine_equity", 0.0),
                    peaks={
                        "account": self._peak_equity,
                        "effective": self._effective_peak,
                        "engine": getattr(self, "_engine_peak_equity", 0.0),
                    },
                    initial_capital=self.config.get("trading", {}).get("total_capital", 100),
                    tiers={
                        "tier1": self._tier1_threshold,
                        "tier2": self._tier2_threshold,
                        "tier3": self._tier3_threshold,
                        "triggered": self._tier_triggered,
                    },
                    writer_pid=os.getpid(),
                    repair_id=getattr(self, "_peak_repair_id", None),
                ))
            except Exception as le:
                logger.debug(f"[r138] equity_ledger 双写失败（best-effort）: {le}")
        except Exception as e:
            logger.debug(f"Failed to export risk status: {e}")

    def _defer_drawdown_actions(self, drawdown: float) -> bool:
        """r122：启动划转回放未完成时暂缓高回撤处置（只推迟，不改变判定口径）。

        - 仅在回撤 ≥ tier1 时生效（低回撤本就不会触发处置）；
        - 首次划转轮询（含跨停机流水回放）完成即解除；
        - 账管不可用/异常时按宽限截止时间兜底（≤ boot_grace_seconds）；
        - 任何异常一律返回 False（fail-open 到既有执行路径）。
        """
        try:
            grace_until = float(getattr(self, "_boot_flow_grace_until", 0.0) or 0.0)
            if grace_until <= 0 or time.monotonic() >= grace_until:
                return False
            if drawdown < float(getattr(self, "_tier1_threshold", 0.10) or 0.10):
                return False
            am = getattr(self, "_account_manager", None)
            ready = getattr(am, "is_external_flow_baseline_ready", None)
            if not callable(ready):
                return False  # 无划转追踪能力（旧/桩账管）不参与暂缓
            if ready():
                return False
            now_ts = time.time()
            if now_ts - float(getattr(self, "_boot_grace_notice_at", 0.0) or 0.0) >= 30.0:
                self._boot_grace_notice_at = now_ts
                logger.warning(
                    f"[r122] 启动划转回放窗口：回撤 {drawdown:.2%} ≥ tier1，但外部划转"
                    f"基线未就绪，暂缓回撤类处置（≤{float(getattr(self, '_boot_flow_grace_seconds', 0.0) or 0.0):.0f}s，"
                    f"回放完成即解除）")
            return True
        except Exception:
            return False

    async def _check_account_risk(self):
        if not self._equity_initialized or self._effective_peak <= 0:
            newly_paused = not self._is_paused
            if newly_paused:
                logger.critical("Skipping account risk calculation because the equity baseline is unavailable")
            self._is_paused = True
            if not self._pause_reason:
                self._pause_reason = EQUITY_SELF_PAUSE_REASON
            if self._pause_time is None:
                self._pause_time = datetime.now()
            if newly_paused:
                # r137（E2）：重复 tick 只补时刻不重复记账（每 5s 一圈，journal 不许刷屏）
                self._journal_pause_event("pause", self._pause_reason,
                                          extra={"site": "_check_account_risk"})
            return

        # 单一权益基准源（P1-⑤）：优先从 AccountManager 读取当前权益，消除多源分歧。
        if self._account_manager is not None:
            equity = self._account_manager.get_total_equity()
            upl = self._account_manager.get_total_unrealized_pnl()
            # #486：权益未可信＝仍是 config 种子。种子 52.00 对磁盘峰值 184.54 会造出假回撤
            # 71.8% 并真实市价平仓（11-28 18:15:20 现场）。数据不可信时不外动手：跳过本 tick。
            verified = getattr(self._account_manager, "is_equity_verified", None)
            if callable(verified) and not verified():
                now_ts = time.time()
                if now_ts - float(getattr(self, "_equity_unverified_notice_at", 0.0) or 0.0) >= 30.0:
                    self._equity_unverified_notice_at = now_ts
                    logger.critical(
                        f"#486 权益未可信（{equity:.2f} 是 config 种子，未经账户确认），"
                        "本 tick 跳过回撤/亏损类处置，等首次真实同步")
                return
            if equity <= 0:
                # 权益归零/爆仓：触发紧急平仓 + 暂停，而非静默短路放行
                logger.critical(f"Account equity {equity} <= 0, triggering emergency liquidation")
                await self._force_liquidation()
                already_bankrupt_pause = (
                    self._is_paused
                    and str(self._pause_reason or "").startswith("Account equity"))
                self._is_paused = True
                self._pause_reason = f"Account equity {equity} <= 0 (bankruptcy protection)"
                if self._pause_time is None:
                    self._pause_time = datetime.now()
                if not already_bankrupt_pause:
                    # r137（E2）：破产保护落账（owner=engine:other_reason，硬暂停）
                    self._journal_pause_event("pause", self._pause_reason,
                                              extra={"site": "bankruptcy", "equity_raw": equity})
                if self._alert_manager:
                    asyncio.create_task(self._alert_manager.send_alert(
                        "EQUITY_BANKRUPT", f"Account equity {equity} <= 0, forced liquidation",
                        severity="CRITICAL", symbol="ALL"
                    ))
                return
        else:
            account_info = await asyncio.to_thread(self.okx_client.get_account_info)
            if not account_info:
                return
            account = self.okx_client._parse_account_info(account_info)
            self.redis_cache.set_account_info(account)
            equity = account.total_equity
            upl = account.unrealized_pnl

        # 1-1: 外部划转（账单流水/百分比启发式）→ 平移日/时/周起始权益，避免误触发日亏/回撤。
        self._external_flow_reanchor.apply(self, equity, upl)
        self._last_known_equity = equity
        self._last_known_upl = upl

        if self._initial_equity is None:
            self._initial_equity = equity

        # #231：引擎自有权益 = 账户总权益 - 框架外持仓未实现盈亏。
        # 手动仓浮亏不进入引擎的日亏/时亏/周亏判据，避免「别人亏钱、引擎停摆」。
        # _foreign_unrealized_pnl 由同循环的 _check_position_risk 缓存，滞后最多 5s。
        # #497：再扣除本次 boot 以来框架外已实现盈亏（跟单平仓的落袋盈亏同样
        # 不是引擎的钱）。周期起始权益也锚在该口径上，故时/日/周盈亏自动只反映
        # 引擎自己的成交；两项调整均失败封闭（拿不到就当 0，维持旧行为）。
        # getattr 兜底：测试夹具用 object.__new__ 造半成品对象，缺新属性时退回旧行为。
        # r185：ext 两用——回退旧口径参与 engine 公式；未配对 am 快照回退旧公式（配对快照不再减新 ext）。
        external_realized = self.external_realized_since_boot()
        # r117（#500）：圈存跟单权益（smtSyncEq）——跟单盈亏的权威通道。
        # 交易所把跟单策略权益按市价重估并圈存（frozenBal==smtSyncEq），它不进
        # /trade/fills 也不出现在 /account/positions，#497 的 fills/book 归因
        # 对此结构性失明（15:57 时亏 −1.09% 的现场）。读不到/为 0 ⇒ 0（旧行为）。
        #
        # r117d（#503）：优先用 AccountManager 同一 30s 同步段的快照——
        #   am_engine = raw − ring − foreign_upl（三项同段写，无跨 tick 混搭）。
        # 旧口径（5s 持仓环的 foreign + 30s 的 raw/ring）在跟单快速重估时会
        # 拼出幻影：18:06–18:11 实测 engine 577→545（−32 USDT）随后回升，
        # 期间 1% 时亏门与 rapid_drawdown 被幻影击穿。快照不可用 ⇒ 回退旧口径。
        ringfenced = 0.0
        am_engine_equity = 0.0
        account_tick_foreign = None
        am = getattr(self, "_account_manager", None)
        if getattr(self, "_external_pnl_exclusion_enabled", False):
            getter = getattr(am, "get_ringfenced_strategy_equity", None) if am is not None else None
            if callable(getter):
                try:
                    ringfenced = max(0.0, float(getter() or 0.0))
                except (TypeError, ValueError):
                    ringfenced = 0.0
            engine_getter = getattr(am, "get_engine_equity", None) if am is not None else None
            if callable(engine_getter):
                try:
                    _am_engine = float(engine_getter() or 0.0)
                except (TypeError, ValueError):
                    _am_engine = 0.0
                # 0 = 首次同步前/账户读取失败 ⇒ 回退旧口径（fail-safe 不变）
                if _am_engine > 0:
                    am_engine_equity = _am_engine
            foreign_getter = getattr(am, "get_foreign_unrealized_pnl", None) if am is not None else None
            if am_engine_equity > 0 and callable(foreign_getter):
                try:
                    _tick_foreign = foreign_getter()
                    if _tick_foreign is not None:
                        account_tick_foreign = float(_tick_foreign)
                except (TypeError, ValueError):
                    account_tick_foreign = None
        am_engine_has_ext = self._am_engine_includes_ext = self._am_engine_ext_paired(am, am_engine_equity)
        self._ringfenced_strategy_equity = ringfenced
        if am_engine_equity > 0:
            # 引擎口径：am 快照 − 本 boot 框架外已实现。调整量 = raw − am_engine + ext，
            # 使断路器/监视器在 raw 基准上落到同一引擎口径（含已实现项）。
            equity_foreign_upl = (account_tick_foreign
                                  if account_tick_foreign is not None
                                  else self._foreign_unrealized_pnl)
            self._foreign_unrealized_pnl = equity_foreign_upl
            self._foreign_upl_source = "account_tick"
            # r185：ext 已同段扣除（配对）时不再叠减本 tick 新 ext（防「旧快照 − 新 ext」双扣）。
            ext_extra = 0.0 if am_engine_has_ext else external_realized
            total_adjustment = (equity - am_engine_equity) + ext_extra
            engine_equity = max(0.0, am_engine_equity - ext_extra)
        else:
            equity_foreign_upl = self._foreign_unrealized_pnl
            self._foreign_upl_source = "position_loop"
            total_adjustment = equity_foreign_upl + ringfenced + external_realized
            engine_equity = engine_attributed_equity(
                equity, equity_foreign_upl + ringfenced, external_realized)
        self._engine_equity = engine_equity
        # #497：断路器按同一口径看权益（drawdown 历史里不再混入跟单摆动）。
        # r117：圈存权益同样计入调整量。开关关闭时调整量恒为 0 —— 与旧行为完全一致。
        breakers = getattr(self, "_circuit_breakers", None)
        if breakers is not None:
            breakers.set_equity_adjustment(
                total_adjustment
                if getattr(self, "_external_pnl_exclusion_enabled", False) else 0.0)
        # r117：EquityMonitor（EMERGENCY→L0 自动触发的判据源）同一口径。
        # r117d：engine 模式下 AccountManager 直接喂引擎口径，这里推 0 ——
        # 两处都减会双重扣减（monitor 的 feed 内部还会减 _equity_adjustment）。
        em = getattr(self, "_equity_monitor", None)
        push = getattr(em, "set_equity_adjustment", None) if em is not None else None
        if callable(push):
            try:
                if am_engine_equity > 0:
                    push(0.0)
                else:
                    push(total_adjustment
                         if getattr(self, "_external_pnl_exclusion_enabled", False) else 0.0)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"EquityMonitor adjustment push failed: {e}")

        current_time = datetime.now()
        self._roll_period_baselines(engine_equity, current_time, total_adjustment)

        self._daily_pnl = engine_equity - self._daily_start_equity
        self._hourly_pnl = engine_equity - self._hourly_start_equity
        self._weekly_pnl = engine_equity - self._weekly_start_equity

        # 保存当前权益，供导出使用
        self._current_equity = equity

        if equity > self._peak_equity:
            self._peak_equity = equity
            self._effective_peak = equity

        # 回撤计算（r175/T1.1）：隔离开启时统一用 effective_peak 当分母——该值在
        # boot 已按 tier2 重置、外部净流出会同步下移；旧口径的 engine_peak 可能
        # 永久停在旧账户规模上，制造两位数假回撤（12-14 09:03 事故）。
        self._maybe_reanchor_boot_gap(engine_equity)
        drawdown = self._compute_drawdown_basis(equity, engine_equity)

        # r122：回放窗口内暂缓回撤类处置（提现导致的假回撤；回放完成/超时即恢复）
        if self._defer_drawdown_actions(drawdown):
            return
        # r122 启动 sanity：宽限结束后首个 tick 若回撤仍 ≥ tier1，明示按真实回撤处置
        # （只告警不改峰值——改峰值会掩盖真实亏损，属安全削弱）。
        if not getattr(self, "_boot_sanity_logged", False):
            self._boot_sanity_logged = True
            if drawdown >= self._tier1_threshold:
                logger.critical(
                    f"[r122] 启动 sanity：回放宽限结束/回放已完成后回撤仍 {drawdown:.2%} ≥ tier1 "
                    f"({self._tier1_threshold:.2%})——按真实回撤处置（峰值不自动改写）")

        # ============ 阶梯式风控：分级减仓 + 分级恢复 ============
        # 分级恢复阈值：回撤回落时逐步恢复仓位（每次恢复一级）
        # tier1减20%，恢复阈值=8%；tier2减40%，恢复阈值=12%；tier3减60%，恢复阈值=17%
        tier_recover_thresholds = {
            1: self._tier1_threshold * 0.8,  # 8%
            2: self._tier2_threshold * 0.8,  # 12%
            3: self._tier3_threshold * 0.85, # 17%
        }

        # 分级恢复：从最高级开始检查，回撤恢复后逐级恢复
        if any(self._tier_triggered.values()):
            for tier in sorted(self._tier_triggered.keys(), reverse=True):
                if not self._tier_triggered[tier]:
                    continue
                recover_thresh = tier_recover_thresholds.get(tier, 0.05)
                if drawdown < recover_thresh:
                    # 恢复该阶梯：重新加仓该阶梯减掉的部分
                    reduce_ratio = {1: 0.20, 2: 0.40, 3: 0.60}.get(tier, 0.20)
                    logger.info(f"TIER {tier} RECOVERY: Drawdown {drawdown:.2%} < {recover_thresh:.2%}, "
                               f"restoring {reduce_ratio*100:.0f}% positions")
                    # 恢复仓位通过新信号自然建仓，这里只解除限制标记
                    self._tier_triggered[tier] = False
                    # 记录恢复时间，进入冷却期
                    self._tier_last_recovered[tier] = time.time()

        # 阶梯3: 回撤>=20% → 减仓60%（最高阶梯，触发后不再重复）
        # 冷却期内不重复触发，给仓位重建时间；#51 冷却按故障范围分级
        tier3_in_cooldown = (time.time() - self._tier_last_recovered[3]) < self._tier_cooldown_for(self._tier_fault_scope)
        if drawdown >= self._tier3_threshold and not self._tier_triggered[3] and not self._is_paused and not tier3_in_cooldown:
            logger.warning(f"TIER 3 RISK: Drawdown {drawdown:.2%} >= {self._tier3_threshold:.2%}, reducing 60% positions")
            await self._refresh_tier_fault_scope()
            await self._reduce_all_positions(0.60, "tier3_drawdown")
            self._tier_triggered[3] = True

        # 阶梯2: 回撤>=15% → 减仓40%
        elif drawdown >= self._tier2_threshold and not self._tier_triggered[2] and not self._is_paused:
            logger.warning(f"TIER 2 RISK: Drawdown {drawdown:.2%} >= {self._tier2_threshold:.2%}, reducing 40% positions")
            await self._reduce_all_positions(0.40, "tier2_drawdown")
            self._tier_triggered[2] = True

        # 阶梯1: 回撤>=10% → 减仓20%
        elif drawdown >= self._tier1_threshold and not self._tier_triggered[1] and not self._is_paused:
            logger.warning(f"TIER 1 RISK: Drawdown {drawdown:.2%} >= {self._tier1_threshold:.2%}, reducing 20% positions")
            await self._reduce_all_positions(0.20, "tier1_drawdown")
            self._tier_triggered[1] = True

        # ============ 原有阈值风控 ============
        # 紧急回撤保护：超过阈值的2倍立即停止所有交易
        emergency_drawdown = drawdown >= self._max_drawdown * 2

        daily_loss_ratio = (self._daily_pnl / self._daily_start_equity) if self._daily_start_equity else 0.0
        hourly_loss_ratio = (self._hourly_pnl / self._hourly_start_equity) if self._hourly_start_equity else 0.0
        weekly_loss_ratio = (self._weekly_pnl / self._weekly_start_equity) if self._weekly_start_equity else 0.0
        checks = [
            ("max_drawdown", drawdown >= self._max_drawdown,
             f"Max drawdown {drawdown:.2%} exceeded threshold {self._max_drawdown:.2%} (effective_peak={self._effective_peak:.2f}, current={equity:.2f})", self._handle_max_drawdown),
            ("daily_loss", daily_loss_ratio <= -self._daily_max_loss,
             f"Daily loss {daily_loss_ratio:.2%} exceeded threshold {self._daily_max_loss:.2%}", self._handle_daily_loss),
            ("hourly_loss", hourly_loss_ratio <= -self._hourly_max_loss,
             f"Hourly loss {hourly_loss_ratio:.2%} exceeded threshold {self._hourly_max_loss:.2%}", self._handle_hourly_loss),
            ("weekly_loss", weekly_loss_ratio <= -self._weekly_max_loss,
             f"Weekly loss {weekly_loss_ratio:.2%} exceeded threshold {self._weekly_max_loss:.2%}", self._handle_weekly_loss),
        ]

        for check_name, condition, message, handler in checks:
            if condition and not self._is_paused:
                logger.error(message)
                await handler()

        # 紧急回撤保护：立即强制平仓并暂停
        if emergency_drawdown and not self._is_paused:
            logger.critical(f"EMERGENCY DRAWDOWN PROTECTION: {drawdown:.2%} >= {self._max_drawdown*2:.2%}, force liquidating ALL positions")
            await self._force_liquidation()
            self._is_paused = True
            self._pause_reason = f"Emergency drawdown protection ({drawdown:.2%})"
            self._pause_time = datetime.now()
            self._journal_pause_event("pause", self._pause_reason,
                                      extra={"site": "emergency_drawdown",
                                             "drawdown": round(float(drawdown), 6)})

    async def _check_position_risk(self):
        positions = await asyncio.to_thread(self.okx_client.get_positions)
        if not positions:
            # #231：无持仓时框架外盈亏归零
            self._foreign_unrealized_pnl = 0.0
            return

        # 获取账户总权益用于计算分品种仓位占比
        account_info = await asyncio.to_thread(self.okx_client.get_account_info)
        try:
            total_equity = float(account_info.get("totalEq") or 0) if account_info else 0.0
        except (TypeError, ValueError):
            total_equity = 0.0

        # 按symbol聚合持仓保证金（同symbol可能有多策略）
        symbol_margins: Dict[str, float] = {}
        parsed_positions = []
        # #231：累计框架外持仓的未实现盈亏，用于从权益中扣除
        foreign_upl = 0.0
        # #497：引擎自己的持仓台账（跟单仓不在里面）；台账不可读 ⇒ None ⇒ fail-safe
        engine_book = None
        if getattr(self, "_external_pnl_exclusion_enabled", False):
            engine_book = self.engine_book_symbols()

        for pos_data in positions:
            position = self.okx_client._parse_position(pos_data)
            if not position:
                continue

            if position.margin <= 0:
                continue

            # 极小保证金仓位（<1 USDT）跳过亏损比率检查，仅依赖 liqPx 距离检测
            # 避免因 DB 恢复仓位或 cross-margin 模式下 margin 估算失真导致的误报
            margin_too_small = position.margin < 1.0

            # #231/#497：累计框架外持仓的未实现盈亏（手动白名单 ∪ 不在引擎台账里的品种）
            manual_protected = self._is_manual_override(position.symbol)
            if manual_protected or is_foreign_position(
                    position.symbol, engine_book):
                foreign_upl += position.unrealized_pnl
                if position.symbol not in self._foreign_symbols_logged:
                    self._foreign_symbols_logged.add(position.symbol)
                    logger.info(
                        f"[#497] 框架外持仓识别 {position.symbol} "
                        f"upl={position.unrealized_pnl:+.4f}（不计入引擎盈亏判据）"
                    )

            parsed_positions.append(position)
            self.redis_cache.set_position(position)

            # 聚合同symbol保证金
            if position.symbol not in symbol_margins:
                symbol_margins[position.symbol] = 0
            symbol_margins[position.symbol] += position.margin

            # 单仓位亏损检查（原有逻辑）
            if position.unrealized_pnl < -position.margin * self._position_loss_threshold:
                logger.warning(f"Position loss {abs(position.unrealized_pnl)/position.margin:.2%} exceeds threshold for {position.symbol}")
                await self._handle_position_loss(position)

            if position.unrealized_pnl < -position.margin * self._full_close_threshold:
                logger.error(f"Position loss {abs(position.unrealized_pnl)/position.margin:.2%} exceeds full close threshold for {position.symbol}")
                await self._close_position(position)

            # 保证金监控：亏损占保证金比例，接近维持保证金率时预警（极小保证金仓位跳过）
            if not margin_too_small and position.margin > 0 and position.unrealized_pnl < 0:
                loss_ratio = abs(position.unrealized_pnl) / position.margin
                if loss_ratio > 0.7:
                    logger.critical(f"MARGIN WARNING: {position.symbol} loss_ratio={loss_ratio:.2%}, close to liquidation")
                    if loss_ratio > 0.8:
                        logger.error(f"Margin ratio critical for {position.symbol}, auto-closing")
                        await self._close_position(position)

            # 逐仓风险隔离：基于OKX强平价(liqPx)做距离监控，提前主动减仓避免强平费
            # isolated模式下，单仓强平不影响其他仓位，但仍要避免真的爆仓产生强平费
            liq_distance = None
            try:
                liq_px_str = pos_data.get("liqPx", "") or pos_data.get("liqPx", "0")
                liq_px = float(liq_px_str) if liq_px_str else 0.0
                mark_px = position.mark_price
                if liq_px > 0 and mark_px > 0:
                    # 强平距离 = |mark - liq| / mark
                    liq_distance = abs(mark_px - liq_px) / mark_px
                    # r199：高杠杆按名义强平缓冲缩窄阈值；普通杠杆沿用 3%/6%/10%。
                    _liq_crit, _liq_reduce, _liq_alert = leverage_liquidation_thresholds(
                        getattr(position, "leverage", 0), 0.03, 0.06, 0.10)
                    # 低于动态全平线（普通杠杆仍为 <3%）：极危险，立即全平该仓位
                    if liq_distance < _liq_crit:
                        logger.critical(
                            f"LIQUIDATION IMMINENT: {position.symbol} ({position.side}) "
                            f"mark={mark_px:.4f} liq={liq_px:.4f} distance={liq_distance:.2%}, force closing"
                        )
                        await self._close_position(position)
                    # 低于动态减仓线（普通杠杆仍为 <6%）：危险，减仓50%降低风险
                    elif liq_distance < _liq_reduce:
                        logger.error(
                            f"LIQUIDATION WARNING: {position.symbol} ({position.side}) "
                            f"mark={mark_px:.4f} liq={liq_px:.4f} distance={liq_distance:.2%}, reducing 50%"
                        )
                        await self._reduce_position(position, 0.50)
                    # 低于动态告警线（普通杠杆仍为 <10%）：警告
                    elif liq_distance < _liq_alert:
                        if self._alert_manager:
                            asyncio.create_task(
                                self._alert_manager.send_alert(
                                    "LIQUIDATION_WARNING",
                                    f"{position.symbol} ({position.side}) mark={mark_px:.4f} liq={liq_px:.4f} distance={liq_distance:.1%}",
                                    severity="WARNING",
                                    symbol=position.symbol
                                )
                            )
                        logger.warning(
                            f"LIQUIDATION ALERT: {position.symbol} ({position.side}) "
                            f"mark={mark_px:.4f} liq={liq_px:.4f} distance={liq_distance:.2%}"
                        )
            except (ValueError, TypeError):
                pass

            # r175（D5/T1.3）：手动白名单持仓只告警不处置。上面的减仓/全平分支命中
            # 豁免后只留 skipped 回执；浮亏/强平距离达线时补一条独立 CRITICAL 通道，
            # 明确风险自担。300s/symbol 限频，异常不外溢到 5s 持仓环。
            if manual_protected:
                loss_ratio = (abs(position.unrealized_pnl) / position.margin
                              if position.unrealized_pnl < 0 else 0.0)
                self._maybe_alert_manual_position_risk(
                    position, loss_ratio, liq_distance)

        # 分品种仓位限制检查：单品种保证金不超过总权益的25%
        if total_equity > 0:
            max_single_symbol_ratio = 0.25  # 单品种最多占总权益25%
            for symbol, margin in symbol_margins.items():
                ratio = margin / total_equity
                if ratio > max_single_symbol_ratio:
                    logger.warning(f"Single symbol {symbol} margin ratio {ratio:.2%} > {max_single_symbol_ratio:.2%}, "
                                   f"margin={margin:.2f}, equity={total_equity:.2f}")
                    # 超限时减仓到阈值内
                    # 找到该symbol的持仓
                    for pos in parsed_positions:
                        if pos.symbol == symbol:
                            excess_ratio = (ratio - max_single_symbol_ratio) / ratio
                            if excess_ratio > 0.1:  # 超过10%才减
                                logger.warning(f"Reducing {symbol} by {excess_ratio*100:.0f}% due to single symbol limit")
                                await self._reduce_position(pos, excess_ratio)

        # r204：场地净仓 > 引擎台账持仓的框架外超额只告警（不减仓）；#231 缓存框架外浮盈亏
        _alert_venue_excess(parsed_positions, self._venue_excess_watcher)
        self._foreign_unrealized_pnl = foreign_upl

    async def _check_consecutive_losses(self):
        try:
            orders = await asyncio.to_thread(self.okx_client.get_order_history, limit=50)
        except Exception as e:
            logger.warning(f"Failed to fetch order history for consecutive loss check: {e}")
            return
        if not orders:
            return

        now = datetime.now()
        recent_orders = []
        for o in orders:
            try:
                update_ms = float(o.get("updateTime") or 0)
                if update_ms <= 0:
                    continue
                ts = datetime.fromtimestamp(update_ms / 1000)
            except (TypeError, ValueError, OSError, OverflowError):
                continue
            if (now - ts) <= self._consecutive_loss_window:
                recent_orders.append(o)

        closed_loss_orders = []
        for o in recent_orders:
            if o.get("state") != "filled":
                continue
            try:
                pnl = float(o.get("pnl") or 0)
            except (TypeError, ValueError):
                continue
            if pnl < 0:
                closed_loss_orders.append(o)

        self._consecutive_losses = len(closed_loss_orders)

        if self._consecutive_losses >= self._max_consecutive_losses:
            logger.error(f"Consecutive losses {self._consecutive_losses} exceeded threshold {self._max_consecutive_losses}")
            await self._handle_consecutive_losses()

    def _roll_period_baselines(self, equity: float, current_time: datetime, adjustment: float = 0.0) -> None:
        """检测日/小时/周翻篇 与 外部流 adjustment 实质变化：重建起始权益基准，并解除对应亏损限额暂停。

        用日期/整点/ISO周比较，避免 5 秒监控循环错过 00:00 边界。

        r192：外部流 adjustment（foreign_upl＋ringfenced＋external_realized）实质漂移
        （≥epsilon）时同样重锚三基线到当前 engine_equity——镜像 r191 Fix3 对
        `_equity_history` 的重锚，避免外部手动仓盈亏漂移/瞬态 foreign_upl 把
        engine_equity 抬/压后锚成基线，制造幻影日/时/周亏（12-19 00:00:02 的
        Weekly max loss -108.20 即此因：周基线 608.55 高于引擎真实峰值 506.95）。
        """
        self._maybe_reanchor_period_baselines(equity, adjustment)
        current_date = current_time.date()
        if self._last_daily_reset_date != current_date:
            self._daily_start_equity = equity
            self._last_daily_reset_date = current_date
            self._release_loss_pause("Daily max loss")
        current_hour = current_time.replace(minute=0, second=0, microsecond=0)
        if self._last_hourly_reset != current_hour:
            self._hourly_start_equity = equity
            self._last_hourly_reset = current_hour
            self._release_loss_pause("Hourly max loss")
        current_isoweek = current_time.isocalendar()[:2]  # (year, week)
        if self._last_weekly_reset_isoweek != current_isoweek:
            self._weekly_start_equity = equity
            self._last_weekly_reset_isoweek = current_isoweek
            self._release_loss_pause("Weekly max loss")

    def _maybe_reanchor_period_baselines(self, equity: float, adjustment: float) -> None:
        """r192：外部流 adjustment 实质变化时重锚日/时/周三基线（镜像 r191 Fix3 语义）。

        `_period_anchor_adjustment` 记录上次锚定时的 adjustment；与当前差值 ≥ epsilon
        即重锚。额外加「基线已实质陈旧」守卫：仅当 engine_equity 与周基线偏离 ≥ epsilon
        才重锚——已配对快照（r185）下正常外部平仓（ext 已隔离、engine_equity 仅真实微动）
        不会被误重锚，真实引擎盈亏也不会被误吸收。
        """
        epsilon = float(getattr(self, "_period_reanchor_epsilon", 0.05) or 0.0)
        if epsilon <= 0:
            return
        cur = float(adjustment or 0.0)
        prev = getattr(self, "_period_anchor_adjustment", None)
        if prev is None:
            self._period_anchor_adjustment = cur
            return
        if abs(cur - prev) < epsilon:
            return
        weekly = getattr(self, "_weekly_start_equity", None)
        if weekly is not None and abs(float(equity) - float(weekly)) < epsilon:
            return
        self._daily_start_equity = equity
        self._hourly_start_equity = equity
        self._weekly_start_equity = equity
        self._period_anchor_adjustment = cur
        self._period_reanchor_count = int(getattr(self, "_period_reanchor_count", 0)) + 1
        logger.info(
            f"GlobalRisk period baselines re-anchored: adjustment {prev:.4f} -> {cur:.4f} "
            f"(eps={epsilon:.4f}, engine_equity={equity:.4f})"
        )

    def _release_loss_pause(self, reason_prefix: str) -> None:
        """统计周期翻篇：解除对应亏损限额的暂停（此类暂停已禁止 60s 自动复活）。"""
        if self._is_paused and str(self._pause_reason or "").startswith(reason_prefix):
            released_reason = self._pause_reason
            self._is_paused = False
            self._pause_reason = None
            self._pause_time = None
            # r137（E2）：恢复必须记「被解除的理由」（清零后的 None 不是事实）
            self._journal_pause_event("resume", released_reason,
                                      extra={"release": "period_rollover",
                                             "prefix": reason_prefix})
            logger.info(f"Trading resumed: {reason_prefix} pause released on new period")

    async def _handle_max_drawdown(self):
        if self._alert_manager:
            asyncio.create_task(self._alert_manager.send_alert(
                "MAX_DRAWDOWN", "Max drawdown exceeded, forcing full liquidation",
                severity="CRITICAL", symbol="ALL"
            ))
        logger.critical("Max drawdown exceeded, forcing full liquidation")
        await self._force_liquidation()
        self._is_paused = True
        self._pause_reason = "Max drawdown exceeded"
        self._pause_time = datetime.now()
        self._journal_pause_event("pause", self._pause_reason, extra={"site": "max_drawdown"})

    async def _handle_daily_loss(self):
        if self._alert_manager:
            asyncio.create_task(self._alert_manager.send_alert(
                "DAILY_LOSS_LIMIT", "Daily max loss exceeded, closing positions and stopping",
                severity="CRITICAL", symbol="ALL"
            ))
        logger.critical("Daily max loss exceeded, closing all positions and stopping")
        await self._reduce_all_positions(1.0, "daily_loss_circuit_breaker")
        self._is_paused = True
        self._pause_reason = "Daily max loss exceeded"
        self._pause_time = datetime.now()
        self._journal_pause_event("pause", self._pause_reason, extra={"site": "daily_loss"})

    async def _handle_hourly_loss(self):
        if self._alert_manager:
            asyncio.create_task(self._alert_manager.send_alert(
                "HOURLY_LOSS_LIMIT", "Hourly max loss exceeded, pausing",
                severity="ERROR", symbol="ALL"
            ))
        logger.error("Hourly max loss exceeded, pausing aggressive strategies")
        self._is_paused = True
        self._pause_reason = "Hourly max loss exceeded"
        self._pause_time = datetime.now()
        self._journal_pause_event("pause", self._pause_reason, extra={"site": "hourly_loss"})

    async def _handle_weekly_loss(self):
        if self._alert_manager:
            asyncio.create_task(self._alert_manager.send_alert(
                "WEEKLY_LOSS_LIMIT", "Weekly max loss exceeded, stopping trading for 24h",
                severity="CRITICAL", symbol="ALL"
            ))
        logger.critical("Weekly max loss exceeded, stopping trading for 24h")
        self._is_paused = True
        self._pause_reason = "Weekly max loss exceeded"
        self._pause_time = datetime.now()
        self._journal_pause_event("pause", self._pause_reason, extra={"site": "weekly_loss"})

    async def _handle_consecutive_losses(self):
        if self._alert_manager:
            asyncio.create_task(self._alert_manager.send_alert(
                "CONSECUTIVE_LOSSES", f"Consecutive losses ({self._consecutive_losses}) exceeded",
                severity="ERROR", symbol="ALL"
            ))
        logger.error("Consecutive losses exceeded, pausing trading")
        self._is_paused = True
        self._pause_reason = f"Consecutive losses ({self._consecutive_losses}) exceeded"
        self._pause_time = datetime.now()
        self._journal_pause_event("pause", self._pause_reason,
                                  extra={"site": "consecutive_losses"})

    async def _handle_margin_call(self, position: Position):
        logger.error(f"Margin call on {position.symbol}, closing position")
        await self._close_position(position)

    async def _handle_position_loss(self, position: Position):
        if position.unrealized_pnl < -position.margin * self._full_close_threshold:
            logger.error(f"Full close threshold reached for {position.symbol}")
            await self._close_position(position)
        else:
            logger.warning(f"Reducing position by 50% for {position.symbol}")
            await self._reduce_position(position, 0.5)

    async def _force_liquidation(self):
        """紧急强制平仓：分批次平仓避免砸盘，大仓位分2-3次"""
        try:
            positions = await asyncio.to_thread(self.okx_client.get_positions)
            if not positions:
                logger.info("No positions to liquidate")
                return

            # 按仓位大小排序：先平小仓位（流动性好），再平大仓位
            parsed_positions = []
            for pos_data in positions:
                position = self.okx_client._parse_position(pos_data)
                if position and float(position.quantity) > 0:
                    parsed_positions.append(position)

            # 按保证金大小排序（小的先平）
            parsed_positions.sort(key=lambda p: p.margin)

            logger.critical(f"EMERGENCY LIQUIDATION: closing {len(parsed_positions)} positions in batches")

            for i, position in enumerate(parsed_positions):
                abs(float(position.quantity))
                pos_value = position.margin * position.leverage

                # 大仓位（保证金>5 USDT 或 价值>30 USDT）分批次平仓，避免滑点
                if position.margin > 5 or pos_value > 30:
                    # 分2次平仓：先平50%，等0.5秒再平剩余
                    logger.warning(f"Large position {position.symbol} (margin={position.margin:.2f}), batch closing")
                    await self._close_position(position, ratio=0.5)
                    await asyncio.sleep(0.5)
                    await self._close_position(position, ratio=1.0)  # 平剩余全部
                else:
                    # 小仓位直接平
                    await self._close_position(position)

                # 每次平仓间隔0.3秒，避免API限频
                await asyncio.sleep(0.3)

            logger.critical("Emergency liquidation completed")
        except Exception as e:
            logger.error(f"Error in _force_liquidation: {e}")

    async def _reduce_all_positions(self, ratio: float, reason: str = "tier_drawdown"):
        """阶梯式风控：按比例减仓所有持仓，避免一次性砸盘
        ratio: 减仓比例 (0.20=减20%, 0.40=减40%, 0.60=减60%)
        P1-5: 并行优化 — asyncio.gather 替代串行 + sleep，REST 限流器自动序列化
        """
        try:
            positions = await asyncio.to_thread(self.okx_client.get_positions)
            if not positions:
                logger.info(f"No positions to reduce for {reason}")
                return

            # 收集需要减仓的持仓
            reduce_tasks = []
            for pos_data in positions:
                position = self.okx_client._parse_position(pos_data)
                if not position or float(position.quantity) <= 0:
                    continue

                pos_qty = abs(float(position.quantity))
                reduce_qty = pos_qty * ratio
                if pos_qty > 0 and reduce_qty > 0:
                    reduce_tasks.append((position, reduce_qty))

            if not reduce_tasks:
                logger.info(f"No positions need reduction for {reason}")
                return

            # P1-5: 并行执行减仓（REST 限流器自动序列化，避免 API 限频）
            async def reduce_one(position, reduce_qty):
                try:
                    acted = await self._reduce_position(position, ratio)
                    verdict = "reduced" if acted else "SKIPPED(manual_override guard)"
                    logger.info(f"{reason}: {verdict} {position.symbol} by {ratio*100:.0f}% (qty={reduce_qty:.4f})")
                    return bool(acted)
                except Exception as e:
                    logger.error(f"{reason}: failed to reduce {position.symbol}: {e}")
                    return False

            results = await asyncio.gather(*[reduce_one(pos, qty) for pos, qty in reduce_tasks])
            reduced_count = sum(1 for r in results if r)

            logger.warning(f"{reason} completed: reduced {reduced_count} positions by {ratio*100:.0f}%")
        except Exception as e:
            logger.error(f"Error in _reduce_all_positions ({reason}): {e}")

    async def _close_position(self, position: Position, ratio: float = 1.0) -> str:
        """平仓，支持部分平仓（ratio<1.0）
        ratio: 平仓比例，1.0=全部平仓，0.5=平50%

        风控前置架构：优先通过 order_executor 下单（经五层风控校验），
        order_executor 不可用时回退到直接 place_order（保留原有重试逻辑）。

        返回 #230 处置回执 verdict（`submitted|skipped|rejected|failed` 前缀）。
        既有调用点不消费返回值也能审计，因为每个出口都自己写了回执行。
        """
        side = "sell" if position.side == "long" else "buy"
        pos_contracts = abs(float(position.quantity))
        close_contracts = pos_contracts * ratio
        if close_contracts <= 0:
            return self._disposition("close", position, "skipped:zero_quantity", ratio=ratio)
        if self._is_manual_override(position.symbol):
            return self._disposition("close", position, "skipped:manual_override", ratio=ratio)
        if self._is_foreign_symbol(position.symbol):
            return self._disposition("close", position, "skipped:foreign_position", ratio=ratio)
        # #202: position.quantity 是交易所「张数」，而下单入口（executor 信号与 place_order）
        # 一律要「币数」。直接喂张数时：executor 侧会被平仓裁剪夹成全平（ratio 语义消失），
        # 回退侧则超量拒单。换算只在 ctVal 已知时改变数值，缺失时 parse_face_value 退化为 1。
        close_coins = await asyncio.to_thread(
            self.okx_client.contracts_to_coins, position.symbol, close_contracts)

        # 风控前置：优先走 order_executor（平仓模式，跳过L1保证金但保留L4/L5）
        if self._order_executor is not None:
            try:
                signal_type = "stop_loss" if ratio >= 1.0 else "reduce_position"
                close_signal = {
                    "signal_type": signal_type,
                    "symbol": position.symbol,
                    "direction": side,
                    "price": float(position.mark_price),
                    "quantity": close_coins,
                    "leverage": position.leverage,
                    "strategy_name": "global_risk",
                    "reduce_ratio": ratio,
                    "reason": f"global_risk close ratio={ratio:.2f}",
                    "priority": 999,
                    "timestamp": datetime.now().isoformat(),
                }
                await self._order_executor.handle_signal(close_signal)
                if ratio < 1.0:
                    logger.info(f"Partial close via order_executor: {position.symbol} {ratio*100:.0f}%")
                return self._disposition("close", position, "submitted:order_executor", ratio=ratio)
            except Exception as e:
                logger.error(f"order_executor close failed for {position.symbol}, fallback to direct place_order: {e}")

        # 回退：直接走减仓正门（order_executor 不可用时）
        for attempt in range(3):
            try:
                result = await asyncio.to_thread(
                    self.okx_client.place_reduce_market,
                    position.symbol,
                    side,
                    position_contracts=pos_contracts,
                    target_contracts=close_contracts,
                    leverage=position.leverage,
                    clOrdId=build_own_clordid(
                        self.config, position.symbol, tag="close", strategy="global_risk"),
                    reason=f"global_risk close ratio={ratio:.2f}",
                )
                if result and result.get("_failed"):
                    error_code = result.get("sCode", "")
                    if error_code in {"50011", "50013", "50014"}:
                        logger.warning(f"Rate limited on {position.symbol}, switching API key")
                        self.okx_client._rotate_key()
                        continue
                    logger.error(f"Failed to close {position.symbol}: {result.get('sMsg', '')}")
                    return self._disposition(
                        "close", position, f"rejected:sCode={error_code or 'None'}", ratio=ratio)
                if ratio < 1.0:
                    logger.info(
                        f"Partial close {position.symbol}: {ratio*100:.0f}% "
                        f"(qty={close_coins:.4f} coins / {close_contracts:.4f} contracts)")
                return self._disposition("close", position, "submitted:direct", ratio=ratio)
            except Exception as e:
                logger.error(f"Attempt {attempt+1} failed to close {position.symbol}: {e}")
                if attempt < 2:
                    await asyncio.sleep(0.5)
                    self.okx_client._rotate_key()
        logger.critical(f"Failed to close {position.symbol} after 3 attempts")
        return self._disposition("close", position, "failed:after_3_attempts", ratio=ratio)

    async def _reduce_position(self, position: Position, ratio: float) -> bool:
        """风控前置：减仓优先走 order_executor（经五层风控校验），回退到直接下单

        返回是否真的下单：手动开单豁免时返回 False，调用方据此区分「已减仓」与「已跳过」。

        #230 契约：返回类型**必须是 bool**，不得改成 verdict 字符串——
        `_reduce_all_positions.reduce_one` 用 `if acted` 判定，非空字符串恒真会把
        「已跳过」报成「已减仓」（#221 同族语义反转）。逐条对齐由 `_disposition` 的回执负责。
        """
        if self._is_manual_override(position.symbol):
            self._disposition("reduce", position, "skipped:manual_override", ratio=ratio)
            return False
        if self._is_foreign_symbol(position.symbol):
            self._disposition("reduce", position, "skipped:foreign_position", ratio=ratio)
            return False
        side = "sell" if position.side == "long" else "buy"
        pos_contracts = abs(float(position.quantity))
        reduce_contracts = pos_contracts * ratio
        # #202: 同 _close_position——张数必须换算成币数再进下单入口，否则 executor 侧
        # 被裁剪成全平（ratio 语义丢失），回退侧超量被交易所拒/截断。
        reduce_coins = await asyncio.to_thread(
            self.okx_client.contracts_to_coins, position.symbol, reduce_contracts)

        if self._order_executor is not None:
            try:
                reduce_signal = {
                    "signal_type": "reduce_position",
                    "symbol": position.symbol,
                    "direction": side,
                    "price": float(position.mark_price),
                    "quantity": reduce_coins,
                    "leverage": position.leverage,
                    "strategy_name": "global_risk",
                    "reduce_ratio": ratio,
                    "reason": f"global_risk reduce ratio={ratio:.2f}",
                    "priority": 500,
                    "timestamp": datetime.now().isoformat(),
                }
                await self._order_executor.handle_signal(reduce_signal)
                self._disposition("reduce", position, "submitted:order_executor", ratio=ratio)
                return True
            except Exception as e:
                logger.error(f"order_executor reduce failed for {position.symbol}, fallback to direct: {e}")

        try:
            result = await asyncio.to_thread(
                self.okx_client.place_reduce_market,
                position.symbol,
                side,
                position_contracts=pos_contracts,
                target_contracts=reduce_contracts,
                leverage=position.leverage,
                clOrdId=build_own_clordid(
                    self.config, position.symbol, tag="reduce", strategy="global_risk"),
                reason=f"global_risk reduce ratio={ratio:.2f}",
            )
            # #180/#183 同族：正门没接单就不算「已减仓」，缓解预算不能记成 executed
            if not result or result.get("_failed"):
                logger.error(
                    f"[#202] global_risk 减仓未成交 {position.symbol}: "
                    f"sCode={(result or {}).get('sCode') or 'None'} "
                    f"sMsg={(result or {}).get('sMsg') or ''}"
                )
                self._disposition(
                    "reduce", position,
                    f"rejected:sCode={(result or {}).get('sCode') or 'None'}", ratio=ratio)
                return False
            self._disposition("reduce", position, "submitted:direct", ratio=ratio)
            return True
        except Exception as e:
            logger.error(f"Failed to reduce {position.symbol}: {e}")
            self._disposition("reduce", position, f"failed:{type(e).__name__}", ratio=ratio)
            return False

    async def reduce_position_for_mitigation(self, position: Position, ratio: float,
                                             reason: str = "") -> bool:
        """#126-b：RealTimeRiskMonitor 缓解链的公开减仓入口。

        只做委托，不另起口径：豁免表（_is_manual_override）、order_executor 五层风控、
        #124 提交出口归属复核全部沿用 _reduce_position——账户级风控减仓在实盘唯一被审计过的
        安全路径就是这条。返回 False 表示「没下单」（豁免/失败），调用方据此区分已减与已跳过。
        """
        clamped = min(0.5, max(0.0, float(ratio)))
        if clamped <= 0:
            return False
        logger.warning(
            f"[MITIGATION] reduce_position {position.symbol} ratio={clamped:.2f} "
            f"reason={reason or 'unspecified'}"
        )
        return await self._reduce_position(position, clamped)

    async def _check_circuit_breakers(self):
        """分级响应黑天鹅事件：
        - minor: 仅暂停，60秒后自动恢复
        - major: 暂停+减仓30%，300秒后自动恢复
        - extreme: 暂停+强制全平，需手动reset恢复
        
        强化：恢复前确认市场已稳定（连续3次检查未触发），避免反复触发
        """
        result = await self._circuit_breakers.check_all()
        triggered = result.get("triggered", False)
        severity = result.get("severity")
        cb_name = result.get("name")

        if triggered:
            # 重置恢复计数器
            self._recovery_confirmed_count = 0

            if not self._is_paused:
                self._is_paused = True
                self._pause_reason = f"Circuit breaker: {cb_name} ({severity})"
                self._pause_time = datetime.now()
                self._journal_pause_event("pause", self._pause_reason,
                                          extra={"site": "circuit_breaker",
                                                 "breaker": cb_name, "severity": severity})
                logger.error(f"Trading paused: {self._pause_reason}")

                # P1-⑥：熔断统一 —— 同步通知策略协调层阻断策略
                # P1-① 修复：原缺 await，协程从未执行（假接线），熔断事件实际从未到达 linker
                await self._notify_breaker_linker(severity, cb_name)

                if severity == "major":
                    # major级别：减仓30%防止损失扩大
                    logger.warning(f"MAJOR circuit breaker ({cb_name}), reducing all positions by 30%")
                    await self._reduce_all_positions(0.30, reason=f"major_circuit_breaker_{cb_name}")
                elif severity == "extreme":
                    # extreme级别：强制全平+持续暂停（需手动reset）
                    logger.critical(f"EXTREME circuit breaker ({cb_name}), force liquidating ALL positions")
                    await self._force_liquidation()
                    self._pause_reason = f"EXTREME Circuit breaker: {cb_name} (manual reset required)"
                    self._journal_pause_event("escalate", self._pause_reason,
                                              extra={"site": "circuit_breaker_extreme",
                                                     "breaker": cb_name})
        else:
            # 仅minor/major级别的熔断暂停可自动恢复；extreme需手动reset
            # 干预信号（告警闭环）导致的暂停不在此自动恢复，需人工 global_resume / reset_pause
            # 亏损限额（日/小时/周）属资金级硬约束：禁止 60s 自动复活，必须人工 reset_pause
            # 或进入下一统计周期（否则会出现「触发→60s 复活→再触发」循环，熔断形同虚设）
            # r137（E2）：风险类（回撤/日/时/周/连亏/紧急）与引擎自锁暂停一律不归本闸门管——
            # 谓词判据取代旧的三个理由前缀（fail-closed 方向只许收紧，不许新增复活面）。
            if (self._is_paused and self._pause_reason
                    and "EXTREME" not in self._pause_reason
                    and not str(self._pause_reason).startswith(("[干预·",))
                    and not is_equity_self_lock(self._pause_reason)
                    and risk_pause_subcode(self._pause_reason) is None):
                pause_time = self._pause_time or datetime.now()
                pause_duration = (datetime.now() - pause_time).total_seconds()
                # minor: 60秒恢复，major: 300秒恢复
                is_major = "major" in (self._pause_reason or "")
                recover_threshold = 300 if is_major else 60

                if pause_duration > recover_threshold:
                    # 恢复确认：连续3次（约15秒）未触发才恢复，避免震荡市反复熔断
                    self._recovery_confirmed_count = getattr(self, '_recovery_confirmed_count', 0) + 1
                    required_confirmations = 3 if is_major else 2
                    if self._recovery_confirmed_count >= required_confirmations:
                        released_reason = self._pause_reason
                        self._is_paused = False
                        self._pause_reason = None
                        self._last_resume_time = datetime.now()
                        self._recovery_confirmed_count = 0
                        # r137（E2）：CB 自动恢复只允许出现在自己的暂停上（上面谓词已挡风险类）
                        self._journal_pause_event("resume", released_reason,
                                                  extra={"release": "circuit_breaker_auto",
                                                         "pause_duration_s": round(pause_duration, 1)})
                        logger.info(f"Circuit breaker cleared after {pause_duration:.0f}s "
                                   f"({required_confirmations} confirmations), resuming trading")
                        # P1-⑥：熔断恢复 —— 同步解除策略协调层阻断
                        await self._notify_breaker_linker_recovery()
                    else:
                        logger.debug(f"Circuit breaker recovery pending: "
                                    f"{self._recovery_confirmed_count}/{required_confirmations} confirmations")

    async def _notify_breaker_linker(self, severity: str, cb_name: str) -> None:
        """P1-⑥：将风控熔断事件同步到策略协调层 CircuitBreakerLinker。

        severity → level 映射：
        - minor  → 1（仅暂停，记录日志）
        - major  → 3（全局阻断，配合减仓30%）
        - extreme → 4（全局阻断 + 阻断所有策略，配合强制全平）
        """
        if self._breaker_linker is None:
            return
        level = {"minor": 1, "major": 3, "extreme": 4}.get(severity, 1)
        try:
            await self._breaker_linker.on_circuit_breaker(
                level, f"{cb_name} ({severity})"
            )
        except Exception as e:
            logger.error(f"Failed to notify CircuitBreakerLinker: {e}")

    async def _notify_breaker_linker_recovery(self) -> None:
        """P1-⑥：熔断恢复时同步解除策略协调层阻断。"""
        if self._breaker_linker is None:
            return
        try:
            await self._breaker_linker.reset()
        except Exception as e:
            logger.error(f"Failed to reset CircuitBreakerLinker: {e}")

    def can_trade(self) -> bool:
        return self._equity_initialized and self._effective_peak > 0 and not self._is_paused

    def validate_signal(self, signal: Signal) -> bool:
        if not self.can_trade():
            logger.warning(f"Trading paused: {self._pause_reason}")
            return False

        return True

    def pause_trading(self, reason: str):
        """Public API for external modules (e.g. BlackSwan) to pause trading."""
        if not self._is_paused:
            self._is_paused = True
            self._pause_reason = reason
            self._pause_time = datetime.now()
            self._journal_pause_event("pause", reason, extra={"site": "pause_trading"})
            logger.warning(f"Trading paused via pause_trading(): {reason}")

    def reset(self):
        released_reason = self._pause_reason if self._is_paused else None
        self._is_paused = False
        self._pause_reason = None
        self._consecutive_losses = 0
        self._weekly_pnl = 0.0
        if released_reason:
            # r137（E2）：reset 也是恢复事件（否则账本里会出现「只暂停、无恢复」的黑洞）
            self._journal_pause_event("resume", released_reason, extra={"release": "reset"})


class CircuitBreakers:
    def __init__(self, config: Dict[str, Any], okx_client, account_manager=None):
        self.config = config
        self.okx_client = okx_client
        self._account_manager = account_manager  # P1-⑤：单一权益基准源
        self._btc_threshold = config["risk"]["circuit_breakers"]["btc_movement_threshold"]
        self._btc_window = config["risk"]["circuit_breakers"]["btc_movement_window"]
        self._liquidation_threshold = config["risk"]["circuit_breakers"]["liquidation_volume_threshold"]
        self._liquidation_window = config["risk"]["circuit_breakers"]["liquidation_window"]
        self._api_timeout = config["risk"]["circuit_breakers"]["api_timeout"]
        self._network_timeout = config["risk"]["circuit_breakers"]["network_timeout"]

        self._rapid_drawdown_threshold = config["risk"]["circuit_breakers"].get("rapid_drawdown_threshold", 0.05)
        self._rapid_drawdown_window = config["risk"]["circuit_breakers"].get("rapid_drawdown_window", 3600)
        self._drawdown_acceleration_threshold = config["risk"]["circuit_breakers"].get("drawdown_acceleration_threshold", 0.02)

        # 多时间窗口快速回撤检测（秒: 阈值倍率）
        # 5分钟窗口更敏感（1.5x阈值），15分钟（1.2x），1小时（1.0x），4小时（0.8x）
        self._drawdown_windows = [
            (300, 1.5, "5min"),
            (900, 1.2, "15min"),
            (3600, 1.0, "1hour"),
            (14400, 0.8, "4hour"),
        ]

        # 波动率动态阈值：高波动时放宽阈值，低波动时收紧阈值
        self._volatility_adjust_enabled = config["risk"]["circuit_breakers"].get("volatility_adjust_enabled", True)
        self._volatility_lookback = 3600  # 1小时波动率回看
        self._volatility_high = 0.03  # 高波动率阈值（3%）
        self._volatility_low = 0.01  # 低波动率阈值（1%）

        # V形反弹检测：快速反弹后取消前一次熔断触发
        self._v_shape_recovery_enabled = True
        self._v_shape_recovery_pct = 0.015  # 反弹1.5%以上视为V形
        self._last_drawdown_level = 0.0  # 上次检测到的最大回撤
        self._last_drawdown_time = None

        # 熔断冷却期：触发后一段时间内不重复触发同级别
        self._cooldown_periods = {
            "minor": 600,   # minor冷却10分钟
            "major": 1800,  # major冷却30分钟
            "extreme": 3600,  # extreme冷却1小时
        }
        self._last_trigger_history: Dict[str, datetime] = {}  # 各级别上次触发时间

        self._btc_prices: List[float] = []
        self._btc_timestamps: List[datetime] = []
        self._liquidation_counts: List[int] = []
        self._liquidation_timestamps: List[datetime] = []
        self._equity_history: List[Dict[str, Any]] = []
        # #497：权益调整量（= 框架外未实现 + 本 boot 框架外已实现），由 GlobalRisk 每轮下发；
        # 断路器与亏损判据看同一口径，跟单摆动不再改写回撤历史。
        self._equity_adjustment = 0.0
        # r191：外部仓盈亏（未实现/已实现）漂移使 adjustment 实质变化时重锚回撤历史窗口，
        # 防旧口径残留高点（如外部手动仓浮盈虚高 504.44）每 10 分钟 minor 冷却到期反复暂停。
        self._equity_reanchor_epsilon = float(
            config["risk"]["circuit_breakers"].get("equity_adjustment_reanchor_epsilon", 0.05))
        self._equity_reanchor_count = 0
        self._last_api_check = datetime.now()
        self._last_network_check = datetime.now()
        self._last_equity_check = datetime.now()
        # 熔断器预热期：启动后前5分钟不触发快速回撤熔断（避免启动初期数据不足导致误触发）
        self._circuit_breaker_warmup_seconds = config["risk"]["circuit_breakers"].get("warmup_seconds", 300)
        self._start_time = datetime.now()

    def set_account_manager(self, account_manager):
        """注入 AccountManager 作为单一权益基准源（P1-⑤）。"""
        self._account_manager = account_manager

    def set_equity_adjustment(self, adjustment: float) -> None:
        """#497：从权益基准里扣除的框架外部分（非引擎的浮盈亏 + 已实现盈亏）。

        r191：adjustment 实质漂移（>= epsilon）意味着外部手动仓已实现/未实现盈亏发生变化，
        旧 `_equity_history`（按旧调整量口径记录的权益）不可比：清空回撤窗口并重置回撤水平，
        从新口径重新锚定；微小漂移（< epsilon）保持窗口连续性。
        """
        new_adjustment = float(adjustment or 0.0)
        old_adjustment = float(getattr(self, "_equity_adjustment", 0.0) or 0.0)
        self._equity_adjustment = new_adjustment
        epsilon = float(getattr(self, "_equity_reanchor_epsilon", 0.05) or 0.0)
        history = getattr(self, "_equity_history", None)
        if epsilon > 0 and history and abs(new_adjustment - old_adjustment) >= epsilon:
            history.clear()
            self._last_drawdown_level = 0.0
            self._last_drawdown_time = None
            self._equity_reanchor_count = int(getattr(self, "_equity_reanchor_count", 0)) + 1
            logger.info(
                f"CircuitBreakers equity history re-anchored: adjustment "
                f"{old_adjustment:.4f} -> {new_adjustment:.4f} (eps={epsilon:.4f})"
            )

    def _current_equity_source(self) -> float:
        """单一权益基准源（P1-⑤）：优先 AccountManager 当前权益，回退 okx_client。

        #497：返回值 = 原始权益 − 框架外调整量（下限 0），与亏损判据同一口径。
        """
        raw = 0.0
        if self._account_manager is not None:
            eq = self._account_manager.get_total_equity()
            if eq and eq > 0:
                raw = float(eq)
        if raw <= 0:
            account_info = self.okx_client.get_account_info() if self.okx_client else None
            if account_info:
                account = self.okx_client._parse_account_info(account_info)
                if account and account.total_equity > 0:
                    raw = account.total_equity
        if raw <= 0:
            return 0.0
        return max(0.0, raw - self._equity_adjustment)

    async def check_all(self) -> Dict[str, Any]:
        """返回触发详情，包含 severity 级别：minor/major/extreme
        - minor: 仅暂停交易（如加速回撤）
        - major: 暂停+减仓30%（如急速回撤5%+、BTC大幅波动8%+、强平潮）
        - extreme: 暂停+强制全平（如急速回撤10%+、BTC剧烈波动15%+）
        """
        # 真正的风险事件检查；网络/API 检查因代理不稳定容易误触发，已禁用
        checks = [
            ("rapid_drawdown", await self._check_rapid_drawdown()),
            ("drawdown_acceleration", await self._check_drawdown_acceleration()),
            ("btc_movement", await self._check_btc_movement()),
            ("liquidation_volume", await self._check_liquidation_volume()),
        ]

        worst_severity = None
        worst_name = None
        severity_rank = {"minor": 1, "major": 2, "extreme": 3}

        for name, result in checks:
            # result 可能是 bool（旧格式）或 dict（新格式含severity）
            if isinstance(result, dict) and result.get("triggered"):
                sev = result.get("severity", "major")
                logger.error(f"Circuit breaker triggered: {name} (severity={sev}, detail={result.get('detail', '')})")
                if worst_severity is None or severity_rank.get(sev, 2) > severity_rank.get(worst_severity, 2):
                    worst_severity = sev
                    worst_name = name
            elif isinstance(result, bool) and result:
                logger.error(f"Circuit breaker triggered: {name}")
                if worst_severity is None:
                    worst_severity = "major"
                    worst_name = name

        if worst_severity:
            return {"triggered": True, "severity": worst_severity, "name": worst_name}
        return {"triggered": False, "severity": None, "name": None}

    async def _check_rapid_drawdown(self) -> Dict[str, Any]:
        try:
            now = datetime.now()
            # 预热期检查：启动后前warmup_seconds秒不触发
            uptime = (now - self._start_time).total_seconds()
            if uptime < self._circuit_breaker_warmup_seconds:
                return {"triggered": False, "detail": "warmup_period"}

            current_equity = await asyncio.to_thread(self._current_equity_source)
            if current_equity <= 0:
                return {"triggered": False}

            self._equity_history.append({
                "equity": current_equity,
                "timestamp": now
            })

            # 保留最长窗口的数据（4小时）
            max_window = 14400
            cutoff = now - timedelta(seconds=max_window)
            while self._equity_history and self._equity_history[0]["timestamp"] < cutoff:
                self._equity_history.pop(0)

            # 至少需要10个数据点才开始检测（约50秒）
            if len(self._equity_history) < 10:
                return {"triggered": False}

            # 计算波动率（用于动态阈值调整）
            volatility = self._calculate_equity_volatility()
            vol_multiplier = 1.0
            if self._volatility_adjust_enabled and volatility > 0:
                if volatility >= self._volatility_high:
                    vol_multiplier = 1.5  # 高波动时放宽50%
                elif volatility >= self._volatility_low:
                    vol_multiplier = 1.0 + (volatility - self._volatility_low) / (self._volatility_high - self._volatility_low) * 0.5
                else:
                    vol_multiplier = 0.7  # 低波动时收紧30%

            # V形反弹检测：如果之前检测到较大回撤，现在快速反弹回来，更新状态
            if self._v_shape_recovery_enabled and self._last_drawdown_level > 0.01:
                recent_equities = [e["equity"] for e in self._equity_history[-5:]]
                if recent_equities:
                    recent_min = min(recent_equities)
                    recovery = (current_equity - recent_min) / recent_min if recent_min > 0 else 0
                    if recovery >= self._v_shape_recovery_pct:
                        logger.info(f"V-shape recovery detected: {recovery:.2%} rebound from trough, "
                                   f"previous drawdown={self._last_drawdown_level:.2%}")
                        self._last_drawdown_level = 0.0
                        self._last_drawdown_time = None

            # 多时间窗口检测：取最严重的结果
            worst_severity = None
            worst_detail = ""

            for window_sec, threshold_mult, window_name in self._drawdown_windows:
                # 该窗口内的数据
                window_cutoff = now - timedelta(seconds=window_sec)
                window_data = [e for e in self._equity_history if e["timestamp"] >= window_cutoff]
                if len(window_data) < 3:
                    continue

                window_peak = max(e["equity"] for e in window_data)
                window_drawdown = (window_peak - current_equity) / window_peak if window_peak > 0 else 0

                # 应用波动率乘数和窗口倍率
                adjusted_threshold = self._rapid_drawdown_threshold * threshold_mult * vol_multiplier

                # 分级触发
                severity = None
                if window_drawdown >= adjusted_threshold * 2:
                    severity = "extreme"
                elif window_drawdown >= adjusted_threshold * 1.5:
                    severity = "major"
                elif window_drawdown >= adjusted_threshold:
                    severity = "minor"

                if severity:
                    # 检查冷却期
                    if self._is_in_cooldown(severity, now):
                        logger.debug(f"Rapid drawdown {window_drawdown:.2%} in {window_name}, "
                                    f"but {severity} in cooldown, skipping")
                        continue

                    severity_rank = {"minor": 1, "major": 2, "extreme": 3}
                    if worst_severity is None or severity_rank[severity] > severity_rank.get(worst_severity, 0):
                        worst_severity = severity
                        worst_detail = f"drawdown={window_drawdown:.2%} window={window_name} vol_mult={vol_multiplier:.2f}"

                    # 记录最大回撤用于V形反弹检测
                    if window_drawdown > self._last_drawdown_level:
                        self._last_drawdown_level = window_drawdown
                        self._last_drawdown_time = now

            if worst_severity:
                self._last_trigger_history[worst_severity] = now
                log_method = logger.critical if worst_severity == "extreme" else logger.error if worst_severity == "major" else logger.warning
                log_method(f"{worst_severity.upper()} rapid drawdown: {worst_detail}")
                return {"triggered": True, "severity": worst_severity, "detail": worst_detail}

            return {"triggered": False}
        except Exception as e:
            logger.error(f"Failed to check rapid drawdown: {e}")
            return {"triggered": False}

    def _calculate_equity_volatility(self) -> float:
        """计算权益波动率（基于1小时内的收益率标准差）"""
        try:
            if len(self._equity_history) < 10:
                return 0.0
            now = datetime.now()
            vol_cutoff = now - timedelta(seconds=self._volatility_lookback)
            vol_data = [e for e in self._equity_history if e["timestamp"] >= vol_cutoff]
            if len(vol_data) < 5:
                return 0.0

            # 计算相邻收益率
            returns = []
            for i in range(1, len(vol_data)):
                prev = vol_data[i-1]["equity"]
                curr = vol_data[i]["equity"]
                if prev > 0:
                    returns.append(abs(curr - prev) / prev)

            if not returns:
                return 0.0

            avg_return = sum(returns) / len(returns)
            variance = sum((r - avg_return) ** 2 for r in returns) / len(returns)
            return variance ** 0.5
        except Exception:
            return 0.0

    def _is_in_cooldown(self, severity: str, now: datetime) -> bool:
        """检查是否处于冷却期"""
        if severity not in self._last_trigger_history:
            return False
        last_time = self._last_trigger_history[severity]
        cooldown = self._cooldown_periods.get(severity, 300)
        return (now - last_time).total_seconds() < cooldown

    def get_drawdown_status(self) -> Dict[str, Any]:
        """获取当前回撤状态（供外部查询和dashboard显示）"""
        now = datetime.now()
        if not self._equity_history:
            return {"has_data": False}

        current_equity = self._equity_history[-1]["equity"]

        # 各时间窗口回撤
        window_dd = {}
        for window_sec, _, window_name in self._drawdown_windows:
            cutoff = now - timedelta(seconds=window_sec)
            window_data = [e for e in self._equity_history if e["timestamp"] >= cutoff]
            if len(window_data) >= 2:
                peak = max(e["equity"] for e in window_data)
                dd = (peak - current_equity) / peak if peak > 0 else 0
                window_dd[window_name] = round(dd * 100, 2)

        # 波动率
        volatility = self._calculate_equity_volatility()

        # 冷却期状态
        cooldown_status = {}
        for sev in ["minor", "major", "extreme"]:
            if sev in self._last_trigger_history:
                elapsed = (now - self._last_trigger_history[sev]).total_seconds()
                total = self._cooldown_periods.get(sev, 300)
                cooldown_status[sev] = {
                    "active": elapsed < total,
                    "remaining_seconds": max(0, int(total - elapsed))
                }
            else:
                cooldown_status[sev] = {"active": False, "remaining_seconds": 0}

        return {
            "has_data": True,
            "current_equity": current_equity,
            "data_points": len(self._equity_history),
            "window_drawdowns_pct": window_dd,
            "volatility": round(volatility * 100, 3),
            "last_drawdown_level_pct": round(self._last_drawdown_level * 100, 2),
            "cooldown": cooldown_status,
            "warmup_remaining": max(0, int(self._circuit_breaker_warmup_seconds - (now - self._start_time).total_seconds()))
        }

    async def _check_drawdown_acceleration(self) -> Dict[str, Any]:
        try:
            if len(self._equity_history) < 12:
                return {"triggered": False}

            # 多时间尺度加速检测
            # 短期：最近3个点 vs 前3个点（15秒级）
            # 中期：最近6个点 vs 前6个点（30秒级）
            accelerations = []

            for short_n, med_n, label in [(3, 6, "short"), (6, 12, "medium")]:
                if len(self._equity_history) < med_n * 2:
                    continue
                recent = self._equity_history[-short_n:]
                previous = self._equity_history[-med_n - short_n:-med_n]

                if not recent or not previous:
                    continue

                recent_avg = sum(e["equity"] for e in recent) / len(recent)
                previous_avg = sum(e["equity"] for e in previous) / len(previous)

                if previous_avg > 0:
                    accel = (previous_avg - recent_avg) / previous_avg
                    accelerations.append((label, accel))

            if not accelerations:
                return {"triggered": False}

            # 取最严重的加速
            max_accel = max(a for _, a in accelerations)

            if max_accel >= self._drawdown_acceleration_threshold * 2:
                severity = "major"
            elif max_accel >= self._drawdown_acceleration_threshold:
                severity = "minor"
            else:
                return {"triggered": False}

            detail = f"acceleration={max_accel:.2%} levels={', '.join(f'{l}={a:.2%}' for l, a in accelerations)}"
            logger.warning(f"Drawdown acceleration detected ({severity}): {detail}")
            return {"triggered": True, "severity": severity, "detail": detail}
        except Exception as e:
            logger.error(f"Failed to check drawdown acceleration: {e}")
            return {"triggered": False}

    async def _check_btc_movement(self) -> Dict[str, Any]:
        try:
            # 用线程池包裹同步调用，避免阻塞事件循环；复用 okx_client 的代理
            # 直连降级逻辑，避免裸 requests.get 走系统代理（trust_env）导致 ProxyError
            ticker = await asyncio.wait_for(
                asyncio.to_thread(self.okx_client.get_ticker, "BTC-USDT"),
                timeout=self._api_timeout
            )
            if not ticker or "last" not in ticker:
                return {"triggered": False}

            price = float(ticker["last"])
            now = datetime.now()

            self._btc_prices.append(price)
            self._btc_timestamps.append(now)

            cutoff = now - timedelta(seconds=self._btc_window)
            while self._btc_timestamps and self._btc_timestamps[0] < cutoff:
                self._btc_prices.pop(0)
                self._btc_timestamps.pop(0)

            if len(self._btc_prices) < 2:
                return {"triggered": False}

            max_price = max(self._btc_prices)
            min_price = min(self._btc_prices)
            movement = abs(max_price - min_price) / self._btc_prices[0]

            # 分级：≥2倍阈值=extreme(全平)，≥1.5倍=major(减仓30%)，≥阈值=minor(暂停)
            if movement >= self._btc_threshold * 2:
                logger.critical(f"EXTREME BTC movement: {movement:.2%} in {self._btc_window}s")
                return {"triggered": True, "severity": "extreme",
                        "detail": f"btc_movement={movement:.2%}"}
            if movement >= self._btc_threshold * 1.5:
                logger.error(f"MAJOR BTC movement: {movement:.2%} in {self._btc_window}s")
                return {"triggered": True, "severity": "major",
                        "detail": f"btc_movement={movement:.2%}"}
            if movement >= self._btc_threshold:
                logger.warning(f"MINOR BTC movement: {movement:.2%} in {self._btc_window}s")
                return {"triggered": True, "severity": "minor",
                        "detail": f"btc_movement={movement:.2%}"}
            return {"triggered": False}
        except Exception as e:
            logger.error(f"Failed to check BTC movement: {e}")
            return {"triggered": False}

    async def _check_liquidation_volume(self) -> Dict[str, Any]:
        try:
            # 使用 asyncio.to_thread 避免阻塞事件循环；复用 okx_client 的代理
            # 直连降级逻辑，避免裸 requests.get 走系统代理（trust_env）导致 ProxyError
            # 注意：get_liquidation_orders 首参为 uly（标的指数），非 instId
            liquidation_data = await asyncio.wait_for(
                asyncio.to_thread(
                    self.okx_client.get_liquidation_orders, "BTC-USDT"
                ),
                timeout=self._api_timeout
            )

            if not liquidation_data or liquidation_data.get("code") != "0":
                return {"triggered": False}

            # data 每项为按 instId 聚合的记录，真实爆仓明细在 item["details"]。
            # 逐条明细的 sz 为爆仓张数，累加得到本窗口爆仓总量，而非统计聚合记录条数
            # （旧逻辑 len(data) 恒为 1，导致爆仓量熔断实际永不触发）。
            total_liquidation_size = 0
            for item in liquidation_data.get("data", []) or []:
                if not isinstance(item, dict):
                    continue
                for detail in item.get("details", []) or []:
                    if not isinstance(detail, dict):
                        continue
                    try:
                        total_liquidation_size += float(detail.get("sz", 0) or 0)
                    except (TypeError, ValueError):
                        continue

            now = datetime.now()

            self._liquidation_counts.append(total_liquidation_size)
            self._liquidation_timestamps.append(now)

            cutoff = now - timedelta(seconds=self._liquidation_window)
            while self._liquidation_timestamps and self._liquidation_timestamps[0] < cutoff:
                self._liquidation_counts.pop(0)
                self._liquidation_timestamps.pop(0)

            if not self._liquidation_counts:
                return {"triggered": False}

            avg_liquidations = sum(self._liquidation_counts) / len(self._liquidation_counts)

            # 分级：≥3倍阈值=extreme，≥2倍=major，≥阈值=minor
            if avg_liquidations >= self._liquidation_threshold * 3:
                logger.critical(f"EXTREME liquidation volume: avg={avg_liquidations:.0f}")
                return {"triggered": True, "severity": "extreme",
                        "detail": f"avg_liq={avg_liquidations:.0f}"}
            if avg_liquidations >= self._liquidation_threshold * 2:
                logger.error(f"MAJOR liquidation volume: avg={avg_liquidations:.0f}")
                return {"triggered": True, "severity": "major",
                        "detail": f"avg_liq={avg_liquidations:.0f}"}
            if avg_liquidations >= self._liquidation_threshold:
                logger.warning(f"MINOR liquidation volume: avg={avg_liquidations:.0f}")
                return {"triggered": True, "severity": "minor",
                        "detail": f"avg_liq={avg_liquidations:.0f}"}
            return {"triggered": False}
        except Exception as e:
            logger.error(f"Failed to check liquidation volume: {e}")
            return {"triggered": False}
