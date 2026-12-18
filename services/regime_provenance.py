"""r176（T2.1）：regime 三处判定（main / detector / arbiter）归一的来源标注与解析。

背景（2026-12-14 勘察）：
- `MarketRegimeEngine` 与 `RegimeGate` 各自维护一条 arbiter → detector → main 解析链，
  门控的检测器回退直接消费**未归一**的检测器词表（如 high_volatility），与引擎同刻
  经 `_coerce_detector_regime` 归一后的口径（extreme_volatility）可矛盾；
- 仲裁器各分支输出没有来源字段，REGIME_SWITCH / conflicts.jsonl 事后无法分辨该次
  判定出自 consensus / 加权 / 接管 / 回退。

本模块把解析链与来源标注收口到单一实现（存量门禁文件不得变长，新逻辑落新模块）：
- `regime_source` 取值：arbiter_consensus / arbiter_weighted_main /
  arbiter_weighted_detector / arbiter_detector_reversal / arbiter_main_fallback /
  arbiter_unavailable / detector_direct / main_engine_native / main_engine_symbol /
  main_engine_global / gate_arbiter / gate_detector_raw；
- `regime_components`：{main, detector, detector_mapped}，出矛盾时可逐字段证伪。

纯标注，不改变任何仲裁/门控判据；任何异常均不得外溢到交易主链。
"""
from typing import Any, Dict, Optional

from loguru import logger

from services.regime_freshness import apply_symbol_freshness


def tag(info: Dict[str, Any], source: str) -> Dict[str, Any]:
    """复制并补齐 `regime_source`（已有来源不被覆盖）。"""
    out = dict(info)
    out.setdefault("regime_source", source)
    return out


def _with_provenance(
    resolved: Dict[str, Any],
    source: str,
    main_regime: Optional[str] = None,
    detector_regime: Optional[str] = None,
    detector_mapped: Optional[str] = None,
) -> Dict[str, Any]:
    out = dict(resolved)
    out["regime_source"] = source
    out["regime_components"] = {
        "main": str(main_regime) if main_regime else None,
        "detector": detector_regime,
        "detector_mapped": detector_mapped,
    }
    return out


def annotate_consensus(resolved: Dict[str, Any], main_regime: Optional[str],
                       detector_regime: Optional[str], detector_mapped: Optional[str]) -> Dict[str, Any]:
    return _with_provenance(resolved, "arbiter_consensus",
                            main_regime, detector_regime, detector_mapped)


def annotate_conflict(resolved: Dict[str, Any], main_regime: Optional[str],
                      detector_regime: Optional[str], detector_mapped: Optional[str]) -> Dict[str, Any]:
    """冲突分支来源：反转接管 > 检测器加权胜出 > 主引擎加权保留。"""
    if resolved.get("arbiter_strategy") == "detector_reversal_override":
        source = "arbiter_detector_reversal"
    elif str(resolved.get("regime")) == str(detector_mapped):
        source = "arbiter_weighted_detector"
    else:
        source = "arbiter_weighted_main"
    return _with_provenance(resolved, source,
                            main_regime, detector_regime, detector_mapped)


def annotate_fallback(resolved: Dict[str, Any], main_regime: Optional[str],
                      detector_regime: Optional[str] = None) -> Dict[str, Any]:
    """fail-closed 回退来源；主引擎也不可用时标为 unavailable。"""
    weights = resolved.get("source_weights") or {}
    unavailable = (resolved.get("arbiter_error") == "main_engine unavailable"
                   or weights.get("main") == 0.0)
    source = "arbiter_unavailable" if unavailable else "arbiter_main_fallback"
    return _with_provenance(resolved, source, main_regime, detector_regime, None)


