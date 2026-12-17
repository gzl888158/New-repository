"""r129 B1/1b: 开单验证只读聚合 + 三只读接口。

职责：把"决策 → 拒单/下单 → 成交 → 交易结果"按 trace_id 聚合成
时间线，并提供当日漏斗摘要与最近验证列表，供看板展示。

纯只读：仅 SELECT / 读 JSONL；不下单、不撤单、不写任何库。
数据源：
- data/events/events_*.jsonl（事件溯源，含 trace_id，预过滤控制 p95<1s）
- data/trading.db：order_attempts / fill_quality / trades
- data/orders.db：orders（交易所单号、状态）
- data/decision_audit_chain.json：审计链（context.trace_id 匹配）
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from flask import jsonify, request
from loguru import logger

from . import verification_trace_support as _trace_support

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ───────────────────── 默认路径（模块级，测试可 patch） ─────────────────────

def _default_events_dir() -> str:
    return os.path.join(_ROOT, "data", "events")


def _default_trading_db() -> str:
    return os.path.join(_ROOT, "data", "trading.db")


def _default_orders_db() -> str:
    return os.path.join(_ROOT, "data", "orders.db")


def _default_audit_json() -> str:
    return os.path.join(_ROOT, "data", "decision_audit_chain.json")


# ───────────────────── 低层读取 ─────────────────────

def _query(db_path: Optional[str], sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """只读查询（连接即用即关；异常返回空列表，绝不向调用方抛出）。"""
    if not db_path or not os.path.exists(db_path):
        return []
    try:
        conn = sqlite3.connect(db_path, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"verification query failed ({os.path.basename(str(db_path))}): {e}")
        return []


def _events_for_trace(trace_id: str, events_dir: str, days: int = 7) -> List[Dict[str, Any]]:
    """从按日落盘的 events_*.jsonl 中提取指定 trace 的事件（子串预过滤）。"""
    if not events_dir or not os.path.isdir(events_dir):
        return []
    try:
        files = sorted(
            f for f in os.listdir(events_dir)
            if f.startswith("events_") and f.endswith(".jsonl")
        )[-max(int(days), 1):]
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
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
                    if str(data.get("trace_id") or "") != trace_id:
                        continue
                    out.append(rec)
        except Exception as e:
            logger.debug(f"verification events scan skipped {name}: {e}")
    return out


def _decision_for_trace(trace_id: str, audit_json: str,
                        extra_ids: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """从审计链快照中找 trace 对应的决策条目（context.trace_id 或 decision_id 匹配）。"""
    if not audit_json or not os.path.exists(audit_json):
        return None
    try:
        with open(audit_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.debug(f"verification audit chain read failed: {e}")
        return None
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return None
    ids = set(extra_ids or ())
    for entry in reversed(entries):
        if not isinstance(entry, dict):
            continue
        ctx = entry.get("context") or {}
        if isinstance(ctx, dict) and str(ctx.get("trace_id") or "") == trace_id:
            return entry
        if str(entry.get("decision_id") or "") in ids:
            return entry
    return None


# ───────────────────── 时间线聚合 ─────────────────────

def build_trace_timeline(trace_id: str, events_dir: Optional[str] = None,
                         trading_db: Optional[str] = None,
                         orders_db: Optional[str] = None,
                         audit_json: Optional[str] = None,
                         days: int = 7) -> Dict[str, Any]:
    """按 trace_id 聚合六阶段：审计链决策 → order_attempts → orders → fill_quality → trades → events 事件流。

    r190：所有阶段显式给出可用性/命中状态（stage_status）；缺失阶段写入 missing（含原因）并渲染
    missing_text 中文提示；events 纳入 found；epoch 订单时间归一后按真实时刻排序；trades 多条全聚合。
    """
    events_dir = events_dir or _default_events_dir()
    trading_db = trading_db or _default_trading_db()
    orders_db = orders_db or _default_orders_db()
    audit_json = audit_json or _default_audit_json()

    events, ev_status = _trace_support.events_with_status(trace_id, events_dir, days=days)
    attempts, att_status = _trace_support.query_with_status(
        trading_db,
        "SELECT * FROM order_attempts WHERE trace_id = ? ORDER BY ts ASC, id ASC",
        (trace_id,),
    )
    orders, ord_status = _trace_support.query_with_status(
        orders_db,
        "SELECT * FROM orders WHERE trace_id = ? ORDER BY create_time ASC",
        (trace_id,),
    )
    trades, trd_status = _trace_support.query_with_status(
        trading_db,
        "SELECT * FROM trades WHERE trace_id = ? ORDER BY exit_time DESC",
        (trace_id,),
    )
    trade = trades[0] if trades else None

    exchange_ids = [str(o.get("exchange_order_id")) for o in orders if o.get("exchange_order_id")]
    if exchange_ids:
        placeholders = ",".join("?" for _ in exchange_ids)
        fills, fil_status = _trace_support.query_with_status(
            trading_db,
            f"SELECT * FROM fill_quality WHERE order_id IN ({placeholders}) ORDER BY timestamp ASC",
            tuple(exchange_ids),
        )
    else:
        fills, fil_status = [], _trace_support.probe_sqlite_source(trading_db, "fill_quality")

    entries, audit_status = _trace_support.load_audit_entries(audit_json)
    extra_ids = _trace_support.extra_decision_ids(attempts, trade, trades, orders)
    decision = _trace_support.find_decision(entries, trace_id, extra_ids) if entries else None

    raw_timeline: List[tuple] = []

    def _add(ts: Any, stage: str, summary: str, **extra: Any) -> None:
        item = {"ts": _trace_support.normalize_ts(ts), "stage": stage, "summary": summary}
        item.update({k: v for k, v in extra.items() if v is not None})
        raw_timeline.append((_trace_support.to_epoch(ts), item))

    if decision:
        _add(decision.get("timestamp"), "decision",
             f"{decision.get('decision_type', '')} {decision.get('direction', '')}".strip()
             or "decision",
             symbol=decision.get("symbol"),
             decision_id=decision.get("decision_id"))
    for e in events:
        data = e.get("data") or {}
        label = str(e.get("event_type") or "")
        detail = data.get("reason_code") or data.get("reason") or data.get("layer") or ""
        _add(e.get("timestamp"), "event", f"{label} {detail}".strip(),
             event_type=label)
    for a in attempts:
        detail = a.get("reason_code") or a.get("order_type") or ""
        _add(a.get("ts"), "attempt", f"{a.get('event_type', '')} {detail}".strip())
    for o in orders:
        _add(o.get("create_time"), "order",
             f"{o.get('side', '')} {o.get('order_type', '')} {o.get('status', '')}".strip(),
             exchange_order_id=o.get("exchange_order_id"))
    for fl in fills:
        _add(fl.get("timestamp"), "fill",
             f"filled {fl.get('filled_price')} (expected {fl.get('expected_price')})",
             exchange_order_id=fl.get("order_id"))
    for tr in trades:
        _add(tr.get("exit_time"), "trade",
             f"pnl={tr.get('pnl_usdt')} exit={tr.get('exit_reason')}",
             trade_id=tr.get("trade_id"))

    raw_timeline.sort(key=lambda pair: (pair[0] is None, pair[0] if pair[0] is not None else 0.0))
    timeline = [item for _epoch, item in raw_timeline]

    counts = {
        "decision": 1 if decision else 0,
        "attempts": len(attempts),
        "orders": len(orders),
        "fills": len(fills),
        "trade": len(trades),
        "events": len(events),
    }
    present = {k: v > 0 for k, v in counts.items()}
    source_status = {
        "decision": audit_status,
        "attempts": att_status,
        "orders": ord_status,
        "fills": fil_status,
        "trade": trd_status,
        "events": ev_status,
    }
    stage_status, missing = _trace_support.build_stage_status(present, counts, source_status)

    return {
        "trace_id": trace_id,
        "found": any(present.values()),
        "stages": {
            "decision": decision,
            "attempts": attempts,
            "orders": orders,
            "fills": fills,
            "trade": trade,
            "trades": trades,
            "events": events,
        },
        "timeline": timeline,
        "missing": missing,
        "missing_text": _trace_support.build_missing_text(missing),
        "stage_status": stage_status,
        "events_count": len(events),
    }


# ───────────────────── 最近验证列表 ─────────────────────

def build_recent_verifications(trading_db: Optional[str] = None,
                               limit: int = 50, days: int = 7) -> List[Dict[str, Any]]:
    """最近窗口内按 trace_id 聚合的开单验证概览（新→旧）。"""
    trading_db = trading_db or _default_trading_db()
    cutoff = (datetime.now() - timedelta(days=max(int(days), 1))).isoformat(timespec="seconds")
    rows = _query(
        trading_db,
        "SELECT trace_id, symbol, strategy, event_type, layer, reason_code, ts "
        "FROM order_attempts WHERE trace_id IS NOT NULL AND trace_id != '' AND ts >= ? "
        "ORDER BY ts DESC LIMIT 5000",
        (cutoff,),
    )
    agg: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        tid = str(r.get("trace_id"))
        item = agg.get(tid)
        if item is None:
            item = {
                "trace_id": tid,
                "symbol": r.get("symbol") or "",
                "strategy": r.get("strategy") or "",
                "first_ts": r.get("ts") or "",
                "last_ts": r.get("ts") or "",
                "placed": False,
                "rejected": False,
                "filled": False,
                "cancelled": False,
                "reject_layers": [],
                "reason_code": "",
            }
            agg[tid] = item
        ts = r.get("ts") or ""
        if ts and ts > item["last_ts"]:
            item["last_ts"] = ts
        if ts and (not item["first_ts"] or ts < item["first_ts"]):
            item["first_ts"] = ts
        et = str(r.get("event_type") or "")
        if et == "order_placed":
            item["placed"] = True
        elif et in ("order_rejected", "signal_rejected"):
            item["rejected"] = True
            layer = str(r.get("layer") or "signal_processor")
            if layer not in item["reject_layers"]:
                item["reject_layers"].append(layer)
            if not item["reason_code"]:
                item["reason_code"] = str(r.get("reason_code") or "")
        elif et == "order_filled":
            item["filled"] = True
        elif et == "order_cancelled":
            item["cancelled"] = True
    items = sorted(agg.values(), key=lambda x: x["last_ts"], reverse=True)
    return items[:max(int(limit), 1)]


# ───────────────────── 当日漏斗摘要 ─────────────────────

def _percentiles(values: List[float]) -> Dict[str, float]:
    if not values:
        return {"p50": 0.0, "p90": 0.0, "p99": 0.0, "count": 0}
    vals = sorted(values)
    n = len(vals)

    def _p(p: float) -> float:
        idx = min(int(n * p / 100.0), n - 1)
        return round(vals[idx], 3)

    return {"p50": _p(50), "p90": _p(90), "p99": _p(99), "count": n}


def build_verification_summary(date: Optional[str] = None,
                               trading_db: Optional[str] = None,
                               orders_db: Optional[str] = None) -> Dict[str, Any]:
    """当日开单漏斗摘要：事件计数 / Top 拒因层 / 滑点分位 / trace 覆盖率。"""
    trading_db = trading_db or _default_trading_db()
    orders_db = orders_db or _default_orders_db()
    day = date or datetime.now().date().isoformat()
    like = f"{day}%"

    attempt_rows = _query(
        trading_db,
        "SELECT event_type, count(*) AS n FROM order_attempts "
        "WHERE ts LIKE ? GROUP BY event_type",
        (like,),
    )
    fallback_window = "date"
    if not attempt_rows:
        # 请求日无数据时回退最近全量（看板空白兜底；响应显式标注窗口）
        attempt_rows = _query(
            trading_db,
            "SELECT event_type, count(*) AS n FROM order_attempts GROUP BY event_type",
        )
        fallback_window = "latest"
    attempts = {str(r["event_type"]): int(r["n"] or 0) for r in attempt_rows}

    reject_rows = _query(
        trading_db,
        "SELECT layer, count(*) AS n FROM order_attempts "
        "WHERE ts LIKE ? AND event_type IN ('signal_rejected', 'order_rejected') "
        "GROUP BY layer ORDER BY n DESC LIMIT 10",
        (like,),
    )
    reason_rows = _query(
        trading_db,
        "SELECT reason_code, count(*) AS n FROM order_attempts "
        "WHERE ts LIKE ? AND event_type IN ('signal_rejected', 'order_rejected') "
        "GROUP BY reason_code ORDER BY n DESC LIMIT 10",
        (like,),
    )

    slippage_rows = _query(
        trading_db,
        "SELECT raw_slippage, abs_slippage FROM fill_quality WHERE timestamp LIKE ?",
        (like,),
    )
    bps: List[float] = []
    for r in slippage_rows:
        v = r.get("abs_slippage")
        if v is None:
            v = r.get("raw_slippage")
        try:
            bps.append(abs(float(v)) * 10000.0)
        except (TypeError, ValueError):
            continue

    order_rows = _query(
        orders_db,
        "SELECT status, count(*) AS n FROM orders WHERE create_time LIKE ? GROUP BY status",
        (like,),
    )

    trade_rows = _query(
        trading_db,
        "SELECT count(*) AS total, "
        "sum(CASE WHEN trace_id IS NOT NULL AND trace_id != '' THEN 1 ELSE 0 END) AS with_trace "
        "FROM trades WHERE exit_time LIKE ?",
        (like,),
    )
    total_trades = int((trade_rows[0].get("total") or 0)) if trade_rows else 0
    with_trace = int((trade_rows[0].get("with_trace") or 0)) if trade_rows else 0

    return {
        "date": day,
        "window": fallback_window,
        "attempts": attempts,
        "top_reject_layers": [
            {"layer": str(r["layer"] or ""), "count": int(r["n"] or 0)} for r in reject_rows],
        "top_reject_reasons": [
            {"reason_code": str(r["reason_code"] or ""), "count": int(r["n"] or 0)}
            for r in reason_rows],
        "slippage_bps": _percentiles(bps),
        "orders_by_status": {str(r["status"] or ""): int(r["n"] or 0) for r in order_rows},
        "trade_trace_coverage": {
            "total": total_trades,
            "with_trace": with_trace,
            "pct": round(with_trace / total_trades * 100.0, 1) if total_trades else 0.0,
        },
    }


# ───────────────────── 路由 ─────────────────────

def register_routes(app):
    @app.route("/api/verification/trace/<trace_id>", methods=["GET"])
    def verification_trace(trace_id):
        try:
            days = int(request.args.get("days", 7))
        except (TypeError, ValueError):
            days = 7
        return jsonify(build_trace_timeline(trace_id, days=max(min(days, 30), 1)))

    @app.route("/api/verification/recent", methods=["GET"])
    def verification_recent():
        try:
            limit = int(request.args.get("limit", 50))
            days = int(request.args.get("days", 7))
        except (TypeError, ValueError):
            limit, days = 50, 7
        items = build_recent_verifications(limit=max(min(limit, 200), 1),
                                           days=max(min(days, 30), 1))
        return jsonify({"items": items, "count": len(items)})

    @app.route("/api/verification/summary", methods=["GET"])
    def verification_summary():
        day = request.args.get("date") or None
        return jsonify(build_verification_summary(date=day))
