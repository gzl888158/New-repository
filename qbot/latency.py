"""下单延迟模型：用实测公共行情 RTT 采样，叠加固定开销并夹到 [floor, max]。

为什么不用固定常数：本栈 2026-11-27 实测 fetch_open_orders p50 2.08s / p90 6.58s /
max 32.42s。纸面引擎若假设 50ms 成交，等于伪造优势；所以默认 measured 模式：
从本次运行实测 RTT 中抽样（含尾部），再叠加下单路径固定开销，并保留下限。
"""
from __future__ import annotations

import random
from typing import Callable, Optional, Sequence

from .config import LatencyCfg


class LatencyModel:
    def __init__(self, cfg: LatencyCfg,
                 rtt_source: Optional[Callable[[], Sequence[float]]] = None,
                 rng: Optional[random.Random] = None) -> None:
        self.cfg = cfg
        self._rtt_source = rtt_source
        self._rng = rng or random.Random()

    def sample_ms(self) -> float:
        base = self._sample_base_ms()
        value = base * self.cfg.scale + self.cfg.fixed_overhead_ms
        return max(self.cfg.floor_ms, min(self.cfg.max_ms, value))

    def _sample_base_ms(self) -> float:
        if self.cfg.mode == "measured" and self._rtt_source is not None:
            samples = [float(v) for v in self._rtt_source() if v and v > 0]
            if len(samples) >= 5:
                return self._rng.choice(samples)
        return float(self._rng.choice(self.cfg.fallback_ms))
