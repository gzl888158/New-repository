"""
企业级告警自动评估引擎
========================
周期性采集核心风险/交易/系统指标，自动调用 AlertRegistry.evaluate()，
实现告警的自动触发（不再依赖手动评估）。

设计原则：
- 只采集 dashboard 进程能可靠获取的指标（账户/风险/交易统计/系统资源/DB），
  需要主进程内存态内部状态的指标（滑点/信号执行率/凯利等）不在此采集，
  仍可通过 /api/alert_evaluate 手动评估。
- 采集失败不抛异常，降级为不传该指标（保留 debug 日志便于排障）。

企业级强化：
- 所有 float()/int() 直转改为 safe_float/safe_int，防止 DB 返回畸形值崩溃
- 静默 except 补充 debug 日志（不改变降级行为）
- alert.value/threshold 格式化前经 safe_finite 过滤，避免 nan/inf 污染通知
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from loguru import logger

from eval._base import safe_float, safe_int, safe_finite

try:
    import psutil
    _HAS_PSUTIL = True
except Exception:  # pragma: no cover
    _HAS_PSUTIL = False


# 最近一次自动评估结果（供 SSE/API 读取，线程安全由调用方保证）
_latest_triggered: list = []
_latest_evaluate_time: Optional[str] = None
_state_lock = None

# 策略质量指标（期望值/盈亏比/胜率）上报所需的最小样本数，避免小样本误报
_MIN_SAMPLE = 5
# 策略质量指标统计窗口（小时）：仅统计近 N 小时成交，避免历史回撤期亏损永久拖累期望值导致误暂停
_QUALITY_WINDOW_HOURS = 24


def _get_state_lock():
    global _state_lock
    if _state_lock is None:
        import threading
        _state_lock = threading.Lock()
    return _state_lock


def get_latest_triggered() -> Dict[str, Any]:
    """获取最近一次自动评估触发的告警"""
    with _get_state_lock():
        return {
            "triggered_alerts": [a for a in _latest_triggered],
            "count": len(_latest_triggered),
            "evaluate_time": _latest_evaluate_time,
            "auto": True,
        }


def _get_db_path(engine) -> Optional[str]:
    """从 DashboardEngine 解析 DB 绝对路径"""
    p = getattr(engine, "_db_path", None)
    if p:
        return p
    return None


def _query_db(db_path: str, sql: str, params=()):
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _collect_trade_metrics(db_path: str, equity: float) -> Dict[str, float]:
    """从 trade_records 采集交易统计指标（连亏、无成交时长、小时亏损）"""
    metrics: Dict[str, float] = {}
    try:
        rows = _query_db(
            db_path,
            "SELECT pnl, close_time FROM trade_records "
            "WHERE status='closed' AND pnl IS NOT NULL "
            "ORDER BY close_time DESC LIMIT 200",
        )

        # 连续亏损笔数
        consec = 0
        for r in rows:
            if safe_float(r["pnl"], 0.0) < 0:
                consec += 1
            else:
                break
        metrics["consecutive_losses"] = float(consec)

        # 距最近一次成交的小时数
        if rows and rows[0]["close_time"]:
            try:
                dt = datetime.fromisoformat(str(rows[0]["close_time"]))
                metrics["hours_since_last_trade"] = max(
                    0.0, (datetime.now() - dt).total_seconds() / 3600.0
                )
            except Exception as e:
                logger.debug(f"alert_evaluator: parse close_time failed: {type(e).__name__}: {e}")

        # 近 1 小时净亏损幅度（正值）
        cutoff = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        row = _query_db(
            db_path,
            "SELECT SUM(pnl) AS s FROM trade_records "
            "WHERE status='closed' AND close_time >= ? AND pnl IS NOT NULL",
            (cutoff,),
        )
        if row and row[0]["s"] is not None:
            hour_pnl = safe_float(row[0]["s"], 0.0)
            if equity > 0 and hour_pnl < 0:
                metrics["hourly_loss_pct"] = abs(hour_pnl) / equity
    except Exception as e:
        logger.debug(f"alert_evaluator: trade metrics error: {type(e).__name__}: {e}")
    return metrics


def _collect_strategy_quality_metrics(db_path: str) -> Dict[str, float]:
    """采集策略质量指标（期望值 / 盈亏比 / 胜率）。

    仅统计近 _QUALITY_WINDOW_HOURS 小时的成交，并在样本充足（>= _MIN_SAMPLE）
    时上报，避免历史回撤期亏损永久拖累期望值导致误暂停、也避免小样本误报。
    """
    metrics: Dict[str, float] = {}
    try:
        cutoff = (datetime.now() - timedelta(hours=_QUALITY_WINDOW_HOURS)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        rows = _query_db(
            db_path,
            "SELECT pnl FROM trade_records "
            "WHERE status='closed' AND pnl IS NOT NULL AND close_time >= ?",
            (cutoff,),
        )
        pnls = [safe_float(r["pnl"], 0.0) for r in rows]
        total = len(pnls)
        if total < _MIN_SAMPLE:
            return metrics

        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        total_pnl = sum(pnls)

        metrics["win_rate"] = len(wins) / total
        # 期望值：平均每笔净盈亏（USDT）
        metrics["expectancy_usdt"] = total_pnl / total

        avg_win = (sum(wins) / len(wins)) if wins else 0.0
        avg_loss = (sum(abs(p) for p in losses) / len(losses)) if losses else 0.0
        # 仅在有亏损时产出利润因子（有盈无亏不触发 low_profit_factor）
        if avg_loss > 0:
            metrics["profit_factor"] = avg_win / avg_loss
    except Exception as e:
        logger.debug(f"alert_evaluator: strategy quality metrics error: {type(e).__name__}: {e}")
    return metrics


def _collect_system_metrics() -> Dict[str, float]:
    """采集系统资源指标（psutil，可选）"""
    metrics: Dict[str, float] = {}
    if not _HAS_PSUTIL:
        return metrics
    try:
        metrics["memory_usage_pct"] = safe_float(psutil.virtual_memory().percent, 0.0)
        metrics["cpu_usage_pct"] = safe_float(psutil.cpu_percent(interval=None), 0.0)
        disk_path = os.path.splitdrive(os.path.abspath("."))[0] + "\\" or "C:\\"
        metrics["disk_free_gb"] = safe_float(psutil.disk_usage(disk_path).free, 0.0) / (1024 ** 3)

        # 主交易进程存活检测：是否存在命令行含 main.py/start.py 的 python 进程
        trading_alive = 0
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (proc.info.get("name") or "").lower()
                cmdline = " ".join(proc.info.get("cmdline") or [])
                if ("python" in name) and ("main.py" in cmdline or "start.py" in cmdline):
                    trading_alive = 1
                    break
            except Exception:
                continue
        metrics["trading_process"] = float(trading_alive)
    except Exception as e:
        logger.debug(f"alert_evaluator: system metrics error: {type(e).__name__}: {e}")
    return metrics


# #298: 判据证据面——告警值一旦能下发 global_pause，就必须事后回答"分子是谁、分母是谁、
# 分母有多新、这个文件是谁写的"。历史教训：11-24 10:24:29 的 0.7007 是单测 fixture 顶掉
# 分母（100.0）后算出来的，磁盘上唯一可读的 `current_drawdown` 只有 0.0015（#301/#298）。
_CRITERION_EVIDENCE: Dict[str, Any] = {}
# 判据面要读的键：无论文件读不读得到，这几个键都以诚实形态存在
_RISK_STATUS_KEYS = (
    "effective_peak", "peak_equity", "initial_capital", "current_equity",
    "current_drawdown", "is_paused", "last_update",
)


def _self_identity() -> Dict[str, Any]:
    """本进程声明的身份（#298/#288）；未认领＝unknown，取证字段不替实盘猜测。"""
    from kernel.unified_layer import writer_identity

    return writer_identity()


