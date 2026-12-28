"""r294 P2-2 Webhook 429 韧性：仅对 HTTP 429 做有界退避重试（优先 Retry-After，
封顶 max_delay），其他状态码/异常保持单次调用语义，不改变投递失败 fallback。
"""
import asyncio
from typing import Any

import requests

from loguru import logger

_RETRY_BASE_DELAY = 0.5
_MAX_DELAY = 2.0


def _retry_after_seconds(response: Any) -> float:
    try:
        value = float((getattr(response, "headers", {}) or {}).get("Retry-After", 0))
        return max(0.0, min(_MAX_DELAY, value))
    except (TypeError, ValueError):
        return 0.0


async def post_webhook_with_retry(url: str, alert_data: dict, timeout: int = 5,
                                  max_attempts: int = 3):
    response = None
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        response = await asyncio.to_thread(lambda: requests.post(
            url, json=alert_data, headers={"Content-Type": "application/json"},
            timeout=timeout,
        ))
        if getattr(response, "status_code", None) != 429 or attempt >= max_attempts:
            return response
        delay = _retry_after_seconds(response) or min(_MAX_DELAY, _RETRY_BASE_DELAY * attempt)
        logger.warning(
            f"Webhook rate limited (429), retry {attempt}/{max_attempts - 1} after {delay:.2f}s"
        )
        await asyncio.sleep(delay)
    return response
