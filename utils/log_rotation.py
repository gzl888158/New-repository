# -*- coding: utf-8 -*-
"""JSONL 日志文件轮转（#68）

背景：data/metrics_pipeline.jsonl 为纯 append 无上限，实盘 16h 积到 389MB。
与受限通道审计账本（#65）同类资源问题：append 型落盘必须有大小上限。

规则：超过 max_bytes 整体改名为 `<path>.1`，原 `.1` 直接覆盖（只保留一代）。
写入方均为逐次短句 append、无长期句柄；Windows 下 os.replace 同卷原子；
被占用等 OSError 静默返回 False，不影响调用方本次及后续写入。
"""

import os

# metrics_pipeline.jsonl 单文件上限（仅可观测数据，不影响交易链路）
METRICS_LOG_MAX_BYTES = 100 * 1024 * 1024


def rotate_jsonl_log(path: str, max_bytes: int = METRICS_LOG_MAX_BYTES) -> bool:
    """超限时把 JSONL 日志轮转为 `<path>.1`（原 .1 覆盖删除），返回是否发生轮转。"""
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= max_bytes:
            return False
        rotated = path + ".1"
        if os.path.exists(rotated):
            os.remove(rotated)
        os.replace(path, rotated)
        return True
    except OSError:
        return False
