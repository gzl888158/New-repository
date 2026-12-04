"""Qbot 状态落盘：原子 JSON、JSONL 追加、时间工具。

约束：
- 全部显式 encoding='utf-8'（本仓 #303 教训：编码未声明在中文 Windows 上会炸）。
- 只写 qbot 自己的 state_dir；live 数据目录一律只读（由 supervisor 保证）。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional


def now_local() -> datetime:
    """本机时区的 aware 时间。"""
    return datetime.now().astimezone()


def iso_now() -> str:
    return now_local().isoformat(timespec="seconds")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def day_key(ts: Optional[datetime] = None, tz_offset_hours: int = 8) -> str:
    """按固定时区偏移取自然日键（默认 UTC+8）。"""
    ts = ts or now_local()
    tz = timezone(timedelta(hours=tz_offset_hours))
    return ts.astimezone(tz).strftime("%Y-%m-%d")


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_json(path: Path, obj: Any) -> None:
    """先写临时文件再 os.replace，避免读侧看到半截 JSON。"""
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append_jsonl(path: Path, obj: Any) -> None:
    ensure_dir(path.parent)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")


def read_json(path: Path) -> Any:
    """读 JSON（容忍 BOM）；失败抛异常，由调用方决定 fail-closed。"""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def read_json_opt(path: Path) -> Optional[Any]:
    try:
        return read_json(path)
    except (OSError, ValueError):
        return None


def iter_jsonl(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj
