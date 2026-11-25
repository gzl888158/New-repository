# -*- coding: utf-8 -*-
"""#378：nano 账户的最低可用保证金门槛（唯一尺子）。

= 为什么单独成模块 =
`decision/rule_based_engine.py` 的 `risk_min_margin` 原本把 50 USDT 写成绝对值：账户可用
保证金只有 20 出头时，「交易后仍留 50」恒假 ⇒ 该规则永久为真＝一条没人写文档的停仓令。
11-26 00:56 另一个会话在 `services/signal_processor.py` 的判决循环里用
`if rule.rule_id == "risk_min_margin" and margin_after >= min_margin_floor: continue`
绕过它——意图正确、形状错误：绕过规则会让规则表、版本历史、性能统计、冲突检测、
`rule_gate_liveness.py` 的字段归因全都看不见这次放行，等于同一件事存在两把尺。

本模块把公式收成一个纯函数，由 `services/signal_processor.py` 注入
`enriched["min_margin_after"]`，规则层用 `value_field` 引用它比较：
**门槛的值在数据里，门槛的语义在规则里，判决路径只有一条。**

= 边界（fail-closed 方向）=
- 读不到可用资金（None / 非数 / ≤0）⇒ 回落到 `cap_usdt`（默认 50，即历史最严值），
  绝不回落到 0；宁可不开仓，也不拿「不知道」当「可以开」。
- 配置只能**抬高**门槛：`floor_usdt` 低于 `HARD_MIN_RESERVE_USDT` 视为非法、按默认处理；
  `equity_ratio` 必须在 (0, 1]；`cap_usdt` 必须 ≥ `HARD_MIN_RESERVE_USDT`。
  逐键校验、非法键各回自己的默认值——不会因为一个坏键把整条规则关掉。
- 纯函数：不读 `.env`、不碰盘、不 import `core/`/`services/`（#0 环纪律，services 不得进 utils）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

#: 历史绝对门槛，同时是「读不到账户」时的回落值（最严）。
CAP_DEFAULT_USDT = 50.0
#: 任何账户都必须留下的可用保证金绝对下限（量级＝交易所最小下单额）。
HARD_MIN_RESERVE_USDT = 5.0
#: 默认按可用保证金的一半留底：大账户算出来高于 cap ⇒ 仍取 cap，行为与历史一致。
RATIO_DEFAULT = 0.5


def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _cfg(config: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    risk = config.get("risk")
    if not isinstance(risk, dict):
        return {}
    block = risk.get("min_margin_after")
    return block if isinstance(block, dict) else {}


def min_margin_after_floor(available: Any, config: Optional[Dict[str, Any]] = None) -> float:
    """返回「下单之后仍须留住的可用保证金」。

    `available` = 账户可用保证金（total_capital − total_margin_used）。
    公式 `min(cap, max(floor, available * ratio))` 与 11-26 00:56 那份未提交改动逐点等值，
    只是搬到了规则可引用的位置，并补上了有界性与 fail-closed 回落。
    """
    block = _cfg(config)
    cap = _num(block.get("cap_usdt"))
    if cap is None or cap < HARD_MIN_RESERVE_USDT:
        cap = CAP_DEFAULT_USDT
    floor = _num(block.get("floor_usdt"))
    if floor is None or floor < HARD_MIN_RESERVE_USDT:
        floor = HARD_MIN_RESERVE_USDT
    if floor > cap:  # 下限抬过天花板 ⇒ 以更高的那个为准（更严，不是更松）
        cap = floor
    ratio = _num(block.get("equity_ratio"))
    if ratio is None or not (0.0 < ratio <= 1.0):
        ratio = RATIO_DEFAULT

    free = _num(available)
    if free is None or free <= 0.0:
        return cap
    return min(cap, max(floor, free * ratio))


__all__ = ["min_margin_after_floor", "CAP_DEFAULT_USDT", "HARD_MIN_RESERVE_USDT", "RATIO_DEFAULT"]
