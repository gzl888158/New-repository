"""提供 JSON 文件的原子写入工具，通过临时文件加 os.replace 避免写入中断导致文件损坏。"""
import json
import os
import tempfile
import time
from typing import Any, Optional

from loguru import logger

# Windows 上并发读取方（看板/巡检/备份脚本正打开目标文件）会让 os.replace 撞出
# [WinError 5] 拒绝访问；Unix 同一情形是 EACCES/EBUSY。都是瞬时锁，不是数据问题。
_RETRYABLE = (PermissionError, BlockingIOError)


def atomic_write_json(filepath: str, data: Any, indent: int = 2, retries: int = 3,
                      retry_delay: float = 0.05, default: Any = None) -> bool:
    """原子写入 JSON（tmp + os.replace），改名遇瞬时文件锁做有界重试；default 供调用方兜底非可序列化字段。

    只重试 `os.replace`：tmp 已完整落盘，重写没有意义。2026-11-16 15:15 AGI 反思快照
    （`agi_orchestrator_state.json` cycle=696）就是一次 WinError 5 直接丢的，而 kill_switch
    与受限通道账本走的是同一个出口。退避上限 50+100ms，不放大事件循环停摆。
    """
    attempts = max(1, int(retries))
    tmp_path: Optional[str] = None
    err: Optional[BaseException] = None
    try:
        dirname = os.path.dirname(filepath)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=dirname if dirname else '.', suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=indent, default=default)
        for attempt in range(attempts):
            try:
                os.replace(tmp_path, filepath)
                return True
            except _RETRYABLE as e:
                err = e
                if attempt + 1 < attempts:
                    time.sleep(retry_delay * (attempt + 1))
    except Exception as e:
        err = e
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
    return _fail(filepath, err, attempts)


def _fail(filepath: str, err: Optional[BaseException], attempts: int) -> bool:
    """失败必须带原因：静默返回 False 让调用方只能写下「persist failed」（#63 同一课）。"""
    detail = f"{type(err).__name__}: {err}" if err else "unknown error"
    logger.warning(f"atomic_write_json failed for {filepath} after {attempts} attempt(s): {detail}")
    return False
