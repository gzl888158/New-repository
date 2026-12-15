"""r179 P1-e: 手动保护可见性快照（risk_status.manual_protection 与保护状态文件共用口径）。"""
import os
from datetime import datetime
from typing import Any, List, Optional

from kernel.manual_override_scope import protected_symbols

SCHEMA = "manual_protection.v1"


def manual_protection_summary() -> dict:
    """一次性快照 protected_symbols()：列表与计数同源，避免两次读取不一致。"""
    symbols = sorted(protected_symbols())
    return {"protected_symbols": symbols, "count": len(symbols)}


def build_manual_protection_status(
    *,
    ownership_conflicts: Optional[List[str]] = None,
    ownership_check_ok: bool = False,
    coverage_gaps: Optional[List[Any]] = None,
    coverage_check_ok: bool = False,
    now: Optional[datetime] = None,
) -> dict:
    """构造 data/manual_protection_status.json 载荷（writer pid + ts，格式仿 risk_status）。"""
    return {
        "schema": SCHEMA,
        "updated_at": (now or datetime.now()).isoformat(),
        "writer": {"pid": os.getpid()},
        "manual_protection": manual_protection_summary(),
        "ownership_check_ok": bool(ownership_check_ok),
        "ownership_conflicts": sorted(ownership_conflicts or []),
        "coverage_check_ok": bool(coverage_check_ok),
        "coverage_gaps": list(coverage_gaps or []),
    }
