"""成本前置期望门槛：把「期望 <1.5×成本」从告警升级为开仓阻断（r144 / B3-P4）。

背景（r134 §4 P4，30d live 复算）：
- 成本/毛利 88.3%（全部区间 44.1%），期望长期覆盖不住已实现往返成本；
- SL 出场中 80%（16/20）「从未先盈利」，追价入场在付完滑点后没有剩余空间。
判定数据与 `min_tp_cost_mult` 同源：`core.roundtrip_cost` 的已实现往返成本
（手续费+滑点+价差+资金费，p90 口径）与 14d 中位净期望（状态量短窗）。

三档动作（阈值见 config `anti_harvest.ev_gate`）：
  ratio = 期望率 / cost_p90
  ratio <  reject_mult(0.5)                 → 拒绝开仓（本闭包）
  reject_mult ≤ ratio < target_mult(1.5)    → 降档 ×degrade_factor（策略层按数量落实）
  ratio ≥ target_mult                       → 放行

边界：
- 只作用于**开仓**；平仓/止损/减仓一律豁免（保护性退出永不节流）。
- 样本不足/查询失败/未 realized → fail-open 放行但留痕（不因"没数据"锁死策略）。
- 伪来源（bill_backfill/sync）不是交易决策，不参与门槛。
- 缺省不启用：只有 config 显式 `ev_gate.enabled: true` 才注册/生效（装载前零行为变化）。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional

from loguru import logger

from core.roundtrip_cost import ALL_STRATEGIES, RoundtripCostModel, get_roundtrip_cost_model
from core._r291_signal_gates import grid_ev_reject_override
from decision.churn_budget import is_close_signal
from decision.decision_validator import ValidationError
from kernel.contracts import PSEUDO_SOURCES

__all__ = ["make_ev_gate_validator"]

def make_ev_gate_validator(
    config: Optional[Dict[str, Any]] = None,
    model: Optional[RoundtripCostModel] = None,
    log_interval_sec: float = 60.0,
) -> Callable:
    """产出注册进 DecisionValidator._validators 的异步期望门槛闭包（只拒绝，不降档）。"""
    cfg = config or {}
    gate = model if model is not None else get_roundtrip_cost_model(cfg)
    last_log: Dict[str, float] = {}

    async def ev_gate_validator(decision: Any) -> list:
        try:
            data = getattr(decision, "data", {})
            if not isinstance(data, dict) or is_close_signal(data):
                return []
            symbol = str(data.get("symbol", "") or "")
            if not symbol:
                return []
            strategy = str(data.get("strategy_name", "") or getattr(decision, "source", "") or "")
            if strategy in PSEUDO_SOURCES:
                return []
            verdict = gate.ev_verdict(symbol, strategy or ALL_STRATEGIES)
            if verdict.action != "reject" or grid_ev_reject_override(verdict, strategy):
                return []
            key = f"{strategy or '?'}|{symbol}"
            now = time.time()
            if now - last_log.get(key, 0.0) >= log_interval_sec:
                last_log[key] = now
                logger.warning(
                    f"[EVGATE] veto {key}: 期望 {verdict.edge_bps:.1f}bp < 成本p90 "
                    f"{verdict.cost_bps:.1f}bp × ratio {verdict.ratio:.2f} "
                    f"(n={verdict.samples}); open blocked"
                )
            return [ValidationError(
                code="EV_COST_GATE",
                message=(f"{key} 期望 {verdict.edge_bps:.1f}bp 未覆盖 1.5×成本 "
                         f"(p90 {verdict.cost_bps:.1f}bp, ratio {verdict.ratio:.2f}); open blocked"),
                severity="error",
                field="data.direction",
            )]
        except Exception as exc:  # 统计不可用不能锁死交易，但必须看得见
            logger.info(f"[EVGATE] validator error, allowing: {type(exc).__name__}: {exc}")
            return []

    return ev_gate_validator
