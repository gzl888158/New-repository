"""从 MarketRegimeEngine 缓存读取方向证据，不触发交易所请求。"""
from typing import Any, Dict

from loguru import logger

from services.trend_vote import compute_trend_vote


def read_direction_evidence(engine, symbol: str) -> Dict[str, Dict[str, Any]]:
    evidence: Dict[str, Dict[str, Any]] = {}
    observed_at = engine._symbol_last_ok_time.get(symbol, 0.0)
    if observed_at <= 0:
        return evidence
    for timeframe in ("1H", "4H"):
        klines = engine._kline_cache.get(f"{symbol}_{timeframe}", [])
        closes, highs, lows = engine._extract_ohlc(symbol, timeframe)
        if len(closes) < 20 or not klines:
            continue
        try:
            vote = compute_trend_vote(
                closes, highs, lows,
                adx_period=engine._trend_adx_period,
                adx_floor=engine._trend_adx_floor,
                adx_saturation=engine._trend_adx_saturation,
            )
            evidence[timeframe] = {
                "direction": float(vote.get("direction", 0.0)),
                "adx": float(vote.get("adx", 0.0)),
                "observed_at": observed_at,
                "votes": dict(vote.get("votes") or {}),
            }
        except (IndexError, TypeError, ValueError) as exc:
            logger.debug(f"Signal direction evidence unavailable: {symbol} {timeframe}: {exc}")
    return evidence
