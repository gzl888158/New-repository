# -*- coding: utf-8 -*-
"""r190：开单验证审计链聚合支撑（六阶段状态、缺失原因、时间归一化、只读源查询）。

纯只读工具：仅 SELECT / 读 JSONL；不下单、不撤单、不写任何库。
把六类数据源（审计链决策 / order_attempts / orders / fill_quality / trades / events）的
「可用性/命中」统一成显式阶段状态，区分：
- no_match         源可用，但该 trace 无记录
- source_missing   文件/库/目录/表不存在
- source_unreadable 读取/解析/查询失败（损坏、权限、非 SQLite 等）
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from loguru import logger

STAGE_ORDER: Tuple[str, ...] = ("decision", "attempts", "orders", "fills", "trade", "events")

STAGE_LABELS: Dict[str, str] = {
    "decision": "审计链决策",
    "attempts": "order_attempts",
    "orders": "orders",
    "fills": "fill_quality",
    "trade": "trades",
    "events": "events 事件流",
}

MISSING_REASON_TEXT: Dict[str, str] = {
    "no_match": "无匹配记录",
    "source_missing": "数据源不存在",
    "source_unreadable": "数据源不可读/查询失败",
}


def _epoch_from_number(v: float) -> Optional[float]:
    if v != v or v <= 0:  # NaN / 非正
        return None
    return v / 1000.0 if v > 1e12 else v


def to_epoch(value: Any) -> Optional[float]:
    """把 epoch 秒/毫秒（数值或数值字符串）或 ISO 时间字符串归一为 epoch 秒；无法解析返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _epoch_from_number(float(value))
    s = str(value).strip()
    if not s:
        return None
    try:
        return _epoch_from_number(float(s))
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.timestamp()
    except Exception:
        return None


