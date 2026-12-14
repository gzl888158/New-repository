"""r175（D5/T1.3）: 手动白名单持仓风险的独立告警通道。

`manual_override` 持仓被全局风控豁免自动减仓/平仓（见 `_close_position`/
`_reduce_position` 守卫），但豁免不等于无风险：AT 曾浮亏 27% 逼近强平，
日志里只有通用 LIQUIDATION_WARNING，用户侧没有独立提示。本模块只做告警，
**不产生任何下单动作**：

- 触发线：浮亏/保证金 ≥ 25%，或距强平价 < 10%；
- 通道：`logger.critical` + `AlertManager.send_alert("MANUAL_POSITION_RISK",
  severity="CRITICAL")`，文案明确“豁免自动减仓/平仓，请人工处置（风险自担）”；
- 限频：同一 symbol 300s 一条（与既有告警面一致），避免把告警刷成噪声。

边界：`_alert_manager` 缺失时只留日志；AlertManager 抛错不得影响风控循环
（fail-safe，告警通道故障不阻断 5s 持仓环）。
"""
import asyncio
import time
from typing import Any

from loguru import logger

MANUAL_RISK_LOSS_RATIO = 0.25      # 浮亏/保证金
MANUAL_RISK_LIQ_DISTANCE = 0.10    # 距强平价（比例）
MANUAL_RISK_ALERT_WINDOW_SEC = 300.0


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def maybe_alert_manual_position_risk(risk, position, loss_ratio: Any,
                                     liq_distance: Any) -> bool:
    """手动白名单持仓达到风险线时发一条 CRITICAL 告警；返回是否实际发送。"""
    loss = max(0.0, _safe_float(loss_ratio, 0.0))
    liq = None if liq_distance is None else _safe_float(liq_distance, 0.0)
    breached = loss >= MANUAL_RISK_LOSS_RATIO or (
        liq is not None and 0.0 < liq < MANUAL_RISK_LIQ_DISTANCE)
    if not breached:
        return False
    symbol = str(getattr(position, "symbol", "") or "")
    now = time.time()
    stamps = getattr(risk, "_manual_risk_alert_ts", None)
    if not isinstance(stamps, dict):
        stamps = {}
        risk._manual_risk_alert_ts = stamps
    last = _safe_float(stamps.get(symbol, 0.0), 0.0)
    if now - last < MANUAL_RISK_ALERT_WINDOW_SEC:
        return False
    stamps[symbol] = now
    side = str(getattr(position, "side", "") or "")
    px = _safe_float(getattr(position, "mark_price", 0.0), 0.0)
    liq_txt = f"，距强平 {liq:.1%}" if liq is not None else ""
    message = (
        f"手动持仓风险 {symbol} {side}: 浮亏/保证金 {loss:.0%}{liq_txt}"
        f"（mark={px:.6g}）。该持仓在 manual_override 白名单内，"
        f"引擎豁免自动减仓/平仓，请人工处置（风险自担）。"
    )
    logger.critical(message)
    alert_manager = getattr(risk, "_alert_manager", None)
    if alert_manager is not None:
        try:
            coro = alert_manager.send_alert(
                "MANUAL_POSITION_RISK", message, severity="CRITICAL",
                symbol=symbol,
                metadata={
                    "loss_ratio": round(loss, 6),
                    "liq_distance": None if liq is None else round(liq, 6),
                    "mark_price": px,
                    "mode": "manual_override",
                },
            )
            if asyncio.iscoroutine(coro):
                asyncio.create_task(coro)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"MANUAL_POSITION_RISK alert failed for {symbol}: {e}")
    return True
