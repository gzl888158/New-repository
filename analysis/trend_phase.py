"""#20 趋势阶段识别器：检测趋势 4 阶段（启动→加速→持续→衰竭）。

生产痛点：趋势策略在衰竭期仍然追入（ADX>25 但已拐头、RSI 顶背离），
导致"追涨杀跌"。本模块在趋势信号生成前增加阶段判定：
- 启动期：ADX 上升中 + DI 刚分叉 → 适合建仓
- 加速期：ADX>30 + 价格沿 MA 运行 → 适合持有/加仓
- 持续期：ADX 稳定 + 趋势无明显变化 → 适合持有
- 衰竭期：ADX 拐头下行 + RSI 背离 → 应收敛，不追入

设计纪律：纯逻辑模块零三方依赖，便于单测与冻结纪律。
所有数值输入非法时 fail-open 返回 UNKNOWN（不阻塞信号链）。
"""
from enum import Enum
from typing import Optional, Dict, Any


class TrendPhase(Enum):
    """趋势 4 阶段 + 未知（fail-open 默认值）。"""
    UNKNOWN = "unknown"
    BREAKOUT = "breakout"       # 启动：ADX 上升 + DI 刚分叉
    ACCELERATING = "accelerating"  # 加速：ADX>30 + 强方向
    CONTINUING = "continuing"    # 持续：ADX 稳定 + 趋势延续
    EXHAUSTING = "exhausting"    # 衰竭：ADX 拐头 + RSI 背离


def _safe_float(v: Any, default: float = 0.0) -> float:
    """宽容浮点提取：None/脏值 → default（NaN 安全）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:  # NaN
        return default
    return f


def detect_adx_turning(adx_now: float, adx_prev: float) -> bool:
    """ADX 是否拐头下行（now < prev 即拐头，阈值 1.0 防噪声）。"""
    a = _safe_float(adx_now)
    p = _safe_float(adx_prev)
    if a <= 0 or p <= 0:
        return False
    return (p - a) >= 1.0


def detect_rsi_divergence(
    price_now: float, price_prev: float,
    rsi_now: float, rsi_prev: float,
    direction: str,
) -> bool:
    """RSI 顶/底背离检测。

    顶背离（上升趋势末尾）：价格新高但 RSI 未新高 → 上升动能衰竭。
    底背离（下降趋势末尾）：价格新低但 RSI 未新低 → 下降动能衰竭。
    direction: 'long'/'bullish' 检测顶背离，'short'/'bearish' 检测底背离。
    """
    pn = _safe_float(price_now)
    pp = _safe_float(price_prev)
    rn = _safe_float(rsi_now)
    rp = _safe_float(rsi_prev)
    if not (pn > 0 and pp > 0 and 0 < rn <= 100 and 0 < rp <= 100):
        return False
    d = str(direction or "").lower()
    if d in ("long", "bullish", "buy"):
        # 顶背离：价格创新高，但 RSI 比前高更低
        return pn > pp and rn < rp
    if d in ("short", "bearish", "sell"):
        # 底背离：价格创新低，但 RSI 比前低更高
        return pn < pp and rn > rp
    return False


def classify_trend_phase(
    adx_now: float,
    adx_prev: float,
    plus_di: float,
    minus_di: float,
    rsi_now: float,
    rsi_prev: float,
    price_now: float,
    price_prev: float,
    direction: str,
) -> TrendPhase:
    """趋势阶段分类器（纯函数，便于单测）。

    输入：当前/前一周期的 ADX、DI、RSI、价格 + 趋势方向。
    输出：TrendPhase 枚举。

    判定优先级（从最确定到最不确定）：
    1. 衰竭：ADX 拐头 + RSI 背离 → 最优先（防止追入末尾）
    2. 启动：ADX 上升中 + DI 刚分叉（差值 < 5）→ 适合建仓
    3. 加速：ADX>30 + DI 差值 > 5 → 强趋势
    4. 持续：ADX 稳定（|now-prev|<1）→ 趋势延续
    5. UNKNOWN：数据不足
    """
    adx = _safe_float(adx_now)
    adx_p = _safe_float(adx_prev)
    pdi = _safe_float(plus_di)
    mdi = _safe_float(minus_di)
    rsi = _safe_float(rsi_now, 50)
    rsi_p = _safe_float(rsi_prev, 50)
    pn = _safe_float(price_now)
    pp = _safe_float(price_prev)
    d = str(direction or "").lower()

    if adx <= 0:
        return TrendPhase.UNKNOWN

    di_diff = abs(pdi - mdi)
    adx_rising = adx > adx_p
    adx_turning = detect_adx_turning(adx, adx_p)
    rsi_div = detect_rsi_divergence(pn, pp, rsi, rsi_p, d)

    # 1. 衰竭期（最高优先级）：ADX 拐头 + RSI 背离
    if adx_turning and rsi_div:
        return TrendPhase.EXHAUSTING

    # 2. 启动期：ADX 上升中（20~30 区间）+ DI 刚分叉（差值小，趋势刚形成）
    if adx_rising and 20 <= adx < 30 and di_diff < 5:
        return TrendPhase.BREAKOUT

    # 3. 加速期：ADX 强（>30）+ DI 分叉明显
    if adx > 30 and di_diff >= 5:
        return TrendPhase.ACCELERATING

    # 4. 持续期：ADX 稳定（变化 < 1）+ 趋势延续
    if abs(adx - adx_p) < 1.0 and adx >= 25:
        return TrendPhase.CONTINUING

    # 5. ADX 上升但不满足启动条件 → 仍归为加速
    if adx_rising and adx >= 30:
        return TrendPhase.ACCELERATING

    # 6. 默认：ADX 上升但低于 25 → 趋势尚未确认
    if adx_rising and adx < 25:
        return TrendPhase.UNKNOWN

    return TrendPhase.UNKNOWN


def phase_to_weight_adjustment(phase: TrendPhase) -> float:
    """趋势阶段 → trend 策略权重调整系数（1.0=不变，<1.0=降低，>1.0=提高）。

    - 启动期：1.2（趋势策略加权，适合建仓）
    - 加速期：1.0（正常趋势权重）
    - 持续期：1.0（正常趋势权重）
    - 衰竭期：0.3（大幅降低，应收敛不追入）
    - 未知：1.0（fail-open，不干扰既有逻辑）
    """
    if phase == TrendPhase.BREAKOUT:
        return 1.2
    if phase == TrendPhase.EXHAUSTING:
        return 0.3
    return 1.0


def phase_to_summary(phase: TrendPhase) -> Dict[str, Any]:
    """阶段 → 可读摘要字典（供日志/面板使用）。"""
    return {
        "phase": phase.value,
        "weight_adjustment": phase_to_weight_adjustment(phase),
        "description": {
            TrendPhase.UNKNOWN: "趋势未确认或数据不足",
            TrendPhase.BREAKOUT: "趋势启动期：ADX 上升+DI 刚分叉，适合建仓",
            TrendPhase.ACCELERATING: "趋势加速期：ADX>30+DI 强分叉，适合持有",
            TrendPhase.CONTINUING: "趋势持续期：ADX 稳定，趋势延续中",
            TrendPhase.EXHAUSTING: "趋势衰竭期：ADX 拐头+RSI 背离，应收敛",
        }.get(phase, ""),
    }
