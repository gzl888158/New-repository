"""决策校验器装配工厂：构造 + 风控限额 + 防收割换手预算注册。

为什么单独成文件：复杂度冻结门禁不允许继续往 `orchestration/scheduler/_config_builder.py`
加长（存量文件行数冻结），而防收割所需的换手预算必须在校验器构造时就注册进
`DecisionValidator._validators` 扩展点。装配逻辑收拢到这里，scheduler 只留一行调用。

刻意不把整份 config 传给 `DecisionValidator` 构造函数：它的
`_get_available_capital_simple()` 读 `trading.total_capital`（实盘 52 USDT），
一旦传入会同时改变 Kelly 仓位上限与日内亏损熔断阈值的口径——那是另一件事，
不该混在换手预算改造里。这里只把 `anti_harvest` 块交给预算模块。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from loguru import logger

from decision.churn_budget import make_churn_validator
from decision.decision_validator import DecisionValidator
from decision.ev_gate import make_ev_gate_validator

__all__ = ["build_decision_validator"]


def build_decision_validator(config: Optional[Dict[str, Any]] = None,
                             okx_client: Any = None) -> DecisionValidator:
    """构造决策校验器并完成风控限额与换手预算接线（行为与原 scheduler 内联装配等价）。"""
    cfg = config or {}
    risk = cfg.get("risk", {}) or {}
    validator = DecisionValidator(okx_client=okx_client)
    validator.set_risk_limits({
        "max_position_size": float(risk.get("max_position_size", 1000)),
        "max_leverage": int(risk.get("max_leverage", 20)),
        "max_exposure": float(risk.get("max_exposure", 1.0)),
        "min_confidence": float(risk.get("min_confidence", 0.15)),
    })
    anti_harvest = cfg.get("anti_harvest", {}) or {}
    if (anti_harvest.get("churn_budget", {}) or {}).get("enabled", True):
        validator.add_validator(make_churn_validator(cfg))
        logger.info("DecisionValidator: anti-harvest churn budget gate registered (opens only)")
    # r144（B3-P4）：成本前置期望门槛只拒绝，不开仓降档（降档由策略层按数量落实）。
    # 缺省不注册——只有 config 显式开启才生效，装载前零行为变化。
    if (anti_harvest.get("ev_gate", {}) or {}).get("enabled", False):
        validator.add_validator(make_ev_gate_validator(cfg))
        logger.info("DecisionValidator: cost-first EV gate registered (opens only)")
    return validator
