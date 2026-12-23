"""OKX 账单平仓语义解析（net_mode / long_short_mode 双口径）。

net_mode 实测 subType=1/2 是**下单方向**（1=buy、2=sell），不是持仓方向：故仅在 pnl≠0 时
用 side 反向推断被平方向（sell 平多 / buy 平空）；pnl=0 只认 subType 平仓白名单，方向不明返回 None。
部分账户 type=2 账单完全不下发 side/posSide（实测 200/200 缺失），此时 subType 仍是下单方向，
同样只能靠 pnl≠0 判定平仓、再按「反向成交」还原被平方向。
"""
import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

TIME_BUFFER = timedelta(seconds=60)
# 单笔账单相对记录张数的过冲上限：sz > target×3 + 0.05 张即视为「别人的整仓平仓」，不得整笔认领。
# 实盘 2026-12-05/06 两笔 ETH：跟单平仓账单分别是记录张数的 253 倍 / 151 倍，被整笔吸进引擎
# 账本，虚增已实现 +9.64 USDT（见 r120）。换算失败 target=None 时不设上限，保持旧 fail-open。
BILL_OVERSHOOT_FACTOR = 3.0
BILL_OVERSHOOT_ABS = 0.05
CLOSE_LONG_SUBTYPES = frozenset({5, 100, 104, 112})   # 平多/强减/强平/交割
CLOSE_SHORT_SUBTYPES = frozenset({6, 101, 105, 113})  # 平空/强减/强平/交割
# 无 side/posSide 字段时 subType 仍是下单方向：buy(1) 平空、sell(2) 平多。
# 依据：与权威 trades 流水按 symbol+真实 exit_time ±120s 匹配 80 条，long↔2 = 33、short↔1 = 45，
# 反向各仅 1 条。
ORDER_SIDE_SUBTYPES = {1: "short", 2: "long"}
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
    if subtype in CLOSE_SHORT_SUBTYPES:
        return "short"
    # 账单连 side/posSide 都不下发时（实测部分账户 100% 缺失），subType 依旧是下单方向，
    # 而开仓同为 1/2：唯有 pnl≠0 能确认这是平仓，此时按「反向成交」还原被平方向。
    if pnl != 0:
        return ORDER_SIDE_SUBTYPES.get(subtype)
    return None


def _parse_ts(ts: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(ts) / 1000) if ts else None
    except (TypeError, ValueError, OverflowError):
        return None


def build_bill_candidates_with_raw(okx_bills: Sequence[Dict[str, Any]]) -> List[Any]:
    """r228：与 build_bill_candidates 同口径，但候选尾部携带原始 bill（供 ledger 唯一键/
    ordId 跨路径去重）。前 7 项与原 Candidate 完全一致，旧调用方按下标读取不受影响。"""
    out: List[Any] = []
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
                    finite(bill.get("px", "0") or 0, 0.0),
                    abs(finite(bill.get("sz", "0") or 0, 0.0)), bill))
    return out


def build_bill_candidates(okx_bills: Sequence[Dict[str, Any]]) -> List[Candidate]:
    """把交易账单转成平仓候选；pnl=fee=0（无入账价值）或方向不明的账单丢弃。"""
    return [c[:7] for c in build_bill_candidates_with_raw(okx_bills)]


def contracts_per_coin(okx_client: Any, symbol: str) -> float:
    """1 币对应的合约张数（ctVal 倒数）；client 缺失或换算失败返回 0.0。

    账单 sz 记张数、trade_records.quantity 记币数，不换算就没法比较大小。调用方拿到 0.0
    时应视为「不设认领上限」退化为窗口内全收，而不是把上限当成 0。
    可能触发 instrument REST，async 侧须用 asyncio.to_thread 包裹。
    """
    try:
        return float(okx_client.coin_to_contracts(symbol, 1.0) or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _take_to_size(candidates: Sequence[Candidate], indices: List[int],
                  target_sz: float, ref: datetime) -> List[int]:
    """按离 ref 由近及远累加账单，张数覆盖 target_sz 即停（至少一笔，窗口内全不够则全收）。

    单笔 sz 超过 target×3+0.05 张的账单直接跳过：它是同一标的上的外部整仓（跟单/手动）
    平仓，整笔认领会把别人的盈亏写进本记录（r120 两笔 ETH 实测 151×/253×）。全部被跳
    过时返回空列表，调用方按「无法归因」处理，而不是退化为认领任意一笔。
    """
    limit = target_sz * BILL_OVERSHOOT_FACTOR + BILL_OVERSHOOT_ABS
    picked: List[int] = []
    total = 0.0
    for idx in sorted(indices, key=lambda i: (abs((candidates[i][2] - ref).total_seconds()),
                                              candidates[i][2])):
        if candidates[idx][6] > limit:
            continue
        picked.append(idx)
        total += candidates[idx][6]
        if total >= target_sz:
            break
    return picked


def match_bills(candidates: Sequence[Candidate], consumed: set, symbol: str, rec_side: str,
                lower: Optional[datetime], upper: datetime,
                target_sz: Optional[float] = None,
                anchor: Optional[datetime] = None) -> Tuple[List[int], Optional[str]]:
    """时间窗内匹配同标的、同被平方向且未消费的账单；返回 (索引, 未匹配原因)。

    target_sz（张数）给定时只领走自己那部分平仓量：从离 anchor（默认 upper）最近的账单
    开始累加，达到 target_sz 即停，余下的留给同组下一条记录；单笔远超 target_sz 的账单
    视为外部整仓平仓而跳过（超限时返回 bill_size_mismatch）。不给 target 则窗口内全收。
    """
    matched = []
    opposite = False
    for idx, (inst_id, close_side, b_dt, *_rest) in enumerate(candidates):
        if inst_id != symbol or (lower and b_dt < lower) or b_dt > upper:
            continue
        if close_side != rec_side:
            opposite = True
        elif idx not in consumed:
            matched.append(idx)
    if not matched:
        return [], "direction_mismatch" if opposite else "no_bill_in_window"
    if not target_sz or target_sz <= 0:
        return matched, None
    picked = _take_to_size(candidates, matched, target_sz, anchor or upper)
    if not picked:
        return [], "bill_size_mismatch"
    return picked, None


def build_updates(rec: Dict[str, Any], candidates: Sequence[Candidate],
                  indices: List[int]) -> Tuple[Dict[str, Any], float, float, float, int]:
    """聚合匹配账单生成回填字段；返回 (updates, 毛pnl, 总fee, 加权成交价px, 账单数)。"""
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
    # P0-2: 回填滑点/点差成本（entry vs fill price 差额 × 数量）
    try:
        entry_px = float(rec.get("price", 0) or 0)
        qty = float(rec.get("quantity", 0) or 0)
        if entry_px > 0 and px > 0 and qty > 0:
            updates["slippage_cost"] = abs(entry_px - px) * qty
    except (TypeError, ValueError):
        pass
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
