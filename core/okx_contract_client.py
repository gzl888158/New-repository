"""OKX 合约模块同步 —— 只读。

同步永续（SWAP）与交割（FUTURES）合约目录、行情和账户持仓。
保留 `instCategory`（1=加密、3=股票/ETF/指数、4=大宗商品），便于区分加密与 TradFi。
不加入交易池、不下单、不改风控；缓存与 fail-safe 语义同现货/TradFi 模块。

二期（#r123）在只读面补齐合约特有维度：交割到期分桶（kernel.contracts.contract_expiry
一把尺）、SWAP 资金费率/年化/下次结算、FUTURES 基差（标记价 vs 指数）/年化、全市场
标记价与持仓量（OI）。所有新增路径仍受 `_READ_PATHS` 白名单约束（只读）。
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

from kernel.contracts_expiry import EXPIRY_LABELS, contract_expiry

logger = logging.getLogger(__name__)

_READ_PATHS = frozenset({
    "/api/v5/public/instruments",
    "/api/v5/market/tickers",
    "/api/v5/account/positions",
    "/api/v5/public/funding-rate",
    "/api/v5/public/mark-price",
    "/api/v5/public/open-interest",
    "/api/v5/market/index-tickers",
})

CONTRACT_TYPES = ("SWAP", "FUTURES")
CONTRACT_LABELS = {"SWAP": "永续合约", "FUTURES": "交割合约"}
CATEGORY_LABELS = {1: "加密资产", 3: "股票/ETF/指数", 4: "大宗商品"}
_DISCLAIMER = "只读同步：仅同步永续/交割合约目录、行情和账户持仓，不加入交易池、不下单。"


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
    inst_type = row.get("instType") or ""
    cat = _category(row.get("instCategory"))
    expiry = contract_expiry(row.get("expTime"))
    return {
        "inst_id": row.get("instId") or "",
        "inst_type": inst_type,
        "contract_label": CONTRACT_LABELS.get(inst_type, inst_type),
        "inst_family": row.get("instFamily") or "",
        "underlying": row.get("uly") or "",
        "category": cat,
        "category_label": CATEGORY_LABELS.get(cat, "其他"),
        "ct_val_ccy": row.get("ctValCcy") or "",
        "settle_ccy": row.get("settleCcy") or "",
        "ct_val": _f(row.get("ctVal")),
        "ct_mult": _f(row.get("ctMult"), 1.0),
        "ct_type": row.get("ctType") or "",
        "state": row.get("state") or "",
        "min_sz": _f(row.get("minSz")),
        "lot_sz": _f(row.get("lotSz")),
        "tick_sz": _f(row.get("tickSz")),
        "max_lever": _f(row.get("lever")),
        "list_time": row.get("listTime") or "",
        "exp_time": row.get("expTime") or "",
        "expires_at": expiry["expires_at"],
        "days_to_expiry": expiry["days_to_expiry"],
        "expiry_bucket": expiry["expiry_bucket"],
        "expiry_label": expiry["expiry_label"],
    }


def _normalize_position(row: Dict[str, Any]) -> Dict[str, Any]:
    inst_type = row.get("instType") or ""
    pos = _f(row.get("pos"))
    side = row.get("posSide") or ("long" if pos >= 0 else "short")
    margin = _f(row.get("margin")) or _f(row.get("imr"))
    return {
        "inst_id": row.get("instId") or "",
        "inst_type": inst_type,
        "contract_label": CONTRACT_LABELS.get(inst_type, inst_type),
        "side": side,
        "pos": pos,
        "avail_pos": _f(row.get("availPos")),
        "pos_ccy": row.get("posCcy") or "",
        "avg_px": _f(row.get("avgPx")),
        "mark_px": _f(row.get("markPx")),
        "upl": _f(row.get("upl")),
        "upl_ratio": _f(row.get("uplRatio")),
        "margin_usdt": margin,
        "notional_usdt": _f(row.get("notionalUsd")),
        "leverage": _f(row.get("lever")),
        "liq_px": _f(row.get("liqPx")),
        "mgn_mode": row.get("mgnMode") or "",
        "adl": row.get("adl") or "",
    }


class OkxContractClient:
    """欧易永续/交割合约只读同步客户端。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 okx_client: Any = None):
        cfg = (config or {}).get("okx_contract") or {}
        self.enabled = bool(cfg.get("enabled", False))
        self.cache_ttl = float(cfg.get("cache_ttl_sec", 300))
        self.quote_ttl = float(cfg.get("quote_ttl_sec", 30))
        self.cache_dir = cfg.get("cache_dir") or os.path.join("data", "contracts")
        # SWAP 资金费率关注列表（config.yaml: okx_contract.funding_watchlist，可选）。
        # 缺省空列表：资金费率范围＝当前 SWAP 持仓，避免为全市场逐个 instId 发请求。
        watchlist = cfg.get("funding_watchlist") or []
        self.funding_watchlist = [
            str(item).strip().upper() for item in watchlist if str(item).strip()]
        self._config = config or {}
        self._okx_client = okx_client

    def sync_instruments(self, refresh: bool = True) -> Dict[str, Any]:
        """同步 SWAP + FUTURES 全部合约目录。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            instruments = []
            for inst_type in CONTRACT_TYPES:
                rows = self._request(f"/api/v5/public/instruments?instType={inst_type}")
                instruments.extend(_normalize_instrument(r) for r in rows)
            instruments.sort(key=lambda x: (x["inst_type"], x["category"], x["inst_id"]))
            type_counts: Dict[str, int] = {}
            category_counts: Dict[str, int] = {}
            for item in instruments:
                type_counts[item["contract_label"]] = type_counts.get(item["contract_label"], 0) + 1
                category_counts[item["category_label"]] = category_counts.get(item["category_label"], 0) + 1
            return {
                "synced_at": datetime.now().isoformat(timespec="seconds"),
                "type_counts": type_counts,
                "category_counts": category_counts,
                "count": len(instruments),
                "instruments": instruments,
                "disclaimer": _DISCLAIMER,
            }

        return self._cached("instruments", max(self.cache_ttl, 21600.0), _load, refresh)

    def get_quotes(self, refresh: bool = False) -> Dict[str, Any]:
        """永续/交割合约行情快照。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            catalog = self.sync_instruments(refresh=False)
            if catalog.get("ok") is False:
                raise RuntimeError(f"contract_catalog_unavailable: {catalog.get('error')}")
            meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}
            quotes = []
            for inst_type in CONTRACT_TYPES:
                rows = self._request(f"/api/v5/market/tickers?instType={inst_type}")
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
                        "inst_type": inst_type,
                        "contract_label": item["contract_label"],
                        "category_label": item["category_label"],
                        "settle_ccy": item["settle_ccy"],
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
        """账户永续/交割合约持仓与汇总。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}

        def _load() -> Dict[str, Any]:
            catalog = self.sync_instruments(refresh=False)
            if catalog.get("ok") is False:
                raise RuntimeError(f"contract_catalog_unavailable: {catalog.get('error')}")
            meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}
            positions = []
            for inst_type in CONTRACT_TYPES:
                rows = self._request(f"/api/v5/account/positions?instType={inst_type}")
                for row in rows:
                    inst_id = row.get("instId") or ""
                    if abs(_f(row.get("pos"))) <= 0:
                        continue
                    pos = _normalize_position(row)
                    # 目录缺条目（如已下架/已到期交割合约）不得静默丢仓——丢仓会让
                    # 「我的合约持仓」与交易所真相不一致；降级标注而不是丢弃。
                    item = meta.get(inst_id)
                    if item:
                        pos["category_label"] = item["category_label"]
                        pos["expires_at"] = item.get("expires_at", "")
                        pos["days_to_expiry"] = item.get("days_to_expiry")
                        pos["expiry_bucket"] = item.get("expiry_bucket", "none")
                        pos["expiry_label"] = item.get("expiry_label",
                                                       EXPIRY_LABELS["none"])
                    else:
                        pos["category_label"] = "未知"
                        pos["expires_at"] = ""
                        pos["days_to_expiry"] = None
                        pos["expiry_bucket"] = "none"
                        pos["expiry_label"] = EXPIRY_LABELS["none"]
                    positions.append(pos)
            positions.sort(key=lambda p: abs(p["notional_usdt"]), reverse=True)
            margin = sum(p["margin_usdt"] for p in positions)
            upl = sum(p["upl"] for p in positions)
            notional = sum(abs(p["notional_usdt"]) for p in positions)
            long_count = sum(1 for p in positions if str(p["side"]).lower() in ("long", "net") and p["pos"] >= 0)
            return {
                "count": len(positions),
                "long_count": long_count,
                "short_count": len(positions) - long_count,
                "total_margin_usdt": round(margin, 4),
                "total_upl": round(upl, 4),
                "gross_notional_usdt": round(notional, 2),
                "upl_to_margin_pct": round(upl / margin * 100, 2) if margin > 0 else 0.0,
                "positions": positions,
            }

        return self._cached("positions", min(self.cache_ttl, 60.0), _load, refresh)

    # ── 合约衍生指标（实现见 core/okx_contract_derivatives.py，本类只做委托） ──

    def _derivatives(self) -> Any:
        helper = getattr(self, "_derivatives_helper", None)
        if helper is None:
            from core.okx_contract_derivatives import ContractDerivatives
            helper = ContractDerivatives(
                self, watchlist=self.funding_watchlist,
                ttl=min(self.quote_ttl, 60.0))
            self._derivatives_helper = helper
        return helper

    def get_mark_prices(self, refresh: bool = False) -> Dict[str, Any]:
        return self._derivatives().get_mark_prices(refresh)

    def get_open_interest(self, refresh: bool = False) -> Dict[str, Any]:
        return self._derivatives().get_open_interest(refresh)

    def get_funding_rates(self, inst_ids: Optional[List[str]] = None,
                          refresh: bool = False) -> Dict[str, Any]:
        return self._derivatives().get_funding_rates(inst_ids, refresh)

    def get_futures_basis(self, inst_ids: Optional[List[str]] = None,
                          refresh: bool = False) -> Dict[str, Any]:
        return self._derivatives().get_futures_basis(inst_ids, refresh)

    def get_derivatives(self, inst_ids: Optional[List[str]] = None,
                        refresh: bool = False) -> Dict[str, Any]:
        return self._derivatives().get_derivatives(inst_ids, refresh)

    def get_summary(self, refresh: bool = False) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        catalog = self.sync_instruments(refresh=False)
        quotes = self.get_quotes(refresh=refresh)
        positions = self.get_positions(refresh=refresh)
        expiring_soon = sum(
            1 for i in catalog.get("instruments", [])
            if i.get("inst_type") == "FUTURES" and i.get("state") == "live"
            and i.get("expiry_bucket") == "imminent")
        return {
            "ok": True,
            "enabled": True,
            "synced_at": catalog.get("synced_at"),
            "type_counts": catalog.get("type_counts") or {},
            "category_counts": catalog.get("category_counts") or {},
            "count": catalog.get("count") or 0,
            "expiring_soon_count": expiring_soon,
            "quote_summary": {
                "up": quotes.get("up", 0), "down": quotes.get("down", 0),
                "flat": quotes.get("flat", 0),
                "avg_chg24h_pct": quotes.get("avg_chg24h_pct", 0.0),
            },
            "position_summary": {
                "count": positions.get("count", 0),
                "long_count": positions.get("long_count", 0),
                "short_count": positions.get("short_count", 0),
                "total_margin_usdt": positions.get("total_margin_usdt", 0.0),
                "total_upl": positions.get("total_upl", 0.0),
                "gross_notional_usdt": positions.get("gross_notional_usdt", 0.0),
                "upl_to_margin_pct": positions.get("upl_to_margin_pct", 0.0),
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
            raise ValueError(f"okx_contract_read_only_violation: {base}")
        resp = self._client()._make_request("GET", path)
        if not isinstance(resp, dict) or str(resp.get("code")) != "0":
            raise RuntimeError(f"okx_contract_api_error: {str(resp)[:200]}")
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
            logger.warning(f"okx_contract fetch failed key={key}: {exc}")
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
            logger.debug(f"okx_contract cache save failed: {exc}")
