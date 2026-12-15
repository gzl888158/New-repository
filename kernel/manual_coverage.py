"""r179 P1-c: 手动豁免仓裸口覆盖判定（纯函数、零 I/O；只读，绝不自动补挂）。

口径与 `scripts/ops/_probe_trigger_distance.py` 一致：
- 受保护 symbol 的交易所持仓：`pos_sz = abs(pos)`，方向走 `normalize_side` 归一；
- SL 订单 = `slTriggerPx > 0` 的条件单（与探针同口径；TP/SL 同单也只计 SL 侧）；
- move_stop 订单 = `ordType ∈ {move_order_stop, move_stop}` 或 `callbackRatio > 0`
  （OKX pending 接口的实际枚举是 `move_order_stop`，`move_stop` 仅作内部/旧别名兼容）；
- 同向过滤：订单 `posSide ∈ {long, short}` 须等于持仓方向；否则看订单 `side`
  （持仓 short ⇔ 订单 buy；持仓 long ⇔ 订单 sell）；两者皆缺按探针宽口径计入；
- `sl_cov = Σ 同向 SL/move_stop 的 sz`；`uncovered = max(0, pos_sz − sl_cov)`；
- 仅 `uncovered > EPS` 才输出 gap 行（升序按 symbol）。读不到/类型不符 ⇒ 空结果。
"""
from typing import Any, Dict, List, Mapping

from kernel.manual_override_scope import protected_symbols
from kernel.position_scope import normalize_side

EPS = 1e-8
_POS_SIDES = ("long", "short")
_ORDER_SIDES = ("buy", "sell")


def _f(x: Any) -> float:
    try:
        return float(x or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _is_stop_order(order: Mapping) -> bool:
    """SL 或 move_stop（按探针口径：slTriggerPx 数值 >0 即计 SL 侧）。"""
    ord_type = str(order.get("ordType") or "").strip().lower()
    if ord_type in ("move_order_stop", "move_stop") or _f(order.get("callbackRatio")) > 0:
        return True
    return _f(order.get("slTriggerPx")) > 0


def _same_direction(order: Mapping, pos_side: str) -> bool:
    """订单是否与持仓同向（保护该仓的平仓侧）。两者皆缺 ⇒ 宽计 True。"""
    o_pos_side = str(order.get("posSide") or "").strip().lower()
    if o_pos_side in _POS_SIDES:
        return o_pos_side == pos_side
    o_side = str(order.get("side") or "").strip().lower()
    if o_side in _ORDER_SIDES:
        return (pos_side == "short" and o_side == "buy") or (
            pos_side == "long" and o_side == "sell")
    return True


def coverage_gaps(positions: Any, algo_orders: Any) -> List[Dict[str, Any]]:
    """返回受保护 symbol 中 SL/move_stop 覆盖不足的持仓裸口行（按 symbol 升序）。

    每行：{symbol, side, pos_sz, sl_cov, uncovered, mark_px, liq_px, avg_px}。
    `algo_orders` 应为 conditional + move_stop 合并后的原始交易所行。
    """
    protected = protected_symbols()
    if not protected or not positions:
        return []
    orders = [o for o in (algo_orders or ()) if isinstance(o, Mapping)]
    gaps: List[Dict[str, Any]] = []
    for p in positions:
        if not isinstance(p, Mapping):
            continue
        inst = str(p.get("instId") or p.get("symbol") or "").strip()
        if not inst or inst not in protected:
            continue
        raw_pos = _f(p.get("pos", p.get("quantity")))
        pos_sz = abs(raw_pos)
        if pos_sz <= EPS:
            continue
        pos_side = normalize_side(p.get("posSide") or p.get("side"), raw_pos, inst)
        sl_cov = 0.0
        for o in orders:
            o_inst = str(o.get("instId") or o.get("symbol") or "").strip()
            if o_inst != inst or not _is_stop_order(o) or not _same_direction(o, pos_side):
                continue
            sz = _f(o.get("sz"))
            if sz > 0:
                sl_cov += sz
        uncovered = max(0.0, pos_sz - sl_cov)
        if uncovered <= EPS:
            continue
        gaps.append({
            "symbol": inst,
            "side": pos_side,
            "pos_sz": round(pos_sz, 8),
            "sl_cov": round(sl_cov, 8),
            "uncovered": round(uncovered, 8),
            "mark_px": _f(p.get("markPx")),
            "liq_px": _f(p.get("liqPx")),
            "avg_px": _f(p.get("avgPx")),
        })
    gaps.sort(key=lambda g: g["symbol"])
    return gaps
