"""持仓名义与保证金率的口径工具（#161 / #162 / #174）。

单独成文件的原因：`scripts/complexity_freeze.py` 冻结了存量文件行数（B 项），
而口径类逻辑与「仓位状态机」的变更频率不同——口径要跟着交易所字段走，
状态机要跟着风控判据走。放一起会让每次口径微调都去碰持仓管理器的核心路径。

口径来源均为实盘只读取证（2026-11-20 GET /api/v5/account/positions）：
  XRP-USDT-SWAP short: pos=-0.53 张 / 53 XRP，markPx=0.9591，
  liqPx=1.1792846191316653，notionalUsd=50.774859501，mgnRatio=52.26933813361085，
  mmr=0.2033292，margin=10.4662258092919531，lever=5。
"""
from __future__ import annotations

from typing import Any, Optional, Tuple

#: 小数阈值可比较的上界：超过它就不属于 `risk_limits.margin_ratio_*` 的量纲
MARGIN_RATIO_FRACTION_MAX = 1.0


def _f(value: Any) -> float:
    """把快照字段安全转 float（None/空串/非法值 → 0.0）。"""
    try:
        if value is None:
            return 0.0
        text = str(value).strip()
        return float(text) if text else 0.0
    except (TypeError, ValueError):
        return 0.0


def position_notional(pos: Any, *, basis_price: Optional[float] = None) -> float:
    """单笔持仓的 USDT 名义价值（#162，与 #153 的 risk_monitor 同一条阶梯）。

    `quantity` 在交易所同步路径里是**合约张数**，「张数 × 价格」漏乘 ctVal：
    实盘这笔 53 个 XRP 被算成 0.53 个，名义 50.77 报成 0.508（低报 100×），
    连带把亏损率放大 100 倍（真实 2.81% 报成 287%）。优先级：
      交易所 notionalUsd（已含 ctVal）→ margin × leverage 反推 → 数量 × 价格（legacy 兜底）。
    `basis_price` 供「按成本口径」的调用点（亏损分母）替换末档兜底价。
    """
    notional = abs(_f(getattr(pos, "notional_usd", 0.0)))
    if notional > 0:
        return notional
    margin = abs(_f(getattr(pos, "margin", 0.0)))
    leverage = abs(_f(getattr(pos, "leverage", 0)))
    if margin > 0 and leverage > 0:
        return margin * leverage
    price = (basis_price if basis_price is not None
             else _f(getattr(pos, "mark_price", 0.0)))
    return abs(_f(getattr(pos, "quantity", 0.0))) * abs(price)


def comparable_margin_ratio(pos: Any) -> Tuple[Optional[float], bool]:
    """把保证金率折算到「可与小数阈值比较」的量纲（#174）。

    返回 `(可比较值或 None, 是否量纲不符)`：
      * 0 或空 → `(None, False)`：没有数据，判定保持沉默（与改前行为一致）
      * 0 < ratio <= 1 → `(ratio, False)`：小数口径，判据照常生效
      * ratio > 1 → `(None, True)`：交易所 mgnRatio 是百分数量级（实盘 52.27），
        与 `margin_ratio_warning/critical`（0.5/0.3）不同量纲。若直接比较，
        `margin_ratio >= critical` 会对每个持仓恒真 → 全仓恒 CRITICAL + 健康分 −0.5，
        那是假告警而不是保护，所以这里 fail-safe 地跳过判定并让调用方告一次警。

    阈值自身的方向语义（critical=0.3 < warning=0.5，使 if/elif 阶梯的 elif 不可达）
    属于判据改动，会影响告警与处置，须单独签字后再动——本函数不做任何换算猜测。
    """
    ratio = abs(_f(getattr(pos, "margin_ratio", 0.0)))
    if ratio <= 0.0:
        return None, False
    if ratio > MARGIN_RATIO_FRACTION_MAX:
        return None, True
    return ratio, False
