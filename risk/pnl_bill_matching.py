"""OKX 账单平仓语义解析（net_mode / long_short_mode 双口径）。

net_mode 实测 subType=1/2，同一 side 既可能平仓也可能开仓，故仅在 pnl≠0 时用 side
反向推断被平方向（sell 平多 / buy 平空）；pnl=0 只认 subType 平仓白名单，方向不明返回 None。
"""
import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

TIME_BUFFER = timedelta(seconds=60)
CLOSE_LONG_SUBTYPES = frozenset({5, 100, 104, 112})   # 平多/强减/强平/交割
CLOSE_SHORT_SUBTYPES = frozenset({6, 101, 105, 113})  # 平空/强减/强平/交割
Candidate = Tuple[str, str, datetime, float, float, float, float]


def finite(value: Any, default: float = 0.0) -> float:
    """安全数值转换：None/非法字符串/NaN/Inf 统一回退到 default。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(f) or math.isinf(f) else f


def resolve_close_side(bill: Dict[str, Any], pnl: float) -> Optional[str]:
    """返回账单平掉的持仓方向；非平仓或无法判定返回 None。
    posSide=long/short 时成交须与持仓方向相反（同向为开仓）；仅 pnl≠0 才用反向成交推断
    sell→平多、buy→平空；pnl=0 无法区分平价平仓与开仓，只认 subType 平仓白名单。"""
    side = str(bill.get("side") or "").strip().lower()
    pos_side = str(bill.get("posSide") or "").strip().lower()
    try:
        subtype = int(bill.get("subType") or 0)
    except (TypeError, ValueError):
        subtype = 0
    if pos_side in ("long", "short") and side:
        if side == "sell" and pos_side == "long":
            return "long"
        return "short" if side == "buy" and pos_side == "short" else None
    if pnl != 0 and side in ("sell", "buy"):
        return "long" if side == "sell" else "short"
    # pnl=0 无法区分平价平仓与开仓(net_mode 同为 subType 1/2)，仅白名单 subType 纳入
    if subtype in CLOSE_LONG_SUBTYPES:
        return "long"
    return "short" if subtype in CLOSE_SHORT_SUBTYPES else None


def _parse_ts(ts: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(ts) / 1000) if ts else None
    except (TypeError, ValueError, OverflowError):
        return None


def build_bill_candidates(okx_bills: Sequence[Dict[str, Any]]) -> List[Candidate]:
    """把交易账单转成平仓候选；pnl=fee=0（无入账价值）或方向不明的账单丢弃。"""
    out: List[Candidate] = []
    for bill in okx_bills or []:
        if not isinstance(bill, dict):
            continue
        pnl = finite(bill.get("pnl", "0") or 0, 0.0)
        fee = finite(bill.get("fee", "0") or 0, 0.0)
        close_side = resolve_close_side(bill, pnl)
        dt = _parse_ts(bill.get("ts"))
        if close_side is None or dt is None or (pnl == 0 and fee == 0):
            continue
        out.append((bill.get("instId", ""), close_side, dt, pnl, fee,
                    finite(bill.get("fillPx", "0") or 0, 0.0),
                    abs(finite(bill.get("sz", "0") or 0, 0.0))))
    return out


def match_bills(candidates: Sequence[Candidate], consumed: set, symbol: str, rec_side: str,
                lower: Optional[datetime], upper: datetime) -> Tuple[List[int], Optional[str]]:
    """时间窗内匹配同标的、同被平方向且未消费的账单；返回 (索引, 未匹配原因)。"""
    matched = []
    opposite = False
    for idx, (inst_id, close_side, b_dt, *_rest) in enumerate(candidates):
        if inst_id != symbol or (lower and b_dt < lower) or b_dt > upper:
            continue
        if close_side != rec_side:
            opposite = True
        elif idx not in consumed:
            matched.append(idx)
    if matched:
        return matched, None
    return [], "direction_mismatch" if opposite else "no_bill_in_window"


def build_updates(rec: Dict[str, Any], candidates: Sequence[Candidate],
                  indices: List[int]) -> Tuple[Dict[str, Any], float, float, float, int]:
    """聚合匹配账单生成回填字段；返回 (updates, 毛pnl, 总fee, 加权fillPx, 账单数)。"""
    total_pnl = sum(candidates[i][3] for i in indices)
    total_fee = sum(candidates[i][4] for i in indices)
    total_sz = sum(candidates[i][6] for i in indices)
    close_dt = max(candidates[i][2] for i in indices)
    px = (sum(candidates[i][5] * candidates[i][6] for i in indices) / total_sz
          if total_sz > 0 else candidates[indices[-1]][5])
    # 净额口径：bill.pnl 为毛盈亏，fee 带符号，net = pnl + fee
    updates: Dict[str, Any] = {"pnl": total_pnl + total_fee, "close_time": close_dt.isoformat(sep=" ")}
    if px > 0:
        updates["filled_price"] = px
    if abs(total_fee) > 0:
        updates["fees"] = abs(total_fee)
    if not rec.get("margin"):
        try:
            entry_px, qty, lev = (float(rec.get(k) or 0) for k in ("price", "quantity", "leverage"))
            if entry_px > 0 and qty > 0 and lev > 0:
                updates["margin"] = entry_px * qty / lev
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    if (rec.get("exit_reason") or "").strip() in ("ghost_close", "ghost_cleanup", "reconciled", ""):
        updates["exit_reason"] = "recovered_close"
    return updates, total_pnl, total_fee, px, len(indices)


def summarize_unmatched(failures: Dict[str, int]) -> str:
    """失败分类聚合成单行文本，避免逐条刷日志。"""
    return ", ".join(f"{k}={v}" for k, v in sorted(failures.items()) if v)