def _risk_status_evidence() -> Dict[str, Any]:
    """只读 `data/risk_status.json` 的原始形状，失败落成诚实形态而不是 0。"""
    path = os.path.abspath(os.path.join("data", "risk_status.json"))
    # `writer` 在任何形状下都存在：消费方拿到 None 就得自己再判一次，
    # 而「读不到写主」本身就是 #298 要报的结论（#263 折叠成 0 同一课）。
    ev: Dict[str, Any] = {
        "path": path,
        "writer": {"role": "unknown", "pid": 0, "claimed": False, "field_present": False},
        "age_seconds": None,
        **{k: None for k in _RISK_STATUS_KEYS},
    }
    if not os.path.exists(path):
        ev["shape"] = "file_missing"
        return ev
    try:
        with open(path, "r", encoding="utf-8") as f:
            status = json.load(f)
    except Exception as e:
        ev["shape"] = "parse_error"
        ev["error"] = f"{type(e).__name__}: {e}"
        return ev
    ev["shape"] = "ok"
    for key in _RISK_STATUS_KEYS:
        ev[key] = status.get(key)
    # #298/#288 装载判据：writer 块缺失＝落盘方仍是旧代码，读到的分母无法归主
    writer = status.get("writer")
    ev["writer"] = writer if isinstance(writer, dict) else {
        "role": "unknown", "pid": 0, "claimed": False, "field_present": False,
    }
    try:
        ev["age_seconds"] = round(
            (datetime.now() - datetime.fromisoformat(str(ev.get("last_update")))).total_seconds(), 1
        )
    except Exception:
        ev["age_seconds"] = None
    return ev


