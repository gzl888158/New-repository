"""受限通道审计账本的 append-only JSONL 落盘（量化与实盘证据见 docs/ops_action_ledger.md）。

一次状态转移 = 追加一条记录（实测 0.43ms，带 fsync 1.42ms），取代整份 1000 条重写
（实测 31.7ms；紧凑化只能省 15%，因为成本大头在遍历 dict 序列化，不在空白字符）。
"""
import copy
import json
import os
import tempfile
from typing import Any, Dict, List

_ROTATION_BYTES_PER_RECORD = 1200   # 账本文件超过 cap × 此字节数就压缩一次（含余量）
_RECORD_PREFIX = '{"trace_id": "'   # append_record 写出的记录必然以此开头


def load_records(path: str, cap: int) -> List[Dict[str, Any]]:
    """读回逻辑账本：同 trace_id 后写覆盖先写，只留最后 cap 条。

    末行只有同时满足"文件不以换行结尾"和"以本模块的记录前缀开头"才算崩溃写一半的残行：
    那条意图从未落账、进程当场就死了、动作从未开始，丢它不影响重放保护。其他任何解析失败
    都向上抛，由调用方 fail-closed——绝不带着半个账本放行资金动作。
    旧版整份 JSON 数组继续可读，读到即压缩重写一次（只发生在启动，不在热路径）。
    """
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    legacy = text.lstrip().startswith("[")
    if legacy:
        data = json.loads(text)
        if not isinstance(data, list):
            raise ValueError("action history must be a list")
        lines = [json.dumps(item, ensure_ascii=False) for item in data if isinstance(item, dict)]
    else:
        lines = text.splitlines()
    merged: Dict[str, Dict[str, Any]] = {}
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            if not legacy and _is_torn_tail(line, index, lines, text):
                break                      # 截尾残行：等同从未写入
            raise
        if isinstance(item, dict) and item.get("trace_id"):
            merged[str(item["trace_id"])] = item
    records = list(merged.values())[-max(1, int(cap)):]
    if legacy:
        _compact(path, records)
    return records


def _is_torn_tail(line: str, index: int, lines: List[str], text: str) -> bool:
    """只在"最后一行 + 没有结尾换行 + 是我们的记录开头"三者同时成立时判定为写坏一半。"""
    return (index == len(lines) - 1 and not text.endswith("\n")
            and line.startswith(_RECORD_PREFIX))


def append_record(path: str, record: Dict[str, Any]) -> bool:
    """追加一条记录并 fsync——意图记录必须在动作执行之前落盘，重启后才知道它已被认领。"""
    try:
        dirname = os.path.dirname(path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except Exception:
        return False


def commit(history: Dict[str, Dict[str, Any]], path: str, record: Dict[str, Any],
           cap: int) -> bool:
    """落一条账本记录并同步内存视图；落盘失败时内存视图保持原样（fail-closed）。"""
    trace_id = str(record["trace_id"])
    previous = history.get(trace_id)
    history[trace_id] = copy.deepcopy(record)
    if not append_record(path, record):
        if previous is None:
            history.pop(trace_id, None)
        else:
            history[trace_id] = previous
        return False
    keep = max(1, int(cap))
    for stale in list(history)[:max(0, len(history) - keep)]:
        history.pop(stale, None)
    try:
        if os.path.getsize(path) > keep * _ROTATION_BYTES_PER_RECORD:
            _compact(path, list(history.values()))
    except OSError:
        pass          # 记录已 fsync 落盘，轮转只是清理，不能让它推翻已认领的动作
    return True


def _compact(path: str, records: List[Dict[str, Any]]) -> None:
    """尽力压缩账本到当前窗口：失败也只留下一个超窗文件，不影响任何记录的持久性。"""
    tmp_path = None
    try:
        dirname = os.path.dirname(path) or "."
        fd, tmp_path = tempfile.mkstemp(dir=dirname, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        pass
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