def resolve_fused_regime(engine, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """引擎侧唯一融合链：arbiter → detector（经主引擎词表归一）→ None。"""
    if engine._regime_arbiter is not None:
        try:
            arbiter_result = (engine._regime_arbiter.arbitrate(symbol) if symbol
                              else engine._regime_arbiter.arbitrate())
            if isinstance(arbiter_result, dict) and arbiter_result.get("regime"):
                return tag(arbiter_result, "arbiter")
        except Exception as exc:
            logger.debug(f"RegimeArbiter refused fused regime: {exc}")

    if engine._detector is not None:
        try:
            get_regime = getattr(engine._detector, "get_regime", None)
            if callable(get_regime):
                detector_result = get_regime(symbol) if symbol else get_regime()
                coerced = engine._coerce_detector_regime(detector_result)
                if coerced is not None:
                    return tag(coerced, "detector_direct")
        except Exception as exc:
            logger.debug(f"Detector regime fusion failed: {exc}")

    return None


def resolve_gate_regime(gate, symbol: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """门控唯一解析链：arbiter → 引擎融合 → 检测器原始（降级，带显式来源）。

    引擎内部已把 detector 经主引擎词表归一；此处不得把检测器原始词表直接喂给
    门控判据（历史分歧点），仅在引擎整体不可用时作为带标记的末级回退。
    币种级新鲜度经 apply_symbol_freshness 合入（D1-a 既有语义）。
    """
    enabled = gate._per_symbol_staleness_reject_enabled
    if gate._regime_arbiter is not None:
        try:
            arbiter_result = (gate._regime_arbiter.arbitrate(symbol) if symbol
                              else gate._regime_arbiter.arbitrate())
            if isinstance(arbiter_result, dict) and arbiter_result.get("regime"):
                return apply_symbol_freshness(tag(arbiter_result, "gate_arbiter"),
                                              symbol, gate._regime_engine, enabled)
        except Exception as e:
            logger.debug(f"RegimeGate arbiter lookup failed: {e}")

    if gate._regime_engine is not None:
        try:
            info = gate._regime_engine.get_regime() or {}
            if isinstance(info, dict) and info.get("regime"):
                return apply_symbol_freshness(tag(info, "main_engine"),
                                              symbol, gate._regime_engine, enabled)
        except Exception as e:
            logger.debug(f"RegimeGate get_regime error: {e}")

    if gate._detector is not None:
        try:
            get_regime = getattr(gate._detector, "get_regime", None)
            if callable(get_regime):
                info = get_regime(symbol) if symbol else get_regime()
                if isinstance(info, dict) and info.get("regime"):
                    return apply_symbol_freshness(tag(info, "gate_detector_raw"),
                                                  symbol, gate._regime_engine, enabled)
        except Exception as e:
            logger.debug(f"RegimeGate detector lookup failed: {e}")

    return None


# ── 仲裁分支（r176 从 regime_arbiter 移入；判据逐字不变，仅补来源标注）──────

def _num(value: Any, default: float = 0.0) -> float:
    """与 regime_arbiter._safe_float 逐字同义：NaN/Inf 回退默认值。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):  # NaN/Inf
        return default
    return out


def _clip01(value: float) -> float:
    return max(0.0, min(1.0, value))


def main_reversal_direction(info: Dict[str, Any]) -> Optional[str]:
    """r191：主引擎反转方向由动量符号决定（momentum<0→short，>0→long）。

    主引擎 reversal 判据 = |raw_trend - raw_momentum| > 阈值 且 |raw_trend| < 0.35：
    趋势微弱而动量方向明确，动量方向即反转方向。优先顶层 momentum，回退 factor_scores.momentum。
    """
    if not isinstance(info, dict):
        return None
    mom = _num(info.get("momentum"), 0.0)
    if abs(mom) <= 1e-12:
        fs = info.get("factor_scores")
        if isinstance(fs, dict):
            mom = _num(fs.get("momentum"), 0.0)
    if mom > 0:
        return "long"
    if mom < 0:
        return "short"
    return None


def _apply_main_reversal_fields(resolved: Dict[str, Any], main_out: Dict[str, Any],
                                det_out: Optional[Dict[str, Any]], strategy: str) -> None:
    """r191：主引擎反转被仲裁保留时补 reversal_direction（检测器自带方向优先，不覆盖）。"""
    if strategy == "detector_reversal_override":
        return
    if str(main_out.get("regime") or "").strip().lower() != "reversal":
        return
    if str(resolved.get("regime") or "").strip().lower() != "reversal":
        return
    if resolved.get("reversal_direction"):
        return
    det_dir = ""
    if isinstance(det_out, dict):
        raw = det_out.get("detector_raw") if isinstance(det_out.get("detector_raw"), dict) else {}
        det_dir = str(raw.get("reversal_direction") or det_out.get("reversal_direction") or "").strip().lower()
    if det_dir:
        return
    direction = main_reversal_direction(main_out)
    if direction:
        resolved["reversal_direction"] = direction


def resolve_conflict(arbiter, main_out: Dict, det_out: Dict, det_regime_raw: str,
                     mapped: str, symbol: Optional[str]) -> Dict[str, Any]:
    """冲突消解：reversal 强制接管 / 加权仲裁（判据与 regime_arbiter 改前逐字一致）。"""
    main_conf = _clip01(_num(main_out.get("confidence"), 0.5))
    main_strength = _num(main_out.get("strength"), 0.5)
    det_probs = det_out.get("probabilities", {}) or {}
    det_reversal_prob = _num(det_probs.get("reversal"), 0.0)
    det_conf = _clip01(
        _num(
            det_out.get("confidence"),
            _num(det_probs.get(det_regime_raw),
                 max([_num(v) for v in det_probs.values()] + [0.0])),
        )
    )

    resolved = dict(main_out)  # 复制主引擎输出保持兼容
    strategy = "weighted"
    conflict = True
    detector_wins = False

    # 分支 A：检测器 REVERSAL 概率超阈值 → 强制接管（止损 fail-closed）
    if mapped == "reversal" and det_reversal_prob >= arbiter._reversal_threshold:
        resolved["regime"] = "reversal"
        resolved["normalized_regime"] = "reversal"
        resolved["state"] = "reversal"
        resolved["subtype"] = "reversal"
        strategy = "detector_reversal_override"
        detector_wins = True
    # 分支 B：加权仲裁
    else:
        s_main = main_conf * arbiter._w_main
        s_det = det_conf * arbiter._w_detector
        if s_det > s_main:
            resolved["regime"] = mapped
            resolved["normalized_regime"] = mapped
            resolved["state"] = mapped
            detector_wins = True
        # s_main >= s_det 时保持主引擎 regime 不变

    # 两路置信度均按归一化来源权重融合，避免固定共识加分。
    blended_conf = arbiter._blend_confidence(main_conf, det_conf)
    if strategy == "detector_reversal_override":
        blended_conf = arbiter._blend_confidence(main_conf, det_reversal_prob)
    resolved["confidence"] = blended_conf
    resolved["strength"] = _clip01(
        main_strength * arbiter._w_main + det_conf * arbiter._w_detector
    )

    # 扩展字段
    resolved.update(arbiter._build_extension(
        det_out, det_regime_raw, det_reversal_prob, conflict, strategy,
        main_conf, det_conf, blended_conf, symbol
    ))
    _apply_main_reversal_fields(resolved, main_out, det_out, strategy)

    if strategy == "detector_reversal_override":
        source = "arbiter_detector_reversal"
    elif detector_wins:
        source = "arbiter_weighted_detector"
    else:
        source = "arbiter_weighted_main"
    resolved = _with_provenance(resolved, source, main_out.get("regime"),
                                det_regime_raw, mapped)

    # 记录历史 + 冲突日志
    arbiter._record(resolved, symbol, main_out.get("regime"), det_regime_raw,
                    strategy, main_conf, det_conf, blended_conf, conflict=True)
    return resolved


def resolve_consensus(arbiter, main_out: Dict, det_out: Dict, det_regime_raw: str,
                      mapped: str, symbol: Optional[str]) -> Dict[str, Any]:
    """一致时按两路状态置信度及归一化来源权重融合（判据逐字不变）。"""
    resolved = dict(main_out)
    main_conf = _clip01(_num(main_out.get("confidence"), 0.5))
    det_probs = det_out.get("probabilities", {}) or {}
    det_reversal_prob = _num(det_probs.get("reversal"), 0.0)
    det_conf = _clip01(
        _num(
            det_out.get("confidence"),
            _num(det_probs.get(det_regime_raw),
                 max([_num(v) for v in det_probs.values()] + [0.0])),
        )
    )
    blended_conf = arbiter._blend_confidence(main_conf, det_conf)
    resolved["confidence"] = blended_conf
    resolved = _with_provenance(resolved, "arbiter_consensus", main_out.get("regime"),
                                det_regime_raw, mapped)

    resolved.update(arbiter._build_extension(
        det_out, det_regime_raw, det_reversal_prob, False, "consensus",
        main_conf, det_conf, blended_conf, symbol
    ))
    _apply_main_reversal_fields(resolved, main_out, det_out, "consensus")
    arbiter._record(resolved, symbol, main_out.get("regime"), det_regime_raw,
                    "consensus", main_conf, det_conf, blended_conf, conflict=False)
    return resolved


def resolve_main_fallback(arbiter, main_out: Dict, symbol: Optional[str],
                          det_err: Optional[str],
                          det_regime_raw: Optional[str] = None) -> Dict[str, Any]:
    """fail-closed 回退主引擎（主引擎不可用时由 annotate 标为 unavailable）。"""
    resolved = dict(main_out)
    main_conf = _clip01(_num(main_out.get("confidence"), 0.5))
    resolved.update({
        "detector_regime": None,
        "detector_reversal_prob": 0.0,
        "main_confidence": main_conf,
        "early_warnings": [],
        "arbiter_conflict": False,
        "arbiter_strategy": "main_fallback",
        "source_weights": {"main": 1.0, "detector": 0.0},
        "detector_raw": None,
        "arbiter_error": det_err,
    })
    _apply_main_reversal_fields(resolved, main_out, None, "main_fallback")
    resolved = annotate_fallback(resolved, main_out.get("regime"), det_regime_raw)
    arbiter._record(resolved, symbol, main_out.get("regime"), None,
                   "main_fallback", main_conf,
                   0.0, main_conf, conflict=False)
    return resolved


def minimal_fallback(symbol: Optional[str]) -> Dict[str, Any]:
    """主引擎也失败时的最小兜底（来源 arbiter_unavailable）。"""
    from datetime import datetime as _dt
    return annotate_fallback({
        "regime": "unknown",
        "normalized_regime": "unknown",
        "state": "unknown",
        "subtype": "unknown",
        "strength": 0.0,
        "confidence": 0.0,
        "factor_scores": {},
        "factor_weights": {},
        "last_update": _dt.now().isoformat(),
        "detector_regime": None,
        "detector_reversal_prob": 0.0,
        "main_confidence": 0.0,
        "early_warnings": [],
        "arbiter_conflict": False,
        "arbiter_strategy": "main_fallback",
        "source_weights": {"main": 0.0, "detector": 0.0},
        "detector_raw": None,
        "arbiter_error": "main_engine unavailable",
    }, None)