def _drawdown_criterion(numerator: float, value: float) -> Dict[str, Any]:
    """把 `drawdown_pct` 这一次读数拆成分子/分母/来源/新鲜度/写主，供下发与审计复读。"""
    st = _risk_status_evidence()
    denom = safe_float(st.get("effective_peak"), 0.0)
    out: Dict[str, Any] = {
        "metric": "drawdown_pct",
        "value": round(safe_finite(value, 0.0), 6),
        "numerator": numerator,
        "numerator_source": "dashboard get_account_snapshot().total_equity",
        "denominator": denom,
        "denominator_source": f"{st.get('path')}#effective_peak",
        "denominator_shape": st.get("shape"),
        "denominator_writer": st.get("writer"),
        "risk_status_age_seconds": st.get("age_seconds"),
        "risk_status_is_paused": st.get("is_paused"),
        "engine_reported_current_drawdown": st.get("current_drawdown"),
        "denominators_not_used": {
            "effective_peak": denom,
            "peak_equity": st.get("peak_equity"),
            "initial_capital": st.get("initial_capital"),
        },
        "collected_at": datetime.now().isoformat(),
        "collected_by": _self_identity(),
    }
    if denom > 0:
        out["recomputed"] = round(max(0.0, (denom - numerator) / denom), 6)
        out["recomputed_matches"] = out["recomputed"] == out["value"]
    return out


def _collect_account_metrics(engine) -> Dict[str, float]:
    """从 DashboardEngine 采集账户/风险指标（杠杆与多空比只算合约腿：现货持币不是杠杆敞口）"""
    metrics: Dict[str, float] = {}
    try:
        snapshot = engine.get_account_snapshot()
        equity = safe_float(getattr(snapshot, "total_equity", 0), 0.0)
        if equity <= 0:
            return metrics

        # 杠杆（持仓最大杠杆）
        try:
            pos_dist = engine.get_position_distribution()
            positions = [p for p in (pos_dist.get("positions", []) if isinstance(pos_dist, dict) else []) if p.get("inst_type") != "SPOT"]
            max_lev = 1
            long_cnt = 0
            short_cnt = 0
            max_pos_loss = 0.0
            for p in positions:
                lev = safe_int(p.get("leverage", 1), 1)
                max_lev = max(max_lev, lev)
                side = str(p.get("side", "long")).lower()
                if side == "short":
                    short_cnt += 1
                else:
                    long_cnt += 1
                # 单仓位亏损比例（正值）
                pnl_pct = safe_float(p.get("pnl_pct", 0), 0.0)
                if pnl_pct < 0:
                    max_pos_loss = max(max_pos_loss, abs(pnl_pct))
            metrics["leverage"] = float(max_lev)
            if long_cnt + short_cnt > 0:
                metrics["long_short_ratio"] = float(long_cnt) / max(float(short_cnt), 1.0)
            if max_pos_loss > 0:
                metrics["position_loss_pct"] = max_pos_loss
        except Exception as e:
            logger.debug(f"alert_evaluator: position distribution parse failed: {type(e).__name__}: {e}")

        # 保证金可用占比（越高越安全，低于 50% 触发 margin_call_warning）
        metrics["margin_rate"] = safe_float(getattr(snapshot, "margin_ratio", 0), 0.0)

        # 日内亏损幅度（正值）
        realized_today = safe_float(getattr(snapshot, "realized_pnl_today", 0), 0.0)
        if realized_today < 0:
            metrics["daily_loss_pct"] = abs(realized_today) / equity

        # 当前回撤
        try:
            risk = engine.get_risk_dashboard()
            rm = risk.get("risk_metrics", {}) if isinstance(risk, dict) else {}
            dd = safe_float(rm.get("current_drawdown", 0), 0.0)
            if dd > 0:
                metrics["drawdown_pct"] = dd
                # #298: 这个值会直接决定要不要下发 global_pause，必须能事后回答
                # "分子是谁、分母是谁、分母有多新"——#301 就是分母被单测 fixture 顶成
                # 100.0，(100.0−29.93)/100.0=0.7007 把实盘暂停了，磁盘上却只有 0.0015。
                _CRITERION_EVIDENCE["drawdown_pct"] = _drawdown_criterion(equity, dd)
        except Exception as e:
            logger.debug(f"alert_evaluator: risk dashboard parse failed: {type(e).__name__}: {e}")
    except Exception as e:
        logger.debug(f"alert_evaluator: account metrics error: {type(e).__name__}: {e}")
    return metrics


