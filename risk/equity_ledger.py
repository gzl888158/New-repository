"""r138（E1）：单一 Equity Ledger —— 权益/峰值/回撤的唯一落盘口径（W1–W2 双写期）。

设计（`docs/ops/_r135_b4_risk_treasury.md` §2 E1）：
- 文件 `data/equity_ledger.json`，schema `equity_ledger.v1`；
- 写者唯一＝RiskManager（`GlobalRiskControl._export_risk_status` 每 tick 双写，旧
  `risk_status.json` 迁移期保留）；
- 原子写：同目录 tmp 文件 → `os.replace`，读者不见半截 JSON；
- revision 单调递增（单写者进程内 + 跨 boot 连续）；
- 本阶段全部读者 observe-only：`read_ledger()` 超龄（默认 >30s）返回 None，调用方
  回退旧源，**任何决策路径不得依赖 ledger**——读切换（W3）另行签字。

口径：`account_equity`=账户原始权益（totalEq）；`engine_equity`=引擎归属（raw − ring −
foreign_upl，r117d）；`peaks` 三值与 risk_status 同源；`drawdowns` 由本模块统一计算。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from typing import Any, Dict, Optional

EQUITY_LEDGER_PATH = "./data/equity_ledger.json"
SCHEMA = "equity_ledger.v1"
LEDGER_MAX_AGE_S = 30.0

_BASIS = ("account_equity=raw_total_eq; engine_equity=raw-ring-foreign_upl; "
          "peaks/current 同 risk_status（r138 双写期）")


def _f(v: Any, default: float = 0.0) -> float:
    try:
        out = float(v)
        return out if out == out and abs(out) != float("inf") else default
    except (TypeError, ValueError):
        return default


def build_ledger_payload(*, account_equity: Any, engine_equity: Any,
                         peaks: Dict[str, Any], initial_capital: Any,
                         tiers: Optional[Dict[str, Any]] = None,
                         writer_pid: int = 0,
                         basis: str = "risk_global",
                         repair_id: Optional[str] = None,
                         now: Optional[datetime] = None) -> Dict[str, Any]:
    """构造 schema v1 payload（纯函数；revision 由写方在落盘时赋值）。"""
    acct = _f(account_equity)
    eng = _f(engine_equity)
    pk = peaks or {}
    peak_acct = _f(pk.get("account"))
    peak_eff = _f(pk.get("effective"))
    peak_eng = _f(pk.get("engine"))
    return {
        "schema": SCHEMA,
        "ts": (now or datetime.now()).isoformat(),
        "revision": 0,  # atomic_write_ledger 落盘时改写为单调值
        "account_equity": round(acct, 6),
        "engine_equity": round(eng, 6),
        "peaks": {
            "account": round(peak_acct, 6),
            "effective": round(peak_eff, 6),
            "engine": round(peak_eng, 6),
        },
        "initial_capital": round(_f(initial_capital), 6),
        "drawdowns": {
            "account": round((peak_acct - acct) / peak_acct, 8) if peak_acct > 0 else 0.0,
            "engine": round((peak_eng - eng) / peak_eng, 8) if peak_eng > 0 else 0.0,
        },
        "tiers": dict(tiers or {}),
        "writers": {"pid": int(writer_pid or 0), "source": str(basis or "risk_global")},
        "basis": _BASIS,
        "repair_id": repair_id,
    }


def _existing_revision(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return int(data.get("revision") or 0)
    except (OSError, ValueError, TypeError):
        pass
    return 0


def atomic_write_ledger(payload: Dict[str, Any],
                        path: str = EQUITY_LEDGER_PATH) -> bool:
    """原子落盘：同目录 tmp → flush/fsync → os.replace。失败 best-effort 返回 False。"""
    tmp_path = None
    try:
        out = dict(payload or {})
        out["revision"] = _existing_revision(path) + 1
        dirname = os.path.dirname(path) or "."
        os.makedirs(dirname, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=dirname, prefix=".equity_ledger.",
                                        suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def read_ledger(path: str = EQUITY_LEDGER_PATH,
                max_age_s: Optional[float] = LEDGER_MAX_AGE_S,
                now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """读 ledger。缺失/损坏/超龄（max_age_s 给定时）返回 None（调用方回退旧源）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            return None
        if max_age_s is not None:
            ts = datetime.fromisoformat(str(data.get("ts") or ""))
            age = ((now or datetime.now()) - ts).total_seconds()
            if age > float(max_age_s):
                return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def ledger_drift_pct(ledger: Optional[Dict[str, Any]],
                     reference_equity: Any) -> Optional[float]:
    """drift = |ledger.account_equity − reference| / reference（reference≤0 → None）。"""
    if not isinstance(ledger, dict):
        return None
    ref = _f(reference_equity)
    led = _f(ledger.get("account_equity"))
    if ref <= 0 or led <= 0:
        return None
    return abs(led - ref) / ref
