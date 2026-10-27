"""#26+#27: 趋势阶段和MTF方向的实际计算与注入。

填补 SignalContext.metadata["trend_phase"] 和 ["mtf_trend"] 的供给缺口。
之前 classify_trend_phase() 和 check_mtf_alignment() 虽已接入 signal_generator，
但 metadata 永远为空（fail-open 空跑），过滤逻辑实际不生效。

供给链：
  strategy_engine._build_signal_context()
    → build_metadata(symbol, indicator_set, indicators_dict, price)
      → compute_trend_phase()  # 用模块级缓存存上一周期值
      → compute_mtf_trend()     # 从 IndicatorSet.mtf_indicators 推导方向

设计纪律：纯逻辑模块零依赖，fail-open（任何缺失不阻塞信号）。
P2.2: _prev_cache 持久化到 JSON 文件，重启后恢复上一周期值（ADX 拐头/RSI 背离检测需要）。
卫生层-4: _prev_cache 增加时间戳，过期数据不参与「上一周期」比较，防止重启后
          用数小时前的陈旧值计算 ADX 拐头/RSI 背离，产生虚假趋势阶段判断。
"""
from typing import Dict, Any, Optional
import os
import json
import time

from analysis.trend_phase import classify_trend_phase

# 卫生层-4: prev_cache 最大有效年龄（秒）；超过此年龄的缓存视为过期，
# 用当前值代替 prev（等价于首次观测，不产生拐头/背离误判）
_PREV_CACHE_MAX_AGE_SEC = 1800  # 30 分钟

# 模块级缓存：symbol -> {adx_prev, rsi_prev, price_prev, last_phase, ts}
_prev_cache: Dict[str, Dict[str, float]] = {}

# P2.2: 持久化缓存文件路径（与 trading.db 同目录）
_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "trend_phase_cache.json",
)


def _load_cache() -> None:
    """模块加载时从 JSON 恢复 _prev_cache（fail-open）。
    卫生层-4: 丢弃无时间戳或超龄条目，防止重启后用陈旧 prev 值误判趋势拐点。
    """
    global _prev_cache
    try:
        if os.path.exists(_CACHE_FILE):
            with open(_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                now = time.time()
                cleaned: Dict[str, Dict[str, float]] = {}
                for k, v in data.items():
                    if not isinstance(v, dict):
                        continue
                    ts = v.get("ts", 0)
                    if not ts or (now - float(ts)) > _PREV_CACHE_MAX_AGE_SEC:
                        continue  # 过期或无时间戳：丢弃
                    cleaned[str(k)] = dict(v)
                _prev_cache = cleaned
    except Exception:
        pass  # fail-open：加载失败用空缓存，不影响信号生成


def _save_cache() -> None:
    """将 _prev_cache 落盘（fail-open，I/O 异常不阻塞信号）。"""
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        with open(_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_prev_cache, f, ensure_ascii=False)
    except Exception:
        pass


# 模块加载时恢复缓存
_load_cache()


def compute_trend_phase(
    symbol: str,
    indicators_dict: Dict[str, float],
    price: float = 0.0,
) -> Optional[str]:
    """从当前指标字典计算趋势阶段，用模块级缓存获取上一周期值。

    返回 TrendPhase 的 .value（如 "exhausting"/"breakout"/...），失败返回 None。
    """
    adx_now = indicators_dict.get("adx", 0) or 0
    rsi_now = indicators_dict.get("rsi", 50) or 50
    plus_di = indicators_dict.get("plus_di", 0) or 0
    minus_di = indicators_dict.get("minus_di", 0) or 0
    price_now = price or indicators_dict.get("close", 0) or 0.0

    prev = _prev_cache.get(symbol, {})
    # 卫生层-4: 检查缓存新鲜度，过期则用当前值代替 prev（等价于首次观测）
    prev_ts = prev.get("ts", 0)
    prev_age = time.time() - float(prev_ts) if prev_ts else float("inf")
    if prev_age > _PREV_CACHE_MAX_AGE_SEC:
        adx_prev = adx_now
        rsi_prev = rsi_now
        price_prev = price_now
    else:
        adx_prev = prev.get("adx_prev", adx_now)
        rsi_prev = prev.get("rsi_prev", rsi_now)
        price_prev = prev.get("price_prev", price_now)

    # 方向：+DI > -DI 为多头，否则空头
    direction = "long" if plus_di >= minus_di else "short"

    phase = classify_trend_phase(
        adx_now, adx_prev, plus_di, minus_di,
        rsi_now, rsi_prev, price_now, price_prev, direction,
    )

    # 更新缓存
    _prev_cache[symbol] = {
        "adx_prev": adx_now,
        "rsi_prev": rsi_now,
        "price_prev": price_now,
        "last_phase": phase.value,
        "ts": time.time(),  # 卫生层-4: 写入时间戳
    }
    # P2.2: 落盘持久化（重启后恢复，ADX 拐头/RSI 背离检测不丢历史）
    _save_cache()

    return phase.value


def compute_mtf_trend(indicator_set) -> Optional[Dict[str, str]]:
    """从 IndicatorSet.mtf_indicators 推导各周期趋势方向。

    用 RSI 主判 + Bollinger 位置辅判：
      RSI > 55 → bull, RSI < 45 → bear, 否则看 Bollinger 位置
      boll_pos > 0.6 → bull, < 0.4 → bear, 否则 neutral

    返回 {"5m": "bull", "15m": "bear", ...} 或 None（无 MTF 数据时）。
    """
    if not indicator_set:
        return None

    mtf = getattr(indicator_set, "mtf_indicators", None)
    if not mtf:
        return None

    result: Dict[str, str] = {}
    for tf, tf_indicators in mtf.items():
        if not tf_indicators:
            continue

        # RSI 主判
        rsi_result = tf_indicators.get(f"rsi_{tf}")
        rsi = rsi_result.value if rsi_result else None

        # Bollinger 位置辅判
        boll_result = tf_indicators.get(f"boll_pos_{tf}")
        boll_pos = boll_result.value if boll_result else None

        if rsi is not None and rsi > 55:
            result[tf] = "bull"
        elif rsi is not None and rsi < 45:
            result[tf] = "bear"
        elif boll_pos is not None and boll_pos > 0.6:
            result[tf] = "bull"
        elif boll_pos is not None and boll_pos < 0.4:
            result[tf] = "bear"
        else:
            result[tf] = "neutral"

    return result if result else None


def build_metadata(
    symbol: str,
    indicator_set,
    indicators_dict: Dict[str, float],
    price: float = 0.0,
) -> Dict[str, Any]:
    """构建 SignalContext.metadata（趋势阶段 + MTF 方向）。

    由 strategy_engine._build_signal_context() 薄调用，fail-open。
    """
    metadata: Dict[str, Any] = {}
    try:
        phase = compute_trend_phase(symbol, indicators_dict, price)
        if phase:
            metadata["trend_phase"] = phase
    except Exception:
        pass
    try:
        mtf = compute_mtf_trend(indicator_set)
        if mtf:
            metadata["mtf_trend"] = mtf
    except Exception:
        pass
    return metadata


def get_last_phase(symbol: str) -> str:
    """获取某交易对最近一次计算的趋势阶段（供 intelligent_agent #28 使用）。
    卫生层-4: 过期缓存返回空字符串，防止下游用陈旧阶段做决策。
    """
    entry = _prev_cache.get(symbol, {})
    ts = entry.get("ts", 0)
    if not ts or (time.time() - float(ts)) > _PREV_CACHE_MAX_AGE_SEC:
        return ""
    return entry.get("last_phase", "")
