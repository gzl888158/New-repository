"""保证金归属拆分（#111）——把账户级 `used_margin` 拆成「策略在管」与「框架外手动」两桶。

纯函数模块：输入 `trade_records(status='open')`，输出对账结果。独立成模块而不是写在
`AdaptiveCapitalUtilizationMixin` 里，一是 mixin 文件受 complexity-freeze 冻结，
二是这套口径风控/看板/测试都要复用，不该绑在控制器的实例状态上。

口径：
1. 在管策略记录（strategy_name 不属于 sync/unknown/空）仍要求 `filled_price`——那是我们自己
   的成交口径，未成交挂单的保证金不算占用，也不得塞进任何桶去放大可分配额度。
2. 同步占位记录由 P7-4（`_adaptive_health_monitor`）从交易所持仓快照补建，本地**永远**不会
   有 `filled_price`。它的保证金计入 `framework_external_margin`。旧口径先按 `filled_price`
   过滤再判归属，把这类记录整条丢弃 → 账户保证金「无人认领」→ delta=-used 超容差 →
   资金利用率子系统永久 fail-closed（2026-11-17 实盘：账户 used=17.71、账本=0，
   近 11 天 3107 次 `reconciliation failed`）。
3. 外部保证金只从**对账差**里剔除，不从 `total_used` 里剔除：手动仓占的是真金白银，
   归属清楚不等于资金被释放，不能拿它放大策略敞口。
4. 同 `symbol:side` 已有在管记录时，占位记录整体让位，避免双计。
"""
from typing import Any, Dict, Iterable, NamedTuple

from kernel.numeric import safe_float
from kernel.spot_holdings import is_spot_symbol
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin

_is_placeholder = AdaptiveOrphanPositionMixin._is_placeholder_position_record
_is_managed = AdaptiveOrphanPositionMixin._is_managed_position_record
_position_key = AdaptiveOrphanPositionMixin._position_record_key

# 现货持仓折算总权益但不占保证金、trade_records 滞后于交易所真实持仓等小额差异，
# 不应持续触发 CRITICAL；绝对下限 + 比例容差对大小账户都收敛。
_ABS_TOLERANCE = 5.0
_RATIO_TOLERANCE = 0.10


class MarginSplit(NamedTuple):
    strategy_usage: Dict[str, float]
    strategy_used_margin: float
    delta: float
    ok: bool
    framework_external_margin: float


def split_margin_attribution(records: Iterable[Dict[str, Any]], used_margin: float) -> MarginSplit:
    """按归属拆分保证金，并与账户级 `used_margin` 对账。

    #134：现货（is_spot_symbol）名义是权益不是保证金，不进 strategy_used_margin。
    框架外手动持仓仍按 #111/#113 口径：占位记录（sync/unknown/空策略）的保证金计入
    framework_external_margin，只从对账差里剔除、不从 total_used 里剔除。
    """
    records = list(records or [])
    strategy_usage: Dict[str, float] = {}
    framework_external_margin = 0.0
    managed_keys = {
        _position_key(rec) for rec in records if _is_managed(rec)
    }
    for rec in records:
        placeholder = _is_placeholder(rec)
        if placeholder and _position_key(rec) in managed_keys:
            continue
        if is_spot_symbol(rec.get("symbol")):
            continue  # 现货名义是权益不是保证金
        margin = safe_float(rec.get("margin"))
        if rec.get("filled_price"):
            strategy = rec.get("strategy_name") or rec.get("strategy") or "unknown"
            strategy_usage[strategy] = strategy_usage.get(strategy, 0.0) + margin
        elif placeholder and abs(safe_float(rec.get("quantity"))) > 0:
            framework_external_margin += margin

    strategy_used_margin = sum(strategy_usage.values())
    attributed_margin = strategy_used_margin + framework_external_margin
    delta = attributed_margin - safe_float(used_margin)
    tolerance = max(
        _ABS_TOLERANCE,
        abs(safe_float(used_margin)) * _RATIO_TOLERANCE,
        abs(attributed_margin) * _RATIO_TOLERANCE,
    )
    return MarginSplit(
        strategy_usage=strategy_usage,
        strategy_used_margin=strategy_used_margin,
        delta=delta,
        ok=abs(delta) <= tolerance,
        framework_external_margin=framework_external_margin,
    )
