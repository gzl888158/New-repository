"""#12 币种×策略黑名单触发策略（纯逻辑，零三方依赖）。

修复的生产缺陷（2026-10-11 实据）：114U 小账户上，旧规则用绝对金额
-0.03/-0.30 USDT、5 笔样本即拉黑 1 天——ARB 6 笔累计 -1.54U（占权益 1.3%、
统计上不显著）被封后，聚焦池仍只放行 ARB，形成「黑名单×聚焦池死锁」，
重启后 1 小时零开单。本模块：
  1. 小账户亏损阈值改按权益比例（默认 2%）；
  2. 拉黑时长按亏损严重度分级（默认 2h/6h/24h），取代一刀切 1 天。
"""
from typing import Optional, Sequence

DEFAULT_TIER_HOURS = (2.0, 6.0, 24.0)


def small_account_loss_threshold(equity: float, loss_pct: float) -> Optional[float]:
    """小账户按权益比例的累计亏损拉黑阈值（返回负值）；非法输入返回 None。"""
    try:
        eq = float(equity)
        pct = float(loss_pct)
    except (TypeError, ValueError):
        return None
    # NaN/负值统一拦截
    if not (eq > 0) or not (pct > 0):
        return None
    return -(eq * pct)


def graded_blacklist_days(
    total_pnl: float,
    threshold: float,
    tier_hours: Sequence[float] = DEFAULT_TIER_HOURS,
) -> float:
    """按 |亏损|/|阈值| 的倍数分级返回拉黑天数（float，timedelta(days=) 接受小数）。

    <2x → tier_hours[0]（短冷却）；<5x → tier_hours[1]；>=5x → tier_hours[2]。
    输入非法时 fail-safe 回退最长档，避免异常数据给出过短惩罚。
    """
    tiers = list(tier_hours) if tier_hours else list(DEFAULT_TIER_HOURS)
    if len(tiers) < 3:
        tiers = list(DEFAULT_TIER_HOURS)
    try:
        pnl = float(total_pnl)
        th = float(threshold)
    except (TypeError, ValueError):
        return float(tiers[-1]) / 24.0
    if th >= 0 or pnl >= 0:
        return float(tiers[-1]) / 24.0
    ratio = abs(pnl) / abs(th)
    if ratio < 2.0:
        hours = tiers[0]
    elif ratio < 5.0:
        hours = tiers[1]
    else:
        hours = tiers[2]
    return float(hours) / 24.0
