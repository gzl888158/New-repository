"""永续/交割合约衍生指标（只读）：资金费率、交割基差、持仓量（OI）、标记价。

反式依赖说明：本模块是 `core.okx_contract_client.OkxContractClient` 的**附属助手**，
复用其只读请求白名单（`_request`）、目录/持仓缓存（`sync_instruments/get_positions`）
与文件缓存（`_cached`），不新增任何写路径、不触交易池。之所以独立成文件：
`complexity_freeze` 禁止继续往存量文件堆逻辑（core 层 500+ 行文件已冻结）。

口径：
- 资金费率仅对 SWAP 有（FUTURES 无资金费率）；范围缺省＝当前 SWAP 持仓＋
  `okx_contract.funding_watchlist`，OKX 无批量端点，因此不扫全市场；
- 基差 = (标记价 − 现货指数)/指数；年化 = 基差 × 365 / 剩余天数（days<=0 不年化）；
- 单条失败只落 failed 列表，不得伪造 0 费率/0 基差；有旧值可退旧值并回传错误文本。
"""
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from kernel.contracts_expiry import EXPIRY_LABELS

CONTRACT_TYPES = ("SWAP", "FUTURES")


def _f(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result


def _ms_fields(value: Any) -> Any:
    """毫秒时间戳 → (本地 ISO 文本, 距现在分钟数)。非法/缺失返回空值，不造数。"""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return "", None
    if ts <= 0:
        return "", None
    if ts > 1e11:
        ts /= 1000.0
    return (datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
            int((ts - time.time()) / 60))


class ContractDerivatives:
    """合约衍生指标聚合（只读）。由 OkxContractClient 懒加载并委托。"""

    def __init__(self, client: Any, watchlist: Optional[List[str]] = None,
                 ttl: float = 30.0):
        self._client = client
        self.watchlist = [
            str(item).strip().upper() for item in (watchlist or []) if str(item).strip()]
        self._ttl = max(1.0, float(ttl))
        self._cache: Dict[str, Dict[str, Any]] = {}

    # ─── 批量行情类 ───

    def get_mark_prices(self, refresh: bool = False) -> Dict[str, Any]:
        """全市场标记价（按 instType 批量，SWAP/FUTURES 各一次请求）。"""
        def _load() -> Dict[str, Any]:
            marks: Dict[str, Dict[str, Any]] = {}
            for inst_type in CONTRACT_TYPES:
                for row in self._client._request(
                        f"/api/v5/public/mark-price?instType={inst_type}"):
                    inst_id = row.get("instId") or ""
                    if not inst_id:
                        continue
                    marks[inst_id] = {
                        "inst_type": row.get("instType") or inst_type,
                        "mark_px": _f(row.get("markPx")),
                        "ts": row.get("ts") or "",
                    }
            return {"count": len(marks), "marks": marks}

        return self._client._cached("marks", min(self._ttl, 30.0), _load, refresh)

    def get_open_interest(self, refresh: bool = False) -> Dict[str, Any]:
        """全市场持仓量（OI，按 instType 批量）。"""
        def _load() -> Dict[str, Any]:
            items: List[Dict[str, Any]] = []
            for inst_type in CONTRACT_TYPES:
                for row in self._client._request(
                        f"/api/v5/public/open-interest?instType={inst_type}"):
                    inst_id = row.get("instId") or ""
                    if not inst_id:
                        continue
                    items.append({
                        "inst_id": inst_id,
                        "inst_type": row.get("instType") or inst_type,
                        "oi": _f(row.get("oi")),
                        "oi_ccy": _f(row.get("oiCcy")),
                        "oi_usd": _f(row.get("oiUsd")),
                        "ts": row.get("ts") or "",
                    })
            items.sort(key=lambda x: x["oi_usd"], reverse=True)
            return {
                "count": len(items),
                "total_oi_usd": round(sum(i["oi_usd"] for i in items), 2),
                "items": items,
            }

        return self._client._cached("open_interest", self._ttl, _load, refresh)

    # ─── 资金费率 ───

    def get_funding_rates(self, inst_ids: Optional[List[str]] = None,
                          refresh: bool = False) -> Dict[str, Any]:
        """SWAP 资金费率：当期费率、年化、下次结算、溢价。

        范围缺省＝当前 SWAP 持仓＋watchlist；逐 instId 请求（OKX 无批量端点）。
        """
        resolved = self._funding_scope(inst_ids)
        entries: List[Dict[str, Any]] = []
        failed: List[Dict[str, str]] = []
        for inst in resolved["scope"]:
            data, err = self._cached_metric(
                f"funding:{inst}", min(self._ttl, 60.0),
                lambda i=inst: self._fetch_funding(i), refresh)
            if data is None:
                failed.append({"inst_id": inst, "error": err or "unknown"})
            else:
                entries.append(data)
        entries.sort(key=lambda e: e["inst_id"])
        return {
            "ok": True,
            "source": resolved["source"],
            "count": len(entries),
            "watchlist": list(self.watchlist),
            "entries": entries,
            "failed": failed,
        }

    def _funding_scope(self, inst_ids: Optional[List[str]]) -> Dict[str, Any]:
        source = "explicit" if inst_ids else "positions+watchlist"
        raw: List[Any] = list(inst_ids or [])
        if not inst_ids:
            raw.extend(self.watchlist)
            positions = self._client.get_positions(refresh=False)
            for pos in positions.get("positions") or []:
                if pos.get("inst_type") == "SWAP":
                    raw.append(pos.get("inst_id"))
        scope: List[str] = []
        seen = set()
        for item in raw:
            inst = str(item or "").strip().upper()
            if inst and "-SWAP" in inst and inst not in seen:
                seen.add(inst)
                scope.append(inst)
        return {"scope": scope, "source": source}

    def _fetch_funding(self, inst_id: str) -> Dict[str, Any]:
        rows = self._client._request(f"/api/v5/public/funding-rate?instId={inst_id}")
        if not rows:
            raise RuntimeError("funding_rate_empty")
        row = rows[0]
        rate = _f(row.get("fundingRate"))
        next_at, minutes = _ms_fields(row.get("nextFundingTime"))
        return {
            "inst_id": inst_id,
            "funding_rate": rate,
            "funding_rate_pct": round(rate * 100, 6),
            # 8h 一结 → 每日 3 次；年化仅作量级参考，不参与风控阈值。
            "annualized_pct": round(rate * 3 * 365 * 100, 4),
            "premium_pct": round(_f(row.get("premium")) * 100, 6),
            "next_funding_time": next_at,
            "minutes_to_funding": minutes,
        }

    # ─── 交割基差 ───

    def get_futures_basis(self, inst_ids: Optional[List[str]] = None,
                          refresh: bool = False) -> Dict[str, Any]:
        """FUTURES 基差：标记价 vs 现货指数（idxPx），附年化。"""
        explicit = bool(inst_ids)
        scope: List[str] = list(inst_ids or [])
        if not explicit:
            positions = self._client.get_positions(refresh=False)
            for pos in positions.get("positions") or []:
                if pos.get("inst_type") == "FUTURES":
                    scope.append(pos.get("inst_id"))
        catalog = self._client.sync_instruments(refresh=False)
        meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}
        entries: List[Dict[str, Any]] = []
        failed: List[Dict[str, str]] = []
        seen = set()
        for inst in scope:
            inst = str(inst or "").strip().upper()
            if not inst or inst in seen or "-SWAP" in inst:
                continue
            seen.add(inst)
            data, err = self._cached_metric(
                f"basis:{inst}", min(self._ttl, 60.0),
                lambda i=inst: self._fetch_basis(i, meta), refresh)
            if data is None:
                failed.append({"inst_id": inst, "error": err or "unknown"})
            else:
                entries.append(data)
        entries.sort(key=lambda e: e["inst_id"])
        return {"ok": True, "source": "explicit" if explicit else "positions",
                "count": len(entries), "entries": entries, "failed": failed}

    def _fetch_basis(self, inst_id: str, meta: Dict[str, Any]) -> Dict[str, Any]:
        item = meta.get(inst_id) or {}
        underlying = item.get("underlying") or "-".join(inst_id.split("-")[:-1])
        if not underlying:
            raise RuntimeError("underlying_unknown")
        marks = self.get_mark_prices(refresh=False)
        mark = _f(((marks.get("marks") or {}).get(inst_id) or {}).get("mark_px"))
        if mark <= 0:
            raise RuntimeError("mark_price_unavailable")
        rows = self._client._request(f"/api/v5/market/index-tickers?instId={underlying}")
        idx = _f(rows[0].get("idxPx")) if rows else 0.0
        if idx <= 0:
            raise RuntimeError("index_price_unavailable")
        basis_pct = (mark - idx) / idx * 100.0
        days = item.get("days_to_expiry")
        annualized = None
        if isinstance(days, (int, float)) and days > 0:
            annualized = round(basis_pct * 365.0 / days, 4)
        return {
            "inst_id": inst_id,
            "underlying": underlying,
            "mark_px": mark,
            "index_px": idx,
            "basis_pct": round(basis_pct, 6),
            "annualized_pct": annualized,
            "days_to_expiry": days,
        }

    # ─── 聚合 ───

    def get_derivatives(self, inst_ids: Optional[List[str]] = None,
                        refresh: bool = False) -> Dict[str, Any]:
        """资金费率＋交割基差＋临交割目录＋OI 概览。"""
        funding = self.get_funding_rates(inst_ids, refresh)
        basis = self.get_futures_basis(inst_ids, refresh)
        oi = self.get_open_interest(refresh=False)
        catalog = self._client.sync_instruments(refresh=False)
        expiring = []
        for item in catalog.get("instruments", []):
            if (item.get("inst_type") == "FUTURES" and item.get("state") == "live"
                    and item.get("expiry_bucket") in ("imminent", "near")):
                expiring.append({
                    "inst_id": item.get("inst_id"),
                    "expires_at": item.get("expires_at"),
                    "days_to_expiry": item.get("days_to_expiry"),
                    "expiry_bucket": item.get("expiry_bucket"),
                    "expiry_label": item.get("expiry_label", EXPIRY_LABELS["none"]),
                })
        expiring.sort(key=lambda x: x.get("days_to_expiry") or 0)
        return {
            "ok": True,
            "funding": funding,
            "basis": basis,
            "expiring_soon": expiring[:50],
            "expiring_soon_count": len(expiring),
            "open_interest": {
                "count": oi.get("count", 0),
                "total_oi_usd": oi.get("total_oi_usd", 0.0),
                "top": (oi.get("items") or [])[:20],
            },
        }

    def _cached_metric(self, key: str, ttl: float, loader: Callable[[], Dict[str, Any]],
                       refresh: bool) -> Any:
        """进程内单条目缓存：失败时若有旧值退旧值并回传错误文本（不伪造新值）。"""
        cached = self._cache.get(key)
        if cached and not refresh and time.time() - cached["ts"] < ttl:
            return cached["data"], None
        try:
            data = loader()
            self._cache[key] = {"ts": time.time(), "data": data}
            return data, None
        except Exception as exc:  # noqa: BLE001 - 单条失败不得中断整批
            if cached:
                return cached["data"], str(exc)
            return None, str(exc)
