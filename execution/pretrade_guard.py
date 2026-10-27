"""#11 开仓前陈旧信号重验（纯逻辑，零三方依赖，便于单测与冻结纪律）。

背景：信号在策略层按当时盘口生成，进入执行链后需穿过排队、set_leverage、
ticker 预取等串行环节（生产实测 p50 4.2s / p90 13.3s）。山寨币此期间价格常
移动 0.58%-1.34%，而 grid 边际盈亏平衡成本仅约 0.14%——信号入场理由（网格
价位/均值回归空间）已消失。重验在拿到最新盘口价后、后续昂贵门禁（波动率/
成本/智能体）之前执行：漂移超阈即拒，绝不追价。
"""
from typing import Optional


def signal_price_drift(signal_price: float, current_price: float) -> Optional[float]:
    """信号价 → 最新盘口价的绝对漂移比例；输入非法返回 None。

    多空对称：无论做多做空，价格已离开信号价位都意味着预期空间被走掉，
    故用绝对偏差，不做方向调整。
    """
    try:
        sp = float(signal_price)
        cp = float(current_price)
    except (TypeError, ValueError):
        return None
    if not (sp > 0 and cp > 0):
        # nan 比较均为 False，本写法对 nan/0/负值统一拦截
        return None
    drift = abs(cp - sp) / sp
    if drift != drift:  # 极端情况下残留 NaN 自检
        return None
    return drift


def stale_drift_if_reject(
    signal_price: float,
    current_price: float,
    *,
    is_close_signal: bool,
    max_drift: float,
) -> Optional[float]:
    """陈旧判定：返回漂移值表示应拒绝开仓；None 表示放行。

    - 平仓/止损/减仓 fail-open（风控动作永不被本检查阻塞）；
    - max_drift<=0 表示禁用；
    - 漂移恰等阈值时放行，仅严格超限才拒，避免边界抖动。
    """
    if is_close_signal or max_drift <= 0:
        return None
    drift = signal_price_drift(signal_price, current_price)
    if drift is None or drift <= max_drift:
        return None
    return drift


def post_only_crossed(price: float, direction: str, bid: float, ask: float) -> bool:
    """#16 post_only 盘口穿越检测：挂单价已对穿到 taker 侧（报出即被 OKX 秒撤）。

    生产实据（2026-10-11）：SOL post_only 卖单挂 ask=109.78，执行链 10s 后报单，
    期间行情上穿，报出 3.5s 即 state=canceled，0 成交。报单前用最新 bid/ask 重验：
    - 卖/空：price <= bid（对手买一已高于挂价，必立即成交）→ 穿越
    - 买/多：price >= ask → 穿越
    任何输入非法（None/0/负/nan）fail-open 返回 False，不阻塞下单。
    """
    try:
        p = float(price)
        b = float(bid)
        a = float(ask)
    except (TypeError, ValueError):
        return False
    if not (p > 0 and b > 0 and a > 0):
        return False  # nan/0/负统一放行（nan 比较为 False，此处显式拦截）
    d = str(direction or "").lower()
    if d in ("short", "sell"):
        return p <= b
    if d in ("long", "buy"):
        return p >= a
    return False


def requote_post_only(price: float, direction: str, bid: float, ask: float) -> Optional[float]:
    """#16 穿越则返回应重挂的最新 maker 价（卖→ask / 买→bid）；未穿越返回 None。

    执行器只需 5 行插桩，避免在已冻结的 _execute_order_impl 内继续堆逻辑。
    """
    if not post_only_crossed(price, direction, bid, ask):
        return None
    return ask if str(direction or "").lower() in ("short", "sell") else bid
