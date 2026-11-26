"""#409 签字的信号阶段资金闸：统一仓位之后的策略帽钳制与漏斗拒绝。

从 `services/signal_processor` 抽出（复杂度冻结门禁：新逻辑进新文件）。
`_process_signal` 的顺序不变：统一仓位仍在 RiskGate 之前收敛数量，策略帽紧随其后。
"""
import asyncio
from typing import Any, Callable, Dict

from loguru import logger

from utils.helpers import safe_float


async def enforce_strategy_cap(signal_dict: Dict[str, Any], *, executor,
                               reject: Callable[..., Any]) -> bool:
    """#409-B：策略帽在统一仓位之后仍约束最终数量，并挡住「注定被拒」的单。

    实盘 12:08：策略 `_trigger_grid_order` 已把 ETH-USDT 压到 0.82 USDT，统一仓位提供者
    却覆盖成 6.41 并成交——策略帽在现货信号路径上只是名义值。此处按信号携带的
    `max_notional_usdt` 钳制数量；帽 < 执行器同一把尺（`_get_min_notional`）的最小名义额时
    在写 INIT 之前拒绝（#395：不让注定被拒的信号烧订单槽）。
    返回 False＝已拒（死信+漏斗已落）；未携带帽或数量/价格无效＝行为不变。
    """
    cap = safe_float(signal_dict.get("max_notional_usdt"), 0.0)
    if cap <= 0:
        return True
    price = safe_float(signal_dict.get("price"), 0.0)
    qty = safe_float(signal_dict.get("quantity"), 0.0)
    if price <= 0 or qty <= 0:
        return True
    min_notional = 0.0
    try:
        min_notional = float(await asyncio.to_thread(
            executor._get_min_notional,
            signal_dict.get("symbol", ""), price,
            str(signal_dict.get("strategy_name", "") or ""),
        ))
    except Exception as e:
        logger.debug(f"strategy cap ruler unavailable (fail-open): {e}")
    if min_notional > 0 and cap < min_notional:
        reason = f"strategy_cap_below_min_notional: cap {cap:.2f} < min {min_notional:.2f}"
        reject(signal_dict, reason, layer="execution_gate",
               reason_code="strategy_cap_below_min_notional")
        return False
    if qty * price > cap:
        signal_dict["quantity"] = cap / price
        logger.debug(
            f"Strategy cap clamp: {signal_dict.get('symbol', '')} "
            f"qty {qty:.6f} -> {cap / price:.6f} (cap {cap:.2f} USDT)"
        )
    return True


async def apply_signal_sizing(signal_dict: Dict[str, Any], *, is_close_sig: bool,
                              provider, executor, reject: Callable[..., Any]) -> bool:
    """统一自适应仓位计算（开仓信号）＋策略帽。返回 False＝已被策略帽拒绝。

    统一仓位必须在 RiskGate 之前执行：让风控基于收敛后的仓位判断，否则 trend 等原始大
    qty 信号会被「单币种仓位超限/可用保证金不足」误拦。仅开仓信号参与；平仓/减仓/止损
    止盈保持策略原 quantity。fail-open：provider 未注入/计算失败/返回 None 时保持原 quantity。
    """
    if not is_close_sig and provider is not None:
        try:
            unified_qty = provider(signal_dict)
            if unified_qty is not None and safe_float(unified_qty, 0.0) > 0:
                old_qty = safe_float(signal_dict.get("quantity"), 0.0)
                signal_dict["quantity"] = safe_float(unified_qty, 0.0)
                signal_dict["position_sizing"] = "unified"
                logger.debug(
                    f"Unified position sizing: {signal_dict.get('symbol', '')} "
                    f"{signal_dict.get('strategy_name', signal_dict.get('strategy', ''))} "
                    f"qty {old_qty:.6f} -> {safe_float(unified_qty, 0.0):.6f}"
                )
        except Exception as e:
            logger.debug(f"Unified position sizing error (fail-open, keep original): {e}")
    return await enforce_strategy_cap(signal_dict, executor=executor, reject=reject)