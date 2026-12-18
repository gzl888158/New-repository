"""r191：交易所价格带（buyLmt/sellLmt）只读取用与 TTL 缓存。

用途：订单指纹掩盖器抖动/舍入后的越带守卫（买单不得高于 buyLmt，卖单不得低于 sellLmt）。
纯只读（GET /api/v5/public/price-limit），不参与定价、不下单、不撤单；任何异常 fail-open 返回 None。
缓存与锁懒挂在 client 上（`_price_limit_cache` / `_price_limit_cache_ts`），
避免侵入存量 OKXClient.__init__（复杂度冻结超长函数不得增长）。
"""
import time
from typing import Any, Dict, Optional

from loguru import logger

_CACHE_KEY = "_price_limit_cache"
_TS_KEY = "_price_limit_cache_ts"
_TTL_SECONDS = 30.0
_PATH = "/api/v5/public/price-limit?instId={symbol}"


def _ensure(client: Any):
    cache = getattr(client, _CACHE_KEY, None)
    ts = getattr(client, _TS_KEY, None)
    if cache is None:
        cache = {}
        setattr(client, _CACHE_KEY, cache)
    if ts is None:
        ts = {}
        setattr(client, _TS_KEY, ts)
    return cache, ts


def _lookup(client: Any, symbol: str, use_cache: bool) -> Optional[Dict[str, float]]:
    cache, ts = _ensure(client)
    if use_cache and symbol in cache:
        if time.time() - ts.get(symbol, 0.0) < _TTL_SECONDS:
            return cache[symbol]
    return None


def _parse(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    try:
        if data and data.get("code") == "0" and data.get("data"):
            row = data["data"][0]
            band = {
                "buy_max": float(row.get("buyLmt") or 0),
                "sell_min": float(row.get("sellLmt") or 0),
            }
            if band["buy_max"] > 0 or band["sell_min"] > 0:
                return band
    except Exception as e:
        logger.debug(f"parse price-limit failed: {e}")
    return None


def _store(client: Any, symbol: str, band: Dict[str, float]) -> None:
    cache, ts = _ensure(client)
    lock = getattr(client, "_instrument_cache_lock", None)
    if lock is not None:
        with lock:
            cache[symbol] = band
            ts[symbol] = time.time()
    else:
        cache[symbol] = band
        ts[symbol] = time.time()


def get_price_limit(client: Any, symbol: str, use_cache: bool = True) -> Optional[Dict[str, float]]:
    """同步只读取价带（带 30s TTL 缓存）。"""
    hit = _lookup(client, symbol, use_cache)
    if hit is not None:
        return hit
    try:
        band = _parse(client._make_request("GET", _PATH.format(symbol=symbol)))
        if band:
            _store(client, symbol, band)
        return band
    except Exception as e:
        logger.debug(f"Error getting price limit for {symbol}: {e}")
        return None


async def get_price_limit_async(client: Any, symbol: str, use_cache: bool = True) -> Optional[Dict[str, float]]:
    """异步只读取价带（带 30s TTL 缓存）。"""
    hit = _lookup(client, symbol, use_cache)
    if hit is not None:
        return hit
    try:
        band = _parse(await client._async_make_request("GET", _PATH.format(symbol=symbol)))
        if band:
            _store(client, symbol, band)
        return band
    except Exception as e:
        logger.debug(f"Error getting price limit for {symbol}: {e}")
        return None


__all__ = ["get_price_limit", "get_price_limit_async"]
