"""OKX TradFi（传统金融）品种同步 —— 只读。

OKX 的 TradFi 品种（美股/ETF/指数/大宗商品）以 USDT 永续形式挂在
`instType=SWAP` 下，用 `instCategory` 区分：

    1 = 加密资产
    3 = 股票 / ETF / 指数（美股、港股、日韩股、中概等）
    4 = 大宗商品（黄金、白银、原油、天然气、铜等）

本模块只做三件事：**品种目录同步 / 行情快照 / TradFi 持仓汇总**。
不加入交易标的池、不下单、不改风控参数——是否交易由人工另行决定。

设计约束：
- 只读：`_request` 只放行白名单路径，越界直接抛错；
- 失败返回 `{"ok": False, "error": ...}`，不向上抛异常；
- 目录落盘 `data/tradfi/instruments.json`，行情/持仓带 TTL 缓存，断网回退 stale。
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
    "/api/v5/account/positions",
})

# instCategory → 中文类别（只保留 TradFi 两类）
CATEGORY_LABELS = {3: "股票/ETF/指数", 4: "大宗商品"}
TRADFI_CATEGORIES = tuple(CATEGORY_LABELS)

_DISCLAIMER = "只读同步：仅同步欧易 TradFi 品种目录/行情/持仓，不加入交易池、不下单。"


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
        "inst_family": row.get("instFamily") or "",
        "category": cat,
        "category_label": CATEGORY_LABELS.get(cat, "其他"),
        "base": row.get("ctValCcy") or "",
        "settle_ccy": row.get("settleCcy") or "USDT",
        "state": row.get("state") or "",
        "ct_val": _f(row.get("ctVal")),
        "min_sz": _f(row.get("minSz")),
        "lot_sz": _f(row.get("lotSz")),
        "tick_sz": _f(row.get("tickSz")),
        "max_lever": _f(row.get("lever")),
        "list_time": row.get("listTime") or "",
    }


def _normalize_position(row: Dict[str, Any]) -> Dict[str, Any]:
    margin = _f(row.get("margin")) or _f(row.get("imr"))
    return {
        "inst_id": row.get("instId") or "",
        "side": row.get("posSide") or row.get("direction") or "",
        "pos": _f(row.get("pos")),
        "avg_px": _f(row.get("avgPx")),
        "mark_px": _f(row.get("markPx")),
        "upl": _f(row.get("upl")),
        "upl_ratio": _f(row.get("uplRatio")),
        "margin_usdt": margin,
        "notional_usdt": _f(row.get("notionalUsd")),
        "leverage": _f(row.get("lever")),
        "liq_px": _f(row.get("liqPx")),
        "mgn_mode": row.get("mgnMode") or "",
    }


class OkxTradfiClient:
    """欧易 TradFi 只读同步客户端（目录 / 行情 / 持仓）。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 okx_client: Any = None):
        cfg = (config or {}).get("okx_tradfi") or {}
        self.enabled = bool(cfg.get("enabled", False))
        self.cache_ttl = float(cfg.get("cache_ttl_sec", 300))
        self.quote_ttl = float(cfg.get("quote_ttl_sec", 30))
        self.cache_dir = cfg.get("cache_dir") or os.path.join("data", "tradfi")
        self._config = config or {}
        self._okx_client = okx_client

    # ---------- public ----------
    def sync_instruments(self, refresh: bool = True) -> Dict[str, Any]:
        """同步 TradFi 品种目录（instCategory=3/4），返回全量目录。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            rows = self._request("/api/v5/public/instruments?instType=SWAP")
            instruments = [
                _normalize_instrument(r) for r in rows
                if _category(r.get("instCategory")) in TRADFI_CATEGORIES
            ]
            instruments.sort(key=lambda x: (x["category"], x["inst_id"]))
            counts: Dict[str, int] = {}
            for item in instruments:
                counts[item["category_label"]] = counts.get(item["category_label"], 0) + 1
            return {
                "synced_at": datetime.now().isoformat(timespec="seconds"),
                "counts": counts,
                "count": len(instruments),
                "instruments": instruments,
                "disclaimer": _DISCLAIMER,
            }

        # 目录变化不快：默认 TTL 长一些（6h），refresh=True 强制重拉
        return self._cached("instruments", max(self.cache_ttl, 21600.0), _load, refresh)

    def get_quotes(self, refresh: bool = False) -> Dict[str, Any]:
        """TradFi 行情快照：最新价 / 24h 涨跌幅 / 24h 成交额。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            catalog = self.sync_instruments(refresh=False)
            if catalog.get("ok") is False:
                raise RuntimeError(f"tradfi_catalog_unavailable: {catalog.get('error')}")
            meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}
            rows = self._request("/api/v5/market/tickers?instType=SWAP")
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

    def get_positions(self, refresh: bool = False) -> Dict[str, Any]:
        """本账户当前持有的 TradFi 仓位汇总（按 TradFi 目录过滤）。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            catalog = self.sync_instruments(refresh=False)
            if catalog.get("ok") is False:
                raise RuntimeError(f"tradfi_catalog_unavailable: {catalog.get('error')}")
            meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}
            rows = self._request("/api/v5/account/positions?instType=SWAP")
            positions = []
            for row in rows:
                inst_id = row.get("instId") or ""
                if inst_id not in meta:
                    continue
                pos = _normalize_position(row)
                pos["category_label"] = meta[inst_id]["category_label"]
                positions.append(pos)
            positions.sort(key=lambda p: abs(p["notional_usdt"]), reverse=True)
            margin = sum(p["margin_usdt"] for p in positions)
            upl = sum(p["upl"] for p in positions)
            notional = sum(p["notional_usdt"] for p in positions)
            return {
                "count": len(positions),
                "total_margin_usdt": round(margin, 4),
                "total_upl": round(upl, 4),
                "gross_notional_usdt": round(notional, 2),
                "upl_to_margin_pct": round(upl / margin * 100, 2) if margin > 0 else 0.0,
                "positions": positions,
            }

        return self._cached("positions", min(self.cache_ttl, 60.0), _load, refresh)

    def get_summary(self, refresh: bool = False) -> Dict[str, Any]:
        """看板汇总：目录规模 + 行情冷热 + 账户 TradFi 敞口。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        catalog = self.sync_instruments(refresh=False)
        quotes = self.get_quotes(refresh=refresh)
        positions = self.get_positions(refresh=refresh)
        return {
            "ok": True,
            "enabled": True,
            "synced_at": catalog.get("synced_at"),
            "counts": catalog.get("counts") or {},
            "count": catalog.get("count") or 0,
            "quote_summary": {
                "up": quotes.get("up", 0),
                "down": quotes.get("down", 0),
                "flat": quotes.get("flat", 0),
                "avg_chg24h_pct": quotes.get("avg_chg24h_pct", 0.0),
            },
            "position_summary": {
                "count": positions.get("count", 0),
                "total_margin_usdt": positions.get("total_margin_usdt", 0.0),
                "total_upl": positions.get("total_upl", 0.0),
                "gross_notional_usdt": positions.get("gross_notional_usdt", 0.0),
                "upl_to_margin_pct": positions.get("upl_to_margin_pct", 0.0),
            },
            "disclaimer": _DISCLAIMER,
        }

    # ---------- internals ----------
    def _client(self) -> Any:
        if self._okx_client is None:
            from core.okx_client import OKXClient
            self._okx_client = OKXClient(self._config or {})
        return self._okx_client

    def _request(self, path: str) -> List[Dict[str, Any]]:
        base = path.split("?", 1)[0]
        if base not in _READ_PATHS:
            raise ValueError(f"okx_tradfi_read_only_violation: {base}")
        resp = self._client()._make_request("GET", path)
        if not isinstance(resp, dict) or str(resp.get("code")) != "0":
            raise RuntimeError(f"okx_tradfi_api_error: {str(resp)[:200]}")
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
            logger.warning(f"okx_tradfi fetch failed key={key}: {exc}")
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
            logger.debug(f"okx_tradfi cache save failed: {exc}")
