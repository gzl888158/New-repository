"""OKX 现货模块同步 —— 只读。

同步三类数据：现货交易对目录、现货行情、统一账户币种资产。
现货没有永续式 positions 概念，持仓展示使用 `/account/balance` 的币种明细；
该明细属于统一账户，USDT 等资产可能同时被合约、跟单或策略占用，页面须如实标注。

设计约束与 okx_tradfi_client 一致：只读白名单、TTL 磁盘缓存、断网回退 stale、
失败返回 `{"ok": False}`；不加入交易池、不下单、不改风控参数。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_READ_PATHS = frozenset({
    "/api/v5/public/instruments",
    "/api/v5/market/tickers",
    "/api/v5/account/balance",
})

CATEGORY_LABELS = {1: "加密资产", 3: "股票/ETF/指数", 4: "大宗商品"}
_DISCLAIMER = "只读同步：仅同步现货目录/行情和统一账户币种资产，不加入交易池、不下单。"


def _f(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _category(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _normalize_instrument(row: Dict[str, Any]) -> Dict[str, Any]:
    cat = _category(row.get("instCategory"))
    return {
        "inst_id": row.get("instId") or "",
        "base": row.get("baseCcy") or "",
        "quote": row.get("quoteCcy") or "",
        "category": cat,
        "category_label": CATEGORY_LABELS.get(cat, "其他"),
        "state": row.get("state") or "",
        "min_sz": _f(row.get("minSz")),
        "lot_sz": _f(row.get("lotSz")),
        "tick_sz": _f(row.get("tickSz")),
        "max_mkt_amt": _f(row.get("maxMktAmt")),
        "list_time": row.get("listTime") or "",
    }


def _normalize_balance(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ccy": row.get("ccy") or "",
        "eq": _f(row.get("eq")),
        "cash_bal": _f(row.get("cashBal")),
        "spot_bal": _f(row.get("spotBal")),
        "avail_eq": _f(row.get("availEq")),
        "avail_bal": _f(row.get("availBal")),
        "frozen_bal": _f(row.get("frozenBal")),
        "ord_frozen": _f(row.get("ordFrozen")),
        "eq_usd": _f(row.get("eqUsd")),
        "upl": _f(row.get("upl")),
        "spot_upl": _f(row.get("spotUpl")),
        "spot_upl_ratio": _f(row.get("spotUplRatio")),
        "copy_sync_eq": _f(row.get("smtSyncEq")),
        "strategy_eq": _f(row.get("stgyEq")),
        "liab": _f(row.get("liab")),
    }


class OkxSpotClient:
    """欧易现货只读同步客户端（目录 / 行情 / 统一账户币种资产）。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 okx_client: Any = None):
        cfg = (config or {}).get("okx_spot") or {}
        self.enabled = bool(cfg.get("enabled", False))
        self.cache_ttl = float(cfg.get("cache_ttl_sec", 300))
        self.quote_ttl = float(cfg.get("quote_ttl_sec", 30))
        self.dust_threshold_usd = float(cfg.get("dust_threshold_usd", 0.01))
        self.cache_dir = cfg.get("cache_dir") or os.path.join("data", "spot")
        self._config = config or {}
        self._okx_client = okx_client

    def sync_instruments(self, refresh: bool = True) -> Dict[str, Any]:
        """同步全部 SPOT 交易对目录，保留 instCategory 供分类筛选。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            rows = self._request("/api/v5/public/instruments?instType=SPOT")
            instruments = [_normalize_instrument(r) for r in rows]
            instruments.sort(key=lambda x: (x["category"], x["quote"], x["inst_id"]))
            counts: Dict[str, int] = {}
            quotes: Dict[str, int] = {}
            for item in instruments:
                counts[item["category_label"]] = counts.get(item["category_label"], 0) + 1
                quotes[item["quote"]] = quotes.get(item["quote"], 0) + 1
            return {
                "synced_at": datetime.now().isoformat(timespec="seconds"),
                "counts": counts,
                "quote_counts": quotes,
                "count": len(instruments),
                "instruments": instruments,
                "disclaimer": _DISCLAIMER,
            }

        return self._cached("instruments", max(self.cache_ttl, 21600.0), _load, refresh)

    def get_quotes(self, refresh: bool = False) -> Dict[str, Any]:
        """现货行情快照：最新价、24h 涨跌幅与 24h 量。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            catalog = self.sync_instruments(refresh=False)
            if catalog.get("ok") is False:
                raise RuntimeError(f"spot_catalog_unavailable: {catalog.get('error')}")
            meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}
            rows = self._request("/api/v5/market/tickers?instType=SPOT")
            quotes = []
            for row in rows:
                inst_id = row.get("instId") or ""
                item = meta.get(inst_id)
                if not item:
                    continue
                last = _f(row.get("last"))
                open24h = _f(row.get("open24h"))
                chg = (last - open24h) / open24h * 100 if open24h > 0 else 0.0
                quotes.append({
                    "inst_id": inst_id,
                    "base": item["base"],
                    "quote": item["quote"],
                    "category_label": item["category_label"],
                    "last": last,
                    "open24h": open24h,
                    "high24h": _f(row.get("high24h")),
                    "low24h": _f(row.get("low24h")),
                    "chg24h_pct": round(chg, 4),
                    "vol_ccy24h": _f(row.get("volCcy24h")),
                    "ts": row.get("ts") or "",
                })
            up = sum(1 for q in quotes if q["chg24h_pct"] > 0)
            down = sum(1 for q in quotes if q["chg24h_pct"] < 0)
            return {
                "count": len(quotes),
                "up": up,
                "down": down,
                "flat": len(quotes) - up - down,
                "avg_chg24h_pct": round(
                    sum(q["chg24h_pct"] for q in quotes) / len(quotes), 4) if quotes else 0.0,
                "quotes": quotes,
            }

        return self._cached("quotes", self.quote_ttl, _load, refresh)

    def get_balances(self, refresh: bool = False) -> Dict[str, Any]:
        """统一账户币种资产；不过滤灰尘币种，由路由/页面按 eqUsd 筛选。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            rows = self._request("/api/v5/account/balance")
            account = rows[0] if rows else {}
            details = account.get("details")
            balances = [
                _normalize_balance(r) for r in (details if isinstance(details, list) else [])
                if isinstance(r, dict) and abs(_f(r.get("eq"))) > 0
            ]
            balances.sort(key=lambda b: b["eq_usd"], reverse=True)
            asset_count = sum(1 for b in balances if abs(b["eq_usd"]) >= self.dust_threshold_usd)
            usdt = next((b for b in balances if b["ccy"] == "USDT"), _normalize_balance({}))
            return {
                "count": len(balances),
                "asset_count": asset_count,
                "dust_count": len(balances) - asset_count,
                "dust_threshold_usd": self.dust_threshold_usd,
                "total_eq_usdt": _f(account.get("totalEq")),
                "total_eq_usd": round(sum(b["eq_usd"] for b in balances), 8),
                "total_spot_upl": round(sum(b["spot_upl"] for b in balances), 8),
                "usdt": usdt,
                "balances": balances,
                "account_time": account.get("uTime") or "",
                "disclaimer": _DISCLAIMER,
            }

        return self._cached("balances", min(self.cache_ttl, 60.0), _load, refresh)

    def get_summary(self, refresh: bool = False) -> Dict[str, Any]:
        """看板汇总：现货目录规模 + 行情冷热 + 统一账户资产摘要。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        catalog = self.sync_instruments(refresh=False)
        quotes = self.get_quotes(refresh=refresh)
        balances = self.get_balances(refresh=refresh)
        return {
            "ok": True,
            "enabled": True,
            "synced_at": catalog.get("synced_at"),
            "counts": catalog.get("counts") or {},
            "quote_counts": catalog.get("quote_counts") or {},
            "count": catalog.get("count") or 0,
            "quote_summary": {
                "up": quotes.get("up", 0),
                "down": quotes.get("down", 0),
                "flat": quotes.get("flat", 0),
                "avg_chg24h_pct": quotes.get("avg_chg24h_pct", 0.0),
            },
            "balance_summary": {
                "count": balances.get("count", 0),
                "asset_count": balances.get("asset_count", 0),
                "dust_count": balances.get("dust_count", 0),
                "total_eq_usdt": balances.get("total_eq_usdt", 0.0),
                "total_spot_upl": balances.get("total_spot_upl", 0.0),
                "usdt": balances.get("usdt") or {},
            },
            "disclaimer": _DISCLAIMER,
        }

    def _client(self) -> Any:
        if self._okx_client is None:
            from core.okx_client import OKXClient
            self._okx_client = OKXClient(self._config or {})
        return self._okx_client

    def _request(self, path: str) -> List[Dict[str, Any]]:
        base = path.split("?", 1)[0]
        if base not in _READ_PATHS:
            raise ValueError(f"okx_spot_read_only_violation: {base}")
        resp = self._client()._make_request("GET", path)
        if not isinstance(resp, dict) or str(resp.get("code")) != "0":
            raise RuntimeError(f"okx_spot_api_error: {str(resp)[:200]}")
        data = resp.get("data")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def _cached(self, key: str, ttl: float, loader: Callable[[], Dict[str, Any]],
                refresh: bool) -> Dict[str, Any]:
        cached = self._cache_load(key)
        if cached and not refresh and time.time() - _f(cached.get("_ts")) < ttl:
            return {"ok": True, "source": "cache", **cached["data"]}
        try:
            data = loader()
            self._cache_store(key, data)
            return {"ok": True, "source": "live", **data}
        except Exception as exc:  # noqa: BLE001 - 采集失败必须 fail-safe
            if cached:
                return {"ok": True, "source": "stale_cache", "warning": str(exc), **cached["data"]}
            logger.warning(f"okx_spot fetch failed key={key}: {exc}")
            return {"ok": False, "error": str(exc)}

    def _cache_path(self, key: str) -> str:
        safe = re.sub(r"[^0-9A-Za-z_]+", "_", key)[:80]
        return os.path.join(self.cache_dir, f"{safe}.json")

    def _cache_load(self, key: str) -> Optional[Dict[str, Any]]:
        path = self._cache_path(key)
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
            return payload if isinstance(payload.get("data"), dict) else None
        except Exception:  # noqa: BLE001 - 缓存损坏按无缓存处理
            return None

    def _cache_store(self, key: str, data: Dict[str, Any]) -> None:
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(self._cache_path(key), "w", encoding="utf-8") as fh:
                json.dump({"_ts": time.time(), "data": data}, fh, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - 缓存写入失败不影响返回
            logger.debug(f"okx_spot cache save failed: {exc}")
