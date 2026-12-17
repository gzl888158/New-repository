"""#409/#396 签字的信号阶段资金闸：统一仓位之后的策略帽钳制、最小名义额预检与漏斗拒绝。

从 `services/signal_processor` 抽出（复杂度冻结门禁：新逻辑进新文件）。
`_process_signal` 的顺序不变：统一仓位仍在 RiskGate 之前收敛数量，策略帽紧随其后。
"""
import asyncio
from typing import Any, Callable, Dict

from loguru import logger

from kernel.independent_lane import is_independent_lane_strategy
from utils.helpers import safe_float


async def enforce_strategy_cap(signal_dict: Dict[str, Any], *, executor,
                               reject: Callable[..., Any],
                               is_close_sig: bool = False) -> bool:
    """#409-B：策略帽在统一仓位之后仍约束最终数量，并挡住「注定被拒」的单。

    实盘 12:08：策略 `_trigger_grid_order` 已把 ETH-USDT 压到 0.82 USDT，统一仓位提供者
    却覆盖成 6.41 并成交——策略帽在现货信号路径上只是名义值。此处按信号携带的
    `max_notional_usdt` 钳制数量；帽 < 执行器同一把尺（`_get_min_notional`）的最小名义额时
    在写 INIT 之前拒绝（#395：不让注定被拒的信号烧订单槽）。

    #396：开仓信号（`is_close_sig=False`）在写 INIT 之前就按执行器**同一把尺**比对
    `quantity * price`（执行器 `_validate_quantity_and_notional` 的同式同源，
    尺子含 5.0 硬下限）；低于则落 `execution_gate/below_min_notional_at_signal`。
    执行器对开仓的判据是 `notional = quantity * price`（未取整数量，同一输入），
    故此处不可能误杀执行器会放行的单；平仓信号不设下限（与执行器一致），
    尺子不可得＝fail-open 保持原行为（执行器仍会兜底）。
    返回 False＝已拒（死信+漏斗已落）；数量/价格无效＝行为不变。
    """
    price = safe_float(signal_dict.get("price"), 0.0)
    qty = safe_float(signal_dict.get("quantity"), 0.0)
    if price <= 0 or qty <= 0:
        return True
    cap = safe_float(signal_dict.get("max_notional_usdt"), 0.0)
    min_notional = 0.0
    if cap > 0 or not is_close_sig:
        try:
            min_notional = float(await asyncio.to_thread(
                executor._get_min_notional,
                signal_dict.get("symbol", ""), price,
                str(signal_dict.get("strategy_name", "") or ""),
            ))
        except Exception as e:
            logger.debug(f"min-notional ruler unavailable (fail-open): {e}")
    if cap > 0 and min_notional > 0 and cap < min_notional:
        reason = f"strategy_cap_below_min_notional: cap {cap:.2f} < min {min_notional:.2f}"
        reject(signal_dict, reason, layer="execution_gate",
               reason_code="strategy_cap_below_min_notional")
        return False
    if cap > 0 and qty * price > cap:
        signal_dict["quantity"] = cap / price
        logger.debug(
            f"Strategy cap clamp: {signal_dict.get('symbol', '')} "
            f"qty {qty:.6f} -> {cap / price:.6f} (cap {cap:.2f} USDT)"
        )
    if not is_close_sig and min_notional > 0:
        final_qty = safe_float(signal_dict.get("quantity"), 0.0)
        notional = final_qty * price
        if notional < min_notional:
            reason = f"below_min_notional_at_signal: notional {notional:.2f} < min {min_notional:.2f}"
            reject(signal_dict, reason, layer="execution_gate",
                   reason_code="below_min_notional_at_signal")
            return False
    return True


async def apply_signal_sizing(signal_dict: Dict[str, Any], *, is_close_sig: bool,
                              provider, executor, reject: Callable[..., Any], config=None) -> bool:
    """统一自适应仓位计算（开仓信号）＋策略帽＋信号阶段最小名义额预检（#396）。

    统一仓位必须在 RiskGate 之前执行：让风控基于收敛后的仓位判断，否则 trend 等原始大
    qty 信号会被「单币种仓位超限/可用保证金不足」误拦。仅开仓信号参与；平仓/减仓/止损
    止盈保持策略原 quantity。fail-open：provider 未注入/计算失败/返回 None 时保持原 quantity。
    r186：独立高杠杆短线通道（config 判据）走模式自有 sizing，跳过统一仓位器保持原 quantity。
    返回 False＝已被策略帽或最小名义额预检拒绝（#396）。
    """
    lane_owned = is_independent_lane_strategy(config, signal_dict.get("strategy_name", ""))
    if not is_close_sig and provider is not None and not lane_owned:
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
    return await enforce_strategy_cap(signal_dict, executor=executor, reject=reject,
                                      is_close_sig=is_close_sig)