def normalize_ts(value: Any) -> str:
    """时间展示归一：epoch 数值/数值字符串 → 本地 ISO（T 分隔）；ISO 字符串原样返回。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        ep = _epoch_from_number(float(value))
        if ep is None:
            return str(value)
        try:
            return datetime.fromtimestamp(ep).isoformat(sep="T")
        except Exception:
            return str(value)
    s = str(value).strip()
    if not s:
        return ""
    try:
        ep = _epoch_from_number(float(s))
    except (TypeError, ValueError):
        return s
    if ep is None:
        return s
    try:
        return datetime.fromtimestamp(ep).isoformat(sep="T")
    except Exception:
        return s


def query_with_status(db_path: Optional[str], sql: str, params: tuple = ()) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """只读查询：返回 (rows, status)；status=None 表示源可用，否则 source_missing/source_unreadable。"""
    if not db_path or not os.path.exists(db_path):
        return [], "source_missing"
    try:
        conn = sqlite3.connect(db_path, timeout=3)
    except sqlite3.Error as exc:
        logger.debug(f"verification db open failed ({os.path.basename(str(db_path))}): {exc}")
        return [], "source_unreadable"
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()], None
    except Exception as exc:  # noqa: BLE001 — 只读诊断，绝不向上抛
        logger.debug(f"verification query failed ({os.path.basename(str(db_path))}): {exc}")
        return [], "source_unreadable"
    finally:
        conn.close()


def probe_sqlite_source(db_path: Optional[str], table: str) -> Optional[str]:
    """探测 SQLite 源/表是否可用：None=可用；source_missing/source_unreadable 不可用。"""
    _rows, status = query_with_status(db_path, f"SELECT 1 FROM {table} LIMIT 1")
    return status


def load_audit_entries(audit_json: Optional[str]) -> Tuple[List[Any], Optional[str]]:
    """读取审计链快照：返回 (entries, status)；status=None 表示文件可用。"""
    if not audit_json or not os.path.exists(audit_json):
        return [], "source_missing"
    try:
        with open(audit_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"verification audit chain read failed: {exc}")
        return [], "source_unreadable"
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return [], "source_unreadable"
    return entries, None


def find_decision(entries: Iterable[Any], trace_id: str, extra_ids: Optional[Iterable[str]] = None) -> Optional[Dict[str, Any]]:
    """在审计链条目中按 context.trace_id 或 decision_id∈extra_ids 匹配（倒序取最新）。"""
    ids = {str(x) for x in (extra_ids or ()) if x}
    for entry in reversed(list(entries or ())):
        if not isinstance(entry, dict):
            continue
        ctx = entry.get("context") or {}
        if isinstance(ctx, dict) and str(ctx.get("trace_id") or "") == trace_id:
            return entry
        if str(entry.get("decision_id") or "") in ids:
            return entry
    return None


def events_with_status(trace_id: str, events_dir: Optional[str], days: int = 7) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """按 trace_id 扫描 events_*.jsonl；返回 (events, status)。"""
    if not events_dir or not os.path.isdir(events_dir):
        return [], "source_missing"
    try:
        names = sorted(
            f for f in os.listdir(events_dir)
            if f.startswith("events_") and f.endswith(".jsonl")
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"verification events dir list failed: {exc}")
        return [], "source_unreadable"
    if not names:
        return [], "source_missing"
    files = names[-max(int(days), 1):]
    out: List[Dict[str, Any]] = []
    read_errors = 0
    for name in files:
        path = os.path.join(events_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    if trace_id not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    data = rec.get("data") or {}
                    if str(data.get("trace_id") or "") == trace_id:
                        out.append(rec)
        except Exception as exc:  # noqa: BLE001
            read_errors += 1
            logger.debug(f"verification events scan skipped {name}: {exc}")
    if read_errors and read_errors == len(files):
        return [], "source_unreadable"
    return out, None


def _candidate_ids_from_payload(payload: Any) -> List[str]:
    ids: List[str] = []
    if not isinstance(payload, dict):
        return ids
    for key in ("signal_id", "decision_id"):
        v = payload.get(key)
        if v:
            ids.append(str(v))
    ctx = payload.get("decision_context")
    if isinstance(ctx, dict):
        for key in ("signal_id", "decision_id"):
            v = ctx.get(key)
            if v:
                ids.append(str(v))
    return ids


def extra_decision_ids(attempts: Iterable[Any] = (), trade: Optional[Dict[str, Any]] = None,
                       trades: Iterable[Any] = (), orders: Iterable[Any] = ()) -> List[str]:
    """收集可与 decision_id 匹配的候选 ID（trades/attempts.signal_id 与 orders.raw_json 内 signal_id/decision_id）。"""
    ids: List[str] = []
    for a in attempts or ():
        if isinstance(a, dict) and a.get("signal_id"):
            ids.append(str(a["signal_id"]))
    trade_list = list(trades or ())
    if trade and trade not in trade_list:
        trade_list.append(trade)
    for t in trade_list:
        if isinstance(t, dict):
            for key in ("signal_id", "decision_id"):
                if t.get(key):
                    ids.append(str(t[key]))
    for o in orders or ():
        raw = o.get("raw_json") if isinstance(o, dict) else None
        if not raw:
            continue
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            continue
        ids.extend(_candidate_ids_from_payload(payload))
    return list(dict.fromkeys(ids))


def build_stage_status(present: Dict[str, bool], counts: Dict[str, int],
                       source_status: Dict[str, Optional[str]]) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """生成六阶段 stage_status 与 missing（缺失阶段→原因），顺序固定为 STAGE_ORDER。"""
    missing: Dict[str, str] = {}
    stage_status: List[Dict[str, Any]] = []
    for stage in STAGE_ORDER:
        ok = bool(present.get(stage))
        reason = "ok" if ok else (source_status.get(stage) or "no_match")
        if not ok:
            missing[stage] = reason
        stage_status.append({
            "stage": stage,
            "label": STAGE_LABELS[stage],
            "present": ok,
            "count": int(counts.get(stage) or 0),
            "reason": reason,
        })
    return stage_status, missing


def build_missing_text(missing: Optional[Dict[str, str]]) -> str:
    """把 missing 渲染成显式中文提示（按六阶段顺序）：缺失阶段：<标签>（<原因>）、…"""
    if not missing:
        return ""
    parts: List[str] = []
    for stage in STAGE_ORDER:
        if stage in missing:
            reason = str(missing.get(stage) or "no_match")
            parts.append(f"{STAGE_LABELS.get(stage, stage)}（{MISSING_REASON_TEXT.get(reason, reason)}）")
    for stage, reason in missing.items():
        if stage not in STAGE_ORDER:
            parts.append(f"{stage}（{MISSING_REASON_TEXT.get(str(reason), str(reason))}）")
    return ("缺失阶段：" + "、".join(parts)) if parts else ""