def collect_alert_metrics(engine) -> Dict[str, float]:
    """汇总采集所有可用的告警指标"""
    metrics: Dict[str, float] = {}

    account = _collect_account_metrics(engine)
    metrics.update(account)

    equity = 0.0
    try:
        snap = engine.get_account_snapshot()
        equity = safe_float(getattr(snap, "total_equity", 0), 0.0)
    except Exception as e:
        logger.debug(f"alert_evaluator: account snapshot failed: {type(e).__name__}: {e}")

    db_path = _get_db_path(engine)
    if db_path:
        metrics.update(_collect_trade_metrics(db_path, equity))
        metrics.update(_collect_strategy_quality_metrics(db_path))
        try:
            _query_db(db_path, "SELECT 1")
            metrics["db_connected"] = 1.0
        except Exception as e:
            logger.debug(f"alert_evaluator: db connectivity check failed: {type(e).__name__}: {e}")
            metrics["db_connected"] = 0.0

    metrics.update(_collect_system_metrics())
    return metrics


# 触发全局暂停的动作标识：仅当规则自身 actions 声明了「暂停交易/暂停新开仓/暂停1小时」
# 才下发 global_pause，避免把 margin_call_warning(减仓)、trading_process_down(仅通知)
# 等规则误判为暂停，导致小账户被长期暂停或重启即暂停。
_PAUSE_ACTIONS = ("pause_trading", "pause_new_entries", "pause_trading_1h")
# 同一规则在 N 秒内不重复下发干预信号
_DISPATCH_INTERVAL = 600
_dispatched_rules: Dict[str, float] = {}


