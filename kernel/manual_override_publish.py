"""r179 P2-b: 手动豁免发布链（`_sync_manual_override_to_risk_gate`）连续失败计数与恢复回执。

5s 发布循环原先失败只 logger.debug —— 单轮失败下轮自愈属正常，但连续 ≥3 次失败
意味着保护集合可能停在旧值/未发布，必须升到 WARNING，并把计数计入
`data/manual_protection_status.json`（manual_override_publish 块）。
纯内存计数（挂在 scheduler 实例属性上），零 I/O、零交易动作。
"""
import time
from typing import Any

from loguru import logger

PUBLISH_FAIL_WARN_STREAK = 3
PUBLISH_WARN_INTERVAL_SEC = 300.0

ATTR_STREAK = "_manual_override_publish_fail_streak"
ATTR_ERROR = "_manual_override_publish_last_error"
ATTR_WARN_TS = "_manual_override_publish_last_warn_ts"


def _monotonic() -> float:
    return time.monotonic()


def note_publish_failure(host: Any, exc: BaseException) -> int:
    """记一次发布失败；连续达到阈值升 WARNING，之后同 streak 300s 限频。返回当前连续次数。"""
    streak = int(getattr(host, ATTR_STREAK, 0) or 0) + 1
    setattr(host, ATTR_STREAK, streak)
    setattr(host, ATTR_ERROR, f"{type(exc).__name__}: {exc}")
    if streak < PUBLISH_FAIL_WARN_STREAK:
        return streak
    now = _monotonic()
    last_warn = float(getattr(host, ATTR_WARN_TS, 0.0) or 0.0)
    if streak > PUBLISH_FAIL_WARN_STREAK and now - last_warn < PUBLISH_WARN_INTERVAL_SEC:
        return streak
    setattr(host, ATTR_WARN_TS, now)
    logger.warning(
        f"[r179][P2-b] 手动豁免发布链连续失败 {streak} 次（阈值 {PUBLISH_FAIL_WARN_STREAK}）: "
        f"{getattr(host, ATTR_ERROR)} —— 保护集合可能停在旧值，须排查 risk_gate/global_risk 同步")
    return streak


def note_publish_ok(host: Any) -> None:
    """记一次发布成功：连续计数归零；从告警态恢复时打 INFO 回执。"""
    prev = int(getattr(host, ATTR_STREAK, 0) or 0)
    if not prev:
        return
    setattr(host, ATTR_STREAK, 0)
    setattr(host, ATTR_ERROR, "")
    if prev >= PUBLISH_FAIL_WARN_STREAK:
        logger.info(f"[r179][P2-b] 手动豁免发布链恢复（此前连续失败 {prev} 次）")


def publish_health(host: Any) -> dict:
    """保护状态文件用快照：连续失败次数、最近错误、是否处于告警态（≥3 次）。"""
    streak = int(getattr(host, ATTR_STREAK, 0) or 0)
    return {
        "fail_streak": streak,
        "last_error": str(getattr(host, ATTR_ERROR, "") or ""),
        "degraded": streak >= PUBLISH_FAIL_WARN_STREAK,
    }
