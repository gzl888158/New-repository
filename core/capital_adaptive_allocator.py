"""
资金自适应自动分配引擎 - Capital Adaptive Allocator
====================================================

针对极小额账户（nano tier，如 <50 USDT）的「专一分配」引擎，把资金做三层收敛：

    总资金 → 单一策略 → 单一标的 → 单一持仓

背景：手动开仓导致爆仓、账户资金所剩无几（如仅 36 USDT）时，若继续沿用
配置里的静态 total_capital（如 667.5）并分散到多策略/多标的，会产生两个致命问题：
  1. 权益失真 → 名义价值/保证金按错误基数计算，单笔即可能超杠杆爆仓；
  2. 资金碎片化 → 36 USDT 被 4 策略 × 5 标的切碎，触发大量 min_notional/保证金摩擦。

本引擎职责（纯决策，不下单）：
  · 接入真实账户权益（来自 AccountManager，替代过时 config total_capital）
  · 检测账户档位（nano < 50 USDT），低于阈值自动进入「专一模式」
  · 专一模式：全资金收敛到 单一策略 + 单一标的 + 单一持仓
  · 非专一模式（资金充足）：回退到 config 的原多策略分配，不影响既有行为

风控强度遵循「跟随现有配置」：不额外收紧杠杆/风险比例，复用 EquityMonitor 的
nano tier 1.5x boost 与 tier 5x 杠杆上限，仅做「专一」结构收敛防碎片化爆仓。
"""

from typing import Dict, Any, List, Optional, Tuple
import json
import os
import time
from datetime import datetime

from loguru import logger

from kernel.focus_starvation import FocusStarvationBreaker
from kernel.focus_candidate_pool import CandidatePool
from kernel.independent_lane import is_independent_lane_strategy
from kernel.strategy_switch_matrix import (
    EMERGENCY_REGIMES,
    EXTENDED_SWITCH_STRATEGIES,
    canonical_regime,
    regime_fit,
)
from kernel.regime_adaptation import trend_phase_strategy_factor
from kernel.regime_performance_feedback import feedback_multiplier_map


DECISION_LOG_SCHEMA = "allocation_decision.v1"
DEFAULT_DECISION_LOG = "data/allocation_decisions.jsonl"


