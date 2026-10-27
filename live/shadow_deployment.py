"""影子部署门控（P0-4）：shadowing→approved/rejected→promoted，fail-closed，JSON 持久化。"""
import json
import os
import statistics
import threading
from datetime import datetime, timezone
from typing import Dict, List, Optional

DEFAULT_CRITERIA = {
    "min_shadow_hours": 72.0,      # 最短影子时长（小时）
    "min_trades": 30,              # 最少成交笔数（统计显著性）
    "min_sharpe": 0.0,             # 候选夏普下限
    "max_drawdown_pct": 20.0,      # 最大回撤上限（%）
    "min_win_rate": 0.0,           # 胜率下限
    "min_profit_factor": 1.0,      # 盈亏比下限
    "baseline_sharpe_margin": 0.0, # 候选 sharpe >= 基线 sharpe * (1+margin)
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def sharpe_from_equity_curve(curve: Optional[List[Dict]], min_points: int = 5) -> Optional[float]:
    values = []
    for p in curve or []:
        try:
            values.append(float(p["total_equity"]))
        except (KeyError, TypeError, ValueError):
            continue
    if len(values) < max(min_points, 2):
        return None
    rets = [b / a - 1.0 for a, b in zip(values, values[1:], strict=False) if a]
    if len(rets) < 2:
        return None
    sd = statistics.pstdev(rets)
    if sd <= 0:
        return None
    return statistics.mean(rets) / sd


def metrics_from_paper(perf: Optional[Dict], equity_curve: Optional[List[Dict]] = None) -> Dict:
    p = perf or {}
    try:
        win_rate_pct = float(p.get("win_rate_pct") or 0.0)
    except (TypeError, ValueError):
        win_rate_pct = 0.0
    return {
        "sharpe": sharpe_from_equity_curve(equity_curve),
        "drawdown_pct": p.get("max_drawdown_pct"),
        "win_rate": round(win_rate_pct / 100.0, 6),
        "profit_factor": p.get("profit_factor"),
        "trades": int(p.get("closed_trades_count") or 0),
    }


class ShadowGate:
    def __init__(self, persist_path: str = "data/shadow_deployments.json"):
        self._lock = threading.Lock()
        self._persist_path = persist_path
        self._candidates: Dict[str, Dict] = {}
        self._load()

    def register(self, candidate_id: str, params: Optional[Dict] = None,
                 criteria: Optional[Dict] = None, baseline_sharpe: Optional[float] = None,
                 now: Optional[datetime] = None) -> Dict:
        with self._lock:
            existing = self._candidates.get(candidate_id)
            if existing:
                return dict(existing)
            merged = dict(DEFAULT_CRITERIA)
            merged.update(criteria or {})
            rec = {
                "candidate_id": candidate_id,
                "params": params or {},
                "criteria": merged,
                "baseline_sharpe": baseline_sharpe,
                "status": "shadowing",
                "started_at": (now or _now_utc()).isoformat(),
                "metrics": {},
                "reasons": [],
                "promoted_at": None,
            }
            self._candidates[candidate_id] = rec
            self._save()
            return dict(rec)

    def update_metrics(self, candidate_id: str, metrics: Dict) -> bool:
        with self._lock:
            rec = self._candidates.get(candidate_id)
            if not rec or rec["status"] not in ("shadowing",):
                return False
            rec["metrics"] = dict(metrics or {})
            self._save()
            return True

    def _shadow_hours(self, rec: Dict, now: datetime) -> float:
        return (now - _parse_ts(rec["started_at"])).total_seconds() / 3600.0

    def evaluate(self, candidate_id: str, now: Optional[datetime] = None) -> Dict:
        with self._lock:
            rec = self._candidates.get(candidate_id)
            if not rec:
                return {"candidate_id": candidate_id, "status": "missing", "approved": False,
                        "reasons": ["candidate not registered"]}
            if rec["status"] == "promoted":
                return {"candidate_id": candidate_id, "status": "promoted", "approved": True,
                        "reasons": []}
            now = now or _now_utc()
            c = rec["criteria"]
            m = rec["metrics"]
            reasons = []
            hours = self._shadow_hours(rec, now)
            if hours < c["min_shadow_hours"]:
                reasons.append(f"shadow_hours {hours:.1f} < {c['min_shadow_hours']}")
            trades = int(m.get("trades", 0) or 0)
            if trades < c["min_trades"]:
                reasons.append(f"trades {trades} < {c['min_trades']}")
            sharpe = m.get("sharpe")
            if sharpe is None or float(sharpe) < c["min_sharpe"]:
                reasons.append(f"sharpe {sharpe} < {c['min_sharpe']}")
            dd = m.get("drawdown_pct")
            if dd is None or float(dd) > c["max_drawdown_pct"]:
                reasons.append(f"drawdown_pct {dd} > {c['max_drawdown_pct']}")
            wr = m.get("win_rate")
            if wr is None or float(wr) < c["min_win_rate"]:
                reasons.append(f"win_rate {wr} < {c['min_win_rate']}")
            pf = m.get("profit_factor")
            if pf is None or float(pf) < c["min_profit_factor"]:
                reasons.append(f"profit_factor {pf} < {c['min_profit_factor']}")
            base = rec.get("baseline_sharpe")
            if base is not None and sharpe is not None:
                need = float(base) * (1.0 + c["baseline_sharpe_margin"])
                if float(sharpe) < need:
                    reasons.append(f"sharpe {sharpe} < baseline*{1.0 + c['baseline_sharpe_margin']:.2f} ({need:.4f})")
            rec["reasons"] = reasons
            rec["status"] = "approved" if not reasons else rec["status"]
            if reasons and hours >= c["min_shadow_hours"]:
                rec["status"] = "rejected"  # 影子期满仍不达标 → 拒绝（可重新注册新版本）
            self._save()
            return {"candidate_id": candidate_id, "status": rec["status"],
                    "approved": rec["status"] == "approved", "reasons": list(reasons),
                    "shadow_hours": round(hours, 2)}

    def promote(self, candidate_id: str, now: Optional[datetime] = None) -> Dict:
        with self._lock:
            rec = self._candidates.get(candidate_id)
            if not rec:
                return {"promoted": False, "reason": "candidate not registered"}
            if rec["status"] == "promoted":
                return {"promoted": True, "reason": "already promoted"}
            if rec["status"] != "approved":
                return {"promoted": False, "reason": f"status={rec['status']} not approved"}
            rec["status"] = "promoted"
            rec["promoted_at"] = (now or _now_utc()).isoformat()
            self._save()
            return {"promoted": True, "reason": ""}

    def status(self) -> Dict:
        with self._lock:
            return {cid: {k: v for k, v in rec.items() if k != "params"}
                    for cid, rec in sorted(self._candidates.items())}

    def _load(self) -> None:
        try:
            with open(self._persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._candidates = {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self._candidates = {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._persist_path) or ".", exist_ok=True)
            tmp = self._persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._candidates, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._persist_path)
        except OSError:
            pass  # 持久化失败不阻断门控判定（fail-open 于存储，fail-closed 于判定）
