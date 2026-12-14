"""#15 开单尝试漏斗结构化落库（SQLite order_attempts）。

生产痛点（2026-10-11 分析）：trading.db 只持久化 closed 成交，信号→门禁→
报单→拒绝/撤单的中间环节全黑（trading_signals 表 0 行），漏斗转化只能靠
grep 日志手工聚合。本跟踪器订阅事件总线，把四类关键事件写入 order_attempts：

    SIGNAL_REJECTED  信号层丢弃（死信/聚焦门/信号黑名单）
    ORDER_REJECTED   执行层门禁拒绝（成本/智能体/陈旧价/波动率/保证金…）
    ORDER_PLACED     实际发往交易所
    ORDER_FILLED     成交回报
    ORDER_CANCELLED  撤单/过期回报（#18：post_only 秒撤与超时撤单不再黑）

设计纪律：纯增量观测设施——短连接写库、异常静默（总线也兜底），绝不在
交易热路径抛错；与 fill_quality/trades 同库（data/trading.db）便于 JOIN 分析。
"""
import json
import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

from kernel.unified_layer import Event, EventType

_SCHEMA = """
CREATE TABLE IF NOT EXISTS order_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    trace_id TEXT,
    symbol TEXT,
    strategy TEXT,
    signal_type TEXT,
    direction TEXT,
    side TEXT,
    is_close INTEGER,
    layer TEXT,
    reason_code TEXT,
    reason TEXT,
    order_type TEXT,
    price REAL,
    filled_price REAL,
    quantity REAL,
    regime_confidence REAL,
    regime_phase TEXT,
    created_at TEXT,
    latency_breakdown TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempts_ts ON order_attempts(ts);
CREATE INDEX IF NOT EXISTS idx_attempts_symbol_ts ON order_attempts(symbol, ts);
CREATE INDEX IF NOT EXISTS idx_attempts_layer_ts ON order_attempts(layer, ts);
CREATE INDEX IF NOT EXISTS idx_attempts_trace ON order_attempts(trace_id);
"""

# #25: 旧库迁移——追加 regime_confidence/regime_phase 列（幂等，列已存在则跳过）
# r146/L8: 追加 latency_breakdown（分段延迟 JSON，纯观测）
_MIGRATIONS = [
    "ALTER TABLE order_attempts ADD COLUMN regime_confidence REAL",
    "ALTER TABLE order_attempts ADD COLUMN regime_phase TEXT",
    "ALTER TABLE order_attempts ADD COLUMN latency_breakdown TEXT",
]

_INSERT = """
INSERT INTO order_attempts (
    ts, event_type, trace_id, symbol, strategy, signal_type, direction, side,
    is_close, layer, reason_code, reason, order_type, price, filled_price,
    quantity, regime_confidence, regime_phase, created_at, latency_breakdown
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _f(value: Any) -> Optional[float]:
    """宽容浮点提取：None/脏值 → None（NaN 安全）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    return v


def _latency_json(value: Any) -> Optional[str]:
    """r146/L8: 分段延迟 → 紧凑 JSON 文本（None/脏值 → None，长度上限 2000）。"""
    if not value:
        return None
    if isinstance(value, str):
        return value[:2000]
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)[:2000]
    except (TypeError, ValueError):
        return None


def event_to_row(event_type_value: str, data: Dict[str, Any], ts: str) -> tuple:
    """把事件载荷映射为 order_attempts 行元组（纯函数，便于单测）。

    兼容执行层/信号层 payload 的字段命名差异（strategy vs strategy_name）。
    """
    d = data or {}
    is_close = d.get("is_close")
    if is_close is None:
        is_close = bool(d.get("reduce_only", False))
    price = _f(d.get("price"))
    filled_price = _f(d.get("filled_price"))
    if filled_price is None:
        filled_price = _f(d.get("avg_price"))
    return (
        ts,
        event_type_value,
        d.get("trace_id") or d.get("traceId"),
        d.get("symbol", ""),
        d.get("strategy") or d.get("strategy_name", ""),
        d.get("signal_type", ""),
        d.get("direction", ""),
        d.get("side", ""),
        1 if bool(is_close) else 0,
        d.get("layer", ""),
        d.get("reason_code", ""),
        str(d.get("reason", "") or "")[:500],
        d.get("order_type", ""),
        price,
        filled_price,
        _f(d.get("quantity")),
        _f(d.get("regime_confidence")),  # #25: regime 置信度（事件载荷可选携带）
        d.get("regime_phase", ""),        # #25: 趋势阶段
        datetime.now().isoformat(timespec="seconds"),
        _latency_json(d.get("latency_breakdown")),  # r146/L8: 分段延迟（末位追加）
    )


