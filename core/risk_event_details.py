"""#163：风险告警落盘时的 details 白名单——口径标记必须实盘可见。

为什么必须有这条：第 33 轮把敞口改成名义口径（#153/#154）时，为了证明"分数是用哪把尺算的"
（`scoring=equity_scaled` 还是 `legacy_no_equity`、`notional_sources` 里有没有 `legacy_qty_x_mark`），
只能读实盘 `data/position_state.json` 再在 tmp 沙箱里用上线代码**外部复算**；第 36 轮归因
22:16:47 那次真实冻结时同样只能手算 0.9442。原因很朴素：`core/risk_monitor.py::_save_risk_event`
落盘的十个键里没有 `details`，而这些标记恰恰只存在于维度评分的 `details` 里。

这与 #156 同源：处置结论（`mitigation_result`）必须可审计，**取数口径也必须可审计**。否则下次
再出现 #153 那类"口径失真"缺陷时，账本仍然无法自证，只能靠运维人员复算——而复算不可复现、
不可交叉核对，等发现时往往已经过了取证窗口。

白名单的两条设计约束：

1. **只保留扁平的口径键**（`LEDGER_DETAIL_KEYS`）。维度 `details` 里的逐仓明细 map
   （`symbol_exposures`/`strategy_exposures`/`symbols`）体积随持仓数增长、且不含"用了哪把尺"
   的信息，不进账本——账本每 3 秒可能写一行，放大体积就是把 #139 的教训搬到这里。
2. **原样搬运，不重新计算**。本模块不查交易所、不算敞口、不读权益：落盘的标记必须就是
   打分那一刻产生的标记。事后另取一次权益会得到"看起来对但并不是当时的"的数字，
   比不落更危险（承 #126/#156/#129 的诚实性契约）。

因此调用方（`_handle_risk_alert`）把 `score.details` 交给这里，再由 `_save_risk_event` 写进行里。
"""

from __future__ import annotations

from typing import Any, Dict

# 口径标记白名单：这些键回答"这个分数是怎么来的"，是 #145/#153/#154/#173 家族的自证材料。
# 少一个键只是少一条证据；多一个逐仓 map 则每行都可能变成 KB 级——按前者取舍。
# #244: 补 volatility/drawdown/margin 三维的缺失键（symbols/drawdown_pct/margin_ratio/total_margin/unknown）。
LEDGER_DETAIL_KEYS = (
    "scoring",                 # equity_scaled / legacy_no_equity
    "notional_sources",        # {exchange_notional_usd: 2, legacy_qty_x_mark: 0, ...}
    "exposure_equity_ratio",   # 名义/权益（#153 之后的真分母）
    "same_side_notional",      # correlation 的分子
    "long_notional",
    "short_notional",
    "long_exposure",
    "short_exposure",
    "imbalance_pct",
    "max_symbol",
    "max_symbol_pct",
    "max_strategy_pct",
    "skipped",                 # 小仓位防护等"这一维被主动跳过"的标记
    "reason",
    # #244: volatility/drawdown/margin 三维
    "symbols",                 # volatility: {symbol: atr_pct}
    "drawdown_pct",            # drawdown: 回撤百分比
    "margin_ratio",            # margin: 保证金率
    "total_margin",            # margin: 总保证金
    "unknown",                 # drawdown/margin: 查询失败 fail-closed 标记
)

# 单个值的安全上限：dict 超过 _MAX_MAP_KEYS 个键即整体降级为计数摘要，list 只记长度。
_MAX_MAP_KEYS = 8


def _ledger_safe(value: Any) -> Any:
    """把白名单值收敛成 JSON 友好且有界的形式（绝不原样塞进大结构）。"""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float, str)):
        return value
    if isinstance(value, dict):
        if len(value) <= _MAX_MAP_KEYS:
            return {str(key): _ledger_safe(val) for key, val in value.items()}
        return {"_keys": len(value)}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {"_len": len(value)}
    return str(value)[:120]


def provenance_suffix(details: Any) -> str:
    """#336：给运营者可见文案追加来源标记——兜底饱和必须自称「未测得」。

    fail-closed 分支把 score 置成 1.0（risk_monitor.py:642-658）而 value=0.0、
    details.unknown=True，但 :835 又把 event.value=score.score 抄成 1.0，于是
    「账户数据不可达」和「测得保证金率 100%」在告警文案与 KillSwitch 武装原因里
    完全同形。判据不变、阈值不变，只是让读者分得出这两件事。
    """
    if isinstance(details, dict) and details.get("unknown"):
        return " [UNKNOWN: 数据不可达、按上限保守处理，非实测值 / not measured]"
    return ""


def value_provenance(details: Any) -> str:
    """来源枚举值，供结构化字段使用（文案用 provenance_suffix）。"""
    if isinstance(details, dict) and details.get("unknown"):
        return "unknown_fail_closed"
    return "measured"


def ledger_details(details: Any) -> Dict[str, Any]:
    """维度评分 details → 账本行 `details` 字段（白名单、有界、原样搬运）。

    非 dict（历史回放、缺字段的合成事件）返回空 dict：落盘路径本来就在 `try` 里，
    这里再加一层"判据异常不许拖垮告警落盘"的保险——告警行缺失比缺口径标记更严重。
    """
    if not isinstance(details, dict):
        return {}
    return {key: _ledger_safe(details[key])
            for key in LEDGER_DETAIL_KEYS if key in details}