def _dispatch_alert_actions(triggered) -> int:
    """将「明确要求暂停交易」的告警下发为干预信号（告警→交易动作闭环）。"""
    if not triggered:
        return 0

    actionable = [
        a for a in triggered
        if any(act in _PAUSE_ACTIONS for act in (a.actions or []))
    ]
    if not actionable:
        return 0

    now = time.time()
    dispatched = 0
    for alert in actionable:
        action = "global_pause"
        if now - _dispatched_rules.get(alert.rule_name, 0.0) < _DISPATCH_INTERVAL:
            continue

        # 企业级：value/threshold 经 safe_finite 过滤，避免 nan/inf 污染通知与历史
        val = safe_finite(getattr(alert, "value", 0.0), 0.0)
        thr = safe_finite(getattr(alert, "threshold", 0.0), 0.0)
        reason = (f"[自动告警] {alert.description} "
                  f"(metric={alert.metric}, value={val:.4f}, "
                  f"threshold={thr})")
        # #298: 暂停判据的分子/分母/来源/新鲜度/写主随下发一起落盘，
        # 否则运营只能看到一个无法复核的 0.7007。
        criterion = dict(_CRITERION_EVIDENCE.get(alert.metric) or {})
        criterion.update({
            "rule": alert.rule_name,
            "severity": alert.severity,
            "dispatched_at": datetime.now().isoformat(),
            "dispatched_by": _self_identity(),
            "dispatch_interval_seconds": _DISPATCH_INTERVAL,
        })

        # 写入干预信号文件
        try:
            sig_path = "./data/intervention_signal.json"
            os.makedirs(os.path.dirname(sig_path), exist_ok=True)
            with open(sig_path, "w", encoding="utf-8") as f:
                json.dump({
                    "action": action,
                    "timestamp": now,
                    "requested_at": datetime.now().isoformat(),
                    "source": "alert_engine",
                    "reason": reason,
                    "criterion": criterion,
                    "confirmed": False,
                }, f, ensure_ascii=False)
        except Exception as e:
            logger.error(f"告警干预信号写入失败: {e}")
            continue

        # 追加干预历史
        try:
            hist_path = "./data/intervention_history.json"
            history = []
            if os.path.exists(hist_path):
                try:
                    with open(hist_path, "r", encoding="utf-8") as f:
                        history = json.load(f)
                except Exception:
                    history = []
            history.append({
                "timestamp": datetime.now().isoformat(),
                "action": action,
                "reason": reason,
                "criterion": criterion,
            })
            with open(hist_path, "w", encoding="utf-8") as f:
                json.dump(history[-100:], f, ensure_ascii=False)
        except Exception as e:
            logger.debug(f"告警干预历史追加失败: {e}")

        _dispatched_rules[alert.rule_name] = now
        dispatched += 1
        logger.warning(f"[告警闭环] {alert.rule_name}({alert.severity}) → {action}")

    return dispatched


# ============================================================
# 告警 → 通知渠道（Webhook/Telegram）闭环
# ============================================================

_SEVERITY_MAP = {
    "info": "INFO",
    "warning": "WARNING",
    "critical": "CRITICAL",
    "emergency": "EMERGENCY",
}


def _format_alert_message(alert) -> str:
    """将 TriggeredAlert 格式化为人类可读的通知文本"""
    esc = " [已升级]" if getattr(alert, "escalated", False) else ""
    val = safe_finite(getattr(alert, "value", 0.0), 0.0)
    return (
        f"告警: {alert.rule_name}{esc} ({alert.severity})\n"
        f"{alert.description}\n"
        f"metric={alert.metric} value={val:.4f} "
        f"threshold={alert.threshold} {alert.comparison}"
    )


def notify_triggered_alerts(triggered, notifier) -> int:
    """将触发的告警推送到通知渠道（Webhook/Telegram），打通闭环。"""
    if not triggered or notifier is None:
        return 0

    async def _send():
        sent = 0
        for alert in triggered:
            severity = _SEVERITY_MAP.get(alert.severity, "WARNING")
            try:
                await notifier.send_alert(
                    alert_type=f"ALERT_{alert.rule_name.upper()}",
                    message=_format_alert_message(alert),
                    severity=severity,
                    symbol="",
                    metadata=alert.to_dict(),
                )
                sent += 1
            except Exception as e:
                logger.warning(f"告警通知投递失败 {alert.rule_name}: {e}")
        return sent

    try:
        # 评估线程中无运行中的事件循环，用短生命周期 loop 同步执行异步投递
        return asyncio.run(_send())
    except Exception as e:
        logger.warning(f"告警通知分发异常: {e}")
        return 0


def run_alert_evaluator(engine, interval: int = 60, stop_event=None, notifier=None):
    """后台循环：周期采集指标 → 自动评估 → 记录触发 → 干预信号 → 通知渠道"""
    from monitoring.alert_registry import get_alert_registry

    registry = get_alert_registry()
    logger.info(f"告警自动评估引擎已启动（周期 {interval}s）")

    while stop_event is None or not stop_event.is_set():
        try:
            metrics = collect_alert_metrics(engine)
            triggered = registry.evaluate(metrics)
            _dispatch_alert_actions(triggered)
            if notifier is not None:
                notify_triggered_alerts(triggered, notifier)

            global _latest_triggered, _latest_evaluate_time
            with _get_state_lock():
                _latest_triggered = [a.to_dict() for a in triggered]
                _latest_evaluate_time = datetime.now().isoformat()
        except Exception as e:
            logger.error(f"告警自动评估异常: {type(e).__name__}: {e}")

        # 分段休眠，便于快速响应 stop_event
        slept = 0
        while slept < interval:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(1)
            slept += 1
