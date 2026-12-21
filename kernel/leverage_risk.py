"""杠杆感知的强平距离阈值（r199）。

背景：20x isolated 仓位的名义强平缓冲约为 ``1/leverage - 维持保证金率``，
实际交易所 liqPx 通常给出 4.3% 左右的距离。旧阈值是固定的：

* GlobalRisk：<3% 全平、<6% 减仓 50%、<10% 告警；
* L3 PositionRiskChecker：<5% 全平、<10% 减仓 50%。

20x 仓位一开仓就同时落入 L3 的 <5% 必平区与 GlobalRisk 的 <6% 减仓区，
与策略选择的 20x 杠杆结构性冲突（r199 实盘 12-19～12-21 多次 ARB 开仓后数秒
被 L3 以“距强平仅 4.31%”强平）。本模块只对高杠杆仓把距离阈值按名义强平缓冲
等比例缩窄；对普通杠杆，原阈值是更严格的一侧，结果逐值不变。
"""
import math
from typing import Any, Optional, Tuple

__all__ = ["leverage_liquidation_thresholds"]

# 名义强平缓冲的 40% / 60% / 80% 分别作为全平 / 减仓 / 告警距离。
# 20x、维持保证金 1% 时名义缓冲 4%：全平 1.6%、减仓 2.4%、告警 3.2%。
_CRITICAL_FRACTION = 0.40
_WARNING_FRACTION = 0.60
_ALERT_FRACTION = 0.80
_MIN_CRITICAL = 0.005
_STEP = 1.25
_DEFAULT_MAINTENANCE_MARGIN = 0.01


def leverage_liquidation_thresholds(
    leverage: Any,
    critical: float,
    warning: float,
    alert: Optional[float] = None,
    maintenance_margin: float = _DEFAULT_MAINTENANCE_MARGIN,
) -> Tuple[float, float, Optional[float]]:
    """返回 (critical, warning, alert) 强平距离阈值；只对高杠杆按名义缓冲缩窄。

    普通杠杆下名义缓冲大，三个 ``min(base, scaled)`` 都取原基线，阈值不放松；
    只有原本“一开仓就命中”的高杠杆仓才按名义缓冲缩窄。非法/缺失杠杆按原阈值。
    """
    base_critical = float(critical)
    base_warning = float(warning)
    base_alert = None if alert is None else float(alert)
    try:
        lev = float(leverage)
        margin = max(0.0, float(maintenance_margin))
    except (TypeError, ValueError):
        return base_critical, base_warning, base_alert
    if not math.isfinite(lev) or lev <= 1.0 or not math.isfinite(margin):
        return base_critical, base_warning, base_alert

    nominal_buffer = max(0.0, 1.0 / lev - margin)
    eff_critical = min(base_critical, max(_MIN_CRITICAL, nominal_buffer * _CRITICAL_FRACTION))
    eff_warning = min(base_warning, max(eff_critical * _STEP, nominal_buffer * _WARNING_FRACTION))
    if base_alert is None:
        return eff_critical, eff_warning, None
    eff_alert = min(base_alert, max(eff_warning * _STEP, nominal_buffer * _ALERT_FRACTION))
    return eff_critical, eff_warning, eff_alert
