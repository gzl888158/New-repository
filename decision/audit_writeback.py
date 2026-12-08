"""r129 B1/1b: 决策审计链事件侧回写（观测语义，fire-and-forget）。

订阅事件总线把执行事实回写到决策审计链（DecisionAuditEntry.executed /
outcome / outcome_pnl），打通"决策 → 执行 → 结果"因果回路。

边界（不改交易判定）：
- 全部回写走 update_runtime_state=False，不触碰 IDE 的运行时状态
  （_decision_history / _last_decision_time / _consecutive_wins/losses，
  这些状态被 meta_decide、detect_anomaly 等判定逻辑使用）；
- 所有异常静默（debug 日志），观测设施故障不得影响交易热路径；
- 缺 signal_id / 未知 decision_id 一律静默忽略。
"""
from __future__ import annotations

from typing import Any

from loguru import logger

from kernel.unified_layer import EventType


class DecisionAuditWriteback:
    """把订单/成交事件回写至决策审计链的监听器。"""

    SUBSCRIBED = (
        EventType.SIGNAL_REJECTED,
        EventType.ORDER_REJECTED,
        EventType.ORDER_PLACED,
        EventType.TRADE_RECORDED,
    )

    def __init__(self, event_bus: Any, intelligent_decision_engine: Any):
        self._ide = intelligent_decision_engine
        for event_type in self.SUBSCRIBED:
            event_bus.subscribe(event_type, self.handle)

    def handle(self, event: Any) -> None:
        try:
            data = getattr(event, "data", None) or {}
            signal_id = str(data.get("signal_id") or "")
            if not signal_id:
                return
            event_type = getattr(event, "event_type", None)
            if event_type in (EventType.SIGNAL_REJECTED, EventType.ORDER_REJECTED):
                self._ide.record_decision_execution(
                    signal_id, 0.0, False, update_runtime_state=False)
            elif event_type == EventType.ORDER_PLACED:
                self._ide.record_decision_execution(
                    signal_id, 0.0, True, update_runtime_state=False)
            elif event_type == EventType.TRADE_RECORDED:
                self._ide.record_decision_outcome(
                    float(data.get("pnl_usdt") or 0.0),
                    bool(data.get("win")),
                    signal_id,
                    update_runtime_state=False,
                )
        except Exception as e:
            logger.debug(f"DecisionAuditWriteback skipped: {e}")
