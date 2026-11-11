"""聚焦门饥饿旁路：专一分配长期不放行开仓时，周期性放行交由下游闸门裁决。

背景：nano 账户进入专一模式后，聚焦策略/标的由配置优先序静态推导。当在焦策略
在当下 regime 无信号、而有信号的策略/标的全被 symbol_not_focused 拦截时，聚焦门
会长期零放行（生产实据：单日 667 条 FUNNEL 全拒，其中 424 条来自聚焦门）。
本旁路把聚焦门从「绝对否决」降级为「限流」：连续 idle 秒未正常放行即旁路一个
窗口，让信号继续走 regime/风控/成本等真实闸门，避免专一分配锁死交易。
"""
import time

from loguru import logger


def _num(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class FocusStarvationBreaker:
    """聚焦门连续 idle 超阈值 → 旁路一个窗口（默认 900s idle / 300s 旁路）。"""

    def __init__(self, cfg=None):
        cfg = cfg if isinstance(cfg, dict) else {}
        self._idle = max(0.0, _num(cfg.get("focus_starve_sec"), 900.0))
        self._bypass = max(0.0, _num(cfg.get("focus_starve_bypass_sec"), 300.0))
        self._last_allow_at = time.monotonic()
        self._bypass_until = 0.0
        self._bypass_windows = 0

    def try_bypass(self) -> bool:
        """当前是否旁路聚焦门；旁路开启时刷新 idle 计时，形成周期性泄压。"""
        now = time.monotonic()
        if self._idle <= 0 or self._bypass <= 0:
            return False
        if now < self._bypass_until:
            return True
        if now - self._last_allow_at < self._idle:
            return False
        self._bypass_until = now + self._bypass
        self._last_allow_at = now
        self._bypass_windows += 1
        logger.warning(
            f"[FOCUS-STARVE] focus gate idle {self._idle:.0f}s without allow "
            f"-> bypass {self._bypass:.0f}s (#{self._bypass_windows})"
        )
        return True

    def note_allow(self) -> None:
        """正常放行后重置 idle 计时。"""
        self._last_allow_at = time.monotonic()

    def snapshot(self) -> dict:
        return {
            "idle_seconds": self._idle,
            "bypass_seconds": self._bypass,
            "bypass_windows": self._bypass_windows,
        }
