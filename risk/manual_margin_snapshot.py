"""手动开单持仓保证金快照的生产/消费契约（#233）。

**Why 单独成模块**：这份数据有两个主人——生产者是与交易所对话的 P7-4 一致性检查
（`risk/_adaptive_health_monitor.py`），消费者是 60s 一轮的资金利用率对账
（`risk/_adaptive_capital_utilization.py`）。「什么算刚看过交易所」这个判据必须只有一处，
否则一侧改节拍、另一侧的 fail-closed 条件就静默错位——#96/#98/#115 的教训就是重复口径必然漏。

**口径**：
1. 唯一数据源＝交易所 `/account/positions` 快照里那些**被判定为手动开单**的仓的保证金。
   账户 `usedMargin` 包含它们，但账本里没有对应 open 行（#116 D5 刻意不给手动仓造 sync 行），
   于是「策略桶 + 外部桶」永远解释不了这笔占用：`delta = -used_margin`，对账
   272 行/日 fail-closed（#113 的外部桶在实盘路径上从未真正生效）。
2. 快照**易腐**：`None`＝从没看过交易所（重启后、或查询失败被作废）⇒ 消费侧继续 fail-closed；
   超过 `STALE_CYCLES × _health_check_interval`（下限 `MIN_AGE_SEC` 防发布/消费节拍差）＝发布
   循环自己停了，旧快照不能继续替账户占用作证。
3. 空快照 `{}` 是**有效**证据（本轮确认无外部占用），与「没看过」必须可区分，否则
   手动仓清零的那一刻又会退回恒 fail-closed。
4. 取数顺序与账户级汇总一致（`margin` 优先、`imr` 兜底），否则「账户 used」与「外部桶」
   用的不是同一个数，对账差就成了取数口径差。

属性契约（挂在宿主 `AdaptiveController` 上，由本模块读写）：
`_manual_margin_snapshot: Optional[Dict[str, float]]`、`_manual_margin_snapshot_at: float`。
"""
from __future__ import annotations

import time
from typing import Dict, Optional

from kernel.numeric import safe_float

# 新鲜度：一致性检查每 `_health_check_interval`（实盘 60s）发布一次，连续 3 轮没刷新
# 就当作发布循环停了；下限 120s 防抖，避免节拍差把刚发布的快照误废。
STALE_CYCLES = 3.0
MIN_AGE_SEC = 120.0

SNAPSHOT_ATTR = "_manual_margin_snapshot"
SNAPSHOT_TS_ATTR = "_manual_margin_snapshot_at"


def exchange_position_margin(position: object) -> float:
    """从交易所持仓快照取保证金占用：`margin` 优先、`imr` 兜底（cross 模式 margin 常为空）。"""
    for field in ("margin", "imr"):
        value = position.get(field) if isinstance(position, dict) else getattr(position, field, None)
        if value is not None and value != "":
            margin = safe_float(value)
            if margin > 0:
                return margin
    return 0.0


def publish_manual_margin_snapshot(owner: object, manual_margin: Optional[Dict[str, float]]) -> None:
    """发布本轮快照（空 dict 也是结论＝本轮确认无外部占用）。"""
    setattr(owner, SNAPSHOT_ATTR, dict(manual_margin or {}))
    setattr(owner, SNAPSHOT_TS_ATTR, time.time())


def invalidate_manual_margin_snapshot(owner: object) -> None:
    """作废快照：看不见交易所持仓就没有资格解释账户占用，沿用旧值是伪造证据。"""
    setattr(owner, SNAPSHOT_ATTR, None)
    setattr(owner, SNAPSHOT_TS_ATTR, 0.0)


def manual_margin_snapshot_age(owner: object) -> Optional[float]:
    """快照年龄（秒）；从未发布或发布时刻不合法 ⇒ None（＝不可用，与"0 键"区分开）。"""
    if not isinstance(getattr(owner, SNAPSHOT_ATTR, None), dict):
        return None
    published_at = safe_float(getattr(owner, SNAPSHOT_TS_ATTR, 0.0))
    if published_at <= 0:
        return None
    return max(0.0, time.time() - published_at)


def fresh_manual_margin_snapshot(owner: object) -> Optional[Dict[str, float]]:
    """只有「刚看过交易所持仓、且没过期」的快照才参与对账；否则 None ⇒ 继续 fail-closed。"""
    age = manual_margin_snapshot_age(owner)
    if age is None:
        return None
    interval = max(1.0, safe_float(getattr(owner, "_health_check_interval", 60.0), 60.0))
    if age > max(MIN_AGE_SEC, STALE_CYCLES * interval):
        return None
    return dict(getattr(owner, SNAPSHOT_ATTR, None) or {})


def manual_margin_snapshot_note(owner: object) -> str:
    """把「外部桶为什么解释得了/解释不了这笔占用」写进日志，让每次 fail-closed 可证伪。"""
    age = manual_margin_snapshot_age(owner)
    if age is None:
        return "manual snapshot=never published"
    keys = len(getattr(owner, SNAPSHOT_ATTR, None) or {})
    return f"manual snapshot={keys} key(s) age={age:.0f}s"
