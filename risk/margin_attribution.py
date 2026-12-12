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
5. #233：P7-4 对手动豁免仓**刻意不补 sync 行**（#116 D5），于是这笔钱既不在策略桶也不在占位桶
   ⇒ `delta = -used` ⇒ 2026-11-21 实盘 272 次/日 fail-closed，#113 的桶在真实路径上从未 engaged。
   补的数据源是 `manual_positions`＝交易所快照里那几笔的 margin，由 `_adaptive_health_monitor`
   每轮发布、消费侧带新鲜度门禁；**没有快照就继续 fail-closed**，不用猜测把差抹平。
"""
from typing import Any, Dict, Iterable, NamedTuple, Optional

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
    # r172：挂单占用与系统名义部署。挂单不在 trade_records 里，却是账户 used_margin 的
    # 真实组成部分；不归因时混用账户恒 fail-closed（r171 M5）。
    strategy_pending_margin: float = 0.0
    external_pending_margin: float = 0.0
    strategy_notional: float = 0.0


def split_margin_attribution(
    records: Iterable[Dict[str, Any]], used_margin: float,
    manual_positions: Optional[Dict[str, float]] = None,
    pending_strategy_margin: float = 0.0,
    pending_external_margin: float = 0.0,
) -> MarginSplit:
    """按归属拆分保证金，并与账户级 `used_margin` 对账。

    #134：现货（is_spot_symbol）名义是权益不是保证金，不进 strategy_used_margin。
    框架外手动持仓仍按 #111/#113 口径：占位记录（sync/unknown/空策略）的保证金计入
    framework_external_margin，只从对账差里剔除、不从 total_used 里剔除。

    #233：`manual_positions` 是交易所持仓快照里被 P7-4 判定为「手动开单、刻意不补 sync 行」
    那几笔的 `{symbol:side → margin}`。不传＝本轮没有可靠快照 ⇒ 外部桶为 0 ⇒ 对账差抹不平
    ⇒ 照旧 fail-closed（宁可不优化，也不靠猜测放行）。同键已在策略桶或占位桶计过的，快照
    不再重复计入——双计会凭空释放可分配额度。

    r172：`pending_*_margin` 来自 `/trade/orders-pending` 的按 clOrdId 归属拆分
    （`risk/pending_order_margin.py`）。挂单保证金同样是账户 used_margin 的一部分；
    只参与对账，不进 `strategy_usage`（挂单尚未成交，不构成策略已部署仓位）。
    `strategy_notional` 为在管衍生品持仓的名义部署（quantity × filled_price），供双口径
    利用率（名义为主、保证金为辅）落盘。
    """
    records = list(records or [])
    strategy_usage: Dict[str, float] = {}
    framework_external_margin = 0.0
    strategy_notional = 0.0
    managed_keys = {
        _position_key(rec) for rec in records if _is_managed(rec)
    }
    attributed_keys = set(managed_keys)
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
            strategy_notional += abs(
                safe_float(rec.get("quantity")) * safe_float(rec.get("filled_price"))
            )
        elif placeholder and abs(safe_float(rec.get("quantity"))) > 0:
            framework_external_margin += margin
            attributed_keys.add(_position_key(rec))

    for key, margin in (manual_positions or {}).items():
        key = str(key or "")
        if not key or key in attributed_keys:
            continue
        if is_spot_symbol(key.rsplit(":", 1)[0] if ":" in key else key):
            continue  # #134 口径对快照来源同样生效
        framework_external_margin += safe_float(margin)

    strategy_pending_margin = max(0.0, safe_float(pending_strategy_margin))
    external_pending_margin = max(0.0, safe_float(pending_external_margin))
    strategy_used_margin = sum(strategy_usage.values())
    attributed_margin = (
        strategy_used_margin + framework_external_margin
        + strategy_pending_margin + external_pending_margin
    )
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
        strategy_pending_margin=strategy_pending_margin,
        external_pending_margin=external_pending_margin,
        strategy_notional=strategy_notional,
    )
