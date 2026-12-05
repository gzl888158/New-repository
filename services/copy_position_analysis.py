"""带单持仓只读采集、PIT 快照与 AGI shadow 证据提供者。"""
from __future__ import annotations

import asyncio
import copy
import glob
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from utils.atomic_writer import atomic_write_json

_CODE = re.compile(r"^[0-9A-Za-z]{6,40}$")
_CONFLICTS = {"leader_both_sides", "leader_direction_disagreement"}


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value: Any) -> Optional[float]:
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    number = _finite(value)
    if number is not None:
        return number
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _direction(value: Any) -> str:
    return {"buy": "long", "sell": "short"}.get(str(value or "").lower(), str(value or "").lower())


def _leader_summary(row: Dict[str, Any]) -> Dict[str, Any]:
    return _json_safe({
        "unique_code": row.get("unique_code"),
        "position_summary": row.get("position_summary") or {},
        "history_metrics": row.get("history_metrics") or {},
        "weekly_metrics": row.get("weekly_metrics") or {},
        "risk_flags": row.get("risk_flags") or [],
    })


class CopyPositionAnalysisService:
    """后台 REST 与信号链隔离；实时证据只读内存，历史证据只读本地 JSONL。"""

    def __init__(self, config: Dict[str, Any], client: Any = None, clock: Any = None,
                 metrics_builder: Any = None):
        root = (config or {}).get("okx_copy") or {}
        cfg = root.get("analysis") or {}
        self._cfg = cfg
        self._client = client
        self._clock = clock or time.time
        self._metrics_builder = metrics_builder
        self.enabled = bool(cfg.get("enabled", False))
        self.mode = str(cfg.get("mode", "shadow")).lower()
        self.inst_type = str(cfg.get("inst_type", "SWAP")).upper()
        self.max_leaders = min(3, max(1, int(cfg.get("max_leaders", 3))))
        self.interval_seconds = max(1.0, _finite(cfg.get("interval_seconds")) or 300.0)
        self.stale_after_seconds = max(1.0, _finite(cfg.get("stale_after_seconds")) or 900.0)
        self.retention_days = max(1, int(cfg.get("retention_days", 7)))
        self.directory = str(cfg.get("directory") or os.path.join("data", "copy_analysis"))
        self.latest_path = os.path.join(self.directory, "latest.json")
        self._latest = self._read_latest()

    def _read_latest(self) -> Optional[Dict[str, Any]]:
        try:
            with open(self.latest_path, encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) and _finite(value.get("observed_at")) else None
        except (OSError, ValueError, TypeError):
            return None

    def _selected_codes(self) -> Tuple[List[str], Dict[str, Any]]:
        configured = self._cfg.get("leader_codes") or []
        if not isinstance(configured, (list, tuple)):
            return [], {"error": "invalid_leader_codes"}
        codes = list(dict.fromkeys(str(code).strip() for code in configured if _CODE.match(str(code).strip())))
        if codes:
            return codes[:self.max_leaders], {}
        if not self._cfg.get("use_followed_if_empty", True):
            return [], {"error": "no_leaders"}
        mine = self._client.get_my(inst_type=self.inst_type, refresh=True)
        if not mine.get("ok") or mine.get("source") != "live":
            return [], {"error": "followed_leaders_unavailable", "detail": mine.get("error") or mine.get("source")}
        for follow in mine.get("follows") or []:
            code = str(follow.get("unique_code") or "").strip()
            if _CODE.match(code) and code not in codes:
                codes.append(code)
        return codes[:self.max_leaders], ({"error": "no_leaders"} if not codes else {})

    def collect_once(self, now: Any = None) -> Dict[str, Any]:
        """顺序采集；只有整轮 live 成功才原子替换 latest，失败不盖旧时间。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        if self.mode != "shadow":
            return {"ok": False, "error": "only_shadow_mode_supported"}
        if self._client is None:
            return {"ok": False, "error": "client_unavailable"}
        if self._metrics_builder is None:
            return {"ok": False, "error": "metrics_builder_unavailable"}
        observed_at = _timestamp(now) if now is not None else _finite(self._clock())
        if observed_at is None or observed_at <= 0:
            return {"ok": False, "error": "invalid_observed_at"}
        codes, selection = self._selected_codes()
        if selection:
            return {"ok": False, **selection}
        leaders: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        for code in codes:
            row = self._client.get_leader(code, inst_type=self.inst_type, refresh=True)
            if not row.get("ok") or row.get("source") != "live":
                errors.append({"unique_code": code, "error": str(row.get("error") or row.get("source") or "not_live")})
            else:
                leaders.append(row)
        if errors:
            return {"ok": False, "error": "collection_incomplete", "errors": errors,
                    "observed_at": self._latest.get("observed_at") if self._latest else None}
        snapshot = self._metrics_builder(leaders, observed_at)
        snapshot.update({
            "mode": "shadow", "source": "live", "observed_at_iso": _iso(observed_at),
            "leader_codes": codes, "leaders": [_leader_summary(row) for row in leaders],
        })
        try:
            self._persist(snapshot)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.warning(f"copy position snapshot persist failed: {exc}")
            return {"ok": False, "error": "snapshot_persist_failed", "detail": str(exc)}
        self._latest = snapshot
        return {"ok": True, "observed_at": snapshot["observed_at"],
                "leader_count": len(codes), "symbol_count": len(snapshot["symbols"])}

    def _persist(self, snapshot: Dict[str, Any]) -> None:
        os.makedirs(self.directory, exist_ok=True)
        record = {key: snapshot[key] for key in
                  ("schema", "observed_at", "observed_at_iso", "symbols", "totals", "reason_codes", "leader_codes")}
        day = datetime.fromtimestamp(snapshot["observed_at"], timezone.utc).strftime("%Y%m%d")
        path = os.path.join(self.directory, f"positions_{day}.jsonl")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        if not atomic_write_json(self.latest_path, snapshot):
            raise RuntimeError("atomic_latest_write_failed")
        self._prune(snapshot["observed_at"])

    def _prune(self, now: float) -> None:
        cutoff = datetime.fromtimestamp(now, timezone.utc).date().toordinal() - self.retention_days + 1
        for path in glob.glob(os.path.join(self.directory, "positions_*.jsonl")):
            try:
                stamp = os.path.basename(path)[10:18]
                day = datetime.strptime(stamp, "%Y%m%d").date().toordinal()
                if day < cutoff:
                    os.unlink(path)
            except (OSError, ValueError):
                continue

    def latest(self, now: Any = None) -> Dict[str, Any]:
        if self._latest is None:
            return {"ok": True, "available": False, "mode": self.mode,
                    "symbols": {}, "leaders": [], "reason_codes": ["no_snapshot"]}
        reference = _timestamp(now) if now is not None else _finite(self._clock())
        observed = float(self._latest["observed_at"])
        age = max(0.0, reference - observed) if reference is not None else 0.0
        stale = reference is None or reference < observed or age > self.stale_after_seconds
        result = copy.deepcopy(self._latest)
        reasons = set(result.get("reason_codes") or [])
        if stale:
            reasons.add("stale")
        result.update({"ok": True, "available": True, "age_seconds": round(age, 3),
                       "stale": stale, "stale_after_seconds": self.stale_after_seconds,
                       "reason_codes": sorted(reasons)})
        return result

    def _history_latest(self, as_of: float) -> Optional[Dict[str, Any]]:
        selected: Optional[Dict[str, Any]] = None
        for path in sorted(glob.glob(os.path.join(self.directory, "positions_*.jsonl"))):
            try:
                with open(path, encoding="utf-8") as handle:
                    for line in handle:
                        row = json.loads(line)
                        observed = _finite(row.get("observed_at"))
                        if observed is not None and observed <= as_of and (
                                selected is None or observed > selected["observed_at"]):
                            selected = row
            except (OSError, ValueError, TypeError):
                continue
        return selected

    @staticmethod
    def _empty_evidence(symbol: str, requested: str, reason: str) -> Dict[str, Any]:
        return {"schema": "copy_position.v1", "mode": "shadow", "effect": "observe_only",
                "symbol": symbol, "requested_direction": requested, "available": False,
                "usable": False, "stale": False, "direction": "neutral", "alignment": "unavailable",
                "reason_codes": [reason]}

    def evidence_for(self, symbol: str, requested_direction: str, as_of: Any = None) -> Dict[str, Any]:
        normalized_symbol = str(symbol or "").strip().upper()
        requested = _direction(requested_direction)
        historical = as_of is not None
        reference = _timestamp(as_of) if historical else _finite(self._clock())
        if reference is None:
            return self._empty_evidence(normalized_symbol, requested, "invalid_as_of")
        snapshot = self._history_latest(reference) if historical else self._latest
        observed = _finite((snapshot or {}).get("observed_at"))
        if snapshot is None or observed is None or observed > reference:
            return self._empty_evidence(normalized_symbol, requested, "no_snapshot")
        item = (snapshot.get("symbols") or {}).get(normalized_symbol)
        if not isinstance(item, dict):
            return self._empty_evidence(normalized_symbol, requested, "symbol_not_found")
        reasons = sorted(set(item.get("reason_codes") or []) | set(snapshot.get("reason_codes") or []))
        age = max(0.0, reference - observed)
        stale = age > self.stale_after_seconds
        if stale:
            reasons.append("stale")
        raw_direction = str(item.get("direction") or "neutral")
        conflict = bool(_CONFLICTS & set(reasons))
        if stale:
            alignment, direction = "stale", "neutral"
        elif raw_direction == "neutral":
            alignment, direction = ("conflict" if conflict else "neutral"), "neutral"
        elif requested not in {"long", "short"}:
            alignment, direction = "neutral", "neutral"
            reasons.append("invalid_requested_direction")
        else:
            direction = raw_direction
            alignment = "aligned" if requested == raw_direction else "opposed"
        fields = {key: item.get(key) for key in (
            "net_direction_score", "long_margin_usdt", "short_margin_usdt", "total_margin_usdt",
            "margin_consensus", "leader_consensus", "long_leader_count", "short_leader_count",
            "leader_count", "position_count", "weighted_leverage", "max_leverage",
            "age_median_hours", "age_max_hours")}
        totals = snapshot.get("totals") or {}
        return _json_safe({
            "schema": "copy_position.v1", "mode": "shadow", "effect": "observe_only",
            "symbol": normalized_symbol, "requested_direction": requested,
            "available": True, "usable": not stale and direction in {"long", "short"},
            "stale": stale, "observed_at": observed, "observed_at_iso": _iso(observed),
            "age_seconds": round(age, 3), "stale_after_seconds": self.stale_after_seconds,
            "direction": direction, "snapshot_direction": raw_direction, "alignment": alignment,
            **fields,
            "symbol_concentration_hhi": totals.get("symbol_concentration_hhi", 0.0),
            "leader_concentration_hhi": totals.get("leader_concentration_hhi", 0.0),
            "reason_codes": sorted(set(reasons)),
        })

    async def run_loop(self) -> None:
        while True:
            try:
                result = await asyncio.to_thread(self.collect_once)
                if not result.get("ok"):
                    logger.warning(f"copy position analysis collection degraded: {result}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"copy position analysis loop failed safely: {exc}")
            await asyncio.sleep(self.interval_seconds)


def register_copy_position_task(scheduler) -> None:
    service = getattr(scheduler, "copy_position_analysis", None)
    existing = getattr(scheduler, "_tasks", {}).get("copy_position_analysis")
    if service is not None and service.enabled and (existing is None or existing.done()):
        scheduler._register_task("copy_position_analysis", service.run_loop())
