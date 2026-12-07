"""交割合约到期解析（只读展示口径，单一出处）。

OKX 交割合约目录的 expTime 是毫秒时间戳；永续没有 expTime。本模块把
「到期时间／剩余天数／分桶」算成一把尺，供合约同步模块与看板使用：

- 已过期 => days<0、bucket="expired"——**不得把负天数折成 0**，否则「已到期」
  会被展示成「今天到期」，交割风险判断失明；
- 分桶阈值是本模块常量（3/7/30 天），禁止调用方各写一套阈值；
- 非法/缺失 expTime 一律 "none"（展示层按「—」处理，不伪造到期日）。

本模块不触网、不写盘；与 kernel.contracts 的 ctVal 换算相互独立。
"""
import time
from datetime import datetime
from typing import Any, Dict, Optional

__all__ = [
    "contract_expiry",
    "EXPIRY_LABELS",
    "EXPIRY_IMMINENT_DAYS",
    "EXPIRY_NEAR_DAYS",
    "EXPIRY_MONTH_DAYS",
]

EXPIRY_IMMINENT_DAYS = 3.0
EXPIRY_NEAR_DAYS = 7.0
EXPIRY_MONTH_DAYS = 30.0
EXPIRY_LABELS: Dict[str, str] = {
    "none": "—",
    "expired": "已到期",
    "imminent": "临交割(≤3天)",
    "near": "交割周(≤7天)",
    "month": "临近月(≤30天)",
    "normal": "正常",
}


def _none() -> Dict[str, Any]:
    return {"expires_at": "", "days_to_expiry": None,
            "expiry_bucket": "none", "expiry_label": EXPIRY_LABELS["none"]}


def contract_expiry(exp_time: Any, now: Optional[float] = None) -> Dict[str, Any]:
    """expTime(毫秒) → {"expires_at","days_to_expiry","expiry_bucket","expiry_label"}。

    now 仅测试注入（秒级 epoch）；容忍秒级时间戳输入。
    """
    text = str(exp_time or "").strip()
    if not text:
        return _none()
    try:
        ts = float(text)
    except (TypeError, ValueError):
        return _none()
    if ts <= 0:
        return _none()
    if ts > 1e11:  # OKX 为毫秒；容忍秒级输入
        ts /= 1000.0
    current = time.time() if now is None else float(now)
    days = round((ts - current) / 86400.0, 2)
    if days < 0:
        bucket = "expired"
    elif days <= EXPIRY_IMMINENT_DAYS:
        bucket = "imminent"
    elif days <= EXPIRY_NEAR_DAYS:
        bucket = "near"
    elif days <= EXPIRY_MONTH_DAYS:
        bucket = "month"
    else:
        bucket = "normal"
    return {
        "expires_at": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
        "days_to_expiry": days,
        "expiry_bucket": bucket,
        "expiry_label": EXPIRY_LABELS[bucket],
    }
