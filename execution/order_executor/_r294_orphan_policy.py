"""r294 P2-1 手动白名单持仓告警降噪：框架外持仓若属于 manual_override 白名单，
按「受保护手动仓」留 WARNING 审计与 guard-disposition 回执，不再发 CRITICAL
orphan_position 告警（避免每次启动误报 + webhook 429 风暴）。
"""
from datetime import datetime

from loguru import logger

from kernel.manual_override_scope import guard_skip_receipt, protected_symbols


def is_manual_protected_orphan(symbol) -> bool:
    return str(symbol or "") in protected_symbols()


def record_protected_orphan(host, symbol, side, qty) -> str:
    msg = (
        f"检测到手动白名单保护持仓 {symbol} {side} qty={qty}，"
        f"按 manual_override 保护跳过自动处置"
    )
    guard_skip_receipt(symbol, "框架外持仓自动平仓")
    logger.warning(msg)
    try:
        host.sqlite_storage.save_risk_event({
            "id": f"orphan_manual_{symbol}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
            "event_type": "orphan_position_manual_protected",
            "severity": "WARNING",
            "message": msg,
            "symbol": symbol,
            "timestamp": datetime.now(),
        })
    except Exception as exc:
        logger.debug(f"save_risk_event failed for protected orphan {symbol}: {exc}")
    return msg
