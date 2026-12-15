"""r179 P1-b: 手动豁免表与策略持仓台账的所有权冲突判定（纯函数、零 I/O）。

判定口径：台账行 status ∈ {open, active} 且 strategy_name 非空（真实策略声称所有权），
且由 `position_key(symbol, side, quantity)` 拼出的键命中豁免表键集合 ⇒ 冲突键。
同一仓同时被「策略账本」与「手动白名单」声称时，系统不自动择边，只把冲突键交人工裁决。
"""
from typing import Any, Iterable, List, Mapping

from kernel.position_scope import position_key

ACTIVE_STATUSES = frozenset({"open", "active"})


def _iter_rows(book_rows: Any):
    if isinstance(book_rows, Mapping):
        for fallback, row in book_rows.items():
            yield str(fallback or ""), row
    elif isinstance(book_rows, (list, tuple)):
        for row in book_rows:
            yield "", row


def ownership_conflicts(protected_keys: Iterable[str], book_rows: Any) -> List[str]:
    """返回同时被豁免表与策略台账声称所有权的持仓键（升序、去重）。

    - protected_keys：豁免表键集合（`SYMBOL:long/short`，来自 executor 内存表或登记文件）；
    - book_rows：`position_state.json["positions"]`（dict 或行列表）；读不到/类型不符 ⇒ []。
    - 台账行 status 非 open/active、strategy_name 为空、或缺 symbol 的行不计入冲突。
    """
    keys = {str(k) for k in (protected_keys or ()) if str(k)}
    if not keys or not book_rows:
        return []
    hits = set()
    for fallback, row in _iter_rows(book_rows):
        if not isinstance(row, Mapping):
            continue
        status = str(row.get("status") or "").strip().lower()
        strategy = str(row.get("strategy_name") or "").strip()
        if status not in ACTIVE_STATUSES or not strategy:
            continue
        symbol = str(row.get("symbol") or row.get("instId") or "").strip()
        if symbol:
            side = row.get("side") or row.get("posSide") or ""
            qty = row.get("quantity", row.get("pos", 0))
            key = position_key(symbol, side, qty)
        else:
            key = fallback
        if key in keys:
            hits.add(key)
    return sorted(hits)
