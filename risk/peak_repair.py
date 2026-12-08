"""r136（E5）：签字 peak_repair 流程——历史峰值下移的唯一消费通道。

背景（r135 §1，死螺旋）：四个历史峰值（909.50/882.30/759.35/461.22）混入外部资金与
手动亏损；`GlobalRiskControl._initialize_equity` 每次 boot 从 `data/risk_status.json`
恢复 `engine_peak_equity=461.22`，引擎回撤 ≈95% ⇒ `max_drawdown` 暂停每次 boot 重发。
历史峰值不做自动改写（r132 §4/R5），只接受操作者签字的修复文件：

    提案（只读脚本 scripts/ops/peak_repair_proposal.py）
      → 操作者签字文件 data/peak_repair.json（payload ＋ signature 块）
      → boot 消费：schema/签名字段/哈希校验 → 设置峰值族 → 归档 data/peak_repair_applied/
        ＋ journal 审计行 data/peak_repair_journal.jsonl → risk_status.repair_id 溯源。

口径约定：
- 哈希只覆盖「签字语义核心」五字段（basis/values/superseded/note/evidence），与
  created_at/inputs/flow_adjusted 等注释性字段无关（提案幂等：同输入同 hash）；
  签字 = 在提案 payload 上追加 signature{signed_by, signed_at} 块，不改数字。
- 未签字 / 哈希不符 / 无法解码 ⇒ 0 消费：文件隔离为 `<name>.rejected_<ts>` 留证，
  峰值族不动；本模块从不“顺手修一下”。
- 消费幂等：repair_id = "pr-" + sha256[:12]；同 repair_id 重放归档覆盖、journal 不重复。
- 暂停解除仍是运营者动作（#354/#500），本模块只修分母，不碰 is_paused。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from loguru import logger

# 与 risk/global_risk.py 的 RISK_STATUS_PATH 同一把尺子：默认落在 ./data/（引擎 CWD=仓库根）。
PEAK_REPAIR_PATH = "./data/peak_repair.json"
PEAK_REPAIR_ARCHIVE_DIR = "./data/peak_repair_applied"
PEAK_REPAIR_JOURNAL_PATH = "./data/peak_repair_journal.jsonl"

# 签字语义核心：哈希只覆盖这五个字段（见模块 docstring「口径约定」）。
CORE_FIELDS = ("basis", "values", "superseded", "note", "evidence")
VALUE_KEYS = ("peak_equity", "effective_peak", "engine_peak_equity")

PROPOSAL_SCHEMA = "peak_repair_proposal.v1"
JOURNAL_SCHEMA = "peak_repair_journal.v1"


def canonical_payload_sha256(payload: Dict[str, Any]) -> str:
    """对签字语义核心五字段做规范化 JSON（sort_keys/紧凑/原文）的 sha256。

    与 created_at、schema、inputs、flow_adjusted、proposal_sha256、signature 无关。
    """
    core = {k: payload[k] for k in CORE_FIELDS}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def build_proposal(*, basis: str, values: Dict[str, float], superseded: Dict[str, float],
                   note: str, evidence: str,
                   inputs: Optional[Dict[str, Any]] = None,
                   flow_adjusted: Optional[Dict[str, Any]] = None,
                   now: Optional[datetime] = None) -> Dict[str, Any]:
    """生成提案 payload（含 proposal_sha256）。幂等：同核心五字段 ⇒ 同 hash。"""
    payload: Dict[str, Any] = {
        "schema": PROPOSAL_SCHEMA,
        "created_at": (now or datetime.now()).isoformat(),
        "basis": basis,
        "values": {k: float(values[k]) for k in VALUE_KEYS},
        "superseded": dict(superseded),
        "note": note,
        "evidence": evidence,
    }
    if inputs is not None:
        payload["inputs"] = inputs
    if flow_adjusted is not None:
        payload["flow_adjusted"] = flow_adjusted
    payload["proposal_sha256"] = canonical_payload_sha256(payload)
    return payload


def validate_signed_repair(payload: Any) -> Tuple[bool, str]:
    """签名文件校验：签名字段 → 核心字段 → 数值 → 哈希。返回 (ok, reason)。"""
    if not isinstance(payload, dict):
        return False, "payload_not_object"
    sig = payload.get("signature")
    if not isinstance(sig, dict):
        return False, "missing_signature"
    if not str(sig.get("signed_by") or "").strip():
        return False, "signature_signed_by_missing"
    if not str(sig.get("signed_at") or "").strip():
        return False, "signature_signed_at_missing"
    try:
        core_sha = canonical_payload_sha256(payload)
    except (KeyError, TypeError) as e:
        return False, f"missing_core_fields:{e}"
    values = payload.get("values")
    if not isinstance(values, dict) or set(VALUE_KEYS) - set(values):
        return False, "values_incomplete"
    for k in VALUE_KEYS:
        try:
            v = float(values[k])
        except (TypeError, ValueError):
            return False, f"value_not_numeric:{k}"
        if not math.isfinite(v) or v <= 0:
            return False, f"value_not_positive:{k}"
    recorded = str(payload.get("proposal_sha256") or "").strip().lower()
    if not recorded:
        return False, "proposal_sha256_missing"
    if recorded != core_sha:
        return False, "hash_mismatch"
    return True, "ok"


def _quarantine(path: Path, reason: str, now: datetime) -> Optional[Path]:
    dest = path.with_name(f"{path.name}.rejected_{now.strftime('%Y%m%dT%H%M%S')}")
    try:
        path.replace(dest)
    except OSError as e:
        logger.critical(f"peak_repair REJECTED ({reason}) and quarantine failed: {e}")
        return None
    logger.critical(f"peak_repair REJECTED ({reason}); moved to {dest}")
    return dest


def _journal_has(journal_path: Path, repair_id: str) -> bool:
    try:
        with open(journal_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    if json.loads(line).get("repair_id") == repair_id:
                        return True
                except ValueError:
                    continue
    except OSError:
        return False
    return False


def apply_signed_repair(path: str = PEAK_REPAIR_PATH,
                        archive_dir: str = PEAK_REPAIR_ARCHIVE_DIR,
                        journal_path: str = PEAK_REPAIR_JOURNAL_PATH,
                        now: Optional[datetime] = None,
                        boot_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """boot 消费签字 peak_repair 文件。

    无文件 ⇒ None（零行为变化）。未签字/哈希不符/解码失败 ⇒ 隔离留证、None。
    合法 ⇒ 归档＋journal（幂等）→ 删除源文件 → 返回应用回执（调用方负责设置峰值族）。
    """
    p = Path(path)
    if not p.exists():
        return None
    now = now or datetime.now()
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _quarantine(p, f"undecodable:{e}", now)
        return None
    ok, reason = validate_signed_repair(payload)
    if not ok:
        _quarantine(p, reason, now)
        return None

    sha = str(payload["proposal_sha256"]).strip().lower()
    repair_id = "pr-" + sha[:12]
    applied_at = now.isoformat()
    pid = boot_pid if boot_pid is not None else os.getpid()
    values = {k: float(payload["values"][k]) for k in VALUE_KEYS}

    archive_path = Path(archive_dir) / f"peak_repair_{repair_id}.json"
    record = dict(payload)
    record["applied"] = {"at": applied_at, "boot_pid": pid, "repair_id": repair_id,
                         "source_path": str(p)}
    try:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        archive_path.write_text(json.dumps(record, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    except OSError as e:
        # 归档失败则不消费（宁可下次重来，不可无痕应用）。
        logger.critical(f"peak_repair: archive failed, NOT consumed: {e}")
        return None

    jp = Path(journal_path)
    if not _journal_has(jp, repair_id):
        line = {
            "schema": JOURNAL_SCHEMA,
            "repair_id": repair_id,
            "applied_at": applied_at,
            "boot_pid": pid,
            "basis": payload.get("basis"),
            "values": values,
            "superseded": payload.get("superseded"),
            "note": payload.get("note"),
            "evidence": payload.get("evidence"),
            "proposal_sha256": sha,
            "archived_to": str(archive_path),
        }
        try:
            jp.parent.mkdir(parents=True, exist_ok=True)
            with open(jp, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.error(f"peak_repair: journal append failed (archive kept): {e}")

    try:
        p.unlink()
    except OSError as e:
        logger.error(f"peak_repair: applied but source delete failed (idempotent on replay): {e}")

    logger.critical(
        f"peak_repair APPLIED id={repair_id} basis={payload.get('basis')} "
        f"values={values} superseded={payload.get('superseded')} archived={archive_path}"
    )
    return {
        "repair_id": repair_id,
        "basis": payload.get("basis"),
        "values": values,
        "superseded": payload.get("superseded"),
        "note": payload.get("note"),
        "evidence": payload.get("evidence"),
        "applied_at": applied_at,
        "archived_to": str(archive_path),
    }
