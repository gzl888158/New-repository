"""
L0 市场状态总门控（RegimeGate）。

在策略信号进入审计（audit_signal）之前，按当前市场 regime 硬过滤不匹配的开仓信号，
从而在源头丢弃废信号、降低交易频率与磨损型亏损。

门控规则（对应 docs/enterprise_profit_strategy.md Section 5.1）：
- 趋势 regime（trend_bullish / trend_bearish）：仅放行 trend / arbitrage 趋势跟随类；
  均值回归类（grid/scalping/spot_grid/spot_martingale）开仓直接拒绝。
- 震荡 regime（range_bound）：均值回归类直接放行（震荡市即网格/短线本命行情）；
  趋势跟随类开仓拒绝（除非高置信度突破信号，见 range_bound_trend_allow_high_confidence）。
- 高波动/黑天鹅 regime（extreme_volatility / funding_crush / liquidity_crisis）：
  均值回归类开仓拒绝（只平仓）；趋势跟随类放行（仓位下调由既有 regime 仓位调整兜底）。
- 平仓/降仓/止损/止盈信号始终放行——平仓风险由 RiskGate 管理，而非 regime 门控。
- regime 未知（引擎未就绪）：放行，避免启动阶段误杀全部信号。

仓位下调（高波动降 50% 等）由 SignalProcessor._apply_dynamic_sizing 中既有的
MarketRegimeEngine.get_position_adjustment() 负责，本门控只做硬过滤，不做重复调仓。
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Set

from loguru import logger

from utils.helpers import safe_finite, safe_float

from services.regime_provenance import main_reversal_direction, resolve_gate_regime

# regime 字符串值（与 MarketRegime.value 一致）
TREND_REGIMES = {"trend_bullish", "trend_bearish"}
RANGE_REGIMES = {"range_bound"}
BREAKOUT_REGIMES = {"breakout", "breakdown", "reversal"}
HIGH_RISK_REGIMES = {"extreme_volatility", "funding_crush", "liquidity_crisis"}

# 兼容历史口径：部分模块可能仍然使用 trending_up / ranging / high_vol 等别名。
REGIME_ALIASES = {
    "trending_up": "trend_bullish",
    "trend_up": "trend_bullish",
    "trending_down": "trend_bearish",
    "trend_down": "trend_bearish",
    "ranging": "range_bound",
    "range": "range_bound",
    "high_vol": "extreme_volatility",
    "low_vol": "range_bound",
    "breakout": "breakout",
    "breakdown": "breakdown",
    "reversal": "reversal",
}

# 趋势跟随 / 套利类策略：仅在趋势 regime 放行
TREND_FOLLOWING_STRATEGIES = {"trend", "ema_trend", "donchian_breakout", "momentum_rotation", "arbitrage"}
# 均值回归类策略：仅在震荡 regime 且符号在白名单内放行
MEAN_REVERSION_STRATEGIES = {"grid", "scalping", "spot_grid", "spot_martingale", "bollinger_mean_reversion", "oscillation_harvest"}
# r191：主引擎反转被仲裁保留/主引擎直出时的 regime_source（检测器 prob 为 0 时改用主引擎反转置信度）
_MAIN_REVERSAL_SOURCES = {
    "arbiter_weighted_main", "arbiter_consensus", "arbiter_main_fallback",
    "main_engine", "main_engine_native", "main_engine_symbol", "main_engine_global",
}

# 平仓/降仓信号关键词
_CLOSE_KEYWORDS = (
    "close", "take_profit", "stop_loss", "reduce", "exit", "liquidation", "partial",
)


@dataclass
class GateResult:
    allowed: bool
    reason: str
    regime: str = "unknown"
    action: str = "allow"  # allow / reject


@dataclass(frozen=True)
class GateAuthorization:
    """Runtime evidence from the adaptive allocator and directional ML decision."""

    adaptive_allocation: float
    agi_direction: str
    agi_confidence: float
    agi_model_version: str = ""


def _is_close_signal(signal_type: str) -> bool:
    t = (signal_type or "").lower()
    return any(k in t for k in _CLOSE_KEYWORDS)


class RegimeGate:
    """L0 总门控：按市场 regime 过滤不匹配的开仓信号。"""

    def __init__(
        self,
        regime_engine,
        whitelist_provider: Optional[Callable[[], Set[str]]] = None,
        config: Optional[Dict[str, Any]] = None,
        regime_arbiter=None,
        detector=None,
    ):
        self._regime_engine = regime_engine
        self._regime_arbiter = regime_arbiter
        self._detector = detector
        self._whitelist_provider = whitelist_provider
        self._config = config or {}
        # 放开 L0：range_bound 下 trend 跟随类凭高置信度突破信号放行（可配置开关）
        self._range_trend_allow_high_confidence = self._config.get("range_bound_trend_allow_high_confidence", True)
        self._range_trend_confidence_threshold = self._config.get("range_bound_trend_confidence_threshold", 0.60)
        # 趋势行情下均值回归策略（grid/scalping/spot_*）顺趋势方向放行开关：
        # 小账户资金利用率优化——趋势 regime 不再一刀切禁用均值回归，仅拦截逆势方向。
        self._trend_mr_allow_with_trend = self._config.get("trend_regime_mean_reversion_allow_with_trend", True)
        # trend 策略逆势开仓拒绝的币种级趋势强度阈值：仅当 |strength| >= 该阈值时，逆势开仓
        # （bearish 做多 / bullish 做空）才硬拒；弱趋势下不拦截（交给后续置信度/风控裁决）。
        self._trend_counter_direction_strength = safe_float(self._config.get("trend_counter_direction_strength", 0.6), 0.6)
        self._reversal_probability_threshold = safe_float(self._config.get("reversal_probability_threshold", 0.65), 0.65)
        self._reversal_signal_confidence_threshold = safe_float(self._config.get("reversal_signal_confidence_threshold", 0.70), 0.70)
        self._adaptive_agi_confidence_threshold = safe_float(self._config.get("adaptive_agi_override_confidence_threshold", 0.75), 0.75)
        self._adaptive_agi_max_regime_age_seconds = safe_float(self._config.get("adaptive_agi_max_regime_age_seconds", 300.0), 300.0)
        # 阶段3 AGI 穿透开放：显式启用后，主力策略（trend/grid/scalping/spot_*/arbitrage）在
        # trend/range/reversal 三档可凭同一份新鲜 AGI 证据穿透确定性否决；crisis 档不开放（只平不开）。
        self._agi_override_scope_enabled = bool(self._config.get("adaptive_agi_override_strategy_scope_enabled", False))
        # 震荡磨损事前防护：range_bound 下均值回归策略开仓前，校验币种 24h 振幅是否足以覆盖开仓
        # 成本（双边 taker 0.1% + 滑点 + 点差 ≈ 0.18%）；振幅低于安全倍数时窄幅震荡开仓必然被
        # 手续费磨损，源头拒绝，而非等磨损发生后由事后 WTI 统计兜底。
        self._range_bound_vol_check_enabled = self._config.get("range_bound_volatility_check_enabled", True)
        self._range_bound_min_volatility = safe_float(self._config.get("range_bound_min_volatility", 0.005), 0.005)
        # 币种级行情新鲜度门控：门控默认只消费基准币种（BTC）regime 的 data_stale，
        # 目标币种采集失败时其 regime 标签仍是上一次成功采集的陈旧读数，据此放行会产生
        # 下游必然否决的信号（零开单 + 白耗周期）。开启后按币种粒度补齐新鲜度，任一来源
        # 判定陈旧即拒绝开仓。
        self._per_symbol_staleness_reject_enabled = bool(
            self._config.get("per_symbol_staleness_reject_enabled", True)
        )
        # r186：独立高杠杆短线通道（独立成道，不属于趋势/均值回归任一类）在趋势 regime 的
        # 定向放行名单；缺省 [] ⇒ 未知策略在趋势 regime 的既有拒绝口径逐字不变。高风险 regime
        # 仍拒绝（不放行），range/breakout 走未知策略默认放行。
        self._extra_trend_strategies = {
            str(s).strip().lower() for s in (self._config.get("extra_trend_strategies") or [])
            if str(s).strip()
        }

    def _get_whitelist(self) -> Set[str]:
        if self._whitelist_provider is None:
            return set()
        try:
            wl = self._whitelist_provider()
            return set(wl) if wl else set()
        except Exception as e:
            logger.debug(f"RegimeGate whitelist provider error: {e}")
            return set()

    @staticmethod
    def _normalize_regime(value: Optional[str]) -> str:
        if value is None:
            return "unknown"
        raw = str(value).strip().lower()
        if not raw:
            return "unknown"
        return REGIME_ALIASES.get(raw, raw)

    def _resolve_regime_info(self, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """r176/T2.1：唯一解析链（arbiter → 引擎融合 → 检测器降级，带 regime_source）。

        实现见 services/regime_provenance.resolve_gate_regime；币种级新鲜度（D1-a）
        仍在解析期合入。门控不再直接消费未归一的检测器原始词表。
        """
        return resolve_gate_regime(self, symbol)

    def _get_regime(self) -> str:
        info = self._resolve_regime_info()
        if info is None:
            return "unknown"
        regime = (info or {}).get("regime", "unknown")
        return self._normalize_regime(regime)

    def _get_symbol_regime_info(self, symbol: str):
        """返回 (regime, strength)。优先 symbol 级独立 regime，回退全局 regime。"""
        info = self._resolve_regime_info(symbol)
        if isinstance(info, dict) and info.get("regime"):
            regime = self._normalize_regime(info.get("regime", "unknown"))
            return (regime, safe_float(info.get("strength"), 0.0))

        if not self._regime_engine:
            return "unknown", 0.0
        try:
            data = self._regime_engine.get_symbol_regime(symbol)
            if data:
                regime = self._normalize_regime(data.get("regime", "unknown"))
                return (regime, safe_float(data.get("strength"), 0.0))
        except Exception as e:
            logger.debug(f"RegimeGate get_symbol_regime error: {e}")
        try:
            info = self._regime_engine.get_regime() or {}
            regime = self._normalize_regime(info.get("regime", "unknown"))
            return (regime, safe_float(info.get("strength"), 0.0))
        except Exception:
            return "unknown", 0.0

    def _get_symbol_volatility(self, symbol: str) -> Optional[float]:
        """返回币种真实 24h 振幅（(high24-low24)/last），不可靠时返回 None 放行。

        MarketRegimeEngine.get_symbol_regime 的 volatility 字段在 orderbook 数据可用时
        即为真实 24h 振幅（0~0.5 量级）；币种未被监控或缓存缺失时回退为波动率得分
        （-1~1，量纲完全不同）。此处只信任落在真实振幅合理区间的值，避免量纲错配误杀。
        """
        if not self._regime_engine:
            return None
        try:
            data = self._regime_engine.get_symbol_regime(symbol)
            if not data:
                return None
            vol = safe_float(data.get("volatility"), 0.0)
            # 真实 24h 振幅合理上界 0.5（50%），超出或非正视为不可靠数据
            if 0.0 < vol <= 0.5:
                return vol
            return None
        except Exception as e:
            logger.debug(f"RegimeGate get volatility error for {symbol}: {e}")
            return None

    def _adaptive_agi_override_reason(
        self,
        regime_info: Dict[str, Any],
        direction: str,
        expected_direction: str,
        authorization: Optional[GateAuthorization],
    ) -> Optional[str]:
        """Authorize a narrow strategy/regime exception using fresh, independent evidence."""
        if authorization is None or regime_info.get("data_stale") is not False:
            return None

        last_update = regime_info.get("last_update") or regime_info.get("detected_at")
        try:
            updated_at = (
                last_update
                if isinstance(last_update, datetime)
                else datetime.fromisoformat(str(last_update).replace("Z", "+00:00"))
            )
            now = datetime.now(updated_at.tzinfo) if updated_at.tzinfo else datetime.now()
            age_seconds = (now - updated_at).total_seconds()
        except (TypeError, ValueError):
            return None

        if age_seconds < 0 or age_seconds > self._adaptive_agi_max_regime_age_seconds:
            return None

        allocation = safe_finite(authorization.adaptive_allocation, 0.0)
        agi_confidence = safe_finite(authorization.agi_confidence, 0.0)
        if (
            not direction
            or direction != expected_direction
            or authorization.agi_direction != direction
            or agi_confidence < self._adaptive_agi_confidence_threshold
            or allocation <= 0
        ):
            return None

        return (
            "adaptive+AGI override "
            f"(direction={direction}, confidence={agi_confidence:.2f}, "
            f"allocation={allocation:.4f}, "
            f"model={authorization.agi_model_version or 'unknown'})"
        )

    def _agi_scope_pass(self, regime: str, strategy_name: str, regime_info: Dict[str, Any], direction: str, authorization: Optional[GateAuthorization]) -> Optional[GateResult]:
        """阶段3 AGI 穿透：开关开启时，主力策略凭同一份新鲜 AGI 证据穿透本档确定性否决。"""
        if self._agi_override_scope_enabled:
            reason = self._adaptive_agi_override_reason(regime_info, direction, direction, authorization)
            if reason:
                return GateResult(True, f"{regime} regime allows {strategy_name} via {reason}", regime=regime)
        return None

    def _reversal_probability(self, regime_info: Dict[str, Any]) -> float:
        """r191：反转证据强度。检测器反转概率为主；若 resolved reversal 来自主引擎
        （arbiter_weighted_main/consensus/main_fallback 或主引擎直出），取其反转置信度
        main_confidence（缺省 resolved confidence）与检测器概率的较大者——否则主引擎
        symbol=reversal 而 detector_reversal_prob=0.00 时概率门恒拒（ETH/XRP/SUI/ARB 424 次）。
        """
        probabilities = regime_info.get("probabilities", {})
        if not isinstance(probabilities, dict):
            probabilities = {}
        detector_prob = safe_float(
            regime_info.get("detector_reversal_prob", probabilities.get("reversal", 0.0)), 0.0
        )
        source = str(regime_info.get("regime_source") or "").strip().lower()
        if source not in _MAIN_REVERSAL_SOURCES:
            return detector_prob
        main_conf = safe_float(
            regime_info.get("main_confidence", regime_info.get("confidence", 0.0)), 0.0
        )
        return max(detector_prob, main_conf)

    def _evaluate_reversal(self, symbol: str, strategy_name: str, strategy_key: str,
                           direction_key: str, confidence: float, regime_info: Dict[str, Any],
                           authorization: Optional[GateAuthorization]) -> GateResult:
        """r191：reversal 档门控（从 evaluate 抽出；主引擎反转置信度/动量方向 + HLS 放行）。"""
        regime = "reversal"
        reversal_probability = self._reversal_probability(regime_info)
        if (
            reversal_probability < self._reversal_probability_threshold
            or confidence < self._reversal_signal_confidence_threshold
        ):
            return GateResult(
                False,
                "reversal confirmation insufficient "
                f"(probability={reversal_probability:.2f}, confidence={confidence:.2f})",
                regime=regime,
                action="reject",
            )
        detector_raw = regime_info.get("detector_raw", {})
        if not isinstance(detector_raw, dict):
            detector_raw = {}
        reversal_direction = str(
            regime_info.get("reversal_direction")
            or detector_raw.get("reversal_direction")
            or ""
        ).strip().lower()
        if not reversal_direction:
            source = str(regime_info.get("regime_source") or "").strip().lower()
            if source in _MAIN_REVERSAL_SOURCES:
                reversal_direction = main_reversal_direction(regime_info) or ""
        if reversal_direction in ("bullish", "buy"):
            reversal_direction = "long"
        elif reversal_direction in ("bearish", "sell"):
            reversal_direction = "short"
        if not reversal_direction:
            # 反转方向不可判定≠方向性否决：均值回归类按 range_bound 语义放行，
            # 趋势跟随类需方向确认，自适应类需 AGI 确认。
            if strategy_key in MEAN_REVERSION_STRATEGIES:
                return GateResult(True, f"reversal without confirmable direction allows {strategy_name}", regime=regime)
            override_reason = None
            if strategy_key not in TREND_FOLLOWING_STRATEGIES:
                override_reason = self._adaptive_agi_override_reason(
                    regime_info, direction_key, direction_key, authorization,
                )
            if override_reason:
                return GateResult(True, f"reversal regime allows adaptive strategy {strategy_name}: {override_reason}", regime=regime)
            return GateResult(False, "reversal direction unconfirmed; mean-reversion or adaptive+AGI confirmed opens allowed", regime=regime, action="reject")
        if direction_key != reversal_direction:
            scope = self._agi_scope_pass(regime, strategy_name, regime_info, direction_key, authorization)
            if scope:
                return scope
            return GateResult(False, "reversal open requires explicit matching direction confirmation", regime=regime, action="reject")
        allowed_family = (TREND_FOLLOWING_STRATEGIES | MEAN_REVERSION_STRATEGIES
                          | getattr(self, "_extra_trend_strategies", set()))
        if strategy_key in allowed_family:
            return GateResult(
                True,
                f"reversal regime allows direction-confirmed {strategy_name} {direction_key}",
                regime=regime,
            )
        override_reason = self._adaptive_agi_override_reason(
            regime_info, direction_key, reversal_direction, authorization,
        )
        if override_reason:
            return GateResult(
                True,
                f"reversal regime allows adaptive strategy {strategy_name}: {override_reason}",
                regime=regime,
            )
        return GateResult(
            False,
            "reversal requires an approved strategy or adaptive+AGI direction confirmation",
            regime=regime,
            action="reject",
        )

    def evaluate(
        self,
        symbol: str,
        strategy_name: str,
        signal_type: str = "",
        direction: str = "",
        confidence: float = 0.0,
        authorization: Optional[GateAuthorization] = None,
    ) -> GateResult:
        """评估单个开仓信号是否放行。

        修正思路：
        - 统一 normalize regime，兼容旧状态和新状态；
        - 明确处理 breakout / breakdown / reversal；
        - 让 mean-reversion / trend-following 在具体状态下各自使用最对的门控；
        - 避免因为状态口径不统一导致误杀或误放。
        """
        if _is_close_signal(signal_type):
            return GateResult(True, "close signal always allowed", regime=self._get_regime())

        regime_info = self._resolve_regime_info(symbol)
        if isinstance(regime_info, dict) and regime_info.get("data_stale") is True:
            return GateResult(False, "market regime data stale; reject open signal", regime="unknown", action="reject")

        regime = self._normalize_regime((regime_info or {}).get("regime", "unknown"))
        if regime in ("unknown", ""):
            return GateResult(True, "regime unknown, allow by default", regime=regime)

        strategy_key = (strategy_name or "").lower()
        direction_key = (direction or "").lower()

        if regime in TREND_REGIMES:
            if strategy_key in TREND_FOLLOWING_STRATEGIES or strategy_key in getattr(self, "_extra_trend_strategies", ()):
                if strategy_key == "trend" and direction_key in ("long", "short"):
                    sym_regime, sym_strength = self._get_symbol_regime_info(symbol)
                    if sym_strength >= self._trend_counter_direction_strength:
                        if sym_regime == "trend_bearish" and direction_key == "long":
                            return GateResult(
                                False,
                                f"trend_bearish (strength={sym_strength:.2f}) blocks trend long open ({symbol})",
                                regime=sym_regime,
                                action="reject",
                            )
                        if sym_regime == "trend_bullish" and direction_key == "short":
                            return GateResult(
                                False,
                                f"trend_bullish (strength={sym_strength:.2f}) blocks trend short open ({symbol})",
                                regime=sym_regime,
                                action="reject",
                            )
                return GateResult(True, f"trend regime allows {strategy_name}", regime=regime)

            if strategy_key in MEAN_REVERSION_STRATEGIES and self._trend_mr_allow_with_trend:
                if regime == "trend_bullish" and direction_key == "long":
                    return GateResult(True, f"trend_bullish allows mean-reversion {strategy_name} long", regime=regime)
                if regime == "trend_bearish" and direction_key == "short":
                    return GateResult(True, f"trend_bearish allows mean-reversion {strategy_name} short", regime=regime)
                scope = self._agi_scope_pass(regime, strategy_name, regime_info, direction_key, authorization)
                if scope:
                    return scope
                return GateResult(False, f"trend regime blocks counter-trend mean-reversion {strategy_name} {direction}", regime=regime, action="reject")

            if strategy_key not in (TREND_FOLLOWING_STRATEGIES | MEAN_REVERSION_STRATEGIES):
                expected_direction = "long" if regime == "trend_bullish" else "short"
                override_reason = self._adaptive_agi_override_reason(
                    regime_info,
                    direction_key,
                    expected_direction,
                    authorization,
                )
                if override_reason:
                    return GateResult(
                        True,
                        f"{regime} regime allows adaptive strategy {strategy_name}: {override_reason}",
                        regime=regime,
                    )

            return GateResult(False, f"trend regime blocks mean-reversion {strategy_name}", regime=regime, action="reject")

        if regime in BREAKOUT_REGIMES:
            if regime == "reversal":
                return self._evaluate_reversal(
                    symbol, strategy_name, strategy_key, direction_key, confidence,
                    regime_info, authorization,
                )

            if strategy_key in TREND_FOLLOWING_STRATEGIES:
                if regime == "breakout" and direction_key == "long":
                    return GateResult(True, f"breakout regime allows trend {strategy_name} long", regime=regime)
                if regime == "breakdown" and direction_key == "short":
                    return GateResult(True, f"breakdown regime allows trend {strategy_name} short", regime=regime)
            if strategy_key in MEAN_REVERSION_STRATEGIES:
                expected_direction = "long" if regime == "breakout" else "short"
                override_reason = self._adaptive_agi_override_reason(
                    regime_info,
                    direction_key,
                    expected_direction,
                    authorization,
                )
                if override_reason:
                    return GateResult(
                        True,
                        f"{regime} regime allows adaptive strategy {strategy_name}: {override_reason}",
                        regime=regime,
                    )
                return GateResult(False, f"{regime} regime blocks {strategy_name} mean-reversion", regime=regime, action="reject")
            return GateResult(True, f"breakout-like regime {regime} allows {strategy_name}", regime=regime)

        if regime in RANGE_REGIMES:
            if strategy_key in TREND_FOLLOWING_STRATEGIES:
                try: sd = (self._regime_engine.get_symbol_regime(symbol) if self._regime_engine else {}) or {}
                except Exception: sd = {}
                sym_regime, sym_strength = self._normalize_regime(sd.get("regime")), safe_float(sd.get("strength"), 0.0)
                aligned = sym_strength >= self._trend_counter_direction_strength and ((sym_regime == "trend_bearish" and direction_key == "short") or (sym_regime == "trend_bullish" and direction_key == "long"))
                if aligned or (self._range_trend_allow_high_confidence and confidence >= self._range_trend_confidence_threshold):
                    return GateResult(True, f"range regime: {strategy_name} allowed (sym={sym_regime}@{sym_strength:.2f}, conf={confidence:.2f})", regime=regime)
                scope = self._agi_scope_pass(regime, strategy_name, regime_info, direction_key, authorization)
                if scope:
                    return scope
                return GateResult(False, f"range regime blocks {strategy_name} (sym={sym_regime}@{sym_strength:.2f})", regime=regime, action="reject")

            if strategy_key in MEAN_REVERSION_STRATEGIES:
                if self._range_bound_vol_check_enabled:
                    vol = self._get_symbol_volatility(symbol)
                    if vol is not None and vol < self._range_bound_min_volatility:
                        return GateResult(
                            False,
                            f"range regime: {symbol} 24h amplitude {vol:.4f} < {self._range_bound_min_volatility:.4f}, block mean-reversion {strategy_name}",
                            regime=regime,
                            action="reject",
                        )
                return GateResult(True, f"range regime: allow mean-reversion {strategy_name} ({symbol})", regime=regime)

            return GateResult(True, f"range regime: unknown strategy {strategy_name} allowed", regime=regime)

        if regime in HIGH_RISK_REGIMES:
            if strategy_key in TREND_FOLLOWING_STRATEGIES:
                return GateResult(True, f"high-risk regime: {strategy_name} allowed (sizing reduced elsewhere)", regime=regime)
            return GateResult(False, f"high-risk regime {regime} blocks {strategy_name} {direction} ({symbol})", regime=regime, action="reject")

        return GateResult(True, f"regime {regime} not gated", regime=regime)
