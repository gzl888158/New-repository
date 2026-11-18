"""利润锁链路的旁路判定（把「止损侧追踪态探测 + 长线底仓判定」移出调度器巨石文件）。

`RiskMonitorMixin._check_trailing_take_profit` 已接近复杂度软上限，任何新增内联逻辑都会
把它推成新的超长函数。本模块把三处纯探测/判定收敛成可独立测试的自由函数，调度器循环里
只保留单行调用；三个函数都自带 fail-open，探测失败绝不改变原有的落袋/止损动作幅度。
"""
from __future__ import annotations

from typing import Any, Optional, Tuple

from loguru import logger

from services.long_hold_guard import (
    SCOPE_PROFIT_LOCK,
    HoldVerdict,
    get_long_hold_guard,
    persist_core_floors,
    release_verdict,
)


def probe_sl_trailing(order_executor: Any, symbol: str) -> Tuple[bool, float]:
    """S4 止损优先仲裁的前置探测：保命移动止损是否已进入 trailing 态、当前止损价多少。

    只有当 SL 追踪止损比利润锁追踪触发价更紧时才让位，避免同一仓位被两个信号重复平仓；
    查询失败按「未激活」返回 (False, 0.0)，即利润锁照常执行原动作（fail-open）。
    """
    if order_executor is None:
        return False, 0.0
    active = False
    stop_price = 0.0
    try:
        checker = getattr(order_executor, "is_stop_loss_trailing_active", None)
        if callable(checker):
            active = bool(checker(symbol))
        if active:
            reader = getattr(order_executor, "get_sl_trailing_stop_price", None)
            if callable(reader):
                stop_price = float(reader(symbol) or 0.0)
    except Exception as exc:
        logger.debug(f"Failed to query SL trailing state for {symbol}: {exc}")
        return False, 0.0
    return active, stop_price


async def probe_volatility_pct(order_executor: Any, symbol: str, mark_price: float) -> float:
    """波动自适应探测：ATR/价格，用于把落袋梯度缩放到该标的的真实波动幅度。

    查询失败返回 0.0，即「未知波动」，利润锁按 1.0 倍基准阈值执行（fail-open，不会因为
    ATR 取不到而改变动作幅度）。
    """
    if order_executor is None:
        return 0.0
    try:
        atr = await order_executor.get_cached_atr(symbol)
        return float(atr) / mark_price if atr and mark_price > 0 else 0.0
    except Exception as exc:
        logger.debug(f"ATR unavailable for profit lock {symbol}: {exc}")
        return 0.0


def hold_verdict(
    engine: Any,
    config: Any,
    symbol: str,
    pos_side: str,
    pnl_pct: float,
    requested_ratio: float,
    position_size: float,
) -> HoldVerdict:
    """利润锁强制落袋前的趋势底仓判定（长线持仓深化）。

    只压制「强上升趋势 + 浮盈多头」的整仓/超额落袋，并按持仓实际规模守住底仓下限
    （同一笔仓不会被逐轮减半蚕食）；趋势明细取自 `market_regime_engine`（与 spot_grid、
    网格同一口径），引擎缺失或任何异常一律按原请求比例放行——绝不因数据问题把盈利仓
    锁死在场上，也绝不把部分落袋放大成整仓。
    """
    try:
        detail: Optional[Any] = None
        regime: Optional[Any] = None
        if engine is not None:
            getter = getattr(engine, "get_symbol_trend_detail", None)
            if callable(getter):
                detail = getter(symbol)
            regime_getter = getattr(engine, "get_symbol_regime", None)
            if callable(regime_getter):
                regime = regime_getter(symbol)
        guard = get_long_hold_guard(config)
        verdict = guard.verdict(
            symbol, trend_detail=detail, regime=regime, pnl_pct=pnl_pct,
            requested_ratio=requested_ratio, scope=SCOPE_PROFIT_LOCK,
            position_side=pos_side, position_size=position_size,
        )
        guard.log_verdict(verdict, context=f"{pos_side} pnl={pnl_pct:.2%}")
        return verdict
    except Exception as exc:
        logger.debug(f"[LONG_HOLD] profit lock verdict failed for {symbol}: {exc}, releasing")
        return release_verdict(requested_ratio, symbol=symbol, scope=SCOPE_PROFIT_LOCK,
                               reason="bridge_error")


def prune_core_floors(config: Any, active_keys: set) -> None:
    """底仓下限只跟随现存持仓：残留会把平掉后回补的新仓误判成「已守住」。

    prune 之后顺手落库（#55）：这是调度器每轮都走的唯一收口点，且 store 做内容去重，
    下限没变就零写入，不给事件循环增加周期性 I/O。
    """
    try:
        get_long_hold_guard(config).prune(active_keys)
        persist_core_floors(config, active_keys)
    except Exception as exc:
        logger.debug(f"[LONG_HOLD] core floor prune failed: {exc}")
