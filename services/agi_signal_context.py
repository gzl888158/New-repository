"""AGI 逐信号上下文服务：读取市场缓存，生成/定稿方向证据与成本后 EV。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from decision.signal_decision_context import (
    build_direction_consensus,
    build_signal_decision_context,
    finalize_decision_context,
    validate_decision_context,
)
from execution.cost_model import CostModel
from services.agi_direction_evidence import read_direction_evidence


def _close_signal(signal: Dict[str, Any]) -> bool:
    signal_type = str(signal.get("signal_type") or "").lower()
    direction = str(signal.get("direction") or "").lower()
    return bool(signal.get("reduce_only")) or direction in {"close", "reduce", "reduce_only"} or any(
        key in signal_type for key in ("close", "stop_loss", "take_profit", "reduce", "exit", "liquidation"))


def _direction(value: Any) -> str:
    text = str(value or "").lower()
    return {"buy": "long", "sell": "short"}.get(text, text)


class AgiSignalContextService:
    """生产主链的轻量上下文服务；shadow 默认只记录，enforce 逐策略配置。"""

    def __init__(self, config: Dict[str, Any], regime_engine=None, direction_calibrator=None,
                 copy_position_provider=None):
        self.config = config
        self._cfg = config.get("agi_signal") or {}
        self._regime_engine = regime_engine
        self._direction_calibrator = direction_calibrator
        self._copy_position_provider = copy_position_provider
        self._cost = CostModel.from_config(config)
        self._stats = {"built": 0, "degraded": 0, "enforced_rejections": 0}

    @property
    def enabled(self) -> bool:
        return bool(self._cfg.get("enabled", True))

    def build(self, signal: Dict[str, Any]) -> Dict[str, Any]:
        if not self.enabled:
            return signal
        is_close = _close_signal(signal)
        requested = _direction(signal.get("direction"))
        evidence: Dict[str, Dict[str, Any]] = {}
        regime_info: Dict[str, Any] = {}
        if not is_close and self._regime_engine is not None:
            try:
                evidence = read_direction_evidence(self._regime_engine, signal.get("symbol", "")) or {}
                regime_info = self._regime_engine.get_symbol_regime(signal.get("symbol", "")) or {}
            except Exception as exc:  # 缺证据由共识函数显式拒绝，不伪造方向
                logger.debug(f"AGI direction evidence unavailable: {exc}")
        if is_close:
            consensus = {"direction": requested, "accepted": True, "reasons": [], "evidence": {}}
        else:
            consensus = build_direction_consensus(
                evidence, requested,
                required_timeframes=tuple(self._cfg.get("required_timeframes", ["1H", "4H"])),
                min_direction_score=float(self._cfg.get("min_direction_score", 0.35)),
                min_adx=float(self._cfg.get("min_adx", 25.0)),
                max_evidence_age_seconds=float(self._cfg.get("max_evidence_age_seconds", 900.0)),
            )
        context = build_signal_decision_context(
            signal, consensus, regime=str(regime_info.get("regime") or "unknown"),
            raw_confidence=signal.get("confidence", 0.0),
            rule_version=str(self._cfg.get("rule_version", "rules.v1")),
            ttl_seconds=float(self._cfg.get("context_ttl_seconds", 120.0)),
        )
        flags: List[str] = list(context.get("risk_flags") or [])
        if regime_info.get("data_stale"):
            flags.append("signal_stale")
        if str(regime_info.get("regime") or "") == "extreme_volatility":
            flags.append("extreme_volatility")
        if not is_close and not context.get("direction_accepted"):
            flags.append("path_evidence_insufficient")
        context["risk_flags"] = flags
        if not is_close and self._copy_position_provider is not None:
            try:
                context["copy_position_evidence"] = self._copy_position_provider.evidence_for(
                    signal.get("symbol", ""), requested)
            except Exception as exc:  # 可选 shadow 证据故障不得改变原交易链
                logger.debug(f"AGI copy position evidence unavailable: {exc}")
        signal["decision_context"] = context
        self._stats["built"] += 1
        return signal

    def finalize(self, signal: Dict[str, Any]) -> Dict[str, Any]:
        context = signal.get("decision_context")
        if not isinstance(context, dict) or not self.enabled or _close_signal(signal):
            return signal
        strategy = str(signal.get("strategy_name") or "")
        enforced = self.enforce_for(strategy)
        try:
            calibration = self._calibration(context)
            costs = self._costs(signal)
            signal["decision_context"] = finalize_decision_context(
                context, signal, calibration=calibration, costs=costs)
            errors = validate_decision_context(
                signal["decision_context"], enforce=enforced)
        except Exception as exc:
            logger.warning(f"AGI decision context finalize failed: {exc}")
            errors = ["DECISION_CONTEXT_FINALIZE_FAILED"]
            if enforced:
                signal["decision_context_error"] = "decision_context_invalid:" + ",".join(errors)
        if errors:
            self._stats["degraded"] += 1
            if enforced:
                self._stats["enforced_rejections"] += 1
                signal["decision_context_error"] = "decision_context_invalid:" + ",".join(errors)
            else:
                logger.info(f"AGI shadow decision context degraded: {signal.get('signal_id')} {errors}")
        return signal

    def enforce_for(self, strategy: str) -> bool:
        return (str(self._cfg.get("mode", "shadow")).lower() == "enforce"
                and strategy in set(self._cfg.get("enforce_strategies") or []))

    def get_stats(self) -> Dict[str, int]:
        return dict(self._stats)

    def _calibration(self, context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if self._direction_calibrator is None or not context.get("direction_accepted"):
            return None
        evidence = context.get("timeframe_evidence") or {}
        if not evidence:
            return None
        try:
            direction_score = sum(abs(float(item["direction"])) for item in evidence.values()) / len(evidence)
            adx_score = sum(min(1.0, float(item["adx"]) / 50.0) for item in evidence.values()) / len(evidence)
            score = max(0.0, min(1.0, direction_score * 0.7 + adx_score * 0.3))
            metadata = self._direction_calibrator.calibrate_with_metadata(score)
            metadata["raw_score"] = score
            return metadata
        except (KeyError, TypeError, ValueError) as exc:
            logger.debug(f"Direction calibration skipped: {exc}")
            return None

    def _costs(self, signal: Dict[str, Any]) -> Dict[str, float]:
        try:
            notional = abs(float(signal.get("price") or 0.0) * float(signal.get("quantity") or 0.0))
            hold_hours = max(0.0, float(signal.get("expected_hold_hours") or 8.0))
        except (TypeError, ValueError):
            notional, hold_hours = 0.0, 0.0
        return {
            "fees": notional * self._cost.taker_fee * 2,
            "slippage": notional * self._cost.slippage_pct,
            "funding": notional * abs(self._cost.funding_rate) * hold_hours / self._cost.funding_interval_hours,
            "spread": 0.0,
        }
