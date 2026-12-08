"""AGI 成交反馈、平仓记录构造与账本序列化辅助。"""
import json
import math
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from loguru import logger
from sqlalchemy import text


def decode_decision_context(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        decoded = json.loads(raw or "{}")
        return decoded if isinstance(decoded, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def encode_decision_context(context: Dict[str, Any]) -> str:
    try:
        return json.dumps(context or {}, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return "{}"


def is_complete_decision_context(context: Dict[str, Any], symbol: str, strategy: str,
                                 direction: str, trace_id: str, signal_id: str) -> bool:
    """平仓时可已过期，但身份、方向和校准输入必须完整同源。"""
    if not isinstance(context, dict) or context.get("schema_version") != "agi_signal.v1":
        return False
    required = {
        "created_at", "expires_at", "requested_direction", "direction_reasons",
        "regime", "raw_confidence", "calibration_status", "net_ev_usdt",
    }
    if any(key not in context for key in required) or not trace_id or not signal_id:
        return False
    if (context.get("trace_id") != trace_id or context.get("signal_id") != signal_id
            or context.get("symbol") != symbol or context.get("strategy") != strategy):
        return False
    if context.get("direction_accepted") is not True or context.get("direction") != direction:
        return False
    evidence = context.get("timeframe_evidence")
    if not isinstance(evidence, dict) or not {"1H", "4H"}.issubset(evidence):
        return False
    try:
        score = float(context.get("calibration_score"))
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(score) and 0.0 <= score <= 1.0


def agi_decision_samples(trades: Iterable[Any]) -> List[Dict[str, Any]]:
    """保留不完整样本用于链路完整率，但只标记完整同源样本。"""
    samples = []
    for trade in trades:
        context = trade.decision_context or {}
        if not trade.signal_id and not context:
            continue
        complete = is_complete_decision_context(
            context, trade.symbol, trade.strategy_name, trade.direction,
            trade.trace_id, trade.signal_id)
        samples.append({
            "trade_id": trade.trade_id, "trace_id": trade.trace_id,
            "signal_id": trade.signal_id, "symbol": trade.symbol,
            "strategy": trade.strategy_name, "regime": context.get("regime", "unknown"),
            "direction": trade.direction, "timestamp": trade.exit_time.isoformat(),
            "chain_complete": complete, "direction_realized": trade.direction_realized,
            "calibrated_probability": context.get("calibrated_probability"),
            "net_pnl_usdt": trade.pnl_usdt, "net_ev_usdt": context.get("net_ev_usdt"),
            "mfe_usdt": trade.mfe_usdt, "mae_usdt": trade.mae_usdt,
            "direction_gross_pnl_usdt": trade.direction_gross_pnl_usdt,
            "out_of_sample": bool(context.get("out_of_sample", False)),
        })
    return samples


def build_reduced_trade(record_cls, storage, snapshot: Any, exit_price: float,
                        exit_reason: str, pnl_per_unit: float, trace_id: str,
                        remaining_qty: float, mfe_usdt: Optional[float] = None,
                        mae_usdt: Optional[float] = None):
    """按原 open 记录聚合部分平仓，并携带完整 AGI 结果字段。"""
    if "grid" in (snapshot.strategy_name or "").lower():
        open_rec = storage.get_oldest_open_record(snapshot.symbol, snapshot.strategy_name)
        if not open_rec:
            open_rec = storage.get_oldest_open_record(snapshot.symbol)
    else:
        open_rec = storage.get_latest_open_record(snapshot.symbol, snapshot.strategy_name)
        if not open_rec:
            open_rec = storage.get_latest_open_record(snapshot.symbol)
    strategy_name = snapshot.strategy_name
    entry_signal_type = snapshot.signal_type
    stable_trade_id = ""
    if open_rec:
        strategy_name = open_rec.get("strategy_name") or strategy_name
        entry_signal_type = open_rec.get("signal_type") or entry_signal_type or "unknown"
        stable_trade_id = str(open_rec.get("id") or "")
    if not stable_trade_id:
        stable_trade_id = (
            f"{snapshot.symbol}_{snapshot.direction}_"
            f"{snapshot.timestamp.strftime('%Y%m%d%H%M%S')}")
    return record_cls(
        trade_id=stable_trade_id, symbol=snapshot.symbol, strategy_name=strategy_name,
        direction=snapshot.direction, entry_price=snapshot.avg_cost, exit_price=exit_price,
        quantity=snapshot.closed_quantity, leverage=snapshot.leverage,
        entry_time=snapshot.timestamp, exit_time=datetime.now(), fees=snapshot.total_fees,
        slippage_cost=snapshot.total_slippage_cost, funding_cost=snapshot.total_funding_cost,
        spread_cost=snapshot.total_spread_cost, pnl_pct=pnl_per_unit,
        pnl_usdt=snapshot.realized_pnl_usdt, win=snapshot.realized_pnl_usdt > 0,
        entry_signal_type=entry_signal_type, exit_reason=exit_reason,
        trace_id=str(snapshot.decision_context.get("trace_id") or trace_id),
        confidence=snapshot.confidence, signal_id=snapshot.signal_id,
        decision_context=dict(snapshot.decision_context or {}),
        mfe_usdt=snapshot.mfe_usdt if mfe_usdt is None else mfe_usdt,
        mae_usdt=snapshot.mae_usdt if mae_usdt is None else mae_usdt,
        direction_gross_pnl_usdt=snapshot.direction_gross_pnl_usdt,
        direction_realized=(snapshot.direction_gross_pnl_usdt > 0 if remaining_qty <= 0 else None),
    )


async def feed_direction_calibrator(calibrator, snapshot: Any) -> None:
    context = snapshot.decision_context or {}
    if not calibrator or not is_complete_decision_context(
            context, snapshot.symbol, snapshot.strategy_name, snapshot.direction,
            snapshot.trace_id, snapshot.signal_id):
        return
    try:
        await calibrator.add_sample(
            float(context["calibration_score"]), snapshot.direction_gross_pnl_usdt > 0)
    except Exception as exc:
        logger.debug(f"Direction calibrator feed failed: {exc}")


def save_trade(conn, trade: Any) -> None:
    conn.execute(text('''
        INSERT OR REPLACE INTO trades
        (trade_id, symbol, strategy_name, direction, entry_price, exit_price, quantity, leverage,
         entry_time, exit_time, fees, pnl, pnl_usdt, win, entry_signal_type, exit_reason,
         slippage_cost, funding_cost, spread_cost, trace_id, confidence, signal_id,
         decision_context, mfe_usdt, mae_usdt, direction_gross_pnl_usdt, direction_realized, created_at)
        VALUES (:trade_id, :symbol, :strategy_name, :direction, :entry_price, :exit_price, :quantity, :leverage,
         :entry_time, :exit_time, :fees, :pnl, :pnl_usdt, :win, :entry_signal_type, :exit_reason,
         :slippage_cost, :funding_cost, :spread_cost, :trace_id, :confidence, :signal_id,
         :decision_context, :mfe_usdt, :mae_usdt, :direction_gross_pnl_usdt, :direction_realized, :created_at)
    '''), {
        "trade_id": trade.trade_id, "symbol": trade.symbol,
        "strategy_name": trade.strategy_name, "direction": trade.direction,
        "entry_price": trade.entry_price, "exit_price": trade.exit_price,
        "quantity": trade.quantity, "leverage": trade.leverage,
        "entry_time": trade.entry_time.isoformat(), "exit_time": trade.exit_time.isoformat(),
        "fees": trade.fees, "pnl": trade.pnl_pct, "pnl_usdt": trade.pnl_usdt,
        "win": int(trade.win), "entry_signal_type": trade.entry_signal_type,
        "exit_reason": trade.exit_reason, "slippage_cost": trade.slippage_cost,
        "funding_cost": trade.funding_cost, "spread_cost": trade.spread_cost,
        "trace_id": trade.trace_id, "confidence": trade.confidence, "signal_id": trade.signal_id,
        "decision_context": encode_decision_context(trade.decision_context),
        "mfe_usdt": trade.mfe_usdt, "mae_usdt": trade.mae_usdt,
        "direction_gross_pnl_usdt": trade.direction_gross_pnl_usdt,
        "direction_realized": (None if trade.direction_realized is None else int(trade.direction_realized)),
        "created_at": datetime.now().isoformat(),
    })
    conn.commit()
