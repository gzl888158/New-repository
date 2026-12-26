"""震荡策略过滤自适应（r262）。

基于近期「评估阶段」过滤原因窗口，在样本充分时自适应调整支撑/阻力触及验证参数：
- range_untested 占比过高 → 放宽触及次数（-1，最少 1）并扩大触及邻近度（×mult，封顶 cap）；
- low_range_quality 占比过高 → 保持参数收紧（不放宽），mode=tight_range_quality；
- 样本不足 → 中性（保持原参数）。

只调整触及验证参数；趋势过滤（higher_tf_trending）、信号质量阈值、区间质量门槛
均不受影响（风控不放松）。
"""
from __future__ import annotations

from collections import Counter, deque
from typing import Any, Deque, Dict

# 纳入自适应窗口的评估阶段过滤原因（趋势/持仓/冷却类过滤不参与，避免噪声稀释）
EVAL_REASONS = frozenset({
    "range_untested",
    "low_range_quality",
    "band_too_narrow",
    "no_entry",
    "no_support_resistance",
})


class OscillationFilterAdapter:
    """过滤原因窗口 → 触及验证参数自适应。"""

    def __init__(self, window: int = 200, min_samples: int = 20,
                 relax_ratio: float = 0.6, proximity_mult: float = 1.5,
                 proximity_cap: float = 0.004):
        self._window = max(1, int(window))
        self._min_samples = max(1, int(min_samples))
        self._relax_ratio = max(0.0, min(1.0, float(relax_ratio)))
        self._proximity_mult = max(1.0, float(proximity_mult))
        self._proximity_cap = max(0.0, float(proximity_cap))
        self._reasons: Deque[str] = deque(maxlen=self._window)

    def record(self, reason: str) -> None:
        key = str(reason or "").split("(")[0].strip()
        if not key or key not in EVAL_REASONS:
            return
        self._reasons.append(key)

    def counts(self) -> Dict[str, int]:
        return dict(Counter(self._reasons))

    def effective_params(self, base_touch_count: int,
                         base_proximity: float) -> Dict[str, Any]:
        counts = Counter(self._reasons)
        total = len(self._reasons)
        base_touch = max(0, int(base_touch_count))
        base_prox = max(0.0, float(base_proximity))
        mode = "neutral"
        touch = base_touch
        prox = base_prox
        if total >= self._min_samples:
            untested_ratio = counts.get("range_untested", 0) / total
            low_rq_ratio = counts.get("low_range_quality", 0) / total
            if untested_ratio >= self._relax_ratio:
                touch = max(1, base_touch - 1) if base_touch > 0 else 0
                prox = min(self._proximity_cap, base_prox * self._proximity_mult)
                mode = "relax_touch"
            elif low_rq_ratio >= self._relax_ratio:
                mode = "tight_range_quality"
        return {
            "mode": mode,
            "min_band_touch_count": touch,
            "touch_proximity_pct": prox,
            "samples": total,
            "range_untested_ratio": (
                counts.get("range_untested", 0) / total if total else 0.0
            ),
            "low_range_quality_ratio": (
                counts.get("low_range_quality", 0) / total if total else 0.0
            ),
        }

    def snapshot(self) -> Dict[str, Any]:
        counts = self.counts()
        total = len(self._reasons)
        return {
            "samples": total,
            "window": self._window,
            "min_samples": self._min_samples,
            "counts": counts,
            "range_untested_ratio": (
                counts.get("range_untested", 0) / total if total else 0.0
            ),
            "low_range_quality_ratio": (
                counts.get("low_range_quality", 0) / total if total else 0.0
            ),
        }