def _f(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (ValueError, TypeError):
        return default


def _base_symbol(symbol: str) -> str:
    """归一化交易对为裸币名：ETH-USDT-SWAP / ETH-USDT / ETH → ETH。"""
    if not symbol:
        return ""
    return symbol.strip().split("-")[0].upper()


_TRANSIENT_REGIME_REJECT_PREFIXES = ("market regime data stale", "gate_error:")


def _is_transient_regime_reject(reason: str) -> bool:
    """瞬时数据/网关失败只说明这一拍不可判断，不构成策略与 regime 结构性不匹配。"""
    text = str(reason or "").strip().lower()
    return any(text.startswith(prefix) for prefix in _TRANSIENT_REGIME_REJECT_PREFIXES)


class CapitalAdaptiveAllocator:
    """资金自适应自动分配引擎（单一标的 + 单一策略 + 单持仓）。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 account_manager=None):
        self.config = config or {}
        cfg = self.config.get("focused_allocation", {}) or {}
        self._enabled = bool(cfg.get("enabled", True))
        self._nano_equity_threshold = _f(cfg.get("nano_equity_threshold"), 50.0)
        self._focus_strategy = (cfg.get("focus_strategy") or "auto").strip().lower()
        self._focus_symbol = (cfg.get("focus_symbol") or "auto").strip().upper()
        self._single_position = bool(cfg.get("single_position", True))
        # r183：聚焦层可选并发上限（0=不启用；与 single_position 取更严者，>1 拒绝码 focus_position_limit）
        self._max_open_positions = max(0, int(_f(cfg.get("max_open_positions"), 0.0)))
        # r140（E3）：allocation_decision 审计日志路径（纯旁路，fail-open；config 可覆盖）
        self._decision_log_path = str(cfg.get("decision_log") or DEFAULT_DECISION_LOG)
        # auto 时的优先级（确定性兜底，避免随机选择）
        self._strategy_priority = [str(s).strip().lower() for s in cfg.get("strategy_priority") or []]
        if not self._strategy_priority:
            self._strategy_priority = ["scalping", "grid", "trend", "arbitrage"]
        self._symbol_priority = [str(s).strip().upper() for s in cfg.get("symbol_priority") or []]
        if not self._symbol_priority:
            self._symbol_priority = ["ETH", "SOL", "XRP", "DOGE", "SUI"]
        self._account_manager = account_manager
        # #12: 黑名单符号提供器（scheduler 注入 IntelligentTradingAgent 的查询方法），
        # AUTO 聚焦时避开在黑币种，防止「唯一聚焦币被封 → 其他币 not_focused → 零开单」
        self._blacklist_provider = None
        self._strategy_allocation_provider = None
        self._strategy_risk_budget_provider = None
        # P1-fix-2026-10-14: 聚焦标的跟随「实际有可开信号」的候选。生产实据：聚焦标的
        # ARB 在强趋势下 grid sell 全被策略层拒（sell grid incompatible），从不进入
        # evaluate_open；而有信号的 XRP/SUI/ETH 反被 symbol_not_focused 全量拦截 → 零开单。
        # unproductive<=0 保持旧行为（已跑偏候选恒为优先序首位）。
        self._focus_switch_unproductive_sec = _f(cfg.get("focus_switch_unproductive_sec"), 0.0)
        self._signal_seen_at: Dict[str, float] = {}   # 裸币名 → 最近一次有效开仓信号(monotonic)
        # r183：策略名 → 最近一次可行动信号（聚焦币/持仓/候选池），非可行动币不刷新防锁死
        self._strategy_signal_seen_at: Dict[str, float] = {}
        self._sticky_symbol: Optional[str] = None
        self._agent_rejections: Dict[Tuple[str, str], Tuple[int, float]] = {}
        self._unproductive_focus_until: Dict[Tuple[str, str], float] = {}
        # 聚焦策略轮换：策略因滑点成本反转结构性无法成交时，焦点不应死锁在它身上。
        # 信号流统计按策略累计 slippage_cost_reversal 拒绝数；相邻采样增量达阈值即
        # 把该策略移出焦点窗口，让 AUTO 聚焦递补到下一个可成交策略（如 scalping→trend）。
        self._slippage_rotate_min = 3
        self._slippage_rotate_window = self._focus_switch_unproductive_sec or 900.0
        self._slippage_reject_seen: Dict[str, int] = {}
        self._unproductive_strategy_until: Dict[str, float] = {}
        # 策略级无信号轮换冷却：避免每次 evaluate_open 都翻转聚焦策略
        # 初值取当前时钟（非 0.0）：冷启动先守住优先级首位一个冷却窗，避免首次调用即因「全员无信号」误轮转
        self._last_strategy_rotation_at: float = time.monotonic()
        self._strategy_rotation_interval = max(60.0, (self._focus_switch_unproductive_sec or 900.0) * 0.1)
        # regime_gate 结构性拒绝轮换：聚焦策略的信号持续被 regime_gate 否决（如趋势
        # 行情下 scalping/grid 的逆势方向全被拦截），即使通过了资本分配门控也无法成交。
        # 统计 by_strategy[layer=regime_gate] 拒绝数，增量达阈值即将该策略移出焦点窗口，
        # 让 AUTO 聚焦递补到与当前 regime 兼容的策略（如 scalping→grid 顺势方向）。
        self._regime_rotate_min = int(cfg.get("focus_regime_rotate_min", 2))
        self._regime_rotate_window = self._focus_switch_unproductive_sec or 900.0
        self._regime_reject_seen: Dict[str, int] = {}
        self._unproductive_regime_strategy_until: Dict[str, float] = {}
        # r216：聚焦策略持续被确定性EV成本门否决，应让位给有可行动信号的下一策略。
        self._ev_gate_rotate_min = int(cfg.get("focus_ev_gate_rotate_min", 3))
        self._ev_gate_rotate_window = self._focus_switch_unproductive_sec or 300.0
        self._ev_gate_reject_seen: Dict[str, int] = {}
        self._unproductive_ev_strategy_until: Dict[str, float] = {}
        # 自适应剔除窗口（2026-10-19）：原为固定 focus_switch_unproductive_sec，结构性与
        # 噪声性拒绝一视同仁。注入 regime provider 后按币种 regime 置信度缩放——高置信
        # regime 下拒绝多为结构性，保持基础窗口让焦点稳定；低置信时缩短窗口，尽快把候选
        # 放回池中（候选全被剔除时 get_focused_symbol() 返回空串 → AUTO 聚焦零开单）。
        self._regime_provider = None
        # r267: 全局 regime provider——用于 AUTO 聚焦策略按统一适配矩阵排序（未注入保持旧优先序）
        self._focus_regime_provider = None
        # r275: regime×策略历史表现反馈 provider（显式注入；未注入保持旧排序）
        self._regime_performance_provider = None
        # r268: 低置信/陈旧 regime 不重排聚焦；regime 变化时使焦点缓存立即失效
        self._focus_regime_min_confidence = _f(cfg.get("focus_regime_min_confidence"), 0.5)
        self._last_focus_regime = ""
        self._last_focus_trend_phase = ""
        # r269: 聚焦 regime 滞回（默认 180s，与 P32 滞后同口径；0=关闭），防高置信 flicker 立即翻转焦点
        self._focus_regime_hysteresis_sec = max(0.0, _f(cfg.get("focus_regime_hysteresis_sec"), 180.0))
        self._focus_regime_proposed = ""
        self._focus_regime_proposed_since = 0.0
        self._unproductive_regime_conf_threshold = _f(cfg.get("focus_unproductive_regime_conf_threshold"), 0.6)
        self._unproductive_low_conf_ratio = _f(cfg.get("focus_unproductive_low_conf_ratio"), 0.4)
        # 缓存：聚焦标的/策略按需懒计算；黑名单有 2h/6h/24h 到期，TTL 后必须重算
        self._focus_cache_ttl = float(cfg.get("focus_cache_ttl_sec", 60.0))
        self._cached_focus: Optional[Tuple[str, str]] = None
        self._cached_focus_at: float = 0.0
        self._focus_breaker = FocusStarvationBreaker(cfg)
        # r177（T2.2）：候选池——symbol 门白名单（默认关；黑名单实时活取，fail-closed）
        self._candidate_pool = CandidatePool.from_config(
            cfg, provider_getter=lambda: self._blacklist_provider)
        logger.info(
            f"CapitalAdaptiveAllocator initialized: enabled={self._enabled}, "
            f"nano_threshold={self._nano_equity_threshold:.0f}, "
            f"focus_strategy={self._focus_strategy}, focus_symbol={self._focus_symbol}, "
            f"single_position={self._single_position}"
        )

    # ─────────────────────────────────────────────────────────────
    # 权益接入（真实权益替代 config total_capital）
    # ─────────────────────────────────────────────────────────────

    def get_equity(self) -> float:
        """返回真实账户权益（USDT），优先 AccountManager，回退 config total_capital。"""
        if self._account_manager is not None:
            try:
                eq = self._account_manager.get_total_equity()
                if eq and eq > 0:
                    return float(eq)
            except Exception:
                pass
        return _f(self.config.get("trading", {}).get("total_capital"), 0.0)

    def get_total_capital(self) -> float:
        return self.get_equity()

    def get_equity_ledger_observation(self) -> Dict[str, Any]:
        """r138（E1）：observe-only——Equity Ledger 对读（不参与任何决策）。
        决策口径仍是 `get_equity()`（AccountManager → config 回退）；ledger 缺失或
        超龄（>30s）时 fresh=False。读切换（W3）另行签字，本方法仅供看板/审计观察。
        """
        decision = self.get_equity()
        try:
            from risk.equity_ledger import ledger_drift_pct, read_ledger
            led = read_ledger()
        except Exception:
            led = None
        if not led:
            return {"fresh": False, "decision_equity": decision,
                    "ledger_equity": None, "drift_pct": None}
        return {"fresh": True, "decision_equity": decision,
                "ledger_equity": led.get("account_equity"),
                "ts": led.get("ts"),
                "drift_pct": ledger_drift_pct(led, decision)}

    # ─────────────────────────────────────────────────────────────
    # 专一模式判定
    # ─────────────────────────────────────────────────────────────

    def is_focused_mode(self) -> bool:
        """低于 nano 阈值进入专一模式。"""
        if not self._enabled:
            return False
        equity = self.get_equity()
        return 0 < equity <= self._nano_equity_threshold

    def _focus_position_limit(self) -> int:
        """聚焦层有效并发上限：0=不限制（与 single_position 取更严者）。"""
        limits = [1] if self._single_position else []
        if self._max_open_positions > 0:
            limits.append(self._max_open_positions)
        return min(limits) if limits else 0

    # ─────────────────────────────────────────────────────────────
    # 聚焦标的 / 策略选择（确定性）
    # ─────────────────────────────────────────────────────────────

    def _enabled_strategies(self):
        strategies = self.config.get("strategies", {}) or {}
        result = []
        for s in self._strategy_priority:
            sec = strategies.get(s) or {}
            if sec.get("enabled", True):
                result.append(s)
        # r267: 配置已启用但未列入 strategy_priority 的新策略（如 oscillation_harvest/donchian_breakout）
        for s in EXTENDED_SWITCH_STRATEGIES:
            if s in result:
                continue
            sec = strategies.get(s) or {}
            flag = sec.get("enabled", False) if isinstance(sec, dict) else False
            if flag is True or str(flag).lower() == "auto":
                result.append(s)
        result = result or list(self._strategy_priority)
        regime = self._focus_regime_name()
        if regime and len(result) > 1:
            phase = getattr(self, "_last_focus_trend_phase", "")
            perf: Dict[str, float] = {}
            perf_provider = getattr(self, "_regime_performance_provider", None)
            if perf_provider is not None:
                try:
                    perf = feedback_multiplier_map(perf_provider() or {}, result, regime)
                except Exception:
                    perf = {}
            indexed = list(enumerate(result))
            indexed.sort(key=lambda pair: (
                -regime_fit(pair[1], regime) * trend_phase_strategy_factor(pair[1], phase, regime)
                * perf.get(pair[1], 1.0),
                pair[0]))
            result = [s for _, s in indexed]
        return result

    def _focus_regime_name(self) -> str:
        """r267: 读取全局 regime 名称；provider 缺失/异常返回空串（保持原优先序，fail-safe）。
        r268: data_stale=True 或置信度低于阈值时不重排；regime 变化时清焦点缓存。
        r269: 聚焦 regime 滞回（默认 180s）：普通 regime 变更需持续窗口才确认并清缓存；
        首次播种/紧急进入与退出立即确认；陈旧/低置信时保持已确认 regime（不清空回默认优先序）。
        """
        provider = self._focus_regime_provider
        if provider is None:
            return ""
        try:
            raw = provider()
        except Exception as e:
            logger.debug(f"Focus regime provider failed: {e}")
            return self._last_focus_regime
        if isinstance(raw, dict):
            self._last_focus_trend_phase = str(raw.get("trend_phase") or "")
            if raw.get("data_stale") is True:
                return self._last_focus_regime
            conf_raw = raw.get("confidence")
            if conf_raw is not None:
                conf = _f(conf_raw, -1.0)
                if conf < 0 or conf < self._focus_regime_min_confidence:
                    return self._last_focus_regime
            raw = raw.get("regime")
        else:
            self._last_focus_trend_phase = ""
        if not raw:
            return self._last_focus_regime
        name = canonical_regime(raw)
        if name in ("", "unknown"):
            return self._last_focus_regime

        confirmed = self._last_focus_regime
        if not confirmed:
            self._last_focus_regime = name
            self._focus_regime_proposed = ""
            self._cached_focus = None
            return name
        if name == confirmed:
            self._focus_regime_proposed = ""
            return name
        if name in EMERGENCY_REGIMES or confirmed in EMERGENCY_REGIMES:
            # 紧急进入/退出立即确认（与 P32 r268 同口径），不等待滞回窗口
            self._last_focus_regime = name
            self._focus_regime_proposed = ""
            self._cached_focus = None
            return name
        hyst = self._focus_regime_hysteresis_sec
        if hyst <= 0:
            self._last_focus_regime = name
            self._focus_regime_proposed = ""
            self._cached_focus = None
            return name
        now = time.monotonic()
        if self._focus_regime_proposed != name:
            self._focus_regime_proposed = name
            self._focus_regime_proposed_since = now
        if now - self._focus_regime_proposed_since < hyst:
            return confirmed
        self._last_focus_regime = name
        self._focus_regime_proposed = ""
        self._cached_focus = None
        return name

    def _configured_symbols(self):
        currencies = self.config.get("currencies", {}) or {}
        symbols = []
        for tier in ("tier1", "tier2", "tier3"):
            symbols.extend(currencies.get(f"{tier}_symbols", []) or [])
        return [str(s).strip().upper() for s in symbols if s]

    def get_focused_strategy(self) -> str:
        explicitly_focused = self._focus_strategy and self._focus_strategy != "auto"
        enabled = [self._focus_strategy] if explicitly_focused else self._enabled_strategies()
        eligible = enabled
        provider = self._strategy_allocation_provider
        if provider is not None:
            try:
                allocations = provider() or {}
            except Exception as e:
                # #369：查不到分配快照 ⇒ 不发钱给焦点（r81 曾改成返回 focus_strategy，
                # 等于「provider 坏了就按配置硬开」，而它改的是钱给谁）。
                logger.error(f"Strategy allocation provider failed; blocking focused entries: {e}")
                return ""
            if allocations:
                if not isinstance(allocations, dict):
                    logger.error("Strategy allocation provider returned an invalid snapshot; blocking focused entries")
                    return ""
                normalized = {
                    str(name).strip().lower(): state
                    for name, state in allocations.items()
                    if isinstance(state, dict)
                }
                known = [strategy for strategy in enabled if strategy in normalized]
                dynamic_eligible = []
                for strategy in known:
                    state = normalized[strategy]
                    probing = bool(state.get("is_probing", False))
                    weight = _f(state.get("target_weight"), 0.0)
                    # 动态冻结（is_frozen）是风控/分配引擎的否决权，始终尊重
                    if state.get("is_frozen") and not (probing and weight > 0):
                        continue
                    # weight ≤ 0 但 is_frozen=False 是 reclaim 循环副作用，
                    # explicitly_focused 策略不因 weight≤0 被 provider 否决
                    if weight <= 0 and not (explicitly_focused and strategy == self._focus_strategy):
                        continue
                    dynamic_eligible.append(strategy)
                if known:
                    eligible = dynamic_eligible
                    if not eligible:
                        if explicitly_focused:
                            logger.warning(
                                f"get_focused_strategy: provider frozen explicitly_focused "
                                f"'{self._focus_strategy}', respecting dynamic freeze"
                            )
                            return ""
                        return ""
        risk_budget_provider = self._strategy_risk_budget_provider
        if risk_budget_provider is not None:
            try:
                risk_status = risk_budget_provider()
            except Exception as e:
                logger.error(f"Strategy risk budget provider failed; blocking focused entries: {e}")
                return ""
            if not isinstance(risk_status, dict):
                logger.error("Strategy risk budget provider returned an invalid snapshot; blocking focused entries")
                return ""
            if risk_status.get("enabled", False):
                if risk_status.get("streak_lock_active"):
                    # streak_lock_active 是风控硬门禁（连续亏损熔断），explicitly_focused 也不跳过
                    return ""
                strategy_status = risk_status.get("strategy_status")
                if not isinstance(strategy_status, dict):
                    logger.error("Strategy risk budget snapshot has no strategy status; blocking focused entries")
                    return ""
                eligible = [
                    strategy for strategy in eligible
                    if isinstance(strategy_status.get(strategy), dict)
                    and _f(strategy_status[strategy].get("budget_ratio"), 0.0) > 0
                    and _f(strategy_status[strategy].get("remaining_usdt"), 0.0) > 0
                    and bool(strategy_status[strategy].get("healthy", False))
                ]
                if not eligible:
                    # #369：预算为 0 / remaining=0 / healthy=False 是风控否决项，
                    # explicitly_focused 不越过它发钱（r81 曾在此回填 focus_strategy）。
                    return ""
        if eligible:
            rotated = self._rotate_slippage_blocked_strategy(eligible)
            rotated = self._rotate_regime_blocked_strategy(rotated)
            rotated = self._rotate_ev_blocked_strategy(rotated)
            return self._rotate_unproductive_strategy(rotated)[0]
        if explicitly_focused:
            return self._focus_strategy
        return "grid" if not risk_budget_provider else ""

    def _rotate_unproductive_strategy(self, eligible: List[str]) -> List[str]:
        """聚焦策略长期无信号 → 轮换到下一个可用策略。
        若候选策略在 ``focus_switch_unproductive_sec`` 内未产生任何聚焦信号，
        将其移到列表末尾，让 AUTO 聚焦递补到下一个可能有信号的策略，
        避免死锁在「趋势策略无信号、网格/剥头皮有信号却被 strategy_not_focused 拦截」
        的零开单状态。全部超时则原样返回（保持优先级）。
        """
        ttl = self._focus_switch_unproductive_sec
        if ttl <= 0 or len(eligible) <= 1:
            return eligible
        now = time.monotonic()
        productive: List[str] = []
        stale: List[str] = []
        for strategy in eligible:
            last = self._strategy_signal_seen_at.get(strategy, 0.0)
            if last > 0 and (now - last) <= ttl:
                productive.append(strategy)
            else:
                stale.append(strategy)
        # 有生产性策略时优先；否则把首个 stale 移到末尾做轮询，
        # 避免启动后所有策略均无信号时焦点死锁在优先级首位。
        if productive:
            return productive + stale
        # 轮询冷却：仅在间隔到期后才翻转，避免每次 evaluate_open 抖动
        if stale and (now - self._last_strategy_rotation_at) >= self._strategy_rotation_interval:
            self._last_strategy_rotation_at = now
            return stale[1:] + stale[:1]
        return eligible

    def _rotate_slippage_blocked_strategy(self, eligible: List[str]) -> List[str]:
        """聚焦策略因滑点成本反转结构性无法成交 → 轮换到下一可用策略。
        按 slippage_cost_reversal 累计拒绝对上一次采样做差分，增量达阈值即移出焦点
        ``_slippage_rotate_window`` 秒（生产实据：scalping 全量被滑点拦截，trend
        有信号却被 strategy_not_focused 挡下 → 零成交）；全部暂不可用则原样返回。
        """
        if not eligible:
            return eligible
        try:
            from kernel.signal_flow_stats import get_signal_flow_stats
            rejections = (get_signal_flow_stats() or {}).get("rejections") or {}
            by_strategy_reason = rejections.get("by_strategy_reason") or {}
        except Exception as e:
            logger.debug(f"Focus rotation stats unavailable, skip: {e}")
            return eligible
        now = time.monotonic()
        remaining: List[str] = []
        for strategy in eligible:
            reasons = by_strategy_reason.get(strategy) or {}
            try:
                count = int(reasons.get("slippage_cost_reversal", 0))
            except (TypeError, ValueError):
                count = 0
            seen = self._slippage_reject_seen.get(strategy)
            self._slippage_reject_seen[strategy] = count
            if seen is not None and count - seen >= self._slippage_rotate_min:
                self._unproductive_strategy_until[strategy] = now + self._slippage_rotate_window
                self._sticky_symbol = None
                logger.info(
                    f"[FOCUS-ROTATE] {strategy} slippage_cost_reversal +{count - seen} "
                    f"→ out of focus for {self._slippage_rotate_window:.0f}s"
                )
            if self._unproductive_strategy_until.get(strategy, 0.0) > now:
                continue
            remaining.append(strategy)
        return remaining or eligible

    def _rotate_regime_blocked_strategy(self, eligible: List[str]) -> List[str]:
        """聚焦策略持续被 regime_gate 否决 → 轮换到与当前 regime 兼容的策略。
        按 by_strategy[layer=regime_gate] 的结构性拒绝累计差分（剔除瞬时数据陈旧/
        网关异常），增量达阈值即移出焦点 ``_regime_rotate_window`` 秒（生产实据：
        trend_bearish 下在焦 scalping 的逆势 long 全被拒，顺势 grid 却被拦截 → 零成交）。
        """
        if not eligible:
            return eligible
        try:
            from kernel.signal_flow_stats import get_signal_flow_stats
            rejections = (get_signal_flow_stats() or {}).get("rejections") or {}
            by_strategy = rejections.get("by_strategy") or {}
            by_strategy_reason = rejections.get("by_strategy_reason") or {}
        except Exception as e:
            logger.debug(f"Regime rotation stats unavailable, skip: {e}")
            return eligible
        now = time.monotonic()
        remaining: List[str] = []
        for strategy in eligible:
            layers = by_strategy.get(strategy) or {}
            reasons = by_strategy_reason.get(strategy) or {}
            try:
                raw_count = int(layers.get("regime_gate", 0))
                transient = sum(
                    int(v or 0) for reason, v in reasons.items()
                    if _is_transient_regime_reject(reason)
                )
                count = max(0, raw_count - transient)  # r243: 仅结构性 regime 拒绝可轮换焦点
            except (TypeError, ValueError):
                count = 0
            baseline = self._regime_reject_seen.get(strategy)
            if baseline is None:
                # 首次采样：建立基线，不轮换
                self._regime_reject_seen[strategy] = count
            elif count - baseline >= self._regime_rotate_min:
                self._unproductive_regime_strategy_until[strategy] = now + self._regime_rotate_window
                self._regime_reject_seen[strategy] = count  # 轮换后重置基线
                self._sticky_symbol = None
                logger.info(
                    f"[FOCUS-ROTATE] {strategy} regime_gate rejections +{count - baseline} "
                    f"→ out of focus for {self._regime_rotate_window:.0f}s"
                )
            if self._unproductive_regime_strategy_until.get(strategy, 0.0) > now:
                continue
            remaining.append(strategy)
        return remaining or eligible

    def _rotate_ev_blocked_strategy(self, eligible: List[str]) -> List[str]:
        """r216：聚焦策略连续被EV成本门否决时让位，避免grid占焦点但零成交锁死trend。"""
        if not eligible:
            return eligible
        try:
            from kernel.signal_flow_stats import get_signal_flow_stats
            rejections = (get_signal_flow_stats() or {}).get("rejections") or {}
            by_strategy_reason = rejections.get("by_strategy_reason") or {}
        except Exception as e:
            logger.debug(f"EV focus rotation stats unavailable, skip: {e}")
            return eligible
        now = time.monotonic()
        remaining: List[str] = []
        for strategy in eligible:
            reasons = by_strategy_reason.get(strategy) or {}
            count = sum(int(v or 0) for reason, v in reasons.items()
                        if "ev_cost_gate" in str(reason))
            baseline = self._ev_gate_reject_seen.get(strategy)
            if baseline is None:
                self._ev_gate_reject_seen[strategy] = count
            if baseline is not None and count - baseline >= self._ev_gate_rotate_min:
                self._unproductive_ev_strategy_until[strategy] = now + self._ev_gate_rotate_window
                self._sticky_symbol = None
                self._ev_gate_reject_seen[strategy] = count
                logger.info(
                    f"[FOCUS-ROTATE] {strategy} ev_cost_gate +{count - baseline} "
                    f"→ out of focus for {self._ev_gate_rotate_window:.0f}s"
                )
            if self._unproductive_ev_strategy_until.get(strategy, 0.0) > now:
                continue
            remaining.append(strategy)
        return remaining or eligible


    def set_blacklist_provider(self, provider) -> None:
        """#12: 注入黑名单提供器 callable[[], Iterable[str]]（返回生效中的合约 symbol）。"""
        self._blacklist_provider = provider

    def set_strategy_allocation_provider(self, provider) -> None:
        """注入动态资金分配快照，避免冻结或零权重策略长期占据专一模式焦点。"""
        self._strategy_allocation_provider = provider
        self._cached_focus = None

    def set_strategy_risk_budget_provider(self, provider) -> None:
        """注入实时风险预算，避免预算为零或已耗尽的策略抢占专一模式焦点。"""
        self._strategy_risk_budget_provider = provider
        self._cached_focus = None

    def set_regime_provider(self, provider) -> None:
        """注入币种 regime 查询（用于剔除窗口的置信度缩放）；未注入保持固定 TTL。"""
        self._regime_provider = provider

    def set_focus_regime_provider(self, provider) -> None:
        """r267: 注入全局 regime 查询（用于 AUTO 聚焦策略按 regime 适配度排序）。"""
        self._focus_regime_provider = provider
        self._last_focus_regime = ""
        self._focus_regime_proposed = ""
        self._focus_regime_proposed_since = 0.0
        self._cached_focus = None

    def set_regime_performance_provider(self, provider) -> None:
        """r275: 注入 regime×策略历史表现 provider（用于 AUTO 聚焦排序闭环）。"""
        self._regime_performance_provider = provider
        self._cached_focus = None

    def _symbol_regime_confidence(self, symbol: str) -> Optional[float]:
        """查询币种 regime 置信度；provider 缺失/异常/无币种级数据时返回 None（fail-safe）。"""
        provider = self._regime_provider
        if provider is None or not symbol:
            return None
        base = _base_symbol(symbol)
        for candidate in (symbol, f"{base}-USDT-SWAP"):
            try:
                data = provider(candidate)
            except Exception as e:
                logger.debug(f"Regime provider failed for {candidate}: {e}")
                return None
            if isinstance(data, dict) and data.get("symbol_specific", True) is not False:
                conf = _f(data.get("confidence"), -1.0)
                return conf if conf >= 0.0 else None
        return None

    def _unproductive_window_sec(self, symbol: str) -> float:
        """自适应剔除窗口：基础 TTL 按 regime 置信度缩放，无数据时原样返回。
        高置信 regime（≥阈值）下的 agent 拒绝多为结构性（策略与行情不匹配），保持
        基础窗口让焦点稳定停在真正有信号的标的；低置信时按 low_conf_ratio 缩短窗口，
        尽快把候选放回池中，避免候选全被剔除导致 AUTO 聚焦零开单。
        """
        ttl = self._focus_switch_unproductive_sec
        conf = self._symbol_regime_confidence(symbol)
        if conf is None or conf >= self._unproductive_regime_conf_threshold:
            return ttl
        return max(1.0, ttl * self._unproductive_low_conf_ratio)

    def record_execution_rejection(self, event) -> None:
        """将连续 agent 拒绝或确定性波动率拦截的标的暂时移出 AUTO 聚焦池。"""
        data = getattr(event, "data", event)
        if not isinstance(data, dict):
            return
        layer = data.get("layer")
        reason_code = data.get("reason_code")
        agent_rejection = layer == "intelligent_agent" and reason_code == "agent_rejected"
        volatility_block = layer == "volatility_24h" and reason_code == "volatility_block"
        if (
            self._focus_symbol != "AUTO"
            or self._focus_switch_unproductive_sec <= 0
            or data.get("is_close")
            or not (agent_rejection or volatility_block)
        ):
            return
        base = _base_symbol(str(data.get("symbol", "")))
        strategy = str(data.get("strategy", "")).strip().lower()
        if not base or not strategy:
            return
        now = time.monotonic()
        key = (strategy, base)
        if agent_rejection:
            count, last_at = self._agent_rejections.get(key, (0, 0.0))
            count = count + 1 if now - last_at <= 300.0 else 1
            self._agent_rejections[key] = (count, now)
            if count < 2:
                return
        self._unproductive_focus_until[key] = now + self._unproductive_window_sec(
            str(data.get("symbol") or f"{base}-USDT-SWAP")
        )
        if self._sticky_symbol and _base_symbol(self._sticky_symbol) == base:
            self._sticky_symbol = None
        self._cached_focus = None

    def _active_blacklist_base(self) -> set:
        """安全读取黑名单并归一为裸币名集合；无 provider/异常时返回空集（不阻塞聚焦）。"""
        provider = self._blacklist_provider
        if provider is None:
            return set()
        try:
            symbols = provider() or set()
        except Exception as e:
            logger.debug(f"Blacklist provider failed, focus fallback unfiltered: {e}")
            return set()
        return {_base_symbol(str(s)) for s in symbols}

    def _held_symbol_bases(self) -> set:
        """返回当前已持仓的裸币名集合（用于死锁防御）。
        从 account_manager.get_symbol_unrealized_pnl() 的键归一推导；无
        account_manager 或异常时返回空集（fail-open，退化为旧拦截行为）。
        """
        if self._account_manager is None:
            return set()
        try:
            pnl_dict = self._account_manager.get_symbol_unrealized_pnl() or {}
        except Exception as e:
            logger.debug(f"held_symbol_bases lookup failed, fallback to empty: {e}")
            return set()
        return {_base_symbol(str(s)) for s in pnl_dict.keys()}

    def get_focused_symbol(self) -> str:
        if self._focus_symbol and self._focus_symbol != "AUTO":
            return self._focus_symbol
        configured = self._configured_symbols()
        if configured:
            # 优先级内的配置币在先，其余配置币作为递补候选（#12 死锁解锁关键）
            candidates = [s for s in self._symbol_priority if s in configured]
            candidates += [s for s in configured if s not in self._symbol_priority]
        else:
            candidates = list(self._symbol_priority)
        if not candidates:
            return "ETH"
        # #12: AUTO 模式跳过当前黑名单币，递补到下一个可交易标的
        blocked = self._active_blacklist_base()
        tradable = [s for s in candidates if _base_symbol(s) not in blocked]
        if not tradable:
            # 候选全部在黑：回退首选（开仓仍会被 FAST-BLOCK 拦截，行为不劣于旧逻辑）
            return candidates[0]
        focused_strategy = self.get_focused_strategy()
        now = time.monotonic()
        unproductive = {
            base
            for (strategy, base), until in self._unproductive_focus_until.items()
            if strategy == focused_strategy and until > now
        }
        eligible = [s for s in tradable if _base_symbol(s) not in unproductive]
        if not eligible:
            return ""
        tradable = eligible
        ttl = self._focus_switch_unproductive_sec
        if ttl <= 0 or len(tradable) == 1:
            return tradable[0]   # 未启用跟随（默认）：恒取优先序首位，保持旧行为
        def _fresh(symbol: str) -> bool:
            seen = self._signal_seen_at.get(_base_symbol(symbol), 0.0)
            return seen > 0 and (now - seen) <= ttl

        # 粘住当前聚焦标的：只要它仍在产出有效信号，就不因优先序/他币信号而频繁切换
        if self._sticky_symbol in tradable and _fresh(self._sticky_symbol):
            return self._sticky_symbol
        fresh = [s for s in tradable if _fresh(s)]
        picked = (max(fresh, key=lambda s: self._signal_seen_at.get(_base_symbol(s), 0.0))
                  if fresh else tradable[0])
        self._sticky_symbol = picked
        return picked

    def get_focus(self) -> Tuple[str, str]:
        """返回 (focused_strategy, focused_symbol)，TTL 内缓存（黑名单到期后可自动恢复）。
        r268: 每次先探测 regime 变化（变化时 _focus_regime_name 会清缓存），不等 TTL 过期。
        """
        now = time.monotonic()
        self._focus_regime_name()
        if self._cached_focus is None or (now - self._cached_focus_at) > self._focus_cache_ttl:
            self._cached_focus = (self.get_focused_strategy(), self.get_focused_symbol())
            self._cached_focus_at = now
        return self._cached_focus

    # ─────────────────────────────────────────────────────────────
    # 分配与门控（下单链路接入点）
    # ─────────────────────────────────────────────────────────────

    def get_strategy_allocation(self, strategy_name: str) -> float:
        """专一模式下：聚焦策略=1.0，其余=0.0；非专一模式回退 config 原分配。"""
        strategy_name = (strategy_name or "").strip().lower()
        if self.is_focused_mode():
            return 1.0 if strategy_name == self.get_focused_strategy() else 0.0
        alloc = self.config.get("trading", {}).get(f"{strategy_name}_allocation", 0.0)
        return max(0.0, min(1.0, _f(alloc, 0.0)))

    def evaluate_open(self, symbol: str, strategy_name: str,
                      open_position_count: int = 0, trace_id: str = "") -> Tuple[bool, str]:
        """专一模式硬门控：判断是否允许开新仓。

        返回 (allowed, reason)。平仓/减仓不受此门控限制（调用方自行分流）。
        非专一模式恒放行，保持既有行为不变。

        r140（E3）：每笔调用（含全部拒绝分支）追加一条 allocation_decision
        审计记录（策略/模式/额度/理由码）；日志为纯旁路 fail-open，
        判定返回值与旧实现逐字节一致。trace_id 用于与死信/拒单事件逐笔互证。
        """
        allowed, reason = self._evaluate_open_core(symbol, strategy_name, open_position_count)
        self._record_allocation_decision(
            symbol, strategy_name, open_position_count, allowed, reason, trace_id)
        return allowed, reason

    def _record_allocation_decision(self, symbol: str, strategy_name: str,
                                    open_position_count: int, allowed: bool,
                                    reason: str, trace_id: str) -> None:
        """r140（E3）：allocation_decision JSONL 落一条（100% 覆盖 evaluate_open）。

        任何 IO/序列化异常一律 fail-open——审计旁路不得影响开仓判定。
        """
        try:
            try:
                focused = self.is_focused_mode()
            except Exception:
                focused = False
            allocation = None
            if focused:
                try:
                    allocation = float(self.get_strategy_allocation(strategy_name))
                except Exception:
                    allocation = None
            record = {
                "schema": DECISION_LOG_SCHEMA,
                "ts": datetime.now().isoformat(timespec="milliseconds"),
                "symbol": symbol,
                "strategy": (strategy_name or "").strip().lower(),
                "allowed": bool(allowed),
                "reason": reason or "allow",
                "mode": "focused" if focused else "off",
                "layer": "focused_allocation" if focused else "off",
                "allocation": allocation,
                "open_position_count": int(open_position_count or 0),
                "trace_id": trace_id or "",
            }
            path = self._decision_log_path or DEFAULT_DECISION_LOG
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.debug(f"allocation_decision log fail-open: {e}")

    def _evaluate_open_core(self, symbol: str, strategy_name: str,
                            open_position_count: int = 0) -> Tuple[bool, str]:
        """evaluate_open 的判定本体（r140 拆分：判定与审计日志分离）。"""
        if not self.is_focused_mode():
            return True, ""

        # r186：独立高杠杆短线通道——自有配额/并发上限由通道与下游闸门约束，不受聚焦层
        # 「单一策略+单一标的+单持仓」门控限制；仅对显式 independent_lane+enabled 的策略生效。
        if is_independent_lane_strategy(self.config, strategy_name):
            return True, "independent_lane"

        base = _base_symbol(symbol)
        strategy_name = (strategy_name or "").strip().lower()

        # 饥饿旁路：聚焦门长期零放行 → 周期性放行，交由下游闸门裁决（避免零开单死锁）。
        # r177.1：候选池开启时，旁路窗口**仅放行池内符号**（池外/黑名单币仍走正常
        # symbol 门拒绝）——影子窗实据（12-14）：ETH/BTC 借旁路穿透至提交层，
        # Phase 2 实盘将成真实委托。池关闭时保持旧行为逐字节一致。
        bypass = self._focus_breaker.try_bypass()
        if bypass and not self._candidate_pool.enabled:
            return True, ""

        focused_strategy = self.get_focused_strategy()
        if not focused_strategy:
            return False, "no_eligible_strategy"
        now = time.monotonic()
        if base and strategy_name == focused_strategy:
            # 仅当前可分配策略的信号可影响币种焦点，避免冻结策略的信号抢占焦点。
            self._signal_seen_at[base] = now
        focused_symbol = self.get_focused_symbol()

        # r177（T2.2）：候选池——非聚焦币在池内且未被实时黑名单拦截时放行 symbol 门
        # （策略焦点 / single_position / 死锁防御 / 下游闸门均不变）。
        pool_pass = bool(base and base != focused_symbol
                         and self._candidate_pool.allows(base))

        # r183：可行动信号（聚焦币/持仓/候选池）即记该策略生产力，AUTO 即时重算焦点；
        # 非可行动币（如 BTC/ETH）不刷新，避免旧策略被伪生产力锁死（FOCUS-ROTATE=0）。
        held_bases = self._held_symbol_bases()
        if base and strategy_name and (base == focused_symbol or base in held_bases or pool_pass):
            self._strategy_signal_seen_at[strategy_name] = now
            if self._focus_strategy == "auto":
                focused_strategy = self.get_focused_strategy()
                if not focused_strategy:
                    return False, "no_eligible_strategy"

        # r177.1：池开启时旁路窗口只兑现池放行（标签 allow_pool 可审计）；
        # 非池币旁路不生效，继续走下方正常门直至被拒。
        limit = self._focus_position_limit()
        if bypass and pool_pass:
            # r183：旁路只豁免策略/标的选择，不得突破聚焦层并发上限（single_position 取严）
            if limit > 0 and open_position_count >= limit:
                return False, ("single_position_limit" if limit == 1 else "focus_position_limit")
            return True, "allow_pool"

        # 死锁防御：该币种已持仓时放行 symbol 检查（允许补仓 / 同币种策略切换），
        # 避免 focused_symbol 漂移后已有仓位被锁死无法操作（如持仓 SOL 但
        # focused_symbol 变为 ARB，SOL 的补仓信号被 symbol_not_focused 拒绝）。
        if base not in held_bases and base and not focused_symbol:
            return False, "no_eligible_symbol"
        if base not in held_bases and base and base != focused_symbol and not pool_pass:
            return False, "symbol_not_focused"
        if strategy_name and focused_strategy and strategy_name != focused_strategy:
            return False, "strategy_not_focused"
        # r183：聚焦层有效并发上限（默认配置仍返回 single_position_limit）
        if limit > 0 and open_position_count >= limit:
            return False, ("single_position_limit" if limit == 1 else "focus_position_limit")

        self._focus_breaker.note_allow()
        return True, ("allow_pool" if pool_pass else "")

    # ─────────────────────────────────────────────────────────────
    # 摘要
    # ─────────────────────────────────────────────────────────────

    def get_summary(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "focused_mode": self.is_focused_mode(),
            "equity": self.get_equity(),
            "nano_equity_threshold": self._nano_equity_threshold,
            "focused_strategy": self.get_focused_strategy(),
            "focused_symbol": self.get_focused_symbol(),
            "single_position": self._single_position,
            "max_open_positions": self._max_open_positions, "effective_position_limit": self._focus_position_limit(),
        }
