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


def _fail(filepath: str, err: Optional[BaseException], attempts: int,
          op: str = "atomic_write_json") -> bool:
    """失败必须带原因：静默返回 False 让调用方只能写下「persist failed」（#63 同一课）。"""
    detail = f"{type(err).__name__}: {err}" if err else "unknown error"
    logger.warning(f"{op} failed for {filepath} after {attempts} attempt(s): {detail}")
    return False


def atomic_write_yaml(filepath: str, data: Any, retries: int = 3,
                      retry_delay: float = 0.05, **dump_kwargs) -> bool:
    """原子写入 YAML（tmp + os.replace），dump_kwargs 原样透传给 yaml.dump。

    存在的理由是 `open(path, 'w')` 这个形状本身：它先把目标截断成 0 字节，序列化
    才在中途抛 ⇒ 磁盘上留下一份空 config，下次重启 `yaml.safe_load` 拿到 `{}`，
    整栈起不来（#308 的 B1 反证）。序列化写进临时文件，目标只接受整份替换。

    `dump_kwargs` 必须透传而非固定：三个写主各自的 yaml 参数不同（W1 带
    `sort_keys=False`，W3/W4/W5 不带），原子化不该顺手改掉文件的字节形状。
    """
    import yaml

    attempts = max(1, int(retries))
    tmp_path: Optional[str] = None
    err: Optional[BaseException] = None
    try:
        dirname = os.path.dirname(filepath)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=dirname if dirname else '.', suffix='.yaml.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            yaml.dump(data, f, **dump_kwargs)
            f.flush()
            os.fsync(f.fileno())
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
    return _fail(filepath, err, attempts, op="atomic_write_yaml")


def atomic_copy(src: str, dst: str, retries: int = 3, retry_delay: float = 0.05) -> bool:
    """把 src 原子地放到 dst：先复制到 dst 同目录的临时文件，再 os.replace。

    配置回滚原来是 `shutil.copy2(src, config_path)` —— 覆盖式拷贝，中断即半份 config。
    复制到 dst 同目录（不是 src 目录）是必须的：跨卷的 tmp+rename 退化成拷贝，
    就不是原子的了。
    """
    import shutil

    attempts = max(1, int(retries))
    tmp_path: Optional[str] = None
    err: Optional[BaseException] = None
    try:
        dirname = os.path.dirname(dst)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=dirname if dirname else '.', suffix='.copy.tmp')
        os.close(fd)
        shutil.copy2(src, tmp_path)
        for attempt in range(attempts):
            try:
                os.replace(tmp_path, dst)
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
    return _fail(dst, err, attempts, op="atomic_copy")