def build_rejected_payload(order_data: Dict[str, Any], *, layer: str,
                           reason_code: str, reason: str,
                           is_close: bool = False) -> Dict[str, Any]:
    """执行器各拒绝出口统一构造 ORDER_REJECTED 载荷（保证漏斗字段一致）。"""
    return {
        "trace_id": order_data.get("trace_id", ""),
        "signal_id": order_data.get("signal_id", ""),  # r129: 决策链回写关联键
        "symbol": order_data.get("symbol", ""),
        "strategy": order_data.get("strategy_name", ""),
        "signal_type": order_data.get("signal_type", ""),
        "direction": order_data.get("direction", ""),
        "layer": layer,
        "reason_code": reason_code,
        "reason": reason,
        "is_close": is_close,
        "latency_breakdown": order_data.get("latency_breakdown") or None,  # r146/L8
    }


def log_regime_switch(symbol: str, regime_str: str, confidence: float,
                      phase: str = "", db_path: Optional[str] = None,
                      source: str = "") -> None:
    """#25: 记录 regime 切换到 order_attempts（故障静默，纯观测设施）。

    便于事后将 regime 变更与开仓漏斗 JOIN 分析：
    SELECT * FROM order_attempts WHERE event_type='REGIME_SWITCH' ORDER BY ts;

    r176（T2.1）：`source` 记录该次 regime 的判定来源（arbiter_consensus /
    arbiter_weighted_detector / detector_direct / main_engine_native …），
    写入 reason 供审计，不影响任何交易路径。
    """
    if db_path is None:
        db_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "trading.db",
        )
    now_iso = datetime.now().isoformat(timespec="seconds")
    reason = f"regime={regime_str} confidence={confidence:.2f} phase={phase}"
    if source:
        reason += f" source={source}"
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            conn.execute(_INSERT, (
                now_iso, "REGIME_SWITCH", None, symbol, "", "", "", "",
                0, "regime", regime_str,
                reason,
                "", None, None, None,
                _f(confidence), phase,
                now_iso,
                None,  # r146/L8: regime 切换无订单分段延迟
            ))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # 观测不得影响交易


class OrderAttemptTracker:
    """订阅事件总线，把开仓漏斗事件追加到 SQLite（自包含、故障静默）。"""

    SUBSCRIBED = (
        EventType.SIGNAL_REJECTED,
        EventType.ORDER_REJECTED,
        EventType.ORDER_PLACED,
        EventType.ORDER_FILLED,
        EventType.ORDER_CANCELLED,
    )

    def __init__(self, event_bus, db_path: Optional[str] = None):
        if db_path is None:
            db_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "data", "trading.db",
            )
        self._db_path = db_path
        self._ensure_schema()
        for et in self.SUBSCRIBED:
            event_bus.subscribe(et, self.handle)
        logger.info(f"OrderAttemptTracker subscribed -> {os.path.basename(db_path)}")

    def _connect(self):
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_schema(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                # #25: 旧库迁移——追加 regime 列（幂等，已存在则 OperationalError 吞掉）
                for sql in _MIGRATIONS:
                    try:
                        conn.execute(sql)
                    except sqlite3.OperationalError:
                        pass
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            # 建表失败不阻断系统启动（观测设施降级，事件照常流动）
            logger.warning(f"OrderAttemptTracker schema init failed: {e}")

    def handle(self, event: Event) -> None:
        """事件总线同步回调：任何异常吞掉（观测不得影响交易）。"""
        try:
            et_value = event.event_type.value
            ts = event.timestamp.isoformat(timespec="seconds") if event.timestamp else ""
            row = event_to_row(et_value, event.data, ts)
            conn = self._connect()
            try:
                conn.execute(_INSERT, row)
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.debug(f"OrderAttemptTracker insert failed: {e}")
