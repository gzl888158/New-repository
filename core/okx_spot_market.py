"""OKX 现货「交易对 + 行情」补全层（只读）。

`okx_spot_client` 只做取数与缓存，本模块负责口径：
  · 目录派生字段：开盘方式、现货手续费组、价格限制带、单笔上限、上下架排期、参数变更预告、
    可交易报价币列表 —— 全部来自 /api/v5/public/instruments 已返回但原先被丢弃的字段；
  · 行情派生字段：买一/卖一点差、UTC0/UTC8 日内涨跌、振幅与价格在 24h 区间的位置、
    流动性分层，并按目录信号（即将下架/变更预告）打标；
  · 新增三类行情：K 线（/market/candles、/market/history-candles）、盘口深度
    （/market/books）、单对快照（/market/ticker），并聚合为交易对详情。

字段语义以 OKX v5 文档为准（释义摘录见 docs/ops/_r125_spot_pairs_market_data.md）：
openType=fix_price 定价开盘 / pre_quote 提前挂单 / call_auction 集合竞价（仅 SPOT/MARGIN）；
floatPxLmtPct=连续交易期的浮动价格限制带，maxPxLmtPct=偏离指数的硬上限，
initPxLmtPct=上线后前 10 分钟的价格限制带；instCategory=1 Crypto/3 Stocks/4 Commodities/
5 Forex/6 Bonds；groupId=现货手续费组（11=Spot zero 零费率）；upcChg=Upcoming changes；
sodUtc0/sodUtc8=UTC0/UTC8 的当日开盘价（不是百分比）；vol24h=基础币量、volCcy24h=报价币量。

约束与 okx_spot_client 一致：只读、TTL 磁盘缓存、失败回退 stale、不加入交易池、不下单。
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

MARKET_READ_PATHS = frozenset({
    "/api/v5/market/candles",
    "/api/v5/market/history-candles",
    "/api/v5/market/books",
    "/api/v5/market/ticker",
})

CATEGORY_LABELS = {1: "加密资产", 3: "股票/ETF/指数", 4: "大宗商品", 5: "外汇", 6: "债券"}
STATE_LABELS = {"live": "正常交易", "online": "正常交易", "preopen": "开盘前",
                "delisting": "下架中"}
OPEN_TYPE_LABELS = {"fix_price": "定价开盘", "pre_quote": "提前挂单",
                    "call_auction": "集合竞价"}
# OKX 文档列出的现货手续费组；实际返回值可能超出该枚举，未列出的组按编号透出。
SPOT_FEE_GROUPS = {"3": "Spot TRY", "5": "Spot BRL", "7": "Spot AED", "8": "Spot AUD",
                   "10": "Spot SGD", "11": "Spot zero（零费率）", "12": "Spot group one",
                   "13": "Spot group two", "14": "Spot group three",
                   "15": "Spot special rule", "17": "Spot stablecoin",
                   "22": "Spot RWA group two"}
LIQUIDITY_TIERS: Tuple[Tuple[float, str], ...] = (
    (1_000_000.0, "主力"), (100_000.0, "活跃"), (10_000.0, "一般"), (0.0, "冷门"))
NEW_LISTING_DAYS = 7.0

CANDLE_BARS = frozenset({
    "1m", "3m", "5m", "15m", "30m", "1H", "2H", "4H", "6H", "12H", "1D", "2D", "3D",
    "1W", "1M", "3M", "6Hutc", "12Hutc", "1Dutc", "2Dutc", "3Dutc", "1Wutc", "1Mutc", "3Mutc",
})
_INST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-:]{1,33}$")


def fnum(value: Any, default: float = 0.0) -> float:
    """安全转 float：非有限值（NaN/Inf）与脏字符串一律回落默认值。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def opt_num(value: Any) -> Optional[float]:
    """交易所返回 "" 表示「不适用」，必须与「0」区分，不能伪装成 0。"""
    if value is None or str(value).strip() == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def i_ms(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def iso_at(ms: int) -> str:
    if ms <= 0:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def is_valid_inst_id(inst_id: Any) -> bool:
    """instId 会直接拼进请求 URL，必须先过字符白名单（防参数注入）。"""
    return bool(isinstance(inst_id, str) and _INST_ID_RE.match(inst_id.strip()))


def normalize_bar(bar: Any) -> str:
    raw = str(bar or "1H").strip()
    if len(raw) > 1 and raw[-1] == "h" and raw[:-1].isdigit():
        raw = raw[:-1] + "H"          # 允许 1h/4h 写法
    return raw if raw in CANDLE_BARS else ""


def spread_bp(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    if not bid or not ask or bid <= 0 or ask <= 0:
        return None
    mid = (ask + bid) / 2.0
    return round((ask - bid) / mid * 10000.0, 4) if mid > 0 else None


def liquidity_tier(vol_ccy: float) -> str:
    for floor, label in LIQUIDITY_TIERS:
        if vol_ccy >= floor:
            return label
    return LIQUIDITY_TIERS[-1][1]


def pct_delta(value: Optional[float], base: Optional[float]) -> Optional[float]:
    if value is None or not base:
        return None
    return round((value - base) / base * 100.0, 4)


def instrument_extras(row: Dict[str, Any], reference_ms: Optional[int] = None) -> Dict[str, Any]:
    """把交易对的规则要素（精度/上限/价格带/费用组/上下架/变更预告）归一成看板字段。"""
    ref = reference_ms if reference_ms is not None else now_ms()
    list_ms = i_ms(row.get("listTime"))
    exp_ms = i_ms(row.get("expTime"))
    state = str(row.get("state") or "")
    open_type = str(row.get("openType") or "")
    group = str(row.get("groupId") or "")
    quotes = [str(c) for c in (row.get("tradeQuoteCcyList") or []) if str(c or "").strip()]
    changes = [{"param": str(c.get("param") or ""), "new_value": str(c.get("newValue") or ""),
                "effective_at": iso_at(i_ms(c.get("effTime")))}
               for c in (row.get("upcChg") or []) if isinstance(c, dict)]
    changes.sort(key=lambda c: c["effective_at"])
    listed_days = round((ref - list_ms) / 86400000.0, 2) if list_ms > 0 else None
    delist_in_days = round((exp_ms - ref) / 86400000.0, 2) if exp_ms > ref else None
    return {
        "state_label": STATE_LABELS.get(state.lower(), state or "未知"),
        "open_type": open_type,
        "open_type_label": OPEN_TYPE_LABELS.get(open_type, open_type or "未标注"),
        "cont_td_sw_ms": i_ms(row.get("contTdSwTime")),
        "cont_td_sw_at": iso_at(i_ms(row.get("contTdSwTime"))),
        "listed_ms": list_ms,
        "listed_days": listed_days,
        "is_new_listing": bool(listed_days is not None and 0 <= listed_days <= NEW_LISTING_DAYS),
        "delist_ms": exp_ms,
        "delist_at": iso_at(exp_ms) if exp_ms else "",
        "delist_in_days": delist_in_days,
        "is_delisting": state.lower() == "delisting" or delist_in_days is not None,
        "pending_changes": changes,
        "has_pending_changes": bool(changes),
        "fee_group": group,
        "fee_group_label": SPOT_FEE_GROUPS.get(group, f"组 {group}（文档未列）") if group else "",
        "is_zero_fee": group == "11",
        "lever": opt_num(row.get("lever")),
        "float_px_lmt_pct": opt_num(row.get("floatPxLmtPct")),
        "max_px_lmt_pct": opt_num(row.get("maxPxLmtPct")),
        "init_px_lmt_pct": opt_num(row.get("initPxLmtPct")),
        "max_lmt_amt": opt_num(row.get("maxLmtAmt")),
        "max_mkt_sz": opt_num(row.get("maxMktSz")),
        "max_lmt_sz": opt_num(row.get("maxLmtSz")),
        "trade_quote_ccys": quotes,
        "cross_quote_count": max(len(quotes) - 1, 0),
        "rule_type": str(row.get("ruleType") or ""),
        "inst_family": str(row.get("instFamily") or ""),
    }


def catalog_signals(instruments: List[Dict[str, Any]]) -> Dict[str, Any]:
    """目录级汇总：状态/费用组分布 + 即将下架 + 变更预告 + 最新上线。"""
    state_counts: Dict[str, int] = {}
    fee_groups: Dict[str, str] = {}
    for item in instruments:
        label = item.get("state_label") or item.get("state") or "未知"
        state_counts[label] = state_counts.get(label, 0) + 1
        if item.get("fee_group"):
            fee_groups[item["fee_group"]] = item.get("fee_group_label") or ""
    delisting = sorted((i for i in instruments if i.get("is_delisting")),
                       key=lambda i: (i.get("delist_in_days") is None,
                                      i.get("delist_in_days") or 0.0, i.get("inst_id") or ""))
    newest = sorted((i for i in instruments if i.get("listed_ms")),
                    key=lambda i: i["listed_ms"], reverse=True)[:12]
    return {
        "state_counts": state_counts,
        "fee_groups": fee_groups,
        "delisting": delisting,
        "delisting_count": len(delisting),
        "pending_changes": [i for i in instruments if i.get("has_pending_changes")],
        "pending_change_count": sum(1 for i in instruments if i.get("has_pending_changes")),
        "new_listings": [i for i in instruments if i.get("is_new_listing")],
        "new_listing_count": sum(1 for i in instruments if i.get("is_new_listing")),
        "zero_fee_count": sum(1 for i in instruments if i.get("is_zero_fee")),
        "multi_quote_count": sum(1 for i in instruments if i.get("cross_quote_count", 0) > 0),
        "newest": [i.get("inst_id") for i in newest],
    }


SIGNAL_KEYS = {"delist": "is_delisting", "change": "has_pending_changes",
               "new": "is_new_listing", "zero": "is_zero_fee"}


def quote_extras(row: Dict[str, Any], meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """行情派生口径：点差、日内涨跌、区间位置、流动性分层，并附目录信号。"""
    meta = meta or {}
    bid = opt_num(row.get("bidPx"))
    ask = opt_num(row.get("askPx"))
    last = opt_num(row.get("last"))
    open24h = opt_num(row.get("open24h"))
    high = opt_num(row.get("high24h"))
    low = opt_num(row.get("low24h"))
    sod0 = opt_num(row.get("sodUtc0"))
    sod8 = opt_num(row.get("sodUtc8"))
    vol_ccy = fnum(row.get("volCcy24h"))
    mid = round((ask + bid) / 2.0, 12) if bid and ask and bid > 0 and ask > 0 else None
    span = (high - low) if (high is not None and low is not None) else 0.0
    return {
        "inst_id": row.get("instId") or meta.get("inst_id") or "",
        "base": meta.get("base") or "", "quote": meta.get("quote") or "",
        "bid_px": bid, "ask_px": ask,
        "bid_sz": opt_num(row.get("bidSz")), "ask_sz": opt_num(row.get("askSz")),
        "mid_px": mid,
        "spread_bp": spread_bp(bid, ask),
        "has_book": mid is not None,
        "last": last, "open24h": open24h, "high24h": high, "low24h": low,
        "chg24h_pct": (pct_delta(last, open24h) if (open24h and last) else 0.0) or 0.0,
        "sod_utc0": sod0, "sod_utc8": sod8,
        "chg_sod0_pct": pct_delta(last, sod0),
        "chg_sod8_pct": pct_delta(last, sod8),
        "amplitude_pct": pct_delta(high, low) if span and low else 0.0,
        "pos_in_range_pct": round((last - low) / span * 100.0, 2)
        if (span and span > 0 and last is not None) else None,
        "vol24h": fnum(row.get("vol24h")),
        "vol_ccy24h": vol_ccy,
        "last_sz": opt_num(row.get("lastSz")),
        "liquidity_tier": liquidity_tier(vol_ccy),
        "ts_ms": i_ms(row.get("ts")),
        "ts": row.get("ts") or "",
        # by_signal 认识的信号键必须原样跟随到行情行，否则 flag=zero 会静默返回空表
        **{k: bool(meta.get(k)) for k in SIGNAL_KEYS.values()},
        "delist_in_days": meta.get("delist_in_days"),
        "fee_group_label": meta.get("fee_group_label") or "",
        "state_label": meta.get("state_label") or "",
        "category_label": meta.get("category_label") or "",
    }


def _percentile(values: List[float], ratio: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if ratio == 0.5 and len(ordered) % 2 == 0:
        mid = len(ordered) // 2
        return round((ordered[mid - 1] + ordered[mid]) / 2.0, 4)
    idx = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[idx], 4)


def board_stats(quotes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """全场行情看板：点差分位、盘口缺失、流动性分层、涨跌幅榜。"""
    spreads = [q["spread_bp"] for q in quotes if q.get("spread_bp") is not None]
    tiers = {label: 0 for _, label in LIQUIDITY_TIERS}
    for q in quotes:
        tiers[q.get("liquidity_tier") or "冷门"] = tiers.get(q.get("liquidity_tier") or "冷门", 0) + 1
    ranked = sorted((q for q in quotes if q.get("chg24h_pct") is not None),
                    key=lambda q: q["chg24h_pct"], reverse=True)
    def _brief(q: Dict[str, Any]) -> Dict[str, Any]:
        return {"inst_id": q.get("inst_id"), "chg24h_pct": q.get("chg24h_pct"),
                "spread_bp": q.get("spread_bp"), "vol_ccy24h": q.get("vol_ccy24h")}
    return {
        "count": len(quotes),
        "book_count": len(spreads),
        "no_book_count": len(quotes) - len(spreads),
        "zero_vol_count": sum(1 for q in quotes if fnum(q.get("vol_ccy24h")) <= 0),
        "median_spread_bp": _percentile(spreads, 0.5) or 0.0,
        "p90_spread_bp": _percentile(spreads, 0.9) or 0.0,
        "tiers": tiers,
        "top_gainers": [_brief(q) for q in ranked[:5] if fnum(q.get("chg24h_pct")) > 0],
        "top_losers": [_brief(q) for q in reversed(ranked[-5:])
                       if fnum(q.get("chg24h_pct")) < 0],
    }


def by_signal(items: List[Dict[str, Any]], flag: str) -> List[Dict[str, Any]]:
    """按上架信号过滤（delist/change/new/zero），未知信号名不过滤；目录行与行情行共用这套键。"""
    key = SIGNAL_KEYS.get((flag or "").strip().lower())
    return [i for i in items if i.get(key)] if key else list(items)


def filter_instruments(items: List[Dict[str, Any]], *, category: str = "",
                       quote: str = "", keyword: str = "", state: str = "",
                       flag: str = "", sort: str = "") -> List[Dict[str, Any]]:
    """目录筛选/排序口径：category 支持数字码或中文层名，state 容忍 online 写法。"""
    state = (state or "").strip().lower()
    if state == "online":
        state = "live"          # 现货目录真实口径是 live，容忍习惯写法
    category = (category or "").strip()
    quote = (quote or "").strip().upper()
    keyword = (keyword or "").strip().upper()
    out = list(items or [])
    if category:
        out = [i for i in out
               if str(i.get("category")) == category or i.get("category_label") == category]
    if quote:
        out = [i for i in out if i.get("quote") == quote]
    if keyword:
        out = [i for i in out
               if keyword in (i.get("inst_id") or "").upper()
               or keyword in (i.get("base") or "").upper()]
    if state:
        out = [i for i in out if i.get("state") == state]
    out = by_signal(out, flag)
    if sort == "listed":
        out = sorted(out, key=lambda i: fnum(i.get("listed_days"), 1e18))
    elif sort == "delist":
        out = sorted(out, key=lambda i: fnum(i.get("delist_in_days"), 1e18))
    return out


def filter_quotes(quotes: List[Dict[str, Any]], *, sort: str = "chg", flag: str = "",
                  max_spread_bp: Optional[float] = None,
                  min_vol_ccy: Optional[float] = None,
                  tier: str = "") -> List[Dict[str, Any]]:
    """行情排序口径：chg 按绝对涨跌幅、spread 按点差降序、sod 按日内涨跌幅降序。"""
    out = by_signal(quotes or [], flag)
    if max_spread_bp is not None:
        out = [q for q in out
               if q.get("spread_bp") is not None and q["spread_bp"] <= max_spread_bp]
    if min_vol_ccy is not None:
        out = [q for q in out if fnum(q.get("vol_ccy24h")) >= min_vol_ccy]
    tier = (tier or "").strip()
    if tier:
        out = [q for q in out if q.get("liquidity_tier") == tier]
    if sort == "chg":
        return sorted(out, key=lambda q: abs(fnum(q.get("chg24h_pct"))), reverse=True)
    if sort == "spread":
        return sorted(out, key=lambda q: -fnum(q.get("spread_bp"), -1.0))
    if sort == "sod":
        return sorted(out, key=lambda q: -fnum(q.get("chg_sod0_pct")))
    if sort == "vol":
        return sorted(out, key=lambda q: fnum(q.get("vol_ccy24h")), reverse=True)
    return sorted(out, key=lambda q: q.get("inst_id") or "")


def delisting_brief(items: List[Dict[str, Any]], limit: int = 12) -> List[Dict[str, Any]]:
    """下架提醒的精简投影，供看板一次显示。"""
    return [{"inst_id": d.get("inst_id"), "delist_at": d.get("delist_at"),
             "delist_in_days": d.get("delist_in_days")} for d in (items or [])[:limit]]


def normalize_candles(rows: List[Any]) -> List[Dict[str, Any]]:
    """OKX K 线返回新→旧，统一成时间升序；[ts,o,h,l,c,vol,volCcy,volCcyUsd,confirm]。"""
    candles = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        confirm = str(row[8]).lower() if len(row) > 8 else "1"
        candles.append({
            "ts_ms": i_ms(row[0]),
            "open": fnum(row[1]), "high": fnum(row[2]), "low": fnum(row[3]),
            "close": fnum(row[4]),
            "vol": fnum(row[5]) if len(row) > 5 else 0.0,
            "vol_ccy": fnum(row[6]) if len(row) > 6 else 0.0,
            "vol_usd": fnum(row[7]) if len(row) > 7 else 0.0,
            "closed": confirm not in ("0", "false", "none"),
        })
    candles.sort(key=lambda c: c["ts_ms"])
    return candles


def candles_summary(candles: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not candles:
        return {}
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    prev_close = candles[0]["open"]
    true_ranges = []
    for c in candles:
        true_ranges.append(max(c["high"] - c["low"],
                               abs(c["high"] - prev_close), abs(c["low"] - prev_close)))
        prev_close = c["close"]
    last = candles[-1]
    first = candles[0]
    return {
        "count": len(candles),
        "first_ts_ms": first["ts_ms"], "last_ts_ms": last["ts_ms"],
        "first_at": iso_at(first["ts_ms"]), "last_at": iso_at(last["ts_ms"]),
        "open": first["open"], "last_close": last["close"],
        "high": max(highs), "low": min(lows),
        "chg_pct": pct_delta(last["close"], first["open"]),
        "amplitude_pct": pct_delta(max(highs), min(lows)),
        "avg_vol": round(sum(c["vol"] for c in candles) / len(candles), 8),
        "avg_vol_ccy": round(sum(c["vol_ccy"] for c in candles) / len(candles), 8),
        "atr_pct": round(sum(true_ranges) / len(true_ranges) / last["close"] * 100.0, 4)
        if last["close"] > 0 else 0.0,
        "open_bar": next((c["ts_ms"] for c in reversed(candles) if not c["closed"]), None),
    }


def normalize_book(payload: Dict[str, Any], depth: int,
                   inst_id: str = "") -> Dict[str, Any]:
    """盘口归一：档位价格/数量/挂单笔数 + 以报价币计的可用深度与失衡度。"""
    def _levels(side: str) -> List[Dict[str, Any]]:
        rows = payload.get(side)
        out = []
        for level in (rows if isinstance(rows, list) else [])[:depth]:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                continue
            px, sz = opt_num(level[0]), opt_num(level[1])
            if px is None or sz is None:
                continue
            out.append({"px": px, "sz": sz, "orders": int(fnum(level[3])) if len(level) > 3 else 0})
        return out

    bids, asks = _levels("bids"), _levels("asks")
    best_bid = bids[0]["px"] if bids else None
    best_ask = asks[0]["px"] if asks else None
    bid_depth = round(sum(b["px"] * b["sz"] for b in bids), 8)
    ask_depth = round(sum(a["px"] * a["sz"] for a in asks), 8)
    total = bid_depth + ask_depth
    return {
        # 实测 /api/v5/market/books 的行里没有 instId（只有 asks/bids/seqId/ts），回落请求参数
        "inst_id": payload.get("instId") or inst_id or "",
        "requested_depth": depth,
        "bids": bids, "asks": asks,
        "best_bid": best_bid, "best_ask": best_ask,
        "spread_bp": spread_bp(best_bid, best_ask),
        "bid_depth_usdt": bid_depth, "ask_depth_usdt": ask_depth,
        "imbalance": round((bid_depth - ask_depth) / total, 4) if total > 0 else 0.0,
        "ts_ms": i_ms(payload.get("ts")),
        "ts": iso_at(i_ms(payload.get("ts"))),
    }


class SpotMarketMixin:
    """挂在 OkxSpotClient 上的行情方法：K 线 / 盘口 / 单对快照 / 交易对详情。"""

    def _checked_inst(self, inst_id: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
        inst = str(inst_id or "").strip().upper()
        if not is_valid_inst_id(inst):
            return inst, {"ok": False, "error": "invalid_inst_id", "inst_id": str(inst_id)[:40]}
        return inst, None

    def get_ticker(self, inst_id: str, refresh: bool = False) -> Dict[str, Any]:
        """单对最新行情（含买卖一档）；口径与 get_quotes 完全一致。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        inst, err = self._checked_inst(inst_id)
        if err:
            return err

        def _load() -> Dict[str, Any]:
            rows = self._request(f"/api/v5/market/ticker?instId={inst}")
            if not rows:
                raise RuntimeError(f"no_ticker:{inst}")
            catalog = self.sync_instruments(refresh=False)
            meta = {i["inst_id"]: i for i in catalog.get("instruments", [])}.get(inst)
            quote = {"inst_id": inst, "base": (meta or {}).get("base", ""),
                     "quote": (meta or {}).get("quote", "")}
            quote.update(quote_extras(rows[0], meta))
            return {"inst_id": inst, "found": bool(meta), "quote": quote}

        cached = self._cached(f"ticker_{inst}", self.quote_ttl, _load, refresh)
        return cached

    def get_candles(self, inst_id: str, bar: str = "1H", limit: int = 100,
                    history: bool = False, refresh: bool = False) -> Dict[str, Any]:
        """K 线：默认取最近 N 根（/market/candles），history=True 走归档端点。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        inst, err = self._checked_inst(inst_id)
        if err:
            return err
        norm_bar = normalize_bar(bar)
        if not norm_bar:
            return {"ok": False, "error": "unsupported_bar", "inst_id": inst, "bar": str(bar)[:12]}
        cap = 100 if history else 300
        rows_wanted = max(1, min(cap, int(fnum(limit, 100))))
        endpoint = "/api/v5/market/history-candles" if history else "/api/v5/market/candles"

        def _load() -> Dict[str, Any]:
            raw = self._request_raw(f"{endpoint}?instId={inst}&bar={norm_bar}"
                                   f"&limit={rows_wanted}")
            candles = normalize_candles(raw)
            if not candles:
                raise RuntimeError(f"empty_candles:{inst}/{norm_bar}")
            return {"inst_id": inst, "bar": norm_bar, "history": bool(history),
                    "requested_limit": rows_wanted, "candles": candles,
                    "summary": candles_summary(candles)}

        key = f"candles_{inst}_{norm_bar}_{'h' if history else 'r'}_{rows_wanted}"
        return self._cached(key, self.candle_ttl, _load, refresh)

    def get_book(self, inst_id: str, depth: int = 10, refresh: bool = False) -> Dict[str, Any]:
        """盘口深度：以报价币计的可成交量，直接服务「这一档能不能下得去」的判断。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        inst, err = self._checked_inst(inst_id)
        if err:
            return err
        levels = max(1, min(400, int(fnum(depth, 10))))

        def _load() -> Dict[str, Any]:
            raw = self._request(f"/api/v5/market/books?instId={inst}&sz={levels}")
            if not raw:
                raise RuntimeError(f"empty_book:{inst}")
            book = normalize_book(raw[0], levels, inst)
            if not book["bids"] and not book["asks"]:
                raise RuntimeError(f"empty_book:{inst}")
            return book

        return self._cached(f"book_{inst}_{levels}", self.book_ttl, _load, refresh)

    def get_detail(self, inst_id: str, bar: str = "1H", limit: int = 100, depth: int = 10,
                   refresh: bool = False) -> Dict[str, Any]:
        """交易对详情：规格 + 最新行情 + 盘口 + K 线概览，任一部分失败不拖垮整体。"""
        if not self.enabled:
            return {"ok": False, "error": "disabled"}
        inst, err = self._checked_inst(inst_id)
        if err:
            return err
        catalog = self.sync_instruments(refresh=False)
        instrument = next((i for i in catalog.get("instruments", [])
                           if i.get("inst_id") == inst), None)
        ticker = self.get_ticker(inst, refresh=refresh)
        warnings = []
        # quote 展平成「一条行情」，失败时才回落成带 error 的壳，便于前端按同一路径取值。
        if ticker.get("ok"):
            quote = ticker.get("quote") or {"ok": False, "error": "no_quote"}
        else:
            quote = {"ok": False, "error": ticker.get("error") or "no_quote"}
            warnings.append(f"quote: {quote['error']}")
        return {
            "ok": True,
            "inst_id": inst,
            "found": instrument is not None,
            "catalog_source": catalog.get("source"),
            "synced_at": catalog.get("synced_at"),
            "instrument": instrument,
            "quote": quote,
            "book": self.get_book(inst, depth=depth, refresh=refresh),
            "candles": self.get_candles(inst, bar=bar, limit=limit, refresh=refresh),
            "warnings": warnings,
            "disclaimer": "只读同步：不加入交易池、不下单。",
        }
