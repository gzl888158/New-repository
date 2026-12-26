"""r176（T2.1）：Agent 侧融合 regime 数据装配（从 core/_agent_market.py 抽出）。

抽出动机：regime 来源字段（`regime_source`）需要随融合数据进入 REGIME_SWITCH
审计；存量门禁文件（complexity_freeze 规则 B）不得变长，故新逻辑落新模块，
`AgentMarketMixin._get_fused_regime_data` 仅保留一行委托。

行为与抽出前逐字一致：data_stale 卫生门控、ADX/DI 合成、字段命名均不变；
唯一增量是 `regime_source` 透传（引擎/仲裁器标注），ADX 合成时标为
`adx_synthesized`。
"""
import time
from typing import Any, Dict, Optional

from loguru import logger

from core._agent_shared import _safe_float
from kernel.strategy_switch_matrix import canonical_regime


def fused_regime_data(agent, symbol: str) -> Optional[Dict[str, Any]]:
    """获取融合后的市场状态数据。断链修复: arbiter 恒返回 regime="unknown" 时原实现直接
    return None，使 regime→策略激活闭环失效；改为用真实 ADX/DI 明细合成，无明细才 fail-closed。
    """
    engine = agent._regime_engine
    if engine is None:
        return None
    try:
        data = engine.get_symbol_regime(symbol)
    except Exception as e:
        logger.debug(f"Fused regime data unavailable for {symbol}: {e}")
        return None
    if not data:
        return None
    # 卫生层-1: data_stale 门控 — regime engine 标记数据过期时拒绝使用，防止陈旧 regime 驱动策略切换
    # engine 在 K线更新失败时设置 data_stale=True 并保留上一轮 regime，但消费者此前从不检查此标志
    if data.get("data_stale", False):
        last_update = data.get("last_update_ts", 0)
        age_sec = time.time() - last_update if last_update else -1
        logger.info(
            f"Hygiene-1: Regime data STALE for {symbol} "
            f"(age={age_sec:.0f}s), rejecting fused regime to prevent stale-data pollution"
        )
        return None
    # ADX/DI 趋势明细（单边检测/背离/逆势确认的统一数据源）
    detail: Dict[str, Any] = {}
    if hasattr(engine, "get_symbol_trend_detail"):
        try:
            detail = engine.get_symbol_trend_detail(symbol) or {}
        except Exception as e:
            logger.debug(f"Trend detail unavailable for {symbol}: {e}")
    regime_str = data.get("regime")
    confidence = _safe_float(data.get("confidence"), 0.0)
    trend_strength = _safe_float(data.get("trend_strength"), 0.0)
    # r176（T2.1）：regime 来源随融合数据透传，供 REGIME_SWITCH 审计
    regime_source = str(data.get("regime_source") or "unknown")
    adx = _safe_float(detail.get("adx"), 0.0)
    adx_strength = _safe_float(detail.get("adx_strength"), 0.0)
    if not regime_str or regime_str == "unknown":
        if adx <= 0:
            logger.debug(f"P32: no regime evidence for {symbol} (unknown regime, no ADX) -> fail-closed")
            return None
        # 真实 ADX/DI 合成：ADX>=25 判趋势（DI 定向）；ADX<25 一律震荡且强度封顶 0.30（防低 ADX 误越 0.35 阈值）
        direction = _safe_float(detail.get("direction"), 0.0)
        sign = 1.0 if direction >= 0 else -1.0
        if adx >= 25:
            regime_str = "trend_bullish" if sign > 0 else "trend_bearish"
            trend_strength = sign * min(1.0, 0.35 + (adx - 25.0) / 25.0 * 0.65)
        else:
            regime_str = "range_bound"
            trend_strength = sign * max(-0.30, min(0.30, (adx - 20.0) / 30.0))
        confidence = max(confidence, 0.5)  # ADX 派生证据可用，取置信度门控下限避免被噪声门误杀
        regime_source = "adx_synthesized"
    # r273: 统一词表——所有下游（P32/门控/聚焦/自适应控制器）只看到 canonical regime
    regime_str = canonical_regime(regime_str)
    return {
        "regime_str": regime_str,
        "local_regime": agent._map_engine_regime_to_local(regime_str, trend_strength),
        "trend_strength": trend_strength,
        "volatility": _safe_float(data.get("volatility"), 0.0),
        "strength": _safe_float(data.get("strength"), 0.0),
        "confidence": confidence,
        "adx": adx,
        "adx_strength": adx_strength,
        "trend_direction": _safe_float(detail.get("direction"), 0.0),
        "di_dir": _safe_float(detail.get("di_dir"), 0.0),
        "adx_slope": _safe_float(detail.get("adx_slope"), 0.0),
        "trend_phase": str(detail.get("trend_phase") or "stable"),
        "regime_source": regime_source,
        "range_quality": data.get("range_quality"),
    }
