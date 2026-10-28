"""控制面命令审计辅助层（2-4 第一步：止血，先让控制命令可审计）。

针对架构报告 P0-3「控制面是文件」：dashboard 与主进程通过信号文件
（risk_gate_reset.json / grid_reset_request.json / kill_switch_toggle.json）
跨进程通信，当前是「存在即执行 → 删除」，无请求 ID、无确认、无审计。

本模块在不替换文件总线的前提下，为控制命令补上**审计日志**（纯追加，不改
现有执行语义）。后续步骤再逐步引入请求 ID 幂等去重与过期判定，最终迁移到
单一 IPC 通道。

审计格式（JSONL，每行一条，进程重启后可回放）：
    {"ts": ..., "action": "risk_gate_reset", "request_id": null,
     "source": "file_bus", "result": "applied", "payload": {...}}
"""
import json
import os
import threading
import time
from typing import Any, Dict, Optional

DEFAULT_AUDIT_PATH = "./data/control_audit.jsonl"

_write_lock = threading.Lock()


def append_control_audit(
    action: str,
    payload: Dict[str, Any],
    result: str,
    request_id: Optional[str] = None,
    source: str = "file_bus",
    audit_path: str = DEFAULT_AUDIT_PATH,
) -> Dict[str, Any]:
    """追加一条控制命令审计记录（纯日志，失败静默，绝不影响主流程）。"""
    record: Dict[str, Any] = {
        "ts": time.time(),
        "action": action,
        "request_id": request_id,
        "source": source,
        "result": result,
        "payload": payload,
    }
    try:
        with _write_lock:
            with open(audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        # 审计失败绝不影响控制命令本身执行
        pass
    return record


def is_duplicate_request(
    request_id: Optional[str], seen: Dict[str, float], expiry_seconds: float = 300.0
) -> bool:
    """请求 ID 幂等判定：request_id 已处理且未过期则视为重复。

    seen 由调用方维护（内存 + 启动时从审计日志回放），此处只做纯判定。
    """
    if not request_id:
        return False
    last_ts = seen.get(request_id)
    if last_ts is None:
        return False
    return (time.time() - last_ts) < expiry_seconds


class ControlCommandGate:
    """控制命令幂等闸门（2-4 第二步：请求 ID 去重 + 审计落盘）。

    在审计日志之上维护 request_id → 时间戳 的已处理集合；进程重启时从
    审计日志回放，跨重启仍能去重。无 request_id 的命令照常执行（向后兼容）。
    """

    def __init__(self, audit_path: str = DEFAULT_AUDIT_PATH, expiry_seconds: float = 300.0):
        self._audit_path = audit_path
        self._expiry_seconds = expiry_seconds
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._replay()

    def _replay(self):
        """启动时从审计日志回放已处理的 request_id。"""
        try:
            if not os.path.exists(self._audit_path):
                return
            with open(self._audit_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rid = rec.get("request_id")
                    ts = rec.get("ts")
                    if rid and isinstance(ts, (int, float)):
                        self._seen[rid] = float(ts)
        except OSError:
            pass

    def should_process(self, request_id: Optional[str]) -> bool:
        """返回 True 表示命令应执行（无 request_id 或未重复/已过期）。"""
        if not request_id:
            return True
        with self._lock:
            last = self._seen.get(request_id)
        if last is None:
            return True
        return (time.time() - last) >= self._expiry_seconds

    def record(self, action: str, payload: Dict[str, Any], result: str,
               request_id: Optional[str] = None, source: str = "file_bus") -> Dict[str, Any]:
        """记录审计并标记 request_id 已处理（幂等 + 审计一步完成）。"""
        ts = time.time()
        record: Dict[str, Any] = {
            "ts": ts,
            "action": action,
            "request_id": request_id,
            "source": source,
            "result": result,
            "payload": payload,
        }
        with self._lock:
            if request_id:
                self._seen[request_id] = ts
            try:
                with open(self._audit_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return record

