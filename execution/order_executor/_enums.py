"""Shared enums for order executor package."""
from enum import Enum


class RetryableError(Enum):
    """可重试的错误类型"""
    RATE_LIMIT = "rate_limit"          # 429 / 请求频率限制
    SERVER_ERROR = "server_error"      # 5xx / 服务端错误
    NETWORK_ERROR = "network_error"    # 网络超时/连接失败
    TIMEOUT = "timeout"               # 请求超时
    UNKNOWN = "unknown"               # 未知错误


class PartialFillAction(Enum):
    """部分成交处理策略"""
    CANCEL_REMAINING = "cancel_remaining"   # 撤销剩余部分
    RESUBMIT_REMAINING = "resubmit"         # 重新提交剩余部分
    WAIT = "wait"                           # 等待自然成交
    MARKET_CLOSE = "market_close"           # 市价平掉剩余
