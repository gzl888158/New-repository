"""现货持币核验：现货 open 记录的"存在性"只能按现金余额判断。

`/api/v5/account/positions` 只返回衍生品，三条 ghost_close 路径（health monitor 60s、
PnLReconciler 15min、executor ghost cleanup）都以它为准——于是 symbol="ETH-USDT" 这类
现货记录在任何一轮对账里天然"不存在"，会被写成 ghost_close + pnl=0。趋势驱动的持久现货
持仓一旦上线，账本会在几分钟内被静默摧毁，落袋口径也随之失真。

本模块把现货唯一可信的凭证——`/api/v5/account/balance` 的 `details[].cashBal`——收敛成
单一口径，并给出三态判定：True=余额覆盖该记录（不得判死）、False=余额确实不足（可以按
残留处理）、None=无法核验（调用方必须 fail-closed 跳过关闭，沿用 P7-4「宁可不清理」）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

# 现货交易对的报价币后缀（大写比较）；其余（-SWAP/-FUTURES/OPTION）一律不按现货处理
SPOT_QUOTES: tuple = ("-USDT", "-USD", "-USDC")

# 刚写入的 open 记录可能对应尚未成交/尚未反映到余额的买单，此窗口内不据余额判死
SPOT_RECORD_GRACE_SECONDS = 300.0

# 余额与记录数量的容差比例：现货手续费按本位币收取，成交后余额会少一点点粉尘
SPOT_BALANCE_TOLERANCE = 0.01


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def is_spot_symbol(symbol: Any) -> bool:
    """是否现货交易对（ETH-USDT=True；ETH-USDT-SWAP=False）。"""
    text = str(symbol or "").strip().upper()
    if not text or any(tag in text for tag in ("SWAP", "FUTURES", "OPTION")):
        return False
    return any(text.endswith(quote) for quote in SPOT_QUOTES)


def spot_base_currency(symbol: Any) -> Optional[str]:
    """'ETH-USDT' -> 'ETH'；解析不出报价币返回 None（= 无法核验）。"""
    text = str(symbol or "").strip().upper()
    for quote in SPOT_QUOTES:
        if text.endswith(quote):
            base = text[: -len(quote)]
            return base or None
    return None


def extract_spot_holdings(account_info: Any) -> Dict[str, float]:
    """从 /account/balance 的 details 提取 {币种: 现货现金余额}（cashBal，回退 availBal）。

    返回空 dict 表示"确实没有持币"，与查询失败（调用方拿到 None）必须区分开。
    """
    details = account_info.get("details") if isinstance(account_info, dict) else None
    holdings: Dict[str, float] = {}
    if not isinstance(details, list):
        return holdings
    for item in details:
        if not isinstance(item, dict):
            continue
        ccy = str(item.get("ccy") or "").strip().upper()
        if not ccy:
            continue
        cash = _to_float(item.get("cashBal"), _to_float(item.get("availBal"), 0.0))
        if cash > 0:
            holdings[ccy] = holdings.get(ccy, 0.0) + cash
    return holdings


def fetch_spot_holdings(okx_client: Any) -> Optional[Dict[str, float]]:
    """同步取现货持币余额（走 REST：async 侧必须用 asyncio.to_thread 包裹）。

    查询失败返回 None，调用方按无法核验处理（不得据此关闭现货记录）。
    """
    getter = getattr(okx_client, "get_account_info", None)
    if not callable(getter):
        return None
    try:
        account_info = getter()
    except Exception as exc:  # 网络/限流/代理抖动：宁可不清理
        logger.debug(f"[SPOT_HOLD] account balance query failed: {exc}")
        return None
    if not isinstance(account_info, dict):
        return None
    return extract_spot_holdings(account_info)


def spot_quantity_held(holdings: Optional[Dict[str, float]], symbol: Any) -> Optional[float]:
    """该现货交易对对应的持币数量；无法映射到币种或余额不可得返回 None。"""
    if holdings is None:
        return None
    base = spot_base_currency(symbol)
    if not base:
        return None
    return _to_float(holdings.get(base))


def _to_epoch(value: Any) -> Optional[float]:
    """把 datetime / ISO 串 / epoch 秒统一成 float 时间戳；解析不出返回 None。"""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.strip().replace("T", " ")).timestamp()
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def spot_record_age_seconds(record: Dict[str, Any], now: Optional[float] = None) -> Optional[float]:
    """记录写入至今的秒数；时间戳缺失/非法返回 None（视为无法核验）。"""
    created = _to_epoch(record.get("create_time"))
    reference = _to_epoch(now) if now is not None else datetime.now().timestamp()
    if created is None or reference is None:
        return None
    return reference - created


def is_spot_ghost_key(key: Any) -> bool:
    """分组键 "ETH-USDT:long" 是否是现货键。"""
    return is_spot_symbol(str(key or "").rsplit(":", 1)[0])


def filter_spot_ghost_groups(groups: Dict[str, list], holdings: Optional[Dict[str, float]]
                            ) -> Dict[str, list]:
    """从幽灵分组里剔除「现金余额仍在持有」的现货记录，衍生品分组原样保留。

    只有 `verify_spot_open_record` 明确返回 False（余额确实不足该数量）才继续按幽灵处理；
    返回 None（无法核验/仍在宽限期）的记录保持 open——宁可留下一条陈旧记录，也不把真实
    现货持仓写成 ghost_close+pnl=0。
    """
    if not any(is_spot_ghost_key(key) for key in groups):
        return dict(groups)
    kept: Dict[str, list] = {}
    for key, recs in groups.items():
        if not is_spot_ghost_key(key):
            kept[key] = recs
            continue
        survivors = [rec for rec in recs if verify_spot_open_record(rec, holdings) is False]
        if len(survivors) != len(recs):
            logger.info(f"Spot ghost kept open by cash balance check: {key}")
        if survivors:
            kept[key] = survivors
    return kept


def verify_spot_open_record(record: Dict[str, Any], holdings: Optional[Dict[str, float]],
                            now: Optional[float] = None,
                            grace_seconds: float = SPOT_RECORD_GRACE_SECONDS,
                            tolerance: float = SPOT_BALANCE_TOLERANCE) -> Optional[bool]:
    """三态核验一条现货 open 记录：True 持有 / False 确实没有 / None 无法核验。

    None 是调用方唯一的"不许判死"信号：非现货、余额查询失败、时间戳异常、记录仍在宽限期、
    或数量字段不可用，都不得据此关闭账本。
    """
    symbol = record.get("symbol")
    if not is_spot_symbol(symbol):
        return None
    held = spot_quantity_held(holdings, symbol)
    if held is None:
        return None
    quantity = _to_float(record.get("quantity"))
    if quantity <= 0:
        return None
    age = spot_record_age_seconds(record, now)
    if age is None or age < grace_seconds:
        return None
    return held >= quantity * (1.0 - max(0.0, tolerance))
