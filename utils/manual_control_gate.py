# -*- coding: utf-8 -*-
"""#366：磁盘手动控制指令（`data/risk_control.json`）的形状判据与台账记录形状。

= 为什么存在 =
11-25 15:05:37.999 有人写 `{"action":"reset_pause"}` 就把引擎的暂停整条清掉了：消费点
`risk/global_risk.py::_check_manual_controls` 除 `action` 外一个键都不问、只打一行 INFO、
吃完 `os.remove`（原始指令不可复原），而且 r80 的授权门只挡 HTTP 面。本模块把「什么样的
指令才算一条有身份的指令」写成一把尺子，交给磁盘面的消费点复用。

= 边界 =
* 纯函数：不读文件、不碰事件循环（#338 族）。
* 只能待在本包：`utils` 的出边只有 `kernel`，而 `risk` 的出边不含 `core`——授权谓词若留在
  `core/`，risk 想复用就得新开一条 `risk <-> core` 的边，架构门禁从 1 个环变成 2 个环。
  因此授权谓词整体住在 `utils/operator_authorization.py`，本模块与它同源。
* 回执是封闭集：词表外的结论本身就是一条缺陷记录。
"""
from __future__ import annotations

import time
from typing import Any, Dict, FrozenSet, Optional, Tuple

from utils.operator_authorization import (  # noqa: F401  (同一把尺子，禁止另算 HMAC)
    RECEIPT_APPLIED_PROOF,
    RECEIPT_DENIED_PROOF_MISMATCH,
    RECEIPT_DENIED_PROOF_MISSING,
    RECEIPT_DENIED_PROOF_UNSET,
)

#: 允许经磁盘通道执行的动作。词表外的 action 一律拒绝。
MANUAL_CONTROL_ACTIONS = ("reset_pause", "reset_peak")

#: 一条有身份的指令必须齐备的键；`new_peak` 只对 `reset_peak` 额外允许。
REQUIRED_KEYS: FrozenSet[str] = frozenset(
    {"action", "reason", "by", "request_id", "disable_proof"})
OPTIONAL_KEYS: Dict[str, FrozenSet[str]] = {
    "reset_peak": frozenset({"new_peak"}),
}

RECEIPT_WELL_FORMED = "applied:well_formed"
RECEIPT_NOT_DICT = "denied:not_dict"
RECEIPT_UNKNOWN_ACTION = "denied:unknown_action"
RECEIPT_KEY_SET = "denied:key_set"
RECEIPT_REPLAY = "skipped:replay"

#: 磁盘手动控制通道的封闭回执集（4 条结构 + 1 条重放 + 4 条授权面结论）。
MANUAL_RECEIPTS: Tuple[str, ...] = (
    RECEIPT_WELL_FORMED, RECEIPT_NOT_DICT, RECEIPT_UNKNOWN_ACTION, RECEIPT_KEY_SET,
    RECEIPT_REPLAY,
    RECEIPT_APPLIED_PROOF, RECEIPT_DENIED_PROOF_UNSET,
    RECEIPT_DENIED_PROOF_MISSING, RECEIPT_DENIED_PROOF_MISMATCH,
)

#: 本通道的身份标签（与 HTTP 面的 `source=dashboard_web` 区分开）。
MANUAL_CONTROL_SOURCE = "risk_control_file"

#: 台账记录形状：与 `core/control_audit.append_control_audit` 逐键相同（双向核对在测试里）。
JOURNAL_KEYS: FrozenSet[str] = frozenset(
    {"ts", "action", "request_id", "source", "result", "payload"})


def classify_instruction(control: Any) -> str:
    """一条指令文件的**形状**结论：先问是不是指令，再问是不是认识的动作，最后问键集合。"""
    if not isinstance(control, dict):
        return RECEIPT_NOT_DICT
    action = control.get("action")
    if action not in MANUAL_CONTROL_ACTIONS:
        return RECEIPT_UNKNOWN_ACTION
    keys = frozenset(control)
    allowed = REQUIRED_KEYS | OPTIONAL_KEYS.get(str(action), frozenset())
    if not REQUIRED_KEYS <= keys or keys - allowed:
        return RECEIPT_KEY_SET
    return RECEIPT_WELL_FORMED


def describe_key_gap(control: Any) -> Dict[str, Any]:
    """拒绝理由要能读：缺哪几个键、多了哪几个键、允许集合是什么。"""
    if not isinstance(control, dict):
        return {"missing": sorted(REQUIRED_KEYS), "unexpected": [], "type": type(control).__name__}
    keys = frozenset(control)
    allowed = REQUIRED_KEYS | OPTIONAL_KEYS.get(str(control.get("action")), frozenset())
    return {
        "missing": sorted(REQUIRED_KEYS - keys),
        "unexpected": sorted(keys - allowed),
        "allowed": sorted(allowed),
    }


def journal_record(action: str, payload: Dict[str, Any], result: str,
                   request_id: Optional[str] = None,
                   source: str = MANUAL_CONTROL_SOURCE) -> Dict[str, Any]:
    """磁盘通道的台账行；形状与 HTTP 面的审计行同源（见 JOURNAL_KEYS）。"""
    record: Dict[str, Any] = {
        "ts": time.time(),
        "action": action,
        "request_id": request_id,
        "source": source,
        "result": result,
        "payload": payload,
    }
    if frozenset(record) != JOURNAL_KEYS:
        raise ValueError(f"台账记录形状漂移: {sorted(record)}")
    return record


def archive_name(result: str, ts_iso: str) -> str:
    """处置归档文件名：applied/rejected 两类，原文照抄，绝不改写字节。"""
    kind = "applied" if result.startswith("applied:") else "rejected"
    return f"risk_control_{kind}_{ts_iso.replace(':', '-').replace('.', '-')}.json"
