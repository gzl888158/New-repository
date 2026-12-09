"""r146 / L8：订单生命周期分段延迟埋点（纯观测设施）。

每个阶段**开头**打一次 `time.monotonic()`，阶段结束时把该段耗时（毫秒）
写入 `order_data["latency_breakdown"]`。该 dict 全程 JSON-safe，可直接：
- 随 ORDER_PLACED / ORDER_REJECTED 事件发布（trace 对齐）；
- 落 order_attempts.latency_breakdown，替代旧版“尾部归因”；
- 日志 `[LATENCY] ...` 一行输出，便于 grep 聚合。

设计纪律：不改变任何交易分支；所有异常收敛在内部（观测不得阻断下单）。
"""
from __future__ import annotations

import time
from typing import Dict, Optional

# 分段顺序即漏斗顺序；submit 仅真实提交路径出现（shadow/早拒不会到该段）
STAGE_ORDER = ("queue_wait", "prelude", "pretrade", "risk", "post_risk", "submit")
_MAX_MS = 600_000.0  # 单段上限 10 分钟，防时钟异常污染聚合


def _ms(delta_seconds: float) -> float:
    try:
        v = float(delta_seconds) * 1000.0
    except (TypeError, ValueError):
        return 0.0
    if v != v or v < 0:  # NaN / 负值（单调钟理论上不会）
        return 0.0
    return round(min(v, _MAX_MS), 3)


class LatencyTracer:
    """单调时钟分段器。

    用法：
        tracer = LatencyTracer(t0=enqueue_monotonic)
        tracer.begin("queue_wait")   # 关闭上一段并开启新段
        ...
        tracer.begin("submit")
        tracer.finish()              # 关闭最后一段并冻结 total
    """

    def __init__(self, t0: Optional[float] = None):
        start = time.monotonic() if t0 is None else float(t0)
        self._t0 = start
        self._last = start
        self._open: Optional[str] = None
        self._marks: Dict[str, float] = {}
        self._total: Optional[float] = None

    def begin(self, stage: str) -> None:
        now = time.monotonic()
        if self._open is not None:
            self._marks[self._open] = _ms(now - self._last)
        self._open = stage
        self._last = now

    def finish(self) -> Dict[str, float]:
        now = time.monotonic()
        if self._open is not None:
            self._marks[self._open] = _ms(now - self._last)
            self._open = None
        if self._total is None:
            self._total = _ms(now - self._t0)
        return self.snapshot()

    def snapshot(self) -> Dict[str, float]:
        data = {k: self._marks[k] for k in STAGE_ORDER if k in self._marks}
        # 未 finish 时给“截至当前的 total”，保证中途拒绝事件也带总耗时；
        # 已关闭分段之和 ≤ total（差额为当前未闭合段）。
        data["total"] = self._total if self._total is not None else _ms(time.monotonic() - self._t0)
        return data
