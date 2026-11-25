"""启动装载指纹落盘（第 78 轮 台账#330）。

`start.py:380-383` 把 `Git 提交: <commit>` print 到控制台之后就再无痕迹——控制台缓冲一丢
（r76 实测：打印的 `2cff46a` 从未落到任何磁盘文件），装载证明就只剩「路由存在性」一类探针，
「这台机器此刻跑的到底是哪个提交」事后无从复核。本模块把那一行同时写进磁盘，并给只读出口。

三条口径：
  · **写主唯一**：只有启动链（`start.py` 记 `role="launcher"`、`main.py` 记 `role="engine"`）
    在本文件上写，且都在启动期各写一次；引擎自报后覆盖启动器值是**期望语义**
    （同一个 boot 的后继事件），不是 #308 那种运行期竞态。
  · **路径权威**：默认取仓库绝对 `data/`（由 `__file__` 反推，与
    `kernel/signal_funnel._default_persist_path()` 同一把尺），不依赖 CWD（#147/#264）。
  · **读侧比对 HEAD**：真正的可复核证据是「盘上提交 == 当前 HEAD」，所以读数自带
    `current_commit` / `matches_head`，两者任一未知时返回 None 并写进 `gaps`，不假装匹配。

写侧走 r75 的原子门（`utils.atomic_writer.atomic_write_json`，#89 有界重试），
读侧走 #308 B1 立的四态词表（`utils.status_file`）；任何一态都不抛异常。
"""

import os
import sys
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

NAME = "boot_fingerprint.json"
REFRESH_HINT = "python start.py  # 或 python main.py（role=engine 由引擎自报）"

__all__ = ["NAME", "fingerprint_path", "write_boot_fingerprint", "read_boot_fingerprint"]


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fingerprint_path(path: Optional[str] = None) -> Optional[str]:
    """指纹文件路径（绝对量）；`path` 仅供测试/运维注入。

    台账#338：不传 `path` 时走 `utils.status_file.default_data_path()`——pytest 会话返回
    None，写侧因此**不会**在实盘 `data/` 里造文件（同一个缺陷形状在 #326 的偏移状态上
    已经实盘复现过一次，这里一次性堵掉，不等第二次事故）。
    """
    from utils.status_file import default_data_path

    if path:
        return os.path.abspath(path)
    return default_data_path(NAME)


def write_boot_fingerprint(commit: str, path: Optional[str] = None,
                           extra: Optional[Dict[str, Any]] = None,
                           role: str = "launcher") -> bool:
    """把本次启动的提交号落到磁盘；失败返回 False（调用方决定要不要出声）。"""
    from utils.atomic_writer import atomic_write_json

    epoch, iso = datetime.now().timestamp(), datetime.now().isoformat(timespec="seconds")
    payload: Dict[str, Any] = {
        "commit": str(commit or ""),
        "role": str(role),
        "pid": os.getpid(),
        "epoch": epoch,
        "recorded_at": iso,
        "python": sys.version.split()[0],
        "writer": "utils/boot_fingerprint.write_boot_fingerprint",
    }
    if extra:
        # 只接受标量：状态文件里塞进对象/闭包，下次读的人只能看到一个 repr 字符串
        payload.update({k: v for k, v in extra.items()
                        if isinstance(v, (str, int, float, bool)) or v is None})
    target = fingerprint_path(path)
    if target is None:
        logger.warning("启动装载指纹未落盘：默认路径在测试会话中被禁用（台账#338），"
                       f"测试请显式传 path=；本次 commit={payload.get('commit')} role={payload.get('role')}")
        return False
    ok = atomic_write_json(target, payload)
    if not ok:
        logger.warning(f"启动装载指纹落盘失败: {payload.get('commit')} role={payload.get('role')}")
    return ok


def read_boot_fingerprint(path: Optional[str] = None, now: Optional[float] = None,
                          compare_head: bool = True) -> Dict[str, Any]:
    """只读出口：磁盘上的装载指纹 + 与当前 HEAD 的比对；读不到也返回结构化结论。"""
    from utils import status_file as sf

    target = fingerprint_path(path)
    now = datetime.now().timestamp() if now is None else now
    out: Dict[str, Any] = {
        "state": sf.STATE_OK, "path": target, "commit": None, "role": None, "pid": None,
        "recorded_at": None, "epoch": None, "age_s": None, "current_commit": None,
        "matches_head": None, "gaps": [],
        "checked_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "how_to_refresh": REFRESH_HINT,
        "writable_evidence": "read-only: no open(w)/makedirs/unlink in this module",
    }
    if target is None:
        out["state"] = sf.STATE_MISSING
        out["gaps"].append("no_default_path_in_test_session")   # 台账#338
        return out
    state, data, gap = sf.read_json_status(target, now)
    if state != sf.STATE_OK:
        out["state"] = state
        out["gaps"].append(gap if state != sf.STATE_MISSING else "never_written")
        return out

    commit = str(data.get("commit") or "")
    epoch = data.get("epoch")
    if not isinstance(epoch, (int, float)):
        epoch = data.get("_mtime")          # 老 payload 没写 epoch 时退回 mtime，但记一条 gap
        out["gaps"].append("epoch_field_absent_used_mtime")
    out.update(commit=commit or None, role=data.get("role"), pid=data.get("pid"),
               recorded_at=data.get("recorded_at"), epoch=epoch,
               age_s=sf.age_s(epoch, now))

    if not commit:
        out["state"] = sf.STATE_EMPTY
        out["gaps"].append("commit_unknown")
    if out["role"] != "engine":
        # 启动器自报 ≠ 引擎自报：装载证明要的是那个真正 import 了策略代码的进程
        out["gaps"].append(f"not_engine_self_report:{out['role']}")

    if compare_head:
        try:
            from utils.deploy_utils import get_git_commit

            head = get_git_commit()
        except Exception as e:                     # 探针本身坏了也要留痕，不能塌成「没比对」
            head = None
            out["gaps"].append(f"head_probe_error:{type(e).__name__}")
        out["current_commit"] = head
        if not head:
            out["gaps"].append("head_unknown")
        elif commit:
            n = min(len(head), len(commit))        # 短哈希长度可能是 7 也可能是 8
            out["matches_head"] = head[:n] == commit[:n]
            if not out["matches_head"]:
                out["gaps"].append(f"head_mismatch:disk={commit} head={head}")
    return out
