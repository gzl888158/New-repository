"""OKX 跟单（Copy Trading）只读客户端。

数据来源（OKX v5，全部只读）：
  - GET /api/v5/copytrading/public-lead-traders          带单员排行榜
  - GET /api/v5/copytrading/public-current-subpositions  指定带单员当前持仓（uniqueCode）
  - GET /api/v5/copytrading/public-subpositions-history  指定带单员历史带单（uniqueCode）
  - GET /api/v5/copytrading/public-weekly-pnl            指定带单员周收益（uniqueCode）
  - GET /api/v5/copytrading/current-lead-traders         我跟随的带单员
  - GET /api/v5/copytrading/current-subpositions         我的跟单当前持仓

设计约束：
- **只读**：禁止调用 close-subposition / algo-order / set-instruments 等任何写接口；
  `_request` 只放行白名单路径，越界直接抛错（由调用方包成 ok=False）。
- 失败一律返回 `{"ok": False, "error": ...}`，不抛异常给上层；
- 带磁盘 TTL 缓存，网络异常时回退 stale cache；
- 输出只做事实陈述 + 风险提示（risk_flags），**不构成跟单建议，也不产生任何下单**。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# 只读白名单：新增采集必须先登记在这里，杜绝误调写接口
_READ_PATHS = frozenset({
    "/api/v5/copytrading/public-lead-traders",
    "/api/v5/copytrading/public-current-subpositions",
    "/api/v5/copytrading/public-subpositions-history",
    "/api/v5/copytrading/public-weekly-pnl",
    "/api/v5/copytrading/current-lead-traders",
    "/api/v5/copytrading/current-subpositions",
})

_DISCLAIMER = "只读体检：数据来自欧易公开/自查接口，不构成跟单建议，也不会产生任何下单。"

# uniqueCode：纯数字或大写字母+数字两种形态都实际存在
_UNIQUE_CODE_RE = re.compile(r"^[0-9A-Za-z]{6,40}$")


def _f(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _normalize_position(row: Dict[str, Any]) -> Dict[str, Any]:
    margin = _f(row.get("margin"))
    upl = _f(row.get("upl"))
    return {
        "inst_id": row.get("instId") or "",
        "inst_type": row.get("instType") or "",
        "side": row.get("posSide") or "",
        "sub_pos": _f(row.get("subPos")),
        "margin_usdt": margin,
        "open_avg_px": _f(row.get("openAvgPx")),
        "mark_px": _f(row.get("markPx")),
        "upl": upl,
        "upl_ratio": _f(row.get("uplRatio")),
        "leverage": _f(row.get("lever")),
        "mgn_mode": row.get("mgnMode") or "",
        "open_time": row.get("openTime") or "",
        "sub_pos_id": row.get("subPosId") or "",
    }


def _normalize_history(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "inst_id": row.get("instId") or "",
        "side": row.get("posSide") or "",
        "open_avg_px": _f(row.get("openAvgPx")),
        "close_avg_px": _f(row.get("closeAvgPx")),
        "pnl": _f(row.get("pnl")),
        "pnl_ratio": _f(row.get("pnlRatio")),
        "margin_usdt": _f(row.get("margin")),
        "leverage": _f(row.get("lever")),
        "open_time": row.get("openTime") or "",
        "close_time": row.get("closeTime") or "",
        "sub_pos_id": row.get("subPosId") or "",
    }


def _position_summary(positions: List[Dict[str, Any]]) -> Dict[str, Any]:
    longs = sum(1 for p in positions if str(p.get("side")).lower() in ("long", "buy"))
    shorts = sum(1 for p in positions if str(p.get("side")).lower() in ("short", "sell"))
    margins = [p.get("margin_usdt", 0.0) for p in positions]
    total_margin = sum(margins)
    total_upl = sum(p.get("upl", 0.0) for p in positions)
    top = max(positions, key=lambda p: p.get("margin_usdt", 0.0), default=None)
    return {
        "count": len(positions),
        "long_count": longs,
        "short_count": shorts,
        "total_margin_usdt": round(total_margin, 4),
        "total_upl": round(total_upl, 4),
        # 未平仓浮盈亏 / 占用保证金：负值越大，说明亏损仓位被"挂着不结"
        "upl_to_margin_pct": round(total_upl / total_margin * 100, 2) if total_margin > 0 else 0.0,
        "gross_notional_usdt": round(
            sum(p.get("margin_usdt", 0.0) * p.get("leverage", 0.0) for p in positions), 2),
        "max_leverage": round(max((p.get("leverage", 0.0) for p in positions), default=0.0), 2),
        "largest_symbol": (top or {}).get("inst_id") if top else None,
        "largest_margin_usdt": round((top or {}).get("margin_usdt", 0.0), 4),
    }


def _weekly_metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """周收益序列 → 复利收益 / 最大回撤 / 波动 / 正收益周占比（按时间升序计算）。"""
    series = sorted(
        ((int(_f(r.get("beginTs"))), _f(r.get("pnlRatio"))) for r in rows if r.get("beginTs")),
        key=lambda item: item[0],
    )
    ratios = [ratio for _, ratio in series]
    if not ratios:
        return {"weeks": 0}
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for ratio in ratios:
        equity *= 1.0 + ratio
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak)
    mean = sum(ratios) / len(ratios)
    variance = sum((r - mean) ** 2 for r in ratios) / len(ratios)
    return {
        "weeks": len(ratios),
        "total_return_pct": round((equity - 1.0) * 100, 2),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "positive_week_ratio_pct": round(
            sum(1 for r in ratios if r > 0) / len(ratios) * 100, 2),
        "weekly_volatility_pct": round(math.sqrt(variance) * 100, 2),
        "best_week_pct": round(max(ratios) * 100, 2),
        "worst_week_pct": round(min(ratios) * 100, 2),
    }


def _history_metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """历史带单 → 胜率 / 平均收益 / 极值（按平仓单统计）。"""
    if not rows:
        return {"closed_trades": 0}
    pnl_values = [r.get("pnl", 0.0) for r in rows]
    ratio_values = [r.get("pnl_ratio", 0.0) for r in rows]
    return {
        "closed_trades": len(rows),
        "win_rate_pct": round(
            sum(1 for v in pnl_values if v > 0) / len(pnl_values) * 100, 2),
        "total_pnl": round(sum(pnl_values), 4),
        "avg_pnl_ratio_pct": round(sum(ratio_values) / len(ratio_values) * 100, 2),
        "best_trade_pct": round(max(ratio_values) * 100, 2),
        "worst_trade_pct": round(min(ratio_values) * 100, 2),
    }


def _risk_flags(weekly: Dict[str, Any], history: Dict[str, Any],
                positions: Dict[str, Any]) -> List[str]:
    """事实性风险标记（不是评级，也不触发任何动作）。"""
    flags: List[str] = []
    if weekly.get("weeks", 0) < 4:
        flags.append("weekly_sample_below_4_weeks")
    if weekly.get("max_drawdown_pct", 0.0) >= 30.0:
        flags.append("max_drawdown_over_30pct")
    if history.get("closed_trades", 0) < 20:
        flags.append("closed_trades_below_20")
    elif history.get("win_rate_pct", 0.0) < 45.0:
        flags.append("win_rate_below_45pct")
    if positions.get("max_leverage", 0.0) >= 20.0:
        flags.append("leverage_at_least_20x")
    if positions.get("count", 0) >= 10:
        flags.append("more_than_10_open_positions")
    upl_ratio = positions.get("upl_to_margin_pct", 0.0)
    if upl_ratio <= -10.0:
        flags.append("open_book_loss_over_10pct_of_margin")
    # 已平仓胜率极高 + 未平仓整体浮亏 ⇒ 典型"只结盈利、亏损挂着"的展示偏差
    if (history.get("closed_trades", 0) >= 20
            and history.get("win_rate_pct", 0.0) >= 90.0
            and upl_ratio <= -10.0):
        flags.append("winner_only_closure_bias")
    count = positions.get("count", 0)
    if count >= 10:
        if positions.get("long_count", 0) / count >= 0.9:
            flags.append("directional_concentration_long")
        elif positions.get("short_count", 0) / count >= 0.9:
            flags.append("directional_concentration_short")
    return flags


def _normalize_rank(row: Dict[str, Any]) -> Dict[str, Any]:
    history = row.get("pnlRatios") or []
    current = _f(row.get("pnlRatio"))
    peak = current
    for item in history:
        if isinstance(item, dict):
            peak = max(peak, _f(item.get("pnlRatio")))
    drawdown = (peak - current) / (1.0 + peak) * 100 if peak > -1.0 else 0.0
    return {
        "nickname": row.get("nickName") or "",
        "pnl": _f(row.get("pnl")),
        "pnl_ratio_pct": round(current * 100, 2),
        "peak_pnl_ratio_pct": round(peak * 100, 2),
        "drawdown_from_peak_pct": round(max(0.0, drawdown), 2),
        "aum": _f(row.get("aum")),
        "copy_trader_count": int(_f(row.get("copyTraderNum"))),
        "acc_copy_trader_count": int(_f(row.get("accCopyTraderNum"))),
        "max_copy_trader_num": int(_f(row.get("maxCopyTraderNum"))),
        "lead_days": int(_f(row.get("leadDays"))),
        "copy_state": row.get("copyState") or "",
        "tradfi_trader": bool(row.get("tradFiTrader")),
        "trader_insts": [s for s in (row.get("traderInsts") or []) if isinstance(s, str)],
        "avatar": row.get("portLink") or "",
    }


class OkxCopyClient:
    """OKX 跟单只读客户端（榜单 / 带单员体检 / 我的跟单）。"""

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 okx_client: Any = None):
        cfg = (config or {}).get("okx_copy") or {}
        self.enabled = bool(cfg.get("enabled", False))
        self.cache_ttl = float(cfg.get("cache_ttl_sec", 120))
        self.cache_dir = cfg.get("cache_dir") or os.path.join("data", "copy_cache")
        self.history_limit = max(1, min(100, int(cfg.get("history_limit", 50))))
        self._config = config or {}
        self._okx_client = okx_client

    # ---------- public ----------
    def get_leaders(self, inst_type: str = "SWAP", sort_type: str = "pnl",
                    limit: int = 20, refresh: bool = False) -> Dict[str, Any]:
        """带单员排行榜（只含公开字段；榜单不返回 uniqueCode，需另行提供）。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        inst_type = str(inst_type or "SWAP").upper()
        limit = max(1, min(100, int(limit)))
        key = f"leaders_{inst_type}_{sort_type}_{limit}"
        path = (f"/api/v5/copytrading/public-lead-traders?instType={inst_type}"
                f"&sortType={sort_type}&limit={limit}")

        def _load() -> Dict[str, Any]:
            ranks: List[Dict[str, Any]] = []
            for block in self._request(path):
                for row in (block.get("ranks") or []):
                    if isinstance(row, dict):
                        ranks.append(_normalize_rank(row))
            return {"inst_type": inst_type, "leaders": ranks, "count": len(ranks),
                    "disclaimer": _DISCLAIMER}

        return self._cached(key, self.cache_ttl, _load, refresh)

    def get_leader(self, unique_code: str, inst_type: str = "SWAP",
                   refresh: bool = False) -> Dict[str, Any]:
        """带单员体检：当前持仓 + 历史带单 + 周收益 + 事实性风险标记。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        code = str(unique_code or "").strip()
        # uniqueCode 既可能是纯数字（886933533615552724），也可能是大写字母+数字
        # （如 CEB867A1A00B6682）；只挡明显非法输入。
        if not _UNIQUE_CODE_RE.match(code):
            return {"ok": False, "error": "invalid_unique_code"}
        inst_type = str(inst_type or "SWAP").upper()
        key = f"leader_{code}_{inst_type}"

        def _load() -> Dict[str, Any]:
            positions = [_normalize_position(r) for r in self._request(
                f"/api/v5/copytrading/public-current-subpositions"
                f"?instType={inst_type}&uniqueCode={code}")]
            history = [_normalize_history(r) for r in self._request(
                f"/api/v5/copytrading/public-subpositions-history"
                f"?instType={inst_type}&uniqueCode={code}&limit={self.history_limit}")]
            weekly = self._request(
                f"/api/v5/copytrading/public-weekly-pnl?uniqueCode={code}")
            pos_summary = _position_summary(positions)
            history_metrics = _history_metrics(history)
            weekly_metrics = _weekly_metrics(weekly)
            return {
                "unique_code": code,
                "inst_type": inst_type,
                "positions": positions,
                "position_summary": pos_summary,
                "history": history,
                "history_metrics": history_metrics,
                "weekly_pnl": weekly,
                "weekly_metrics": weekly_metrics,
                "risk_flags": _risk_flags(weekly_metrics, history_metrics, pos_summary),
                "disclaimer": _DISCLAIMER,
            }

        return self._cached(key, self.cache_ttl, _load, refresh)

    def get_my(self, inst_type: str = "SWAP", refresh: bool = False) -> Dict[str, Any]:
        """我的跟单：跟随关系 + 跟单持仓（私有只读）。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        inst_type = str(inst_type or "SWAP").upper()
        key = f"my_{inst_type}"

        def _load() -> Dict[str, Any]:
            follows = []
            for row in self._request(
                    f"/api/v5/copytrading/current-lead-traders?instType={inst_type}"):
                if not isinstance(row, dict):
                    continue
                follows.append({
                    "unique_code": row.get("uniqueCode") or "",
                    "nickname": row.get("nickName") or "",
                    "lead_mode": row.get("leadMode") or "",
                    "copy_total_amt": _f(row.get("copyTotalAmt")),
                    "copy_total_pnl": _f(row.get("copyTotalPnl")),
                    "today_pnl": _f(row.get("todayPnl")),
                    "upl": _f(row.get("upl")),
                    "margin": _f(row.get("margin")),
                    "profit_sharing_ratio": _f(row.get("profitSharingRatio")),
                    "begin_copy_time": row.get("beginCopyTime") or "",
                })
            positions = [_normalize_position(r) for r in self._request(
                f"/api/v5/copytrading/current-subpositions?instType={inst_type}")]
            return {
                "inst_type": inst_type,
                "follows": follows,
                "positions": positions,
                "position_summary": _position_summary(positions),
                "disclaimer": _DISCLAIMER,
            }

        return self._cached(key, min(self.cache_ttl, 60.0), _load, refresh)

    # ---------- internals ----------
    def _client(self) -> Any:
        if self._okx_client is None:
            from core.okx_client import OKXClient
            self._okx_client = OKXClient(self._config or {})
        return self._okx_client

    def _request(self, path: str) -> List[Dict[str, Any]]:
        """只读请求：路径必须命中白名单，否则直接拒绝（防止误调写接口）。"""
        base = path.split("?", 1)[0]
        if base not in _READ_PATHS:
            raise ValueError(f"okx_copy_read_only_violation: {base}")
        resp = self._client()._make_request("GET", path)
        if not isinstance(resp, dict) or str(resp.get("code")) != "0":
            raise RuntimeError(f"okx_copy_api_error: {str(resp)[:200]}")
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
                return {"ok": True, "source": "stale_cache",
                        "warning": str(exc), **cached["data"]}
            logger.warning(f"okx_copy fetch failed key={key}: {exc}")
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
            logger.debug(f"okx_copy cache save failed: {exc}")
